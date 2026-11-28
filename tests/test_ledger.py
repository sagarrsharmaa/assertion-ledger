"""Ledger integration tests: real SQLite, a controllable clock."""

from pathlib import Path

import pytest

from assertion_ledger import Ledger, LedgerError, MappingError, PolicyError, Status, template_text
from assertion_ledger.ingest.mappers import _parse_value
from tests.conftest import day

PRICE = "price.enterprise.monthly_inr"
EXAMPLES = Path(__file__).parent.parent / "examples" / "acme"


@pytest.fixture
def ledger(db_url, clock):
    lg = Ledger(db_url, clock=clock)
    lg.activate_policy(template_text())
    return lg


def _contract(ledger, value=89000, **kw):
    return ledger.assert_fact(
        "customer:acme",
        PRICE,
        value,
        source="signed_contracts",
        effective_from="2026-09-01",
        observed_at="2026-08-28",
        **kw,
    )


def test_end_to_end_resolve_and_audit_log(ledger):
    _contract(ledger, source_ref="contract #928", evidence={"page": 4})
    ledger.assert_fact(
        "customer:acme", PRICE, 99000, source="hubspot_crm", observed_at="2026-06-01"
    )
    res = ledger.resolve("customer:acme", PRICE)
    assert res.status is Status.RESOLVED
    assert res.value == 89000
    assert res.winner.evidence.page == 4
    assert ledger.store.count_resolution_log() == 1
    ledger.explain("customer:acme", PRICE)  # explain does not log
    assert ledger.store.count_resolution_log() == 1


def test_writes_are_validated(ledger):
    with pytest.raises(LedgerError, match="unknown source"):
        ledger.assert_fact("customer:acme", PRICE, 1, source="hubspot_crn")
    with pytest.raises(LedgerError, match="lowercase dotted"):
        ledger.assert_fact("customer:acme", "Price.Monthly", 1, source="slack")
    with pytest.raises(LedgerError, match="type:key"):
        ledger.assert_fact("acme", PRICE, 1, source="slack")
    other = ledger.assert_fact("customer:acme", "price.pro.monthly_inr", 5, source="slack")
    with pytest.raises(LedgerError, match="same subject and predicate"):
        _contract(ledger, supersedes_id=other.id)


def test_retraction_is_append_only_and_once(ledger):
    a = _contract(ledger)
    ledger.retract(a.id, reason="wrong customer", retracted_by="human:ops")
    assert ledger.resolve("customer:acme", PRICE).status is Status.UNKNOWN
    assert ledger.store.get_assertion(a.id) is not None  # the row is still there
    with pytest.raises(LedgerError, match="already retracted"):
        ledger.retract(a.id, reason="again", retracted_by="human:ops")


def test_policy_versions_must_increase(ledger):
    with pytest.raises(PolicyError, match="must be greater"):
        ledger.activate_policy(template_text())


def test_replay_uses_the_policy_active_at_known_at(ledger, clock):
    _contract(ledger)
    ledger.assert_fact(
        "customer:acme", PRICE, 99000, source="hubspot_crm", observed_at="2026-06-01"
    )
    before_v2 = clock.advance(hours=1)
    clock.advance(hours=1)
    v2 = (
        template_text()
        .replace("policy_version: 1", "policy_version: 2")
        .replace(
            'hubspot_crm: 50\n      slack: 10\n  "deal.stage"',
            'hubspot_crm: 200\n      slack: 10\n  "deal.stage"',
        )
    )
    assert ledger.activate_policy(v2) == 2
    now = ledger.resolve("customer:acme", PRICE)
    replay = ledger.resolve("customer:acme", PRICE, known_at=before_v2)
    assert (now.value, now.policy_version) == (99000, 2)
    assert (replay.value, replay.policy_version) == (89000, 1)


def test_conflict_inbox_lifecycle(ledger, clock):
    a1 = _contract(ledger, 89000)
    a5 = _contract(ledger, 85000)
    assert ledger.resolve("customer:acme", PRICE).status is Status.CONFLICT
    ledger.resolve("customer:acme", PRICE)  # resolving again doesn't duplicate the item
    inbox = ledger.conflicts()
    assert len(inbox) == 1
    assert set(inbox[0].candidate_ids) == {a1.id, a5.id}

    with pytest.raises(LedgerError, match="not a candidate"):
        ledger.approve(inbox[0].id, "as_nope", approved_by="human:x", rationale="r")
    clock.advance(minutes=5)
    ledger.approve(inbox[0].id, a5.id, approved_by="human:finance", rationale="amendment governs")
    assert ledger.conflicts() == []
    assert ledger.resolve("customer:acme", PRICE).value == 85000

    clock.advance(minutes=5)
    a6 = _contract(ledger, 87000)  # new top-tier evidence reopens review
    assert ledger.resolve("customer:acme", PRICE).status is Status.CONFLICT
    assert set(ledger.conflicts()[0].candidate_ids) == {a1.id, a5.id, a6.id}

    clock.advance(minutes=5)
    for a in (a1, a6):
        ledger.retract(a.id, reason="superseded paperwork", retracted_by="human:ops")
    assert ledger.resolve("customer:acme", PRICE).value == 85000
    assert ledger.conflicts() == []
    assert {c.status for c in ledger.conflicts("all")} == {"resolved", "obsolete"}


def test_replay_never_touches_the_inbox(ledger, clock):
    _contract(ledger, 89000)
    _contract(ledger, 85000)
    res = ledger.resolve("customer:acme", PRICE, known_at=clock.t)
    assert res.status is Status.CONFLICT
    assert ledger.conflicts() == []


def test_identity_by_alias_and_ambiguity_fails_closed(ledger):
    _contract(ledger)
    ledger.add_alias("customer:acme", "Acme Corp")
    assert ledger.resolve("Acme Corp", PRICE).value == 89000
    ledger.add_subject("customer:acme_eu")
    ledger.add_alias("customer:acme_eu", "Acme Corp")
    res = ledger.resolve("Acme Corp", PRICE)
    assert res.status is Status.UNKNOWN
    assert "ambiguous" in res.trace[0]
    assert ledger.resolve("customer:nobody", PRICE).status is Status.UNKNOWN


def test_history_is_ordered_by_what_the_ledger_learned(ledger, clock):
    a = _contract(ledger)
    clock.advance(hours=1)
    ledger.retract(a.id, reason="typo", retracted_by="human:ops")
    kinds = [e.kind for e in ledger.history("customer:acme", PRICE)]
    assert kinds == ["asserted", "retracted"]


def test_require_approval_flow(ledger):
    a = ledger.assert_fact(
        "policy:travel", "approval_limit.travel_usd", 5000, source="finance_price_list"
    )
    assert (
        ledger.resolve("policy:travel", "approval_limit.travel_usd").status
        is Status.PENDING_APPROVAL
    )
    ledger.approve_assertion(a.id, approved_by="human:cfo", rationale="policy v4.2 signed")
    assert ledger.resolve("policy:travel", "approval_limit.travel_usd").value == 5000


def test_import_csv_maps_rows_sets_source_and_aliases(ledger):
    result = ledger.import_csv(EXAMPLES / "crm_export.csv", EXAMPLES / "crm_mapping.yaml")
    assert (result.imported, result.skipped, result.aliases) == (2, 0, 2)
    res = ledger.resolve("Globex Ltd", "price.growth.monthly_inr")
    assert res.value == 45000
    assert res.winner.source == "hubspot_crm"
    assert res.winner.source_ref == "hubspot deal D-1002"


def test_import_csv_is_all_or_nothing(ledger, tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_text(
        "company_id,company_name,plan,amount,updated_at,deal_id\n"
        "acme,Acme,Enterprise,99000,2026-06-01,D1\n"
        "globex,Globex,Growth,lots,2026-07-15,D2\n",
        encoding="utf-8",
    )
    with pytest.raises(MappingError, match="row 3"):
        ledger.import_csv(bad, EXAMPLES / "crm_mapping.yaml")
    assert ledger.store.subject_predicate_pairs() == []


def test_import_csv_reports_missing_columns(ledger, tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_text("company_id,amount\nacme,1\n", encoding="utf-8")
    with pytest.raises(MappingError, match="missing from the CSV"):
        ledger.import_csv(bad, EXAMPLES / "crm_mapping.yaml")


@pytest.mark.parametrize(
    "raw, type_, expected",
    [
        ("₹99,000", "int", 99000),
        ("1,250.50", "float", 1250.5),
        ("Yes", "bool", True),
        ('{"a": 1}', "json", {"a": 1}),
        ("  plain ", "str", "plain"),
    ],
)
def test_mapper_value_parsing(raw, type_, expected):
    assert _parse_value(raw, type_) == expected


def test_mapper_rejects_fractional_int():
    with pytest.raises(ValueError, match="whole number"):
        _parse_value("89000.5", "int")


def test_drift_report_lists_out_of_sync_systems(ledger):
    _contract(ledger)
    ledger.import_csv(EXAMPLES / "crm_export.csv", EXAMPLES / "crm_mapping.yaml")
    report = ledger.drift_report(as_of=day(2026, 11, 25))
    assert [(s, f.source) for s, _, f in report] == [("customer:acme", "hubspot_crm")]


def test_length_limits_fail_the_same_way_on_every_backend(ledger):
    """SQLite ignores VARCHAR lengths and Postgres enforces them; the ledger checks first."""
    with pytest.raises(LedgerError):
        _contract(ledger, source_ref="x" * 501)
    with pytest.raises(LedgerError):
        ledger.add_subject("customer:acme", display_name="z" * 256)
    ledger.add_subject("customer:acme")
    with pytest.raises(LedgerError):
        ledger.add_alias("customer:acme", "y" * 256)
