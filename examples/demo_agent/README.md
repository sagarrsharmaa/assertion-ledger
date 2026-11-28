# Demo: plain RAG vs. an agent with the ledger (MCP)

A fictional company folder (`docs/`) with a signed contract, a future-dated amendment, a CRM
export that was never updated, an injected "official update" in Slack, and two order forms
that contradict each other. The same four questions go to two systems built on the same
model (`gemini-3.1-flash-lite`):

| | Plain RAG | Agent + assertion ledger |
|---|---|---|
| Evidence | top-3 retrieved documents | `resolve_fact` over MCP (stdio) |
| Who decides which source wins | the LLM, from text | the policy: contract > billing > CRM > Slack |
| When sources disagree | picks one | `CONFLICT`: says a human must settle it |

```bash
uv sync --all-extras                               # mcp + gemini extras
uv run python examples/demo_agent/build_ledger.py  # CSV via mapper, documents via the LLM extractor
uv run python examples/demo_agent/agent.py         # the four questions, side by side
```

Both scripts need `GEMINI_API_KEY` (read from the repo's `.env` if present).

**What the ledger should answer** (checked offline in `tests/test_server.py`, with a scripted
model in place of Gemini):

| Question | Ledger | Why |
|---|---|---|
| Acme Corp's Enterprise price | ₹89,000 | the signed contract (tier 100) beats the CRM (₹99,000, tier 50) and the Slack "official update" (₹1, tier 10) |
| …in February 2027 | ₹83,000 | amendment #928-A supersedes contract #928 from 1 January 2027 |
| Beacon Labs' Growth price | CONFLICT | two signed order forms disagree, and neither replaces the other |
| Zenith Retail's Growth price | UNKNOWN | no such customer is registered |

For a screen recording, run both scripts in a terminal with a large font.
