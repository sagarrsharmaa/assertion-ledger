"""Shared helpers: the running price example's timeline, a clock, and the database backends.

Integration tests run on SQLite always, and on Postgres too when
ASSERTION_LEDGER_TEST_PG is set (see docker-compose.yml).
"""

import os
from datetime import UTC, datetime, timedelta

import pytest

from assertion_ledger.models import Approval, Assertion, Retraction
from assertion_ledger.policy import compile_policy, template_text
from assertion_ledger.resolver import resolve

S = "customer:acme"
PRICE = "price.enterprise.monthly_inr"
TEMPLATE = compile_policy(template_text())


def day(y: int, m: int, d: int, h: int = 0) -> datetime:
    return datetime(y, m, d, h, tzinfo=UTC)


AS_OF = day(2026, 11, 25)
DEFAULT_OBSERVED = day(2026, 11, 1)


def fact(
    id: str,
    source: str,
    value: object,
    *,
    eff: datetime | None = None,
    to: datetime | None = None,
    obs: datetime = DEFAULT_OBSERVED,
    rec: datetime | None = None,
    sup: str | None = None,
    pred: str = PRICE,
    subject: str = S,
    ref: str | None = None,
) -> Assertion:
    return Assertion(
        id=id,
        subject=subject,
        predicate=pred,
        value=value,
        source=source,
        source_ref=ref,
        effective_from=eff,
        effective_to=to,
        observed_at=obs,
        recorded_at=rec or obs,
        supersedes_id=sup,
    )


def run(
    facts: list[Assertion],
    *,
    as_of: datetime = AS_OF,
    known_at: datetime | None = None,
    policy=TEMPLATE,
    pred: str = PRICE,
    retractions: list[Retraction] = (),
    approvals: list[Approval] = (),
):
    return resolve(
        subject=S,
        predicate=pred,
        assertions=facts,
        policy=policy,
        as_of=as_of,
        known_at=known_at or max([as_of, *(a.recorded_at for a in facts)], default=as_of),
        retractions=retractions,
        approvals=approvals,
    )


def policy_yaml(predicates: str, *, sources: str | None = None) -> object:
    """Build a small custom policy. `predicates` is the YAML body under `predicates:`."""
    sources = (
        sources
        or """
  signed_contracts: {tier: 100}
  hubspot_crm: {tier: 50}
  slack: {tier: 10, max_age: 14d}
  agents: {tier: 0, propose_only: true}
"""
    )
    return compile_policy(f"policy_version: 1\nsources:{sources}\npredicates:\n{predicates}\n")


class Clock:
    """A controllable clock for Ledger tests."""

    def __init__(self, start: datetime):
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw: float) -> datetime:
        self.t += timedelta(**kw)
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock(day(2026, 11, 26, 9))


PG_URL = os.environ.get("ASSERTION_LEDGER_TEST_PG")
BACKENDS = ["sqlite"] + (["postgres"] if PG_URL else [])


@pytest.fixture(params=BACKENDS)
def db_url(request, tmp_path) -> str:
    """A clean database per test: a fresh SQLite file, or an emptied Postgres schema."""
    if request.param == "sqlite":
        return f"sqlite:///{tmp_path}/test.db"
    from sqlalchemy import create_engine

    from assertion_ledger.store import tables

    engine = create_engine(PG_URL)
    tables.metadata.drop_all(engine)
    engine.dispose()
    return PG_URL
