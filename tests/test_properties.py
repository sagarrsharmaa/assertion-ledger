"""Property-based tests: laws the resolver must obey for ANY input.

Hypothesis generates hundreds of random fact sets and tries to break each law.
"""

from datetime import timedelta

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from assertion_ledger.models import Assertion, Status
from tests.conftest import AS_OF, PRICE, TEMPLATE, S, day, run

SOURCES = [
    "signed_contracts",
    "human_approval",
    "finance_price_list",
    "stripe_billing",
    "hubspot_crm",
    "slack",
    "agents",
]
VALUES = [1, 79000, 85000, 89000, 99000]
START = day(2026, 6, 1)


@st.composite
def a_fact(draw, idx: int, *, recorded_after: int = 0):
    observed = START + timedelta(days=draw(st.integers(0, 175)))
    has_eff = draw(st.booleans())
    return Assertion(
        id=f"f{idx:03d}",
        subject=S,
        predicate=PRICE,
        value=draw(st.sampled_from(VALUES)),
        source=draw(st.sampled_from(SOURCES)),
        effective_from=(START + timedelta(days=draw(st.integers(0, 200)))) if has_eff else None,
        observed_at=observed,
        recorded_at=observed + timedelta(days=recorded_after + draw(st.integers(0, 5))),
    )


@st.composite
def fact_sets(draw, min_size: int = 0, max_size: int = 8):
    n = draw(st.integers(min_size, max_size))
    return [draw(a_fact(i)) for i in range(n)]


KNOWN = day(2026, 12, 31)


@settings(max_examples=300)
@given(facts=fact_sets(), rnd=st.randoms())
def test_result_does_not_depend_on_insertion_order(facts, rnd):
    shuffled = list(facts)
    rnd.shuffle(shuffled)
    assert run(facts, known_at=KNOWN) == run(shuffled, known_at=KNOWN)


@settings(max_examples=300)
@given(facts=fact_sets(min_size=1), extra=a_fact(999))
def test_lower_tier_assertion_never_changes_a_resolved_winner(facts, extra):
    """Injection resistance as a law: no lower-authority claim, whatever its value or date,
    can flip an authoritative answer."""
    before = run(facts, known_at=KNOWN)
    assume(before.status is Status.RESOLVED and before.best_guess_from is None)
    extra_tier = TEMPLATE.tier(extra.source, PRICE)
    # Only strictly lower (or ineligible) sources are the subject of this law.
    assume(extra_tier is None or extra_tier < before.winner.tier)
    after = run([*facts, extra], known_at=KNOWN)
    assert after.status is Status.RESOLVED
    assert after.winner.assertion_id == before.winner.assertion_id
    assert after.value == before.value


@settings(max_examples=300)
@given(facts=fact_sets(), late=st.lists(a_fact(500, recorded_after=400), max_size=4))
def test_replay_at_known_at_is_stable_when_later_facts_arrive(facts, late):
    """Audit replay: what the ledger believed at T can't change after T."""
    t = day(2026, 12, 1)
    late = [a.model_copy(update={"id": f"late{i}"}) for i, a in enumerate(late)]
    assert all(a.recorded_at > t for a in late)
    assert run(facts, known_at=t, as_of=AS_OF) == run([*facts, *late], known_at=t, as_of=AS_OF)


@settings(max_examples=300)
@given(facts=fact_sets())
def test_high_stakes_never_guesses(facts):
    res = run(facts, known_at=KNOWN)
    assert res.best_guess_from is None
    if res.status is not Status.RESOLVED:
        assert res.value is None


@settings(max_examples=200)
@given(facts=fact_sets(min_size=1))
def test_resolved_winner_holds_the_top_eligible_tier(facts):
    res = run(facts, known_at=KNOWN)
    if res.status is Status.RESOLVED:
        losers = [
            o.tier for o in res.overridden if o.tier is not None and "stale" not in (o.reason or "")
        ]
        assert all(t <= res.winner.tier for t in losers)
