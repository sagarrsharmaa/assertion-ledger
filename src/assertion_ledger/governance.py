"""Governance: the conflict inbox and human approvals (ADR-015).

- A CONFLICT resolution opens an inbox item listing the disagreeing candidates.
- A human settles it by choosing one candidate. That choice is an Approval record that
  "covers" the candidate set. The resolver honours it while the top-tier candidates are
  a subset of what the human saw; a NEW top-tier candidate reopens the conflict.
- `require_approval` predicates need an Approval naming the winning assertion.
"""

from datetime import datetime

from assertion_ledger.errors import LedgerError
from assertion_ledger.models import Approval, Conflict, Resolution, Status, new_id
from assertion_ledger.store.sql import SQLStore


def is_conflict(res: Resolution) -> bool:
    return res.status is Status.CONFLICT or res.best_guess_from is Status.CONFLICT


def sync_inbox(store: SQLStore, res: Resolution, now: datetime) -> Conflict | None:
    """Keep the inbox in step with a fresh (non-replay) resolution.

    - conflict, same candidates as an open item → keep that item
    - conflict, different candidates → mark the old item superseded, open a new one
    - no conflict → mark any open item for this fact obsolete
    """
    open_items = store.list_conflicts("open", subject=res.subject, predicate=res.predicate)
    if not is_conflict(res):
        for item in open_items:
            store.set_conflict_status(item.id, "obsolete", now)
        return None
    candidate_ids = tuple(sorted(c.assertion_id for c in res.candidates))
    for item in open_items:
        if set(item.candidate_ids) == set(candidate_ids):
            return item
        store.set_conflict_status(item.id, "superseded", now)
    conflict = Conflict(
        id=new_id("cf"),
        subject=res.subject,
        predicate=res.predicate,
        candidate_ids=candidate_ids,
        status="open",
        opened_at=now,
    )
    store.insert_conflict(conflict)
    return conflict


def settle_conflict(
    store: SQLStore,
    conflict_id: str,
    chosen_assertion_id: str,
    *,
    approved_by: str,
    rationale: str,
    now: datetime,
) -> Approval:
    conflict = store.get_conflict(conflict_id)
    if conflict is None:
        raise LedgerError(f"no conflict {conflict_id!r}")
    if conflict.status != "open":
        raise LedgerError(f"conflict {conflict_id} is {conflict.status}, not open")
    if chosen_assertion_id not in conflict.candidate_ids:
        raise LedgerError(
            f"{chosen_assertion_id!r} is not a candidate of {conflict_id}; "
            f"choose one of {', '.join(conflict.candidate_ids)}"
        )
    _require_text(approved_by, rationale)
    approval = Approval(
        id=new_id("ap"),
        chosen_assertion_id=chosen_assertion_id,
        covered_assertion_ids=conflict.candidate_ids,
        approved_by=approved_by,
        rationale=rationale,
        recorded_at=now,
        conflict_id=conflict_id,
    )
    store.insert_approval(approval)
    store.set_conflict_status(conflict_id, "resolved", now, approval.id)
    return approval


def approve_assertion(
    store: SQLStore, assertion_id: str, *, approved_by: str, rationale: str, now: datetime
) -> Approval:
    if store.get_assertion(assertion_id) is None:
        raise LedgerError(f"no assertion {assertion_id!r}")
    _require_text(approved_by, rationale)
    approval = Approval(
        id=new_id("ap"),
        chosen_assertion_id=assertion_id,
        covered_assertion_ids=(assertion_id,),
        approved_by=approved_by,
        rationale=rationale,
        recorded_at=now,
    )
    store.insert_approval(approval)
    return approval


def _require_text(approved_by: str, rationale: str) -> None:
    if not approved_by.strip() or not rationale.strip():
        raise LedgerError("an approval needs a named approver and a rationale")
