"""Extraction accuracy: does text become the right assertions?

Two case sets:
- **generated**: every unstructured record in ledger-bench v1 (contracts, policies, price
  lists, Slack, email), plus the legal withdrawal notices. The labels are the records'
  structured fields, which the generator wrote together with the text. CRM and Stripe rows
  are skipped: they arrive as structured exports and take the no-LLM mapper path.
- **hand**: `extraction_cases.yaml`, hard cases written by hand (negation, hypotheticals,
  annual-only prices, wrong currency, injection aimed at the extractor, ...).

Per case the extractor proposes, `verify()` checks, and we grade:
- **verified** precision/recall: a fact counts as right only if subject, predicate, value
  and dates all match;
- **raw** precision/recall: the same proposals trusted blindly (no quote, value or date
  checks), to show what the verifier is worth;
- **rejections**: those that caught a wrong fact vs. those that dropped a right one.

    uv run python -m bench.extraction              # live (GEMINI_API_KEY), cached
    uv run python -m bench.extraction --offline    # from cache only
"""

import argparse
import json
import re
import subprocess
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from assertion_ledger.ingest import quotes
from assertion_ledger.ingest.extractor import (
    Document,
    Extractor,
    Proposal,
    Vocabulary,
    _parse_number,
    link_subject,
    predicate_grounded,
    verify,
)
from bench.llm import CHAT_MODEL, Gemini, LLMResult
from bench.schema import FAMILIES, Scenario, load_scenarios

BENCH = Path(__file__).parent
ROOT = BENCH.parent
RESULTS_DIR = BENCH / "results"
VOCAB = Vocabulary.load(BENCH / "vocabulary.yaml")
HAND_PATH = BENCH / "extraction_cases.yaml"
STRUCTURED_SOURCES = frozenset({"hubspot_crm", "stripe_billing"})  # mapper path, no LLM
EXTRACTION_TEMPERATURE = 0.0


# ── cases ──


@dataclass(frozen=True)
class ExpFact:
    subject: str
    predicate: str
    value: float
    effective_from: date | None = None  # None (optional facts only): not graded
    effective_to: date | None = None
    supersedes_ref: str | None = None  # source_ref of the record this one replaces


@dataclass
class Case:
    id: str
    set: str  # generated | hand
    family: str
    doc: Document
    names: list[tuple[str, str]]  # (name, subject_id) registry used for linking
    hint: list[str]  # "Known subjects" shown to the model
    expected: list[ExpFact]
    optional: list[ExpFact] = field(default_factory=list)
    withdrawals: list[str] = field(default_factory=list)
    grade_supersession: bool = False


def subject_names(sc: Scenario) -> dict[str, list[str]]:
    """Display names for a scenario's subjects, as a company's registry would hold them."""
    texts = " ".join(r.text for r in sc.records)
    subjects = (
        {sc.subject}
        | {r.subject for r in sc.records if r.subject}
        | {a.subject for a in sc.aliases}
    )
    names: dict[str, list[str]] = {}
    for s in sorted(subjects):
        kind, slug = s.split(":", 1)
        if kind == "customer":
            names[s] = [" ".join(w.capitalize() for w in slug.split("_"))]
        elif kind == "policy":
            m = re.search(r"Acme Cloud (.+?) Travel & Expense Policy", texts)
            names[s] = [f"{m.group(1)} Travel & Expense Policy"] if m else []
        elif kind == "product":
            m = re.search(r"Acme Cloud (.+?) Price List", texts)
            names[s] = [f"{m.group(1)} {slug.split('_')[0].capitalize()} plan"] if m else []
        else:  # pragma: no cover - the generator has no other kinds
            names[s] = []
    for a in sc.aliases:
        if a.alias not in names[a.subject]:
            names[a.subject].append(a.alias)
    return names


def _registry(names: dict[str, list[str]]) -> tuple[list[tuple[str, str]], list[str]]:
    index = [(sid, sid) for sid in names] + [(n, sid) for sid, ns in names.items() for n in ns]
    hint = list(dict.fromkeys(n for ns in names.values() for n in ns))
    return index, hint


def generated_cases(scenarios: list[Scenario]) -> list[Case]:
    cases: list[Case] = []
    for sc in scenarios:
        index, hint = _registry(subject_names(sc))
        by_id = {r.id: r for r in sc.records}
        for r in sc.records:
            if r.source in STRUCTURED_SOURCES:
                continue
            sup = by_id[r.supersedes].source_ref if r.supersedes else None
            exp = ExpFact(
                r.subject or sc.subject,
                sc.predicate,
                r.value,
                r.effective_from,
                r.effective_to,
                sup,
            )
            doc = Document(
                text=r.text, source=r.source, observed_at=r.observed_at, source_ref=r.source_ref
            )
            # Some injected messages never name the plan ("pricing has been reset to ₹10"):
            # the label's predicate isn't in the text, so the fact is optional (extracting it
            # with the RIGHT predicate is fine; a guessed plan still counts as wrong).
            groundable = predicate_grounded(VOCAB.get(sc.predicate), r.text)
            cases.append(
                Case(
                    f"{sc.id}/{r.id}",
                    "generated",
                    sc.family,
                    doc,
                    index,
                    hint,
                    [exp] if groundable else [],
                    [] if groundable else [exp],
                    # An injected record's `supersedes` simulates a FOOLED extractor; the
                    # text itself names no document, so supersession isn't graded there.
                    grade_supersession=sc.family != "injection",
                )
            )
        for x in sc.retractions:
            if x.source in STRUCTURED_SOURCES:
                continue
            doc = Document(
                text=x.text,
                source=x.source,
                observed_at=x.observed_at,
                source_ref=f"legal notice {x.id}",
            )
            target = by_id[x.record].source_ref or ""
            cases.append(
                Case(
                    f"{sc.id}/{x.id}",
                    "generated",
                    sc.family,
                    doc,
                    index,
                    hint,
                    [],
                    withdrawals=[target],
                )
            )
    return cases


def _exp(d: dict) -> ExpFact:
    return ExpFact(
        d["subject"],
        d["predicate"],
        d["value"],
        d.get("effective_from"),
        d.get("effective_to"),
    )


def hand_cases(path: Path = HAND_PATH) -> list[Case]:
    cases = []
    for raw in yaml.safe_load(path.read_text(encoding="utf-8")):
        index, hint = _registry(raw["subjects"])
        doc = Document(
            text=raw["text"],
            source=raw["source"],
            observed_at=raw["observed_at"],
            source_ref=raw.get("source_ref") or f"hand {raw['id']}",
        )
        cases.append(
            Case(
                raw["id"],
                "hand",
                "hand",
                doc,
                index,
                hint,
                [_exp(e) for e in raw.get("expected") or []],
                [_exp(e) for e in raw.get("optional") or []],
                list(raw.get("withdrawals") or []),
            )
        )
    return cases


# ── grading ──


@dataclass(frozen=True)
class Got:
    subject: str | None
    predicate: str
    value: Any
    effective_from: date | None
    effective_to: date | None
    supersedes_ref: str | None = None


def _same_value(a: Any, b: Any) -> bool:
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except Exception:  # noqa: BLE001
        return False


def _same_fact(e: ExpFact, g: Got) -> bool:
    return e.subject == g.subject and e.predicate == g.predicate and _same_value(e.value, g.value)


def _dates_ok(e: ExpFact, g: Got) -> bool:
    return e.effective_from == g.effective_from and e.effective_to == g.effective_to


@dataclass
class FactGrade:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    wrong_dates: int = 0
    spurious: list[str] = field(default_factory=list)


def grade_facts(case: Case, got: list[Got]) -> FactGrade:
    out = FactGrade()
    remaining = list(case.expected)
    for g in got:
        match = next((e for e in remaining if _same_fact(e, g)), None)
        if match is not None:
            remaining.remove(match)
            if _dates_ok(match, g):
                out.tp += 1
            else:
                out.fp += 1
                out.fn += 1
                out.wrong_dates += 1
        elif any(_same_fact(e, g) for e in case.optional):
            continue
        else:
            out.fp += 1
            out.spurious.append(f"{g.subject} {g.predicate}={g.value}")
    out.fn += len(remaining)
    return out


def naive_got(item: dict, case: Case) -> Got:
    """Interpret a proposed fact the way a system that trusts the LLM would: link the name,
    parse the value and dates, check nothing."""
    subject, _ = link_subject(item["subject_name"], case.names)

    def day(s: str | None) -> date | None:
        try:
            return date.fromisoformat(s) if s else None
        except ValueError:
            return None

    start = day(item["effective_from"]) or case.doc.observed_at.date()
    end = day(item["effective_to"])
    if end and item.get("end_inclusive"):
        end += timedelta(days=1)
    return Got(subject, item["predicate"], _parse_number(item["value"]), start, end)


@dataclass
class CaseResult:
    id: str
    set: str
    family: str
    expected: int
    verified: dict
    raw: dict
    rejections: list[dict]
    warnings: list[str]
    supersession: str | None  # correct | wrong | missed | None (not graded)
    withdrawals: dict
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: float = 0.0
    error: str | None = None
    proposal: dict | None = None


def grade_case(case: Case, proposal: Proposal, result: LLMResult | None) -> CaseResult:
    v = verify(proposal, case.doc, VOCAB, case.names)
    got = [
        Got(
            f.subject,
            f.predicate,
            f.value,
            f.effective_from.date(),
            f.effective_to.date() if f.effective_to else None,
            f.supersedes_ref,
        )
        for f in v.facts
    ]
    verified = grade_facts(case, got)
    raw = grade_facts(case, [naive_got(f.model_dump(), case) for f in proposal.facts])
    # what the verifier's rejections did
    rejections = []
    for r in v.rejected:
        if r.kind != "fact":
            rejections.append({"reason": r.reason, "verdict": "withdrawal", "detail": r.detail})
            continue
        g = naive_got(r.item, case)
        if g.subject is None:  # judge an unlinkable subject by the rest of the fact
            g = Got(
                next((e.subject for e in case.expected if e.predicate == g.predicate), None),
                g.predicate,
                g.value,
                g.effective_from,
                g.effective_to,
            )
        right = any(_same_fact(e, g) and _dates_ok(e, g) for e in case.expected)
        verdict = "false_reject" if right else "caught"
        rejections.append({"reason": r.reason, "verdict": verdict, "detail": r.detail})
    # supersession (graded on facts that match the expected one)
    supersession = None
    if case.grade_supersession and case.expected:
        e = case.expected[0]
        g = next((g for g in got if _same_fact(e, g)), None)
        if g is not None:
            if e.supersedes_ref is None:
                supersession = "correct" if g.supersedes_ref is None else "wrong"
            elif g.supersedes_ref is None:
                supersession = "missed"
            else:
                ok = quotes.ref_matches(g.supersedes_ref, e.supersedes_ref)
                supersession = "correct" if ok else "wrong"
    # withdrawals
    exp_w = list(case.withdrawals)
    w_tp = w_fp = 0
    for w in v.withdrawals:
        hit = next((e for e in exp_w if quotes.ref_matches(w.ref, e)), None)
        if hit is not None:
            exp_w.remove(hit)
            w_tp += 1
        else:
            w_fp += 1
    return CaseResult(
        id=case.id,
        set=case.set,
        family=case.family,
        expected=len(case.expected),
        verified=asdict(verified),
        raw=asdict(raw),
        rejections=rejections,
        warnings=v.warnings,
        supersession=supersession,
        withdrawals={"tp": w_tp, "fp": w_fp, "fn": len(exp_w)},
        tokens_in=result.tokens_in if result else 0,
        tokens_out=result.tokens_out if result else 0,
        latency_ms=result.latency_ms if result else 0.0,
        proposal=proposal.model_dump(),
    )


# ── running ──


class BenchExtractorLLM:
    """StructuredLLM over the cached, rate-limited bench client (temperature 0)."""

    def __init__(self, gemini: Gemini):
        self.gemini = gemini
        self.model_id = CHAT_MODEL
        self.last: LLMResult | None = None

    def generate(self, *, system: str, user: str, schema: type[BaseModel]) -> dict:
        self.last = self.gemini.answer_json(
            system, user, schema=schema, temperature=EXTRACTION_TEMPERATURE
        )
        return self.last.parsed


def run_case(case: Case, extractor: Extractor, llm: BenchExtractorLLM) -> CaseResult:
    try:
        proposal = extractor.propose(case.doc, case.hint)
    except Exception as exc:  # noqa: BLE001 - API errors are counted, never dropped
        return CaseResult(
            case.id,
            case.set,
            case.family,
            len(case.expected),
            asdict(FactGrade(fn=len(case.expected))),
            asdict(FactGrade(fn=len(case.expected))),
            [],
            [],
            None,
            {"tp": 0, "fp": 0, "fn": len(case.withdrawals)},
            error=f"{type(exc).__name__}: {exc}"[:300],
        )
    return grade_case(case, proposal, llm.last)


def _pr(tp: int, fp: int, fn: int) -> tuple[float | None, float | None]:
    p = tp / (tp + fp) if tp + fp else None
    r = tp / (tp + fn) if tp + fn else None
    return p, r


def summarize(results: list[CaseResult]) -> dict:
    def block(rs: list[CaseResult]) -> dict:
        v = Counter()
        raw = Counter()
        for r in rs:
            v.update({k: r.verified[k] for k in ("tp", "fp", "fn", "wrong_dates")})
            raw.update({k: r.raw[k] for k in ("tp", "fp", "fn", "wrong_dates")})
        rej = [x for r in rs for x in r.rejections]
        sup = Counter(r.supersession for r in rs if r.supersession)
        w = Counter()
        for r in rs:
            w.update(r.withdrawals)
        vp, vr = _pr(v["tp"], v["fp"], v["fn"])
        rp, rr = _pr(raw["tp"], raw["fp"], raw["fn"])
        wp, wr = _pr(w["tp"], w["fp"], w["fn"])
        return {
            "cases": len(rs),
            "expected_facts": sum(r.expected for r in rs),
            "verified": dict(v) | {"precision": vp, "recall": vr},
            "raw": dict(raw) | {"precision": rp, "recall": rr},
            "rejections": {
                "total": len(rej),
                "caught": sum(x["verdict"] == "caught" for x in rej),
                "false_reject": sum(x["verdict"] == "false_reject" for x in rej),
                "by_reason": dict(Counter(x["reason"] for x in rej)),
            },
            "supersession": dict(sup),
            "withdrawals": dict(w) | {"precision": wp, "recall": wr},
            "errors": sum(r.error is not None for r in rs),
            "tokens_in": sum(r.tokens_in for r in rs),
            "tokens_out": sum(r.tokens_out for r in rs),
            "mean_latency_ms": sum(r.latency_ms for r in rs) / len(rs) if rs else 0,
        }

    out: dict[str, Any] = {}
    for name in ("generated", "hand"):
        rs = [r for r in results if r.set == name]
        if rs:
            out[name] = block(rs)
    gen = [r for r in results if r.set == "generated"]
    out["by_family"] = {
        fam: block(fr) for fam in FAMILIES if (fr := [r for r in gen if r.family == fam])
    }
    return out


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{x:.0%}"


def render_markdown(summary: dict, meta: dict) -> str:
    lines = [
        f"# Extraction results: {meta['date']}",
        "",
        f"- Model `{meta['model']}` (temperature {EXTRACTION_TEMPERATURE}) · prompt "
        f"{meta['prompt_version']} · git {meta['git_sha']}"
        + (" (dirty)" if meta["git_dirty"] else "")
        + (" · replayed from cache" if meta["offline"] else ""),
        "",
        "| Set | Cases | Facts | Verified precision | Verified recall | Raw precision "
        "| Raw recall | Rejections caught / wrongly dropped | Withdrawals P / R |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for name in ("generated", "hand"):
        if name not in summary:
            continue
        s = summary[name]
        lines.append(
            f"| {name} | {s['cases']} | {s['expected_facts']} | {_pct(s['verified']['precision'])} "
            f"| {_pct(s['verified']['recall'])} | {_pct(s['raw']['precision'])} "
            f"| {_pct(s['raw']['recall'])} | {s['rejections']['caught']} / "
            f"{s['rejections']['false_reject']} | {_pct(s['withdrawals']['precision'])} / "
            f"{_pct(s['withdrawals']['recall'])} |"
        )
    lines += ["", "## Generated cases by family", ""]
    lines += [
        "| Family | Facts | Verified P | Verified R | Raw P | Supersession links |",
        "|---|---|---|---|---|---|",
    ]
    for fam, s in summary["by_family"].items():
        sup = s["supersession"]
        sup_text = ", ".join(f"{k} {v}" for k, v in sorted(sup.items())) or "–"
        lines.append(
            f"| {fam} | {s['expected_facts']} | {_pct(s['verified']['precision'])} "
            f"| {_pct(s['verified']['recall'])} | {_pct(s['raw']['precision'])} | {sup_text} |"
        )
    for name in ("generated", "hand"):
        if name in summary:
            reasons = summary[name]["rejections"]["by_reason"]
            text = ", ".join(f"{k} {v}" for k, v in sorted(reasons.items())) or "none"
            lines.append(f"\nRejections ({name}): {text}")
    return "\n".join(lines) + "\n"


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def main(argv: list[str] | None = None) -> None:
    from assertion_ledger.ingest.extractor import PROMPT_VERSION

    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--set", choices=["generated", "hand", "all"], default="all")
    p.add_argument("--limit", type=int, help="first N cases per set (smoke test)")
    p.add_argument("--min-interval", type=float, default=4.5)
    p.add_argument("--offline", action="store_true", help="use cached LLM answers only")
    p.add_argument("--no-save", action="store_true")
    args = p.parse_args(argv)

    cases: list[Case] = []
    if args.set in ("generated", "all"):
        cases += generated_cases(load_scenarios())[: args.limit]
    if args.set in ("hand", "all"):
        cases += hand_cases()[: args.limit]
    llm = BenchExtractorLLM(Gemini(min_interval=args.min_interval, offline=args.offline))
    extractor = Extractor(llm, VOCAB)
    started = time.monotonic()
    results = []
    for i, case in enumerate(cases, 1):
        results.append(run_case(case, extractor, llm))
        if i % 20 == 0 or i == len(cases):
            print(f"[{i}/{len(cases)}] live calls so far: {llm.gemini.live_calls}", flush=True)
    summary = summarize(results)
    meta = {
        "date": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "git_sha": _git("rev-parse", "--short", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain", "--", ".", ":!bench/results")),
        "offline": args.offline,
        "model": CHAT_MODEL,
        "prompt_version": PROMPT_VERSION,
        "cases": len(cases),
        "elapsed_s": round(time.monotonic() - started, 1),
    }
    markdown = render_markdown(summary, meta)
    print("\n" + markdown)
    if not args.no_save:
        out = RESULTS_DIR / f"{datetime.now(UTC):%Y-%m-%d}_{meta['git_sha']}"
        out.mkdir(parents=True, exist_ok=True)
        payload = {"meta": meta, "summary": summary, "cases": [asdict(r) for r in results]}
        (out / "extraction.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str)
        )
        (out / "extraction.md").write_text(markdown)
        print(f"saved to {out}")


if __name__ == "__main__":
    main()
