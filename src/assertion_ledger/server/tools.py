"""The operations agents and HTTP clients get (ADR-020), as plain functions.

MCP (`server/mcp.py`) and REST (`server/rest.py`) are thin wrappers around these, so both
interfaces return exactly the same JSON. Read operations change nothing except the audit
log. The only write, `propose_assertion`, files a tier-0 proposal that can never win.
"""

from datetime import datetime
from typing import Any

from pydantic import JsonValue

from assertion_ledger.entities import resolve_identity
from assertion_ledger.errors import LedgerError
from assertion_ledger.ledger import Ledger
from assertion_ledger.models import Assertion, CandidateView, Resolution, Status

# What an agent should do with each outcome. Sent with every resolution, so the rule
# travels with the answer instead of living only in a system prompt.
GUIDANCE = {
    Status.RESOLVED: "Use this value and cite the winning source.",
    Status.CONFLICT: (
        "Sources with equal authority disagree. Do not pick one: tell the user the fact is "
        "disputed, list the candidates, and say a human must settle it."
    ),
    Status.UNKNOWN: (
        "There is no trustworthy value (unknown subject, ambiguous name, or no authoritative "
        "source). Say you don't know; do not guess from other documents."
    ),
    Status.STALE: "The only evidence is too old to trust. Say so instead of using it.",
    Status.PENDING_APPROVAL: (
        "A value exists but still needs a human approval. Say it is awaiting approval."
    ),
}
BEST_GUESS = "Low-stakes best guess: say the value is unconfirmed."


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _candidate(c: CandidateView, *, full: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "assertion_id": c.assertion_id,
        "source": c.source,
        "tier": c.tier,
        "value": c.value,
    }
    if full:
        out |= {
            "source_ref": c.source_ref,
            "quote": c.evidence.quote if c.evidence else None,
            "effective_from": _iso(c.effective_from),
            "effective_to": _iso(c.effective_to),
            "observed_at": _iso(c.observed_at),
        }
    if c.reason:
        out["reason"] = c.reason
    return out


def resolution_payload(res: Resolution) -> dict[str, Any]:
    guidance = GUIDANCE[res.status]
    if res.best_guess_from is not None:
        guidance = BEST_GUESS
    return {
        "subject": res.subject,
        "predicate": res.predicate,
        "status": res.status.value,
        "value": res.value,
        "guidance": guidance,
        "winner": _candidate(res.winner, full=True) if res.winner else None,
        "candidates": [_candidate(c, full=True) for c in res.candidates]
        if res.status is Status.CONFLICT
        else [],
        "overridden": [_candidate(c) for c in res.overridden],
        "drift_findings": [f.message for f in res.drift_findings],
        "warnings": list(res.warnings),
        "as_of": _iso(res.as_of),
        "known_at": _iso(res.known_at),
        "policy_version": res.policy_version,
        "rule": res.rule,
    }


def resolve_fact(
    ledger: Ledger,
    subject: str,
    predicate: str,
    *,
    as_of: str | None = None,
    known_at: str | None = None,
    caller: str = "api",
) -> dict[str, Any]:
    res = ledger.resolve(subject, predicate, as_of=as_of, known_at=known_at, caller=caller)
    return resolution_payload(res)


def explain_fact(ledger: Ledger, subject: str, predicate: str, *, as_of: str | None = None) -> str:
    return ledger.explain(subject, predicate, as_of=as_of)


def fact_history(ledger: Ledger, subject: str, predicate: str) -> list[dict[str, Any]]:
    return [
        {
            "at": _iso(e.at),
            "kind": e.kind,
            "assertion_id": e.assertion_id,
            "source": e.source,
            "value": e.value,
            "detail": e.detail,
        }
        for e in ledger.history(subject, predicate)
    ]


def list_facts(ledger: Ledger, subject: str) -> dict[str, Any]:
    """Which predicates the ledger holds for a subject, so an agent can discover names."""
    identity = resolve_identity(ledger.store, subject)
    if identity.subject_id is None:
        raise LedgerError(identity.note)
    predicates = [p for s, p in ledger.store.subject_predicate_pairs() if s == identity.subject_id]
    return {"subject": identity.subject_id, "predicates": predicates}


def list_conflicts(ledger: Ledger, subject: str | None = None) -> list[dict[str, Any]]:
    subject_id = None
    if subject is not None:
        identity = resolve_identity(ledger.store, subject)
        if identity.subject_id is None:
            raise LedgerError(identity.note)
        subject_id = identity.subject_id
    return [
        {
            "conflict_id": c.id,
            "subject": c.subject,
            "predicate": c.predicate,
            "candidate_ids": list(c.candidate_ids),
            "opened_at": _iso(c.opened_at),
        }
        for c in ledger.conflicts("open")
        if subject_id is None or c.subject == subject_id
    ]


def _proposal_payload(a: Assertion) -> dict[str, Any]:
    return {
        "assertion_id": a.id,
        "subject": a.subject,
        "predicate": a.predicate,
        "value": a.value,
        "source": a.source,
        "proposed_by": a.asserted_by,
        "recorded_at": _iso(a.recorded_at),
        "status": "proposed: tier 0, waits for a human, never used in resolutions",
    }


def propose_assertion(
    ledger: Ledger,
    subject: str,
    predicate: str,
    value: JsonValue,
    evidence: str,
    *,
    proposed_by: str,
    source_ref: str | None = None,
) -> dict[str, Any]:
    if not evidence or not evidence.strip():
        raise LedgerError("a proposal needs evidence (where did this value come from?)")
    a = ledger.propose(
        subject,
        predicate,
        value,
        proposed_by=proposed_by,
        evidence={"quote": evidence.strip()},
        source_ref=source_ref,
    )
    return _proposal_payload(a)


def list_proposals(ledger: Ledger) -> list[dict[str, Any]]:
    return [_proposal_payload(a) for a in ledger.proposals()]
