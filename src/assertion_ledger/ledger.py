"""The public facade: `Ledger`. Wires the store, policy, resolver and governance together.

    ledger = Ledger("sqlite:///ledger.db")
    ledger.activate_policy(template_text())
    ledger.assert_fact("customer:acme", "price.enterprise.monthly_inr", 89000,
                       source="signed_contracts", effective_from="2026-09-01")
    res = ledger.resolve("customer:acme", "price.enterprise.monthly_inr")
    print(ledger.explain("customer:acme", "price.enterprise.monthly_inr"))

The resolver itself is pure (resolver.py). Everything with side effects lives here:
reading the database, the clock, the audit log and the conflict inbox.
"""

import csv
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from pydantic import JsonValue, ValidationError

from assertion_ledger import governance, resolver
from assertion_ledger._time import ensure_utc, fmt_day, parse_datetime, utc_now
from assertion_ledger.entities import resolve_identity
from assertion_ledger.errors import LedgerError, PolicyError
from assertion_ledger.explain import format_resolution
from assertion_ledger.ingest import quotes
from assertion_ledger.ingest.extractor import (
    NOT_AUTHORIZED,
    REF_AMBIGUOUS,
    REF_UNMATCHED,
    Document,
    Extractor,
    Proposal,
    Rejection,
    VerifiedFact,
    VerifiedWithdrawal,
    Vocabulary,
    verify,
)
from assertion_ledger.ingest.mappers import load_mapping, map_rows
from assertion_ledger.models import (
    Approval,
    Assertion,
    Conflict,
    DriftFinding,
    Evidence,
    HistoryEvent,
    Resolution,
    Retraction,
    new_id,
)
from assertion_ledger.policy import CompiledPolicy, compile_policy, parse_policy, read_policy_text
from assertion_ledger.store.sql import SQLStore

TimeLike = str | date | datetime


def _time(value: TimeLike | None) -> datetime | None:
    return parse_datetime(value) if value is not None else None


@dataclass
class ImportResult:
    imported: int
    skipped: int
    aliases: int
    assertion_ids: list[str] = field(default_factory=list)


@dataclass
class DocumentIngest:
    """What happened to one document: what was written, and what was dropped and why."""

    assertions: list[Assertion] = field(default_factory=list)
    retractions: list[Retraction] = field(default_factory=list)
    rejected: list[Rejection] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    proposal: Proposal | None = None


class Ledger:
    def __init__(
        self, url: str = "sqlite:///ledger.db", *, clock: Callable[[], datetime] = utc_now
    ):
        self.store = SQLStore(url)
        self._clock = clock
        self._compiled: dict[int, CompiledPolicy] = {}

    def now(self) -> datetime:
        return ensure_utc(self._clock())

    # ───────────────────────── policy ─────────────────────────

    def activate_policy(self, policy: str | Path, *, activated_by: str = "api") -> int:
        """Validate and activate a policy (YAML text or a path). Versions must increase."""
        text = read_policy_text(policy)
        parsed = parse_policy(text)
        current = self.store.max_policy_version()
        if parsed.policy_version <= current:
            raise PolicyError(
                f"policy_version must be greater than {current} (got {parsed.policy_version}). "
                "Versions only go up, so audits can replay what an old policy decided."
            )
        now = self.now()
        for name, cfg in parsed.sources.items():
            self.store.upsert_source(name, cfg.type, cfg.description, now)
        self.store.insert_policy(parsed.policy_version, text, now, activated_by)
        return parsed.policy_version

    def policy_at(self, at: datetime | None = None) -> CompiledPolicy:
        """The policy that was active at `at` (default: now)."""
        at = ensure_utc(at) if at else self.now()
        found = self.store.policy_active_at(at)
        if found is None:
            raise PolicyError(
                f"no policy was active at {at:%Y-%m-%d %H:%M} UTC; activate one first"
            )
        version, text = found
        if version not in self._compiled:
            self._compiled[version] = compile_policy(text)
        return self._compiled[version]

    def register_source(
        self, name: str, *, type: str | None = None, description: str | None = None
    ):
        """Register a source not yet in any policy (it has no authority until it is)."""
        self.store.upsert_source(name, type, description, self.now())

    # ───────────────────────── subjects ─────────────────────────

    def add_subject(self, subject_id: str, *, display_name: str | None = None) -> None:
        self._check_subject(subject_id)
        if display_name is not None and len(display_name) > 255:
            raise LedgerError("display_name must be at most 255 characters")
        self.store.ensure_subject(subject_id, display_name, self.now())

    def add_alias(
        self,
        subject_id: str,
        alias: str,
        *,
        kind: str = "name",
        source: str | None = None,
        approved_by: str | None = None,
    ) -> None:
        if kind not in ("name", "external_id"):
            raise LedgerError("alias kind must be 'name' or 'external_id'")
        if not self.store.subject_exists(subject_id):
            raise LedgerError(f"unknown subject {subject_id!r}; add_subject() first")
        if source is not None and not self.store.source_exists(source):
            raise LedgerError(f"unknown source {source!r}")
        if not alias.strip() or len(alias.strip()) > 255:
            raise LedgerError("an alias must be 1 to 255 characters")
        self.store.add_alias(subject_id, alias.strip(), kind, source, approved_by, self.now())

    # ───────────────────────── writes (append-only) ─────────────────────────

    def assert_fact(
        self,
        subject: str,
        predicate: str,
        value: JsonValue,
        *,
        source: str,
        observed_at: TimeLike | None = None,
        effective_from: TimeLike | None = None,
        effective_to: TimeLike | None = None,
        source_ref: str | None = None,
        evidence: Evidence | dict | None = None,
        asserted_by: str = "api",
        supersedes_id: str | None = None,
    ) -> Assertion:
        """Record one source's claim. Never overwrites; corrections are retractions."""
        now = self.now()
        assertion = self._build(
            subject=subject,
            predicate=predicate,
            value=value,
            source=source,
            observed_at=_time(observed_at) or now,
            effective_from=_time(effective_from),
            effective_to=_time(effective_to),
            source_ref=source_ref,
            evidence=Evidence(**evidence) if isinstance(evidence, dict) else evidence,
            asserted_by=asserted_by,
            supersedes_id=supersedes_id,
            recorded_at=now,
        )
        self.store.ensure_subject(assertion.subject, None, now)
        self.store.insert_assertions([assertion])
        return assertion

    def retract(self, assertion_id: str, *, reason: str, retracted_by: str) -> Retraction:
        if self.store.get_assertion(assertion_id) is None:
            raise LedgerError(f"no assertion {assertion_id!r}")
        if self.store.retractions_for([assertion_id]):
            raise LedgerError(f"assertion {assertion_id} is already retracted")
        if not reason.strip() or not retracted_by.strip():
            raise LedgerError("a retraction needs a reason and who retracted it")
        retraction = Retraction(
            id=new_id("rt"),
            assertion_id=assertion_id,
            reason=reason,
            retracted_by=retracted_by,
            recorded_at=self.now(),
        )
        self.store.insert_retraction(retraction)
        return retraction

    def import_csv(self, csv_path: str | Path, mapping_path: str | Path) -> ImportResult:
        """Import a CSV export through a YAML mapping. All rows validate before any write."""
        mapping = load_mapping(mapping_path)
        if not self.store.source_exists(mapping.source):
            raise LedgerError(
                f"mapping source {mapping.source!r} is not registered; add it to the policy first"
            )
        with open(csv_path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            rows = list(reader)
            header = list(reader.fieldnames or [])
        mapped = map_rows(rows, header, mapping)
        now = self.now()
        asserted_by = mapping.asserted_by or f"mapper:{Path(mapping_path).stem}"
        built: list[Assertion] = []
        errors: list[str] = []
        for draft in mapped.assertions:
            try:
                built.append(
                    self._build(
                        subject=draft.subject,
                        predicate=draft.predicate,
                        value=draft.value,
                        source=mapping.source,
                        observed_at=draft.observed_at or now,
                        effective_from=draft.effective_from,
                        effective_to=draft.effective_to,
                        source_ref=draft.source_ref,
                        evidence=None,
                        asserted_by=asserted_by,
                        supersedes_id=None,
                        recorded_at=now,
                    )
                )
            except LedgerError as exc:
                errors.append(f"row {draft.row}: {exc}")
        if errors:
            raise LedgerError("nothing imported, fix these rows first: " + "; ".join(errors[:10]))
        for subject in sorted({a.subject for a in built} | {al.subject for al in mapped.aliases}):
            self.store.ensure_subject(subject, None, now)
        self.store.insert_assertions(built)
        for al in mapped.aliases:
            self.store.add_alias(al.subject, al.alias, al.kind, mapping.source, None, now)
        return ImportResult(
            imported=len(built),
            skipped=mapped.skipped,
            aliases=len(mapped.aliases),
            assertion_ids=[a.id for a in built],
        )

    # ───────────────────────── agent proposals (tier 0, inbox only) ─────────────────────────

    def propose(
        self,
        subject: str,
        predicate: str,
        value: JsonValue,
        *,
        proposed_by: str,
        evidence: Evidence | dict | None = None,
        source_ref: str | None = None,
    ) -> Assertion:
        """An agent's suggestion. It is stored under the policy's propose-only source (tier 0),
        so it can never win a resolution; it waits in `proposals()` for a human."""
        policy = self.policy_at(self.now())
        sources = [n for n, cfg in policy.policy.sources.items() if cfg.propose_only]
        if not sources:
            raise LedgerError(
                "the active policy has no propose_only source "
                "(e.g. agents: {tier: 0, propose_only: true}), so agents can't propose"
            )
        identity = resolve_identity(self.store, subject)
        if identity.subject_id is None:
            raise LedgerError(identity.note)
        return self.assert_fact(
            identity.subject_id,
            predicate,
            value,
            source=sources[0],
            evidence=evidence,
            source_ref=source_ref,
            asserted_by=f"agent:{proposed_by}",
        )

    def proposals(self) -> list[Assertion]:
        """Agent proposals still awaiting a human (not retracted)."""
        policy = self.policy_at(self.now())
        sources = [n for n, cfg in policy.policy.sources.items() if cfg.propose_only]
        return self._live(self.store.assertions_from_sources(sources))

    # ───────────────────────── documents (LLM extraction, ADR-019) ─────────────────────────

    def ingest_document(
        self,
        doc: Document,
        extractor: Extractor,
        *,
        subject_names: list[str] | None = None,
    ) -> DocumentIngest:
        """Extract facts from a document with an LLM, verify each one, write the survivors.

        Facts get the document's registered source, so its authority, whatever the text
        claims about itself. `subject_names` is a hint for the model (default: every
        display name and name alias); linking to a subject is deterministic either way.
        """
        self._require_source(doc.source)
        names = subject_names if subject_names is not None else self.store.known_names()
        proposal = extractor.propose(doc, names)
        return self.apply_extraction(
            doc, proposal, vocabulary=extractor.vocabulary, asserted_by=extractor.asserted_by
        )

    def apply_extraction(
        self,
        doc: Document,
        proposal: Proposal,
        *,
        vocabulary: Vocabulary,
        asserted_by: str = "extractor",
    ) -> DocumentIngest:
        """The deterministic half of ingest_document: verify a proposal, write what passes."""
        self._require_source(doc.source)
        if doc.subject is not None:
            self._check_subject(doc.subject)
        check = verify(proposal, doc, vocabulary, self.store.name_index())
        result = DocumentIngest(
            rejected=list(check.rejected), warnings=list(check.warnings), proposal=proposal
        )
        for fact in check.facts:
            supersedes_id = None
            if fact.supersedes_ref:
                supersedes_id, note = self._link_supersedes(fact, doc)
                if note:
                    result.warnings.append(f"fact {fact.index}: {note}")
            result.assertions.append(
                self.assert_fact(
                    fact.subject,
                    fact.predicate,
                    fact.value,
                    source=doc.source,
                    observed_at=doc.observed_at,
                    effective_from=fact.effective_from,
                    effective_to=fact.effective_to,
                    source_ref=doc.source_ref,
                    evidence=Evidence(quote=fact.quote, span=fact.span),
                    asserted_by=asserted_by,
                    supersedes_id=supersedes_id,
                )
            )
        for w in check.withdrawals:
            outcome = self._apply_withdrawal(w, doc, asserted_by)
            if isinstance(outcome, Rejection):
                result.rejected.append(outcome)
            else:
                result.retractions.extend(outcome)
        return result

    def _live(self, candidates: list[Assertion]) -> list[Assertion]:
        gone = {r.assertion_id for r in self.store.retractions_for([a.id for a in candidates])}
        return [a for a in candidates if a.id not in gone]

    def _link_supersedes(self, fact: VerifiedFact, doc: Document) -> tuple[str | None, str | None]:
        """'supersedes contract #935' -> the live assertion from contract #935 for the same
        subject and predicate. Whether that supersession is HONOURED is the resolver's call
        (ADR-014: only by a source of equal or higher tier)."""
        ref = fact.supersedes_ref or ""
        live = self._live(
            [
                a
                for a in self.store.assertions_for(fact.subject, fact.predicate)
                if a.source_ref != doc.source_ref and quotes.ref_matches(ref, a.source_ref)
            ]
        )
        if not live:
            return None, f"supersedes_ref {ref!r} matches no earlier record; stored without it"
        refs = sorted({a.source_ref or "" for a in live})
        if len(refs) > 1:
            return None, f"supersedes_ref {ref!r} matches {refs}; stored without it"
        return live[-1].id, None

    def _apply_withdrawal(
        self, w: VerifiedWithdrawal, doc: Document, asserted_by: str
    ) -> list[Retraction] | Rejection:
        """'amendment #2043-A was withdrawn' -> retract the live assertions from that
        document, if the withdrawing source has at least the same tier for each predicate."""
        item = {"ref": w.ref, "quote": w.quote}
        fragment = max(quotes.ref_ids(w.ref), key=len)
        live = self._live(
            [
                a
                for a in self.store.assertions_with_ref_containing(fragment)
                if a.source_ref != doc.source_ref and quotes.ref_matches(w.ref, a.source_ref)
            ]
        )
        if not live:
            return Rejection(
                "withdrawal", w.index, REF_UNMATCHED, f"no live record {w.ref!r}", item
            )
        if len({a.subject for a in live}) > 1 or len({a.source_ref for a in live}) > 1:
            return Rejection(
                "withdrawal", w.index, REF_AMBIGUOUS, f"{w.ref!r} matches several records", item
            )
        policy = self.policy_at(self.now())
        for a in live:
            mine, theirs = policy.tier(doc.source, a.predicate), policy.tier(a.source, a.predicate)
            if mine is None or (theirs is not None and mine < theirs):
                return Rejection(
                    "withdrawal",
                    w.index,
                    NOT_AUTHORIZED,
                    f"{doc.source} (tier {mine}) can't withdraw {a.source} (tier {theirs}) "
                    f"for {a.predicate}",
                    item,
                )
        return [
            self.retract(
                a.id,
                reason=f"withdrawn per {doc.source_ref or doc.source}: {w.quote}",
                retracted_by=asserted_by,
            )
            for a in live
        ]

    # ───────────────────────── reads ─────────────────────────

    def resolve(
        self,
        subject: str,
        predicate: str,
        *,
        as_of: TimeLike | None = None,
        known_at: TimeLike | None = None,
        record: bool = True,
        caller: str = "api",
    ) -> Resolution:
        """What is true for (subject, predicate)?

        as_of    — valid time (default: known_at). "What WAS the price on 1 Oct?"
        known_at — transaction time (default: now). "What did we BELIEVE on 18 Nov?"
        Replays (known_at given) use the policy that was active at known_at, and never
        touch the conflict inbox.
        """
        now = self.now()
        live = known_at is None
        known = _time(known_at) or now
        valid = _time(as_of) or known
        policy = self.policy_at(known)
        identity = resolve_identity(self.store, subject)
        if identity.subject_id is None:
            res = resolver.unknown_identity(
                subject=subject,
                predicate=predicate,
                policy=policy,
                as_of=valid,
                known_at=known,
                reason=identity.note,
            )
        else:
            assertions = self.store.assertions_for(identity.subject_id, predicate)
            ids = [a.id for a in assertions]
            res = resolver.resolve(
                subject=identity.subject_id,
                predicate=predicate,
                assertions=assertions,
                policy=policy,
                as_of=valid,
                known_at=known,
                retractions=self.store.retractions_for(ids),
                approvals=self.store.approvals_for(ids),
                identity_note=identity.note,
            )
        if record:
            self.store.log_resolution(
                subject_id=res.subject,
                predicate=res.predicate,
                as_of=res.as_of,
                known_at=res.known_at,
                policy_version=res.policy_version,
                status=res.status.value,
                result_hash=_result_hash(res),
                caller=caller,
                created_at=now,
            )
            if live and identity.subject_id is not None:
                governance.sync_inbox(self.store, res, now)
        return res

    def explain(self, subject: str, predicate: str, **kw: object) -> str:
        """Human-readable resolution with winner, losers, drift and the full trace."""
        return format_resolution(self.resolve(subject, predicate, record=False, **kw))  # type: ignore[arg-type]

    def history(self, subject: str, predicate: str) -> list[HistoryEvent]:
        """Everything the ledger ever learned about this fact, in the order it learned it."""
        identity = resolve_identity(self.store, subject)
        if identity.subject_id is None:
            raise LedgerError(identity.note)
        assertions = self.store.assertions_for(identity.subject_id, predicate)
        ids = [a.id for a in assertions]
        events = [
            HistoryEvent(
                kind="asserted",
                at=a.recorded_at,
                assertion_id=a.id,
                source=a.source,
                value=a.value,
                detail=f"effective {fmt_day(a.effective_from)}→{fmt_day(a.effective_to)}"
                + (f" · {a.source_ref}" if a.source_ref else "")
                + (f" · supersedes {a.supersedes_id}" if a.supersedes_id else ""),
            )
            for a in assertions
        ]
        events += [
            HistoryEvent(
                kind="retracted",
                at=r.recorded_at,
                assertion_id=r.assertion_id,
                detail=f"{r.retracted_by}: {r.reason}",
            )
            for r in self.store.retractions_for(ids)
        ]
        events += [
            HistoryEvent(
                kind="approved",
                at=ap.recorded_at,
                assertion_id=ap.chosen_assertion_id,
                detail=f"{ap.approved_by}: {ap.rationale}",
            )
            for ap in self.store.approvals_for(ids)
        ]
        order = {"asserted": 0, "retracted": 1, "approved": 2}
        return sorted(events, key=lambda e: (e.at, order[e.kind], e.assertion_id))

    def conflicts(self, status: str = "open") -> list[Conflict]:
        return self.store.list_conflicts(None if status == "all" else status)

    def drift_report(self, *, as_of: TimeLike | None = None) -> list[tuple[str, str, DriftFinding]]:
        """Every place a lower-authority system disagrees with the resolved winner."""
        report: list[tuple[str, str, DriftFinding]] = []
        for subject, predicate in self.store.subject_predicate_pairs():
            res = self.resolve(subject, predicate, as_of=as_of, record=False)
            report += [(subject, predicate, f) for f in res.drift_findings]
        return report

    # ───────────────────────── governance ─────────────────────────

    def approve(
        self, conflict_id: str, chosen_assertion_id: str, *, approved_by: str, rationale: str
    ) -> Approval:
        """Settle an open conflict by choosing one of its candidates."""
        return governance.settle_conflict(
            self.store,
            conflict_id,
            chosen_assertion_id,
            approved_by=approved_by,
            rationale=rationale,
            now=self.now(),
        )

    def approve_assertion(self, assertion_id: str, *, approved_by: str, rationale: str) -> Approval:
        """Approve one assertion (for predicates whose rule says require_approval)."""
        return governance.approve_assertion(
            self.store, assertion_id, approved_by=approved_by, rationale=rationale, now=self.now()
        )

    # ───────────────────────── internals ─────────────────────────

    def _require_source(self, source: str) -> None:
        if not self.store.source_exists(source):
            raise LedgerError(
                f"unknown source {source!r}; register it in the policy (or register_source) first"
            )

    def _check_subject(self, subject: str) -> None:
        try:
            Assertion.model_validate(
                {
                    "id": "x",
                    "subject": subject,
                    "predicate": "x",
                    "value": None,
                    "source": "x",
                    "observed_at": self.now(),
                    "recorded_at": self.now(),
                }
            )
        except ValidationError as exc:
            raise LedgerError(exc.errors()[0]["msg"]) from exc

    def _build(self, *, supersedes_id: str | None, **fields: object) -> Assertion:
        source = fields["source"]
        if not self.store.source_exists(str(source)):
            raise LedgerError(
                f"unknown source {source!r}; register it in the policy (or register_source) first"
            )
        if supersedes_id is not None:
            target = self.store.get_assertion(supersedes_id)
            if target is None:
                raise LedgerError(f"supersedes_id {supersedes_id!r} does not exist")
            if (target.subject, target.predicate) != (fields["subject"], fields["predicate"]):
                raise LedgerError(
                    "an assertion can only supersede one about the same subject and predicate"
                )
        try:
            return Assertion(id=new_id("as"), supersedes_id=supersedes_id, **fields)  # type: ignore[arg-type]
        except ValidationError as exc:
            raise LedgerError("; ".join(e["msg"] for e in exc.errors())) from exc


def _result_hash(res: Resolution) -> str:
    payload = {
        "status": res.status.value,
        "value": res.value,
        "winner": res.winner.assertion_id if res.winner else None,
        "policy_version": res.policy_version,
        "as_of": res.as_of.isoformat(),
        "known_at": res.known_at.isoformat(),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
