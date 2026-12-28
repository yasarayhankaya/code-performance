"""Metric math: ET, MP, MI, and resource-shape measures.

Definitions follow ``docs/METRICS.md`` exactly:

- ET_wall = total wall duration (s)
- ET_cpu  = cumulative CPU-seconds across the process tree
- MP      = max_t M(t)                              # peak RSS, bytes
- MI      = ∫_0^T M(t) dt                            # byte·s -> reported as GB·s
- Resource-shape measures (METRICS.md §8):
        parallelism  = ET_cpu / ET_wall             # avg cores used (USE-style util),
                                                    # reported raw: <1 means the run
                                                    # occupied less than one core
        mem_per_core = MP / max(parallelism, 1)     # memory-capacity balance; the floor
                                                    # applies to this divisor only

We surface these **measures** and let the agent decide the binding resource
(memory-heaviness may be intentional). We do **not** assert a bottleneck verdict:
``suggested_focus`` is only an optional hint from ``mem_per_core`` vs a reference
ratio ρ — a measure, not a verdict. See the bottleneck literature (roofline
``williams2009roofline``, top-down ``yasin2014topdown``, USE ``gregg2013usemethod``).
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from itertools import islice
from typing import Literal

from .types import RunResult

# Optional, non-authoritative focus hint (a measure, not a verdict). The agent
# decides the binding resource; "balanced"/"unknown" mean "no hint".
FocusHint = Literal["cpu", "memory", "balanced", "unknown"]

SUGGESTED_FOCUS_BASIS = (
    "hint from mem_per_core vs reference_ratio ρ — a measure, not a verdict, and a "
    "point-in-time sample at the tested load: the binding resource can change with "
    "load (see scaling mode). The agent decides the binding resource "
    "(memory-heaviness may be intentional)"
)

DEFAULT_RHO_GB_PER_VCPU = 4.0  # balanced cloud instance default
DEFAULT_BALANCED_BAND = 0.15  # ±15% of ρ treated as "balanced"

# At/above this many distinct processes, the workload is labeled **spawn-heavy**:
# wall time then includes that many repeated fixed per-process startups (fork/exec +
# runtime init), which can mask an algorithmic change. Ordinary test runs spawn well
# under this (a few workers + the runner); a per-item process loop blows past it.
# A neutral interpretation label, not advice — see METRICS.md §1.
SPAWN_HEAVY_MIN_PROCESSES = 50


def is_spawn_heavy(process_count: int) -> bool:
    """Whether the run spawned enough distinct processes to be startup-dominated."""
    return process_count >= SPAWN_HEAVY_MIN_PROCESSES


GiB = 1024**3

# Default number of repeated runs per measurement. Matches EffiBench's
# methodology (Table 18: mean±stdev over 5 executions; `huang2024effibench`).
# On dedicated hardware their stdev ≈ 0; we repeat to recover that stability on
# noisy/shared hardware. Overridable per call via `measure(repeat=...)`.
DEFAULT_REPEAT = 5

# Fields aggregated across repeated runs (the four absolute metrics).
_AGG_FIELDS = ("ET_wall_s", "ET_cpu_s", "MP_bytes", "MI_byte_seconds")


# A run ended before the sampler could read it, or the sampler never attached.
NO_SAMPLES_REASON = "no_samples"


@dataclass(frozen=True)
class Metrics:
    """Single-run absolute metrics (§§1-3 of METRICS.md)."""

    ET_wall_s: float
    ET_cpu_s: float
    MP_bytes: int
    MI_byte_seconds: float

    @property
    def MP_gb(self) -> float:
        return self.MP_bytes / GiB

    @property
    def MI_gb_seconds(self) -> float:
        return self.MI_byte_seconds / GiB

    def as_dict(self) -> dict:
        return {
            "ET_wall_s": self.ET_wall_s,
            "ET_cpu_s": self.ET_cpu_s,
            "MP_bytes": self.MP_bytes,
            "MP_gb": self.MP_gb,
            "MI_byte_seconds": self.MI_byte_seconds,
            "MI_gb_seconds": self.MI_gb_seconds,
        }


@dataclass(frozen=True)
class MetricStat:
    """Spread of one metric across repeated runs (measurement robustness).

    ``cv`` (coefficient of variation = stdev/median) is the unitless relative
    spread used as the per-metric noise floor: a reported saving smaller than the
    combined cv of baseline and current runs is indistinguishable from jitter.
    """

    median: float
    minimum: float
    maximum: float
    mean: float
    stdev: float
    cv: float
    n: int

    def as_dict(self) -> dict:
        return {
            "median": self.median,
            "min": self.minimum,
            "max": self.maximum,
            "mean": self.mean,
            "stdev": self.stdev,
            "cv": self.cv,
            "n": self.n,
        }


def aggregate_runs(runs: list[Metrics]) -> tuple[Metrics, dict[str, MetricStat]]:
    """Reduce N per-run ``Metrics`` to a median representative + per-metric spread.

    Methodology follows EffiBench (5 runs; `huang2024effibench` Table 18), which
    reports **mean ± stdev**. We report the same ``mean`` and ``stdev`` in the
    spread block, but use the **median** as the representative point estimate used
    for savings comparison: on noisy/shared hardware a single slow/fast outlier
    run would skew a mean, whereas the median resists it. Both live in
    ``MetricStat`` so consumers can use either.
    """
    if not runs:
        raise ValueError("aggregate_runs requires at least one run")

    stats: dict[str, MetricStat] = {}
    medians: dict[str, float] = {}
    for fieldname in _AGG_FIELDS:
        vals = [float(getattr(m, fieldname)) for m in runs]
        med = statistics.median(vals)
        sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
        stats[fieldname] = MetricStat(
            median=med,
            minimum=min(vals),
            maximum=max(vals),
            mean=statistics.fmean(vals),
            stdev=sd,
            cv=(sd / med) if med > 0 else 0.0,
            n=len(vals),
        )
        medians[fieldname] = med

    representative = Metrics(
        ET_wall_s=medians["ET_wall_s"],
        ET_cpu_s=medians["ET_cpu_s"],
        MP_bytes=int(round(medians["MP_bytes"])),
        MI_byte_seconds=medians["MI_byte_seconds"],
    )
    return representative, stats


@dataclass(frozen=True)
class Derived:
    """Resource-shape measures over the absolute metrics (§§7-8).

    These are **measures**, not a verdict. ``suggested_focus`` is an optional,
    non-authoritative hint; the agent decides the binding resource.
    """

    parallelism: float  # raw ET_cpu/ET_wall; < 1.0 means sub-single-core occupancy
    mem_per_core_gb: float
    suggested_focus: FocusHint
    suggested_focus_margin: float  # signed mem_per_core/ρ − 1 (direction of the hint)
    reference_ratio_gb_per_vcpu: float

    def as_dict(self) -> dict:
        return {
            "parallelism": self.parallelism,
            "mem_per_core_gb": self.mem_per_core_gb,
            "suggested_focus": self.suggested_focus,
            "suggested_focus_margin": self.suggested_focus_margin,
            "suggested_focus_basis": SUGGESTED_FOCUS_BASIS,
            "reference_ratio_gb_per_vcpu": self.reference_ratio_gb_per_vcpu,
        }


def compute_metrics(result: RunResult) -> Metrics:
    """Compute single-run ET, MP, MI from a RunResult.

    ET_cpu comes from the kernel when the run could supply it (``cpu_kernel_s``) and from
    the sampled series otherwise. This is not a refinement of the same number: sampling a
    process tree cannot observe a process that begins and ends between two ticks, so on a
    spawn-heavy workload the sampled figure is not noisier but systematically smaller —
    16% of truth in one measured case. MP and MI stay sampled whatever happens, because
    they are shapes over time and the kernel reports only totals.
    """
    ET_wall = max(result.duration_wall_s, 0.0)
    samples = result.samples

    if not samples:
        # Nothing was sampled: the process finished before the sampler attached, or
        # attaching failed (e.g. a Docker container we never got a host PID for). Memory
        # reads zero — a placeholder, not a measurement, which is why the report flags
        # `confidence: unsampled` and refuses to anchor: a zero-memory baseline would be
        # unbeatable. ET_cpu, though, no longer has to be faked from wall time when the
        # kernel counted the run for us; a workload too short to sample is exactly the
        # shape kernel accounting handles best.
        return Metrics(
            ET_wall_s=ET_wall,
            ET_cpu_s=result.cpu_kernel_s if result.cpu_kernel_s is not None else ET_wall,
            MP_bytes=0,
            MI_byte_seconds=0.0,
        )

    if result.cpu_kernel_s is not None:
        ET_cpu = result.cpu_kernel_s
    else:
        # The first sample already carries the wrapper shell's startup CPU, so the
        # sampled figure is a delta rather than the last reading. Kernel accounting needs
        # no such correction: rusage covers the child's whole lifetime, fork included.
        ET_cpu = max(samples[-1].cpu_total_s - samples[0].cpu_total_s, 0.0)

    # Single fused pass for peak memory (MP) and the memory integral (MI,
    # trapezoidal) — avoids a second traversal and a `samples[1:]` slice copy.
    first = samples[0]
    MP = first.rss_bytes
    MI = 0.0
    prev_t = first.t
    prev_rss = first.rss_bytes
    for s in islice(samples, 1, None):
        rss = s.rss_bytes
        if rss > MP:
            MP = rss
        t = s.t
        dt = t - prev_t
        if dt > 0:
            MI += 0.5 * (prev_rss + rss) * dt
        prev_t = t
        prev_rss = rss

    return Metrics(
        ET_wall_s=ET_wall,
        ET_cpu_s=ET_cpu,
        MP_bytes=MP,
        MI_byte_seconds=MI,
    )


def unmeasured_fields(runs: list[RunResult]) -> dict[str, str]:
    """The metrics at least one of ``runs`` has no reading for, each with ``no_samples``.

    ``compute_metrics`` fills such gaps with placeholders: wall time for CPU, zero for memory.
    They keep the arithmetic going and must never be reported or compared. Strict across
    repeats, because a median over readings and placeholders is neither. Sampled CPU is a
    difference, so it takes two samples; CPU counted by the kernel takes none.
    """
    out: dict[str, str] = {}
    if any(r.cpu_kernel_s is None and len(r.samples) < 2 for r in runs):
        out["ET_cpu_s"] = NO_SAMPLES_REASON
    if any(not r.samples for r in runs):
        out.update(MP_bytes=NO_SAMPLES_REASON, MI_byte_seconds=NO_SAMPLES_REASON)
    return out


def compute_derived(
    metrics: Metrics,
    rho_gb_per_vcpu: float = DEFAULT_RHO_GB_PER_VCPU,
    balanced_band: float = DEFAULT_BALANCED_BAND,
) -> Derived:
    """Compute resource-shape measures from the metrics alone.

    Returns neutral measures (``parallelism``, ``mem_per_core_gb``) plus an
    optional ``suggested_focus`` hint. The hint is *not* a verdict — the agent
    decides the binding resource.
    """
    if metrics.ET_wall_s <= 0 or metrics.MP_bytes == 0:
        return Derived(
            parallelism=1.0,
            mem_per_core_gb=0.0,
            suggested_focus="unknown",
            suggested_focus_margin=0.0,
            reference_ratio_gb_per_vcpu=rho_gb_per_vcpu,
        )

    parallelism = metrics.ET_cpu_s / metrics.ET_wall_s if metrics.ET_wall_s > 0 else 1.0
    # The clamp belongs to the mem/core divisor only: an IO-bound run at parallelism
    # 0.01 would otherwise be credited 100x MP per core and look memory-bound. The
    # emitted `parallelism` stays raw — occupancy below one core is real signal.
    mem_per_core_gb = metrics.MP_gb / max(parallelism, 1.0)

    ratio = mem_per_core_gb / rho_gb_per_vcpu if rho_gb_per_vcpu > 0 else 0.0
    if abs(ratio - 1.0) <= balanced_band:
        suggested_focus: FocusHint = "balanced"
    elif ratio > 1.0:
        suggested_focus = "memory"
    else:
        suggested_focus = "cpu"

    return Derived(
        parallelism=parallelism,
        mem_per_core_gb=mem_per_core_gb,
        suggested_focus=suggested_focus,
        suggested_focus_margin=ratio - 1.0,
        reference_ratio_gb_per_vcpu=rho_gb_per_vcpu,
    )
