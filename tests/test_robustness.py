"""Tests for measurement robustness: repeat-run aggregation, noise-floor
significance, and the resolution-limited warning."""

from __future__ import annotations

from code_performance.core.analyzer import (
    DEFAULT_REPEAT,
    Metrics,
    aggregate_runs,
    compute_derived,
)
from code_performance.core.baseline import BaselineSnapshot
from code_performance.core.reporter import assess_significance, build_report
from code_performance.core.types import RunResult, Sample


def test_default_repeat_matches_effibench_five_runs():
    # EffiBench (Table 18) reports mean±stdev over 5 runs; we default to the same.
    assert DEFAULT_REPEAT == 5


def _metrics(et: float, mp: int) -> Metrics:
    return Metrics(ET_wall_s=et, ET_cpu_s=et, MP_bytes=mp, MI_byte_seconds=et * mp)


def test_aggregate_runs_uses_median_and_reports_cv():
    runs = [_metrics(1.0, 100), _metrics(2.0, 200), _metrics(3.0, 300)]
    rep, stats = aggregate_runs(runs)
    # median, not mean (robust to the outlier-free symmetric case both equal 2)
    assert rep.ET_wall_s == 2.0
    assert rep.MP_bytes == 200
    # sample stdev of [1,2,3] is 1.0; cv = 1.0 / median(2.0) = 0.5
    assert abs(stats["ET_wall_s"].cv - 0.5) < 1e-9
    assert stats["ET_wall_s"].n == 3
    assert stats["ET_wall_s"].minimum == 1.0
    assert stats["ET_wall_s"].maximum == 3.0


def test_aggregate_single_run_has_zero_spread():
    rep, stats = aggregate_runs([_metrics(2.0, 200)])
    assert rep.ET_wall_s == 2.0
    assert stats["ET_cpu_s"].cv == 0.0
    assert stats["ET_cpu_s"].stdev == 0.0


def test_aggregate_median_ignores_outlier():
    # one slow run should not move the median
    runs = [_metrics(1.0, 100), _metrics(1.0, 100), _metrics(50.0, 100)]
    rep, _ = aggregate_runs(runs)
    assert rep.ET_wall_s == 1.0


def test_significance_against_default_floor():
    savings = {"savings_ET_cpu": 0.30, "savings_MP": 0.02, "savings_MI": None}
    out = assess_significance(savings, None, None, noise_floor=0.05)
    assert out["savings_ET_cpu"]["significant"] is True  # 30% > 5%
    assert out["savings_MP"]["significant"] is False  # 2% < 5%
    assert out["savings_MI"]["significant"] is None  # unknown saving
    assert out["savings_ET_cpu"]["noise_floor"] == 0.05


def test_measured_variance_raises_the_floor():
    # A noisy current run (cv 0.20) should swamp a 10% saving.
    _, stats = aggregate_runs([_metrics(1.0, 100), _metrics(1.5, 100)])  # cv ~0.4 on ET
    savings = {"savings_ET_cpu": 0.10}
    out = assess_significance(savings, stats, None, noise_floor=0.05)
    assert out["savings_ET_cpu"]["noise_floor"] > 0.05
    assert out["savings_ET_cpu"]["significant"] is False


def test_baseline_spread_contributes_to_floor():
    savings = {"savings_ET_cpu": 0.08}
    baseline_spread = {"ET_cpu_s": 0.10}
    out = assess_significance(savings, None, baseline_spread, noise_floor=0.05)
    # combined floor = sqrt(0 + 0.10^2) = 0.10 > 0.08 -> not significant
    assert out["savings_ET_cpu"]["significant"] is False


def _run(samples: list[Sample], duration: float) -> RunResult:
    return RunResult(exit_code=0, duration_wall_s=duration, samples=samples)


def test_report_flags_resolution_limited_and_includes_spread():
    samples = [
        Sample(t=0.0, rss_bytes=100 * 1024 * 1024, cpu_user_s=0.0, cpu_system_s=0.0),
        Sample(t=0.01, rss_bytes=100 * 1024 * 1024, cpu_user_s=0.01, cpu_system_s=0.0),
    ]
    runs_metrics = [_metrics(0.01, 100 * 1024 * 1024), _metrics(0.012, 100 * 1024 * 1024)]
    rep, stats = aggregate_runs(runs_metrics)
    derived = compute_derived(rep)
    report = build_report(
        label="t",
        command="cmd",
        run=_run(samples, 0.01),
        metrics=rep,
        derived=derived,
        baseline=BaselineSnapshot(captured_at="x", metrics={}, notes=""),
        is_baseline_snapshot=True,
        sample_hz=100.0,
        metric_stats=stats,
        repeat=2,
        resolution_limited=True,
        min_sample_count=2,
    )
    assert report["measurement"]["resolution_limited"] is True
    assert report["measurement"]["repeat"] == 2
    assert report["measurement"]["min_sample_count"] == 2
    assert report["measurement"]["central_estimate"] == "median"
    assert "metrics_spread" in report
    assert "resolution-limited" in report["headline"]["summary"]


def test_summary_reports_mean_stdev_for_repeated_runs():
    # A CPU-bound workload measured over 3 runs should surface mean±stdev for the
    # representative metric (ET_cpu, EffiBench Table 18 style), with run count and cv.
    runs = [
        _metrics(1.0, 10 * 1024 * 1024),
        _metrics(1.2, 10 * 1024 * 1024),
        _metrics(1.4, 10 * 1024 * 1024),
    ]
    rep, stats = aggregate_runs(runs)
    derived = compute_derived(rep)
    report = build_report(
        label="t",
        command="cmd",
        run=_run([], 1.2),
        metrics=rep,
        derived=derived,
        baseline=BaselineSnapshot(captured_at="x", metrics={}, notes=""),
        is_baseline_snapshot=True,
        sample_hz=100.0,
        metric_stats=stats,
        repeat=3,
    )
    summary = report["headline"]["summary"]
    assert "3 runs:" in summary
    assert "±" in summary
    assert "cv" in summary
    # mean±stdev is exposed structurally too
    assert report["metrics_spread"]["ET_cpu_s"]["mean"] > 0
    assert report["metrics_spread"]["ET_cpu_s"]["stdev"] > 0


def test_single_run_has_no_spread_note():
    rep = _metrics(1.0, 10 * 1024 * 1024)
    derived = compute_derived(rep)
    report = build_report(
        label="t",
        command="cmd",
        run=_run([], 1.0),
        metrics=rep,
        derived=derived,
        baseline=BaselineSnapshot(captured_at="x", metrics={}, notes=""),
        is_baseline_snapshot=True,
        sample_hz=100.0,
        repeat=1,
    )
    assert "runs:" not in report["headline"]["summary"]


def test_report_records_language_and_warmup():
    rep = _metrics(1.0, 10 * 1024 * 1024)
    derived = compute_derived(rep)
    report = build_report(
        label="t",
        command="go test ./...",
        run=_run([], 1.0),
        metrics=rep,
        derived=derived,
        baseline=BaselineSnapshot(captured_at="x", metrics={}, notes=""),
        is_baseline_snapshot=True,
        sample_hz=100.0,
        language="go",
        warmup_runs=1,
    )
    assert report["measurement"]["language"] == "go"
    assert report["measurement"]["warmup_runs"] == 1


def test_report_marks_insignificant_savings_in_summary():
    rep = _metrics(1.0, 100 * 1024 * 1024)
    derived = compute_derived(rep)
    baseline = BaselineSnapshot(
        captured_at="x",
        metrics=_metrics(1.02, 100 * 1024 * 1024).as_dict(),  # ~2% slower baseline
        notes="",
    )
    report = build_report(
        label="t",
        command="cmd",
        run=_run([], 1.0),
        metrics=rep,
        derived=derived,
        baseline=baseline,
        is_baseline_snapshot=False,
        sample_hz=100.0,
        noise_floor=0.05,
    )
    assert report["savings_significance"]["savings_ET_cpu"]["significant"] is False
    assert "not significant" in report["headline"]["summary"]
