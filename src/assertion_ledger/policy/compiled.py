"""A validated policy turned into fast, answer-a-question lookups.

The resolver asks the policy three things, and only these:
  - which rule governs this predicate?       rule_for("price.enterprise.monthly_inr")
  - what tier does this source have here?    eligibility("slack", predicate)
  - when do this source's claims go stale?   max_age("slack")
"""

from dataclasses import dataclass, field
from datetime import timedelta
from functools import lru_cache

from assertion_ledger.policy.schema import Policy, Stakes, TieBreak

DEFAULTS_PATTERN = "<defaults>"


@dataclass(frozen=True)
class EffectiveRule:
    """The rule that applies to one predicate, with defaults filled in."""

    pattern: str
    stakes: Stakes
    tie_break: TieBreak
    money_tolerance: float
    drift_findings: bool
    require_approval: bool
    authority: dict[str, int] | None = field(default=None, hash=False)


class CompiledPolicy:
    def __init__(self, policy: Policy):
        self.policy = policy
        self.version = policy.policy_version
        self._exact: dict[str, str] = {}
        self._prefixes: list[tuple[str, str]] = []  # (prefix incl. trailing dot, pattern)
        self._catch_all: str | None = None
        for pattern in policy.predicates:
            if pattern == "*":
                self._catch_all = pattern
            elif pattern.endswith(".*"):
                self._prefixes.append((pattern[:-1], pattern))
            else:
                self._exact[pattern] = pattern
        # Longest prefix first = most specific first.
        self._prefixes.sort(key=lambda p: len(p[0]), reverse=True)
        self.rule_for = lru_cache(maxsize=4096)(self._rule_for)

    def _rule_for(self, predicate: str) -> EffectiveRule:
        """Most specific matching pattern wins: exact > longest 'a.b.*' prefix > '*' > defaults."""
        pattern = self._exact.get(predicate)
        if pattern is None:
            pattern = next((pat for pre, pat in self._prefixes if predicate.startswith(pre)), None)
        if pattern is None:
            pattern = self._catch_all
        if pattern is None:
            return EffectiveRule(
                pattern=DEFAULTS_PATTERN,
                stakes=self.policy.defaults.stakes,
                tie_break=TieBreak.NONE,
                money_tolerance=0.0,
                drift_findings=True,
                require_approval=False,
            )
        rule = self.policy.predicates[pattern]
        return EffectiveRule(
            pattern=pattern,
            stakes=rule.stakes or self.policy.defaults.stakes,
            tie_break=rule.tie_break,
            money_tolerance=rule.equivalence.money_tolerance,
            drift_findings=rule.drift_findings,
            require_approval=rule.require_approval,
            authority=rule.authority,
        )

    def eligibility(self, source: str, predicate: str) -> tuple[int | None, str]:
        """(tier, explanation). Tier None means this source can't win for this predicate."""
        config = self.policy.sources.get(source)
        if config is None:
            return None, f"source {source!r} is not in policy v{self.version}"
        if config.propose_only:
            return None, f"source {source!r} is propose-only"
        rule = self.rule_for(predicate)
        if rule.authority is not None:
            if source not in rule.authority:
                return None, f"source {source!r} has no authority for {rule.pattern}"
            return rule.authority[source], f"tier {rule.authority[source]} via {rule.pattern}"
        return config.tier, f"default tier {config.tier}"

    def tier(self, source: str, predicate: str) -> int | None:
        return self.eligibility(source, predicate)[0]

    def max_age(self, source: str) -> timedelta | None:
        config = self.policy.sources.get(source)
        return config.max_age if config else None

    def is_propose_only(self, source: str) -> bool:
        config = self.policy.sources.get(source)
        return bool(config and config.propose_only)
