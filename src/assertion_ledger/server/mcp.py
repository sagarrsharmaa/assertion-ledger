"""MCP server: agents ask the ledger instead of guessing (ADR-020).

    pip install "assertion-ledger[mcp]"
    assertion-ledger --db sqlite:///ledger.db mcp        # stdio transport

Claude Desktop / Claude Code config:
    {"command": "assertion-ledger", "args": ["--db", "sqlite:////abs/path/ledger.db", "mcp"]}

stdio only for now: the client launches the server as a local process, so there is no
network listener to protect. A network transport must ship with auth on (§7.6).
"""

import functools
from collections.abc import Callable
from typing import Any, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from assertion_ledger.errors import LedgerError
from assertion_ledger.ledger import Ledger
from assertion_ledger.server import tools

F = TypeVar("F", bound=Callable[..., Any])


def _anticipated(fn: F) -> F:
    """Ledger errors ("no subject named 'Acme'", a bad date) are answers the agent should
    read, so they become ToolError (message passed through). Anything else stays a crash,
    whose details the SDK keeps on the server."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (LedgerError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    return wrapper  # type: ignore[return-value]


INSTRUCTIONS = """\
This server decides which business fact is true (prices, limits, plans) when company systems
disagree. Use it instead of guessing from documents or memory.
1. Call resolve_fact. If you don't know the predicate name, call list_facts first.
2. RESOLVED: use the value and cite its source. CONFLICT, UNKNOWN, STALE or PENDING_APPROVAL: do
   not guess. Tell the user the fact is unresolved and why (the response's `guidance` says how).
3. You cannot write facts. propose_assertion only files a suggestion for a human to review."""


def build_server(ledger: Ledger, *, agent_id: str = "agent") -> MCPServer:
    server = MCPServer("assertion-ledger", instructions=INSTRUCTIONS)
    caller = f"mcp:{agent_id}"

    @server.tool()
    @_anticipated
    def resolve_fact(subject: str, predicate: str, as_of: str | None = None) -> dict[str, Any]:
        """Which value of a business fact is true, decided by the company's authority policy.

        subject: a customer, policy or product, by id ("customer:acme") or registered name
        ("Acme Corp"). predicate: e.g. "price.enterprise.monthly_inr". as_of: optional ISO
        date ("2026-12-01") to ask about another day; default is now.
        Returns status (RESOLVED | CONFLICT | UNKNOWN | STALE | PENDING_APPROVAL), the value
        if RESOLVED, the winning source with its quote, what was overridden and why, and
        `guidance` on how to answer.
        """
        return tools.resolve_fact(ledger, subject, predicate, as_of=as_of, caller=caller)

    @server.tool()
    @_anticipated
    def explain_fact(subject: str, predicate: str, as_of: str | None = None) -> str:
        """A human-readable explanation of a resolution: winner, losers, drift and every
        decision step. Use it when the user asks why."""
        return tools.explain_fact(ledger, subject, predicate, as_of=as_of)

    @server.tool()
    @_anticipated
    def fact_history(subject: str, predicate: str) -> list[dict[str, Any]]:
        """Timeline of a fact: every claim, retraction and approval, in the order the ledger
        learned them."""
        return tools.fact_history(ledger, subject, predicate)

    @server.tool()
    @_anticipated
    def list_facts(subject: str) -> dict[str, Any]:
        """The predicate names the ledger holds for a subject (discover what you can ask)."""
        return tools.list_facts(ledger, subject)

    @server.tool()
    @_anticipated
    def list_conflicts(subject: str | None = None) -> list[dict[str, Any]]:
        """Open conflicts awaiting a human, optionally for one subject."""
        return tools.list_conflicts(ledger, subject)

    @server.tool()
    @_anticipated
    def propose_assertion(
        subject: str,
        predicate: str,
        value: float | int | str | bool,
        evidence: str,
        source_ref: str | None = None,
    ) -> dict[str, Any]:
        """Suggest a fact you found (e.g. in a document) for a human to review.

        It is stored with tier 0 and NEVER changes what resolve_fact returns. evidence: the
        exact text that supports it; source_ref: where it came from (URL, document id).
        """
        return tools.propose_assertion(
            ledger,
            subject,
            predicate,
            value,
            evidence,
            proposed_by=agent_id,
            source_ref=source_ref,
        )

    return server


def run_stdio(db_url: str, *, agent_id: str = "agent") -> None:  # pragma: no cover - blocking
    build_server(Ledger(db_url), agent_id=agent_id).run()
