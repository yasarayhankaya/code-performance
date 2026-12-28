"""Sampler accounting: cumulative counters survive process exit, memory does not.

``ET_cpu`` is the headline cost metric and the one the report tells the agent to
trust over wall time on spawn-heavy runs. It is computed as ``last - first`` over
the sampled CPU series, which is only meaningful if that series is monotonic
non-decreasing. Summing the *live* process tree is not: an exiting child removes
its whole CPU history from every later sample, so a sequential loop over a CLI
reports roughly the CPU of one child instead of all of them. These tests pin the
per-PID carry-forward that fixes it, and — just as important — pin that RSS was
*not* given the same treatment, since MP and MI measure instantaneous occupancy.

The second group pins graceful degradation against raw ``OSError``. psutil's
``AccessDenied`` does not derive from ``OSError``, so a sandboxed host that raises
a bare ``PermissionError`` out of ``children()`` or ``memory_info()`` slips past
handlers written for psutil's hierarchy alone and kills the sampler thread. That
environment cannot be reproduced on an ordinary developer machine, so the error is
injected. Fakes follow the ``_FakeProc`` pattern from ``test_io.py``: the unit
under test is ``_snapshot``, and driving it through real subprocesses would make
these failure modes unreproducible.

Degrading is necessary but not sufficient: because ``children(recursive=True)`` is
all-or-nothing, a swallowed refusal emits a *complete-looking* Sample holding only
the wrapper process's RSS and CPU, and ``process_count == 1`` with a near-zero
``parallelism`` is a legitimate reading for an ordinary single-process run. So these
tests also pin that the sampler records **how many** ticks were refused and whether
the tree was **ever** visible — the two facts the report needs to withhold a
baseline and a savings comparison (``tests/test_process_tree_visibility.py``).
"""

from __future__ import annotations

import contextlib
import os
import shlex
import sys
from types import SimpleNamespace

import psutil
import pytest

from code_performance.core.analyzer import compute_metrics
from code_performance.core.collector import ResourceSampler
from code_performance.core.runner import run_and_measure
from code_performance.core.types import RunResult, Sample
from tests.hostcaps import requires_child_enumeration

MiB = 1024 * 1024


def _sampled_cpu(result: RunResult) -> float:
    """CPU total from the sampled series alone, whatever the report ends up using.

    The first sample already carries the wrapper shell's startup CPU, so this is the same
    delta ``compute_metrics`` takes when no kernel figure is available.
    """
    if not result.samples:
        return 0.0
    return max(result.samples[-1].cpu_total_s - result.samples[0].cpu_total_s, 0.0)


class _FakeProc:
    """Stand-in for ``psutil.Process`` with scriptable CPU, RSS, children and errors.

    Mutable by design: a test advances ``user``/``system`` or flips ``alive`` between
    ``_snapshot`` calls to model a process tree evolving over a run.
    """

    def __init__(
        self,
        pid: int,
        user: float = 0.0,
        system: float = 0.0,
        rss: int = MiB,
        io: SimpleNamespace | None = None,
    ) -> None:
        self.pid = pid
        self.user = user
        self.system = system
        self.rss = rss
        self.io = io
        self.alive = True
        self.kids: list[_FakeProc] = []
        self.children_error: Exception | None = None
        self.memory_error: Exception | None = None

    def oneshot(self):
        return contextlib.nullcontext()

    def is_running(self) -> bool:
        return self.alive

    def children(self, recursive: bool = False):
        if self.children_error is not None:
            raise self.children_error
        return [k for k in self.kids if k.alive]

    def memory_info(self):
        if self.memory_error is not None:
            raise self.memory_error
        return SimpleNamespace(rss=self.rss)

    def cpu_times(self):
        return SimpleNamespace(user=self.user, system=self.system)

    def io_counters(self):
        if self.io is None:
            raise psutil.AccessDenied()
        return self.io


def _sampler(root: _FakeProc, io: bool = False) -> ResourceSampler:
    sampler = ResourceSampler(os.getpid(), io=io)
    sampler._root = root
    return sampler


def _counters(read: int, write: int, read_ops: int, write_ops: int) -> SimpleNamespace:
    # Device-style counters (no read_chars/write_chars): the portable shape.
    return SimpleNamespace(
        read_bytes=read, write_bytes=write, read_count=read_ops, write_count=write_ops
    )


# --- cumulative counters survive process exit -----------------------------


def test_cpu_of_an_exited_child_is_not_forgotten():
    """A child's CPU must stay in the total after it exits.

    This is the undercount: ``ET_cpu`` is ``last - first``, so any CPU that leaves
    the series before the final sample is simply never billed. A sequential worker
    loop — the case the report explicitly tells the agent to judge by CPU rather
    than wall time — loses all but the last child.
    """
    root = _FakeProc(pid=1, user=0.1, system=0.0)
    child = _FakeProc(pid=2, user=0.0, system=0.0)
    root.kids = [child]
    sampler = _sampler(root)

    first = sampler._snapshot()
    child.user = 0.4  # child burns 0.4 s of CPU...
    busy = sampler._snapshot()
    child.alive = False  # ...then exits, taking it out of the live tree
    last = sampler._snapshot()

    assert first is not None and busy is not None and last is not None
    assert busy.cpu_total_s == pytest.approx(0.5)
    assert last.cpu_total_s == pytest.approx(0.5)  # not 0.1
    assert last.cpu_total_s >= busy.cpu_total_s


def test_emitted_cpu_series_never_decreases_across_a_spawn_loop():
    """Monotonicity is the contract the analyzer and energy model both rely on.

    ``compute_metrics`` takes ``last - first`` and ``energy`` divides per-interval
    CPU deltas by dt to get utilization; a series that dips makes the first
    undercount and hands the second a negative utilization to clamp away.
    """
    root = _FakeProc(pid=1, user=0.05, system=0.0)
    sampler = _sampler(root)
    series = [sampler._snapshot()]

    # Six children in sequence, each burning 0.2 s and exiting before the next.
    for pid in range(2, 8):
        child = _FakeProc(pid=pid, user=0.0, system=0.0)
        root.kids = [child]
        series.append(sampler._snapshot())
        child.user = 0.2
        series.append(sampler._snapshot())
        child.alive = False
        series.append(sampler._snapshot())

    totals = [s.cpu_total_s for s in series if s is not None]
    assert len(totals) == len(series)
    assert all(b >= a for a, b in zip(totals, totals[1:], strict=False))
    assert totals[-1] - totals[0] == pytest.approx(6 * 0.2)


def test_a_child_that_starts_mid_run_contributes_its_full_cpu():
    """Late arrivals must be added, not differenced against a phantom baseline.

    Only the *first* sample is subtracted by the analyzer. A PID first seen at t>0
    was contributing nothing to that first sample, so its whole cumulative CPU is
    genuinely new work and must land in the run's total.
    """
    root = _FakeProc(pid=1, user=1.0, system=0.0)  # pre-attach CPU, must cancel out
    sampler = _sampler(root)

    first = sampler._snapshot()
    latecomer = _FakeProc(pid=2, user=0.3, system=0.0)
    root.kids = [latecomer]
    last = sampler._snapshot()

    assert first is not None and last is not None
    assert last.cpu_total_s - first.cpu_total_s == pytest.approx(0.3)


def test_io_counters_of_an_exited_child_are_carried_forward():
    """IO volume is ``last - first`` too, so it has the identical failure mode."""
    root = _FakeProc(pid=1, io=_counters(0, 0, 0, 0))
    child = _FakeProc(pid=2, io=_counters(4 * MiB, 2 * MiB, 40, 20))
    root.kids = [child]
    sampler = _sampler(root, io=True)

    sampler._snapshot()
    child.alive = False
    last = sampler._snapshot()

    assert last is not None
    assert last.io_read_bytes == 4 * MiB
    assert last.io_write_bytes == 2 * MiB
    assert last.io_read_ops == 40


# --- memory keeps the opposite (instantaneous) semantics -------------------


def test_memory_still_sums_only_the_live_tree():
    """MP/MI must not inherit the carry-forward; they are instantaneous quantities.

    A dead process holds no resident pages. Carrying its last RSS forward would
    bill the run for memory the kernel already reclaimed and, in a spawn loop, sum
    every child's peak as though they had all been resident at once.
    """
    root = _FakeProc(pid=1, rss=2 * MiB, user=0.1)
    child = _FakeProc(pid=2, rss=8 * MiB, user=0.1)
    root.kids = [child]
    sampler = _sampler(root)

    together = sampler._snapshot()
    child.alive = False
    alone = sampler._snapshot()

    assert together is not None and alone is not None
    assert together.rss_bytes == 10 * MiB
    assert alone.rss_bytes == 2 * MiB  # memory drops; CPU (below) does not
    assert alone.cpu_total_s == pytest.approx(together.cpu_total_s)


# --- degradation against raw OS errors ------------------------------------


def test_raw_permission_error_from_children_still_yields_samples():
    """A sandboxed host raises bare ``PermissionError``, not ``psutil.AccessDenied``.

    psutil's exceptions are not ``OSError`` subclasses, so handlers naming only
    ``NoSuchProcess``/``AccessDenied`` let a raw ``PermissionError`` escape and kill
    the sampler thread. Losing the children is acceptable degradation; losing the
    run is not.

    But it must be *recorded* degradation. Swallowing this silently emits an
    ordinary-looking Sample carrying only the wrapper's 0.75 s instead of the tree's
    9.75 s, and nothing downstream can tell that apart from a genuinely
    single-process run, so the sampler counts the refusal and says why.
    """
    root = _FakeProc(pid=1, rss=7 * MiB, user=0.5, system=0.25)
    root.kids = [_FakeProc(pid=2, rss=3 * MiB, user=9.0)]
    root.children_error = PermissionError(1, "Operation not permitted")
    sampler = _sampler(root)

    snap = sampler._snapshot()

    assert snap is not None
    assert snap.rss_bytes == 7 * MiB  # the root is still readable and still counted
    assert snap.cpu_total_s == pytest.approx(0.75)
    assert sampler.process_tree_denials == 1
    assert sampler.process_tree_unavailable_reason == "children_access_denied"


def test_psutil_access_denied_from_children_is_recorded_the_same_way():
    """Same disclosure whichever exception type the host happens to raise."""
    root = _FakeProc(pid=1, rss=7 * MiB, user=0.5)
    root.kids = [_FakeProc(pid=2, rss=3 * MiB, user=9.0)]
    root.children_error = psutil.AccessDenied()
    sampler = _sampler(root)

    sampler._snapshot()

    assert sampler.process_tree_unavailable_reason == "children_access_denied"


def test_a_tree_seen_even_once_is_flagged_but_not_called_unavailable():
    """One transient refusal is not blindness, because CPU counters carry forward.

    A tick that succeeded means the children *were* seen, and their per-PID CPU and
    IO stay in every later sample (see the module docstring), so the totals survive.
    That is a flawed measurement worth disclosing, not a fictional one worth
    discarding — the count is surfaced and the comparison stands.
    """
    root = _FakeProc(pid=1, rss=7 * MiB, user=0.5)
    child = _FakeProc(pid=2, rss=3 * MiB, user=4.0)
    root.kids = [child]
    sampler = _sampler(root)

    sampler._snapshot()  # readable: the child's 4.0 s lands in _cpu_by_pid
    root.children_error = PermissionError(1, "Operation not permitted")
    denied = sampler._snapshot()

    assert sampler.process_tree_denials == 1
    assert sampler.process_tree_unavailable_reason is None  # not blind, just degraded
    assert denied is not None
    assert denied.cpu_total_s == pytest.approx(4.5)  # the child's CPU is still billed


def test_an_exited_root_is_ordinary_churn_and_not_a_denial():
    """``stop()`` samples a root that has already been reaped on every healthy run.

    ``children()`` then raises ``NoSuchProcess``. Counting that as a denial would put
    the disclosure keys — and the "measurement invalid" warning — on every single
    report, which is exactly the kind of always-on noise the report avoids.
    """
    root = _FakeProc(pid=1, rss=7 * MiB, user=0.5)
    sampler = _sampler(root)
    sampler._snapshot()

    root.children_error = psutil.NoSuchProcess(1)
    sampler._snapshot()
    root.children_error = ProcessLookupError(3, "No such process")
    sampler._snapshot()

    assert sampler.process_tree_denials == 0
    assert sampler.process_tree_unavailable_reason is None


def test_raw_permission_error_from_memory_info_skips_only_that_process():
    """One unreadable process must cost its own contribution, not the whole tick."""
    root = _FakeProc(pid=1, rss=7 * MiB, user=0.5, system=0.25)
    readable = _FakeProc(pid=2, rss=3 * MiB, user=0.25, system=0.0)
    root.kids = [readable]
    root.memory_error = PermissionError(1, "Operation not permitted")
    sampler = _sampler(root)

    snap = sampler._snapshot()

    assert snap is not None
    assert snap.rss_bytes == 3 * MiB
    assert snap.cpu_total_s == pytest.approx(0.25)
    # Skipping it is right; skipping it silently is not. The tick lost 7 MiB of RSS.
    assert sampler.process_tree_denials == 1
    assert sampler.process_tree_unavailable_reason is None  # a child was still read


def test_a_listable_but_unreadable_tree_is_as_blind_as_an_unlistable_one():
    """The sibling failure, and the more convincing one.

    A host that lets us *enumerate* the tree but refuses ``memory_info()`` on each child
    loses almost all of the memory and CPU while leaving ``process_count`` correct — so
    the one number a suspicious reader would check looks right. Total blindness is
    defined by what we managed to *read*, not by which call refused, precisely so this
    case cannot slip through: if the only process we ever read is the wrapper shell, the
    metrics describe the wrapper shell.
    """
    root = _FakeProc(pid=1, rss=2 * MiB, user=0.05)
    root.kids = [_FakeProc(pid=p, rss=8 * MiB, user=1.0) for p in range(2, 8)]
    for kid in root.kids:
        kid.memory_error = PermissionError(1, "Operation not permitted")
    sampler = _sampler(root)

    snap = sampler._snapshot()

    assert snap is not None
    assert snap.rss_bytes == 2 * MiB  # 2 MiB of the true 50 MiB
    assert snap.cpu_total_s == pytest.approx(0.05)  # 0.05 s of the true 6.05 s
    assert sampler.process_count == 7  # ...and this is still right, which is the trap
    assert sampler.process_tree_unavailable_reason == "process_access_denied"
    assert sampler.process_tree_denials == 1


def test_the_denial_reason_names_which_read_was_refused():
    """One key, two values: same gate and same remedy, different diagnosis.

    Under ``children_*`` the reported ``process_count`` is wrong too; under ``process_*``
    it is right. A caller does not branch on that, but whoever fixes the sandbox profile
    needs to know which capability to grant.
    """
    unlistable = _FakeProc(pid=1, rss=2 * MiB)
    unlistable.kids = [_FakeProc(pid=2, rss=8 * MiB)]
    unlistable.children_error = PermissionError(1, "Operation not permitted")
    listable = _FakeProc(pid=1, rss=2 * MiB)
    listable.kids = [_FakeProc(pid=2, rss=8 * MiB)]
    listable.kids[0].memory_error = PermissionError(1, "Operation not permitted")

    cases = ((unlistable, "children_access_denied"), (listable, "process_access_denied"))
    for root, expected in cases:
        sampler = _sampler(root)
        sampler._snapshot()
        assert sampler.process_tree_unavailable_reason == expected


def test_a_child_that_exits_between_enumeration_and_the_read_is_not_a_denial():
    """The genuinely raced window, and the likeliest false positive.

    ``children()`` returns a list; by the time we read one of them it may be gone. On a
    spawn-heavy workload that happens constantly, and billing it as a denial would put
    a "measurement invalid" warning and withheld savings on ordinary runs.
    """
    root = _FakeProc(pid=1, rss=2 * MiB, user=0.05)
    gone = _FakeProc(pid=2, rss=8 * MiB, user=1.0)
    reaped = _FakeProc(pid=3, rss=8 * MiB, user=1.0)
    gone.memory_error = psutil.NoSuchProcess(2)
    reaped.memory_error = ProcessLookupError(3, "No such process")
    root.kids = [gone, reaped, _FakeProc(pid=4, rss=8 * MiB, user=1.0)]
    sampler = _sampler(root)

    sampler._snapshot()

    assert sampler.process_tree_denials == 0
    assert sampler.process_tree_unavailable_reason is None


def test_a_tick_is_counted_once_however_many_processes_refused():
    """The count is in ticks, so it says how much of the series is degraded.

    Six refusals in one tick and one refusal in each of six ticks damage the series very
    differently; a raw refusal count would report both as "6".
    """
    root = _FakeProc(pid=1, rss=2 * MiB, user=0.05)
    root.kids = [_FakeProc(pid=p, rss=8 * MiB, user=1.0) for p in range(2, 8)]
    for kid in root.kids:
        kid.memory_error = PermissionError(1, "Operation not permitted")
    sampler = _sampler(root)

    sampler._snapshot()
    sampler._snapshot()

    assert sampler.process_tree_denials == 2  # not 12


def test_a_genuinely_single_process_workload_is_not_called_blind():
    """A shell that execs in place really has nothing past the root.

    ``_saw_beyond_root`` is false here too, so the zero-denial guard is the only thing
    separating this from a blinded run — and it is the common case.
    """
    sampler = _sampler(_FakeProc(pid=1, rss=2 * MiB, user=0.5))

    sampler._snapshot()
    sampler._snapshot()

    assert sampler.process_tree_denials == 0
    assert sampler.process_tree_unavailable_reason is None


def test_sampler_thread_survives_a_permanently_denied_tree(monkeypatch):
    """Full lifecycle, not just ``_snapshot``: start/stop must never raise.

    ``_snapshot`` running clean in isolation is not enough — the background thread
    swallowing nothing is what actually ends a run, and ``start()`` re-resolves the
    root, so the fake has to be installed at ``psutil.Process``.
    """
    root = _FakeProc(pid=1, rss=7 * MiB, user=0.5)
    root.children_error = PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(psutil, "Process", lambda pid: root)
    sampler = ResourceSampler(os.getpid(), sample_hz=200.0)

    sampler.start()
    sampler.stop()

    assert sampler.samples  # degraded, but still usable
    assert all(s.rss_bytes == 7 * MiB for s in sampler.samples)
    # ...and the whole run knows it never saw the tree, which is what lets the report
    # refuse to anchor or compare these numbers.
    assert sampler.process_tree_unavailable_reason == "children_access_denied"
    assert sampler.process_tree_denials >= len(sampler.samples)


def test_unattachable_root_does_not_raise_from_start_or_stop(monkeypatch):
    """A denied or already-exited root means "no samples", never an exception.

    ``run_and_measure`` calls ``stop()`` from a ``finally``, so anything raised here
    would replace the workload's real result with a measurement crash.
    """
    monkeypatch.setattr(
        psutil, "Process", lambda pid: (_ for _ in ()).throw(PermissionError(1, "denied"))
    )
    sampler = ResourceSampler(os.getpid())

    sampler.start()
    sampler.stop()

    assert sampler.samples == []
    assert sampler.process_count == 0


# --- end to end -----------------------------------------------------------


@requires_child_enumeration
def test_sequential_children_report_their_combined_cpu():
    """The regression, measured for real: N sequential workers cost about N times one.

    Before the per-PID carry-forward this loop reported ~0.086 CPU-seconds against
    0.54 s of wall at ~1 core of occupancy — roughly the CPU of the single child
    that happened to still be alive at the final tick, about 15% of the truth.

    The assertion is deliberately loose (>= 3x rather than ~6x) and is scaled by a
    measured single-child run rather than an absolute constant, so it holds on slow,
    fast and contended machines while still being far out of reach of the old
    behavior, which scored ~1x by construction.

    Asserted against the **sampled series** rather than ``Metrics.ET_cpu_s``, which now
    comes from the kernel where the platform allows. Reading the reported figure would
    make this pass for a reason that has nothing to do with the carry-forward it exists
    to protect — and MP and MI are still built from this series, so its own correctness
    has to keep being checked. The kernel figure is used here only as an upper bound,
    which is the one thing it can independently say about a sampler that over-counts.
    """
    py = shlex.quote(sys.executable)
    burn = f"{py} -c 'x=sum(i*i for i in range(3_000_000))'"

    one = run_and_measure(f"for i in 1; do {burn}; done")
    six = run_and_measure(f"for i in 1 2 3 4 5 6; do {burn}; done")

    # On a host that refuses child enumeration these assertions cannot mean what they
    # say: the sampler saw only the wrapper shell, so a low CPU total is the environment,
    # not a regression. Checked first so such a host fails on the cause rather than on a
    # total nobody could have measured. Additive — on a readable host it always holds.
    assert six.process_tree_unavailable_reason is None

    sampled_one = _sampled_cpu(one)
    sampled_six = _sampled_cpu(six)
    assert sampled_one > 0.0
    assert sampled_six >= 3.0 * sampled_one

    if six.cpu_kernel_s is not None:
        # Sampling can miss a process; it must never invent one.
        assert sampled_six <= six.cpu_kernel_s * 1.2

    series = [s.cpu_total_s for s in six.samples]
    assert all(b >= a for a, b in zip(series, series[1:], strict=False))


def test_the_reported_cpu_total_prefers_the_kernel_over_the_series():
    """Which source ``compute_metrics`` actually used, pinned at the seam.

    The test above proves the sampled series is sound; this proves the reported metric is
    not it. Both matter, and the distinction is invisible on a workload where the two
    agree — hence a fabricated ``RunResult`` where they cannot.
    """
    samples = [
        Sample(t=0.0, rss_bytes=MiB, cpu_user_s=0.0, cpu_system_s=0.0),
        Sample(t=0.1, rss_bytes=MiB, cpu_user_s=0.05, cpu_system_s=0.0),
    ]
    sampled_only = RunResult(exit_code=0, duration_wall_s=0.1, samples=samples)
    with_kernel = RunResult(exit_code=0, duration_wall_s=0.1, samples=samples, cpu_kernel_s=6.05)

    assert compute_metrics(sampled_only).ET_cpu_s == pytest.approx(0.05)
    assert compute_metrics(with_kernel).ET_cpu_s == pytest.approx(6.05)
    # Memory is a shape over time, so it comes from the series either way.
    assert compute_metrics(with_kernel).MP_bytes == MiB


def test_a_run_too_short_to_sample_still_reports_real_cpu():
    """The ``unsampled`` fallback used to copy wall time into ET_cpu as a placeholder.

    That was a fabricated number standing in for a missing one. When the kernel counted
    the run there is no need to fabricate anything, and a workload too short to sample is
    exactly the shape kernel accounting handles best.
    """
    unsampled = RunResult(exit_code=0, duration_wall_s=0.40, samples=[], cpu_kernel_s=1.75)
    assert compute_metrics(unsampled).ET_cpu_s == pytest.approx(1.75)

    without = RunResult(exit_code=0, duration_wall_s=0.40, samples=[])
    assert compute_metrics(without).ET_cpu_s == pytest.approx(0.40)  # the old placeholder


@requires_child_enumeration
def test_a_healthy_forking_run_records_no_denials_at_all():
    """The disclosure must cost nothing on a host that lets us look.

    Every added report key is conditional on these two being clean, so if an ordinary
    run recorded even one denial the whole report would grow keys and carry a
    "measurement invalid" warning on every call. The final ``stop()`` tick samples an
    already-reaped root, which is the realistic way that could happen.
    """
    py = shlex.quote(sys.executable)
    burn = f"{py} -c 'x=sum(i*i for i in range(2_000_000))'"
    result = run_and_measure(f"for i in 1 2 3; do {burn} & done; wait")

    assert result.passed
    assert result.samples
    assert result.process_count > 1  # we really did see the children
    assert result.process_tree_denials == 0
    assert result.process_tree_unavailable_reason is None
