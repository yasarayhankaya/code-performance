"""Tests for the metric math and resource-shape measures (METRICS.md §§1-3, §8).

The ``suggested_focus`` field is an optional, non-authoritative hint (a measure,
not a verdict) — the agent decides the binding resource. These tests pin the
hint's mapping from ``mem_per_core`` vs. the reference ratio ρ.
"""

from __future__ import annotations

from code_performance.core.analyzer import (
    DEFAULT_RHO_GB_PER_VCPU,
    compute_derived,
    compute_metrics,
)
from code_performance.core.types import RunResult, Sample

GiB = 1024**3


def _make_run(samples: list[Sample], duration: float, exit_code: int = 0) -> RunResult:
    return RunResult(exit_code=exit_code, duration_wall_s=duration, samples=samples)


def test_metrics_zero_samples_fallback():
    metrics = compute_metrics(_make_run([], duration=0.5))
    assert metrics.ET_wall_s == 0.5
    assert metrics.ET_cpu_s == 0.5  # falls back to wall time
    assert metrics.MP_bytes == 0
    assert metrics.MI_byte_seconds == 0.0


def test_metrics_basic_integration():
    # 100 MiB held for 1s, then 200 MiB held for 1s -> trapezoid area = 150 MiB·s
    rss_lo = 100 * 1024 * 1024
    rss_hi = 200 * 1024 * 1024
    samples = [
        Sample(t=0.0, rss_bytes=rss_lo, cpu_user_s=0.0, cpu_system_s=0.0),
        Sample(t=1.0, rss_bytes=rss_lo, cpu_user_s=0.5, cpu_system_s=0.1),
        Sample(t=2.0, rss_bytes=rss_hi, cpu_user_s=1.0, cpu_system_s=0.2),
    ]
    m = compute_metrics(_make_run(samples, duration=2.0))
    assert m.ET_wall_s == 2.0
    assert m.ET_cpu_s == 1.2  # cumulative CPU from first to last
    assert m.MP_bytes == rss_hi
    # trapezoid: 0.5*(lo+lo)*1 + 0.5*(lo+hi)*1 = lo + 1.5*lo*... let's just check shape
    expected = 0.5 * (rss_lo + rss_lo) * 1.0 + 0.5 * (rss_lo + rss_hi) * 1.0
    assert m.MI_byte_seconds == expected


def test_focus_hint_memory():
    # ~8 GB held for 1s, single-threaded -> mem/core = 8 GB, ρ = 4 GB -> "memory"
    big = 8 * GiB
    samples = [
        Sample(t=0.0, rss_bytes=big, cpu_user_s=0.0, cpu_system_s=0.0),
        Sample(t=1.0, rss_bytes=big, cpu_user_s=0.5, cpu_system_s=0.5),
    ]
    m = compute_metrics(_make_run(samples, duration=1.0))
    d = compute_derived(m)
    assert d.suggested_focus == "memory"
    assert d.mem_per_core_gb == 8.0
    assert d.reference_ratio_gb_per_vcpu == DEFAULT_RHO_GB_PER_VCPU


def test_focus_hint_cpu():
    # Small memory, single-threaded, finishes fast -> "cpu"
    small = 100 * 1024 * 1024  # ~0.1 GB
    samples = [
        Sample(t=0.0, rss_bytes=small, cpu_user_s=0.0, cpu_system_s=0.0),
        Sample(t=1.0, rss_bytes=small, cpu_user_s=0.5, cpu_system_s=0.5),
    ]
    m = compute_metrics(_make_run(samples, duration=1.0))
    d = compute_derived(m)
    assert d.suggested_focus == "cpu"
    assert d.mem_per_core_gb < DEFAULT_RHO_GB_PER_VCPU


def test_focus_hint_balanced():
    # mem/core ≈ ρ exactly -> "balanced"
    mem = int(DEFAULT_RHO_GB_PER_VCPU * GiB)
    samples = [
        Sample(t=0.0, rss_bytes=mem, cpu_user_s=0.0, cpu_system_s=0.0),
        Sample(t=1.0, rss_bytes=mem, cpu_user_s=0.5, cpu_system_s=0.5),
    ]
    m = compute_metrics(_make_run(samples, duration=1.0))
    d = compute_derived(m)
    assert d.suggested_focus == "balanced"


def test_parallelism_lifts_focus_hint_threshold():
    # 8 GB, but workload used 4 cores (ET_cpu / ET_wall == 4) -> mem/core = 2 GB -> "cpu"
    big = 8 * GiB
    samples = [
        Sample(t=0.0, rss_bytes=big, cpu_user_s=0.0, cpu_system_s=0.0),
        Sample(t=1.0, rss_bytes=big, cpu_user_s=3.5, cpu_system_s=0.5),
    ]
    m = compute_metrics(_make_run(samples, duration=1.0))
    d = compute_derived(m)
    assert d.parallelism == 4.0
    assert d.mem_per_core_gb == 2.0
    assert d.suggested_focus == "cpu"


def test_parallelism_reports_sub_single_core_occupancy():
    """An IO-bound/mostly-idle run reports its true occupancy, not a floored 1.0.

    The one-core floor is a guard on the ``mem_per_core`` divisor only (otherwise a
    run at 1% of a core would be credited 100x its peak RSS per core and look
    memory-bound). It must not reach the emitted ``parallelism``, which is the
    occupancy signal.
    """
    mem = 2 * GiB
    # 10 s of wall time, 0.1 s of CPU -> 1% of one core.
    samples = [
        Sample(t=0.0, rss_bytes=mem, cpu_user_s=0.0, cpu_system_s=0.0),
        Sample(t=10.0, rss_bytes=mem, cpu_user_s=0.08, cpu_system_s=0.02),
    ]
    m = compute_metrics(_make_run(samples, duration=10.0))
    d = compute_derived(m)

    assert d.parallelism < 1.0
    assert d.parallelism == m.ET_cpu_s / m.ET_wall_s == 0.01
    # Unchanged by the fix: the divisor is still clamped at one core, so mem/core is
    # MP itself (not 100x MP), and the hint it feeds is unaffected.
    assert d.mem_per_core_gb == 2.0
    assert d.suggested_focus == "cpu"
    assert d.suggested_focus_margin == 2.0 / DEFAULT_RHO_GB_PER_VCPU - 1.0
