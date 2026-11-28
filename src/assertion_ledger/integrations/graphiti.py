"""Graphiti importer: Graphiti keeps remembering, the ledger decides (ADR-021).

Graphiti stores raw **episodes** (the source text, a `source_description`, a reference
time) and derives **edges** from them with an LLM, invalidating older edges when newer
ones contradict them ("newest wins"). The importer reads the EPISODES, not the edges:
- quote verification then checks the original text, not Graphiti's paraphrase;
- Graphiti's newest-wins invalidation is exactly the judgement the ledger replaces.

Authority comes from provenance (ADR-013), so every episode's `source_description` must be
mapped to a registered ledger source. Unmapped episodes are skipped and reported, never guessed.

    from assertion_ledger.integrations.graphiti import fetch_episodes, import_episodes
    episodes = await fetch_episodes(driver, ["acme_demo"])     # needs graphiti-core
    report = import_episodes(ledger, extractor, episodes, source_map={
        "Signed customer contract*": "signed_contracts",
        "HubSpot CRM*": "hubspot_crm",
        "Slack message*": "slack",
    })
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from fnmatch import fnmatchcase
from typing import Any, Protocol

from assertion_ledger.ingest.extractor import Document, Extractor
from assertion_ledger.ledger import DocumentIngest, Ledger


class EpisodeLike(Protocol):
    """The fields of graphiti_core.nodes.EpisodicNode the importer uses."""

    uuid: str
    content: str
    source_description: str
    valid_at: datetime  # Graphiti's reference time: when the episode happened
    created_at: datetime


@dataclass
class GraphitiImport:
    imported: list[tuple[str, DocumentIngest]] = field(default_factory=list)  # (uuid, result)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (uuid, reason)

    @property
    def assertions(self) -> int:
        return sum(len(r.assertions) for _, r in self.imported)


def map_source(description: str, source_map: Mapping[str, str]) -> str | None:
    """Exact key first, then the longest matching glob ("Slack message*")."""
    if description in source_map:
        return source_map[description]
    matches = [p for p in source_map if fnmatchcase(description, p)]
    return source_map[max(matches, key=len)] if matches else None


def episode_ref(uuid: str) -> str:
    return f"graphiti episode {uuid}"


def import_episodes(
    ledger: Ledger,
    extractor: Extractor,
    episodes: Iterable[EpisodeLike],
    *,
    source_map: Mapping[str, str],
    subject_names: list[str] | None = None,
) -> GraphitiImport:
    """Run each episode through extraction + verification as a ledger Document.

    Idempotent: an episode whose facts are already in the ledger (by source_ref) is skipped.
    """
    report = GraphitiImport()
    for ep in sorted(episodes, key=lambda e: e.valid_at or e.created_at):
        source = map_source(ep.source_description or "", source_map)
        if source is None:
            report.skipped.append((ep.uuid, f"unmapped source {ep.source_description!r}"))
            continue
        if not ledger.store.source_exists(source):
            report.skipped.append((ep.uuid, f"source {source!r} is not registered"))
            continue
        ref = episode_ref(ep.uuid)
        if any(a.source_ref == ref for a in ledger.store.assertions_with_ref_containing(ep.uuid)):
            report.skipped.append((ep.uuid, "already imported"))
            continue
        if not (ep.content or "").strip():
            report.skipped.append((ep.uuid, "empty episode"))
            continue
        doc = Document(
            text=ep.content,
            source=source,
            observed_at=ep.valid_at or ep.created_at,
            source_ref=ref,
        )
        report.imported.append(
            (ep.uuid, ledger.ingest_document(doc, extractor, subject_names=subject_names))
        )
    return report


async def fetch_episodes(driver: Any, group_ids: list[str]) -> list[Any]:
    """All episodes in the given Graphiti groups (needs graphiti-core; reads only)."""
    try:
        from graphiti_core.nodes import EpisodicNode
    except ImportError as exc:  # pragma: no cover - depends on the environment
        from assertion_ledger.errors import LedgerError

        raise LedgerError(
            'the Graphiti importer needs: pip install "assertion-ledger[graphiti]"'
        ) from exc
    return await EpisodicNode.get_by_group_ids(driver, group_ids)
