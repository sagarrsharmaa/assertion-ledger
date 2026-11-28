"""Human-readable rendering of a Resolution (what `explain` prints)."""

import json

from assertion_ledger._time import fmt_day
from assertion_ledger.models import CandidateView, Resolution


def _value(v: object) -> str:
    return json.dumps(v, ensure_ascii=False)


def _candidate(c: CandidateView) -> str:
    tier = f"tier {c.tier}" if c.tier is not None else "no authority"
    parts = [f"{c.source} ({tier}): {_value(c.value)}"]
    if c.source_ref:
        parts.append(c.source_ref)
    if c.evidence and c.evidence.page is not None:
        parts.append(f"page {c.evidence.page}")
    if c.evidence and c.evidence.quote:
        parts.append(f"“{c.evidence.quote}”")
    parts.append(f"effective {fmt_day(c.effective_from)}→{fmt_day(c.effective_to)}")
    line = " · ".join(parts)
    return f"{line}  [{c.assertion_id}]" + (f"\n        why: {c.reason}" if c.reason else "")


def format_resolution(res: Resolution) -> str:
    lines = [
        f"{res.subject} · {res.predicate}",
        f"as of {fmt_day(res.as_of)} · known at {res.known_at:%Y-%m-%d %H:%M} UTC "
        f"· policy v{res.policy_version} · rule {res.rule}",
        "",
        f"{res.status.value}" + (f" → {_value(res.value)}" if res.value is not None else ""),
    ]
    for w in res.warnings:
        lines.append(f"  ⚠ {w}")
    if res.winner:
        lines.append(f"  winner: {_candidate(res.winner)}")
    if res.candidates:
        lines.append("  candidates:")
        lines += [f"    - {_candidate(c)}" for c in res.candidates]
    if res.overridden:
        lines.append("  overridden:")
        lines += [f"    - {_candidate(c)}" for c in res.overridden]
    if res.excluded:
        lines.append("  excluded:")
        lines += [f"    - {_candidate(c)}" for c in res.excluded]
    if res.drift_findings:
        lines.append("  drift findings:")
        lines += [f"    - {d.message}" for d in res.drift_findings]
    lines.append("  trace:")
    lines += [f"    {i}. {step}" for i, step in enumerate(res.trace, 1)]
    return "\n".join(lines)
