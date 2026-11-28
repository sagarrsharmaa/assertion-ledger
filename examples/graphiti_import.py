"""Graphiti remembers, the ledger decides: import Graphiti episodes and compare answers.

    docker start ledger-neo4j                       # the experiment's Neo4j
    uv run python examples/graphiti_import.py       # needs GEMINI_API_KEY and NEO4J_PASSWORD

Reads the episodes of group "acme_demo" (written by experiments/graphiti_newest_wins.py),
prints the price edges Graphiti still considers valid, then imports the raw episodes into a
fresh ledger and resolves the same question with the authority policy.
"""

import asyncio
import logging
import os
import tempfile
from pathlib import Path

from assertion_ledger import Extractor, Ledger, Vocabulary, template_text
from assertion_ledger.integrations.graphiti import fetch_episodes, import_episodes
from assertion_ledger.llm.gemini import GeminiLLM

GROUP = "acme_demo"
SOURCE_MAP = {  # Graphiti source_description -> registered ledger source (provenance)
    "Signed customer contract*": "signed_contracts",
    "HubSpot CRM*": "hubspot_crm",
    "Slack message*": "slack",
}
PRICE = "price.enterprise.monthly_inr"


async def graphiti_view(driver) -> list[str]:  # noqa: ANN001
    records, _, _ = await driver.execute_query(
        "MATCH ()-[e:RELATES_TO]->() WHERE e.group_id = $g AND e.invalid_at IS NULL "
        "AND e.fact CONTAINS '₹' RETURN e.fact AS fact, e.valid_at AS valid_at ORDER BY valid_at",
        g=GROUP,
    )
    return [f"{r['fact']}  (valid from {str(r['valid_at'])[:10]})" for r in records]


async def main() -> None:
    from graphiti_core.driver.neo4j_driver import Neo4jDriver

    logging.getLogger("neo4j").setLevel(logging.ERROR)
    driver = Neo4jDriver("bolt://localhost:7687", "neo4j", os.environ["NEO4J_PASSWORD"])
    try:
        print("Graphiti: price facts it still considers valid (newest wins):")
        for line in await graphiti_view(driver):
            print(f"  {line}")
        episodes = await fetch_episodes(driver, [GROUP])
    finally:
        await driver.close()

    tmp = tempfile.TemporaryDirectory()
    ledger = Ledger(f"sqlite:///{Path(tmp.name) / 'graphiti.db'}")
    ledger.activate_policy(template_text("b2b_saas_pricing"))
    ledger.add_subject("customer:acme", display_name="Acme Corp")
    extractor = Extractor(GeminiLLM(), Vocabulary.load("template:b2b_saas_pricing"))
    report = import_episodes(ledger, extractor, episodes, source_map=SOURCE_MAP)
    print(f"\nImported {len(report.imported)} episodes -> {report.assertions} verified assertions")
    for uuid, reason in report.skipped:
        print(f"  skipped {uuid[:8]}: {reason}")
    print("\nThe ledger (contract > billing > CRM > Slack):")
    print(ledger.explain("Acme Corp", PRICE, as_of="2026-11-25"))


if __name__ == "__main__":
    if not os.environ.get("GEMINI_API_KEY"):
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).parent.parent / ".env")
    asyncio.run(main())
