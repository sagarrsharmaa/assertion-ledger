"""Policy file schema, validated with Pydantic.

`extra="forbid"` everywhere: a typo such as `require_aproval` is an error, not a
silently ignored key. A policy that loads is a policy that means what it says.
"""

import re
from datetime import timedelta
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from assertion_ledger._time import parse_duration

# Patterns: an exact predicate ("deal.stage"), a trailing wildcard ("price.*"), or "*".
# Wildcards are only allowed as the LAST segment. That keeps "most specific wins"
# unambiguous: two different patterns can never be equally specific AND both match.
PATTERN_RE = re.compile(r"^(\*|[a-z0-9_-]+(\.[a-z0-9_-]+)*(\.\*)?)$")
SOURCE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class Stakes(StrEnum):
    HIGH = "high"  # never guess: unresolved means CONFLICT / STALE / PENDING_APPROVAL
    LOW = "low"  # may return a best guess, flagged with a warning


class TieBreak(StrEnum):
    NONE = "none"  # same-tier disagreement is a CONFLICT
    LATEST_OBSERVED = "latest_observed"  # newest statement wins within the top tier
    LATEST_EFFECTIVE = "latest_effective"  # latest effective_from wins within the top tier


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceConfig(_Strict):
    tier: int = Field(ge=0)
    max_age: timedelta | None = None  # older than this (relative to as_of) = stale
    propose_only: bool = False  # e.g. agents: may propose, never win
    type: str | None = None
    description: str | None = None

    @field_validator("max_age", mode="before")
    @classmethod
    def _duration(cls, v: object) -> object:
        return parse_duration(v) if isinstance(v, str | int | float) else v


class Equivalence(_Strict):
    money_tolerance: float = Field(default=0, ge=0)  # numbers within this are "the same value"


class PredicateRule(_Strict):
    stakes: Stakes | None = None  # None = inherit `defaults.stakes`
    tie_break: TieBreak = TieBreak.NONE
    equivalence: Equivalence = Field(default_factory=Equivalence)
    drift_findings: bool = True
    require_approval: bool = False
    # ADR-013: if present, REPLACES the default tiers for this predicate.
    # Sources not listed are ineligible here (they can't win; they still feed drift findings).
    authority: dict[str, int] | None = None

    @field_validator("authority")
    @classmethod
    def _authority(cls, v: dict[str, int] | None) -> dict[str, int] | None:
        if v is None:
            return v
        if not v:
            raise ValueError("authority map must list at least one source (or be omitted)")
        bad = {s: t for s, t in v.items() if t < 0}
        if bad:
            raise ValueError(f"tiers must be >= 0: {bad}")
        return v


class Defaults(_Strict):
    stakes: Stakes = Stakes.HIGH  # unknown predicates fail closed


class Policy(_Strict):
    policy_version: int = Field(ge=1)
    sources: dict[str, SourceConfig]
    predicates: dict[str, PredicateRule] = Field(default_factory=dict)
    defaults: Defaults = Field(default_factory=Defaults)

    @model_validator(mode="after")
    def _cross_checks(self) -> "Policy":
        errors: list[str] = []
        for name in self.sources:
            if not SOURCE_NAME_RE.match(name):
                errors.append(f"source name must be lowercase snake_case: {name!r}")
        for pattern, rule in self.predicates.items():
            if not PATTERN_RE.match(pattern):
                errors.append(
                    f"bad predicate pattern {pattern!r}: use 'a.b', 'a.*' or '*' "
                    "(wildcard only as the last segment)"
                )
            for source in rule.authority or {}:
                if source not in self.sources:
                    errors.append(f"{pattern}: authority lists unknown source {source!r}")
                elif self.sources[source].propose_only:
                    errors.append(
                        f"{pattern}: {source!r} is propose_only, so it can't hold authority"
                    )
        if errors:
            raise ValueError("; ".join(errors))
        return self
