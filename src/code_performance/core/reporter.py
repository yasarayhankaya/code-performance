"""Build the JSON report that the MCP tool returns.

Shape is informally the "Reporting contract (draft)" in ``docs/METRICS.md``;
the schema is versioned (``schema_version``) so consumers can evolve safely.
"""

from __future__ import annotations

import platform
import sys
from datetime import datetime, timezone

from .. import __version__
from .analyzer import (
    Derived,
    Metrics,
    MetricStat,
    is_spawn_heavy,
)
from .baseline import BaselineSnapshot
from .collector import MIN_RELIABLE_SAMPLES
from .energy import Energy
from .environment import EnvironmentInfo
from .io import IoMeasures
from .types import RunResult

# 1.9: reframed bottleneck → measures-first. `derived.bottleneck` /
# `headline.primary_savings_*` removed in favor of neutral resource measures,
# an optional `suggested_focus` hint, and per-metric convergence signals.
# 1.10: token slimming from field feedback: `headline` no longer
# duplicates `derived.suggested_focus_basis`, and `stdout_tail`/`stderr_tail`
# appear only on a failed run or the anchor run. New conditional keys —
# `baseline.artifact_changed`, `convergence.per_metric[*].includes_recovery` —
# are additive and, being conditional, would not have needed the bump alone.
# Also in 1.10: `headline` drops
# its byte-identical `resource_measures`/`savings`/`savings_significance`
# duplicates (the canonical copies live in `derived` and the top level);
# `baseline.captured_at`/`metrics`/`notes` are absent, not null, when no
# baseline exists; `measurement.language` is absent when no adapter matched.
# On the wire the report is compact JSON with floats at 4 significant figures
# (`server._wire`); the dict the implementations return is unchanged in shape.
SCHEMA_VERSION = "1.10"

# The savings the agent typically acts on, surfaced per-metric so the agent —
# not the server — chooses which to optimize (measures-first).
_HEADLINE_SAVINGS: tuple[tuple[str, str], ...] = (
    ("savings_ET_cpu", "ET_cpu"),
    ("savings_MP", "MP"),
    ("savings_MI", "MI"),
)

# Reported metric field -> (human label, unit formatter) for the spread note.
_FIELD_LABELS = {
    "ET_wall_s": "ET_wall",
    "ET_cpu_s": "ET_cpu",
    "MP_bytes": "MP",
    "MI_byte_seconds": "MI",
}
_GiB = 1024**3

# Minimum relative change treated as meaningful when no measured spread is
# available (i.e. a single run). With repeated runs the measured noise floor can
# raise this. Chosen conservatively; early trials saw ~13% jitter.
DEFAULT_NOISE_FLOOR = 0.05

# savings key -> the metric field whose spread bounds that saving's significance.
_SAVINGS_TO_FIELD = {
    "savings_ET_wall": "ET_wall_s",
    "savings_ET_cpu": "ET_cpu_s",
    "savings_MP": "MP_bytes",
    "savings_MI": "MI_byte_seconds",
}

# Memory is read off the sampled series, so with too few samples a peak can be missed and
# an integral is a guess. CPU and wall time are counted or clocked, so they stand.
TOO_FEW_SAMPLES_REASON = "too_few_samples"


def too_few_samples(count: int | None) -> bool:
    """Whether a side's memory figures rest on too few samples. Unknown is not too few."""
    return count is not None and count < MIN_RELIABLE_SAMPLES


# The two metrics a denied sample tick destroys, and the two savings that rest on them.
# CPU and IO counters are cumulative and carried forward per PID, so a tick
# that could not read a process loses nothing permanently — the next readable tick
# recovers the total. RSS is deliberately live-tree-only, because peak memory and the
# memory integral ask what was resident *at instant t*, so an unread process at that
# instant is simply gone from the series with nothing to carry forward. Same denial, two
# different failure modes, so they get two different policies.
MEMORY_FIELDS = ("MP_bytes", "MI_byte_seconds")
_MEMORY_SAVINGS = ("savings_MP", "savings_MI")
DEGRADED_MEMORY_REASON = "memory_not_carried_forward"
# The sampled memory series covered the wrapper process only. Same shape of problem as
# above, one step worse: not understated but about something else.
TREE_UNREADABLE_REASON = "process_tree_unreadable"
# The anchor's ET_cpu was counted a different way. Not a degraded *metric* — this run's
# figure is the better one — but a comparison between two different quantities, which is
# why this reason reaches `savings_withheld` and never `degraded_metrics`.
CPU_ACCOUNTING_CHANGED_REASON = "cpu_accounting_changed"
# The workload left a process running, so the kernel never counted it. Unlike the reason
# above this *is* a degraded metric: ET_cpu is an undercount, and by a factor.
UNREAPED_REASON = "processes_left_unreaped"
# The sampler never saw some processes, so the memory series never saw their footprint.
# Flagged but *not* withheld — see the reasoning where it is applied in ``build_report``.
SUBTICK_REASON = "processes_too_short_to_sample"
# The reference was sampled at a different rate. ET_wall and ET_cpu are kernel-counted
# and do not care, but MP and MI are read *off the sampled series* — a coarser rate
# misses narrower peaks, so the two figures disagree by sampling resolution, not by
# what the code does. Withholds the memory comparison alone, mirroring how
# `cpu_accounting_changed` withholds only ET_cpu.
SAMPLE_RATE_CHANGED_REASON = "sample_rate_changed"
# The reference was produced under different recorded conditions (see the keys named in
# `context_changed` / `previous_context_changed`) and the damage is not confined to a
# nameable metric, so the whole comparison is withheld. `command_changed` is the special
# case important enough to keep its own name.
COMMAND_CHANGED_REASON = "command_changed"
CONTEXT_CHANGED_REASON = "context_changed"

# Fingerprint keys whose drift damages only *named* metrics rather than the whole
# comparison: `cpu_accounting` invalidates the ET_cpu comparison alone, `sample_hz`
# the sampled-series comparisons alone — always MP/MI, plus ET_cpu where the run's
# CPU was itself sampled rather than kernel-counted (see `_reference_withheld`).
# Every other changed key — command,
# warmup_runs (moves one-time build cost in or out of the measured window), the
# isolation shape, the host itself — changes what was measured in a way no per-metric
# statement can contain, so it disqualifies the comparison outright. The fingerprint
# only records keys that change what gets measured (that is its admission rule), so
# unknown-to-this-set keys default to disqualifying, never to comparable.
PER_METRIC_CONTEXT_KEYS = frozenset({"cpu_accounting", "sample_hz"})


def disqualifying_context_changes(changed: list[str] | None) -> list[str]:
    """The changed fingerprint keys that invalidate a comparison outright."""
    return [k for k in (changed or []) if k not in PER_METRIC_CONTEXT_KEYS]


def context_not_comparable_reason(changed: list[str] | None) -> str | None:
    """Why a reference with this drift cannot be compared at all, or ``None``.

    ``None`` means the drift (if any) is per-metric only — the comparison stands,
    minus the withheld metrics.
    """
    disqualifying = disqualifying_context_changes(changed)
    if not disqualifying:
        return None
    return COMMAND_CHANGED_REASON if "command" in disqualifying else CONTEXT_CHANGED_REASON


# Both stored spellings of each metric, so dropping a field from a stored reference drops
# its convenience duplicate with it. An anchor holding `MP_gb` but not `MP_bytes` would be
# worse than one holding neither: `compute_savings` reads the canonical key and would
# report no memory reference while `get_baseline` shows a memory number.
_FIELD_ALIASES = {
    "ET_wall_s": ("ET_wall_s",),
    "ET_cpu_s": ("ET_cpu_s",),
    "MP_bytes": ("MP_bytes", "MP_gb"),
    "MI_byte_seconds": ("MI_byte_seconds", "MI_gb_seconds"),
}


def drop_untrusted(values: dict, untrusted: dict[str, str]) -> dict:
    """``values`` without the fields this run cannot honestly contribute to a reference.

    An anchor and a history record are not reports: they are frozen and every later run is
    scored against them, so a number that is merely *flagged* in a report is still poison
    here. Omitting the field is what makes that safe — ``compute_savings`` already returns
    ``None`` for a baseline field it cannot find, which is the existing meaning "the
    reference had no such value", so nothing downstream needs to learn a new case.
    """
    excluded = {alias for f in untrusted for alias in _FIELD_ALIASES.get(f, (f,))}
    return {k: v for k, v in values.items() if k not in excluded}


def _safe_ratio(num: float, denom: float) -> float | None:
    if denom is None or denom <= 0:
        return None
    return (denom - num) / denom


def compute_savings(current: Metrics, baseline_metrics: dict) -> dict[str, float | None]:
    """savings_X = (X_baseline − X_current) / X_baseline, per METRICS.md §9.

    Returns ``None`` for any field whose baseline is missing or zero (rather
    than fabricating a number).
    """
    b_wall = baseline_metrics.get("ET_wall_s", 0.0)
    b_cpu = baseline_metrics.get("ET_cpu_s", 0.0)
    b_mp = float(baseline_metrics.get("MP_bytes", 0))
    b_mi = baseline_metrics.get("MI_byte_seconds", 0.0)
    return {
        "savings_ET_wall": _safe_ratio(current.ET_wall_s, b_wall),
        "savings_ET_cpu": _safe_ratio(current.ET_cpu_s, b_cpu),
        "savings_MP": _safe_ratio(float(current.MP_bytes), b_mp),
        "savings_MI": _safe_ratio(current.MI_byte_seconds, b_mi),
    }


def assess_significance(
    savings: dict[str, float | None],
    current_stats: dict[str, MetricStat] | None,
    baseline_spread: dict | None,
    noise_floor: float,
    memory_too_few_samples: bool = False,
) -> dict[str, dict]:
    """Decide whether each saving exceeds the measurement noise.

    The per-metric floor is the larger of ``noise_floor`` and the combined
    relative spread of the baseline and current runs (added in quadrature).
    ``significant`` is ``None`` when the saving itself is unknown (no baseline).

    A small spread is not evidence when both sides were barely sampled: a short run can
    miss the same peak every time. So with ``memory_too_few_samples`` a memory saving is
    never significant, and ``reason`` says why.
    """
    out: dict[str, dict] = {}
    for skey, frac in savings.items():
        fieldname = _SAVINGS_TO_FIELD.get(skey)
        cv_cur = (
            current_stats[fieldname].cv if current_stats and fieldname in current_stats else 0.0
        )
        cv_base = float(baseline_spread.get(fieldname, 0.0)) if baseline_spread else 0.0
        combined = (cv_cur**2 + cv_base**2) ** 0.5
        floor = max(noise_floor, combined)
        out[skey] = {
            "significant": (None if frac is None else abs(frac) > floor),
            "noise_floor": floor,
        }
        if memory_too_few_samples and fieldname in MEMORY_FIELDS and frac is not None:
            out[skey].update(significant=False, reason=TOO_FEW_SAMPLES_REASON)
    return out


def compute_convergence(
    current: Metrics,
    previous_metrics: dict | None,
    current_stats: dict[str, MetricStat] | None,
    previous_spread: dict | None,
    noise_floor: float,
    iterations: int,
    withheld: tuple[str, ...] = (),
    memory_too_few_samples: bool = False,
) -> dict:
    """Marginal change vs. the *previous* run, reported **per metric**.

    For every metric we surface ``marginal_pct`` (change vs. the previous run),
    ``significant`` (beyond the noise floor), ``diminishing_returns`` (did **not**
    significantly improve — a plateau *or* a regression), and
    ``regressed_last_step`` (significantly *hurt* it). These are **descriptive
    facts, not directives** — which metric to watch, whether to keep iterating,
    revert, or change approach, and how many turns to spend, is the agent's call.
    The server only reports what the measurement shows for each metric.

    ``withheld`` names savings this run cannot honestly report — a metric whose series
    was damaged by a denied sample tick. They are dropped rather than set to ``None``,
    because ``None`` already means "the reference had no such value".
    """
    marginal = compute_savings(current, previous_metrics) if previous_metrics else {}
    marginal = {k: v for k, v in marginal.items() if k not in withheld}
    marginal_sig = (
        assess_significance(
            marginal, current_stats, previous_spread, noise_floor, memory_too_few_samples
        )
        if marginal
        else {}
    )

    per_metric: dict[str, dict] = {}
    for skey, _label in _HEADLINE_SAVINGS:
        frac = marginal.get(skey)
        if frac is None or marginal_sig.get(skey, {}).get("reason") == TOO_FEW_SAMPLES_REASON:
            continue  # no claim either way: neither progress nor a plateau was measured
        floor = marginal_sig.get(skey, {}).get("noise_floor", noise_floor)
        per_metric[skey] = {
            "marginal_pct": frac * 100.0,
            "significant": abs(frac) > floor,
            "diminishing_returns": not (frac > floor),  # plateau or regression
            "regressed_last_step": frac < -floor,
        }

    return {
        "iterations": iterations,
        "marginal_savings": marginal,
        "marginal_significance": marginal_sig,
        "per_metric": per_metric,
    }


def build_report(
    *,
    label: str,
    command: str,
    run: RunResult,
    metrics: Metrics,
    derived: Derived,
    baseline: BaselineSnapshot | None,
    is_baseline_snapshot: bool,
    sample_hz: float,
    metric_stats: dict[str, MetricStat] | None = None,
    baseline_spread: dict | None = None,
    previous_metrics: dict | None = None,
    previous_spread: dict | None = None,
    previous_context_changed: list[str] | None = None,
    previous_min_sample_count: int | None = None,
    iterations: int = 1,
    repeat: int = 1,
    noise_floor: float = DEFAULT_NOISE_FLOOR,
    resolution_limited: bool = False,
    min_sample_count: int | None = None,
    language: str | None = None,
    warmup_runs: int = 0,
    process_count: int = 1,
    isolation: dict | None = None,
    energy: Energy | None = None,
    environment: EnvironmentInfo | None = None,
    io: IoMeasures | None = None,
    runs_passed: int | None = None,
    runs_failed: int = 0,
    baseline_not_captured: str | None = None,
    comparable: bool = True,
    context_changed: list[str] | None = None,
    artifact_changed: bool = False,
    previous_artifact_changed: bool | None = None,
    not_comparable_reason: str | None = None,
    process_tree_unavailable_reason: str | None = None,
    process_tree_denials: int = 0,
    cpu_accounting: str = "sampled",
    cpu_accounting_reason: str | None = None,
    cpu_unattributed_s: float | None = None,
    cpu_unwitnessed_s: float | None = None,
    unmeasured: dict[str, str] | None = None,
    failed_run: RunResult | None = None,
) -> dict:
    """Assemble the final JSON-serializable report object.

    ``comparable`` is ``False`` when the run cannot honestly be scored against the
    baseline — no measured run passed its own test gate (the numbers then describe the
    failure, and a crash "saves" everything), or the anchor was captured under
    disqualifying different conditions (a different command is the canonical case;
    any fingerprint drift outside ``PER_METRIC_CONTEXT_KEYS`` counts), or the host
    never let us see the workload's child processes so the numbers describe the
    wrapper shell. Savings and marginal convergence are withheld in that case;
    ``not_comparable_reason`` says which.

    Both denial paths now reduce to the same **per-metric** statement, because the thing
    they damage is the sampled series and ET_cpu need not come from it: peak memory and
    the memory integral are lost (understated by a denied tick, wrapper-only when nothing
    past the root was ever read), while kernel-counted CPU is untouched. The affected
    fields are named in ``measurement.degraded_metrics`` — keyed exactly like
    ``metrics_spread``, and by canonical name for ``metrics`` — and
    their savings in ``baseline.savings_withheld``. Only when ET_cpu was itself *sampled*
    does a blinded tree invalidate the whole comparison, which the caller signals by
    passing ``comparable=False``.
    """
    # ``unmeasured`` (metric field -> reason) are placeholders, not readings: they appear
    # nowhere in the report. ``failed_run`` is the first measured repeat that failed. One is
    # enough to fail the whole call, whatever the passing repeats (the metrics) look like.
    unmeasured = unmeasured or {}
    passed = run.passed and failed_run is None
    spawn_heavy = is_spawn_heavy(process_count)
    # Derived rather than passed in: which quantities a denial costs is a fact about the
    # mechanism, not a policy the caller gets to set, and deriving it keeps the withheld
    # keys and the prose from ever disagreeing. Ordered by severity — "about the wrapper
    # process" is worse news than "understated" and says so.
    memory_unusable_reason = (
        TREE_UNREADABLE_REASON
        if process_tree_unavailable_reason
        else (DEGRADED_MEMORY_REASON if process_tree_denials else None)
    )
    # An anchor with no fingerprint was captured before 2026-07-29 — the fingerprint and
    # the per-PID CPU fix shipped together, so a missing one dates the other.
    # Back then the sampler lost the CPU of children that exited between ticks, making
    # such an anchor's ET_cpu far too small on a forking workload: this run would then
    # show a large regression that never happened.
    #
    # Deliberately *not* gated on `spawn_heavy` (50+ processes): the reproduction lost 85%
    # of its CPU with seven, so that threshold would hide the caveat from exactly the
    # ordinary forking suite (`go test ./...`, pytest with subprocess tests) most likely to
    # hit it. Three is the smallest count that admits the failure — a plain single command
    # is the shell plus itself, and sequential children that can vanish need one more.
    # Self-limiting either way: every anchor captured since carries a fingerprint.
    stale_cpu_anchor = (
        baseline is not None
        and not is_baseline_snapshot
        and process_count >= 3
        and not baseline.context
    )
    savings: dict[str, float | None] = {}
    if baseline is not None and not is_baseline_snapshot and comparable:
        savings = compute_savings(metrics, baseline.metrics)

    # Every comparison this run cannot honestly make, and why — in two layers, because
    # the causes have different scopes. This run's *own* damage (a blinded memory
    # series, an unreaped process) poisons every comparison the run makes and lives in
    # `withheld_reasons`. Drift against a *reference* (the anchor counted CPU the other
    # way, the previous run sampled at another rate) invalidates only the comparison
    # against that reference — the anchor and the previous run each carry their own
    # fingerprint and can legitimately drift independently, so those withholds are
    # attached per reference in `_reference_withheld`. Folding both layers into one
    # dict was the earlier shape, and it over-withheld: an anchor from the sampled-CPU
    # era denied the marginal ET_cpu signal of two kernel-counted runs that were
    # honestly comparable to each other.
    withheld_reasons: dict[str, str] = {}
    if memory_unusable_reason:
        withheld_reasons.update({k: memory_unusable_reason for k in _MEMORY_SAVINGS})
    if cpu_unattributed_s:
        # This run's own ET_cpu is an undercount, so there is nothing sound to compare
        # against *any* reference. Takes precedence over the accounting-change reason
        # below ("setdefault" there): "your number is wrong" is more fundamental than
        # "the reference was counted differently".
        withheld_reasons["savings_ET_cpu"] = UNREAPED_REASON
    withheld_reasons.update(
        {k: unmeasured[f] for k, f in _SAVINGS_TO_FIELD.items() if f in unmeasured}
    )

    def _reference_withheld(changed: list[str] | None) -> dict[str, str]:
        out = dict(withheld_reasons)
        if "cpu_accounting" in (changed or []):
            # The reference counted CPU the other way. Sampling misses processes that
            # live and die between two ticks, so the two figures differ by however
            # spawn-heavy the workload is — a factor, not a percentage, and in the
            # direction that reads as a regression. ET_wall, MP and MI are unaffected
            # and still compare.
            out.setdefault("savings_ET_cpu", CPU_ACCOUNTING_CHANGED_REASON)
        if "sample_hz" in (changed or []):
            # The reference's memory series was sampled at a different resolution, so
            # MP/MI differences measure the sampling, not the code. ET_wall and — when
            # the kernel counted it — ET_cpu still compare.
            for key in _MEMORY_SAVINGS:
                out.setdefault(key, SAMPLE_RATE_CHANGED_REASON)
            if cpu_accounting != "kernel":
                # Field-reproduced hole in the original per-metric carve-out: where
                # the platform gave no kernel figure (docker mode, no `wait4`),
                # ET_cpu is read off the same rate-sensitive sampled series as
                # MP/MI — a rate change alone produced a 50% ET_cpu "marginal". The
                # carve-out's premise ("kernel-counted times never see the sampler")
                # only holds when the counting *was* kernel. A reference counted the
                # other way is already withheld above with the more specific reason
                # (`setdefault`).
                out.setdefault("savings_ET_cpu", SAMPLE_RATE_CHANGED_REASON)
        return out

    # Metric *values* that are wrong, as opposed to comparisons that are invalid. Keyed by
    # canonical metric field — exactly `metrics_spread`'s key space. `metrics` additionally
    # carries the `MP_gb`/`MI_gb_seconds` convenience duplicates, which are the same
    # quantities and equally affected but are not named here; a consumer reading only the
    # GB forms has to map them back.
    degraded_metrics: dict[str, str] = {}
    if memory_unusable_reason:
        degraded_metrics.update({f: memory_unusable_reason for f in MEMORY_FIELDS})
    elif cpu_unwitnessed_s:
        # Flagged, and deliberately *not* added to `withheld_reasons` above — the one case
        # so far where a metric's value is called wrong while its comparison is allowed to
        # stand, which is what keeping the two keys separate was for.
        #
        # The denial errors were environmental: they arrived when a host changed, so they
        # showed up as a *change* in the numbers and a savings ratio carried the whole error.
        # This one is a property of the workload's own shape, so it reproduces run to run
        # and largely cancels in the ratio. Withholding would therefore delete the memory
        # comparison permanently for every spawn-heavy suite — precisely the workloads whose
        # memory most needs optimizing — to guard against a residue. The cancellation does
        # break when a change alters the process-lifetime distribution, which is exactly
        # what optimizing a forking loop does; the flag is what tells the reader that, and
        # it does so without throwing the measurement away.
        degraded_metrics.update({f: SUBTICK_REASON for f in MEMORY_FIELDS})
    if cpu_unattributed_s:
        degraded_metrics["ET_cpu_s"] = UNREAPED_REASON
    degraded_metrics.update(unmeasured)

    # Dropped, not nulled: ``None`` already means "the baseline had no such value", and
    # a withheld saving is a different statement that needs its own name. The reported
    # key names only what was withheld from a comparison that would otherwise have
    # happened, so it stays absent when there was nothing to compare against anyway.
    anchor_withheld = _reference_withheld(context_changed)
    withheld = {k: r for k, r in anchor_withheld.items() if k in savings}
    savings = {k: v for k, v in savings.items() if k not in anchor_withheld}

    baseline_samples = baseline.context.get("min_sample_count") if baseline else None
    significance = (
        assess_significance(
            savings,
            metric_stats,
            baseline_spread,
            noise_floor,
            resolution_limited or too_few_samples(baseline_samples),
        )
        if savings
        else {}
    )

    # The marginal comparison rests on the *previous run's* fingerprint, not the
    # anchor's: this run's own damage applies to both references, but drift-based
    # withholds are judged against the record actually being compared to.
    marginal_withheld = _reference_withheld(previous_context_changed)
    convergence = compute_convergence(
        metrics,
        previous_metrics,
        metric_stats,
        previous_spread,
        noise_floor,
        iterations,
        withheld=tuple(marginal_withheld),
        memory_too_few_samples=resolution_limited or too_few_samples(previous_min_sample_count),
    )
    if previous_artifact_changed is not None:
        # Vs-previous, unlike `baseline.artifact_changed`, and emitted in *both*
        # directions when known: `false` is the stale-build tell — the caller changed
        # code, measured, and the executable behind the command is byte-identical to
        # the previous run's, so the measurement is of a no-op. Emitted only for
        # project-local artifacts (the caller decides; see the reasoning at the call
        # site), so a stable toolchain binary never turns it into a non-news key.
        convergence["previous_artifact_changed"] = previous_artifact_changed
    if previous_context_changed:
        # Which recorded conditions differ from the previous run's, mirroring
        # `baseline.context_changed` — and, when that withholds the comparison
        # outright, why the marginal block is empty. Conditional, and
        # named so an absent marginal cannot be mistaken for "first run of a label".
        convergence["previous_context_changed"] = previous_context_changed
        marginal_not_compared = context_not_comparable_reason(previous_context_changed)
        if marginal_not_compared:
            convergence["previous_not_compared_reason"] = marginal_not_compared
    # A marginal improvement right after a regression is partly the revert's recovery.
    # Measured in the field: an agent reverted a regressing change, and the *next*,
    # unrelated edit was credited with +20.8% ET_cpu / +33.2% MI marginal
    # "improvement" that was entirely the climb back. The comparison itself is honest
    # — the run really did improve on its predecessor — but attributing the gain to
    # the last edit is not, so the fact is named per metric: the previous run stood
    # significantly worse than the anchor, and this step's gain includes recovery.
    # Judged only where the anchor comparison itself stands (`skey in savings`, which
    # is already filtered of withholds), and conditional.
    if baseline is not None and not is_baseline_snapshot and previous_metrics:
        for skey, entry in convergence.get("per_metric", {}).items():
            if skey not in savings:
                continue
            fieldname = _SAVINGS_TO_FIELD[skey]
            base_v = baseline.metrics.get(fieldname)
            prev_v = previous_metrics.get(fieldname)
            floor = (
                convergence.get("marginal_significance", {})
                .get(skey, {})
                .get("noise_floor", noise_floor)
            )
            if (
                entry.get("significant")
                and entry.get("marginal_pct", 0.0) > 0.0
                and isinstance(base_v, (int, float))
                and base_v > 0
                and isinstance(prev_v, (int, float))
                and prev_v > base_v * (1.0 + floor)
            ):
                entry["includes_recovery"] = True
    summary = _summary(
        label,
        run,
        metrics,
        derived,
        is_baseline_snapshot,
        savings,
        significance,
        resolution_limited,
        min_sample_count if min_sample_count is not None else len(run.samples),
        convergence,
        metric_stats,
        repeat,
        # The prose has to make the same call as the `energy` block below, or the summary
        # publishes a wrapper-only wattage in the same breath as the block reports itself
        # unavailable — and the summary is the part an agent acts on.
        None if process_tree_unavailable_reason or unmeasured else energy,
        process_count,
        spawn_heavy,
        io,
        not_comparable_reason,
        stale_cpu_anchor,
        process_tree_unavailable_reason,
        process_tree_denials,
        cpu_accounting == "kernel",
        CPU_ACCOUNTING_CHANGED_REASON in withheld.values(),
        cpu_unattributed_s,
        cpu_unwitnessed_s,
        cpu_accounting_reason,
        baseline.omitted_metrics if baseline is not None else None,
        unmeasured,
        failed_run,
        runs_failed,
    )

    report = {
        "schema_version": SCHEMA_VERSION,
        "server_version": __version__,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "label": label,
        "command": command,
        "passed": passed,
        "exit_code": (failed_run or run).exit_code,
        "metrics": drop_untrusted(metrics.as_dict(), unmeasured),
        # Every shape measure rests on both CPU and memory, or is a hint drawn from them.
        "derived": {"suggested_focus": "unknown"} if unmeasured else derived.as_dict(),
        "baseline": {
            "is_baseline_snapshot": is_baseline_snapshot,
            # Absent, not null, when no baseline exists (schema 1.10): three keys
            # saying "there is nothing here" on every unanchored run were paid-for
            # non-news — `is_baseline_snapshot` plus `not_captured_reason`
            # already carry the state. Savings `null`s are different and stay: there
            # `null` means "the reference had no such value", a per-field statement.
            **(
                {
                    "captured_at": baseline.captured_at,
                    "metrics": baseline.metrics,
                    "notes": baseline.notes,
                }
                if baseline
                else {}
            ),
            # Only present when this run *could* have anchored a baseline and was
            # refused, so the agent knows the anchor is still unset and why.
            **({"not_captured_reason": baseline_not_captured} if baseline_not_captured else {}),
            # Which recorded conditions differ from the anchor's, and — when that
            # invalidates the comparison outright — why the savings are missing.
            **({"context_changed": context_changed} if context_changed else {}),
            # The executable behind the (unchanged) command is not the bytes that
            # anchored. Disclosure, not drift: in a compiled optimization loop this
            # is true on every honest iteration — the rebuild is the change being
            # measured — so it never withholds anything. Its *absence* despite a
            # claimed code change is the interesting reading: a stale binary
            # measures a no-op. Anchored bytes are auditable via `get_baseline`.
            **({"artifact_changed": True} if artifact_changed else {}),
            **({"not_comparable_reason": not_comparable_reason} if not_comparable_reason else {}),
            **({"anchor_predates_cpu_fix": True} if stale_cpu_anchor else {}),
            # A snapshot that deliberately holds fewer than four metrics, and why. Without
            # this a partial anchor is indistinguishable from a corrupt or truncated one,
            # and the missing savings read as a bug rather than as the honest answer.
            **(
                {"anchor_omitted_metrics": baseline.omitted_metrics}
                if (baseline is not None and baseline.omitted_metrics)
                else {}
            ),
            # Which savings were dropped and why, so their absence cannot be mistaken
            # for "the baseline had no value there". Self-contained: a consumer reading
            # only this block still learns the cause.
            **({"savings_withheld": withheld} if withheld else {}),
        },
        "savings": savings,
        "savings_significance": significance,
        "convergence": convergence,
        "headline": {
            # Measures-first: the focus hint plus the two summary-level facts. The
            # `resource_measures`, `savings` and `savings_significance` duplicates
            # were byte-identical copies of `derived` and the top-level blocks —
            # measured at 172 tokens per steady-state call saying nothing twice
            # (schema 1.10). `derived.parallelism` stays the raw
            # ET_cpu/ET_wall occupancy — values below 1.0 are meaningful.
            "suggested_focus": "unknown" if unmeasured else derived.suggested_focus,
            # No `suggested_focus_basis` here either: `derived` carries the one
            # canonical copy — the field report counted the duplicates as pure
            # token cost on every response.
            "spawn_heavy": spawn_heavy,
            "summary": summary,
        },
        "measurement": {
            # Absent when no adapter matched (schema 1.10): `null` said only "no
            # language was detected", which the key's absence says for free.
            **({"language": language} if language else {}),
            "sample_hz": sample_hz,
            "sample_count": len(run.samples),
            "repeat": repeat,
            "warmup_runs": warmup_runs,
            # Both counts appear only when something failed: for a clean measurement
            # they are `repeat` and 0, and `metrics_spread[*].n` already states how
            # many runs the median covers (no always-on keys for non-news).
            **(
                {
                    "runs_passed": (runs_passed if runs_passed is not None else repeat),
                    "runs_failed": runs_failed,
                }
                if runs_failed
                else {}
            ),
            "process_count": process_count,
            # spawn-heavy: many short-lived processes → wall time is startup-dominated;
            # prefer ET_cpu / MI for the per-invocation algorithmic signal.
            "spawn_heavy": spawn_heavy,
            # isolation actually used (vs. requested) to reduce variance; see sandbox.py.
            "isolation": (isolation or {"isolation": "none", "requested": "none"}),
            # Reported `metrics` are per-run medians (outlier-robust on noisy
            # hardware); `metrics_spread` also carries EffiBench-style mean±stdev.
            "central_estimate": "median",
            "resolution_limited": resolution_limited,
            "min_sample_count": (
                min_sample_count if min_sample_count is not None else len(run.samples)
            ),
            "noise_floor": noise_floor,
            # Absent unless something was actually denied: the reason only
            # for total blindness, the count whenever any tick was refused — a
            # partially-denied run is still comparable but the reader should know.
            **(
                {"process_tree_unavailable_reason": process_tree_unavailable_reason}
                if process_tree_unavailable_reason
                else {}
            ),
            **({"process_tree_denials": process_tree_denials} if process_tree_denials else {}),
            # Names the metric fields whose *values* are wrong, not just their savings.
            # Keyed exactly like `metrics_spread`, so one key labels the values, their
            # spread and (via the canonical names) `metrics` too, instead of repeating
            # itself in each. `metrics`'s `_gb` duplicates are affected but unnamed.
            **({"degraded_metrics": degraded_metrics} if degraded_metrics else {}),
            # Where the headline cost metric came from. Unconditional, against the usual
            # preference for conditional keys, for three reasons that all point
            # the same way: kernel and sampled ET_cpu differ by a factor rather than a
            # rounding on spawn-heavy work, so a caller comparing numbers across hosts or
            # across time has to know which it holds; the value is what goes into the
            # baseline fingerprint, and `compare_context` only compares keys that both
            # sides carry, so a key that vanished when it was "normal" could never flag a
            # migration; and it is four tokens.
            "cpu_accounting": cpu_accounting,
            **(
                {"cpu_accounting_reason": cpu_accounting_reason}
                if cpu_accounting_reason and cpu_accounting != "kernel"
                else {}
            ),
            # A lower bound on what ET_cpu is missing, so the disclosure is actionable
            # rather than merely alarming: added to ET_cpu it gives a usable estimate.
            **({"cpu_unattributed_s": cpu_unattributed_s} if cpu_unattributed_s else {}),
            # The evidence behind the memory flag above, and a scale for it: this much work
            # happened in processes the sampler never saw, so their memory is absent from
            # MP and MI. A CPU quantity reporting on a memory problem needs the prose
            # beside it, which is why both are emitted together.
            **({"cpu_unwitnessed_s": cpu_unwitnessed_s} if cpu_unwitnessed_s else {}),
            "confidence": _confidence(
                min_sample_count if min_sample_count is not None else len(run.samples),
                process_tree_unavailable_reason,
            ),
            "stdout_truncated": run.stdout_truncated,
            "stderr_truncated": run.stderr_truncated,
        },
        "environment": {
            "python_version": sys.version.split()[0],
            "platform": platform.platform(),
            "machine": platform.machine(),
            **(environment.as_dict() if environment else {}),
        },
    }
    if energy is not None:
        # Modeled energy is integrated from the run's utilization series, so when that
        # series covers only the wrapper shell there is no honest number to report — and
        # `confidence: "modeled"` beside a plausible wattage is exactly the kind of
        # block-local lie a machine consumer reads without ever seeing the top-level
        # `confidence`. Replaced with the same two-key "unavailable" shape `io` already
        # uses, so a consumer that skips the check gets a KeyError rather than a fiction.
        report["energy"] = (
            {"available": False, "reason": TREE_UNREADABLE_REASON}
            if process_tree_unavailable_reason
            else {"available": False, "reason": next(iter(unmeasured.values()))}
            if unmeasured
            else energy.as_dict()
        )
    # Present only when IO sampling was requested: the third resource class costs
    # tokens on every call, so callers who did not ask never pay for it.
    if io is not None:
        io_block = io.as_dict()
        # IO volume sits under the identical hole as MP and MI, and for the identical
        # reason: the counters are read at tick boundaries and vanish with the process, so
        # bytes moved by something that lived entirely between two ticks are never seen.
        # When the detector fires it is evidence about this block too, but `io` is not a
        # metric field and so cannot appear in `degraded_metrics`.
        #
        # Deliberately *not* `available: false`. These numbers exist and are real; they are
        # a floor. Marking them unavailable would discard a true reading and tell a caller
        # to stop asking, which is a worse error than the understatement it guards against.
        if cpu_unwitnessed_s and io.available:
            io_block["lower_bound_reason"] = SUBTICK_REASON
        report["io"] = io_block
    if metric_stats and repeat > 1:
        report["metrics_spread"] = {
            k: v.as_dict() for k, v in metric_stats.items() if k not in unmeasured
        }
    return report


def _confidence(sample_count: int, process_tree_unavailable_reason: str | None) -> str:
    """How much of the workload the numbers actually cover.

    - ``unsampled`` — the sampler never attached, so memory is zero
      (``analyzer.compute_metrics``'s fallback). A placeholder.
    - ``tree_unsampled`` — ticks were taken, but the host never let us read anything past
      the root, so the series describes the wrapper process alone. Samples exist and look
      ordinary, which is exactly why this needs its own name: without it a blinded run is
      indistinguishable from a genuinely single-process one.
    - ``measured`` — the whole tree was sampled.

    This describes the **sampled series**, and therefore MP, MI, ``process_count``, the
    energy curve and IO. It deliberately says nothing about ET_cpu, which may have come
    from the kernel and be perfectly sound on a run reported here as ``tree_unsampled``;
    ``cpu_accounting`` is where that question is answered, and ``degraded_metrics`` names
    the fields actually affected. Gating on ``== "measured"`` therefore remains safe but
    is stricter than it needs to be.
    """
    if sample_count <= 0:
        return "unsampled"
    if process_tree_unavailable_reason:
        return "tree_unsampled"
    return "measured"


def _summary(
    label: str,
    run: RunResult,
    metrics: Metrics,
    derived: Derived,
    is_baseline: bool,
    savings: dict[str, float | None],
    significance: dict[str, dict] | None = None,
    resolution_limited: bool = False,
    sample_count: int = 0,
    convergence: dict | None = None,
    metric_stats: dict[str, MetricStat] | None = None,
    repeat: int = 1,
    energy: Energy | None = None,
    process_count: int = 1,
    spawn_heavy: bool = False,
    io: IoMeasures | None = None,
    not_comparable_reason: str | None = None,
    stale_cpu_anchor: bool = False,
    process_tree_unavailable_reason: str | None = None,
    process_tree_denials: int = 0,
    cpu_from_kernel: bool = False,
    cpu_accounting_changed: bool = False,
    cpu_unattributed_s: float | None = None,
    cpu_unwitnessed_s: float | None = None,
    cpu_accounting_reason: str | None = None,
    anchor_omitted: dict[str, str] | None = None,
    unmeasured: dict[str, str] | None = None,
    failed_run: RunResult | None = None,
    runs_failed: int = 0,
) -> str:
    unmeasured = unmeasured or {}
    correctness = "passed" if run.passed else f"FAILED (exit {run.exit_code})"
    if run.passed and failed_run is not None:
        correctness = (
            f"FAILED in {runs_failed} of {repeat} runs (exit {failed_run.exit_code});"
            " figures are from the runs that passed"
        )
    # Measures-first: report the numbers + neutral resource measures, then let the
    # agent decide the binding resource. `suggested_focus` is a hint, not a verdict.
    figures = {
        "ET_cpu_s": f"ET_cpu={metrics.ET_cpu_s:.3f}s",
        "MP_bytes": f"MP={metrics.MP_gb:.3f} GB",
        "MI_byte_seconds": f"MI={metrics.MI_gb_seconds:.3f} GB·s",
    }
    head = f"[{label}] tests {correctness}; "
    if unmeasured:
        head += "".join(f"{text}, " for f, text in figures.items() if f not in unmeasured)
        names = [n for n, f in (("CPU", "ET_cpu_s"), ("memory", "MP_bytes")) if f in unmeasured]
        head += (
            f"wall time={metrics.ET_wall_s:.3f}s. No reading for {' or '.join(names)}: at least"
            " one run ended before it could be sampled, so nothing is claimed about it. Make"
            " the command do more work."
        )
    else:
        head += (
            f"{', '.join(figures.values())}. "
            f"Measures: parallelism={derived.parallelism:.3g}, "
            f"mem/core={derived.mem_per_core_gb:.2f} GB "
            f"(ρ≈{derived.reference_ratio_gb_per_vcpu:.1f} GB/vCPU; "
            f"agent decides focus, hint: {derived.suggested_focus})."
        )
    if "ET_cpu_s" not in unmeasured:
        head += _spread_note(metric_stats, repeat)
    head += _energy_note(energy)
    head += _io_note(io)
    head += _spawn_note(process_count, spawn_heavy)
    head += _stale_anchor_note(stale_cpu_anchor)
    head += _process_tree_note(
        process_tree_unavailable_reason, process_tree_denials, cpu_from_kernel
    )
    head += _accounting_change_note(cpu_accounting_changed)
    head += _unreaped_note(cpu_unattributed_s)
    head += _partial_anchor_note(anchor_omitted or {}, is_baseline)
    head += _unwitnessed_note(cpu_unwitnessed_s)
    head += _sampled_cpu_note(cpu_from_kernel, cpu_accounting_reason, process_count)
    res_note = (
        # The flag alone told the field reader what was wrong but not what to do;
        # the server already knows both remedies, so it says them (still a fact
        # about the measurement, not advice about the code).
        f" [resolution-limited: only {sample_count} samples — MP/MI unreliable;"
        " raise sample_hz or loop the workload several times per invocation]"
        if resolution_limited
        else ""
    )
    if is_baseline:
        return head + " Baseline snapshot captured." + res_note + _convergence_note(convergence)
    phrase = _savings_phrase(savings, significance)
    if not phrase:
        # Replaces the generic line rather than adding to it: "no savings" and "savings
        # deliberately withheld" call for different next moves from the agent.
        return (
            head
            + _no_savings_reason(not_comparable_reason)
            + res_note
            + _convergence_note(convergence)
        )
    return head + f" Savings vs. baseline: {phrase}." + _convergence_note(convergence) + res_note


def _no_savings_reason(not_comparable_reason: str | None) -> str:
    if not_comparable_reason == "run_failed":
        return (
            " Savings withheld: no measured repeat passed its own test gate, so the"
            " numbers above describe the failure rather than the workload — a compile"
            " error exits in milliseconds having allocated nothing, and comparing that"
            " against the baseline would report it as a spectacular improvement. Fix"
            " the tests first; the baseline is untouched and the next passing run"
            " compares normally."
        )
    if not_comparable_reason == "some_runs_failed":
        return (
            " Savings withheld: a version that fails some of the time isn't a safe"
            " improvement. Find out why it failed; the baseline is untouched."
        )
    if not_comparable_reason == "command_changed":
        return (
            " Savings withheld: this label's baseline was captured for a different"
            " command, so a comparison would not measure the same work — reset the"
            " baseline or use a new label."
        )
    if not_comparable_reason == "context_changed":
        return (
            " Savings withheld: this label's baseline was captured under different"
            " measurement conditions (the keys in baseline.context_changed), so a"
            " comparison would measure the setup change, not the code — re-measure"
            " under the anchor's conditions, or reset the baseline to adopt the new"
            " ones."
        )
    if not_comparable_reason == "process_tree_unreadable":
        return (
            " Savings withheld: the metrics above cover the wrapper process only, so"
            " comparing them against the baseline would report an improvement that"
            " never happened — fix the permission problem, then re-measure."
        )
    return " No baseline savings available."


def _process_tree_note(reason: str | None, denials: int, cpu_from_kernel: bool) -> str:
    """Say in prose that the numbers may not describe the workload at all.

    Structured keys are not enough here for the same reason ``_stale_anchor_note``
    exists: the line beside this one carries the metrics themselves, and under total
    blindness they are wrong by a factor, not by a percentage. This is stated as an
    environment problem explicitly — the agent's next move is to fix permissions, not
    to touch the code, and every other caveat in this report is about the code.

    How much of the report that costs depends on where CPU came from, and saying so
    precisely matters: "nothing here reflects a change in your code" would be a lie about
    a kernel-counted ET_cpu, and a lie in the direction that makes a usable measurement
    look worthless.
    """
    if reason and cpu_from_kernel:
        return (
            " PARTIALLY INVALID: this host would not let us read the workload's child"
            f" processes ({reason}), so MP, MI and process_count above describe the"
            " wrapper shell alone, and modeled energy and IO rest on the same series and"
            " are reported unavailable. ET_wall and ET_cpu stand: CPU time is counted by"
            " the kernel for the whole process tree, which does not depend on being able"
            " to read it — with the one caveat that the kernel counts only processes the"
            " workload waited for, and checking for ones it left running needs the same"
            " sampled series this host denied. So the CPU comparison stands and the memory"
            " savings are withheld — this is an environment problem (a sandbox or"
            " permission restriction), and fixing it is what gets the memory numbers back."
            " The baseline for this label holds ET_wall and ET_cpu only: an anchor is"
            " written once, so freezing this run's wrapper-only memory — far smaller than"
            " the truth — would make every later honest run's real memory read as a"
            " permanent fake regression. Omitting it leaves nothing to compare instead of"
            " something wrong to compare, and the CPU comparison — the one this host can"
            " actually support — keeps working."
        )
    if reason:
        return (
            " MEASUREMENT INVALID: this host never let us read the workload's child"
            f" processes ({reason}), so ET_cpu, MP and MI above describe only the"
            " wrapper shell and are far too small — nothing here reflects a change in"
            " your code. This is an environment problem (a sandbox or permission"
            " restriction on reading the process tree), and repeating the run cannot"
            " detect it: the error is a constant bias, not noise, so the numbers look"
            " unusually stable while being wrong. Modeled energy and IO rest on the same"
            " series and are reported unavailable."
        )
    if denials:
        return (
            f" Note: part of the process tree refused to be read on {denials} sample"
            " tick(s). ET_wall and ET_cpu are unaffected — CPU counters are cumulative"
            " and carried forward per PID, so a later readable tick recovers the total."
            " MP and MI are not: they measure what was resident at that instant, so an"
            " unread process is gone from the series with nothing to carry forward."
            " Their values are therefore understated and their savings are withheld"
            " rather than reported as an improvement that is really a permission"
            " problem. This run does not anchor a baseline: a refusal that some ticks"
            " survived is most likely transient, so the label is left unanchored for the"
            " next clean run to claim with all four metrics intact."
        )
    return ""


def _partial_anchor_note(omitted: dict[str, str], is_snapshot: bool) -> str:
    """Explain memory savings that are absent because the *reference* has no memory.

    The tree note covers the run that captured such an anchor. This covers every run
    afterwards, including the one that matters most: the same label measured later on a
    host that *can* see the tree, where nothing else in the report explains why MP and MI
    savings are missing from an otherwise perfectly healthy measurement. Without this the
    absence reads as a bug, and the obvious "fix" — assuming the tool is broken — is worse
    than the remedy, which is one call.
    """
    if not omitted or is_snapshot:
        return ""
    fields = ", ".join(sorted(omitted))
    reason = sorted(set(omitted.values()))[0]
    return (
        f" Note: the baseline for this label was captured without {fields}"
        f" ({reason}), so there is no reference to compare them against and their savings"
        " read null rather than zero. This is deliberate: the anchoring run could not"
        " measure them, and a partial anchor is never completed by a later run — blending"
        " two runs into one reference would date the memory half and the CPU half from"
        " different points in the optimization loop. Call reset_baseline for this label"
        " from a host that can read the process tree to anchor all four metrics."
    )


def _accounting_change_note(changed: bool) -> str:
    """Explain a withheld ET_cpu comparison that is nobody's fault but ours.

    Every other withheld comparison in this report is caused by the host or the code.
    This one is caused by the tool improving, so it says what to do about it — the agent
    would otherwise read a missing ET_cpu saving as a measurement failure and start
    looking for the problem in its own change.
    """
    if not changed:
        return ""
    return (
        " Note: this baseline was anchored when CPU time was measured by sampling the"
        " process tree; it is now counted by the kernel, which also counts processes too"
        " short-lived to be sampled. The two are different quantities — on a spawn-heavy"
        " workload the old figure can be several times too small — so the ET_cpu"
        " comparison is withheld rather than reported as a regression. ET_wall, MP and MI"
        " still compare. Reset this baseline to get the CPU comparison back."
    )


def _unreaped_note(unattributed_s: float | None) -> str:
    """Report the kernel's own blind spot, with the size of it.

    Kernel accounting covers processes that were *reaped*. A workload that leaves a server
    or worker running when its shell exits has that process re-parented away, and its CPU
    is lost — the one shape where the sampled series was the better source. Worth stating
    as a workload finding and not only a measurement caveat: a run that leaks a process is
    also leaving it on the developer's machine.
    """
    if not unattributed_s:
        return ""
    return (
        f" WARNING: about {unattributed_s:.3f} CPU-seconds were burned by a process that was"
        " still running when the run ended, so the kernel never attributed it and ET_cpu"
        " above is an undercount by roughly that much (parallelism with it). This means the"
        " workload left a process behind — a background server or worker it never waited"
        " for — which is worth fixing on its own account. The ET_cpu comparison is withheld"
        " until then; ET_wall, MP and MI are unaffected."
    )


def _unwitnessed_note(unwitnessed_s: float | None) -> str:
    """Say that MP and MI are understated, and why the CPU figure beside them is not.

    ET_cpu is the kernel's, so it already includes the processes this is about; MP and MI
    have no kernel source — a maximum and an integral cannot come from a total — and are
    built from a series that never saw them. Reporting the CPU shortfall is the only honest
    way to give the reader a scale for the memory one, since the missing memory is by
    definition unmeasured. The prose also has to say the comparison still stands, or an
    agent reads a flagged metric as a withheld one.
    """
    if not unwitnessed_s:
        return ""
    return (
        f" Note: about {unwitnessed_s:.3f} CPU-seconds ran in processes too short-lived for"
        " the sampler to catch between ticks. ET_cpu is unaffected — the kernel counted"
        " them — but MP and MI are built from that sampled series, so a process it never"
        " saw contributed no memory to them and both are understated (measured at 61% of"
        " the true peak on a workload of this shape). This follows from how the workload"
        " spawns rather than from the host, so it repeats across runs and largely cancels in"
        " the savings ratio, which is why the comparison is kept — but read the absolute"
        " GB·s as a floor, and expect the cancellation to weaken if a change alters how long"
        " those processes live. A higher `sample_hz` narrows the gap."
    )


def _sampled_cpu_note(cpu_from_kernel: bool, reason: str | None, process_count: int) -> str:
    """Warn that a sampled ET_cpu undercounts, but only where it actually bites.

    The undercount needs forked children to exist at all, so gating on the process count
    keeps this off the single-process Docker runs where it would be wallpaper — and a
    caveat every reader learns to skip is worse than none. Three is the same threshold, for
    the same reason, as ``_stale_anchor_note``: a plain command is the shell plus itself,
    and sequential children that can vanish need one more.
    """
    if cpu_from_kernel or process_count < 3:
        return ""
    why = f" ({reason})" if reason else ""
    return (
        f" Note: ET_cpu here was sampled rather than counted by the kernel{why}, and this"
        f" run created {process_count} processes. The sampler cannot see a process that"
        " starts and exits between two ticks, so on a forking workload this is a lower"
        " bound — measured at 17% of the true total on a spawn-heavy loop. MP and MI rest"
        " on the same series and lose the same processes; ET_wall is unaffected. Comparisons"
        " against a baseline captured the same way remain meaningful."
    )


def _savings_phrase(
    savings: dict[str, float | None],
    significance: dict[str, dict] | None,
) -> str:
    """Compact per-metric savings string (measures-first; no single 'primary').

    ``savings_X`` is positive when the metric *improved* (fell) vs. baseline; each
    entry is tagged ``(not significant)`` when it sits within the noise floor.
    """
    sig = significance or {}
    frags: list[str] = []
    for skey, plabel in _HEADLINE_SAVINGS:
        v = savings.get(skey)
        if v is None:
            continue
        tag = ""
        s = sig.get(skey, {}).get("significant")
        if sig.get(skey, {}).get("reason") == TOO_FEW_SAMPLES_REASON:
            tag = " (too few samples to trust)"
        elif s is False:
            tag = " (not significant)"
        frags.append(f"{plabel} {v * 100:+.1f}%{tag}")
    return ", ".join(frags)


def _convergence_note(convergence: dict | None) -> str:
    """Neutral, per-metric description of the last step vs. the previous run.

    Deliberately **not** a directive: we report, for each metric, whether it moved
    beyond the noise floor; which metric to watch and whether to continue, revert,
    or try another approach — and how many iterations to spend — is the agent's call.
    """
    if not convergence:
        return ""
    pm = convergence.get("per_metric") or {}
    if not pm:
        return ""
    improved: list[str] = []
    regressed: list[str] = []
    flat: list[str] = []
    for skey, label in _HEADLINE_SAVINGS:
        d = pm.get(skey)
        if not d or d.get("marginal_pct") is None:
            continue
        pct = d["marginal_pct"]
        if d.get("regressed_last_step"):
            regressed.append(f"{label} regressed {abs(pct):.1f}%")
        elif d.get("diminishing_returns"):
            flat.append(label)
        else:
            recovery = (
                " (includes recovery: the previous run was worse than baseline)"
                if d.get("includes_recovery")
                else ""
            )
            improved.append(f"{label} improved {pct:+.1f}%{recovery}")
    if not improved and not regressed and not flat:
        return ""
    if not improved and not regressed:
        return " Last step vs. previous: no significant change vs. previous (within noise floor)."
    parts = [*improved, *regressed]
    if flat:
        parts.append(f"{', '.join(flat)} no significant change")
    return " Last step vs. previous: " + "; ".join(parts) + "."


def _spawn_note(process_count: int, spawn_heavy: bool) -> str:
    """Neutral flag for spawn-heavy workloads (interpretation, not advice).

    Reports the observed fact (many processes spawned) and which metrics are less
    startup-dominated, without claiming the change did or didn't work — that read is
    the agent's. Motivated by a trial on a small Go CLI, where an 800-process
    ``add`` workload showed a flat wall time while MI moved.
    """
    if not spawn_heavy:
        return ""
    return (
        f" Spawn-heavy: ~{process_count} processes observed — wall time includes that"
        " many fixed startups (fork/exec + runtime init); ET_cpu / MI track the"
        " per-invocation work more directly."
    )


def _stale_anchor_note(stale_cpu_anchor: bool) -> str:
    """Warn that a comparison's *reference* may be the thing that is wrong.

    Says it in prose as well as in ``baseline.anchor_predates_cpu_fix`` because the
    savings line right beside it may show a large regression, and a reader acting on
    that number needs the caveat in the same breath, not in a key they may not read.
    """
    if not stale_cpu_anchor:
        return ""
    return (
        " Caveat: this label's baseline predates the 2026-07-29 CPU-accounting fix and"
        " under-counts ET_cpu for workloads that fork, so an apparent ET_cpu regression"
        " here may be the anchor rather than the code — re-anchor with reset_baseline."
    )


_SCOPE_WORDS = {"machine": "whole-machine", "package": "whole-package"}


def _energy_note(energy: Energy | None) -> str:
    """One-line energy/power, framed as consumption vs. provisioning — and *whose*.

    ``energy_wh`` is not the workload's consumption in either path, and the gap is not
    small: on an ordinary run here 88.9% of the modeled figure was idle draw the machine
    consumes whether or not the code runs, and a RAPL package total attributed at a 10%
    CPU share is off by 10x. The old wording named only the *source* (``modeled`` /
    ``measured, RAPL``) and said nothing about *scope*, so the headline number read as the
    workload's own — the one reading that is wrong in both paths.

    ``METRICS.md`` was already precise about this; the code was what disagreed. Kept to one
    added clause, because the structured ``energy`` block carries ``scope``, ``cpu_share``
    and ``energy_dynamic_kwh`` for anyone computing rather than reading.
    """
    if energy is None:
        return ""
    tag = "measured, RAPL" if energy.confidence == "measured" else "modeled"
    where = _SCOPE_WORDS.get(energy.scope, energy.scope)
    own_wh = energy.energy_dynamic_kwh * 1000.0
    share = f" ({own_wh / energy.energy_wh:.0%})" if energy.energy_wh > 0 else ""
    return (
        f" Energy≈{energy.energy_wh:.3g} Wh {where} over the run, of which "
        f"≈{own_wh:.3g} Wh{share} is the workload's own draw "
        f"(peak power≈{energy.peak_power_w:.0f} W to provision, "
        f"avg≈{energy.avg_power_w:.0f} W; {tag})."
    )


def _mb(n: float) -> str:
    return f"{n / (1024**2):.3g} MB"


def _io_note(io: IoMeasures | None) -> str:
    """One-line IO volume/rate/intensity, or an explicit "you asked and it is absent".

    Neutral like the other notes: it pairs with ``parallelism`` (a low occupancy
    next to a high per-CPU-second byte rate is the IO-bound shape) but draws no
    conclusion — and it says nothing about time *blocked* on IO, which we do not
    measure (see ``io.py``).
    """
    if io is None:
        return ""
    if not io.available:
        return f" IO: requested but unavailable ({io.reason})."
    if io.total_bytes == 0 and io.ops == 0:
        return " IO: none observed."
    intensity = f", {_mb(io.bytes_per_cpu_s)}/CPU-s" if io.bytes_per_cpu_s is not None else ""
    return (
        f" IO: {_mb(io.read_bytes)} read / {_mb(io.write_bytes)} written,"
        f" {io.ops} ops ({_mb(io.bytes_per_s)}/s, {io.ops_per_s:.3g} ops/s{intensity};"
        f" {io.scope}-level)."
    )


def _spread_note(
    metric_stats: dict[str, MetricStat] | None,
    repeat: int,
) -> str:
    """EffiBench-style ``mean ± stdev`` across N runs (representative: ET_cpu).

    Shows the variability behind the median that the headline uses, so a reader
    sees both the central value and how stable it was (cf. EffiBench Table 18).
    ET_cpu is used as the representative stability signal; full per-metric spread
    is exposed structurally in ``metrics_spread``.
    """
    field = "ET_cpu_s"
    if not metric_stats or repeat <= 1 or field not in (metric_stats or {}):
        return ""
    stat = metric_stats[field]
    label = _FIELD_LABELS.get(field, field)
    if field == "MP_bytes":
        mean_s, sd_s, unit = stat.mean / _GiB, stat.stdev / _GiB, " GB"
    elif field == "MI_byte_seconds":
        mean_s, sd_s, unit = stat.mean / _GiB, stat.stdev / _GiB, " GB·s"
    else:  # seconds
        mean_s, sd_s, unit = stat.mean, stat.stdev, "s"
    return f" [{stat.n} runs: {label}={mean_s:.3f}±{sd_s:.3f}{unit} (cv {stat.cv * 100:.1f}%)]"
