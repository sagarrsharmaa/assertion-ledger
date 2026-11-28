"""The CLI and examples/quickstart.py."""

import importlib.util
import io
import json
from pathlib import Path

from assertion_ledger.cli import main
from assertion_ledger.models import Status

ROOT = Path(__file__).parent.parent
EXAMPLES = ROOT / "examples" / "acme"


def cli(db: str, *args: str) -> tuple[int, str]:
    out = io.StringIO()
    code = main(["--db", db, *args], out=out)
    return code, out.getvalue()


def test_cli_end_to_end(tmp_path):
    db = f"sqlite:///{tmp_path}/cli.db"
    assert cli(db, "policy", "activate", "template:b2b_saas_pricing") == (
        0,
        "activated policy v1\n",
    )
    code, out = cli(
        db,
        "import",
        str(EXAMPLES / "crm_export.csv"),
        "--mapping",
        str(EXAMPLES / "crm_mapping.yaml"),
    )
    assert code == 0 and "imported 2" in out
    code, contract_id = cli(
        db,
        "assert",
        "customer:acme",
        "price.enterprise.monthly_inr",
        "89000",
        "--source",
        "signed_contracts",
        "--effective-from",
        "2026-09-01",
        "--ref",
        "contract #928",
        "--page",
        "4",
    )
    assert code == 0 and contract_id.startswith("as_")

    code, out = cli(db, "resolve", "Acme Corp", "price.enterprise.monthly_inr", "--json")
    payload = json.loads(out)
    assert payload["status"] == "RESOLVED"
    assert payload["value"] == 89000
    assert payload["winner"]["evidence"]["page"] == 4

    assert "8. drift" in cli(db, "explain", "customer:acme", "price.enterprise.monthly_inr")[1]
    assert "hubspot_crm says 99000" in cli(db, "drift")[1]
    assert cli(db, "conflicts")[1] == "no conflicts\n"
    assert "asserted" in cli(db, "history", "customer:acme", "price.enterprise.monthly_inr")[1]


def test_cli_errors_exit_nonzero(tmp_path, capsys):
    db = f"sqlite:///{tmp_path}/cli.db"
    cli(db, "policy", "activate", "template:b2b_saas_pricing")
    code, _ = cli(db, "assert", "customer:acme", "price.x", "1", "--source", "nope")
    assert code == 1
    assert "unknown source" in capsys.readouterr().err


def test_quickstart_deliverable():
    spec = importlib.util.spec_from_file_location("quickstart", ROOT / "examples" / "quickstart.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    results = module.main(verbose=False)
    assert results["resolved"].status is Status.RESOLVED
    assert results["resolved"].value == 89000  # contract beats CRM, Slack and the injection
    assert results["conflict"].status is Status.CONFLICT
    assert results["settled"].value == 85000


def test_cli_extract_writes_verified_facts_and_reports_rejections(tmp_path, monkeypatch):
    from assertion_ledger import cli
    from assertion_ledger.llm import ScriptedLLM

    db = f"sqlite:///{tmp_path}/cli.db"
    doc = tmp_path / "contract.md"
    doc.write_text(
        "Order Form #928, Acme Corp, signed 28 August 2026: Acme Corp shall pay ₹89,000 per "
        "month for the Enterprise plan, effective 1 September 2026.",
        encoding="utf-8",
    )
    fact = {
        "subject_name": "customer:acme",
        "predicate": "price.enterprise.monthly_inr",
        "value": "89000",
        "quote": "Acme Corp shall pay ₹89,000 per month",
        "effective_from": "2026-09-01",
        "effective_to": None,
        "end_inclusive": False,
        "supersedes_ref": None,
    }
    llm = ScriptedLLM([{"facts": [fact, fact | {"value": "98000"}], "withdrawals": []}])
    monkeypatch.setattr(cli, "_make_llm", lambda model: llm)
    assert (
        main(["--db", db, "policy", "activate", "template:b2b_saas_pricing"], out=io.StringIO())
        == 0
    )
    assert main(["--db", db, "assert", "customer:acme", "x.y", "1", "--source", "slack"]) == 0
    out = io.StringIO()
    code = main(
        ["--db", db, "extract", str(doc), "--source", "signed_contracts",
         "--observed-at", "2026-08-28", "--ref", "contract #928"],
        out=out,
    )  # fmt: skip
    text = out.getvalue()
    assert code == 0
    assert "customer:acme · price.enterprise.monthly_inr = 89000" in text
    assert "rejected fact 1: value_not_in_quote" in text
    res = io.StringIO()
    main(["--db", db, "resolve", "customer:acme", "price.enterprise.monthly_inr"], out=res)
    assert res.getvalue().startswith("RESOLVED 89000 (from signed_contracts)")
