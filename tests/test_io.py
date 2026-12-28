"""IO measures: counter math, provenance, and graceful degradation.

IO is the third resource class (CPU / memory / IO) and the one whose data source
is least portable: Linux and Windows expose per-process counters, macOS exposes
none, and Linux needs a matching uid. So most of these tests pin the *degradation*
behavior with fake processes — an unreadable IO counter must leave the memory and
CPU series untouched and must not fail the run, exactly like missing RAPL energy.
The real counter path is exercised end-to-end in the Linux-only test at the bottom
(and therefore in CI, which runs on Linux).

The sampler tests drive ``_snapshot`` directly and inject ``_root``: that is the
unit that has to survive a denied counter, and driving it through a real
subprocess would make the failure modes unreproducible on a developer machine.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import sys
from types import SimpleNamespace

import psutil
import pytest

from code_performance.core.analyzer import Derived, Metrics, compute_metrics
from code_performance.core.collector import _IO_DENIAL_LIMIT, ResourceSampler
from code_performance.core.io import compute_io, unavailable
from code_performance.core.reporter import build_report
from code_performance.core.runner import run_and_measure
from code_performance.core.types import RunResult, Sample

MiB = 1024 * 1024


def _io_sample(t: float, read: int, write: int, read_ops: int, write_ops: int) -> Sample:
    return Sample(
        t=t,
        rss_bytes=MiB,
        cpu_user_s=0.0,
        cpu_system_s=0.0,
        io_read_bytes=read,
        io_write_bytes=write,
        io_read_ops=read_ops,
        io_write_ops=write_ops,
    )


def _metrics(wall: float = 2.0, cpu: float = 0.5) -> Metrics:
    return Metrics(ET_wall_s=wall, ET_cpu_s=cpu, MP_bytes=MiB, MI_byte_seconds=1.0)


# --- counter math ---------------------------------------------------------


def test_compute_io_reports_volume_rate_and_intensity():
    # Counters are cumulative and start non-zero: the run's volume is last - first.
    samples = [
        _io_sample(0.0, read=1_000, write=2_000, read_ops=10, write_ops=20),
        _io_sample(2.0, read=1_000 + 4 * MiB, write=2_000 + 2 * MiB, read_ops=110, write_ops=140),
    ]
    io = compute_io(samples, _metrics(wall=2.0, cpu=0.5), "syscall")
    assert io is not None
    assert io.read_bytes == 4 * MiB
    assert io.write_bytes == 2 * MiB
    assert io.ops == 220  # (110-10) + (140-20)
    assert io.bytes_per_s == pytest.approx(3 * MiB)  # 6 MiB over 2 s wall
    assert io.ops_per_s == pytest.approx(110.0)
    assert io.bytes_per_cpu_s == pytest.approx(12 * MiB)  # 6 MiB per 0.5 CPU-s
    assert io.scope == "syscall"
    assert io.available is True


def test_compute_io_absent_when_io_was_not_sampled():
    plain = [Sample(t=0.0, rss_bytes=MiB, cpu_user_s=0.0, cpu_system_s=0.0)]
    assert compute_io(plain, _metrics(), None) is None
    # Samples carry IO but no scope was established -> still nothing to report.
    assert compute_io([_io_sample(0.0, 1, 1, 1, 1)], _metrics(), None) is None


def test_counter_drop_is_floored_not_negative():
    # A child that exits between ticks takes its counters with it, so the tree
    # total can fall. Volume is a lower bound, never a negative saving.
    samples = [
        _io_sample(0.0, read=8 * MiB, write=8 * MiB, read_ops=500, write_ops=500),
        _io_sample(1.0, read=1 * MiB, write=1 * MiB, read_ops=100, write_ops=100),
    ]
    io = compute_io(samples, _metrics(wall=1.0), "syscall")
    assert io is not None
    assert (io.read_bytes, io.write_bytes, io.ops) == (0, 0, 0)


def test_intensity_is_none_rather_than_invented_when_no_cpu_time():
    samples = [
        _io_sample(0.0, 0, 0, 0, 0),
        _io_sample(1.0, read=MiB, write=0, read_ops=8, write_ops=0),
    ]
    io = compute_io(samples, _metrics(wall=1.0, cpu=0.0), "device")
    assert io is not None
    assert io.bytes_per_cpu_s is None
    assert io.bytes_per_s == pytest.approx(MiB)
    assert io.scope == "device"


# --- report shape ---------------------------------------------------------

_DERIVED = Derived(
    parallelism=0.02,
    mem_per_core_gb=0.01,
    suggested_focus="cpu",
    suggested_focus_margin=-0.9,
    reference_ratio_gb_per_vcpu=4.0,
)


def _report(io=None, cpu_unwitnessed_s=None) -> dict:
    return build_report(
        label="t",
        command="x",
        run=RunResult(exit_code=0, duration_wall_s=2.0),
        metrics=_metrics(),
        derived=_DERIVED,
        baseline=None,
        is_baseline_snapshot=True,
        sample_hz=100.0,
        io=io,
        cpu_unwitnessed_s=cpu_unwitnessed_s,
    )


def test_callers_who_did_not_ask_for_io_pay_no_tokens_for_it():
    report = _report(io=None)
    assert "io" not in report
    assert "IO" not in report["headline"]["summary"]


def test_io_block_and_note_present_when_measured():
    samples = [
        _io_sample(0.0, 0, 0, 0, 0),
        _io_sample(2.0, read=4 * MiB, write=2 * MiB, read_ops=100, write_ops=120),
    ]
    io = compute_io(samples, _metrics(wall=2.0, cpu=0.5), "syscall")
    report = _report(io=io)
    assert report["io"]["read_bytes"] == 4 * MiB
    assert report["io"]["scope"] == "syscall"
    assert set(report["io"]) == {
        "read_bytes",
        "write_bytes",
        "ops",
        "bytes_per_s",
        "ops_per_s",
        "bytes_per_cpu_s",
        "scope",
    }
    summary = report["headline"]["summary"]
    assert "IO:" in summary
    assert "syscall-level" in summary


def test_io_volume_is_marked_a_floor_when_the_sampler_missed_processes():
    """IO sits under the identical sub-tick hole as MP and MI, and says so in its own block.

    The counters are read at tick boundaries and vanish with the process, so bytes moved by
    something that lived entirely between two ticks are never seen. When the sampler's CPU
    total falls far below the kernel's, that is evidence about this block too — but `io` is
    not a metric field, so `degraded_metrics`, which is keyed by field, cannot carry it.
    """
    samples = [
        _io_sample(0.0, 0, 0, 0, 0),
        _io_sample(2.0, read=4 * MiB, write=2 * MiB, read_ops=100, write_ops=120),
    ]
    io = compute_io(samples, _metrics(wall=2.0, cpu=0.5), "syscall")
    report = _report(io=io, cpu_unwitnessed_s=2.9)

    assert report["io"]["lower_bound_reason"] == "processes_too_short_to_sample"
    # Not `available: false`: these bytes were really moved and really counted. Discarding
    # a true reading, and telling a caller to stop asking for it, is the worse error.
    assert report["io"]["read_bytes"] == 4 * MiB
    assert "available" not in report["io"]


def test_a_healthy_io_block_gains_no_lower_bound_key():
    samples = [
        _io_sample(0.0, 0, 0, 0, 0),
        _io_sample(2.0, read=4 * MiB, write=2 * MiB, read_ops=100, write_ops=120),
    ]
    report = _report(io=compute_io(samples, _metrics(wall=2.0, cpu=0.5), "syscall"))
    assert "lower_bound_reason" not in report["io"]


def test_an_unavailable_io_block_is_not_also_called_a_lower_bound():
    """Two statements about the same block that contradict each other help nobody.

    A denied process tree makes the counters the wrapper shell's own, which `io` already
    reports as unavailable; adding "and understated" to that would imply there is a number
    worth reading.
    """
    report = _report(io=unavailable("process_tree_unreadable"), cpu_unwitnessed_s=2.9)
    assert report["io"] == {"available": False, "reason": "process_tree_unreadable"}


def test_unavailable_io_says_so_instead_of_reporting_zero():
    report = _report(io=unavailable("unsupported_platform"))
    # Two keys only: enough for the agent to stop asking, cheap enough to always send.
    assert report["io"] == {"available": False, "reason": "unsupported_platform"}
    assert "requested but unavailable (unsupported_platform)" in report["headline"]["summary"]


def test_zero_io_is_reported_as_a_fact():
    io = compute_io(
        [_io_sample(0.0, 0, 0, 0, 0), _io_sample(1.0, 0, 0, 0, 0)], _metrics(), "syscall"
    )
    report = _report(io=io)
    assert report["io"]["read_bytes"] == 0
    assert "IO: none observed." in report["headline"]["summary"]


# --- sampler degradation --------------------------------------------------


class _FakeProc:
    """Minimal stand-in for ``psutil.Process`` with a scriptable ``io_counters``."""

    def __init__(self, counters=None, error: Exception | None = None, pid: int = 4242) -> None:
        self.pid = pid
        self._counters = counters
        self._error = error

    def oneshot(self):
        return contextlib.nullcontext()

    def is_running(self) -> bool:
        return True

    def children(self, recursive: bool = False):
        return []

    def memory_info(self):
        return SimpleNamespace(rss=7 * MiB)

    def cpu_times(self):
        return SimpleNamespace(user=0.5, system=0.25)

    def io_counters(self):
        if self._error is not None:
            raise self._error
        return self._counters


def _sampler(proc: _FakeProc, io: bool = True) -> ResourceSampler:
    sampler = ResourceSampler(os.getpid(), io=io)
    sampler._root = proc
    return sampler


_LINUX_COUNTERS = SimpleNamespace(
    read_bytes=4 * MiB,
    write_bytes=2 * MiB,
    read_count=100,
    write_count=200,
    read_chars=9 * MiB,
    write_chars=3 * MiB,
)
_DEVICE_COUNTERS = SimpleNamespace(
    read_bytes=4 * MiB, write_bytes=2 * MiB, read_count=100, write_count=200
)


def test_syscall_counters_are_preferred_over_device_counters():
    # read_chars/write_chars are what the code asked for and are independent of
    # page-cache warmth, so they keep a baseline comparable to a later run.
    sampler = _sampler(_FakeProc(counters=_LINUX_COUNTERS))
    snap = sampler._snapshot()
    assert snap is not None
    assert sampler.io_scope == "syscall"
    assert snap.io_read_bytes == 9 * MiB
    assert snap.io_write_bytes == 3 * MiB
    assert snap.io_read_ops == 100
    assert sampler.io_unavailable_reason is None


def test_device_counters_are_used_when_syscall_counters_are_absent():
    sampler = _sampler(_FakeProc(counters=_DEVICE_COUNTERS))
    snap = sampler._snapshot()
    assert snap is not None
    assert sampler.io_scope == "device"
    assert snap.io_read_bytes == 4 * MiB


def test_unsupported_platform_drops_io_but_keeps_memory_and_cpu():
    # The regression that matters: IO is read inside the memory/CPU accumulation
    # loop, so a raising counter must not cost us this process's RSS/CPU sample.
    sampler = _sampler(_FakeProc(error=NotImplementedError("no io on this platform")))
    snap = sampler._snapshot()
    assert snap is not None
    assert snap.rss_bytes == 7 * MiB
    assert snap.cpu_total_s == pytest.approx(0.75)
    assert snap.io_sampled is False
    assert sampler.io_scope is None
    assert sampler.io_unavailable_reason == "unsupported_platform"
    # And we stop trying rather than raising ~100x/second for the rest of the run.
    assert sampler._io_enabled is False


def test_missing_io_attribute_is_handled_like_an_unsupported_platform():
    sampler = _sampler(_FakeProc(error=AttributeError("io_counters")))
    snap = sampler._snapshot()
    assert snap is not None and snap.io_sampled is False
    assert sampler.io_unavailable_reason == "unsupported_platform"


def test_permanent_permission_denial_gives_up_and_keeps_measuring():
    sampler = _sampler(_FakeProc(error=psutil.AccessDenied()))
    for _ in range(_IO_DENIAL_LIMIT):
        snap = sampler._snapshot()
        assert snap is not None
        assert snap.rss_bytes == 7 * MiB  # memory series survives every denial
        assert snap.io_sampled is False
    assert sampler._io_enabled is False
    assert sampler.io_unavailable_reason == "access_denied"


def test_io_is_not_sampled_unless_requested():
    sampler = _sampler(_FakeProc(counters=_LINUX_COUNTERS), io=False)
    snap = sampler._snapshot()
    assert snap is not None
    assert snap.io_sampled is False
    assert sampler.io_scope is None
    assert sampler.io_unavailable_reason is None  # nothing was asked for


# --- end to end (real counters) -------------------------------------------


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="per-process IO counters exist on Linux/Windows; macOS exposes none",
)
def test_write_heavy_workload_reports_bytes_written(tmp_path):
    # The writes are spread over ~0.4 s on purpose. Counters are only observed at
    # tick boundaries, so a workload that does all of its IO inside one 10 ms
    # period (a `write_bytes()` one-liner finishing in 34 ms — the first version of
    # this test, which CI caught) can exit with its writes never sampled. That is a
    # real resolution limit of counter sampling, documented in METRICS.md 3b and
    # already flagged per-run as `resolution_limited`; it is not what this test is
    # for, which is that real counters are read, attributed and scoped.
    target = tmp_path / "payload.bin"
    script = tmp_path / "writer.py"
    script.write_text(
        "import time\n"
        f"with open({str(target)!r}, 'wb') as fh:\n"
        "    for _ in range(8):\n"
        "        fh.write(b'x' * (1024 * 1024))\n"
        "        fh.flush()\n"
        "        time.sleep(0.05)\n"
    )
    py = shlex.quote(sys.executable)
    result = run_and_measure(f"{py} {shlex.quote(str(script))}", io=True)
    assert result.passed
    assert result.io_scope in {"syscall", "device"}

    io = compute_io(result.samples, compute_metrics(result), result.io_scope)
    assert io is not None
    assert io.write_bytes >= 4 * MiB  # 8 MiB written; allow for missed trailing ticks
    assert io.ops > 0
    assert io.bytes_per_s > 0


def test_measurement_is_unaffected_when_io_sampling_is_off(tmp_path):
    """The default path must be byte-for-byte the previous behavior."""
    py = shlex.quote(sys.executable)
    result = run_and_measure(f"{py} -c 'import time; time.sleep(0.2)'")
    assert result.passed
    assert result.io_scope is None
    assert result.io_unavailable_reason is None
    assert all(not s.io_sampled for s in result.samples)
    assert compute_io(result.samples, compute_metrics(result), result.io_scope) is None
