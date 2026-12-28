"""Subprocess runner that wraps a workload command in resource sampling.

This is the integration point with the LLM's *existing* test loop: the caller
passes the command they already run for tests (e.g. ``pytest``,
``npm test``, ``go test ./...``), we run it, sample it, and return both the
raw outcome and the time series for downstream analysis.

Optional isolation (see ``sandbox.py``) reduces measurement variance:
- ``cpuset`` pins the process tree to fixed logical CPUs via ``sched_setaffinity``
  (a child ``preexec_fn``); the sampler is unchanged because affinity is inherited.
- ``docker`` runs the command in a core-pinned container; we sample the
  container's process **on the host** (Linux only), so the same sampler applies.

CPU time comes from the kernel where the platform offers it, not from the sampler. The
sampler watches a process tree at a finite rate and therefore cannot see a process that
is born and reaped between two ticks; a spawn-heavy workload is mostly such processes,
and one measured here reported 16% of its true CPU with nothing in the report to say so.
``os.wait4`` returns the exact ``rusage`` of the child and its reaped descendants for
free, at the moment we were going to reap it anyway. It is still a lower bound — see
``_wait_kernel`` — but a far tighter one, and the residual gap is the same ``setsid``
escape the deadline already documents below. Everything time-resolved (peak memory, the
memory integral, the energy model) still comes from the sampler, because the kernel
gives a total and not a curve.

Two properties hold for every path here, because a measurement tool that leaks
processes or memory is worse than no measurement at all: the timeout is a real
deadline, and captured output is bounded no matter how noisy the workload is.

How much of the tree that deadline reaches depends on what the platform offers.
Where POSIX process groups exist the child is given one of its own and the whole
group — or the whole container — dies with the timeout, the one gap being a
workload that calls ``setsid`` itself and so leaves the group we would signal.
Elsewhere (Windows, which is untested and unsupported) there is no group to
signal and only the direct child is terminated, so processes it spawned can
outlive the run. The deadline itself holds to within a bounded grace: we stop
waiting at the deadline and spend at most ``_KILL_GRACE_S`` confirming the kill —
the one residue being a process the kernel itself declines to end promptly
(uninterruptible sleep on a hung mount survives SIGKILL, and waiting it out
would trade a bounded deadline for an unbounded one).
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO

from .collector import DEFAULT_SAMPLE_HZ, ResourceSampler, _cpu_scale
from .rapl import make_reader
from .sandbox import IsolationPlan
from .types import RunResult

_MAX_CAPTURE_BYTES = 64 * 1024  # cap captured stdout/stderr to keep reports light
_KILL_GRACE_S = 5.0  # bound on what cleaning up after a timeout may add to the run
_DOCKER_CLI_TIMEOUT_S = 5.0  # the run is already over; a slow daemon must not extend it
# Cap on waiting for the container's host PID to appear — long enough for container
# creation on a loaded host, short enough that a wedged daemon fails fast. Always
# clamped to the run's overall `timeout_s` deadline, never added on top of it.
_PID_DISCOVERY_CAP_S = 15.0
# Cap on pre-pulling a missing image. Outside the measured window on purpose — a pull
# is docker's cost, not the workload's — so it is bounded by its own generous ceiling
# rather than the run's `timeout_s`: registries are slow in ways workloads are not.
_IMAGE_PULL_CAP_S = 600.0

# Backoff for the WNOHANG reap loop. `os.wait4` has no timeout, so the deadline has to
# come from polling. The cap bounds two things at once: how late we notice the deadline,
# and how much of ET_wall is our own polling latency rather than the workload. 5 ms is a
# tenth of what `Popen.wait(timeout=...)` settles on, so the deadline and the wall-clock
# figure both get sharper, at a few hundred cheap wakeups per second of run.
_REAP_POLL_MIN_S = 0.0005
_REAP_POLL_MAX_S = 0.005

# When the sampled CPU total exceeds the kernel's by more than this, some process ran that
# was never reaped and the kernel figure is missing it. Measured margins on this host: an
# ordinary reaped workload samples at 0.16-0.98 of the kernel figure and never above it,
# while a workload that leaves a background process running samples at 58x. The absolute
# floor keeps sub-100ms runs, where both numbers are mostly startup noise, out of it.
_UNREAPED_RATIO = 1.25
_UNREAPED_FLOOR_S = 0.05

# The inverse test: the sampler witnessing far *less* CPU than the kernel counted is direct
# evidence it never saw some processes at all — and a sampler that missed them for CPU
# missed their memory too, which no kernel counter can give back.
#
# Both bounds are needed, because neither separates alone (22 healthy and 6 degraded shapes,
# 5 trials each, 20-500 Hz):
#   ratio alone  — a trivial single-process run scores 0.44, `git status` 0.42 and a nested
#                  shell 0.32, as low as a 3000-process storm, because all are ~20 ms long
#                  and the sampler's first tick lands after some of the work;
#   amount alone — 60 sequential children leave 0.63 s unwitnessed while sampling 90% of the
#                  work perfectly well, and a 50-process storm leaves only 0.06 s.
# Together, at these values: worst healthy shape that clears the floor scores 0.641 (1.60x
# above the bound; 0.694 excluding runs already flagged `resolution_limited`), and the worst
# genuine case caught scores 0.167 (2.40x below it).
#
# Deliberately not tightened further. One real shape sits above the bound — a long run made
# of *parallel* sub-tick processes holding memory (60 batches of 8, MP 339 MB against 442 MB
# truth) scores 0.533 — but the worst healthy observation is 0.641, so catching it means a
# threshold with 1.2x of room on both sides. A detector that fires on ordinary short parallel
# bursts costs more than the case it buys: it withholds nothing, but a flag that cries wolf
# is read as noise on the runs where it is right. Left as a known limitation instead.
_UNWITNESSED_RATIO = 0.40
_UNWITNESSED_FLOOR_S = 0.03


def _tail(stream: IO[bytes], limit: int = _MAX_CAPTURE_BYTES) -> tuple[str, bool]:
    """Read at most the last ``limit`` bytes of a capture file.

    Seeking from the end keeps the most recent (and usually most relevant) output
    while never holding more than ``limit`` in memory — a runaway test can emit
    gigabytes, and this server has to survive it. A tail can start mid-codepoint,
    hence the replacing decode.
    """
    try:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - limit))
        data = stream.read()
    except OSError:
        return "", False
    return data.decode("utf-8", errors="replace"), size > limit


def run_and_measure(
    command: str,
    cwd: str | None = None,
    sample_hz: float = DEFAULT_SAMPLE_HZ,
    timeout_s: float = 600.0,
    env: dict[str, str] | None = None,
    plan: IsolationPlan | None = None,
    io: bool = False,
) -> RunResult:
    """Run ``command`` under a shell, sampling its process tree until exit.

    ``plan`` selects optional isolation; the default (``None`` / ``none``) is the
    plain measured subprocess and is byte-for-byte the previous behavior. ``io``
    additionally samples cumulative IO counters (opt-in; see ``io.py``).
    """
    if plan is not None and plan.mode == "docker":
        return _run_docker(command, plan, cwd, sample_hz, timeout_s, env, io)
    return _run_subprocess(command, cwd, sample_hz, timeout_s, env, plan, io)


def _affinity_preexec(plan: IsolationPlan | None):
    """A ``preexec_fn`` that pins the child (and its tree) to the plan's CPUs."""
    if plan is None or plan.mode != "cpuset" or not plan.cores:
        return None
    cores = set(plan.cores)

    def _pin() -> None:  # runs in the child between fork and exec
        os.sched_setaffinity(0, cores)  # type: ignore[attr-defined]

    return _pin


def _kill_group(proc: subprocess.Popen) -> bool:
    """SIGKILL the child's process group; False if it has none or it is already gone.

    ``start_new_session`` should have given the child a group of its own. If that
    ever fails it shares ours, and signalling that group would take the server down
    with the workload — so we check rather than trust.

    Group signalling is a POSIX capability, so we ask whether the primitives exist
    rather than which platform we are on: "no group to kill" is a normal answer here
    (an already-reaped child gives it too), and the caller's single-child fallback is
    the right response to all of these. On Windows ``start_new_session`` is silently
    ignored, so the group we would signal never existed in the first place.
    """
    if not (hasattr(os, "getpgid") and hasattr(os, "killpg") and hasattr(signal, "SIGKILL")):
        return False
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        return False  # already reaped
    if pgid == os.getpgid(0):
        return False
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        return False
    return True


# How to stop each command that is running now, by PID. They run in sessions of their own, so
# a signal that ends this process doesn't reach them: see ``stop_commands_on_signals``.
RUNNING: dict[int, Callable[[], None]] = {}


def stop_commands_on_signals() -> None:
    """Stop the running commands before SIGTERM or SIGHUP ends this process."""

    def stop(number, _frame) -> None:
        for stop_one in list(RUNNING.values()):
            with contextlib.suppress(Exception):
                stop_one()
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)

    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        # Ignored means the caller wants this process to survive it, as with `nohup`.
        if number is not None and signal.getsignal(number) is not signal.SIG_IGN:
            signal.signal(number, stop)


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill a timed-out child *and everything it spawned*, bounded by ``_KILL_GRACE_S``.

    Signalling only the shell leaves grandchildren — pipeline members, background
    jobs, test workers — running, so the timeout stops being a deadline: the
    workload keeps burning the CPUs we just measured, and keeps writing into the
    capture files we are about to read.

    Where there is no process group to signal, killing the direct child is the whole
    of what we can honestly do: ``Popen.kill`` is the platform's own terminate, and
    reimplementing tree semantics per platform would be a second, untested killer on
    a path that only runs when something has already gone wrong.
    """
    if not _kill_group(proc):
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_KILL_GRACE_S)


def _kernel_accounting_available() -> bool:
    """Whether this host can tell us the exact CPU of a child and its descendants.

    Asked as a capability question rather than a platform one, in the style of
    ``_kill_group``: ``os.wait4`` is the POSIX primitive, and Windows simply does not
    have it. A host without it falls back to the sampled series, which is what every
    host used before.
    """
    return hasattr(os, "wait4") and hasattr(os, "waitstatus_to_exitcode")


def _wait_kernel(proc: subprocess.Popen, timeout_s: float) -> tuple[bool, float | None, str | None]:
    """Reap the child ourselves so its kernel CPU accounting comes back with it.

    Returns ``(timed_out, cpu_seconds, reason)``; ``reason`` names why the CPU figure
    is missing when it is. ``os.wait4`` hands over the ``rusage`` of the
    child *and every descendant it waited for*, which is the whole point: sampling a
    process tree at 100 Hz cannot see a process that lives and dies between two ticks,
    and a spawn-heavy workload is mostly such processes. The kernel counted them all.

    ``getrusage(RUSAGE_CHILDREN)`` would give the same figure by subtraction, but it is
    process-global and cumulative, so a *concurrent* ``measure`` call in this server
    lands inside the window and inflates the answer. Measured, not assumed: a trivial
    workload came back at 0.69 CPU-seconds that way, against 0.02 with ``wait4``.

    ``Popen`` never learns about a child it did not reap, so ``returncode`` is assigned
    here. That is not bookkeeping tidiness: ``Popen.wait()`` on an already-reaped child
    cannot retrieve a status that no longer exists and reports exit **0**, so a failing
    test would be reported as having passed. Setting it also short-circuits ``poll()``
    and ``wait()``, and keeps ``__del__`` from warning that the child is still running.
    """
    deadline = time.monotonic() + timeout_s
    delay = _REAP_POLL_MIN_S
    while True:
        try:
            pid, status, usage = os.wait4(proc.pid, os.WNOHANG)  # type: ignore[attr-defined]
        except ChildProcessError:
            # Reaped by someone else (a stray SIGCHLD handler, or `Popen` on an unwind).
            # The status is gone with it — and an irretrievable status must read as a
            # *failure*, not a pass: left alone, the `poll()` on the unwind path hits
            # ECHILD and `Popen` reports exit **0**, so a workload that failed would
            # sail through the correctness gate and could anchor a write-once baseline
            # as "what passing looked like". −1 is the same "no exit status" convention
            # `_result` already uses for a child that never reported one.
            proc.returncode = -1
            return False, None, "child_already_reaped"
        except OSError:
            # Not the reaped-elsewhere case: the child may well still be alive, so the
            # returncode is left for the kill path in `_run_subprocess`'s `finally` to
            # settle, and the reason says what actually happened instead of borrowing
            # the reaped label.
            return False, None, "wait_failed"
        if pid != 0:
            proc.returncode = os.waitstatus_to_exitcode(status)
            return False, max(usage.ru_utime + usage.ru_stime, 0.0), None
        now = time.monotonic()
        if now >= deadline:
            return True, None, None
        time.sleep(min(delay, _REAP_POLL_MAX_S, deadline - now))
        delay *= 2


def _unattributed_cpu(kernel_s: float | None, samples: list) -> float | None:
    """CPU the sampler watched happen that the kernel will never attribute to us.

    The two sources have mirror-image blind spots. Sampling misses processes that live and
    die between ticks, which is why the kernel is authoritative. The kernel misses
    processes that were never *reaped* — a workload that leaves a background server or
    worker running when the shell exits, which gets re-parented away. Sampling watched
    that process the whole time it was alive.

    Preferring the kernel therefore trades a large undercount for a rarer one, and this is
    what stops the rare one from being silent: measured at 58x on a workload that leaves a
    burner running, where the reported figure alone would read 0.007s against 0.41s of real
    CPU. Returns the size of the gap, because it is a usable lower bound on what is
    missing, or None when the two sources agree well enough to have nothing to report.
    """
    if kernel_s is None or not samples:
        return None
    sampled = max(samples[-1].cpu_total_s - samples[0].cpu_total_s, 0.0)
    if sampled > kernel_s * _UNREAPED_RATIO + _UNREAPED_FLOOR_S:
        return sampled - kernel_s
    return None


def _unwitnessed_cpu(kernel_s: float | None, samples: list, denied: bool) -> float | None:
    """CPU the kernel counted that the sampler never observed — hence memory it never saw.

    ``MP`` and ``MI`` cannot be sourced from the kernel: one is a maximum over time and the
    other an integral, and ``rusage`` reports totals. So the sub-tick loss that kernel
    accounting removed from ET_cpu is still fully present in the two memory metrics, where
    it is silent — eight parallel processes that exit quickly report a 267 MB peak against
    441 MB when the same processes are held alive, with nothing in the report to say so.

    This is the evidence that it happened. The comparison is against the sampler's last
    *absolute* reading rather than the first-to-last delta ``compute_metrics`` uses: per-PID
    counters are cumulative from process start, so the absolute reading already contains the
    root's pre-attach CPU. Using the delta instead would charge every short run for a fixed
    startup cost it never lost, and a trivial ``python -c pass`` would look exactly as blind
    as a 3000-process storm.

    Not computed when a read was refused: there the sampler is blind for a different and
    better-named reason, and both denial paths already flag the same two metrics.
    """
    if kernel_s is None or not samples or denied:
        return None
    witnessed = samples[-1].cpu_total_s
    missing = kernel_s - witnessed
    if missing > _UNWITNESSED_FLOOR_S and witnessed < kernel_s * _UNWITNESSED_RATIO:
        return missing
    return None


def _timeout_note(stderr: str, timeout_s: float) -> str:
    """Mark the capture, so a timeout is distinguishable from any other SIGKILL."""
    note = f"[timeout: killed after {timeout_s:g}s]"
    return f"{stderr}\n{note}" if stderr else note


def _run_subprocess(
    command: str,
    cwd: str | None,
    sample_hz: float,
    timeout_s: float,
    env: dict[str, str] | None,
    plan: IsolationPlan | None,
    io: bool = False,
) -> RunResult:
    full_env = os.environ.copy()
    if env:
        full_env.update(env)

    # Capture to temp files rather than pipes: the system temp dir (never the
    # measured project, whose footprint we must not disturb) absorbs output of any
    # size, and unlike a pipe it cannot fill up and deadlock a process we are
    # trying to kill.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        _cpu_scale()  # settled before the command starts, so it can't delay the first sample
        t0 = time.monotonic()
        proc = subprocess.Popen(  # noqa: S602 — user-supplied command is the whole point
            command,
            shell=True,
            cwd=cwd or None,
            # Ours carries the MCP client's messages, and the command would eat them.
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            env=full_env,
            # Own session, hence own process group, which is what makes the timeout
            # enforceable against the whole tree. CPython runs setsid() before
            # preexec_fn, so cpuset pinning below still applies.
            start_new_session=True,
            preexec_fn=_affinity_preexec(plan),  # noqa: PLW1509 — POSIX-only, intended
        )

        RUNNING[proc.pid] = lambda: _kill_tree(proc)
        sampler = ResourceSampler(proc.pid, sample_hz=sample_hz, rapl=make_reader(), io=io)
        sampler.start()

        timed_out = False
        cpu_kernel_s: float | None = None
        cpu_reason: str | None = None
        try:
            if _kernel_accounting_available():
                timed_out, cpu_kernel_s, cpu_reason = _wait_kernel(proc, timeout_s)
                if timed_out:
                    # The rusage of a tree we are about to SIGKILL is retrievable, but
                    # only by reaping inside the kill path — and that path is the
                    # deadline guarantee, which is not worth re-plumbing for a run that
                    # has already failed and will neither anchor nor be compared.
                    cpu_reason = "timed_out"
            else:
                cpu_reason = "platform_unsupported"
                try:
                    proc.wait(timeout=timeout_s)
                except subprocess.TimeoutExpired:
                    timed_out = True
        finally:
            sampler.stop()
            # Timeout or any other unwind, this is where we stop waiting — and so the
            # last point at which the workload can still be stopped by us.
            if proc.poll() is None:
                _kill_tree(proc)
            RUNNING.pop(proc.pid, None)

        duration = time.monotonic() - t0
        stdout, stdout_truncated = _tail(out)
        stderr, stderr_truncated = _tail(err)

    return _result(
        proc.returncode,
        duration,
        sampler,
        stdout,
        _timeout_note(stderr, timeout_s) if timed_out else stderr,
        stdout_truncated,
        stderr_truncated,
        cpu_kernel_s=cpu_kernel_s,
        cpu_accounting_reason=cpu_reason,
    )


def _run_docker(
    command: str,
    plan: IsolationPlan,
    cwd: str | None,
    sample_hz: float,
    timeout_s: float,
    env: dict[str, str] | None,
    io: bool = False,
) -> RunResult:
    """Run the command in a core-pinned container, sampling its host-side PID.

    Linux only (guaranteed by the planner). The project dir is mounted at ``/work``
    and used as the working dir, so relative paths in the command still resolve, and
    ``--rm`` leaves no container behind — nothing is written into the project.

    ``timeout_s`` bounds the **whole** run — one deadline taken before the CLI is
    spawned, shared by PID discovery and the wait. Giving discovery its own budget
    and then the wait the full ``timeout_s`` let the call run up to 15 s past the
    cap the caller asked for.

    The ET_wall clock starts when the container's host PID appears, not when the
    CLI is spawned: image resolution and container creation are docker's cost, not
    the workload's, and they were being billed to every containerized run (and to
    its baseline comparisons on the host path). The residual bias is one discovery
    poll tick (~20 ms), now *under*-counting startup instead of over-counting it by
    the container's whole creation. A container that exits before its PID could be
    discovered keeps the spawn-time clock — with no PID there is no better marker,
    and such a run reports no samples, so its degraded shape is already disclosed.
    """
    # Before the deadline clock starts: a missing image would otherwise be pulled by
    # `docker run` itself, *inside* the discovery budget — a pull longer than the
    # 15 s cap left the whole run unsampled and unanchored (field-reported), and the
    # pull's minutes would land on the spawn-clock ET_wall fallback.
    _ensure_image_local(plan.image)

    workdir = os.path.abspath(cwd or os.getcwd())
    cidfile = tempfile.mktemp(prefix="effmcp-", suffix=".cid")  # noqa: S306 — must not pre-exist
    args = [
        "docker",
        "run",
        "--rm",
        "--cidfile",
        cidfile,
        "--cpuset-cpus",
        plan.cpuset or "",
        "-v",
        f"{workdir}:/work",
        "-w",
        "/work",
    ]
    for key, val in (env or {}).items():
        args += ["-e", f"{key}={val}"]
    args += [plan.image or "", "sh", "-c", command]

    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        t0 = time.monotonic()
        deadline = t0 + timeout_s
        proc = subprocess.Popen(  # noqa: S603 — fixed argv; user command is an sh -c arg
            args,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            start_new_session=True,
        )
        RUNNING[proc.pid] = lambda: (_kill_container(cidfile), _kill_tree(proc))

        # Discovery keeps its own 15 s cap *within* the shared deadline: a wedged
        # daemon should fail fast even under a generous timeout, and a short timeout
        # must not be exceeded waiting for a PID we would have no budget to sample.
        host_pid = _await_container_pid(
            cidfile, proc, timeout_s=min(_PID_DISCOVERY_CAP_S, timeout_s)
        )
        t_start = time.monotonic() if host_pid else t0
        sampler = (
            ResourceSampler(host_pid, sample_hz=sample_hz, rapl=make_reader(), io=io)
            if host_pid
            else None
        )
        if sampler is not None:
            sampler.start()

        timed_out = False
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if sampler is not None:
                sampler.stop()
            if timed_out or proc.poll() is None:
                # `--rm` only removes a container the CLI itself waited on. The moment
                # we stop waiting, killing the CLI detaches us from a container that
                # keeps running on the pinned cores; it has to be stopped by id.
                _kill_container(cidfile)
                _kill_tree(proc)
            RUNNING.pop(proc.pid, None)
            _unlink(cidfile)

        duration = time.monotonic() - t_start
        stdout, stdout_truncated = _tail(out)
        stderr, stderr_truncated = _tail(err)

    if sampler is None:
        sampler = ResourceSampler(os.getpid())  # placeholder; carries no samples
    return _result(
        proc.returncode,
        duration,
        sampler,
        stdout,
        _timeout_note(stderr, timeout_s) if timed_out else stderr,
        stdout_truncated,
        stderr_truncated,
        # Deliberately no kernel accounting here. The container's processes are not our
        # descendants: `docker run` is a client that talks to the daemon, and the
        # workload is parented under containerd on the host — which is exactly why this
        # function has to go and *ask* for the host PID via `docker inspect` instead of
        # reading its own process tree. Reaping the CLI would therefore account for the
        # CLI: a near-zero figure, and the worst possible one to publish as authoritative
        # because it looks like a spectacular improvement. Sampling the container's host
        # PID remains the only measurement that is about the workload.
        cpu_accounting_reason="docker_indirect",
    )


def _ensure_image_local(image: str | None) -> None:
    """Pull ``image`` before the measured window opens, if it is not already local.

    Best-effort and bounded (``_IMAGE_PULL_CAP_S``): on any failure the function
    returns and ``docker run`` reports the real error itself — this exists to move
    the pull *out of the measurement*, not to gatekeep it.
    """
    if not image:
        return
    try:
        probe = subprocess.run(  # noqa: S603,S607 - fixed argv
            ["docker", "image", "inspect", image],
            capture_output=True,
            timeout=_DOCKER_CLI_TIMEOUT_S,
        )
        if probe.returncode == 0:
            return
        subprocess.run(  # noqa: S603,S607 - fixed argv
            ["docker", "pull", image],
            capture_output=True,
            timeout=_IMAGE_PULL_CAP_S,
        )
    except (OSError, subprocess.SubprocessError):
        return


def _await_container_pid(cidfile: str, proc: subprocess.Popen, timeout_s: float) -> int | None:
    """Poll for the container's host PID until it appears, or there is nothing to sample.

    The exit of the ``docker run`` CLI — not the absence of a cidfile — is what says
    the workload is over: a container that has already finished keeps reporting PID
    0, so waiting on the id alone made every short run pay the full deadline before
    it could continue.

    The inspect call inside the loop is bounded by the *remaining* budget, not its
    own flat cap: checking the deadline and then blocking in ``docker inspect`` let
    one slow daemon reply overrun the deadline by up to the CLI timeout
    (field-simulated: a 50 ms deadline took 230 ms; the production ceiling was ~5 s).
    """
    deadline = time.monotonic() + timeout_s
    cid: str | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        if cid is None:
            try:
                cid = Path(cidfile).read_text().strip() or None
            except OSError:
                cid = None
        if cid:
            pid = _container_pid(cid, timeout_s=min(_DOCKER_CLI_TIMEOUT_S, remaining))
            if pid:
                return pid
        if proc.poll() is not None:
            return None
        time.sleep(0.02)


def _container_pid(cid: str, timeout_s: float = _DOCKER_CLI_TIMEOUT_S) -> int | None:
    """The container's host-side PID, or None when it isn't running (docker reports 0)."""
    try:
        out = subprocess.run(  # noqa: S603,S607 - fixed argv
            ["docker", "inspect", "-f", "{{.State.Pid}}", cid],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        return int(out.stdout.strip() or 0) or None
    except ValueError:
        return None


def _kill_container(cidfile: str) -> None:
    """Stop the container recorded in ``cidfile``, best effort.

    Every failure here is expected in the common case — the container usually exited
    on its own — so nothing is raised and nothing is logged; what matters is that we
    never return while a measured container is still running.
    """
    try:
        cid = Path(cidfile).read_text().strip()
    except OSError:
        return
    if not cid:
        return
    if not _docker(["kill", cid]):
        _docker(["rm", "-f", cid])  # e.g. created-but-never-started, which `kill` refuses


def _docker(args: list[str]) -> bool:
    """Run a short docker CLI command, reporting only whether it succeeded."""
    try:
        done = subprocess.run(  # noqa: S603,S607 - fixed argv
            ["docker", *args],
            capture_output=True,
            timeout=_DOCKER_CLI_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _unlink(path: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)


def _result(
    returncode: int | None,
    duration: float,
    sampler: ResourceSampler,
    stdout: str,
    stderr: str,
    stdout_truncated: bool,
    stderr_truncated: bool,
    cpu_kernel_s: float | None = None,
    cpu_accounting_reason: str | None = None,
) -> RunResult:
    return RunResult(
        exit_code=returncode if returncode is not None else -1,
        duration_wall_s=duration,
        samples=sampler.samples,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
        process_count=sampler.process_count,
        io_scope=sampler.io_scope,
        io_unavailable_reason=sampler.io_unavailable_reason,
        process_tree_unavailable_reason=sampler.process_tree_unavailable_reason,
        process_tree_denials=sampler.process_tree_denials,
        cpu_kernel_s=cpu_kernel_s,
        cpu_accounting_reason=cpu_accounting_reason,
        cpu_unattributed_s=_unattributed_cpu(cpu_kernel_s, sampler.samples),
        cpu_unwitnessed_s=_unwitnessed_cpu(
            cpu_kernel_s,
            sampler.samples,
            bool(sampler.process_tree_unavailable_reason or sampler.process_tree_denials),
        ),
    )
