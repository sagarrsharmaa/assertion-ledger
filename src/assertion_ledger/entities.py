"""Gate 1, IDENTITY: map a name or external id to ONE canonical subject.

MVP rule: no fuzzy matching. A subject is found by its canonical id
("customer:acme"), an exact alias ("ACME Inc.", HubSpot id "4411") or its display name.
A name that points at two different subjects is ambiguous, and ambiguity fails closed
(UNKNOWN).
"""

from dataclasses import dataclass

from assertion_ledger.store.sql import SQLStore


@dataclass(frozen=True)
class IdentityResult:
    subject_id: str | None
    note: str  # one line for the trace


def resolve_identity(store: SQLStore, name: str) -> IdentityResult:
    if store.subject_exists(name):
        return IdentityResult(name, name)
    matches = store.subjects_for_alias(name)
    if len(matches) == 1:
        return IdentityResult(matches[0], f"{matches[0]} (alias {name!r})")
    if not matches:
        return IdentityResult(None, f"no subject or alias named {name!r}")
    return IdentityResult(None, f"alias {name!r} is ambiguous: {', '.join(matches)}")
