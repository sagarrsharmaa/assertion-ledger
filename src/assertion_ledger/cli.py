"""Command-line interface: `assertion-ledger <command>` (or `python -m assertion_ledger`).

Named `assertion-ledger`, not `ledger`, to avoid clashing with the popular plain-text
accounting tool of that name.

Database: --db URL, else $ASSERTION_LEDGER_DB, else sqlite:///ledger.db
"""

import argparse
import json
import os
import sys

from assertion_ledger._time import fmt_day
from assertion_ledger.errors import LedgerError
from assertion_ledger.ingest.extractor import Document, Extractor, Vocabulary
from assertion_ledger.ledger import Ledger
from assertion_ledger.llm.base import StructuredLLM
from assertion_ledger.policy import template_text


def _parse_value(text: str) -> object:
    """CLI values: JSON if it parses (89000, true, {"a":1}), otherwise a plain string."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="assertion-ledger",
        description="Decide which business fact an AI agent should trust when sources conflict.",
    )
    p.add_argument("--db", default=os.environ.get("ASSERTION_LEDGER_DB", "sqlite:///ledger.db"))
    sub = p.add_subparsers(dest="command", required=True)

    pol = sub.add_parser("policy", help="activate or show policies")
    pol_sub = pol.add_subparsers(dest="policy_command", required=True)
    act = pol_sub.add_parser("activate", help="activate a policy YAML file")
    act.add_argument("file", help="path to policy YAML, or 'template:b2b_saas_pricing'")
    act.add_argument("--by", default="cli")
    pol_sub.add_parser("show", help="print the active policy")

    imp = sub.add_parser("import", help="import a CSV export through a YAML mapping")
    imp.add_argument("csv")
    imp.add_argument("--mapping", required=True)

    asr = sub.add_parser("assert", help="record one assertion")
    asr.add_argument("subject")
    asr.add_argument("predicate")
    asr.add_argument("value", help="JSON (89000, true) or plain text")
    asr.add_argument("--source", required=True)
    asr.add_argument("--effective-from")
    asr.add_argument("--effective-to")
    asr.add_argument("--observed-at")
    asr.add_argument("--ref", help="source reference, e.g. 'contract #928'")
    asr.add_argument("--quote")
    asr.add_argument("--page", type=int)
    asr.add_argument("--supersedes")
    asr.add_argument("--by", default="human:cli")

    ret = sub.add_parser("retract", help="retract an assertion (append-only)")
    ret.add_argument("assertion_id")
    ret.add_argument("--reason", required=True)
    ret.add_argument("--by", required=True)

    for name, helptext in (("resolve", "resolve a fact"), ("explain", "explain a resolution")):
        cmd = sub.add_parser(name, help=helptext)
        cmd.add_argument("subject")
        cmd.add_argument("predicate")
        cmd.add_argument("--as-of")
        cmd.add_argument("--known-at")
        if name == "resolve":
            cmd.add_argument("--json", action="store_true", help="full JSON resolution")

    his = sub.add_parser("history", help="timeline of a fact")
    his.add_argument("subject")
    his.add_argument("predicate")

    con = sub.add_parser("conflicts", help="list the conflict inbox")
    con.add_argument(
        "--status", default="open", choices=["open", "resolved", "superseded", "obsolete", "all"]
    )

    apr = sub.add_parser("approve", help="settle a conflict by choosing a candidate")
    apr.add_argument("conflict_id")
    apr.add_argument("assertion_id")
    apr.add_argument("--by", required=True)
    apr.add_argument("--reason", required=True)

    sub.add_parser("drift", help="list systems that disagree with resolved winners")

    ext = sub.add_parser(
        "extract", help="extract facts from a document with an LLM; each is verified before writing"
    )
    ext.add_argument("file", help="text or markdown file ('-' reads stdin)")
    ext.add_argument("--source", required=True, help="registered source the document came from")
    ext.add_argument("--observed-at", required=True, help="when it was written, e.g. 2026-08-28")
    ext.add_argument("--ref", help="document reference, e.g. 'contract #928'")
    ext.add_argument("--subject", help="pin every fact to this subject")
    ext.add_argument(
        "--vocab", default="template:b2b_saas_pricing", help="vocabulary YAML or template:<name>"
    )
    ext.add_argument("--model", default=None, help="LLM model id (default: gemini-3.1-flash-lite)")

    sub.add_parser("proposals", help="list agent proposals awaiting a human")
    mcp = sub.add_parser("mcp", help="run the MCP server on stdio (needs the [mcp] extra)")
    mcp.add_argument("--agent-id", default="agent", help="recorded on proposals and the audit log")
    srv = sub.add_parser(
        "serve", help="run the REST API (needs [rest] and $ASSERTION_LEDGER_API_KEY)"
    )
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8000)
    return p


def _make_llm(model: str | None) -> StructuredLLM:
    from assertion_ledger.llm.gemini import DEFAULT_MODEL, GeminiLLM

    return GeminiLLM(model or DEFAULT_MODEL)


def _run(args: argparse.Namespace, out) -> int:  # noqa: ANN001, C901
    ledger = Ledger(args.db)

    if args.command == "policy":
        if args.policy_command == "activate":
            text = (
                template_text(args.file.split(":", 1)[1])
                if args.file.startswith("template:")
                else open(args.file, encoding="utf-8").read()
            )
            version = ledger.activate_policy(text, activated_by=args.by)
            print(f"activated policy v{version}", file=out)
        else:
            policy = ledger.policy_at()
            print(ledger.store.policy_text(policy.version), file=out)
        return 0

    if args.command == "import":
        result = ledger.import_csv(args.csv, args.mapping)
        print(
            f"imported {result.imported} assertion(s), skipped {result.skipped} empty value(s), "
            f"registered {result.aliases} alias(es)",
            file=out,
        )
        return 0

    if args.command == "assert":
        evidence = {k: v for k, v in (("quote", args.quote), ("page", args.page)) if v is not None}
        a = ledger.assert_fact(
            args.subject,
            args.predicate,
            _parse_value(args.value),
            source=args.source,
            effective_from=args.effective_from,
            effective_to=args.effective_to,
            observed_at=args.observed_at,
            source_ref=args.ref,
            evidence=evidence or None,
            supersedes_id=args.supersedes,
            asserted_by=args.by,
        )
        print(a.id, file=out)
        return 0

    if args.command == "retract":
        r = ledger.retract(args.assertion_id, reason=args.reason, retracted_by=args.by)
        print(f"retracted {r.assertion_id} ({r.id})", file=out)
        return 0

    if args.command == "resolve":
        res = ledger.resolve(
            args.subject, args.predicate, as_of=args.as_of, known_at=args.known_at, caller="cli"
        )
        if args.json:
            print(res.model_dump_json(indent=2), file=out)
        else:
            value = f" {json.dumps(res.value, ensure_ascii=False)}" if res.value is not None else ""
            source = f" (from {res.winner.source})" if res.winner else ""
            print(f"{res.status.value}{value}{source}", file=out)
            for w in res.warnings:
                print(f"warning: {w}", file=out)
        return 0

    if args.command == "explain":
        print(
            ledger.explain(args.subject, args.predicate, as_of=args.as_of, known_at=args.known_at),
            file=out,
        )
        return 0

    if args.command == "history":
        for e in ledger.history(args.subject, args.predicate):
            value = f" {json.dumps(e.value, ensure_ascii=False)}" if e.kind == "asserted" else ""
            source = f" {e.source}" if e.source else ""
            print(
                f"{e.at:%Y-%m-%d %H:%M}  {e.kind:<9} {e.assertion_id}{source}{value}  {e.detail}",
                file=out,
            )
        return 0

    if args.command == "conflicts":
        items = ledger.conflicts(args.status)
        if not items:
            print("no conflicts", file=out)
        for c in items:
            print(
                f"{c.id}  {c.status:<10} {c.subject} · {c.predicate}  "
                f"opened {fmt_day(c.opened_at)}  "
                f"candidates: {', '.join(c.candidate_ids)}",
                file=out,
            )
        return 0

    if args.command == "approve":
        ap = ledger.approve(
            args.conflict_id, args.assertion_id, approved_by=args.by, rationale=args.reason
        )
        print(f"approved {ap.chosen_assertion_id} for {args.conflict_id} ({ap.id})", file=out)
        return 0

    if args.command == "drift":
        report = ledger.drift_report()
        if not report:
            print("no drift", file=out)
        for subject, predicate, f in report:
            print(f"{subject} · {predicate}: {f.message}", file=out)
        return 0

    if args.command == "extract":
        text = sys.stdin.read() if args.file == "-" else open(args.file, encoding="utf-8").read()
        doc = Document(
            text=text,
            source=args.source,
            observed_at=args.observed_at,
            source_ref=args.ref,
            subject=args.subject,
        )
        extractor = Extractor(_make_llm(args.model), Vocabulary.load(args.vocab))
        result = ledger.ingest_document(doc, extractor)
        for a in result.assertions:
            value = json.dumps(a.value, ensure_ascii=False)
            print(f"wrote {a.id}  {a.subject} · {a.predicate} = {value}", file=out)
            print(f'      quote: "{a.evidence.quote if a.evidence else ""}"', file=out)
        for r in result.retractions:
            print(f"retracted {r.assertion_id}  ({r.reason})", file=out)
        for rej in result.rejected:
            print(f"rejected {rej.kind} {rej.index}: {rej.reason}  {rej.detail}", file=out)
        for w in result.warnings:
            print(f"warning: {w}", file=out)
        if not (result.assertions or result.retractions or result.rejected):
            print("nothing to extract", file=out)
        return 0

    if args.command == "proposals":
        items = ledger.proposals()
        if not items:
            print("no proposals", file=out)
        for a in items:
            value = json.dumps(a.value, ensure_ascii=False)
            print(f"{a.id}  {a.subject} · {a.predicate} = {value}  ({a.asserted_by})", file=out)
        return 0

    if args.command == "mcp":  # pragma: no cover - blocks on stdio
        try:
            from assertion_ledger.server.mcp import build_server
        except ImportError as exc:
            raise LedgerError('MCP needs: pip install "assertion-ledger[mcp]"') from exc
        build_server(ledger, agent_id=args.agent_id).run()
        return 0

    if args.command == "serve":  # pragma: no cover - blocks serving HTTP
        try:
            import uvicorn

            from assertion_ledger.server.rest import create_app
        except ImportError as exc:
            raise LedgerError('REST needs: pip install "assertion-ledger[rest]"') from exc
        app = create_app(ledger, api_key=os.environ.get("ASSERTION_LEDGER_API_KEY"))
        uvicorn.run(app, host=args.host, port=args.port)
        return 0

    raise AssertionError(f"unhandled command {args.command}")  # pragma: no cover


def main(argv: list[str] | None = None, out=None) -> int:  # noqa: ANN001
    args = _build_parser().parse_args(argv)
    try:
        return _run(args, out or sys.stdout)
    except (LedgerError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
