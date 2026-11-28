"""Graphiti importer: episodes (raw text + provenance) become verified ledger assertions."""

from dataclasses import dataclass
from datetime import datetime

from assertion_ledger import Ledger, template_text
from assertion_ledger.ingest.extractor import Extractor, Vocabulary
from assertion_ledger.integrations.graphiti import episode_ref, import_episodes, map_source
from assertion_ledger.llm import ScriptedLLM
from tests.conftest import day

PRICE = "price.enterprise.monthly_inr"
SOURCES = {
    "Signed customer contract*": "signed_contracts",
    "HubSpot CRM record export": "hubspot_crm",
    "Slack message*": "slack",
}


@dataclass
class Episode:
    uuid: str
    content: str
    source_description: str
    valid_at: datetime
    created_at: datetime = day(2026, 11, 26)


EPISODES = [  # experiments/graphiti_newest_wins.py's episodes, which Graphiti resolved newest-wins
    Episode("e1", "CRM record for customer Acme Corp: plan = Enterprise, monthly price = ₹99,000.",
            "HubSpot CRM record export", day(2026, 6, 1)),
    Episode("e2", "Contract #928 with Acme Corp, signed 28 August 2026. Page 4: Acme Corp shall "
            "pay a monthly fee of ₹89,000 for the Enterprise plan, effective 1 September 2026.",
            "Signed customer contract #928, page 4", day(2026, 8, 28)),
    Episode("e3", "sales_rep: fyi we gave Acme Corp ₹79k per month on the Enterprise plan",
            "Slack message in #sales", day(2026, 11, 20)),
    Episode("e4", "notes from a call", "Zoom transcript", day(2026, 11, 21)),
]  # fmt: skip


def _fact(value, quote, start=None):
    return {
        "subject_name": "Acme Corp",
        "predicate": PRICE,
        "value": value,
        "quote": quote,
        "effective_from": start,
        "effective_to": None,
        "end_inclusive": False,
        "supersedes_ref": None,
    }


def _llm():
    by_text = {
        "CRM record": [_fact("99000", "monthly price = ₹99,000")],
        "Contract #928": [_fact("89000", "a monthly fee of ₹89,000", "2026-09-01")],
        "sales_rep": [_fact("79000", "₹79k per month")],
    }
    return ScriptedLLM(
        lambda system, user: {
            "facts": next(v for k, v in by_text.items() if k in user),
            "withdrawals": [],
        }
    )


def _ledger(db_url, clock):
    lg = Ledger(db_url, clock=clock)
    lg.activate_policy(template_text())
    lg.add_subject("customer:acme", display_name="Acme Corp")
    return lg


def test_map_source_prefers_exact_then_longest_glob():
    assert map_source("Slack message in #sales", SOURCES) == "slack"
    assert map_source("HubSpot CRM record export", SOURCES) == "hubspot_crm"
    assert map_source("Zoom transcript", SOURCES) is None
    assert (
        map_source("Slack message in #legal", {"Slack*": "slack", "Slack message in #legal": "x"})
        == "x"
    )


def test_import_restores_the_contract_that_graphiti_invalidated(db_url, clock):
    lg = _ledger(db_url, clock)
    vocab = Vocabulary.load("template:b2b_saas_pricing")
    report = import_episodes(lg, Extractor(_llm(), vocab), EPISODES, source_map=SOURCES)
    assert report.assertions == 3
    assert report.skipped == [("e4", "unmapped source 'Zoom transcript'")]  # never guessed
    res = lg.resolve("Acme Corp", PRICE, as_of="2026-11-25")
    assert (res.value, res.winner.source) == (89000, "signed_contracts")  # Graphiti said ₹79k
    assert res.winner.source_ref == episode_ref("e2")
    # idempotent: a second import writes nothing
    again = import_episodes(lg, Extractor(_llm(), vocab), EPISODES, source_map=SOURCES)
    assert again.assertions == 0 and len(again.skipped) == 4


def test_unregistered_target_source_is_skipped(db_url, clock):
    lg = _ledger(db_url, clock)
    vocab = Vocabulary.load("template:b2b_saas_pricing")
    report = import_episodes(
        lg, Extractor(_llm(), vocab), EPISODES[:1], source_map={"HubSpot*": "salesforce"}
    )
    assert report.skipped == [("e1", "source 'salesforce' is not registered")]
