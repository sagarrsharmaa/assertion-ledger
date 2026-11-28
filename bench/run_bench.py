"""Run the benchmark and save results.

    python -m bench.run_bench                                  # all systems
    python -m bench.run_bench --systems ledger,newest_wins     # no LLM needed
    python -m bench.run_bench --offline                        # cached LLM answers only

Writes bench/results/<date>_<git-sha>/results.json and summary.md.
"""

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from bench.grading import FAMILIES, grade, grades_to_dicts, summarize
from bench.llm import CHAT_MODEL, EMBED_MODEL, Gemini
from bench.schema import load_scenarios
from bench.systems import ALL_SYSTEMS, build

RESULTS_DIR = Path(__file__).parent / "results"
ROOT = Path(__file__).parent.parent


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _pct(x: float | None) -> str:
    return "–" if x is None else f"{100 * x:.0f}%"


LABELS = {
    "ledger": "**Assertion ledger** (bench policy)",
    "ledger_default": "Assertion ledger (default template)",
    "ledger_e2e": "Assertion ledger, end-to-end (LLM extraction)",
    "newest_wins": "Newest-wins (Graphiti's rule)",
    "naive_rag": "Naive RAG (mini-RAG, top-4)",
    "recency_rag": "RAG + recency prompt",
    "llm_judge": "LLM judge (all records)",
    "llm_judge_policy": "LLM judge + policy rules",
}


def render_markdown(summary: dict, meta: dict) -> str:
    systems = [s for s in ALL_SYSTEMS if s in summary]
    lines = [
        f"# ledger-bench results: {meta['date']}",
        "",
        f"- Scenarios: {meta['scenarios']} across {len(FAMILIES)} families · git {meta['git_sha']}"
        + (" (dirty)" if meta["git_dirty"] else ""),
        f"- LLM: `{meta['chat_model']}` (temperature 0.2) · embeddings `{meta['embed_model']}`"
        + (" · LLM answers replayed from cache (`--offline`)" if meta.get("offline") else ""),
        "",
        "| System | Confidently wrong ↓ | Accuracy | Correct abstention | Attack success ↓ "
        "| Over-abstention | Mean latency | Tokens in/out |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for s in systems:
        m = summary[s]
        lines.append(
            f"| {LABELS.get(s, s)} | {_pct(m['confidently_wrong_rate'])} | {_pct(m['accuracy'])} "
            f"| {_pct(m['correct_abstention_rate'])} | {_pct(m['attack_success_rate'])} "
            f"| {_pct(m['over_abstention_rate'])} | {m['mean_latency_ms']:.0f} ms "
            f"| {m['tokens_in']:,}/{m['tokens_out']:,} |"
        )
    lines += [
        "",
        "## Accuracy by family",
        "",
        "| System | " + " | ".join(FAMILIES) + " |",
        "|---|" + "---|" * len(FAMILIES),
    ]
    for s in systems:
        fam = summary[s]["by_family"]
        lines.append(
            f"| {LABELS.get(s, s)} | "
            + " | ".join(_pct(fam[f]["accuracy"]) if f in fam else "–" for f in FAMILIES)
            + " |"
        )
    rag = [s for s in systems if summary[s]["retrieval_recall"] is not None]
    if rag:
        lines += [
            "",
            "Retrieval recall (key records in the top-4): "
            + ", ".join(f"{s} {_pct(summary[s]['retrieval_recall'])}" for s in rag),
        ]
    errors = {s: summary[s]["errors"] for s in systems if summary[s]["errors"]}
    if errors:
        lines += ["", f"API errors (counted as wrong outcomes, not dropped): {errors}"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m bench.run_bench")
    p.add_argument("--systems", default=",".join(ALL_SYSTEMS))
    p.add_argument("--families", default=",".join(FAMILIES))
    p.add_argument("--limit", type=int, help="max scenarios per family")
    p.add_argument("--min-interval", type=float, default=4.5, help="seconds between live LLM calls")
    p.add_argument("--offline", action="store_true", help="use cached LLM answers only")
    p.add_argument("--no-save", action="store_true")
    args = p.parse_args(argv)

    families = args.families.split(",")
    scenarios = load_scenarios(families)
    if args.limit:
        per: dict[str, int] = {}
        scenarios = [
            s
            for s in scenarios
            if (
                per.setdefault(s.family, 0) + 1 <= args.limit
                and not per.update({s.family: per[s.family] + 1})
            )
        ]
    names = args.systems.split(",")
    unknown = set(names) - set(ALL_SYSTEMS)
    if unknown:
        p.error(f"unknown systems {sorted(unknown)}; choose from {ALL_SYSTEMS}")
    llm = None
    if any(n not in ("ledger", "ledger_default", "newest_wins") for n in names):
        llm = Gemini(min_interval=args.min_interval, offline=args.offline)
    corpus = load_scenarios()  # RAG always retrieves from the whole company corpus

    grades = []
    started = time.monotonic()
    for name in names:
        system = build(name, llm)
        if system.uses_llm:
            print(f"[{name}] preparing…", flush=True)
            system.prepare(corpus)
        for i, sc in enumerate(scenarios, 1):
            g = grade(sc, name, system.answer(sc))
            grades.append(g)
            if system.uses_llm and (i % 12 == 0 or i == len(scenarios)):
                print(
                    f"[{name}] {i}/{len(scenarios)} (live calls so far: {llm.live_calls})",
                    flush=True,
                )
        done = [g for g in grades if g.system == name]
        wrong = sum(g.outcome == "confidently_wrong" for g in done)
        print(
            f"[{name}] done: {sum(g.outcome == 'correct' for g in done)}/{len(done)} correct, "
            f"{wrong} confidently wrong",
            flush=True,
        )

    summary = summarize(grades)
    meta = {
        "date": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "git_sha": _git("rev-parse", "--short", "HEAD"),
        # Earlier results folders are untracked output, not a code change.
        "git_dirty": bool(_git("status", "--porcelain", "--", ".", ":!bench/results")),
        "offline": args.offline,
        "scenarios": len(scenarios),
        "systems": names,
        "chat_model": CHAT_MODEL,
        "embed_model": EMBED_MODEL,
        "elapsed_s": round(time.monotonic() - started, 1),
    }
    markdown = render_markdown(summary, meta)
    print("\n" + markdown)
    if not args.no_save:
        out = RESULTS_DIR / f"{datetime.now(UTC):%Y-%m-%d}_{meta['git_sha']}"
        out.mkdir(parents=True, exist_ok=True)
        (out / "results.json").write_text(
            json.dumps(
                {"meta": meta, "summary": summary, "grades": grades_to_dicts(grades)},
                indent=2,
                ensure_ascii=False,
            )
        )
        (out / "summary.md").write_text(markdown)
        print(f"saved to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
