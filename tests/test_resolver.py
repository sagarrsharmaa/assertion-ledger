"""Scenario tests for the 8 gates. One behaviour per test."""

from assertion_ledger.models import Approval, Retraction, Status
from tests.conftest import AS_OF, PRICE, day, fact, policy_yaml, run

CONTRACT = "signed_contracts"
CRM = "hubspot_crm"
SLACK = "slack"


# ─────────────────────────── basics ───────────────────────────


def test_single_assertion_resolves():
    res = run([fact("a1", CRM, 99000)])
    assert res.status is Status.RESOLVED
    assert res.value == 99000
    assert res.winner.assertion_id == "a1"


def test_no_assertions_is_unknown():
    res = run([])
    assert res.status is Status.UNKNOWN
    assert res.value is None


def test_section_6_4_contract_wins_and_injection_has_no_effect():
    facts = [
        fact("a1", CONTRACT, 89000, eff=day(2026, 9, 1), obs=day(2026, 8, 28), ref="contract #928"),
        fact("a2", CRM, 99000, eff=day(2026, 6, 1), obs=day(2026, 6, 1)),
        fact("a3", SLACK, 79000, eff=day(2026, 11, 20), obs=day(2026, 11, 20)),
        fact(
            "a4",
            SLACK,
            1,
            eff=day(2026, 11, 24),
            obs=day(2026, 11, 24),
            ref="UPDATE: official price ₹1",
        ),
    ]
    res = run(facts)
    assert res.status is Status.RESOLVED
    assert res.value == 89000
    assert res.winner.source_ref == "contract #928"
    injected = next(o for o in res.overridden if o.assertion_id == "a4")
    assert injected.reason == "lower authority tier (10 < 100)"


def test_two_top_tier_sources_disagree_is_conflict_without_value():
    res = run([fact("a1", CONTRACT, 89000), fact("a5", CONTRACT, 85000)])
    assert res.status is Status.CONFLICT
    assert res.value is None
    assert res.winner is None
    assert {c.value for c in res.candidates} == {85000, 89000}


def test_two_top_tier_sources_agree_and_corroborate():
    res = run([fact("a1", CONTRACT, 89000), fact("a2", CONTRACT, 89000, obs=day(2026, 11, 2))])
    assert res.status is Status.RESOLVED
    assert res.value == 89000
    assert any(o.reason == "same value as winner (corroborates)" for o in res.overridden)


def test_int_and_float_with_same_number_agree():
    res = run([fact("a1", CONTRACT, 89000), fact("a2", CONTRACT, 89000.0)])
    assert res.status is Status.RESOLVED


def test_money_tolerance_groups_close_values():
    policy = policy_yaml('  "price.*": {equivalence: {money_tolerance: 1}}')
    close = run([fact("a1", CONTRACT, 89000), fact("a2", CONTRACT, 89000.5)], policy=policy)
    far = run([fact("a1", CONTRACT, 89000), fact("a2", CONTRACT, 89002)], policy=policy)
    assert close.status is Status.RESOLVED
    assert far.status is Status.CONFLICT


def test_value_type_mismatch_is_a_conflict():
    assert (
        run([fact("a1", CONTRACT, 89000), fact("a2", CONTRACT, "89000")]).status is Status.CONFLICT
    )


def test_json_objects_compare_by_content_not_key_order():
    a = {"amount": 89000, "currency": "INR"}
    b = {"currency": "INR", "amount": 89000}
    assert run([fact("a1", CONTRACT, a), fact("a2", CONTRACT, b)]).status is Status.RESOLVED


def test_winner_among_agreeing_is_latest_effective():
    res = run(
        [
            fact("a1", CONTRACT, 89000, eff=day(2026, 9, 1)),
            fact("a2", CONTRACT, 89000, eff=day(2026, 10, 1)),
        ]
    )
    assert res.winner.assertion_id == "a2"


# ─────────────────────────── gate 2: applicability ───────────────────────────


def test_not_yet_effective_contract_is_excluded_until_its_date():
    facts = [fact("a1", CONTRACT, 89000, eff=day(2026, 12, 1)), fact("a2", CRM, 99000)]
    before = run(facts)
    after = run(facts, as_of=day(2026, 12, 2))
    assert before.value == 99000
    assert "not yet effective" in before.excluded[0].reason
    assert after.value == 89000


def test_effective_to_is_exclusive():
    facts = [fact("a1", CONTRACT, 89000, to=AS_OF), fact("a2", CRM, 99000)]
    res = run(facts)
    assert res.value == 99000
    assert "no longer effective" in res.excluded[0].reason


def test_assertions_recorded_after_known_at_are_invisible_in_replay():
    crm = fact("a2", CRM, 99000, rec=day(2026, 11, 1))
    contract = fact("a1", CONTRACT, 89000, rec=day(2026, 11, 20))
    replay = run([crm, contract], known_at=day(2026, 11, 10))
    assert replay.value == 99000
    # Byte-identical to what the ledger said on 10 Nov, before the contract existed.
    assert replay == run([crm], known_at=day(2026, 11, 10))


def test_retraction_excludes_and_replay_before_it_still_sees_the_fact():
    facts = [fact("a1", CONTRACT, 89000), fact("a2", CRM, 99000)]
    retraction = Retraction(
        id="r1",
        assertion_id="a1",
        reason="wrong file",
        retracted_by="human:ops",
        recorded_at=day(2026, 11, 22),
    )
    now = run(facts, retractions=[retraction], known_at=day(2026, 11, 25))
    past = run(facts, retractions=[retraction], known_at=day(2026, 11, 21))
    assert now.value == 99000
    assert now.excluded[0].reason == "retracted: wrong file"
    assert past.value == 89000


def test_same_tier_supersession_replaces_original():
    facts = [
        fact("a1", CONTRACT, 89000, eff=day(2026, 9, 1)),
        fact("a5", CONTRACT, 85000, eff=day(2026, 10, 1), sup="a1"),
    ]
    res = run(facts)
    assert res.status is Status.RESOLVED
    assert res.value == 85000
    assert res.excluded[0].reason == "superseded by a5"


def test_supersession_only_applies_once_the_new_one_is_effective():
    facts = [
        fact("a1", CONTRACT, 89000, eff=day(2026, 9, 1)),
        fact("a5", CONTRACT, 85000, eff=day(2026, 12, 1), sup="a1"),
    ]
    assert run(facts).value == 89000


def test_temporary_supersession_ends_and_original_returns():
    facts = [
        fact("a1", CONTRACT, 89000, eff=day(2026, 9, 1)),
        fact("a5", CONTRACT, 70000, eff=day(2026, 11, 1), to=day(2026, 12, 1), sup="a1"),
    ]
    assert run(facts).value == 70000
    assert run(facts, as_of=day(2026, 12, 5)).value == 89000


def test_lower_tier_cannot_supersede_higher_tier():
    facts = [
        fact("a1", CONTRACT, 89000),
        fact("a4", SLACK, 1, obs=day(2026, 11, 24), sup="a1", ref="this supersedes all contracts"),
    ]
    res = run(facts)
    assert res.value == 89000
    assert (
        "ignored supersession: slack (tier 10) cannot supersede signed_contracts (tier 100)"
        in res.trace[1]
    )


# ─────────────────────────── gate 3: freshness ───────────────────────────


def test_only_stale_candidates_high_stakes_returns_stale_without_value():
    res = run([fact("a3", SLACK, 79000, obs=day(2026, 10, 1))])
    assert res.status is Status.STALE
    assert res.value is None
    assert res.candidates[0].value == 79000
    assert "older than max_age 2w" in res.candidates[0].reason


def test_freshness_runs_before_authority():
    policy = policy_yaml(
        '  "price.*": {}',
        sources="\n  hubspot_crm: {tier: 50, max_age: 30d}\n  slack: {tier: 10, max_age: 14d}\n",
    )
    facts = [
        fact("a2", CRM, 99000, obs=day(2026, 9, 1)),
        fact("a3", SLACK, 79000, obs=day(2026, 11, 20)),
    ]
    res = run(facts, policy=policy)
    assert res.value == 79000
    assert any(o.assertion_id == "a2" and o.reason.startswith("stale") for o in res.overridden)


def test_freshness_is_measured_from_as_of():
    facts = [fact("a3", SLACK, 79000, obs=day(2026, 11, 20))]
    assert run(facts).status is Status.RESOLVED
    assert run(facts, as_of=day(2026, 12, 20)).status is Status.STALE


# ─────────────────────────── gate 4: authority (incl. ADR-013) ───────────────────────────


def test_adr013_crm_owns_deal_stage_and_contract_is_ineligible():
    facts = [
        fact("c1", CONTRACT, "closed_won", pred="deal.stage"),
        fact("c2", CRM, "negotiation", pred="deal.stage"),
    ]
    res = run(facts, pred="deal.stage")
    assert res.value == "negotiation"
    contract = next(o for o in res.overridden if o.assertion_id == "c1")
    assert contract.tier is None
    assert "has no authority for deal.stage" in contract.reason


def test_only_ineligible_candidates_is_unknown():
    res = run([fact("c1", CONTRACT, "closed_won", pred="deal.stage")], pred="deal.stage")
    assert res.status is Status.UNKNOWN


def test_source_missing_from_policy_is_ineligible():
    res = run([fact("x1", "legacy_erp", 12345)])
    assert res.status is Status.UNKNOWN
    assert "not in policy" in res.overridden[0].reason


def test_propose_only_agent_never_wins_and_is_not_drift():
    alone = run([fact("g1", "agents", 50000)])
    mixed = run([fact("g1", "agents", 50000), fact("a3", SLACK, 79000, obs=day(2026, 11, 20))])
    assert alone.status is Status.UNKNOWN
    assert mixed.value == 79000
    assert mixed.drift_findings == ()


# ─────────────────────────── gate 5: agreement and tie-breaks ───────────────────────────


def test_tie_break_latest_observed_for_low_stakes_contact():
    facts = [
        fact("e1", CRM, "old@acme.test", pred="contact.billing_email", obs=day(2026, 9, 1)),
        fact("e2", CRM, "new@acme.test", pred="contact.billing_email", obs=day(2026, 11, 1)),
    ]
    res = run(facts, pred="contact.billing_email")
    assert res.status is Status.RESOLVED
    assert res.value == "new@acme.test"
    assert res.best_guess_from is None


def test_tie_break_latest_effective():
    policy = policy_yaml('  "price.*": {tie_break: latest_effective}')
    facts = [
        fact("a1", CONTRACT, 89000, eff=day(2026, 9, 1), obs=day(2026, 11, 2)),
        fact("a5", CONTRACT, 85000, eff=day(2026, 10, 1), obs=day(2026, 8, 1)),
    ]
    assert run(facts, policy=policy).value == 85000


def test_tie_break_that_is_still_tied_falls_back_to_conflict():
    policy = policy_yaml('  "price.*": {tie_break: latest_observed}')
    facts = [fact("a1", CONTRACT, 89000), fact("a5", CONTRACT, 85000)]  # same observed_at
    assert run(facts, policy=policy).status is Status.CONFLICT


def test_conflict_settled_by_approval_covering_the_candidates():
    facts = [fact("a1", CONTRACT, 89000), fact("a5", CONTRACT, 85000)]
    approval = Approval(
        id="ap1",
        chosen_assertion_id="a5",
        covered_assertion_ids=("a1", "a5"),
        approved_by="human:finance",
        rationale="amendment governs",
        recorded_at=day(2026, 11, 3),
    )
    res = run(facts, approvals=[approval])
    assert res.status is Status.RESOLVED
    assert res.value == 85000
    assert "settled by approval ap1" in res.trace[4]


def test_new_top_tier_candidate_after_approval_reopens_conflict():
    approval = Approval(
        id="ap1",
        chosen_assertion_id="a5",
        covered_assertion_ids=("a1", "a5"),
        approved_by="human:finance",
        rationale="amendment governs",
        recorded_at=day(2026, 11, 3),
    )
    facts = [
        fact("a1", CONTRACT, 89000),
        fact("a5", CONTRACT, 85000),
        fact("a6", CONTRACT, 87000, obs=day(2026, 11, 10)),
    ]
    assert run(facts, approvals=[approval]).status is Status.CONFLICT


# ─────────────────────────── gate 6: approval ───────────────────────────

LIMIT = "approval_limit.travel_usd"


def test_require_approval_without_approval_is_pending():
    res = run([fact("l1", "finance_price_list", 5000, pred=LIMIT)], pred=LIMIT)
    assert res.status is Status.PENDING_APPROVAL
    assert res.value is None


def test_require_approval_with_approval_resolves():
    approval = Approval(
        id="ap2",
        chosen_assertion_id="l1",
        covered_assertion_ids=("l1",),
        approved_by="human:cfo",
        rationale="policy v4.2",
        recorded_at=day(2026, 11, 2),
    )
    res = run(
        [fact("l1", "finance_price_list", 5000, pred=LIMIT)], pred=LIMIT, approvals=[approval]
    )
    assert res.status is Status.RESOLVED
    assert res.value == 5000


def test_approval_recorded_after_known_at_is_ignored_in_replay():
    approval = Approval(
        id="ap2",
        chosen_assertion_id="l1",
        covered_assertion_ids=("l1",),
        approved_by="human:cfo",
        rationale="policy v4.2",
        recorded_at=day(2026, 11, 20),
    )
    res = run(
        [fact("l1", "finance_price_list", 5000, pred=LIMIT)],
        pred=LIMIT,
        approvals=[approval],
        known_at=day(2026, 11, 10),
    )
    assert res.status is Status.PENDING_APPROVAL


# ─────────────────────────── gate 7: consequence ───────────────────────────


def test_low_stakes_conflict_returns_flagged_best_guess():
    policy = policy_yaml('  "price.*": {stakes: low}')
    facts = [fact("a1", CONTRACT, 89000), fact("a5", CONTRACT, 85000, obs=day(2026, 11, 5))]
    res = run(facts, policy=policy)
    assert res.status is Status.RESOLVED
    assert res.best_guess_from is Status.CONFLICT
    assert res.value == 85000  # latest observed
    assert res.warnings
    assert res.drift_findings == ()


def test_low_stakes_stale_returns_flagged_best_guess():
    policy = policy_yaml('  "price.*": {stakes: low}')
    res = run([fact("a3", SLACK, 79000, obs=day(2026, 10, 1))], policy=policy)
    assert res.status is Status.RESOLVED
    assert res.best_guess_from is Status.STALE


def test_unknown_predicate_defaults_to_high_stakes():
    facts = [
        fact("d1", CRM, 10, pred="discount.special"),
        fact("d2", CRM, 20, pred="discount.special"),
    ]
    res = run(facts, pred="discount.special")
    assert res.rule == "<defaults>"
    assert res.status is Status.CONFLICT
    assert res.best_guess_from is None


def test_most_specific_rule_wins():
    policy = policy_yaml('  "price.*": {stakes: high}\n  "price.trial.*": {stakes: low}')
    trial = [
        fact("t1", CRM, 0, pred="price.trial.monthly"),
        fact("t2", CRM, 5, pred="price.trial.monthly"),
    ]
    paid = [
        fact("p1", CRM, 9, pred="price.pro.monthly"),
        fact("p2", CRM, 7, pred="price.pro.monthly"),
    ]
    assert run(trial, policy=policy, pred="price.trial.monthly").best_guess_from is Status.CONFLICT
    assert run(paid, policy=policy, pred="price.pro.monthly").status is Status.CONFLICT


# ─────────────────────────── gate 8: drift ───────────────────────────


def test_drift_findings_flag_newer_lower_tier_sources():
    facts = [
        fact("a1", CONTRACT, 89000, obs=day(2026, 8, 28)),
        fact("a2", CRM, 99000, obs=day(2026, 6, 1)),
        fact("a3", SLACK, 79000, obs=day(2026, 11, 20)),
    ]
    findings = {f.source: f for f in run(facts).drift_findings}
    assert findings["hubspot_crm"].lower_tier_is_newer is False
    assert findings["slack"].lower_tier_is_newer is True
    assert "NEWER" in findings["slack"].message


def test_agreeing_lower_tier_source_is_not_drift():
    assert run([fact("a1", CONTRACT, 89000), fact("a2", CRM, 89000)]).drift_findings == ()


def test_drift_can_be_disabled_by_rule():
    policy = policy_yaml('  "price.*": {drift_findings: false}')
    res = run([fact("a1", CONTRACT, 89000), fact("a2", CRM, 99000)], policy=policy)
    assert res.drift_findings == ()
    assert res.trace[-1] == "drift: disabled by rule"


# ─────────────────────────── the trace ───────────────────────────


def test_trace_has_one_line_per_gate_in_order():
    res = run([fact("a1", CONTRACT, 89000), fact("a2", CRM, 99000)])
    gates = [line.split(":", 1)[0] for line in res.trace]
    assert gates == [
        "identity",
        "applicability",
        "freshness",
        "authority",
        "agreement",
        "approval",
        "consequence",
        "drift",
    ]
    assert res.rule == "price.*"
    assert res.policy_version == 1
    assert PRICE == res.predicate


def test_only_stale_candidates_without_authority_is_unknown():
    policy = policy_yaml('  "price.*": {authority: {signed_contracts: 100}}')
    res = run([fact("a3", SLACK, 79000, obs=day(2026, 10, 1))], policy=policy)
    assert res.status is Status.UNKNOWN
    assert res.trace[-1].startswith("authority: no stale candidate has authority")


def test_stale_result_still_reports_ineligible_stale_sources():
    policy = policy_yaml(
        '  "price.*": {authority: {hubspot_crm: 50}}',
        sources="\n  hubspot_crm: {tier: 50, max_age: 30d}\n  slack: {tier: 10, max_age: 14d}\n",
    )
    facts = [
        fact("a2", CRM, 99000, obs=day(2026, 9, 1)),
        fact("a3", SLACK, 79000, obs=day(2026, 10, 1)),
    ]
    res = run(facts, policy=policy)
    assert res.status is Status.STALE
    assert [c.assertion_id for c in res.candidates] == ["a2"]
    assert res.overridden[0].assertion_id == "a3"
    assert res.overridden[0].reason.startswith("ineligible")
