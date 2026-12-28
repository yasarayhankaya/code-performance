"""Periodic resource sampler.

A background thread polls the workload's process tree (root + recursive
children) at a configurable rate, recording RSS and cumulative CPU time. The
samples become the time series used to compute peak memory (MP), memory
integral (MI), and CPU-seconds (ET_cpu).

Cumulative counters (CPU, IO) are accounted **per PID and carried forward**, not
re-summed over whoever is alive at the tick. A live-tree sum is not monotonic —
an exiting child subtracts its whole CPU history from every later sample — so a
sequential loop over a CLI (or pytest-xdist, or `go test` package binaries) would
report only the CPU of whichever child happened to be alive at the end. Emitting
the sum over all PIDs ever seen keeps the series monotonic non-decreasing, which
is the invariant the ``last - first`` arithmetic downstream depends on.

Cumulative IO counters are sampled in the same loop but only when asked for
(``io=True``, see ``io.py``): they add a third per-process read per tick and are
unavailable on some platforms, so they stay opt-in and degrade to absent.

Sampling resolution: the default is ~100 Hz (10 ms period). This is still far
coarser than the ~10 kHz Docker-pinned profiler in EffiBench-X
(`qing2025effibenchx`) — true high-resolution sampling needs the sandboxed
runner — but it is enough that workloads of ~0.1 s and up yield enough samples
for stable MP/MI. Shorter workloads are flagged ``resolution_limited`` in
the report (fewer than ``MIN_RELIABLE_SAMPLES`` snapshots). The sample rate and
count are recorded in every report.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from functools import lru_cache

import psutil

from .rapl import RaplReader
from .types import Sample

DEFAULT_SAMPLE_HZ = 100.0
# Give up on IO sampling after this many permission failures with no successful
# read: keeps a permanently-denied tree from paying exception cost every tick.
_IO_DENIAL_LIMIT = 25
# Below this many snapshots, peak-memory / memory-integral are resolution-limited
# (too few points to integrate or to catch a transient peak); the report says so.
MIN_RELIABLE_SAMPLES = 10

# Everything that can mean "this process is not readable right now". ``AccessDenied``
# is deliberately paired with bare ``OSError``: psutil's exception hierarchy does not
# derive from ``OSError``, and a sandboxed host (macOS seatbelt, a restrictive seccomp
# profile) raises a raw ``PermissionError`` out of the *same* calls instead of psutil's
# own type. Catching only psutil's would let the sampler thread die silently there and
# take the whole measurement with it. Measurement is best-effort: an unreadable process
# must degrade to a missing contribution, never to a failed run.
_PROC_ERRORS = (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError)

# The subset of ``_PROC_ERRORS`` that means "this process has ended", not "you may not
# look". Ordinary lifecycle churn: the root is reaped before the final ``stop()`` tick
# on every healthy run, so counting these as denials would flag every measurement.
# ``ProcessLookupError``/``FileNotFoundError`` are the raw forms psutil normally wraps
# into ``NoSuchProcess`` (ESRCH, and a ``/proc/<pid>`` entry that vanished mid-read);
# they are listed so a Linux host that leaks one does not grow a spurious denial key.
_GONE_ERRORS = (
    psutil.NoSuchProcess,
    psutil.ZombieProcess,
    ProcessLookupError,
    FileNotFoundError,
)


@lru_cache(maxsize=1)
def _cpu_scale() -> float:
    """What to multiply psutil's CPU times by: 1, except for an Intel Python under Rosetta.

    There the kernel reports CPU time in the Apple chip's ticks (24 MHz), psutil takes them for
    nanoseconds, and every figure is 41.67 times too small. The correction applies only if this
    process's own time, which ``getrusage`` gets right, shows the error, so a psutil that fixes
    it isn't corrected twice.
    """
    if sys.platform != "darwin":
        return 1.0
    import resource

    try:
        out = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "sysctl.proc_translated", "hw.tbfrequency"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.split()
        translated, ticks_per_s = out[0] == "1", int(out[1])
        read = psutil.Process().cpu_times()
    except (OSError, subprocess.SubprocessError, psutil.Error, ValueError, IndexError):
        return 1.0
    used = resource.getrusage(resource.RUSAGE_SELF)
    wrong = used.ru_utime + used.ru_stime > 5 * (read.user + read.system)
    return 1e9 / ticks_per_s if translated and wrong and ticks_per_s > 0 else 1.0


def cpu_user_system(process: psutil.Process) -> tuple[float, float]:
    """A process's own user and system CPU seconds. Raises what ``cpu_times`` raises."""
    t, scale = process.cpu_times(), _cpu_scale()
    return t.user * scale, t.system * scale


class ResourceSampler:
    """Samples a root process and its descendants until stopped."""

    def __init__(
        self,
        root_pid: int,
        sample_hz: float = DEFAULT_SAMPLE_HZ,
        rapl: RaplReader | None = None,
        io: bool = False,
    ) -> None:
        if sample_hz <= 0:
            raise ValueError("sample_hz must be > 0")
        self.root_pid = root_pid
        self.interval = 1.0 / sample_hz
        self.samples: list[Sample] = []
        self._rapl = rapl  # optional measured-energy source (Linux RAPL)
        self._seen_pids: set[int] = set()  # distinct PIDs ever seen in the tree
        # Last cumulative value observed for each PID, kept after the PID exits so
        # its work still counts (see module docstring). Growth is bounded by the
        # number of distinct PIDs the workload spawns, at ~190 bytes each — a run
        # that forks 100k processes pays ~19 MB, and summing that many entries costs
        # ~0.2 ms per tick. Entries are never expired: an exited PID's value *is*
        # the thing we need to keep.
        #
        # PID reuse is the known hole. If the OS recycles a PID within one run, the
        # newcomer overwrites its predecessor's entry and the two are conflated —
        # the total can then even dip. Over the seconds-to-minutes span of a test
        # run this needs the whole PID space to wrap, so we accept it rather than
        # pay for start-time disambiguation on every tick; consumers floor their
        # deltas at zero, so the worst case is an undercount, not a negative.
        self._cpu_by_pid: dict[int, tuple[float, float]] = {}
        self._io_by_pid: dict[int, tuple[int, int, int, int]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0: float | None = None
        self._root: psutil.Process | None = None
        # IO sampling is opt-in: it adds a third per-process read per tick (a
        # /proc/<pid>/io open+parse on Linux) that most runs do not need, and it
        # costs the agent tokens in the report.
        self._io_requested = io
        self._io_enabled = io
        self._io_scope: str | None = None  # syscall | device — set on first success
        self._io_reason: str | None = None  # why IO is missing, when it is
        self._io_denials = 0
        # A host can hide the workload's processes at two points, and both leave us
        # emitting a complete-looking Sample that carries only the wrapper shell's RSS
        # and CPU: ``children()`` can refuse to enumerate the tree at all, or the
        # enumerated processes can each refuse to be read. Silence is the worst outcome
        # available for either — `process_count == 1` and a near-zero `parallelism` are
        # both legitimate readings — so nothing downstream could infer it. Recorded the
        # same way IO denial is, and for the same reason (provenance over guessing): a
        # count, plus why, plus whether anything past the root was ever read.
        #
        # One counter for both sites, counting *ticks* rather than refusals: a tick is
        # the unit the reader cares about ("how much of the series is degraded"), and
        # summing a per-tick failure with a per-process one would produce a number that
        # means nothing. Which site refused is carried in the reason string instead.
        self._saw_beyond_root = False  # some process other than the root was read
        self._tree_reason: str | None = None  # which read was refused, and how
        self._denied_ticks = 0

    @property
    def process_count(self) -> int:
        """Distinct PIDs observed in the workload's process tree over the run.

        A lower bound (100 Hz sampling can miss sub-10 ms processes), but enough to
        recognize **spawn-heavy** workloads — loops/CLIs that fork many short-lived
        processes, where wall time is dominated by repeated fixed startup cost.

        "Observed" means enumerated and running, not necessarily *readable*: a process
        the host then refuses to let us measure still counted towards the workload's
        shape. So this can be right while the metrics are not — which is why the refusal
        is disclosed in its own right (``process_tree_unavailable_reason``) instead of
        being inferred from a suspiciously low count.
        """
        return len(self._seen_pids)

    @property
    def io_scope(self) -> str | None:
        """What the sampled IO counters mean: ``syscall``, ``device``, or ``None``."""
        return self._io_scope

    @property
    def io_unavailable_reason(self) -> str | None:
        """Why IO is missing, when it was asked for and never read successfully."""
        if not self._io_requested or self._io_scope is not None:
            return None
        return self._io_reason or "no_samples"

    @property
    def process_tree_denials(self) -> int:
        """Sample ticks on which some part of the process tree refused to be read.

        Counts ticks, not refusals: one tick where four children were each denied is
        one degraded point in the series, and it is the series a consumer reasons about.
        """
        return self._denied_ticks

    @property
    def process_tree_unavailable_reason(self) -> str | None:
        """Which read was refused, when nothing past the root was ever read.

        Set only for **total** blindness — meaning the only process we ever managed to
        read is the wrapper shell, whatever the reason. A run that read some child at
        some point keeps that child's CPU and IO, because those counters carry forward
        per PID (see the module docstring), so it is a flawed measurement rather than a
        fictional one and the tick count describes it. Total blindness is different in
        kind: every number then describes the wrapper process instead of the workload,
        and no amount of repetition reveals it, because the error is a constant bias
        rather than scatter. Callers gate on this the way they gate on a failed run.

        The ``_denied_ticks == 0`` guard is what keeps a genuinely single-process
        workload — a shell that execs in place, and so really has nothing past the
        root — from being reported as blinded.
        """
        if self._saw_beyond_root or self._denied_ticks == 0:
            return None
        return self._tree_reason or "children_unreadable"

    def _note_denial(self, exc: BaseException, site: str) -> bool:
        """Record *why* a read was refused; ``False`` if it just means "already gone".

        A process that exits between enumeration and ``memory_info()`` is ordinary
        churn — the window is genuinely raced on a spawn-heavy workload, and on every
        healthy run the root itself is reaped before the final ``stop()`` tick. Billing
        that as a denial would put these keys, and a "measurement invalid" warning, on
        every report.

        ``site`` distinguishes the two failures in the reason string rather than in a
        second key: they need the same gate and the same remedy (grant the server
        permission to read the process tree), so a caller does not branch on them — but
        they are diagnosed differently, and under ``children_*`` the reported
        ``process_count`` is wrong too, while under ``process_*`` it is right.
        """
        if isinstance(exc, _GONE_ERRORS):
            return False
        if self._tree_reason is None:
            denied = isinstance(exc, (psutil.AccessDenied, PermissionError))
            self._tree_reason = f"{site}_{'access_denied' if denied else 'unreadable'}"
        return True

    def _scan_children(self, root: psutil.Process) -> tuple[list[psutil.Process], bool]:
        """The root's descendants, plus whether enumerating them was refused.

        ``children(recursive=True)`` walks the whole process table and builds its list
        before returning, so it is all-or-nothing: there is no partial tree to salvage.
        Never raises — a dead sampler thread costs the entire run — but every refusal is
        reported back, because degrading quietly here turns a loud crash into a
        plausible wrong answer.
        """
        try:
            return root.children(recursive=True), False
        except _PROC_ERRORS as exc:
            return [], self._note_denial(exc, "children")

    def _io_counters(self, proc: psutil.Process) -> tuple[int, int, int, int] | None:
        """One process's cumulative ``(read_bytes, write_bytes, read_ops, write_ops)``.

        Prefers the **syscall-level** counters (``read_chars``/``write_chars``, Linux)
        over the block-device ones: syscall bytes are what the code actually asked
        for and do not move with page-cache warmth, so a baseline captured on a cold
        cache stays comparable to a later run on a warm one. Device counters are the
        fallback where only they exist (Windows/BSD).

        Never raises. Missing IO degrades to absent, exactly like RAPL energy — an
        unreadable counter must not fail the run, and (because this is called inside
        the memory/CPU accumulation loop) must not cost us this process's RSS and
        CPU contribution either.
        """
        try:
            counters = proc.io_counters()
        except (AttributeError, NotImplementedError):
            # The platform has no per-process IO counters at all (macOS). Stop
            # trying for the rest of the run instead of raising 100 times a second.
            self._io_enabled = False
            self._io_reason = "unsupported_platform"
            return None
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            return None  # ordinary process churn
        except (psutil.AccessDenied, OSError):
            # Linux /proc/<pid>/io needs a matching uid: expected for a few
            # transient children, but if nothing ever reads we give up (e.g.
            # sampling a root-owned container process from an unprivileged host).
            self._io_denials += 1
            if self._io_scope is None and self._io_denials >= _IO_DENIAL_LIMIT:
                self._io_enabled = False
                self._io_reason = "access_denied"
            return None

        chars_read = getattr(counters, "read_chars", None)
        chars_written = getattr(counters, "write_chars", None)
        if chars_read is not None and chars_written is not None:
            self._io_scope = "syscall"
            read_bytes, write_bytes = int(chars_read), int(chars_written)
        else:
            self._io_scope = "device"
            read_bytes, write_bytes = int(counters.read_bytes), int(counters.write_bytes)
        return read_bytes, write_bytes, int(counters.read_count), int(counters.write_count)

    def _snapshot(self) -> Sample | None:
        root = self._root
        if root is None:
            return None  # never attached (see start()); stop() still calls us
        try:
            kids, denied = self._scan_children(root)
            procs = [root, *kids]

            # RSS is the one quantity that must stay live-tree-only. MP and MI are
            # instantaneous occupancy — a dead process holds no pages — so carrying
            # its last RSS forward would bill the run for memory the kernel already
            # reclaimed, and would make MP unfalsifiable in a spawn loop (every
            # child's peak summed as if simultaneous). CPU and IO are the opposite:
            # they are consumed totals that survive the process. Resist unifying the
            # two loops; the asymmetry is the point.
            rss_total = 0
            for p in procs:
                try:
                    with p.oneshot():
                        if not p.is_running():
                            continue
                        # Observed, not necessarily readable: `process_count` answers
                        # "how many processes did this workload have" (spawn-heavy
                        # detection), which stays true even for one we are then refused.
                        # The refusal is disclosed on its own below rather than by
                        # quietly deflating an unrelated count.
                        self._seen_pids.add(p.pid)
                        rss_total += p.memory_info().rss
                        self._cpu_by_pid[p.pid] = cpu_user_system(p)
                        if self._io_enabled:
                            io = self._io_counters(p)
                            if io is not None:
                                self._io_by_pid[p.pid] = io
                except _PROC_ERRORS as exc:
                    # The sibling of the enumeration denial above, and the more
                    # convincing of the two: a host that lists the tree but refuses to
                    # read it loses almost all of the CPU and memory while leaving
                    # `process_count` correct, so the one number a suspicious reader
                    # would check looks right.
                    if self._note_denial(exc, "process"):
                        denied = True
                    continue
                if p is not root:
                    self._saw_beyond_root = True
            if denied:
                self._denied_ticks += 1

            # O(distinct PIDs) per tick rather than O(live tree). Deliberate: the
            # alternative (running totals adjusted by per-PID deltas) trades this
            # for float drift and two more pieces of mutable state, and even a
            # 10k-process run costs well under a millisecond per tick here.
            user_total = 0.0
            sys_total = 0.0
            for user, system in self._cpu_by_pid.values():
                user_total += user
                sys_total += system

            io_totals = [0, 0, 0, 0]
            for counters in self._io_by_pid.values():
                for i, value in enumerate(counters):
                    io_totals[i] += value

            # Zero is a legitimate IO reading, so absent must mean absent: report
            # counters only once some process has actually been read. After that the
            # carried-forward totals stand on their own, and a tick where every live
            # process refuses to be read no longer looks like IO going backwards.
            io_ok = bool(self._io_by_pid)
            return Sample(
                t=time.monotonic() - (self._t0 or time.monotonic()),
                rss_bytes=rss_total,
                cpu_user_s=user_total,
                cpu_system_s=sys_total,
                energy_uj=self._rapl.read() if self._rapl is not None else None,
                io_read_bytes=io_totals[0] if io_ok else None,
                io_write_bytes=io_totals[1] if io_ok else None,
                io_read_ops=io_totals[2] if io_ok else None,
                io_write_ops=io_totals[3] if io_ok else None,
            )
        except _PROC_ERRORS:
            return None

    def _loop(self) -> None:
        while not self._stop.is_set():
            s = self._snapshot()
            if s is not None and s.rss_bytes > 0:
                self.samples.append(s)
            self._stop.wait(self.interval)

    def start(self) -> None:
        try:
            self._root = psutil.Process(self.root_pid)
        except _PROC_ERRORS:
            # Finished before we could attach, or the host will not let us look at
            # it. Either way there is nothing to sample and the run must still go
            # ahead unmeasured — start() is called for its side effect, and the
            # caller has no way to recover from an exception here.
            self._root = None
            return
        self._t0 = time.monotonic()
        first = self._snapshot()
        if first is not None and first.rss_bytes > 0:
            self.samples.append(first)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        final = self._snapshot()
        if final is not None and final.rss_bytes > 0:
            self.samples.append(final)
