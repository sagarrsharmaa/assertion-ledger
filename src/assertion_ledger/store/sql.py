"""SQLStore: reads and writes the tables. No business rules here; those live in the Ledger."""

import json
from datetime import datetime

from sqlalchemy import Engine, create_engine, event, func, insert, select, update
from sqlalchemy.engine import Row

from assertion_ledger.models import Approval, Assertion, Conflict, Evidence, Retraction
from assertion_ledger.store import tables as t


def _enable_sqlite_foreign_keys(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):  # noqa: ANN001
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def _row_to_assertion(row: Row) -> Assertion:
    m = row._mapping
    return Assertion(
        id=m["id"],
        subject=m["subject_id"],
        predicate=m["predicate"],
        value=json.loads(m["value_json"]),
        source=m["source"],
        source_ref=m["source_ref"],
        evidence=Evidence(**json.loads(m["evidence_json"])) if m["evidence_json"] else None,
        effective_from=m["effective_from"],
        effective_to=m["effective_to"],
        observed_at=m["observed_at"],
        recorded_at=m["recorded_at"],
        asserted_by=m["asserted_by"],
        supersedes_id=m["supersedes_id"],
    )


def _row_to_conflict(row: Row) -> Conflict:
    m = row._mapping
    return Conflict(
        id=m["id"],
        subject=m["subject_id"],
        predicate=m["predicate"],
        candidate_ids=tuple(json.loads(m["candidate_ids_json"])),
        status=m["status"],
        opened_at=m["opened_at"],
        resolved_at=m["resolved_at"],
        resolution_approval_id=m["resolution_approval_id"],
    )


def _row_to_approval(row: Row) -> Approval:
    m = row._mapping
    return Approval(
        id=m["id"],
        chosen_assertion_id=m["chosen_assertion_id"],
        covered_assertion_ids=tuple(json.loads(m["covered_ids_json"])),
        approved_by=m["approved_by"],
        rationale=m["rationale"],
        recorded_at=m["recorded_at"],
        conflict_id=m["conflict_id"],
    )


class SQLStore:
    def __init__(self, url: str = "sqlite:///ledger.db"):
        self.engine = create_engine(url)
        if self.engine.dialect.name == "sqlite":
            _enable_sqlite_foreign_keys(self.engine)
        t.metadata.create_all(self.engine)

    # ── sources ──
    def upsert_source(self, name: str, type_: str | None, description: str | None, now: datetime):
        with self.engine.begin() as c:
            exists = c.execute(select(t.sources.c.name).where(t.sources.c.name == name)).first()
            if exists:
                c.execute(
                    update(t.sources)
                    .where(t.sources.c.name == name)
                    .values(type=type_, description=description)
                )
            else:
                c.execute(
                    insert(t.sources).values(
                        name=name, type=type_, description=description, created_at=now
                    )
                )

    def source_exists(self, name: str) -> bool:
        with self.engine.connect() as c:
            return (
                c.execute(select(t.sources.c.name).where(t.sources.c.name == name)).first()
                is not None
            )

    # ── subjects and aliases ──
    def ensure_subject(self, subject_id: str, display_name: str | None, now: datetime) -> None:
        with self.engine.begin() as c:
            if c.execute(select(t.subjects.c.id).where(t.subjects.c.id == subject_id)).first():
                return
            c.execute(
                insert(t.subjects).values(
                    id=subject_id,
                    type=subject_id.split(":", 1)[0],
                    display_name=display_name,
                    created_at=now,
                )
            )

    def subject_exists(self, subject_id: str) -> bool:
        with self.engine.connect() as c:
            return (
                c.execute(select(t.subjects.c.id).where(t.subjects.c.id == subject_id)).first()
                is not None
            )

    def add_alias(
        self,
        subject_id: str,
        alias: str,
        kind: str,
        source: str | None,
        approved_by: str | None,
        now: datetime,
    ) -> None:
        with self.engine.begin() as c:
            dupe = c.execute(
                select(t.subject_aliases.c.id).where(
                    t.subject_aliases.c.subject_id == subject_id,
                    t.subject_aliases.c.alias == alias,
                    t.subject_aliases.c.alias_kind == kind,
                    t.subject_aliases.c.source.is_(None)
                    if source is None
                    else t.subject_aliases.c.source == source,
                )
            ).first()
            if dupe:
                return
            c.execute(
                insert(t.subject_aliases).values(
                    subject_id=subject_id,
                    alias=alias,
                    alias_kind=kind,
                    source=source,
                    approved_by=approved_by,
                    created_at=now,
                )
            )

    def subjects_for_alias(self, alias: str) -> list[str]:
        """Subjects with this exact alias or display name (a display name counts as an alias)."""
        with self.engine.connect() as c:
            aliased = c.execute(
                select(t.subject_aliases.c.subject_id).where(t.subject_aliases.c.alias == alias)
            ).all()
            named = c.execute(
                select(t.subjects.c.id).where(t.subjects.c.display_name == alias)
            ).all()
        return sorted({r[0] for r in aliased} | {r[0] for r in named})

    def name_index(self) -> list[tuple[str, str]]:
        """(name, subject_id) for every canonical id, display name and alias."""
        with self.engine.connect() as c:
            subjects = c.execute(select(t.subjects.c.id, t.subjects.c.display_name)).all()
            aliases = c.execute(
                select(t.subject_aliases.c.alias, t.subject_aliases.c.subject_id)
            ).all()
        out = [(sid, sid) for sid, _ in subjects]
        out += [(name, sid) for sid, name in subjects if name]
        out += [(alias, sid) for alias, sid in aliases]
        return out

    def known_names(self) -> list[str]:
        """Display names and name aliases (not external ids): the extractor's subject hint."""
        with self.engine.connect() as c:
            shown = c.execute(
                select(t.subjects.c.display_name).where(t.subjects.c.display_name.is_not(None))
            ).all()
            aliases = c.execute(
                select(t.subject_aliases.c.alias).where(t.subject_aliases.c.alias_kind == "name")
            ).all()
        return sorted({r[0] for r in shown} | {r[0] for r in aliases})

    # ── assertions, retractions, approvals ──
    def assertions_with_ref_containing(self, fragment: str) -> list[Assertion]:
        """Assertions whose source_ref contains `fragment` (case-insensitive). A coarse SQL
        filter; callers match identifiers exactly with ingest.quotes.ref_matches."""
        with self.engine.connect() as c:
            rows = c.execute(
                select(t.assertions)
                .where(t.assertions.c.source_ref.icontains(fragment, autoescape=True))
                .order_by(t.assertions.c.recorded_at, t.assertions.c.id)
            ).all()
        return [_row_to_assertion(r) for r in rows]

    def insert_assertions(self, items: list[Assertion]) -> None:
        if not items:
            return
        with self.engine.begin() as c:
            c.execute(
                insert(t.assertions),
                [
                    {
                        "id": a.id,
                        "subject_id": a.subject,
                        "predicate": a.predicate,
                        "value_json": json.dumps(a.value, ensure_ascii=False),
                        "source": a.source,
                        "source_ref": a.source_ref,
                        "evidence_json": a.evidence.model_dump_json(exclude_none=True)
                        if a.evidence
                        else None,
                        "effective_from": a.effective_from,
                        "effective_to": a.effective_to,
                        "observed_at": a.observed_at,
                        "recorded_at": a.recorded_at,
                        "asserted_by": a.asserted_by,
                        "supersedes_id": a.supersedes_id,
                    }
                    for a in items
                ],
            )

    def assertions_from_sources(self, sources: list[str]) -> list[Assertion]:
        if not sources:
            return []
        with self.engine.connect() as c:
            rows = c.execute(
                select(t.assertions)
                .where(t.assertions.c.source.in_(sources))
                .order_by(t.assertions.c.recorded_at, t.assertions.c.id)
            ).all()
        return [_row_to_assertion(r) for r in rows]

    def get_assertion(self, assertion_id: str) -> Assertion | None:
        with self.engine.connect() as c:
            row = c.execute(select(t.assertions).where(t.assertions.c.id == assertion_id)).first()
        return _row_to_assertion(row) if row else None

    def assertions_for(self, subject: str, predicate: str) -> list[Assertion]:
        with self.engine.connect() as c:
            rows = c.execute(
                select(t.assertions)
                .where(t.assertions.c.subject_id == subject, t.assertions.c.predicate == predicate)
                .order_by(t.assertions.c.recorded_at, t.assertions.c.id)
            ).all()
        return [_row_to_assertion(r) for r in rows]

    def insert_retraction(self, r: Retraction) -> None:
        with self.engine.begin() as c:
            c.execute(insert(t.retractions).values(**r.model_dump()))

    def retractions_for(self, assertion_ids: list[str]) -> list[Retraction]:
        if not assertion_ids:
            return []
        with self.engine.connect() as c:
            rows = c.execute(
                select(t.retractions).where(t.retractions.c.assertion_id.in_(assertion_ids))
            ).all()
        return [Retraction(**dict(r._mapping)) for r in rows]

    def insert_approval(self, ap: Approval) -> None:
        with self.engine.begin() as c:
            c.execute(
                insert(t.approvals).values(
                    id=ap.id,
                    conflict_id=ap.conflict_id,
                    chosen_assertion_id=ap.chosen_assertion_id,
                    covered_ids_json=json.dumps(list(ap.covered_assertion_ids)),
                    approved_by=ap.approved_by,
                    rationale=ap.rationale,
                    recorded_at=ap.recorded_at,
                )
            )

    def approvals_for(self, assertion_ids: list[str]) -> list[Approval]:
        if not assertion_ids:
            return []
        with self.engine.connect() as c:
            rows = c.execute(
                select(t.approvals).where(t.approvals.c.chosen_assertion_id.in_(assertion_ids))
            ).all()
        return [_row_to_approval(r) for r in rows]

    # ── policies ──
    def insert_policy(self, version: int, yaml_text: str, activated_at: datetime, by: str) -> None:
        with self.engine.begin() as c:
            c.execute(
                insert(t.policies).values(
                    version=version, yaml_text=yaml_text, activated_at=activated_at, activated_by=by
                )
            )

    def max_policy_version(self) -> int:
        with self.engine.connect() as c:
            return c.execute(select(func.max(t.policies.c.version))).scalar() or 0

    def policy_active_at(self, at: datetime) -> tuple[int, str] | None:
        """The policy whose activation is the latest one at or before `at`."""
        with self.engine.connect() as c:
            row = c.execute(
                select(t.policies.c.version, t.policies.c.yaml_text)
                .where(t.policies.c.activated_at <= at)
                .order_by(t.policies.c.activated_at.desc(), t.policies.c.version.desc())
                .limit(1)
            ).first()
        return (row[0], row[1]) if row else None

    def policy_text(self, version: int) -> str | None:
        with self.engine.connect() as c:
            return c.execute(
                select(t.policies.c.yaml_text).where(t.policies.c.version == version)
            ).scalar()

    # ── conflicts ──
    def insert_conflict(self, conflict: Conflict) -> None:
        with self.engine.begin() as c:
            c.execute(
                insert(t.conflicts).values(
                    id=conflict.id,
                    subject_id=conflict.subject,
                    predicate=conflict.predicate,
                    candidate_ids_json=json.dumps(list(conflict.candidate_ids)),
                    status=conflict.status,
                    opened_at=conflict.opened_at,
                    resolved_at=conflict.resolved_at,
                    resolution_approval_id=conflict.resolution_approval_id,
                )
            )

    def set_conflict_status(
        self,
        conflict_id: str,
        status: str,
        resolved_at: datetime | None,
        approval_id: str | None = None,
    ) -> None:
        with self.engine.begin() as c:
            c.execute(
                update(t.conflicts)
                .where(t.conflicts.c.id == conflict_id)
                .values(status=status, resolved_at=resolved_at, resolution_approval_id=approval_id)
            )

    def get_conflict(self, conflict_id: str) -> Conflict | None:
        with self.engine.connect() as c:
            row = c.execute(select(t.conflicts).where(t.conflicts.c.id == conflict_id)).first()
        return _row_to_conflict(row) if row else None

    def list_conflicts(
        self, status: str | None = "open", subject: str | None = None, predicate: str | None = None
    ) -> list[Conflict]:
        q = select(t.conflicts).order_by(t.conflicts.c.opened_at, t.conflicts.c.id)
        if status is not None:
            q = q.where(t.conflicts.c.status == status)
        if subject is not None:
            q = q.where(t.conflicts.c.subject_id == subject)
        if predicate is not None:
            q = q.where(t.conflicts.c.predicate == predicate)
        with self.engine.connect() as c:
            return [_row_to_conflict(r) for r in c.execute(q).all()]

    # ── audit log and listings ──
    def log_resolution(self, **values: object) -> None:
        with self.engine.begin() as c:
            c.execute(insert(t.resolution_log).values(**values))

    def count_resolution_log(self) -> int:
        with self.engine.connect() as c:
            return c.execute(select(func.count()).select_from(t.resolution_log)).scalar() or 0

    def subject_predicate_pairs(self) -> list[tuple[str, str]]:
        with self.engine.connect() as c:
            rows = c.execute(
                select(t.assertions.c.subject_id, t.assertions.c.predicate)
                .distinct()
                .order_by(t.assertions.c.subject_id, t.assertions.c.predicate)
            ).all()
        return [(r[0], r[1]) for r in rows]
