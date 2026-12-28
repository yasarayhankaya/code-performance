"""Shared types for the measurement pipeline.

Names follow `docs/METRICS.md`:
- ET — execution time (wall and CPU-seconds)
- MP — peak memory (bytes)        ≡ EffiBench `MU`
- MI — memory integral (byte·s)   ≡ EffiBench `TMU`
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Sample:
    """One periodic snapshot of resource usage for the workload's process tree."""

    # The cumulative fields below (CPU, IO) sum over **every PID seen so far** in the
    # run, using each PID's last observed value — including PIDs that have since
    # exited. They are therefore monotonic non-decreasing across a run, and a run's
    # consumption is ``last - first``. ``rss_bytes`` is the exception and sums only
    # the **live** tree, because peak memory and the memory integral ask what was
    # resident at instant t, not what was ever allocated. See ``collector.py``.

    t: float  # seconds since run start
    rss_bytes: int  # summed RSS across the live process tree at this instant
    cpu_user_s: float  # user CPU seconds, all PIDs ever seen
    cpu_system_s: float  # system CPU seconds, all PIDs ever seen
    energy_uj: float | None = None  # cumulative RAPL package energy (µJ), if measured
    # Cumulative IO counters, all PIDs ever seen. ``None`` means IO was not sampled
    # (opt-in) or is unavailable on this platform — never zero-as-unknown.
    io_read_bytes: int | None = None
    io_write_bytes: int | None = None
    io_read_ops: int | None = None
    io_write_ops: int | None = None

    @property
    def cpu_total_s(self) -> float:
        return self.cpu_user_s + self.cpu_system_s

    @property
    def io_sampled(self) -> bool:
        return self.io_read_bytes is not None or self.io_write_bytes is not None


@dataclass
class RunResult:
    """Outcome of running the workload under measurement."""

    exit_code: int
    duration_wall_s: float
    samples: list[Sample] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    process_count: int = 1  # distinct PIDs seen in the tree (spawn-heavy detection)
    # What the IO counters in ``samples`` mean: "syscall" (bytes the code asked
    # for), "device" (bytes that reached the block layer), or None (not sampled).
    io_scope: str | None = None
    io_unavailable_reason: str | None = None  # set when IO was requested but unreadable
    # Set when nothing past the root process was ever readable — the host refused either
    # to enumerate the tree or to read the processes in it — so every metric here
    # describes the wrapper process rather than the workload. Distinct from the count
    # below: a run that read some child at some point keeps its carried-forward CPU and
    # IO, so it is degraded rather than fictional. See ``collector.py``.
    process_tree_unavailable_reason: str | None = None
    process_tree_denials: int = 0  # sample ticks on which some read was refused

    # CPU-seconds for the child and every descendant it reaped, straight from the kernel
    # (``os.wait4``), or None where the platform or the run shape cannot provide it —
    # then ``cpu_accounting_reason`` says which. This is authoritative for ET_cpu when
    # present: it counts processes that lived and died between two sample ticks, which
    # the sampler structurally cannot. Still a lower bound, because ``rusage`` covers
    # *reaped* descendants only; a process that escaped via ``setsid`` or was never
    # waited for is invisible to it (and, unlike the sub-tick case, visible to sampling).
    cpu_kernel_s: float | None = None
    cpu_accounting_reason: str | None = None
    # How much CPU the sampler watched that the kernel figure does not include, when that
    # gap is too large to be sampling error — i.e. the workload left a process running.
    # Set only when there is something to report; see ``runner._unattributed_cpu``.
    cpu_unattributed_s: float | None = None
    # The mirror of the above: CPU the kernel counted but the sampler never observed, set
    # only when the shortfall is too large to be sampling error. Evidence that processes
    # came and went between ticks — and therefore that MP and MI, which have no kernel
    # source and must stay sampled, are understated. See ``runner._unwitnessed_cpu``.
    cpu_unwitnessed_s: float | None = None

    @property
    def passed(self) -> bool:
        # Tests pass means the workload's own gate succeeded. This is the
        # correctness gate that must hold before efficiency metrics are
        # comparable (cf. EffiBench-X §4: scores are zero on failed runs).
        return self.exit_code == 0
