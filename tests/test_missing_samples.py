"""Runs that ended before they could be sampled: no reading is not a reading of zero.

Without the kernel's own CPU count (Docker), a run with no samples used to report its wall time
as CPU and zero memory. That read as a large saving, and the next honest run as a regression.
"""

from __future__ import annotations

import json

import pytest

from code_performance import server
from code_performance.core.types import RunResult, Sample

measure = getattr(server.measure, "fn", server.measure)
compare = getattr(server.compare, "fn", server.compare)
MiB = 1024**2


def sampled(cpu_s=1.0, **more) -> RunResult:
    samples = [
        Sample(t=i / 20, rss_bytes=50 * MiB, cpu_user_s=cpu_s * i / 20, cpu_system_s=0.0)
        for i in range(21)
    ]
    return RunResult(exit_code=0, duration_wall_s=1.0, samples=samples, **more)


def unsampled(**more) -> RunResult:
    return RunResult(exit_code=0, duration_wall_s=0.1, samples=[], **more)


def one_sample() -> RunResult:
    only = Sample(t=0.0, rss_bytes=50 * MiB, cpu_user_s=0.01, cpu_system_s=0.0)
    return RunResult(exit_code=0, duration_wall_s=0.1, samples=[only])


@pytest.fixture
def replay(tmp_path, monkeypatch):
    """Makes the next runs return the given results, in order."""
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(tmp_path / "state"))
    queue: list[RunResult] = []
    monkeypatch.setattr(server, "run_and_measure", lambda *a, **k: queue.pop(0))

    def run(*results, **options):
        queue[:] = results
        options = {"command": "job", "cwd": str(tmp_path), "warmup": 0, "units": 10, **options}
        return measure(repeat=len(results), **options)

    run.queue = queue
    return run


@pytest.mark.parametrize(
    "missed", [(unsampled(),), (one_sample(),), (sampled(), unsampled(), sampled())]
)
def test_a_run_without_cpu_readings_claims_no_saving_and_is_no_reference(replay, missed):
    assert replay(sampled())["baseline"]["is_baseline_snapshot"] is True
    r = replay(*missed)
    for block in (r["savings"], r["savings_significance"], r["convergence"]["per_metric"]):
        assert "savings_ET_cpu" not in block
    assert "ET_cpu_s" not in r["metrics"]
    assert "cpu_ms" not in r["per_unit"]
    assert r["measurement"]["degraded_metrics"]["ET_cpu_s"] == "no_samples"
    assert r["baseline"]["savings_withheld"]["savings_ET_cpu"] == "no_samples"
    assert "ET_cpu=" not in r["headline"]["summary"]
    assert "No reading for CPU" in r["headline"]["summary"]
    assert "savings_ET_wall" in r["savings"]  # wall time was measured all the same
    # The next run is compared with the last one that had readings.
    again = replay(sampled())
    assert again["convergence"]["marginal_savings"]["savings_ET_cpu"] == pytest.approx(0)
    assert again["convergence"]["iterations"] == 2


def test_missing_memory_is_not_zero_memory(replay):
    replay(sampled())
    r = replay(unsampled())
    assert not {"MP_bytes", "MP_gb", "MI_byte_seconds", "MI_gb_seconds"} & r["metrics"].keys()
    assert not {"savings_MP", "savings_MI"} & r["savings"].keys()
    assert "gb_seconds" not in r["per_unit"]
    assert r["energy"] == {"available": False, "reason": "no_samples"}
    assert r["derived"] == {"suggested_focus": "unknown"}


def test_cpu_counted_by_the_kernel_survives_a_run_too_short_to_sample(replay):
    replay(sampled(cpu_kernel_s=1.0))
    r = replay(unsampled(cpu_kernel_s=0.08))
    assert r["metrics"]["ET_cpu_s"] == 0.08
    assert r["savings_significance"]["savings_ET_cpu"]["significant"] is True
    assert "savings_MP" not in r["savings"]
    assert r["convergence"]["iterations"] == 2


@pytest.mark.parametrize("blind", ["a", "b"])
def test_compare_withholds_what_one_side_has_no_reading_for(replay, tmp_path, blind):
    good, bad = [sampled()] * 3, [sampled(), unsampled(), sampled()]
    a, b = (bad, good) if blind == "a" else (good, bad)
    # Rounds alternate: A B, B A, A B.
    replay.queue[:] = [a[0], b[0], b[1], a[1], a[2], b[2]]
    r = compare(str(tmp_path), str(tmp_path), "job", repeat=3, warmup=0, io=True, units=10)
    assert r["comparable"] is True
    assert set(r["changes"]) == {"ET_wall_s"}
    assert r["withheld"] == dict.fromkeys(("ET_cpu_s", "MP_bytes", "MI_byte_seconds"), "no_samples")
    side = r[blind]
    assert set(side["metrics"]) == {"ET_wall_s"} and side["per_unit"] == {"units": 10}
    assert side["energy_wh"] is None and side["io"]["available"] is False


def test_a_wrapper_only_reading_gives_no_memory_per_item_energy_or_io(replay, tmp_path):
    hidden = sampled(cpu_kernel_s=1.0, process_tree_unavailable_reason="children_access_denied")
    r = replay(hidden)
    assert "cpu_ms" in r["per_unit"] and "gb_seconds" not in r["per_unit"]
    replay.queue[:] = [hidden] * 6
    c = compare(str(tmp_path), str(tmp_path), "job", repeat=3, warmup=0, io=True)
    assert c["a"]["energy_wh"] is None
    assert c["a"]["io"] == {"available": False, "reason": "process_tree_unreadable"}
    assert "ET_cpu_s" in c["changes"]


def test_an_old_baseline_shows_no_environment_values(replay, tmp_path):
    replay(sampled(), env={"API_KEY": "s3cret-value"})
    file = next((tmp_path / "state").rglob("baselines.json"))
    text = file.read_text()
    digest = json.loads(server._wire(server.get_baseline(cwd=str(tmp_path))))["context"]["env"][
        "API_KEY"
    ]
    assert digest in text
    file.write_text(text.replace(digest, "s3cret-value"))
    shown = server.get_baseline(cwd=str(tmp_path))
    assert "s3cret-value" not in json.dumps(shown)
    assert shown["context"]["env"] == {"API_KEY": digest}
