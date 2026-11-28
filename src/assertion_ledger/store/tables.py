"""SQL schema, written with SQLAlchemy Core so it runs on SQLite and Postgres.

Append-only: assertions, retractions and approvals are INSERTed, never UPDATEd.
Conflicts are the one mutable table, because they are workflow state (open → resolved).
Tiers are NOT stored here: they live in the policy (ADR-010), so re-tiering needs no migration.
"""

from datetime import UTC, datetime

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator[datetime]):
    """Stores naive UTC (portable), always returns timezone-aware UTC."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: object) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: object) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


metadata = MetaData()

sources = Table(
    "sources",
    metadata,
    Column("name", String(100), primary_key=True),
    Column("type", String(50)),
    Column("description", Text),
    Column("created_at", UTCDateTime, nullable=False),
)

subjects = Table(
    "subjects",
    metadata,
    Column("id", String(255), primary_key=True),  # canonical id, e.g. customer:acme
    Column("type", String(50), nullable=False),
    Column("display_name", String(255)),
    Column("created_at", UTCDateTime, nullable=False),
)

subject_aliases = Table(
    "subject_aliases",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("subject_id", String(255), ForeignKey("subjects.id"), nullable=False),
    Column("alias", String(255), nullable=False),
    Column("alias_kind", String(20), nullable=False),  # external_id | name
    Column("source", String(100), ForeignKey("sources.name")),
    Column("approved_by", String(255)),
    Column("created_at", UTCDateTime, nullable=False),
    UniqueConstraint("subject_id", "alias", "alias_kind", "source", name="uq_alias"),
    Index("ix_alias", "alias"),
)

assertions = Table(
    "assertions",
    metadata,
    Column("id", String(40), primary_key=True),
    Column("subject_id", String(255), ForeignKey("subjects.id"), nullable=False),
    Column("predicate", String(255), nullable=False),
    Column("value_json", Text, nullable=False),
    Column("source", String(100), ForeignKey("sources.name"), nullable=False),
    Column("source_ref", String(500)),
    Column("evidence_json", Text),
    Column("effective_from", UTCDateTime),
    Column("effective_to", UTCDateTime),
    Column("observed_at", UTCDateTime, nullable=False),
    Column("recorded_at", UTCDateTime, nullable=False),
    Column("asserted_by", String(255), nullable=False),
    Column("supersedes_id", String(40), ForeignKey("assertions.id")),
    Index("ix_assertions_subject_predicate", "subject_id", "predicate"),
    Index("ix_assertions_recorded_at", "recorded_at"),
)

retractions = Table(
    "retractions",
    metadata,
    Column("id", String(40), primary_key=True),
    Column("assertion_id", String(40), ForeignKey("assertions.id"), nullable=False, unique=True),
    Column("reason", Text, nullable=False),
    Column("retracted_by", String(255), nullable=False),
    Column("recorded_at", UTCDateTime, nullable=False),
)

policies = Table(
    "policies",
    metadata,
    Column("version", Integer, primary_key=True, autoincrement=False),
    Column("yaml_text", Text, nullable=False),
    Column("activated_at", UTCDateTime, nullable=False),
    Column("activated_by", String(255), nullable=False),
)

approvals = Table(
    "approvals",
    metadata,
    Column("id", String(40), primary_key=True),
    Column("conflict_id", String(40)),
    Column("chosen_assertion_id", String(40), ForeignKey("assertions.id"), nullable=False),
    Column("covered_ids_json", Text, nullable=False),
    Column("approved_by", String(255), nullable=False),
    Column("rationale", Text, nullable=False),
    Column("recorded_at", UTCDateTime, nullable=False),
    Index("ix_approvals_chosen", "chosen_assertion_id"),
)

conflicts = Table(
    "conflicts",
    metadata,
    Column("id", String(40), primary_key=True),
    Column("subject_id", String(255), nullable=False),
    Column("predicate", String(255), nullable=False),
    Column("candidate_ids_json", Text, nullable=False),
    Column("status", String(20), nullable=False),  # open | resolved | superseded | obsolete
    Column("opened_at", UTCDateTime, nullable=False),
    Column("resolved_at", UTCDateTime),
    Column("resolution_approval_id", String(40)),
    Index("ix_conflicts_status", "status"),
)

resolution_log = Table(
    "resolution_log",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("subject_id", String(255), nullable=False),
    Column("predicate", String(255), nullable=False),
    Column("as_of", UTCDateTime, nullable=False),
    Column("known_at", UTCDateTime, nullable=False),
    Column("policy_version", Integer, nullable=False),
    Column("status", String(30), nullable=False),
    Column("result_hash", String(64), nullable=False),
    Column("caller", String(255), nullable=False),
    Column("created_at", UTCDateTime, nullable=False),
)
