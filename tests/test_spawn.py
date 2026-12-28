"""Spawn-heavy workload detection (process-tree churn).

Validates the threshold helper, that the report surfaces `process_count` +
`spawn_heavy` and a neutral note, and end-to-end that the sampler actually counts
distinct PIDs for a process-spawning command.
"""

from __future__ import annotations

import shlex
import sys

from code_performance.core.analyzer import (
    SPAWN_HEAVY_MIN_PROCESSES,
    Derived,
    Metrics,
    is_spawn_heavy,
)
from code_performance.core.reporter import build_report
from code_performance.core.runner import run_and_measure
from code_performance.core.types import RunResult
from tests.hostcaps import requires_child_enumeration


def test_is_spawn_heavy_threshold():
    assert not is_spawn_heavy(SPAWN_HEAVY_MIN_PROCESSES - 1)
    assert is_spawn_heavy(SPAWN_HEAVY_MIN_PROCESSES)
    assert is_spawn_heavy(SPAWN_HEAVY_MIN_PROCESSES + 100)
    assert not is_spawn_heavy(1)


_METRICS = Metrics(ET_wall_s=2.0, ET_cpu_s=1.0, MP_bytes=10_000_000, MI_byte_seconds=2e7)
_DERIVED = Derived(
    parallelism=1.0,
    mem_per_core_gb=0.01,
    suggested_focus="cpu",
    suggested_focus_margin=-0.9,
    reference_ratio_gb_per_vcpu=4.0,
)


def _report(process_count: int) -> dict:
    return build_report(
        label="t",
        command="x",
        run=RunResult(exit_code=0, duration_wall_s=2.0),
        metrics=_METRICS,
        derived=_DERIVED,
        baseline=None,
        is_baseline_snapshot=True,
        sample_hz=100.0,
        process_count=process_count,
    )


def test_report_flags_spawn_heavy_and_notes_it():
    r = _report(SPAWN_HEAVY_MIN_PROCESSES + 50)
    assert r["measurement"]["process_count"] == SPAWN_HEAVY_MIN_PROCESSES + 50
    assert r["measurement"]["spawn_heavy"] is True
    assert r["headline"]["spawn_heavy"] is True
    assert "Spawn-heavy" in r["headline"]["summary"]


def test_report_not_spawn_heavy_for_few_processes():
    r = _report(3)
    assert r["measurement"]["process_count"] == 3
    assert r["measurement"]["spawn_heavy"] is False
    assert r["headline"]["spawn_heavy"] is False
    assert "Spawn-heavy" not in r["headline"]["summary"]


@requires_child_enumeration
def test_sampler_counts_distinct_pids_for_spawning_command():
    # A loop that spawns many short-lived child processes (each lives ~60 ms, well
    # above the 10 ms sample period, so most are observed).
    py = shlex.quote(sys.executable)
    cmd = f"for i in $(seq 1 15); do {py} -c 'import time; time.sleep(0.06)'; done"
    result = run_and_measure(cmd, sample_hz=100.0, timeout_s=60.0)
    assert result.passed
    # A host that refuses child enumeration reports exactly one PID, which would look
    # like a broken counter rather than a blinded sampler. Say which it is.
    assert result.process_tree_unavailable_reason is None
    # Shell + most of the 15 children; allow for a few sampling misses.
    assert result.process_count >= 8


def test_single_process_is_not_spawn_heavy():
    py = shlex.quote(sys.executable)
    result = run_and_measure(f"{py} -c 'import time; time.sleep(0.2)'", sample_hz=100.0)
    assert result.process_count < SPAWN_HEAVY_MIN_PROCESSES
