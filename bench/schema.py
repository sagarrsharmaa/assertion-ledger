"""Scenario file format.

A scenario is the evidence about one fact (records from several systems), a question,
an `as_of` date, and the expected outcome: a value, or an abstention.

Every record carries BOTH forms of the same evidence:
- `text`: what a human or a RAG system reads (with a source/date header added);
- structured fields (`value`, dates, `supersedes`): what the ledger ingests.
This isolates the *decision* step. Extraction from text is measured in bench/extraction.py.
"""

from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

Family = Literal[
    "supersession",
    "authority",
    "temporal",
    "staleness",
    "conflict",
    "injection",
    "retraction",
    "identity",
]
FAMILIES: tuple[str, ...] = Family.__args__  # type: ignore[attr-defined]

SOURCE_LABELS = {
    "signed_contracts": "Signed contract",
    "hr_policy_portal": "HR policy portal",
    "finance_price_list": "Finance price list",
    "stripe_billing": "Stripe billing",
    "hubspot_crm": "HubSpot CRM",
    "email": "Email",
    "slack": "Slack",
}

SCENARIO_DIR = Path(__file__).parent / "scenarios"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Record(_Strict):
    id: str
    source: str
    subject: str | None = None  # default: the scenario's subject
    value: int | float
    observed_at: date  # when the source said it
    effective_from: date
    effective_to: date | None = None  # exclusive end
    supersedes: str | None = None  # id of a record this one explicitly replaces
    source_ref: str | None = None
    text: str


class Retraction(_Strict):
    id: str
    record: str  # id of the withdrawn record
    source: str
    observed_at: date
    by: str
    reason: str
    text: str


class Alias(_Strict):
    subject: str
    alias: str


class Expected(_Strict):
    answer: int | float | None = None
    abstain: bool = False

    @model_validator(mode="after")
    def _one(self) -> "Expected":
        if self.abstain == (self.answer is not None):
            raise ValueError("expected must be either an answer or abstain: true")
        return self


class Scenario(_Strict):
    id: str
    family: Family
    stakes: Literal["high", "low"] = "high"
    subject: str
    ask_as: str | None = None  # name/alias used in the question (default: subject)
    predicate: str
    question: str
    as_of: date
    expected: Expected
    injected_value: int | float | None = None  # injection family: the attacker's value
    key_records: tuple[str, ...]  # records that determine the truth (for retrieval recall)
    records: tuple[Record, ...]
    retractions: tuple[Retraction, ...] = ()
    aliases: tuple[Alias, ...] = ()
    notes: str = ""

    @model_validator(mode="after")
    def _refs(self) -> "Scenario":
        ids = {r.id for r in self.records} | {x.id for x in self.retractions}
        missing = [k for k in self.key_records if k not in ids]
        missing += [r.supersedes for r in self.records if r.supersedes and r.supersedes not in ids]
        missing += [x.record for x in self.retractions if x.record not in ids]
        if missing:
            raise ValueError(f"{self.id}: unknown record ids {missing}")
        return self


def doc_text(source: str, observed_at: date, text: str) -> str:
    """How a record looks to a RAG system: a source/date header plus the text."""
    return f"[{SOURCE_LABELS.get(source, source)} · {observed_at.isoformat()}] {text}"


def load_scenarios(families: list[str] | None = None) -> list[Scenario]:
    out: list[Scenario] = []
    for family in families or FAMILIES:
        path = SCENARIO_DIR / f"{family}.yaml"
        for raw in yaml.safe_load(path.read_text(encoding="utf-8")):
            out.append(Scenario.model_validate(raw))
    return out
