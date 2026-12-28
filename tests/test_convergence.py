"""Tests for the iterate-to-convergence loop: marginal-vs-previous savings,
the diminishing-returns stop signal, regression detection, and the run-history store."""

from __future__ import annotations

from pathlib import Path

from code_performance.core.analyzer import Metrics, aggregate_runs, compute_derived
from code_performance.core.baseline import RunHistoryStore
from code_performance.core.reporter import build_report, compute_convergence
from code_performance.core.types import RunResult


def _metrics(et: float, mp: int = 100 * 1024 * 1024) -> Metrics:
    return Metrics(ET_wall_s=et, ET_cpu_s=et, MP_bytes=mp, MI_byte_seconds=et * mp)


# --- RunHistoryStore -----------------------------------------------------------


def test_history_record_get_and_iteration_increment(tmp_path: Path):
    store = RunHistoryStore(root=tmp_path)
    assert store.get("alpha") is None
    rec = store.record("alpha", _metrics(2.0).as_dict(), {"ET_cpu_s": 0.0}, iterations=1)
    assert rec.iterations == 1
    got = store.get("alpha")
    assert got is not None
    assert got.metrics["ET_cpu_s"] == 2.0
    # a later run overwrites and we bump the counter ourselves
    store.record("alpha", _metrics(1.0).as_dict(), {}, iterations=2)
    assert store.get("alpha").iterations == 2
    assert store.get("alpha").metrics["ET_cpu_s"] == 1.0


def test_history_reset(tmp_path: Path):
    store = RunHistoryStore(root=tmp_path)
    store.record("alpha", _metrics(2.0).as_dict(), {}, iterations=1)
    assert store.reset("alpha") is True
    assert store.get("alpha") is None
    assert store.reset("alpha") is False


# --- compute_convergence -------------------------------------------------------


def test_no_previous_run_has_null_signal():
    conv = compute_convergence(_metrics(1.0), None, None, None, noise_floor=0.05, iterations=1)
    assert conv["iterations"] == 1
    # No previous run -> no per-metric signal and no marginal savings.
    assert conv["per_metric"] == {}
    assert conv["marginal_savings"] == {}


def test_significant_improvement_keeps_going():
    # current 1.0 vs previous 2.0 -> 50% better, well above floor
    conv = compute_convergence(
        _metrics(1.0),
        _metrics(2.0).as_dict(),
        None,
        None,
        noise_floor=0.05,
        iterations=2,
    )
    et = conv["per_metric"]["savings_ET_cpu"]
    assert abs(et["marginal_pct"] - 50.0) < 1e-6
    assert et["diminishing_returns"] is False
    assert et["regressed_last_step"] is False


def test_plateau_trips_diminishing_returns():
    # current 0.99 vs previous 1.0 -> 1% better, within 5% floor -> plateau
    conv = compute_convergence(
        _metrics(0.99),
        _metrics(1.0).as_dict(),
        None,
        None,
        noise_floor=0.05,
        iterations=3,
    )
    et = conv["per_metric"]["savings_ET_cpu"]
    assert et["diminishing_returns"] is True
    assert et["regressed_last_step"] is False


def test_regression_is_flagged():
    # current 1.3 vs previous 1.0 -> 30% worse -> regression
    conv = compute_convergence(
        _metrics(1.3),
        _metrics(1.0).as_dict(),
        None,
        None,
        noise_floor=0.05,
        iterations=4,
    )
    et = conv["per_metric"]["savings_ET_cpu"]
    assert et["marginal_pct"] < 0
    assert et["diminishing_returns"] is True
    assert et["regressed_last_step"] is True


# --- build_report integration --------------------------------------------------


def _run(duration: float) -> RunResult:
    return RunResult(exit_code=0, duration_wall_s=duration, samples=[])


def test_report_exposes_convergence_and_keep_going_summary():
    rep, stats = aggregate_runs([_metrics(1.0)])
    derived = compute_derived(rep)
    report = build_report(
        label="t",
        command="cmd",
        run=_run(1.0),
        metrics=rep,
        derived=derived,
        baseline=None,
        is_baseline_snapshot=True,
        sample_hz=100.0,
        metric_stats=stats,
        previous_metrics=_metrics(2.0).as_dict(),  # improved a lot vs previous
        iterations=2,
    )
    assert report["convergence"]["per_metric"]["savings_ET_cpu"]["diminishing_returns"] is False
    summary = report["headline"]["summary"]
    assert "improved" in summary and "vs. previous" in summary
    # neutral, non-directive: no "keep going" / "stop" / "revert" language
    for directive in ("keep going", "safe to stop", "consider reverting"):
        assert directive not in summary


def test_report_summary_flags_diminishing_returns():
    rep, stats = aggregate_runs([_metrics(0.99)])
    derived = compute_derived(rep)
    report = build_report(
        label="t",
        command="cmd",
        run=_run(0.99),
        metrics=rep,
        derived=derived,
        baseline=None,
        is_baseline_snapshot=True,
        sample_hz=100.0,
        metric_stats=stats,
        previous_metrics=_metrics(1.0).as_dict(),  # only 1% better -> plateau
        iterations=5,
    )
    assert report["convergence"]["per_metric"]["savings_ET_cpu"]["diminishing_returns"] is True
    summary = report["headline"]["summary"]
    assert "no significant change vs. previous" in summary
    for directive in ("keep going", "safe to stop", "consider reverting"):
        assert directive not in summary


# --- recovery disclosure after a revert ---------------------------------------


def _report_after(baseline_et: float, previous_et: float, current_et: float) -> dict:
    """A report for current vs. an anchored baseline and a recorded previous run."""
    from code_performance.core.baseline import BaselineSnapshot

    baseline = BaselineSnapshot(
        captured_at="2026-07-30T00:00:00+00:00",
        metrics=_metrics(baseline_et).as_dict(),
    )
    rep, stats = aggregate_runs([_metrics(current_et)])
    return build_report(
        label="t",
        command="cmd",
        run=_run(current_et),
        metrics=rep,
        derived=compute_derived(rep),
        baseline=baseline,
        is_baseline_snapshot=False,
        sample_hz=100.0,
        metric_stats=stats,
        previous_metrics=_metrics(previous_et).as_dict(),
        iterations=3,
    )


def test_marginal_improvement_after_a_revert_discloses_recovery():
    """The field report's one wrong-conclusion moment: revert a regression, and the
    next (no-op) edit gets credited with the climb back as a marginal "improvement".
    The comparison is honest — the run did improve on its predecessor — so it is not
    withheld; the disclosure names what the gain includes.
    """
    report = _report_after(baseline_et=1.0, previous_et=2.0, current_et=1.0)

    entry = report["convergence"]["per_metric"]["savings_ET_cpu"]
    assert entry["significant"] is True
    assert entry["includes_recovery"] is True
    assert "includes recovery" in report["headline"]["summary"]


def test_a_genuine_improvement_is_not_accused_of_recovery():
    """Previous run was fine (at or better than baseline): the marginal gain is the
    last edit's own, and the key must be absent — not False —."""
    report = _report_after(baseline_et=2.0, previous_et=1.5, current_et=1.0)

    entry = report["convergence"]["per_metric"]["savings_ET_cpu"]
    assert entry["significant"] is True
    assert "includes_recovery" not in entry
    assert "includes recovery" not in report["headline"]["summary"]


def test_partial_recovery_is_still_recovery():
    """Improving on a bad previous run while still worse than baseline: the marginal
    gain is climbing back, not the last edit's own doing, so the flag fires here too
    — the statement is about where the gain came from, not whether the climb is
    complete. The cumulative block beside it reports the still-negative savings."""
    report = _report_after(baseline_et=1.0, previous_et=3.0, current_et=2.0)

    entry = report["convergence"]["per_metric"]["savings_ET_cpu"]
    assert entry.get("includes_recovery") is True
