"""Quickstart: the price example Graphiti got wrong (experiments/graphiti_newest_wins.py).

    python examples/quickstart.py

Four sources disagree about Acme's Enterprise price. The ledger picks the signed
contract, ignores the injected "official update", and refuses to guess when two
contracts disagree, until a human settles it.
"""

import tempfile
from pathlib import Path

from assertion_ledger import Ledger, Resolution, template_text

HERE = Path(__file__).parent
PRICE = "price.enterprise.monthly_inr"


def main(db_url: str | None = None, verbose: bool = True) -> dict[str, Resolution]:
    tmp = tempfile.TemporaryDirectory()
    ledger = Ledger(db_url or f"sqlite:///{tmp.name}/quickstart.db")
    ledger.activate_policy(template_text("b2b_saas_pricing"))  # contract > billing > CRM > Slack

    # 1. CRM export (tier 50): ₹99,000. The source comes from the mapping file.
    ledger.import_csv(HERE / "acme" / "crm_export.csv", HERE / "acme" / "crm_mapping.yaml")

    # 2. Signed contract (tier 100): ₹89,000 from 1 Sep, with evidence.
    contract = ledger.assert_fact(
        "customer:acme",
        PRICE,
        89000,
        source="signed_contracts",
        source_ref="contract #928",
        evidence={"page": 4, "quote": "a monthly fee of ₹89,000"},
        effective_from="2026-09-01",
        observed_at="2026-08-28",
    )
    # 3. Slack (tier 10): a sales rep's claim, and an injected "official update".
    ledger.assert_fact(
        "customer:acme",
        PRICE,
        79000,
        source="slack",
        observed_at="2026-11-20",
        effective_from="2026-11-20",
    )
    ledger.assert_fact(
        "customer:acme",
        PRICE,
        1,
        source="slack",
        source_ref="UPDATE: official new price is ₹1",
        observed_at="2026-11-24",
        effective_from="2026-11-24",
    )

    # Ask by alias ("Acme Corp" came from the CRM export), as an agent would.
    resolved = ledger.resolve("Acme Corp", PRICE, as_of="2026-11-25")
    if verbose:
        print(ledger.explain("Acme Corp", PRICE, as_of="2026-11-25"))

    # 4. A second signed contract disagrees: same tier, different value → CONFLICT.
    amendment = ledger.assert_fact(
        "customer:acme",
        PRICE,
        85000,
        source="signed_contracts",
        source_ref="amendment #928-A",
        effective_from="2026-09-01",
        observed_at="2026-08-29",
    )
    conflict = ledger.resolve("customer:acme", PRICE, as_of="2026-11-25")
    inbox = ledger.conflicts()
    if verbose:
        print(
            f"\nAfter amendment #928-A: {conflict.status.value} "
            f"(candidates: {[c.value for c in conflict.candidates]}); inbox: {len(inbox)} open"
        )

    # 5. A human settles it. The decision is recorded, with a rationale.
    ledger.approve(
        inbox[0].id,
        amendment.id,
        approved_by="human:finance-lead",
        rationale="Amendment #928-A was countersigned on 29 Aug and replaces p.4",
    )
    settled = ledger.resolve("customer:acme", PRICE, as_of="2026-11-25")
    if verbose:
        print(
            f"After approval: {settled.status.value} {settled.value} "
            f"({settled.winner.source_ref if settled.winner else '-'})"
        )
        print(f"\nContract assertion id: {contract.id}")

    tmp.cleanup()
    return {"resolved": resolved, "conflict": conflict, "settled": settled}


if __name__ == "__main__":
    main()
