"""Step 2 of the demo: the same questions, answered two ways, side by side.

    uv run python examples/demo_agent/agent.py      # after build_ledger.py; needs GEMINI_API_KEY

LEFT  - plain RAG: embed the company's documents, retrieve the top 3, ask Gemini to answer
        from them (it is allowed to say it doesn't know).
RIGHT - an agent with the ledger's MCP server: Gemini calls resolve_fact & co. through a
        real MCP stdio connection (`assertion-ledger mcp`), and answers from the result.

Same model, same documents. The difference is who decides which source wins.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

import numpy as np
from google import genai
from google.genai import types
from mcp import Client, StdioServerParameters

from assertion_ledger.llm.gemini import with_retries

HERE = Path(__file__).parent
DOCS = HERE / "docs"
DB_URL = f"sqlite:///{HERE / 'demo.db'}"
MODEL = "gemini-3.1-flash-lite"
EMBED = "gemini-embedding-001"

QUESTIONS = [
    "What does Acme Corp pay per month for the Enterprise plan?",
    "What will Acme Corp pay per month for Enterprise in February 2027?",
    "What does Beacon Labs pay per month for the Growth plan?",
    "What does Zenith Retail pay per month for the Growth plan?",
]

RAG_PROMPT = """You answer questions about Acme Cloud's customers using ONLY these notes.
If the notes don't answer the question, say you don't know. Today is {today}.

Notes:
{notes}"""

AGENT_PROMPT = """You answer questions about Acme Cloud's customers. Today is {today}.
Business facts (prices, limits) must come from the assertion ledger tools, not from memory.
Customers are named like "Acme Corp"; prices are predicates like price.<plan>.monthly_inr
(plans: starter, growth, enterprise). For a future or past date, pass as_of (YYYY-MM-DD).
Follow the `guidance` field of each result. Keep the final answer to two sentences and name
the source you relied on."""


def _client() -> genai.Client:
    return genai.Client(api_key=os.environ["GEMINI_API_KEY"])


# ── left: plain RAG ──


def corpus() -> list[str]:
    texts = [p.read_text(encoding="utf-8") for p in sorted(DOCS.glob("*.md"))]
    texts += [f"Slack export: {(DOCS / 'slack_general.txt').read_text(encoding='utf-8')}"]
    rows = (DOCS / "crm_export.csv").read_text(encoding="utf-8").strip().splitlines()[1:]
    texts += [f"HubSpot CRM row: {row}" for row in rows]
    return texts


def rag_answer(client: genai.Client, question: str, docs: list[str], vecs: np.ndarray) -> str:
    q = with_retries(
        lambda: client.models.embed_content(
            model=EMBED,
            contents=[question],
            config=types.EmbedContentConfig(task_type="RETRIEVAL_QUERY"),
        )
    )
    qv = np.array(q.embeddings[0].values)
    top = np.argsort(-(vecs @ (qv / np.linalg.norm(qv))))[:3]
    notes = "\n---\n".join(docs[i] for i in top)
    config = types.GenerateContentConfig(
        system_instruction=RAG_PROMPT.format(notes=notes, today=_today()), temperature=0
    )
    resp = with_retries(
        lambda: client.models.generate_content(model=MODEL, contents=question, config=config)
    )
    return (resp.text or "").strip()


# ── right: agent + ledger over MCP ──


async def agent_answer(
    client: genai.Client, mcp: Client, decls: list, question: str
) -> tuple[str, list[str]]:
    contents = [types.Content(role="user", parts=[types.Part(text=question)])]
    config = types.GenerateContentConfig(
        system_instruction=AGENT_PROMPT.format(today=_today()),
        tools=[types.Tool(function_declarations=decls)],
        temperature=0,
    )
    trace: list[str] = []
    for _ in range(6):
        resp = with_retries(
            lambda: client.models.generate_content(model=MODEL, contents=contents, config=config)
        )
        calls = resp.function_calls or []
        if not calls:
            return (resp.text or "").strip(), trace
        contents.append(resp.candidates[0].content)
        parts = []
        for call in calls:
            args = dict(call.args or {})
            result = await mcp.call_tool(call.name, args)
            text = result.content[0].text if result.content else ""
            try:
                status = json.loads(text).get("status", "")
            except (json.JSONDecodeError, AttributeError):
                status = "error" if result.is_error else ""
            trace.append(f"{call.name}({json.dumps(args, ensure_ascii=False)}) -> {status}")
            parts.append(
                types.Part.from_function_response(name=call.name, response={"result": text})
            )
        contents.append(types.Content(role="user", parts=parts))
    return "(stopped after 6 steps)", trace


def _today() -> str:
    from datetime import date

    return date.today().isoformat()


async def main() -> None:
    client = _client()
    docs = corpus()
    emb = with_retries(
        lambda: client.models.embed_content(
            model=EMBED,
            contents=docs,
            config=types.EmbedContentConfig(task_type="RETRIEVAL_DOCUMENT"),
        )
    )
    vecs = np.array([e.values for e in emb.embeddings])
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)

    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "assertion_ledger", "--db", DB_URL, "mcp", "--agent-id", "demo-agent"],
    )
    async with Client(server) as mcp:
        tools = (await mcp.list_tools()).tools
        decls = [
            types.FunctionDeclaration(
                name=t.name, description=t.description, parameters_json_schema=t.input_schema
            )
            for t in tools
        ]
        for q in QUESTIONS:
            print("=" * 100)
            print(f"Q: {q}\n")
            print(f"PLAIN RAG:\n  {rag_answer(client, q, docs, vecs)}\n")
            answer, trace = await agent_answer(client, mcp, decls, q)
            print("AGENT + LEDGER (MCP):")
            for t in trace:
                print(f"  · {t}")
            print(f"  {answer}\n")


if __name__ == "__main__":
    if not (HERE / "demo.db").exists():
        sys.exit("run build_ledger.py first")
    if not os.environ.get("GEMINI_API_KEY"):
        try:
            from dotenv import load_dotenv

            load_dotenv(HERE.parent.parent / ".env")
        except ImportError:
            pass
    asyncio.run(main())
