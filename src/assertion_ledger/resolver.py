"""The resolver: eight deterministic gates, in order.

    1 IDENTITY → 2 APPLICABILITY → 3 FRESHNESS → 4 AUTHORITY → 5 AGREEMENT
    → 6 APPROVAL → 7 CONSEQUENCE → 8 DRIFT

`resolve()` is a PURE function of (assertions, retractions, approvals, policy,
as_of, known_at). No database, no clock, no LLM. Same inputs → same output, which
is what makes it testable, replayable for audits, and immune to prompt injection:
values are opaque data here; nothing in this file ever reads what a message *says*.

Every gate appends exactly one line to the trace, so a Resolution explains itself.
"""

import json
from collections.abc import Iterable
from datetime import UTC, datetime

from pydantic import JsonValue

from assertion_ledger._time import ensure_utc, fmt_day, format_duration
from assertion_ledger.models import (
    Approval,
    Assertion,
    CandidateView,
    DriftFinding,
    Resolution,
    Retraction,
    Status,
)
from assertion_ledger.policy.compiled import CompiledPolicy, EffectiveRule
from assertion_ledger.policy.schema import Stakes, TieBreak

_MIN = datetime.min.replace(tzinfo=UTC)

# ───────────────────────────── value equivalence ─────────────────────────────


def _is_number(v: JsonValue) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _canonical(v: JsonValue) -> str:
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def same_value(a: JsonValue, b: JsonValue, tolerance: float = 0.0) -> bool:
    """Numbers compare numerically (89000 == 89000.0, within tolerance); all else by JSON."""
    if _is_number(a) and _is_number(b):
        return abs(a - b) <= tolerance  # type: ignore[operator]
    return _canonical(a) == _canonical(b)


def _group_by_value(items: list[Assertion], tolerance: float) -> list[list[Assertion]]:
    """Split assertions into groups that agree on the value. Deterministic order."""
    if items and all(_is_number(a.value) for a in items):
        ordered = sorted(items, key=lambda a: (a.value, a.id))  # type: ignore[arg-type,return-value]
        groups: list[list[Assertion]] = []
        for a in ordered:
            if groups and abs(a.value - groups[-1][0].value) <= tolerance:  # type: ignore[operator]
                groups[-1].append(a)
            else:
                groups.append([a])
        return groups
    by_key: dict[str, list[Assertion]] = {}
    for a in sorted(items, key=lambda a: a.id):
        by_key.setdefault(_canonical(a.value), []).append(a)
    return [by_key[k] for k in sorted(by_key)]


# ───────────────────────────── ordering helpers ─────────────────────────────


def _latest_effective_key(a: Assertion) -> tuple[datetime, datetime, datetime, str]:
    """Total order for 'the most recent version of the same claim'."""
    return (a.effective_from or _MIN, a.observed_at, a.recorded_at, a.id)


def _latest_observed_key(a: Assertion) -> tuple[datetime, datetime, str]:
    return (a.observed_at, a.recorded_at, a.id)


def _view(a: Assertion, tier: int | None, reason: str | None = None) -> CandidateView:
    return CandidateView(
        assertion_id=a.id,
        source=a.source,
        tier=tier,
        value=a.value,
        source_ref=a.source_ref,
        evidence=a.evidence,
        effective_from=a.effective_from,
        effective_to=a.effective_to,
        observed_at=a.observed_at,
        recorded_at=a.recorded_at,
        reason=reason,
    )


# ───────────────────────────────── resolve ─────────────────────────────────


def resolve(
    *,
    subject: str,
    predicate: str,
    assertions: Iterable[Assertion],
    policy: CompiledPolicy,
    as_of: datetime,
    known_at: datetime,
    retractions: Iterable[Retraction] = (),
    approvals: Iterable[Approval] = (),
    identity_note: str | None = None,
) -> Resolution:
    """Decide what is true for (subject, predicate) at `as_of`, as known at `known_at`.

    as_of    = valid time: "what WAS the price on this date?"
    known_at = transaction time: "what did the ledger BELIEVE at this moment?"
    """
    as_of, known_at = ensure_utc(as_of), ensure_utc(known_at)
    rule = policy.rule_for(predicate)
    trace: list[str] = []

    def tier(a: Assertion) -> int | None:
        return policy.tier(a.source, predicate)

    def finish(status: Status, **kw: object) -> Resolution:
        return Resolution(
            subject=subject,
            predicate=predicate,
            as_of=as_of,
            known_at=known_at,
            status=status,
            policy_version=policy.version,
            rule=rule.pattern,
            trace=tuple(trace),
            **kw,  # type: ignore[arg-type]
        )

    # ── Gate 1: IDENTITY ── (alias → canonical id happens in the Ledger; we record it)
    trace.append(f"identity: {identity_note or subject}")

    # ── Gate 2: APPLICABILITY ──
    pool = sorted(
        (a for a in assertions if a.subject == subject and a.predicate == predicate),
        key=lambda a: a.id,
    )
    # Facts recorded after known_at did not exist yet. They are dropped SILENTLY: a replay
    # must be identical to what the ledger would have said at known_at, so even a count of
    # "later facts" would leak the future into the audit record.
    known = [a for a in pool if a.recorded_at <= known_at]
    retracted = {r.assertion_id: r for r in retractions if r.recorded_at <= known_at}
    known_approvals = sorted(
        (ap for ap in approvals if ap.recorded_at <= known_at),
        key=lambda ap: (ap.recorded_at, ap.id),
    )

    excluded: list[CandidateView] = []
    live: list[Assertion] = []
    for a in known:
        if a.id in retracted:
            excluded.append(_view(a, tier(a), f"retracted: {retracted[a.id].reason}"))
        elif a.effective_from and a.effective_from > as_of:
            excluded.append(
                _view(a, tier(a), f"not yet effective (from {fmt_day(a.effective_from)})")
            )
        elif a.effective_to and a.effective_to <= as_of:
            excluded.append(
                _view(a, tier(a), f"no longer effective (ended {fmt_day(a.effective_to)})")
            )
        else:
            live.append(a)

    # Supersession: B.supersedes_id == A.id drops A while B is live, but ONLY if B's tier
    # is >= A's. Authority comes from provenance: a Slack message that "supersedes" a
    # contract is ignored, whatever it says.
    by_id = {a.id: a for a in live}
    superseded: dict[str, str] = {}
    ignored_supersessions: list[str] = []
    for b in live:
        target = by_id.get(b.supersedes_id) if b.supersedes_id else None
        if target is None:
            continue
        tb, ta = tier(b), tier(target)
        if tb is not None and (ta is None or tb >= ta):
            superseded[target.id] = b.id
        else:
            ignored_supersessions.append(
                f"{b.source} (tier {tb}) cannot supersede {target.source} (tier {ta})"
            )
    for a_id, b_id in superseded.items():
        excluded.append(_view(by_id[a_id], tier(by_id[a_id]), f"superseded by {b_id}"))
    candidates = [a for a in live if a.id not in superseded]

    notes = []
    if excluded:
        notes.append(f"{len(excluded)} excluded")
    if ignored_supersessions:
        notes.append("ignored supersession: " + "; ".join(ignored_supersessions))
    trace.append(
        f"applicability: {len(candidates)} candidate(s) valid at {fmt_day(as_of)}"
        + (f" ({', '.join(notes)})" if notes else "")
    )
    if not candidates:
        return finish(Status.UNKNOWN, excluded=tuple(excluded))

    # ── Gate 3: FRESHNESS ── (age is measured from as_of, so replaying the past is honest)
    fresh: list[Assertion] = []
    stale: list[Assertion] = []
    for a in candidates:
        max_age = policy.max_age(a.source)
        if max_age is not None and as_of - a.observed_at > max_age:
            stale.append(a)
        else:
            fresh.append(a)
    trace.append(
        f"freshness: {len(fresh)} fresh, {len(stale)} stale"
        if stale
        else f"freshness: all {len(fresh)} within max_age"
    )

    def stale_view(a: Assertion) -> CandidateView:
        age = policy.max_age(a.source)
        return _view(
            a,
            tier(a),
            f"stale: observed {fmt_day(a.observed_at)}, "
            f"older than max_age {format_duration(age) if age else '?'}",
        )

    overridden: list[CandidateView] = [stale_view(a) for a in stale]

    if not fresh:
        eligible_stale = sorted(
            (a for a in stale if tier(a) is not None),
            key=lambda a: (tier(a), _latest_observed_key(a)),
            reverse=True,
        )
        if not eligible_stale:
            trace.append(f"authority: no stale candidate has authority for {predicate}")
            return finish(Status.UNKNOWN, overridden=tuple(overridden), excluded=tuple(excluded))
        stale_views = tuple(stale_view(a) for a in eligible_stale)
        ineligible_stale = tuple(
            _view(a, None, f"ineligible: {policy.eligibility(a.source, predicate)[1]}")
            for a in stale
            if tier(a) is None
        )
        return _consequence(
            finish,
            trace,
            rule,
            Status.STALE,
            best=eligible_stale[0],
            best_tier=tier(eligible_stale[0]),
            candidates=stale_views,
            overridden=ineligible_stale,
            excluded=tuple(excluded),
        )

    # ── Gate 4: AUTHORITY ── (tiers come from the POLICY, keyed by (source, predicate))
    eligible: list[tuple[int, Assertion]] = []
    for a in fresh:
        t, why = policy.eligibility(a.source, predicate)
        if t is None:
            overridden.append(_view(a, None, f"ineligible: {why}"))
        else:
            eligible.append((t, a))
    if not eligible:
        trace.append(
            f"authority: none of {len(fresh)} fresh candidate(s) is from a source "
            f"with authority for {predicate} (rule {rule.pattern})"
        )
        return finish(Status.UNKNOWN, overridden=tuple(overridden), excluded=tuple(excluded))
    top_tier = max(t for t, _ in eligible)
    top = [a for t, a in eligible if t == top_tier]
    for t, a in eligible:
        if t < top_tier:
            overridden.append(_view(a, t, f"lower authority tier ({t} < {top_tier})"))
    top_sources = ", ".join(sorted({a.source for a in top}))
    lower_count = sum(1 for t, _ in eligible if t < top_tier)
    trace.append(
        f"authority: rule {rule.pattern} → top tier {top_tier} ({top_sources}) → "
        f"{len(top)} candidate(s); {lower_count} lower-tier overridden"
    )

    # ── Gate 5: AGREEMENT ──
    groups = _group_by_value(top, rule.money_tolerance)
    winner: Assertion | None = None
    if len(groups) == 1:
        winner = max(groups[0], key=_latest_effective_key)
        trace.append(
            f"agreement: one value across {len(top)} top-tier candidate(s) → winner {winner.id}"
        )
    else:
        top_ids = {a.id for a in top}
        settlement = next(
            (
                ap
                for ap in reversed(known_approvals)
                if ap.chosen_assertion_id in top_ids and top_ids <= set(ap.covered_assertion_ids)
            ),
            None,
        )
        if settlement is not None:
            winner = next(a for a in top if a.id == settlement.chosen_assertion_id)
            trace.append(
                f"agreement: {len(groups)} values in top tier; settled by approval "
                f"{settlement.id} ({settlement.approved_by}) → winner {winner.id}"
            )
        elif rule.tie_break is not TieBreak.NONE:
            key = (
                (lambda a: a.observed_at)
                if rule.tie_break is TieBreak.LATEST_OBSERVED
                else (lambda a: a.effective_from or _MIN)
            )
            best_per_group = [max(g, key=_latest_effective_key) for g in groups]
            best_key = max(key(a) for a in best_per_group)
            leaders = [a for a in best_per_group if key(a) == best_key]
            if len(leaders) == 1:
                winner = leaders[0]
                trace.append(
                    f"agreement: {len(groups)} values in top tier; tie_break "
                    f"{rule.tie_break.value} → winner {winner.id}"
                )
            else:
                trace.append(
                    f"agreement: {len(groups)} values in top tier; tie_break "
                    f"{rule.tie_break.value} still tied → CONFLICT"
                )
        else:
            trace.append(
                f"agreement: {len(groups)} different values in top tier and rule "
                f"{rule.pattern} allows no tie-break → CONFLICT"
            )

    if winner is None:
        conflict_views = tuple(_view(a, top_tier) for g in groups for a in g)
        return _consequence(
            finish,
            trace,
            rule,
            Status.CONFLICT,
            best=max(top, key=_latest_observed_key),
            best_tier=top_tier,
            candidates=conflict_views,
            overridden=tuple(overridden),
            excluded=tuple(excluded),
        )

    for a in top:
        if a.id == winner.id:
            continue
        if same_value(a.value, winner.value, rule.money_tolerance):
            overridden.append(_view(a, top_tier, "same value as winner (corroborates)"))
        else:
            overridden.append(_view(a, top_tier, "same tier, different value; not chosen"))

    # ── Gate 6: APPROVAL ──
    if rule.require_approval:
        approval = next(
            (ap for ap in reversed(known_approvals) if ap.chosen_assertion_id == winner.id), None
        )
        if approval is None:
            trace.append(
                f"approval: required by rule {rule.pattern}; winner {winner.id} has no "
                "approval as of known_at → PENDING_APPROVAL"
            )
            return _consequence(
                finish,
                trace,
                rule,
                Status.PENDING_APPROVAL,
                best=winner,
                best_tier=top_tier,
                candidates=(_view(winner, top_tier),),
                overridden=tuple(overridden),
                excluded=tuple(excluded),
            )
        trace.append(f"approval: winner approved by {approval.approved_by} ({approval.id})")
    else:
        trace.append("approval: not required")

    # ── Gate 7: CONSEQUENCE ──
    trace.append(f"consequence: stakes {rule.stakes.value} → RESOLVED")

    # ── Gate 8: DRIFT ──
    drift = _drift(rule, winner, candidates, policy, predicate)
    trace.append(
        "drift: disabled by rule"
        if not rule.drift_findings
        else (f"drift: {len(drift)} finding(s)" if drift else "drift: none")
    )
    return finish(
        Status.RESOLVED,
        value=winner.value,
        winner=_view(winner, top_tier),
        overridden=tuple(overridden),
        excluded=tuple(excluded),
        drift_findings=tuple(drift),
    )


def _consequence(
    finish,  # noqa: ANN001  (closure from resolve)
    trace: list[str],
    rule: EffectiveRule,
    status: Status,
    *,
    best: Assertion,
    best_tier: int | None,
    candidates: tuple[CandidateView, ...],
    overridden: tuple[CandidateView, ...],
    excluded: tuple[CandidateView, ...],
) -> Resolution:
    """Gate 7 for the unresolved outcomes: high stakes never guess; low stakes may."""
    if rule.stakes is Stakes.LOW:
        trace.append(
            f"consequence: stakes low → best guess {_canonical(best.value)} from {best.source} "
            f"(was {status.value}); verify before acting"
        )
        trace.append("drift: skipped (no authoritative winner)")
        return finish(
            Status.RESOLVED,
            value=best.value,
            winner=_view(best, best_tier, f"best guess (was {status.value})"),
            candidates=candidates,
            overridden=overridden,
            excluded=excluded,
            best_guess_from=status,
            warnings=(
                f"Best guess under low-stakes rule {rule.pattern}: the ledger could not "
                f"resolve this ({status.value}). Verify before acting on it.",
            ),
        )
    trace.append(f"consequence: stakes high → no guess; returning {status.value}")
    return finish(status, candidates=candidates, overridden=overridden, excluded=excluded)


def _drift(
    rule: EffectiveRule,
    winner: Assertion,
    candidates: list[Assertion],
    policy: CompiledPolicy,
    predicate: str,
) -> list[DriftFinding]:
    """Applicable non-winners whose value differs from the winner (agents' proposals excluded)."""
    if not rule.drift_findings:
        return []
    findings: list[DriftFinding] = []
    for a in candidates:
        if a.id == winner.id or policy.is_propose_only(a.source):
            continue
        if same_value(a.value, winner.value, rule.money_tolerance):
            continue
        newer = a.observed_at > winner.observed_at
        message = (
            f"{a.source} says {_canonical(a.value)} but {winner.source} (winner) says "
            f"{_canonical(winner.value)}"
        )
        if newer:
            message += "; the disagreeing source is NEWER: check for an amendment not yet ingested"
        findings.append(
            DriftFinding(
                source=a.source,
                assertion_id=a.id,
                value=a.value,
                winner_assertion_id=winner.id,
                winner_source=winner.source,
                lower_tier_is_newer=newer,
                message=message,
            )
        )
    return findings


def unknown_identity(
    *,
    subject: str,
    predicate: str,
    policy: CompiledPolicy,
    as_of: datetime,
    known_at: datetime,
    reason: str,
) -> Resolution:
    """Gate 1 failure: no single canonical subject for the given name or alias."""
    return Resolution(
        subject=subject,
        predicate=predicate,
        as_of=ensure_utc(as_of),
        known_at=ensure_utc(known_at),
        status=Status.UNKNOWN,
        policy_version=policy.version,
        rule=policy.rule_for(predicate).pattern,
        trace=(f"identity: {reason} → UNKNOWN",),
    )
