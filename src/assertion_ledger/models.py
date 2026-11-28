"""Core data types. Pure data: no database, no I/O.

Every model is frozen. Facts are never edited in place; a correction is a new
record (an Assertion or a Retraction). That is what makes audit replay possible:
"what did the ledger believe on 2026-11-18?" has a stable answer.
"""

import re
import secrets
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from assertion_ledger._time import ensure_utc

# A predicate is a lowercase dotted name: "price.enterprise.monthly_inr".
PREDICATE_RE = re.compile(r"^[a-z0-9_-]+(\.[a-z0-9_-]+)*$")
# A canonical subject id is "type:key": "customer:acme", "policy:travel".
SUBJECT_RE = re.compile(r"^[a-z][a-z0-9_]*:\S+$")


def new_id(prefix: str) -> str:
    """Short random id with a readable prefix: as_3f9c0a1b2d4e5f60."""
    return f"{prefix}_{secrets.token_hex(8)}"


class Status(StrEnum):
    RESOLVED = "RESOLVED"
    CONFLICT = "CONFLICT"
    UNKNOWN = "UNKNOWN"
    STALE = "STALE"
    PENDING_APPROVAL = "PENDING_APPROVAL"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Evidence(_Frozen):
    """Where in the source the claim comes from."""

    quote: str | None = None
    span: tuple[int, int] | None = None  # character offsets of the quote in the source text
    page: int | None = None
    url: str | None = None
    note: str | None = None


class Assertion(_Frozen):
    """One source's claim that a subject's predicate has a value, over a time range.

    Valid time is the half-open range [effective_from, effective_to): `None` for
    effective_from means "since forever", `None` for effective_to means "open-ended".
    """

    # Length limits match the SQL columns, so SQLite (which ignores VARCHAR lengths) and
    # Postgres (which enforces them) reject the same input with the same error.
    id: str
    subject: str = Field(max_length=255)
    predicate: str = Field(max_length=255)
    value: JsonValue
    source: str = Field(max_length=100)
    source_ref: str | None = Field(default=None, max_length=500)
    evidence: Evidence | None = None
    effective_from: datetime | None = None
    effective_to: datetime | None = None
    observed_at: datetime  # when the source made the statement
    recorded_at: datetime  # when the ledger learned it (transaction time)
    asserted_by: str = Field(default="unknown", max_length=255)  # mapper:/extractor:/agent:/human:
    supersedes_id: str | None = None  # explicit "this replaces assertion X"

    @field_validator("effective_from", "effective_to", "observed_at", "recorded_at")
    @classmethod
    def _utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v) if v is not None else None

    @field_validator("predicate")
    @classmethod
    def _predicate(cls, v: str) -> str:
        if not PREDICATE_RE.match(v):
            raise ValueError(f"predicate must be lowercase dotted, like 'price.monthly': {v!r}")
        return v

    @field_validator("subject")
    @classmethod
    def _subject(cls, v: str) -> str:
        if not SUBJECT_RE.match(v):
            raise ValueError(f"subject must look like 'type:key', e.g. 'customer:acme': {v!r}")
        return v

    @model_validator(mode="after")
    def _range(self) -> "Assertion":
        if self.effective_from and self.effective_to and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be after effective_from")
        return self


class Retraction(_Frozen):
    """Withdraws an assertion from `recorded_at` onwards. The assertion row stays."""

    id: str
    assertion_id: str
    reason: str
    retracted_by: str
    recorded_at: datetime

    @field_validator("recorded_at")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return ensure_utc(v)


class Approval(_Frozen):
    """A human decision, recorded at `recorded_at`.

    Two uses:
    - settling a conflict: `covered_assertion_ids` are the candidates the human saw,
      `chosen_assertion_id` is the winner they picked;
    - approving a single assertion for a `require_approval` predicate.
    """

    id: str
    chosen_assertion_id: str
    covered_assertion_ids: tuple[str, ...]
    approved_by: str
    rationale: str
    recorded_at: datetime
    conflict_id: str | None = None

    @field_validator("recorded_at")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return ensure_utc(v)


class Conflict(_Frozen):
    """An inbox item: top-authority sources disagree and no rule may pick a winner."""

    id: str
    subject: str
    predicate: str
    candidate_ids: tuple[str, ...]
    status: Literal["open", "resolved", "superseded", "obsolete"]
    opened_at: datetime
    resolved_at: datetime | None = None
    resolution_approval_id: str | None = None


class CandidateView(_Frozen):
    """An assertion as shown in a Resolution, with its tier and why it won or lost."""

    assertion_id: str
    source: str
    tier: int | None  # None = the source has no authority for this predicate
    value: JsonValue
    source_ref: str | None = None
    evidence: Evidence | None = None
    effective_from: datetime | None = None
    effective_to: datetime | None = None
    observed_at: datetime
    recorded_at: datetime
    reason: str | None = None


class DriftFinding(_Frozen):
    """A non-winning source disagrees with the winner: a data-hygiene signal."""

    source: str
    assertion_id: str
    value: JsonValue
    winner_assertion_id: str
    winner_source: str
    lower_tier_is_newer: bool  # True can mean an amendment that hasn't been ingested yet
    message: str


class Resolution(_Frozen):
    """The resolver's answer. Only RESOLVED carries a `value`."""

    subject: str
    predicate: str
    as_of: datetime
    known_at: datetime
    status: Status
    value: JsonValue = None
    winner: CandidateView | None = None
    candidates: tuple[
        CandidateView, ...
    ] = ()  # CONFLICT: the disagreeing ones; STALE: the old ones
    overridden: tuple[CandidateView, ...] = ()  # applicable but lost (lower tier, stale, ...)
    excluded: tuple[
        CandidateView, ...
    ] = ()  # not applicable (retracted, not effective, superseded)
    drift_findings: tuple[DriftFinding, ...] = ()
    warnings: tuple[str, ...] = ()
    best_guess_from: Status | None = (
        None  # set when a low-stakes rule turned e.g. CONFLICT into a guess
    )
    policy_version: int
    rule: str  # the policy pattern that governed this predicate, or "<defaults>"
    trace: tuple[str, ...]


class HistoryEvent(_Frozen):
    """One entry in a fact's timeline, ordered by when the ledger learned it."""

    kind: Literal["asserted", "retracted", "approved"]
    at: datetime
    assertion_id: str
    source: str | None = None
    value: JsonValue = None
    detail: str = ""
