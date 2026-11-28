"""assertion-ledger: decides which business fact an AI agent should trust when sources conflict.

    from assertion_ledger import Ledger, template_text

Memory stores remember. The ledger decides.
"""

from assertion_ledger.errors import LedgerError, MappingError, PolicyError
from assertion_ledger.explain import format_resolution
from assertion_ledger.ingest import Document, Extractor, Vocabulary
from assertion_ledger.ledger import DocumentIngest, ImportResult, Ledger
from assertion_ledger.models import (
    Approval,
    Assertion,
    CandidateView,
    Conflict,
    DriftFinding,
    Evidence,
    HistoryEvent,
    Resolution,
    Retraction,
    Status,
)
from assertion_ledger.policy import compile_policy, template_text
from assertion_ledger.resolver import resolve

__version__ = "0.1.0"

__all__ = [
    "Document",
    "DocumentIngest",
    "Extractor",
    "Vocabulary",
    "Approval",
    "Assertion",
    "CandidateView",
    "Conflict",
    "DriftFinding",
    "Evidence",
    "HistoryEvent",
    "ImportResult",
    "Ledger",
    "LedgerError",
    "MappingError",
    "PolicyError",
    "Resolution",
    "Retraction",
    "Status",
    "compile_policy",
    "format_resolution",
    "resolve",
    "template_text",
]
