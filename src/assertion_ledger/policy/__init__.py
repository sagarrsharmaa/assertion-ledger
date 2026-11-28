"""Policies: the admin-written rules that decide which source wins."""

from assertion_ledger.policy.compiled import DEFAULTS_PATTERN, CompiledPolicy, EffectiveRule
from assertion_ledger.policy.loader import parse_policy, read_policy_text, template_text
from assertion_ledger.policy.schema import Policy, PredicateRule, SourceConfig, Stakes, TieBreak


def compile_policy(text: str) -> CompiledPolicy:
    """YAML text -> validated, compiled policy."""
    return CompiledPolicy(parse_policy(text))


__all__ = [
    "DEFAULTS_PATTERN",
    "CompiledPolicy",
    "EffectiveRule",
    "Policy",
    "PredicateRule",
    "SourceConfig",
    "Stakes",
    "TieBreak",
    "compile_policy",
    "parse_policy",
    "read_policy_text",
    "template_text",
]
