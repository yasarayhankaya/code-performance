"""The correctness gate: failed and warmup runs must never become the baseline.

Efficiency numbers from a run that failed its own test gate describe the failure,
not the workload — a compile error exits in milliseconds having allocated nothing.
EffiBench-X §4 scores such runs as zero; the gate makes the
rule explicit here, asymmetrically:

- failed repeats are excluded from the median and the spread;
- a baseline is anchored only when **every** measured repeat passed, because the
  anchor is written once and never overwritten (so a poisoned one is permanent);
- a run where **nothing** passed reports no savings and no convergence, and does
  not advance the iteration count.

Warmup runs were already excluded; the last test pins that so it cannot regress.
"""

from __future__ import annotations

import shlex
import sys

import pytest

from code_performance import server

# FastMCP may wrap the tool; call the underlying function (as the adapter tests do).
measure = getattr(server.measure, "fn", server.measure)

_PY = shlex.quote(sys.executable)
PASSING = f"{_PY} -c 'import time; time.sleep(0.12)'"
FAILING = "exit 3"


def _flaky(fail_first: int) -> str:
    """A command that fails its first ``fail_first`` invocations, then passes.

    The counter lives in the measured working directory, so repeats within one
    ``measure`` call see it increment.
    """
    return (
        "n=$(cat .gate_counter 2>/dev/null || echo 0); n=$((n+1)); echo $n > .gate_counter; "
        f"if [ $n -le {fail_first} ]; then exit 3; else {PASSING}; fi"
    )


def _flaky_on(invocations: str) -> str:
    """Fails only on the listed invocation numbers, e.g. ``"3"`` or ``"3|4"``.

    The command *text* is identical across calls, which matters now that a baseline is
    bound to the command that produced it: reusing `_flaky` with a different
    `fail_first` would change the fingerprint and withhold savings for that reason
    instead of exercising the failure handling under test.
    """
    return (
        "n=$(cat .gate_counter 2>/dev/null || echo 0); n=$((n+1)); echo $n > .gate_counter; "
        f"case $n in {invocations}) exit 3;; esac; {PASSING}"
    )


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """Keep baselines/history in the test's own dir, not the real OS cache."""
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(tmp_path / "state"))


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return str(path)


def test_failed_first_call_does_not_anchor_a_baseline(project):
    rep = measure(command=FAILING, cwd=project, label="gate", repeat=2)

    assert rep["passed"] is False
    assert rep["exit_code"] == 3
    assert rep["baseline"]["is_baseline_snapshot"] is False
    assert "metrics" not in rep["baseline"]  # absent, not null, when unanchored (1.10)
    assert rep["baseline"]["not_captured_reason"] == "run_failed"
    # Nothing was persisted, so the label is still free for a real measurement.
    assert server._store(project).get("gate") is None
    # A crash "improves" every metric; withhold savings instead of celebrating it.
    assert rep["savings"] == {}
    assert rep["convergence"]["iterations"] == 0


def test_first_passing_call_anchors_after_earlier_failures(project):
    measure(command=FAILING, cwd=project, label="gate", repeat=2)
    rep = measure(command=PASSING, cwd=project, label="gate", repeat=2)

    assert rep["passed"] is True
    assert rep["baseline"]["is_baseline_snapshot"] is True
    # The anchor is the working code, not the earlier crash.
    assert rep["baseline"]["metrics"]["ET_wall_s"] > 0.05
    assert rep["convergence"]["iterations"] == 1


def test_failed_repeats_are_excluded_from_the_median_and_spread(project):
    # 2 of 5 runs fail fast; the 3 real runs take ~0.12 s each.
    rep = measure(command=_flaky(2), cwd=project, label="gate", repeat=5)

    assert rep["measurement"]["runs_passed"] == 3
    assert rep["measurement"]["runs_failed"] == 2
    # The median covers the passing runs only...
    assert rep["metrics_spread"]["ET_wall_s"]["n"] == 3
    assert rep["metrics_spread"]["ET_wall_s"]["min"] > 0.05
    assert rep["metrics"]["ET_wall_s"] > 0.05
    # ...so the sub-millisecond crashes cannot inflate the noise floor and suppress
    # every real saving (they took cv from ~0.01 to ~0.5 before this gate existed).
    # The exclusion itself is what `n == 3` and `min > 0.05` above pin: an included
    # 1 ms crash would put `min` near zero. No cv threshold here — the cv of three
    # *real* runs is a fact about the host's load (a shared CI runner measured 0.75
    # from passing runs alone), not about the gate under test.
    # But a partially-failing run is still not allowed to freeze the anchor.
    assert rep["baseline"]["is_baseline_snapshot"] is False
    assert rep["baseline"]["not_captured_reason"] == "run_failed"


def test_partial_failure_is_a_failure_even_with_a_baseline(project):
    # Same command both times (invocations 1-2 pass and anchor; 3 fails, 4 passes).
    cmd = _flaky_on("3")
    measure(command=cmd, cwd=project, label="gate", repeat=2)
    rep = measure(command=cmd, cwd=project, label="gate", repeat=2)

    # Code that fails one time in two must not be reported as a saving. The passing runs'
    # figures stay, to help find out why.
    assert rep["passed"] is False
    assert rep["exit_code"] == 3
    assert rep["measurement"]["runs_failed"] == 1
    assert rep["metrics"]["ET_wall_s"] > 0.05
    assert rep["savings"] == {} and rep["convergence"]["per_metric"] == {}
    assert rep["baseline"]["not_comparable_reason"] == "some_runs_failed"
    assert "FAILED in 1 of 2 runs" in rep["headline"]["summary"]
    assert rep["baseline"]["is_baseline_snapshot"] is False
    assert "not_captured_reason" not in rep["baseline"]  # an anchor already exists

    # Nor may it replace the last run that passed throughout.
    assert rep["convergence"]["iterations"] == 1
    assert measure(command=cmd, cwd=project, label="gate", repeat=2)["passed"] is True


def test_a_run_with_nothing_passing_reports_no_savings_or_convergence(project):
    first = measure(command=PASSING, cwd=project, label="gate", repeat=2)
    assert first["convergence"]["iterations"] == 1

    broken = measure(command=FAILING, cwd=project, label="gate", repeat=2)
    assert broken["savings"] == {}
    assert broken["savings_significance"] == {}
    assert broken["convergence"]["per_metric"] == {}
    assert broken["convergence"]["marginal_savings"] == {}
    # The failed attempt is not an iteration of the optimization loop.
    assert broken["convergence"]["iterations"] == 1

    # And it did not overwrite the last-good record: the next real run still
    # compares against the previous *passing* run.
    resumed = measure(command=PASSING, cwd=project, label="gate", repeat=2)
    assert resumed["convergence"]["iterations"] == 2
    assert resumed["convergence"]["per_metric"] != {}


def test_clean_runs_carry_no_failure_keys(project):
    """Report shape is unchanged when nothing failed (no keys for non-news)."""
    rep = measure(command=PASSING, cwd=project, label="gate", repeat=2)

    assert [k for k in rep["measurement"] if k.startswith("runs_")] == []
    assert "not_captured_reason" not in rep["baseline"]
    assert rep["baseline"]["is_baseline_snapshot"] is True


def test_warmup_runs_are_not_part_of_the_measurement(project):
    """The other half of the gate: discarded warmup runs never reach the baseline."""
    rep = measure(command=PASSING, cwd=project, label="gate", repeat=3, warmup=2)

    assert rep["measurement"]["warmup_runs"] == 2
    assert rep["measurement"]["repeat"] == 3
    # Aggregation covers the 3 measured runs, not all 5 executed ones.
    assert rep["metrics_spread"]["ET_wall_s"]["n"] == 3
