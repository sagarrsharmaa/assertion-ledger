"""Step 1 of the demo: build the ledger from a fictional company's folder.

    uv run python examples/demo_agent/build_ledger.py      # needs GEMINI_API_KEY

- The CRM export goes through a YAML mapping (no LLM), as structured exports should.
- The contracts and the Slack export go through the LLM extractor. Every proposed fact is
  verified (quote in the document, value in the quote, dates written, subject registered)
  before it is written, and it gets the source the manifest assigns, never one it claims.
"""

import os
import sys
from pathlib import Path

import yaml

from assertion_ledger import Document, Extractor, Ledger, Vocabulary, template_text
from assertion_ledger.llm.gemini import GeminiLLM

HERE = Path(__file__).parent
DOCS = HERE / "docs"
DB_PATH = HERE / "demo.db"
DB_URL = f"sqlite:///{DB_PATH}"


def build(llm=None, *, db_url: str = DB_URL, verbose: bool = True) -> Ledger:  # noqa: ANN001
    if db_url == DB_URL and DB_PATH.exists():
        DB_PATH.unlink()  # rebuild from scratch every time
    ledger = Ledger(db_url)
    ledger.activate_policy(template_text("b2b_saas_pricing"))  # contract > billing > CRM > Slack
    crm = ledger.import_csv(DOCS / "crm_export.csv", DOCS / "crm_mapping.yaml")
    if verbose:
        print(f"CRM export: {crm.imported} assertions via the mapper (no LLM)")

    extractor = Extractor(llm or GeminiLLM(), Vocabulary.load("template:b2b_saas_pricing"))
    manifest = yaml.safe_load((HERE / "manifest.yaml").read_text(encoding="utf-8"))
    for item in manifest["documents"]:
        doc = Document(
            text=(DOCS / item["file"]).read_text(encoding="utf-8"),
            source=item["source"],
            observed_at=item["observed_at"],
            source_ref=item["ref"],
        )
        result = ledger.ingest_document(doc, extractor)
        if not verbose:
            continue
        print(f"\n{item['file']}  [{item['source']}]")
        for a in result.assertions:
            link = f"  (supersedes {a.supersedes_id})" if a.supersedes_id else ""
            print(f"  + {a.subject} · {a.predicate} = {a.value}{link}")
        for r in result.rejected:
            print(f"  - rejected: {r.reason} ({r.detail})")
        for w in result.warnings:
            print(f"  ! {w}")
    return ledger


if __name__ == "__main__":
    if not os.environ.get("GEMINI_API_KEY"):
        try:
            from dotenv import load_dotenv

            load_dotenv(HERE.parent.parent / ".env")
        except ImportError:
            pass
    if not os.environ.get("GEMINI_API_KEY"):
        sys.exit("set GEMINI_API_KEY first")
    build()
    print(f"\nledger written to {DB_PATH}")
