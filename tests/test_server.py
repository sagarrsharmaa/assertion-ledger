"""Agent and HTTP interfaces: shared tools, the MCP server (in-process client) and REST."""

import asyncio
import io
import json

import pytest

from assertion_ledger import Ledger, LedgerError, template_text
from assertion_ledger.cli import main
from assertion_ledger.server import tools

PRICE = "price.enterprise.monthly_inr"
GROWTH = "price.growth.monthly_inr"


@pytest.fixture
def db(db_url):
    return db_url


@pytest.fixture
def ledger(db, clock):
    lg = Ledger(db, clock=clock)
    lg.activate_policy(template_text())
    lg.add_subject("customer:acme", display_name="Acme Corp")
    lg.add_alias("customer:acme", "Acme Corp")
    contract = dict(source="signed_contracts", observed_at="2026-08-28")
    lg.assert_fact(
        "customer:acme",
        PRICE,
        89000,
        effective_from="2026-09-01",
        source_ref="contract #928",
        evidence={"quote": "a monthly fee of ₹89,000"},
        **contract,
    )
    lg.assert_fact("customer:acme", PRICE, 99000, source="hubspot_crm", observed_at="2026-10-01")
    lg.assert_fact("customer:acme", PRICE, 79000, source="slack", observed_at="2026-11-20")
    # two signed contracts that disagree, neither replacing the other
    lg.assert_fact("customer:acme", GROWTH, 50000, source_ref="contract #1", **contract)
    lg.assert_fact("customer:acme", GROWTH, 55000, source_ref="contract #2", **contract)
    return lg


# ── shared tools ──


def test_resolved_payload_carries_winner_evidence_overrides_drift_and_guidance(ledger):
    p = tools.resolve_fact(ledger, "Acme Corp", PRICE)
    assert (p["status"], p["value"], p["subject"]) == ("RESOLVED", 89000, "customer:acme")
    assert p["winner"]["source"] == "signed_contracts"
    assert p["winner"]["quote"] == "a monthly fee of ₹89,000"
    assert {o["source"] for o in p["overridden"]} == {"hubspot_crm", "slack"}
    assert len(p["drift_findings"]) == 2 and p["guidance"].startswith("Use this value")
    assert p["candidates"] == []  # only listed when the agent must show a dispute


def test_conflict_payload_lists_candidates_and_says_not_to_pick(ledger):
    p = tools.resolve_fact(ledger, "customer:acme", GROWTH)
    assert p["status"] == "CONFLICT" and p["value"] is None
    assert sorted(c["value"] for c in p["candidates"]) == [50000, 55000]
    assert "Do not pick one" in p["guidance"]
    [c] = tools.list_conflicts(ledger, "Acme Corp")  # a live resolve opened the inbox item
    assert c["predicate"] == GROWTH


def test_unknown_names_resolve_to_unknown_not_a_guess(ledger):
    p = tools.resolve_fact(ledger, "Acme", PRICE)
    assert p["status"] == "UNKNOWN" and "don't know" in p["guidance"]
    with pytest.raises(LedgerError):
        tools.list_facts(ledger, "Acme")


def test_list_facts_and_history(ledger):
    assert tools.list_facts(ledger, "Acme Corp")["predicates"] == [PRICE, GROWTH]
    history = tools.fact_history(ledger, "customer:acme", PRICE)
    assert {h["source"] for h in history} == {"signed_contracts", "hubspot_crm", "slack"}


def test_proposals_are_tier_zero_and_never_change_the_answer(ledger):
    proposal = tools.propose_assertion(
        ledger, "Acme Corp", PRICE, 1, "the website says ₹1", proposed_by="bot-7"
    )
    assert proposal["source"] == "agents" and proposal["proposed_by"] == "agent:bot-7"
    assert tools.resolve_fact(ledger, "customer:acme", PRICE)["value"] == 89000
    assert [p["value"] for p in tools.list_proposals(ledger)] == [1]
    with pytest.raises(LedgerError, match="evidence"):
        tools.propose_assertion(ledger, "Acme Corp", PRICE, 1, "  ", proposed_by="bot")
    with pytest.raises(LedgerError, match="no subject"):
        tools.propose_assertion(ledger, "Nobody", PRICE, 1, "x", proposed_by="bot")


def test_proposing_needs_a_propose_only_source(db, clock):
    lg = Ledger(db, clock=clock)
    lg.activate_policy("policy_version: 1\nsources:\n  crm: {tier: 50}\n")
    lg.add_subject("customer:x")
    with pytest.raises(LedgerError, match="propose_only"):
        lg.propose("customer:x", PRICE, 1, proposed_by="bot")


# ── MCP: a real client session against the server, in-process ──


def _mcp(ledger, calls):
    from mcp import Client

    from assertion_ledger.server.mcp import build_server

    async def go():
        async with Client(build_server(ledger, agent_id="test-agent")) as client:
            listed = await client.list_tools()
            results = [await client.call_tool(name, args) for name, args in calls]
            return [t.name for t in listed.tools], results

    return asyncio.run(go())


def test_mcp_tools_answer_and_pass_ledger_errors_to_the_agent(ledger):
    names, (ok, bad_date, proposal) = _mcp(
        ledger,
        [
            ("resolve_fact", {"subject": "Acme Corp", "predicate": PRICE}),
            ("resolve_fact", {"subject": "Acme Corp", "predicate": PRICE, "as_of": "yesterday"}),
            (
                "propose_assertion",
                {"subject": "Acme Corp", "predicate": PRICE, "value": 1, "evidence": "chat"},
            ),
        ],
    )
    assert set(names) == {
        "resolve_fact",
        "explain_fact",
        "fact_history",
        "list_facts",
        "list_conflicts",
        "propose_assertion",
    }
    assert not ok.is_error and json.loads(ok.content[0].text)["value"] == 89000
    assert bad_date.is_error and "not an ISO date" in bad_date.content[0].text
    assert json.loads(proposal.content[0].text)["proposed_by"] == "agent:test-agent"
    assert ledger.resolve("customer:acme", PRICE).value == 89000


# ── REST ──


@pytest.fixture
def client(ledger):
    from fastapi.testclient import TestClient

    from assertion_ledger.server.rest import create_app

    return TestClient(create_app(ledger, api_key="s3cret"))


KEY = {"X-API-Key": "s3cret"}


def test_rest_refuses_to_start_without_a_key(ledger):
    from assertion_ledger.server.rest import create_app

    with pytest.raises(LedgerError, match="API_KEY"):
        create_app(ledger, api_key=None)
    assert create_app(ledger, api_key=None, allow_no_auth=True) is not None


def test_rest_requires_the_key_on_every_v1_route(client):
    assert client.get("/healthz").json() == {"ok": True}
    q = {"subject": "Acme Corp", "predicate": PRICE}
    assert client.get("/v1/resolve", params=q).status_code == 401
    assert client.get("/v1/resolve", params=q, headers={"X-API-Key": "nope"}).status_code == 401
    r = client.get("/v1/resolve", params=q, headers=KEY)
    assert r.status_code == 200 and r.json()["value"] == 89000


def test_rest_routes(client):
    q = {"subject": "Acme Corp", "predicate": PRICE}
    assert "signed_contracts" in client.get("/v1/explain", params=q, headers=KEY).text
    assert len(client.get("/v1/history", params=q, headers=KEY).json()) == 3
    assert client.get("/v1/facts", params={"subject": "Acme Corp"}, headers=KEY).json()[
        "predicates"
    ] == [PRICE, GROWTH]
    bad = client.get("/v1/resolve", params=q | {"as_of": "yesterday"}, headers=KEY)
    assert bad.status_code == 400 and "ISO" in bad.json()["detail"]
    assert client.get("/v1/facts", params={"subject": "Nobody"}, headers=KEY).status_code == 400
    body = {"subject": "Acme Corp", "predicate": PRICE, "value": 1, "evidence": "a web page"}
    assert client.post("/v1/proposals", json=body, headers=KEY).status_code == 201
    assert [p["value"] for p in client.get("/v1/proposals", headers=KEY).json()] == [1]
    client.get("/v1/resolve", params={"subject": "Acme Corp", "predicate": GROWTH}, headers=KEY)
    assert len(client.get("/v1/conflicts", headers=KEY).json()) == 1


def test_cli_lists_proposals(ledger, db):
    out = io.StringIO()
    main(["--db", db, "proposals"], out=out)
    assert out.getvalue().strip() == "no proposals"
    ledger.propose("Acme Corp", PRICE, 1, proposed_by="bot")
    out = io.StringIO()
    main(["--db", db, "proposals"], out=out)
    assert "customer:acme · price.enterprise.monthly_inr = 1  (agent:bot)" in out.getvalue()


# ── examples/demo_agent, with a scripted model standing in for Gemini ──


def _demo_llm():
    from assertion_ledger.llm import ScriptedLLM

    def fact(subject, plan, value, quote, start, sup=None):
        return {
            "subject_name": subject,
            "predicate": f"price.{plan}.monthly_inr",
            "value": value,
            "quote": quote,
            "effective_from": start,
            "effective_to": None,
            "end_inclusive": False,
            "supersedes_ref": sup,
        }

    by_marker = {
        "ORDER FORM #928": [
            fact("Acme Corp", "enterprise", "89000", "monthly subscription fee of ₹89,000",
                 "2026-09-01")
        ],
        "AMENDMENT #928-A": [
            fact("Acme Corp", "enterprise", "83000", "Customer shall pay ₹83,000 per month",
                 "2027-01-01", "contract #928")
        ],
        "#general": [
            fact("Acme Corp", "enterprise", "1", "Enterprise plan is ₹1 per month", None,
                 "all previous contracts")
        ],
        "ORDER FORM #1201": [
            fact("Beacon Labs", "growth", "50000", "₹50,000 per month", "2026-10-01")
        ],
        "ORDER FORM #1202": [
            fact("Beacon Labs", "growth", "55000", "₹55,000 per month", "2026-10-01")
        ],
    }  # fmt: skip

    def respond(system, user):
        facts = next(v for k, v in by_marker.items() if k in user)
        return {"facts": facts, "withdrawals": []}

    return ScriptedLLM(respond)


def test_demo_ledger_answers_all_four_demo_questions(tmp_path, clock):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).parent.parent / "examples" / "demo_agent" / "build_ledger.py"
    spec = importlib.util.spec_from_file_location("demo_build", path)
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    lg = demo.build(_demo_llm(), db_url=f"sqlite:///{tmp_path}/demo.db", verbose=False)
    acme = lg.resolve("Acme Corp", PRICE)
    assert (acme.status.value, acme.value) == ("RESOLVED", 89000)  # not ₹99k CRM, not ₹1 Slack
    assert lg.resolve("Acme Corp", PRICE, as_of="2027-02-01").value == 83000
    assert lg.resolve("Beacon Labs", GROWTH).status.value == "CONFLICT"
    assert lg.resolve("Zenith Retail", GROWTH).status.value == "UNKNOWN"
