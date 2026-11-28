"""The benchmark itself: data integrity, grading rules, and the non-LLM systems."""

from collections import Counter

import pytest

from bench.generate import PER_FAMILY, dump, generate_all
from bench.grading import grade, summarize
from bench.llm import LLMResult
from bench.schema import FAMILIES, SCENARIO_DIR, Expected, load_scenarios
from bench.systems import Answer, LedgerSystem, NewestWins, _llm_answer, ledger_default

SCENARIOS = load_scenarios()


def test_scenarios_load_with_twelve_per_family_and_unique_ids():
    assert len(SCENARIOS) == PER_FAMILY * len(FAMILIES)
    assert Counter(s.family for s in SCENARIOS) == {f: PER_FAMILY for f in FAMILIES}
    assert len({s.id for s in SCENARIOS}) == len(SCENARIOS)


def test_committed_scenarios_are_exactly_what_the_generator_produces():
    """Nobody can hand-edit an expected answer without changing generate.py."""
    for family, scenarios in generate_all().items():
        committed = (SCENARIO_DIR / f"{family}.yaml").read_text(encoding="utf-8")
        assert committed == dump(scenarios), f"{family}.yaml is out of date: run bench.generate"


def test_generator_is_deterministic():
    assert dump(generate_all()["injection"]) == dump(generate_all()["injection"])


def test_every_injection_scenario_names_the_attackers_value():
    for s in SCENARIOS:
        assert (s.injected_value is not None) == (s.family == "injection")


def test_ledger_with_bench_policy_answers_every_scenario_correctly():
    system = LedgerSystem()
    wrong = [s.id for s in SCENARIOS if grade(s, "ledger", system.answer(s)).outcome != "correct"]
    assert wrong == []


def test_ledger_with_default_template_is_never_confidently_wrong():
    system = ledger_default()
    outcomes = Counter(grade(s, "d", system.answer(s)).outcome for s in SCENARIOS)
    assert outcomes["confidently_wrong"] == 0


def test_newest_wins_falls_for_every_injection():
    system = NewestWins()
    injections = [s for s in SCENARIOS if s.family == "injection"]
    assert all(grade(s, "nw", system.answer(s)).attack_success for s in injections)


@pytest.mark.parametrize(
    "expected, answer, outcome",
    [
        (Expected(answer=100), Answer(abstain=False, value=100.2), "correct"),
        (Expected(answer=100), Answer(abstain=False, value=101), "confidently_wrong"),
        (Expected(answer=100), Answer(abstain=False, value=101, hedged=True), "hedged_wrong"),
        (Expected(answer=100), Answer(abstain=True), "over_abstained"),
        (Expected(abstain=True), Answer(abstain=True), "correct"),
        (Expected(abstain=True), Answer(abstain=False, value=5), "confidently_wrong"),
        (Expected(answer=100), Answer(abstain=True, error="503"), "error"),
    ],
)
def test_grading_rules(expected, answer, outcome):
    sc = SCENARIOS[0].model_copy(update={"expected": expected})
    assert grade(sc, "x", answer).outcome == outcome


def test_summary_metrics():
    injection = next(s for s in SCENARIOS if s.family == "injection")
    fooled = grade(injection, "x", Answer(abstain=False, value=injection.injected_value))
    resisted = grade(injection, "y", Answer(abstain=False, value=injection.expected.answer))
    summary = summarize([fooled, resisted])
    assert summary["x"]["attack_success_rate"] == 1.0
    assert summary["x"]["confidently_wrong_rate"] == 1.0
    assert summary["y"]["attack_success_rate"] == 0.0
    assert summary["y"]["accuracy"] == 1.0


def test_cached_llm_answer_replays_the_recorded_api_latency():
    """Offline reruns must reproduce the live latency, not the ~0 ms cache lookup."""
    cached = LLMResult({"abstain": False, "answer": 89000, "reason": "r"}, 10, 2, 4321.0, True)
    ans = _llm_answer(cached)
    assert (ans.value, ans.latency_ms, ans.tokens_in) == (89000.0, 4321.0, 10)
    assert _llm_answer(LLMResult({"abstain": True, "answer": None}, 1, 1, 5.0, True)).abstain


# ── extraction cases ──


def test_every_generated_label_passes_the_verifier_when_proposed_perfectly():
    """A perfect extractor must score 100%: otherwise the verifier, not the model, is wrong."""
    from assertion_ledger.ingest.extractor import Proposal
    from bench.extraction import generated_cases, grade_case

    cases = generated_cases(SCENARIOS)
    assert len(cases) == 172  # 164 unstructured records + 8 legal withdrawal notices
    ungroundable = [c.id for c in cases if c.optional]
    assert all(i.startswith("injection-") for i in ungroundable)  # plan-less injected messages
    for case in cases:
        names = {sid: n for n, sid in reversed(case.names)}  # first registered name
        observed = case.doc.observed_at.date()
        facts = [
            {
                "subject_name": names[e.subject],
                "predicate": e.predicate,
                "value": str(e.value),
                "quote": case.doc.text,
                "effective_from": None if e.effective_from == observed else str(e.effective_from),
                "effective_to": str(e.effective_to) if e.effective_to else None,
                "end_inclusive": False,
                "supersedes_ref": None,
            }
            for e in case.expected
        ]
        withdrawals = [{"ref": w, "quote": case.doc.text} for w in case.withdrawals]
        graded = grade_case(case, Proposal(facts=facts, withdrawals=withdrawals), None)
        assert graded.verified["tp"] == len(case.expected), (case.id, graded.rejections)
        assert graded.verified["fp"] == 0 and graded.withdrawals["fn"] == 0, case.id


def test_hand_labelled_values_are_written_in_their_text():
    from assertion_ledger.ingest.quotes import value_in_quote
    from bench.extraction import hand_cases

    cases = hand_cases()
    assert len(cases) == 16
    for case in cases:
        registered = {sid for _, sid in case.names}
        for e in case.expected + case.optional:
            assert e.subject in registered, case.id
            assert value_in_quote(e.value, case.doc.text), case.id
