"""Load and validate policy YAML.

Uses a YAML loader that REJECTS duplicate keys. Standard PyYAML silently keeps the
last duplicate, so a copy-pasted `"price.*":` block would quietly replace the real
rule. For a security-relevant file, that must be an error.
"""

from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from assertion_ledger.errors import PolicyError
from assertion_ledger.policy.schema import Policy


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> Any:
    loader.flatten_mapping(node)
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise PolicyError(f"duplicate key {key!r} on line {key_node.start_mark.line + 1}")
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def load_yaml(text: str) -> Any:
    """Parse YAML with duplicate keys rejected. Shared with the CSV mapping loader."""
    try:
        return yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 (SafeLoader subclass)
    except yaml.YAMLError as exc:
        raise PolicyError(f"invalid YAML: {exc}") from exc


def parse_policy(text: str) -> Policy:
    """Validate policy YAML text. Raises PolicyError with every problem listed."""
    data = load_yaml(text)
    if not isinstance(data, dict):
        raise PolicyError("policy must be a YAML mapping")
    try:
        return Policy.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'policy'}: {err['msg']}"
            for err in exc.errors()
        )
        raise PolicyError(f"invalid policy: {problems}") from exc


def read_policy_text(policy: str | Path) -> str:
    """Accept a path to a YAML file, or the YAML text itself."""
    if isinstance(policy, Path):
        return policy.read_text(encoding="utf-8")
    if "\n" not in policy and policy.endswith((".yaml", ".yml")):
        return Path(policy).read_text(encoding="utf-8")
    return policy


def template_text(name: str = "b2b_saas_pricing") -> str:
    """Return a bundled policy template, e.g. 'b2b_saas_pricing'."""
    path = resources.files("assertion_ledger.policy") / "templates" / f"{name}.yaml"
    if not path.is_file():
        raise PolicyError(f"no bundled template named {name!r}")
    return path.read_text(encoding="utf-8")
