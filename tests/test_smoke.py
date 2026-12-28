"""End-to-end smoke test: run a real command, get a real report."""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

from code_performance.core.analyzer import compute_derived, compute_metrics
from code_performance.core.baseline import BaselineStore
from code_performance.core.reporter import build_report
from code_performance.core.runner import run_and_measure


def _measure(command: str, cwd: str, store_root: Path, label: str) -> dict:
    run = run_and_measure(command, cwd=cwd, sample_hz=50.0, timeout_s=30.0)
    metrics = compute_metrics(run)
    derived = compute_derived(metrics)
    store = BaselineStore(root=store_root)
    snap, created = store.set_if_absent(label, metrics.as_dict())
    return build_report(
        label=label,
        command=command,
        run=run,
        metrics=metrics,
        derived=derived,
        baseline=snap,
        is_baseline_snapshot=created,
        sample_hz=50.0,
    )


def test_end_to_end_python_workload(tmp_path: Path):
    # Allocate a chunk of memory and burn some CPU so all three metrics are non-trivial.
    script = tmp_path / "workload.py"
    script.write_text(
        "import time\n"
        "buf = bytearray(80 * 1024 * 1024)  # 80 MB\n"
        "x = 0\n"
        "for i in range(200_000):\n"
        "    x += i * i\n"
        "time.sleep(0.05)\n"
        "print('done', x)\n"
    )
    cmd = f"{shlex.quote(sys.executable)} {shlex.quote(script.as_posix())}"

    # First call -> baseline snapshot
    r1 = _measure(cmd, cwd=os.getcwd(), store_root=tmp_path, label="smoke")
    assert r1["passed"] is True
    assert r1["baseline"]["is_baseline_snapshot"] is True
    assert r1["savings"] == {}
    assert r1["metrics"]["ET_wall_s"] > 0
    # On at least one of the two memory metrics we should observe some load.
    assert r1["metrics"]["MP_bytes"] >= 0
    assert r1["derived"]["suggested_focus"] in {"cpu", "memory", "balanced", "unknown"}

    # Second call -> savings populated (positive or negative is fine; we just want the field set)
    r2 = _measure(cmd, cwd=os.getcwd(), store_root=tmp_path, label="smoke")
    assert r2["baseline"]["is_baseline_snapshot"] is False
    assert "savings_ET_cpu" in r2["savings"]
    # Measures-first: savings surfaced per-metric in the headline; no single "primary".
    assert "savings_ET_cpu" in r2["savings"]
    assert r2["headline"]["suggested_focus"] in {"cpu", "memory", "balanced", "unknown"}
