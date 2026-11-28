"""Policy loading, validation and lookups (ADR-013)."""

from datetime import timedelta

import pytest

from assertion_ledger.errors import PolicyError
from assertion_ledger.policy import compile_policy, template_text
from assertion_ledger.policy.compiled import DEFAULTS_PATTERN
from assertion_ledger.policy.schema import Stakes

BASE = (
    "policy_version: 1\nsources:\n  a: {tier: 10}\n  b: {tier: 5}\n"
    "  bot: {tier: 0, propose_only: true}\n"
)


def test_template_loads_and_routes_predicates():
    p = compile_policy(template_text())
    assert p.rule_for("price.enterprise.monthly_inr").pattern == "price.*"
    assert p.rule_for("deal.stage").stakes is Stakes.LOW
    assert p.rule_for("never.seen").pattern == DEFAULTS_PATTERN
    assert p.rule_for("never.seen").stakes is Stakes.HIGH
    assert p.max_age("slack") == timedelta(days=14)


def test_most_specific_pattern_wins():
    p = compile_policy(
        BASE + 'predicates:\n  "*": {stakes: low}\n  "x.*": {stakes: high}\n'
        '  "x.y.*": {stakes: low}\n  "x.y.z": {stakes: high}\n'
    )
    assert p.rule_for("x.y.z").pattern == "x.y.z"
    assert p.rule_for("x.y.w").pattern == "x.y.*"
    assert p.rule_for("x.q").pattern == "x.*"
    assert p.rule_for("other").pattern == "*"


def test_wildcard_matches_deeper_segments_but_not_the_bare_prefix():
    p = compile_policy(BASE + 'predicates:\n  "price.*": {}\n')
    assert p.rule_for("price.a.b.c").pattern == "price.*"
    assert p.rule_for("price").pattern == DEFAULTS_PATTERN
    assert p.rule_for("pricelist.a").pattern == DEFAULTS_PATTERN


def test_authority_map_replaces_default_tiers():
    p = compile_policy(BASE + 'predicates:\n  "deal.*": {authority: {b: 100}}\n')
    assert p.tier("b", "deal.stage") == 100
    assert p.tier("a", "deal.stage") is None  # unlisted → ineligible
    assert p.tier("a", "other.thing") == 10  # default tier elsewhere


def test_propose_only_and_unknown_sources_are_ineligible():
    p = compile_policy(BASE)
    assert p.tier("bot", "x") is None
    assert p.tier("ghost", "x") is None


@pytest.mark.parametrize(
    "body, message",
    [
        ('predicates:\n  "x.*": {}\n  "x.*": {}\n', "duplicate key"),
        ('predicates:\n  "x.*": {require_aproval: true}\n', "Extra inputs"),
        ('predicates:\n  "x.*.y": {}\n', "bad predicate pattern"),
        ('predicates:\n  "x.*": {authority: {ghost: 5}}\n', "unknown source"),
        ('predicates:\n  "x.*": {authority: {bot: 5}}\n', "propose_only"),
        ('predicates:\n  "x.*": {authority: {}}\n', "at least one source"),
        ('predicates:\n  "x.*": {stakes: medium}\n', "stakes"),
    ],
)
def test_invalid_policies_are_rejected(body, message):
    with pytest.raises(PolicyError, match=message):
        compile_policy(BASE + body)


def test_bad_duration_and_version_are_rejected():
    with pytest.raises(PolicyError, match="duration"):
        compile_policy("policy_version: 1\nsources:\n  a: {tier: 1, max_age: soon}\n")
    with pytest.raises(PolicyError, match="policy_version"):
        compile_policy("policy_version: 0\nsources:\n  a: {tier: 1}\n")
