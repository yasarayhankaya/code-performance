"""The ``compare`` tool: two versions, interleaved, stateless.

The field report that motivated it: an agent with ``measure`` could not get a verdict
for "my version vs. the original", because a label is bound to one command, and
compared two labels' medians by hand. These tests pin what ``compare`` promises
instead: B's change against A per metric, a noise floor, the paired-round agreement,
interleaved order, no baseline state, and failure handling.
"""

from __future__ import annotations

import json
import shlex
import sys

import pytest

from code_performance import server
from code_performance.core.compare import paired_rounds, rounds_agree

compare = getattr(server.compare, "fn", server.compare)
_PY = shlex.quote(sys.executable)


def _burn(seconds: float) -> str:
    """A command that spends about ``seconds`` of CPU and passes."""
    return (
        f"{_PY} -c 'import time\nend = time.process_time() + {seconds}\n"
        f"while time.process_time() < end: pass'"
    )


def _tree(tmp_path, name: str, seconds: float):
    """A 'version' of a project: a directory whose run.sh burns ``seconds`` of CPU."""
    d = tmp_path / name
    d.mkdir()
    (d / "run.sh").write_text(_burn(seconds) + "\n")
    return d


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(tmp_path / "state"))


def test_a_faster_version_is_reported_cheaper_and_significant(tmp_path):
    slow = _tree(tmp_path, "slow", 0.30)
    fast = _tree(tmp_path, "fast", 0.10)
    r = compare(cwd_a=str(slow), cwd_b=str(fast), command="sh run.sh", repeat=5, warmup=0)
    assert r["comparable"] is True
    cpu = r["changes"]["ET_cpu_s"]
    assert cpu["change"] < -0.4  # about −67%
    assert cpu["b_lower"] == cpu["rounds"] == 5
    assert cpu["significant"] is True
    assert "CPU" in r["summary"] and "significant" in r["summary"]
    assert r["workload_differs"] is False


def test_an_identical_pair_is_not_significant(tmp_path):
    same = _tree(tmp_path, "same", 0.10)
    r = compare(cwd_a=str(same), cwd_b=str(same), command="sh run.sh", repeat=5, warmup=0)
    assert r["comparable"] is True
    assert r["changes"]["ET_cpu_s"]["significant"] is False
    assert "A/A" in r["summary"]


def test_compare_writes_no_baseline_state(tmp_path):
    a = _tree(tmp_path, "a", 0.05)
    b = _tree(tmp_path, "b", 0.05)
    compare(cwd_a=str(a), cwd_b=str(b), command="sh run.sh", repeat=3, warmup=0)
    for d in (a, b):
        assert server.list_baselines(cwd=str(d))["labels"] == []
    assert not (tmp_path / "state").exists() or not any((tmp_path / "state").rglob("*.json"))


def test_runs_are_interleaved_and_alternate_order(tmp_path, monkeypatch):
    calls = []
    real = server.run_and_measure

    def spy(cmd, cwd=None, **kw):
        calls.append(cwd)
        return real(cmd, cwd=cwd, **kw)

    monkeypatch.setattr(server, "run_and_measure", spy)
    a = _tree(tmp_path, "a", 0.01)
    b = _tree(tmp_path, "b", 0.01)
    compare(cwd_a=str(a), cwd_b=str(b), command="sh run.sh", repeat=3, warmup=1)
    sides = ["a" if c == str(a) else "b" for c in calls]
    assert sides == ["a", "b", "b", "a", "a", "b", "b", "a"]


def test_a_failing_side_is_not_compared(tmp_path):
    ok = _tree(tmp_path, "ok", 0.01)
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "run.sh").write_text("echo boom >&2; exit 3\n")
    r = compare(cwd_a=str(ok), cwd_b=str(broken), command="sh run.sh", repeat=3, warmup=0)
    assert r["comparable"] is False
    assert r["not_comparable_reason"] == "run_failed_b"
    assert "changes" not in r
    assert "boom" in r["b"]["stderr_tail"]


def test_a_different_command_for_b_is_disclosed(tmp_path):
    d = _tree(tmp_path, "d", 0.05)
    r = compare(
        cwd_a=str(d),
        cwd_b=str(d),
        command="sh run.sh",
        command_b="sh run.sh; true",
        repeat=3,
        warmup=0,
    )
    assert r["workload_differs"] is True
    assert "different commands" in r["summary"]


def test_invalid_input_names_the_field(tmp_path):
    r = compare(cwd_a=str(tmp_path / "missing"), cwd_b=str(tmp_path), command="true", repeat=0)
    assert r["error"] == "invalid_input"
    assert set(r["invalid"]) >= {"cwd_a", "repeat"}


def test_compare_is_registered_and_returns_compact_json(tmp_path):
    import asyncio

    async def names():
        return [t.name for t in await server.mcp.list_tools()]

    assert "compare" in asyncio.run(names())
    d = _tree(tmp_path, "w", 0.01)
    wired = server._wire(compare(cwd_a=str(d), cwd_b=str(d), command="sh run.sh", repeat=3))
    assert json.loads(wired)["tool"] == "compare"


@pytest.mark.parametrize(
    ("lower", "higher", "change", "agree"),
    [
        (3, 0, -0.2, True),  # three of three
        (2, 1, -0.2, False),  # below five rounds every round must agree
        (4, 1, -0.2, True),  # five rounds tolerate one dissent
        (3, 2, -0.2, False),
        (0, 5, -0.2, False),  # rounds contradict the medians
        (0, 5, 0.2, True),
        (2, 0, -0.2, False),  # two rounds can never agree
    ],
)
def test_rounds_agree(lower, higher, change, agree):
    paired = {"rounds": lower + higher, "b_lower": lower, "b_higher": higher}
    assert rounds_agree(paired, change) is agree


def test_paired_rounds_skip_rounds_where_either_side_failed():
    from code_performance.core.compare import Side
    from code_performance.core.types import RunResult, Sample

    def run(cpu: float, code: int = 0) -> RunResult:
        samples = [
            Sample(t=0.0, rss_bytes=1, cpu_user_s=0.0, cpu_system_s=0.0),
            Sample(t=1.0, rss_bytes=1, cpu_user_s=cpu, cpu_system_s=0.0),
        ]
        return RunResult(exit_code=code, duration_wall_s=1.0, samples=samples, cpu_kernel_s=cpu)

    a = Side([run(1.0), run(1.0, code=1), run(1.0)])
    b = Side([run(0.5), run(0.5), run(2.0)])
    assert paired_rounds(a, b, "ET_cpu_s") == {"rounds": 2, "b_lower": 1, "b_higher": 1}
