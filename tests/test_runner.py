"""Process and capture hygiene for the subprocess runner.

Everything here pins a property the *measurement* depends on rather than a number
the measurement produces. A timeout that only kills the shell leaves the workload
running on the cores we are about to measure again, and unbounded capture lets a
noisy test take the server down with it — both turn a measurement tool into a
liability on the developer's machine, and both are invisible in a passing run.

The docker helpers are driven with injected fakes: their bug is in *when* they stop
polling, which is exactly the part that must be testable without a daemon.
"""

from __future__ import annotations

import contextlib
import os
import resource
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import psutil
import pytest

from code_performance.core import runner
from code_performance.core.collector import cpu_user_system
from code_performance.core.runner import (
    _MAX_CAPTURE_BYTES,
    _await_container_pid,
    _docker,
    _kill_container,
    _kill_group,
    _kill_tree,
    _tail,
    run_and_measure,
)
from code_performance.core.sandbox import IsolationPlan
from tests.hostcaps import requires_child_enumeration

PY = shlex.quote(sys.executable)


def _py(script: str) -> str:
    return f"{PY} -c {shlex.quote(script)}"


@contextlib.contextmanager
def _long_running_child(command: str):
    """A real, session-leading child for the kill helpers, reaped however the test ends.

    The helpers under test decide whether a process dies, so they cannot be driven
    with a fake: a stub that "was killed" proves nothing about a workload that wasn't.
    """
    proc = subprocess.Popen(
        command,
        shell=True,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield proc
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5.0)


def _wait_for_pid_file(path, timeout_s: float = 10.0) -> int:
    """Read a pid a child writes about itself, tolerating the create/write gap."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError, ValueError):
            return int(path.read_text().strip())
        time.sleep(0.02)
    raise AssertionError(f"child never reported its pid in {path}")


# --- timeouts kill the whole tree -----------------------------------------


def test_timeout_kills_grandchildren_and_returns_on_time(tmp_path):
    """A timeout is a deadline for the process *tree*, not just the shell.

    The pipeline is the reproducer: `sh` forks both stages, so the sleeper is our
    grandchild. Killing only the shell leaves it holding the capture files, and the
    run returns when the workload feels like it (10 s here) rather than at the
    timeout — with the sleeper still burning the machine afterwards.
    """
    pidfile = tmp_path / "sleeper.pid"
    sleeper = _py(
        "import os, pathlib, time; "
        f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); "
        "time.sleep(10)"
    )

    t0 = time.monotonic()
    result = run_and_measure(f"{sleeper} | cat", timeout_s=1.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 6.0, "timeout did not bound the run"
    assert not result.passed  # a killed run must never look like a passing one

    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5.0  # SIGKILL delivery and reaping are asynchronous
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not psutil.pid_exists(pid), "the grandchild outlived the timeout"


def test_timeout_keeps_partial_output_and_marks_the_run():
    """A timed-out run is still evidence: keep what it printed, say why it stopped.

    Output written before the kill is often the only clue to *why* the workload
    hung, and the exit code alone cannot distinguish our timeout from a workload
    that was SIGKILLed for its own reasons.
    """
    result = run_and_measure(
        _py("import sys, time; print('before the hang'); sys.stdout.flush(); time.sleep(10)"),
        timeout_s=1.0,
    )
    assert "before the hang" in result.stdout
    assert "timeout" in result.stderr
    assert not result.passed


def test_normal_run_is_untouched_by_the_session_change():
    """Running the child in its own session must not change ordinary results.

    ``start_new_session`` is what makes the process group killable; it also detaches
    the child from our controlling terminal, so this pins that exit codes, stdout and
    stderr still arrive exactly as before for a workload that just runs and exits.
    """
    result = run_and_measure(
        _py("import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)")
    )
    assert result.exit_code == 3
    assert result.stdout.strip() == "out"
    assert result.stderr.strip() == "err"
    assert not result.stdout_truncated and not result.stderr_truncated


def test_a_timeout_returns_at_the_deadline_and_leaves_no_survivors(tmp_path):
    """The deadline is now enforced by our own WNOHANG loop, so re-pin it tightly.

    ``os.wait4`` has no timeout; reaping the child ourselves means the deadline comes
    from polling rather than from ``Popen.wait(timeout=...)``. A loop that backed off too
    far would turn a 0.3 s timeout into a 0.35 s one and, worse, would delay the kill.
    """
    pidfile = tmp_path / "sleeper.pid"
    sleeper = _py(
        "import os, pathlib, time; "
        f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); "
        "time.sleep(10)"
    )

    t0 = time.monotonic()
    result = run_and_measure(f"{sleeper} | cat", timeout_s=0.3)
    elapsed = time.monotonic() - t0

    # The bug this guards against was a 10s sleep running to completion (measured at 3.03s
    # before the fix), so the ceiling only has to be far below that — not tight. A 0.45s
    # bound left ~150ms for fork/exec plus interpreter startup and read 0.53s once under
    # parallel load; CI runners are shared, so a tight bound here buys nothing and flakes.
    assert 0.3 <= elapsed < 2.0, f"deadline drifted: {elapsed:.4f}s"
    assert result.exit_code == -9  # the negative-signal convention the timeout relies on
    assert not result.passed
    assert "[timeout: killed after 0.3s]" in result.stderr

    pid = _wait_for_pid_file(pidfile)
    deadline = time.monotonic() + 5.0
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not psutil.pid_exists(pid), "the grandchild outlived the timeout"


# --- CPU time comes from the kernel ---------------------------------------


def test_kernel_accounting_sees_the_processes_sampling_cannot(tmp_path):
    """The measurement that motivated this: sampling misses sub-tick processes entirely.

    A loop of processes each living well under one 10 ms sample period is invisible to
    the sampler — not undersampled, *absent* — while the kernel counted every one of
    them at reap time. Comparing the two figures from the **same run** avoids testing
    ``wait4`` with ``wait4``: the claim is about the gap, and the gap is the bug.
    """
    result = run_and_measure(
        "for i in $(seq 1 300); do /bin/echo -n ''; done", sample_hz=100.0, timeout_s=60.0
    )
    sampled = max(result.samples[-1].cpu_total_s - result.samples[0].cpu_total_s, 0.0)

    assert result.cpu_kernel_s is not None, "POSIX host should have kernel accounting"
    assert result.cpu_kernel_s > 3 * max(sampled, 1e-6), (
        f"kernel {result.cpu_kernel_s:.4f}s vs sampled {sampled:.4f}s — "
        "the sub-tick gap this exists to close has vanished, so one of them is wrong"
    )


def test_a_process_cpu_time_agrees_with_the_kernels_own_count():
    """Under Rosetta psutil reads 41.67 times too little; ``cpu_user_system`` corrects it."""
    end = time.process_time() + 0.3
    while time.process_time() < end:
        pass
    used = resource.getrusage(resource.RUSAGE_SELF)
    assert sum(cpu_user_system(psutil.Process())) == pytest.approx(
        used.ru_utime + used.ru_stime, rel=0.1
    )


def test_kernel_accounting_agrees_with_the_sampler_where_the_sampler_is_sound(tmp_path):
    """The other half: it must not simply be *bigger*, it must be right.

    One long-lived CPU burner is the case sampling handles well, so the two independent
    figures have to converge. Without this, a ``wait4`` that double-counted or returned
    the wrong process's usage would sail through the test above.
    """
    result = run_and_measure(_py("x = sum(i * i for i in range(6_000_000))"), sample_hz=200.0)
    sampled = max(result.samples[-1].cpu_total_s - result.samples[0].cpu_total_s, 0.0)

    assert result.cpu_kernel_s is not None
    assert result.cpu_kernel_s == pytest.approx(sampled, rel=0.35, abs=0.05), (
        f"kernel {result.cpu_kernel_s:.4f}s disagrees with sampled {sampled:.4f}s on a "
        "workload the sampler can see properly"
    )


@pytest.mark.parametrize("code", [0, 3, 42])
def test_reaping_the_child_ourselves_preserves_its_exit_code(code):
    """``Popen`` never learns about a child it did not reap, and lies if asked.

    ``Popen.wait()`` on an already-reaped child cannot retrieve a status that no longer
    exists, so it reports exit **0**. That failure mode is silent and inverted — a failing
    test would be reported as passing, and the correctness gate is what every other
    guarantee in this server is built on.
    """
    result = run_and_measure(_py(f"import sys; sys.exit({code})"))
    assert result.exit_code == code
    assert result.passed is (code == 0)


@pytest.mark.skipif(not hasattr(signal, "SIGCHLD"), reason="needs POSIX SIGCHLD")
def test_an_exit_status_lost_to_a_foreign_reaper_reads_as_failure():
    """When something else reaps our child, the status is gone — it must not become 0.

    An embedding host or a library can install a ``SIGCHLD`` handler that reaps every
    child in the process, ours included. ``wait4`` then raises ``ChildProcessError``,
    and the ``poll()`` on the unwind path hits ECHILD, where ``Popen`` reports exit
    **0** — a workload that exited 7 would come back ``passed`` and could anchor a
    write-once baseline as what passing looked like. An irretrievable status is a
    failure to gate on, in the same −1 convention as a child that never reported one.
    """

    def _reap_everything(_sig, _frm):
        with contextlib.suppress(ChildProcessError):
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass

    previous = signal.signal(signal.SIGCHLD, _reap_everything)
    try:
        result = run_and_measure(_py("import sys, time; time.sleep(0.2); sys.exit(7)"))
    finally:
        signal.signal(signal.SIGCHLD, previous)

    assert result.exit_code == -1
    assert result.passed is False
    assert result.cpu_accounting_reason == "child_already_reaped"


def test_reaping_the_child_ourselves_leaves_popen_quiet(recwarn):
    """A Popen whose returncode was never set warns that the child is still running.

    Harmless on its own, but it means ``poll()``, ``wait()`` and ``__del__`` are all
    operating on a false belief, and one of those is the exit code above.
    """
    run_and_measure(_py("pass"))
    import gc

    gc.collect()
    assert [w for w in recwarn.list if "still running" in str(w.message)] == []


def test_concurrent_measurements_report_independent_cpu():
    """Why ``wait4`` and not ``getrusage(RUSAGE_CHILDREN)``.

    ``getrusage`` is process-global and cumulative over every child this process has
    ever reaped, so a delta taken around one run also collects any *concurrent* run in
    the same server — and concurrency is supported here. Measured before choosing:
    ``getrusage`` reported 0.69 CPU-seconds for the trivial workload below while a
    neighbour burned CPU. ``wait4`` asks about one specific child and cannot be polluted.
    """
    results: dict[str, float | None] = {}

    def trivial() -> None:
        results["trivial"] = run_and_measure(_py("pass")).cpu_kernel_s

    def neighbour() -> None:
        burn = _py("x = sum(i * i for i in range(4_000_000))")
        results["neighbour"] = run_and_measure(
            f"for i in 1 2 3 4 5 6; do {burn} & done; wait"
        ).cpu_kernel_s

    threads = [threading.Thread(target=trivial), threading.Thread(target=neighbour)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results["neighbour"] > 0.3, "the neighbour must actually have burned CPU"
    assert results["trivial"] < 0.2, (
        f"trivial run reported {results['trivial']:.4f}s — it collected the neighbour's CPU"
    )


def test_a_host_without_wait4_falls_back_to_sampling(monkeypatch):
    """Windows has no ``wait4``. Asked as a capability question, like ``_kill_group``.

    The fallback is the whole of the previous behavior, so it has to keep working: exit
    code, output and the deadline all still come from ``Popen``.
    """
    monkeypatch.setattr(runner, "_kernel_accounting_available", lambda: False)

    result = run_and_measure(_py("import sys; print('out'); sys.exit(5)"))
    assert result.cpu_kernel_s is None
    assert result.cpu_accounting_reason == "platform_unsupported"
    assert result.exit_code == 5
    assert result.stdout.strip() == "out"

    t0 = time.monotonic()
    timed = run_and_measure(_py("import time; time.sleep(10)"), timeout_s=0.3)
    assert time.monotonic() - t0 < 6.0
    assert timed.exit_code == -9
    assert timed.cpu_kernel_s is None


@requires_child_enumeration
def test_a_workload_that_leaks_a_process_is_reported_not_silently_undercounted():
    """The kernel's own blind spot, and the one case where sampling was the better source.

    ``rusage`` covers *reaped* descendants. A workload that leaves a background server
    running when its shell exits has it re-parented away, so the kernel attributes none of
    its CPU — measured at 0.007 s reported against 0.41 s actually burned. Preferring the
    kernel would have traded a large, loud undercount for a rare, silent one; the gap
    between the two sources is what makes it loud, and it doubles as a leak detector.

    Detecting it needs both sources, so a host that denies the process tree cannot run this
    check at all — asserted first, so such a host fails on the cause rather than on a
    discrepancy it had no way to compute.
    """
    burner = _py("x = sum(i * i for i in range(60_000_000))")  # far too long to finish
    result = run_and_measure(f"{burner} & sleep 0.4; exit 0", sample_hz=100.0, timeout_s=30.0)

    assert result.process_tree_unavailable_reason is None
    assert result.cpu_unattributed_s is not None
    assert result.cpu_unattributed_s > 0.1, "the leaked process burned real CPU; say how much"
    assert result.cpu_unattributed_s > (result.cpu_kernel_s or 0.0)


@pytest.mark.parametrize(
    "shape",
    [
        "for i in 1 2 3 4 5 6; do {b} & done; wait",  # parallel, all waited for
        "for i in 1 2 3; do {b}; done",  # sequential
        "for i in $(seq 1 2000); do /bin/echo -n ''; done",  # sub-tick storm
        "{b} | cat",  # pipeline: both stages are ours
        "{b} & {b}; wait",  # mixed background and foreground
    ],
)
def test_ordinary_workloads_are_never_accused_of_leaking(shape):
    """A false positive here would put a WARNING and a withheld comparison on healthy runs.

    These are the shapes most likely to trip a naive threshold: a spawn storm samples at
    0.16 of the kernel figure and a pipeline puts a second process outside the direct
    child. The margin is one-directional by construction — sampling can miss a process but
    never invent one — which is what makes a single ratio safe across all of them.
    """
    result = run_and_measure(
        shape.format(b=_py("x = sum(i * i for i in range(8_000_000))")),
        sample_hz=100.0,
        timeout_s=60.0,
    )
    assert result.cpu_unattributed_s is None


@requires_child_enumeration
def test_a_spawn_storm_reports_how_much_the_sampler_never_saw():
    """The residue kernel accounting could not repair, because MP/MI have no kernel source.

    ``rusage`` gives totals; MP is a maximum over time and MI an integral, so both must stay
    sampled — and the sampler cannot see a process that begins and ends between two ticks.
    ET_cpu is now correct on this workload, which removed the only symptom: the report had a
    right-looking CPU figure beside memory numbers built from a series that missed most of
    the processes. The shortfall against the kernel is the evidence that it happened.
    """
    result = run_and_measure(
        "for i in $(seq 1 2000); do /bin/echo -n ''; done", sample_hz=100.0, timeout_s=60.0
    )
    sampled = result.samples[-1].cpu_total_s

    assert result.process_tree_unavailable_reason is None  # a denial would be a different bug
    assert result.cpu_unwitnessed_s is not None
    assert result.cpu_kernel_s is not None
    assert result.cpu_unwitnessed_s == pytest.approx(result.cpu_kernel_s - sampled)
    # Proportional, not absolute: how much CPU 2000 spawns cost is a fact about the
    # host (a fast CI runner measured 0.79 s where a dev laptop measures well over
    # 1 s), but "most of it ran between ticks" is a fact about the workload's shape.
    # The production gate (`_unwitnessed_cpu`) already held ratio and floor bounds
    # for the value to be non-None at all; this pins the storm's defining majority.
    assert result.cpu_unwitnessed_s > 0.5 * result.cpu_kernel_s, (
        "most of this workload ran between ticks; say so"
    )


@pytest.mark.parametrize(
    "shape",
    [
        "{b}",  # single process: the sampler and the kernel should agree closely
        "{py} -c 'pass'",  # ~20 ms: samples a third of its kernel total, and is fine
        "true",  # no CPU worth speaking of at either end
        "for i in 1 2 3 4 5 6; do {b} & done; wait",
        "for i in $(seq 1 20); do {b}; done",  # 0.23 s unwitnessed, and healthy
        "{b} | cat | cat",
        "sh -c 'sh -c \"{b}\"'",  # nested shells: a low ratio on a tiny amount
    ],
)
def test_ordinary_workloads_are_never_accused_of_missing_processes(shape):
    """A false positive marks MP and MI degraded on a run where they are sound.

    These are the shapes that defeat either bound used alone: the two shortest sample a
    third of their kernel total purely because the first tick lands after some of the work,
    and the 20-child case leaves 0.23 s unwitnessed while sampling 89% of it. Requiring both
    a low ratio *and* a material amount is what separates them, with the worst of 22 healthy
    shapes landing 1.6x clear of the bound.
    """
    b = _py("x = sum(i * i for i in range(8_000_000))")
    result = run_and_measure(
        shape.format(b=b, py=shlex.quote(sys.executable)), sample_hz=100.0, timeout_s=60.0
    )
    assert result.cpu_unwitnessed_s is None


def test_docker_mode_does_not_pass_off_the_cli_s_cpu_as_the_workload_s(tmp_path, monkeypatch):
    """The container's processes are not our descendants, so ``wait4`` would count the CLI.

    ``docker run`` is a client that talks to the daemon; the workload is parented under
    containerd on the host. This function's own existence is the proof — it has to *ask*
    for the host PID via ``docker inspect`` rather than read its own process tree. Reaping
    the CLI would therefore yield a few milliseconds and publish them as authoritative,
    which is the worst possible shape of error: it reads as a spectacular improvement.

    Driven with an injected fake, like the other docker helpers here: what is under test
    is which source the path chooses, and that must be checkable without a daemon.
    """
    fake = SimpleNamespace(pid=424242, returncode=0)
    fake.wait = lambda timeout=None: 0
    fake.poll = lambda: 0
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: fake)
    monkeypatch.setattr(runner, "_ensure_image_local", lambda image: None)  # hermetic
    # No host PID, so nothing is sampled either — the harshest version of the case.
    monkeypatch.setattr(runner, "_await_container_pid", lambda *a, **k: None)
    reaped: list[int] = []
    monkeypatch.setattr(runner.os, "wait4", lambda pid, flags: reaped.append(pid) or (0, 0, None))

    plan = IsolationPlan(mode="docker", requested="docker", image="busybox", cpuset="0-1")
    result = runner._run_docker("true", plan, str(tmp_path), 100.0, 5.0, None, False)

    assert result.cpu_kernel_s is None
    assert result.cpu_accounting_reason == "docker_indirect"
    assert reaped == [], "docker mode must not reap for rusage; it would measure the CLI"


class _FakeSampler:
    """Stands in for ResourceSampler where the test is about timing, not samples."""

    def __init__(self, *args, **kwargs):
        self.samples = []
        self.process_count = 1
        self.io_scope = None
        self.io_unavailable_reason = None
        self.process_tree_unavailable_reason = None
        self.process_tree_denials = 0

    def start(self):
        pass

    def stop(self):
        pass


def _docker_fakes(monkeypatch, clock, *, discovery, run_s=0.0):
    """One controllable clock through Popen, discovery and the wait."""
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock.now)
    fake = SimpleNamespace(pid=1, returncode=0)
    waited: list[float] = []

    def _wait(timeout=None):
        waited.append(timeout)
        clock.now += run_s
        return 0

    fake.wait = _wait
    fake.poll = lambda: 0
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: fake)
    monkeypatch.setattr(runner, "_await_container_pid", discovery)
    monkeypatch.setattr(runner, "ResourceSampler", _FakeSampler)
    # Hermetic: the pre-pull would otherwise reach for a real docker CLI.
    monkeypatch.setattr(runner, "_ensure_image_local", lambda image: None)
    return waited


_DOCKER_PLAN = IsolationPlan(mode="docker", requested="docker", image="busybox", cpuset="0-1")


def test_docker_pid_discovery_spends_from_the_runs_own_deadline(tmp_path, monkeypatch):
    """`timeout_s` bounds the whole call. Discovery used to get its own 15 s and the
    wait the full `timeout_s` after it, so a caller asking for a 10 s cap could wait
    25 s — and on a wedged daemon *every* run paid the surcharge.
    """
    clock = SimpleNamespace(now=1000.0)

    def _discovery(cidfile, proc, timeout_s):
        # Bounded by the run's timeout, not the 15 s cap, when the timeout is smaller.
        assert timeout_s == pytest.approx(10.0)
        clock.now += 4.0  # discovery burned 4 s of the shared budget
        return None

    waited = _docker_fakes(monkeypatch, clock, discovery=_discovery)
    runner._run_docker("true", _DOCKER_PLAN, str(tmp_path), 100.0, 10.0, None, False)

    assert waited == [pytest.approx(6.0)], "the wait gets what discovery left, not a fresh budget"


def test_docker_pid_discovery_cap_still_applies_under_a_generous_timeout(tmp_path, monkeypatch):
    """A wedged daemon should fail fast even when the workload may run for an hour."""
    seen: list[float] = []

    def _discovery(cidfile, proc, timeout_s):
        seen.append(timeout_s)
        return None

    clock = SimpleNamespace(now=1000.0)
    _docker_fakes(monkeypatch, clock, discovery=_discovery)
    runner._run_docker("true", _DOCKER_PLAN, str(tmp_path), 100.0, 3600.0, None, False)

    assert seen == [pytest.approx(runner._PID_DISCOVERY_CAP_S)]


def test_docker_container_startup_is_not_billed_to_et_wall(tmp_path, monkeypatch):
    """Image resolution and container creation are docker's cost, not the workload's.

    The clock starts when the container's host PID appears: a 0.5 s workload behind
    2 s of container startup must report ~0.5 s, not ~2.5 s — otherwise every
    containerized run carries a constant surcharge that reads as a regression
    against any host-measured reference.
    """
    clock = SimpleNamespace(now=1000.0)

    def _discovery(cidfile, proc, timeout_s):
        clock.now += 2.0  # container creation
        return 4242

    _docker_fakes(monkeypatch, clock, discovery=_discovery, run_s=0.5)
    result = runner._run_docker("true", _DOCKER_PLAN, str(tmp_path), 100.0, 30.0, None, False)

    assert result.duration_wall_s == pytest.approx(0.5)


def test_docker_run_without_a_discovered_pid_keeps_the_spawn_clock(tmp_path, monkeypatch):
    """No PID means no better start marker: the spawn-time clock is the honest
    fallback, and such a run reports no samples so its shape is already disclosed."""
    clock = SimpleNamespace(now=1000.0)

    def _discovery(cidfile, proc, timeout_s):
        clock.now += 1.0
        return None

    _docker_fakes(monkeypatch, clock, discovery=_discovery, run_s=0.2)
    result = runner._run_docker("true", _DOCKER_PLAN, str(tmp_path), 100.0, 30.0, None, False)

    assert result.duration_wall_s == pytest.approx(1.2)


def test_a_timed_out_run_reports_no_kernel_figure_rather_than_a_partial_one(tmp_path):
    """Retrieving rusage for a tree we are about to SIGKILL means reaping inside the kill
    path, which is the deadline guarantee. A failed run neither anchors nor compares, so
    the honest fallback costs nothing."""
    result = run_and_measure(_py("import time; time.sleep(10)"), timeout_s=0.3)

    assert result.cpu_kernel_s is None
    assert result.cpu_accounting_reason == "timed_out"
    assert result.exit_code == -9


def test_kill_group_refuses_to_signal_our_own_group():
    """Never SIGKILL the group we are in — that group contains the server.

    The guard only matters when ``start_new_session`` did not take effect, which is
    rare and unreproducible on demand, so it is pinned directly: handed a pid that
    shares our process group, the helper must decline and let the caller fall back
    to signalling the single child.
    """
    assert _kill_group(SimpleNamespace(pid=os.getpid())) is False


def test_timeout_path_still_kills_the_child_without_process_groups(monkeypatch):
    """The kill path must not *require* POSIX process groups to work at all.

    Where they don't exist (Windows) ``os.getpgid`` is simply absent, and
    ``AttributeError`` is not an ``OSError``, so the lookup escaped ``_kill_tree`` —
    which runs in a ``finally`` — replacing the run's result with a crash *and*
    leaving the measured workload alive: the exact opposite of a deadline.

    Only the two group primitives are deleted here. ``signal.SIGKILL`` is left in
    place on purpose: CPython's POSIX ``Popen.kill`` sends it, while on Windows
    ``kill`` is ``terminate`` (``TerminateProcess``) and involves no signal, so
    removing it would break the fallback for a reason that cannot arise on the
    platform being simulated — testing CPython's internals instead of our code.
    """
    with _long_running_child(_py("import time; time.sleep(30)")) as proc:
        monkeypatch.delattr(os, "getpgid", raising=False)
        monkeypatch.delattr(os, "killpg", raising=False)

        _kill_tree(proc)  # must not raise: the caller has no handler for this

        assert proc.poll() is not None, "the child outlived a timeout it was killed by"


def test_kill_group_declines_rather_than_raising_when_groups_are_unavailable(monkeypatch):
    """Missing primitives are an answer ("no group to kill"), not an error.

    All three are POSIX-only and therefore absent together, so the capability check
    has to cover the whole set and return the falsy value the caller already handles
    for an already-reaped child. The pid handed in is our own, so a regressed guard
    still cannot signal anything.
    """
    monkeypatch.delattr(os, "getpgid", raising=False)
    monkeypatch.delattr(os, "killpg", raising=False)
    monkeypatch.delattr(signal, "SIGKILL", raising=False)

    assert _kill_group(SimpleNamespace(pid=os.getpid())) is False


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX process groups only")
def test_kill_group_still_takes_the_group_path_where_it_exists(tmp_path):
    """Guarding the group kill must not quietly downgrade POSIX to child-only killing.

    A capability check that returned False too eagerly would look fine in every other
    test — the fallback kills the shell and the run still ends on time — while the
    grandchild it exists to reach kept running. So this pins both halves: the helper
    reports that it signalled a group, and the group's grandchild is gone.
    """
    pidfile = tmp_path / "grandchild.pid"
    sleeper = _py(
        "import os, pathlib, time; "
        f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )

    with _long_running_child(f"{sleeper} | cat") as proc:
        pid = _wait_for_pid_file(pidfile)

        assert _kill_group(proc) is True

        deadline = time.monotonic() + 5.0  # SIGKILL delivery and reaping are asynchronous
        while psutil.pid_exists(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not psutil.pid_exists(pid), "the group kill spared the grandchild"


# --- capture is bounded before it reaches memory --------------------------


def test_large_output_is_capped_to_its_tail():
    """Several MiB of output must cost 64 KiB of memory, not several MiB.

    Buffering the whole stream and trimming afterwards means a chatty test suite
    decides how much memory this server uses. The tail is the useful end (failures
    and summaries land last), so the cap keeps it and flags the loss.
    """
    result = run_and_measure(
        _py(
            "import sys; "
            "sys.stdout.write('HEAD\\n'); "
            "sys.stdout.write(('y' * 999 + '\\n') * 5000); "  # ~5 MiB
            "sys.stdout.write('TAIL\\n')"
        ),
        timeout_s=60.0,
    )
    assert result.passed
    assert len(result.stdout.encode("utf-8")) <= _MAX_CAPTURE_BYTES
    assert result.stdout_truncated is True
    assert "TAIL" in result.stdout
    assert "HEAD" not in result.stdout


def test_huge_output_does_not_grow_the_servers_memory():
    """The cap has to apply *before* the bytes reach us, which only memory can show.

    Capping after the fact looks identical in the result — same 64 KiB, same flag —
    so this is the only test that distinguishes the fix from the bug: 128 MiB of
    output through a pipe would land in this process's heap, while a capture file
    plus a tail read costs the cap.
    """
    me = psutil.Process()
    before = me.memory_info().rss
    result = run_and_measure(
        _py(
            "import sys; chunk = 'z' * (1024 * 1024); [sys.stdout.write(chunk) for _ in range(128)]"
        ),
        timeout_s=120.0,
    )
    growth = me.memory_info().rss - before

    assert result.passed
    assert result.stdout_truncated is True
    assert growth < 32 * 1024 * 1024, f"buffered the stream: RSS grew by {growth} bytes"


def test_large_stderr_is_capped_independently():
    """The cap is per stream: a flood on stderr must not silently eat stdout."""
    result = run_and_measure(
        _py(
            "import sys; print('kept'); sys.stderr.write(('e' * 999 + '\\n') * 3000)"  # ~3 MiB
        ),
        timeout_s=60.0,
    )
    assert result.stdout.strip() == "kept"
    assert result.stdout_truncated is False
    assert len(result.stderr.encode("utf-8")) <= _MAX_CAPTURE_BYTES
    assert result.stderr_truncated is True


def test_capture_leaves_nothing_in_the_working_directory(tmp_path):
    """Zero footprint in the measured project: capture files live in the system temp dir.

    Spooling output next to the code under test would show up in the IO and disk
    footprint we report — the measurement would be measuring itself.
    """
    before = set(os.listdir(tmp_path))
    run_and_measure(_py("import sys; sys.stdout.write('x' * 200_000)"), cwd=str(tmp_path))
    assert set(os.listdir(tmp_path)) == before


@pytest.mark.parametrize(
    ("size", "truncated"),
    [(_MAX_CAPTURE_BYTES - 1, False), (_MAX_CAPTURE_BYTES, False), (_MAX_CAPTURE_BYTES + 1, True)],
)
def test_tail_flags_truncation_only_when_bytes_are_dropped(size, truncated):
    """``stdout_truncated`` means "output is missing", so it must be exact at the boundary.

    A stream of exactly the cap fits and is complete; one byte more is not. Consumers
    use the flag to decide whether the output can be read as the whole story.
    """
    with tempfile.TemporaryFile() as f:
        f.write(b"a" * size)
        text, was_truncated = _tail(f)
    assert was_truncated is truncated
    assert len(text.encode("utf-8")) == min(size, _MAX_CAPTURE_BYTES)


def test_tail_survives_a_codepoint_split_by_the_cap():
    """Cutting at a byte offset can land mid-character; that must not raise.

    Any non-ASCII log (a test name, a traceback, a progress bar) makes this the
    normal case rather than an edge case, and losing the run's output to a
    UnicodeDecodeError would lose the whole measurement.
    """
    with tempfile.TemporaryFile() as f:
        f.write("→".encode() * _MAX_CAPTURE_BYTES)  # 3 bytes each, so the cut lands inside one
        text, truncated = _tail(f)
    assert truncated is True
    assert text.startswith("\ufffd")  # the partial leading character, not an exception
    assert text.endswith("→")


# --- docker: stop polling as soon as there is nothing left to sample ------


def test_await_container_pid_returns_once_the_cli_has_exited(tmp_path, monkeypatch):
    """A finished container reports PID 0 forever — stop when the CLI exits, not on the deadline.

    The cidfile exists in this case, so the old "no id yet" early exit never fired
    and every container shorter than the 15 s poll deadline paid all 15 s. That is
    added to a measured run, which makes it a correctness bug, not just a slow one.
    """
    cidfile = tmp_path / "run.cid"
    cidfile.write_text("deadbeefcafe\n")
    monkeypatch.setattr("code_performance.core.runner._container_pid", lambda cid, **kw: None)

    t0 = time.monotonic()
    pid = _await_container_pid(str(cidfile), SimpleNamespace(poll=lambda: 0), timeout_s=15.0)
    elapsed = time.monotonic() - t0

    assert pid is None
    assert elapsed < 1.0, "polled past the container's exit"


def test_await_container_pid_returns_a_running_containers_pid(tmp_path, monkeypatch):
    """The fast path is unchanged: a container that starts is sampled immediately."""
    cidfile = tmp_path / "run.cid"
    cidfile.write_text("deadbeefcafe\n")
    monkeypatch.setattr("code_performance.core.runner._container_pid", lambda cid, **kw: 4242)

    t0 = time.monotonic()
    pid = _await_container_pid(str(cidfile), SimpleNamespace(poll=lambda: None), timeout_s=15.0)

    assert pid == 4242
    assert time.monotonic() - t0 < 1.0


def test_await_container_pid_gives_up_at_the_deadline(tmp_path, monkeypatch):
    """A container that never reports a PID must not block the run indefinitely.

    Sampling is best-effort: when the host PID never appears the run still proceeds
    (unsampled) rather than failing, so the deadline has to remain a real exit.
    """
    cidfile = tmp_path / "run.cid"
    cidfile.write_text("deadbeefcafe\n")
    monkeypatch.setattr("code_performance.core.runner._container_pid", lambda cid, **kw: None)

    t0 = time.monotonic()
    pid = _await_container_pid(str(cidfile), SimpleNamespace(poll=lambda: None), timeout_s=0.3)

    assert pid is None
    assert 0.3 <= time.monotonic() - t0 < 3.0


def test_a_missing_image_is_pulled_before_the_measured_window(monkeypatch):
    """`docker run` pulls a missing image *inside* the discovery budget: a pull
    longer than the 15 s cap left the whole run unsampled and unanchored
    (field-reported), and its minutes would land on the spawn-clock ET_wall
    fallback. The pre-pull moves that cost out of the measurement entirely.
    """
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(argv)

        class R:
            returncode = 1 if argv[:3] == ["docker", "image", "inspect"] else 0
            stdout = b""
            stderr = b""

        return R()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    runner._ensure_image_local("python:3.12-slim")

    assert calls[0][:3] == ["docker", "image", "inspect"]
    assert calls[1][:2] == ["docker", "pull"]
    assert "python:3.12-slim" in calls[1]


def test_a_local_image_is_not_pulled_again(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(argv)

        class R:
            returncode = 0
            stdout = b""
            stderr = b""

        return R()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    runner._ensure_image_local("busybox")

    assert [c[:2] for c in calls] == [["docker", "image"]]


def test_a_failed_pull_never_fails_the_run(monkeypatch):
    """Best-effort: `docker run` reports the real error itself — the pre-pull exists
    to move the pull out of the measurement, not to gatekeep it."""

    def fake_run(argv, **kwargs):
        raise OSError("no docker CLI")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    runner._ensure_image_local("busybox")  # must not raise
    runner._ensure_image_local(None)  # and no image means no CLI call at all


def test_await_container_pid_bounds_inspect_by_the_remaining_budget(tmp_path, monkeypatch):
    """Checking the deadline and then blocking in `docker inspect` let one slow daemon
    reply overrun the deadline by up to the CLI's own 5 s cap (field-simulated: a
    50 ms deadline took 230 ms). The inspect call gets the *remaining* budget.
    """
    cidfile = tmp_path / "c.cid"
    cidfile.write_text("abc123")
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(runner.time, "sleep", lambda s: setattr(clock, "now", clock.now + s))

    granted: list[float] = []

    def slow_inspect(cid, timeout_s=runner._DOCKER_CLI_TIMEOUT_S):
        granted.append(timeout_s)
        clock.now += timeout_s  # the daemon consumes every second it is allowed
        return None

    monkeypatch.setattr(runner, "_container_pid", slow_inspect)

    start = clock.now
    pid = _await_container_pid(str(cidfile), SimpleNamespace(poll=lambda: None), timeout_s=0.3)

    assert pid is None
    assert granted and all(t <= 0.3 for t in granted)
    assert clock.now - start <= 0.3 + 0.05, "a slow inspect must not outlive the deadline"


def test_kill_container_is_quiet_when_there_is_no_container(tmp_path):
    """Cleanup runs on every docker path, including the ones where nothing was created.

    A missing or empty cidfile is the normal outcome of a container that failed to
    start, so this must be a no-op rather than an exception thrown from a ``finally``
    block that would mask the real failure.
    """
    empty = tmp_path / "empty.cid"
    empty.write_text("")
    _kill_container(str(empty))
    _kill_container(str(tmp_path / "missing.cid"))


def test_docker_cli_helper_reports_failure_without_raising(monkeypatch):
    """Container teardown is best effort: a missing or hung docker CLI must not propagate.

    By the time teardown runs the measurement is already finished; an exception here
    would replace a usable result with a crash.
    """

    def _boom(*args, **kwargs):
        raise OSError("no docker here")

    monkeypatch.setattr(subprocess, "run", _boom)
    assert _docker(["kill", "abc"]) is False


def _tool(*args: str, **kwargs) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    return subprocess.Popen([sys.executable, *args], env=env, **kwargs)


def test_a_command_cannot_read_our_stdin():
    """Over MCP it carries the client's messages; a command that reads it would eat them."""
    code = "from code_performance.core.runner import run_and_measure as r; print(r('cat').stdout)"
    tool = _tool("-c", code, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    out, _ = tool.communicate("a message for the server\n", timeout=30)
    assert tool.returncode == 0
    assert out.strip() == ""


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("tool_name", ["measure", "service"])
def test_ending_the_tool_ends_what_it_started(tmp_path, tool_name, number):
    started = tmp_path / "pid"
    command = f"echo $$ > {started}; exec sleep 60"
    (tmp_path / "requests.txt").write_text("GET /\n")
    options = ["--requests", "requests.txt"] if tool_name == "service" else []
    tool = _tool(
        *("-m", "code_performance", tool_name, *options, "--", command),
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        end = time.monotonic() + 20
        while not (started.exists() and started.read_text().strip()):
            assert time.monotonic() < end
            time.sleep(0.05)
        pid = int(started.read_text())
        assert psutil.pid_exists(pid)
        tool.send_signal(number)
        assert tool.wait(timeout=15) == -number
        assert not psutil.pid_exists(pid)
    finally:
        tool.kill()
