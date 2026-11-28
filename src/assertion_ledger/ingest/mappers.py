"""Structured mappers: CSV rows → assertions, with no LLM.

A YAML mapping file says how to read one export. The SOURCE comes from the mapping,
never from a column in the data, so a CSV can't promote itself to "signed contract".

Example mapping:

    source: hubspot_crm
    subject: "customer:{company_id}"
    observed_at: "{updated_at}"
    source_ref: "hubspot deal {deal_id}"
    assertions:
      - predicate: "price.{plan}.monthly_inr"
        value: "{amount}"
        type: int
    aliases:
      - {alias: "{company_name}", kind: name}
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from assertion_ledger._time import parse_datetime
from assertion_ledger.errors import LedgerError, MappingError
from assertion_ledger.policy.loader import load_yaml

_FIELD = re.compile(r"\{([^{}]+)\}")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ValueSpec(_Strict):
    predicate: str  # template; substituted values are slugified ("Enterprise" → "enterprise")
    value: str  # template
    type: Literal["str", "int", "float", "bool", "json"] = "str"
    effective_from: str | None = None
    effective_to: str | None = None


class AliasSpec(_Strict):
    alias: str
    kind: Literal["name", "external_id"] = "name"


class Mapping(_Strict):
    source: str
    subject: str
    observed_at: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    source_ref: str | None = None
    asserted_by: str | None = None
    assertions: list[ValueSpec]
    aliases: list[AliasSpec] = []

    def templates(self) -> list[str]:
        out = [
            self.subject,
            self.observed_at,
            self.effective_from,
            self.effective_to,
            self.source_ref,
        ]
        for spec in self.assertions:
            out += [spec.predicate, spec.value, spec.effective_from, spec.effective_to]
        out += [a.alias for a in self.aliases]
        return [t for t in out if t]

    def columns(self) -> set[str]:
        return {m.strip() for t in self.templates() for m in _FIELD.findall(t)}


@dataclass
class AssertionDraft:
    row: int
    subject: str
    predicate: str
    value: Any
    observed_at: Any
    effective_from: Any
    effective_to: Any
    source_ref: str | None


@dataclass
class AliasDraft:
    subject: str
    alias: str
    kind: str


@dataclass
class MappedRows:
    assertions: list[AssertionDraft] = field(default_factory=list)
    aliases: list[AliasDraft] = field(default_factory=list)
    skipped: int = 0  # assertions skipped because their value cell was empty


def load_mapping(path: str | Path) -> Mapping:
    path = Path(path)
    try:
        data = load_yaml(path.read_text(encoding="utf-8"))
    except LedgerError as exc:
        raise MappingError(f"{path.name}: {exc}") from exc
    try:
        return Mapping.model_validate(data)
    except ValidationError as exc:
        raise MappingError(f"{path.name}: invalid mapping: {exc}") from exc


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "_", value.strip().lower()).strip("_")


def _render(template: str, row: dict[str, str], *, slug: bool = False) -> str:
    def sub(match: re.Match[str]) -> str:
        cell = (row.get(match.group(1).strip()) or "").strip()
        return _slug(cell) if slug else cell

    return _FIELD.sub(sub, template)


def _parse_value(raw: str, type_: str) -> Any:
    text = raw.strip()
    if type_ == "str":
        return text
    if type_ in ("int", "float"):
        cleaned = re.sub(r"[,\s₹$€£]", "", text)
        number = float(cleaned)
        if type_ == "float":
            return number
        if not number.is_integer():
            raise ValueError(f"{raw!r} is not a whole number")
        return int(number)
    if type_ == "bool":
        lowered = text.lower()
        if lowered in {"true", "yes", "y", "1"}:
            return True
        if lowered in {"false", "no", "n", "0"}:
            return False
        raise ValueError(f"{raw!r} is not a boolean")
    return json.loads(text)


def _optional_time(template: str | None, row: dict[str, str]) -> Any:
    if not template:
        return None
    rendered = _render(template, row)
    return parse_datetime(rendered) if rendered else None


def map_rows(rows: list[dict[str, str]], header: list[str], mapping: Mapping) -> MappedRows:
    """Validate every row first; raise MappingError (listing row numbers) before any write."""
    missing = mapping.columns() - set(header)
    if missing:
        raise MappingError(
            f"mapping uses columns missing from the CSV: {sorted(missing)} (CSV has {header})"
        )
    out = MappedRows()
    errors: list[str] = []
    for i, row in enumerate(rows, start=2):  # row 1 is the header
        try:
            subject = _render(mapping.subject, row)
            observed = _optional_time(mapping.observed_at, row)
            ref = _render(mapping.source_ref, row) if mapping.source_ref else None
            for spec in mapping.assertions:
                raw = _render(spec.value, row)
                if raw == "":
                    out.skipped += 1
                    continue
                out.assertions.append(
                    AssertionDraft(
                        row=i,
                        subject=subject,
                        predicate=_render(spec.predicate, row, slug=True),
                        value=_parse_value(raw, spec.type),
                        observed_at=observed,
                        effective_from=_optional_time(
                            spec.effective_from or mapping.effective_from, row
                        ),
                        effective_to=_optional_time(spec.effective_to or mapping.effective_to, row),
                        source_ref=ref,
                    )
                )
            for alias in mapping.aliases:
                text = _render(alias.alias, row)
                if text:
                    out.aliases.append(AliasDraft(subject=subject, alias=text, kind=alias.kind))
        except (ValueError, json.JSONDecodeError) as exc:
            errors.append(f"row {i}: {exc}")
    if errors:
        shown = "; ".join(errors[:10]) + (
            f" (+{len(errors) - 10} more)" if len(errors) > 10 else ""
        )
        raise MappingError(f"nothing imported, fix these rows first: {shown}")
    return out
