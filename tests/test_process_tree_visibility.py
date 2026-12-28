"""A host that hides the process tree must not produce a confident report.

A sandboxed host (macOS seatbelt, a restrictive seccomp profile) can hide the workload
at either of two points, and both leave the sampler measuring the wrapper shell alone.
``psutil.Process.children(recursive=True)`` is all-or-nothing — it builds its whole list
before returning, so a refusal there yields no tree at all — and the enumerated
processes can separately refuse ``memory_info()`` / ``cpu_times()``. The samples that
come out are complete and ordinary-looking either way: a real timestamp, a real RSS, a
real CPU total. And the giveaways are not giveaways — ``process_count == 1`` with a
near-zero ``parallelism`` is a legitimate reading for a single-process, IO-bound run, and
in the *second* case ``process_count`` is outright correct, so the one number a
suspicious reader would check looks right while 99% of the CPU is missing. There is
nothing in the numbers to distinguish any of it.

That makes it the worst failure mode this server has, because none of the existing
defences apply. The noise floor, the per-saving ``significant`` flag and
``metrics_spread`` all measure run-to-run *scatter*; this error is a constant
systematic bias, so the wrong number is more stable than the right one and looks
*more* trustworthy. Measured on a six-worker CPU probe, ``ET_cpu`` fell from 0.55 s
to 0.004 s while ``confidence`` still read ``measured``; anchoring healthy and then
re-measuring the identical code under denial reported ``savings_ET_cpu: 0.9934,
significant: true`` at ``cv 0.5%``. The mirror is worse: a denied *first* run
permanently anchors ~0.004 s (write-once) and every honest run after it
shows a ~150x regression.

The existing ``confidence: "unsampled"`` guard does not help — it fires on zero
samples, and a blinded tree produces plenty.

So this file pins the disclosure, at both ends of the pipeline. Everything below is
**per-metric**, because that is what the damage actually is: a denied tree destroys the
sampled series, and since ET_cpu is counted by the kernel where the platform allows
(``os.wait4``, which does not care whether we may read /proc), what survives depends on
the source of each number rather than on the severity of the denial.

- total blindness with kernel CPU — the ordinary sandboxed POSIX host — loses ``MP``,
  ``MI``, ``process_count``, the energy curve and IO, and keeps ``ET_wall``/``ET_cpu``. The
  memory savings are withheld, the CPU comparison stands, and the run still does not
  anchor: an anchor is written once and stores all four metrics together, so freezing
  wrapper-only memory would poison the label forever. Prose says exactly this much, since
  "nothing here reflects a change in your code" would be a lie about a sound CPU figure;
- total blindness *without* kernel CPU — docker mode, Windows — is the old wholesale case,
  unchanged: no anchor, no savings, no convergence, nothing to salvage;
- a *partial* denial is the milder version of the first: CPU counters are cumulative and
  carried forward per PID, so a later readable tick recovers ET; live-tree RSS
  has no carry-forward, so MP/MI are understated for good;
- CPU the kernel never counted, because the workload left a process running and it was
  re-parented away, is the mirror-image blind spot — the one shape where sampling was the
  better source. Disclosed with its magnitude, and the ET_cpu comparison withheld;
- an anchor captured under the *other* accounting source invalidates the ET_cpu comparison
  alone, through the existing context fingerprint;
- a healthy run gains exactly one key, ``cpu_accounting``.

Most cases fabricate ``RunResult``s the way ``test_measure_guards.py`` does, so the
gating is exercised deterministically; two end-to-end cases inject the real
``PermissionError`` into ``psutil`` to pin the sampler -> ``RunResult`` -> report
plumbing that the fabrication skips over.
"""

from __future__ import annotations

import contextlib
import json
import shlex
import sys

import psutil
import pytest

from code_performance import server
from code_performance.core.runner import _unattributed_cpu, _unwitnessed_cpu
from code_performance.core.types import RunResult, Sample

measure = getattr(server.measure, "fn", server.measure)

PASSING = "python -c 'pass'"
MiB = 1024 * 1024


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(tmp_path / "state"))


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return str(path)


def _samples(cpu: float, rss: int, n: int = 12) -> list[Sample]:
    """A clean monotonic series: constant RSS, CPU ramping linearly to ``cpu``."""
    return [
        Sample(t=i * 0.01, rss_bytes=rss, cpu_user_s=cpu * i / (n - 1), cpu_system_s=0.0)
        for i in range(n)
    ]


def _run(
    *,
    cpu: float,
    rss: int,
    tree_reason: str | None = None,
    denials: int = 0,
    processes: int = 7,
    kernel_cpu: float | None = None,
) -> RunResult:
    samples = _samples(cpu, rss)
    return RunResult(
        exit_code=0,
        duration_wall_s=0.5,
        samples=samples,
        process_count=processes,
        process_tree_unavailable_reason=tree_reason,
        process_tree_denials=denials,
        cpu_kernel_s=kernel_cpu,
        cpu_accounting_reason=None if kernel_cpu is not None else "platform_unsupported",
        # Derived with the production helper rather than hand-set, so a fabricated run can
        # never disagree with the real threshold about whether it leaked a process.
        cpu_unattributed_s=_unattributed_cpu(kernel_cpu, samples),
        cpu_unwitnessed_s=_unwitnessed_cpu(kernel_cpu, samples, bool(tree_reason or denials)),
    )


def _healthy() -> RunResult:
    return _run(cpu=0.55, rss=16 * MiB, kernel_cpu=0.55)


def _blind() -> RunResult:
    """The reproduction's shape, on a host that also has no kernel CPU accounting.

    Docker mode and Windows, where ET_cpu comes from the sampled series too — so nothing
    at all in this run is about the workload, and the wholesale withholding is right.
    """
    return _run(cpu=0.0036, rss=2 * MiB, tree_reason="access_denied", denials=53, processes=1)


def _partial(*, cpu: float, rss: int, denials: int) -> RunResult:
    """A partially-denied run on an ordinary POSIX host, i.e. with kernel CPU.

    The accounting source has to match the healthy anchors these are compared against:
    mixing them would (correctly) trip the ``cpu_accounting_changed`` withholding and
    test the migration machinery instead of the denial machinery.
    """
    return _run(cpu=cpu, rss=rss, denials=denials, kernel_cpu=cpu)


def _blind_kernel() -> RunResult:
    """The same sandbox, on an ordinary POSIX host: blinded sampler, sound kernel CPU.

    This is the common case the disclosure has to get right — a sandboxed macOS run —
    and the numbers are deliberately the reproduction's: 0.0036 s of visible CPU against
    a real 0.55 s, with the wrapper's 2 MiB standing in for the tree's memory.
    """
    return _run(
        cpu=0.0036,
        rss=2 * MiB,
        tree_reason="access_denied",
        denials=53,
        processes=1,
        kernel_cpu=0.55,
    )


def _feed(monkeypatch, *runs: RunResult):
    """Serve the given RunResults to successive ``run_and_measure`` calls."""
    queue = list(runs)
    monkeypatch.setattr(server, "run_and_measure", lambda *a, **k: queue.pop(0))


# --- total blindness with no kernel CPU either: treated like a failed run --
#
# Every test in this section uses `_blind()`, i.e. a host where ET_cpu is *also* sampled
# (docker mode, Windows). There the sampled series is the only source of every number, so
# a blinded tree really does invalidate the whole measurement. The next section covers the
# ordinary POSIX host, where the kernel counted CPU regardless and the same denial costs
# much less.


def test_a_fully_denied_run_does_not_anchor_and_says_why(project, monkeypatch):
    _feed(monkeypatch, _blind(), _blind())
    rep = measure(command=PASSING, cwd=project, label="blind", repeat=2)

    assert rep["passed"] is True  # the workload's own gate was fine
    assert rep["baseline"]["is_baseline_snapshot"] is False
    assert rep["baseline"]["not_captured_reason"] == "process_tree_unreadable"
    assert server._store(project).get("blind") is None


def test_a_fully_denied_run_stops_claiming_measured(project, monkeypatch):
    _feed(monkeypatch, _blind())
    rep = measure(command=PASSING, cwd=project, label="blind", repeat=1)

    assert rep["measurement"]["confidence"] == "tree_unsampled"
    assert rep["measurement"]["process_tree_unavailable_reason"] == "access_denied"
    assert rep["measurement"]["process_tree_denials"] == 53


def test_a_fully_denied_run_discloses_in_prose_not_only_in_a_key(project, monkeypatch):
    """The savings line sits beside the metrics; a key alone can go unread.

    Same reasoning as ``_stale_anchor_note``: an agent acting on the number needs the
    caveat in the same breath. It must also name this as an *environment* problem, or
    the agent's next move is to revert perfectly good code.
    """
    _feed(monkeypatch, _blind())
    summary = measure(command=PASSING, cwd=project, label="blind", repeat=1)["headline"]["summary"]

    assert "MEASUREMENT INVALID" in summary
    assert "child processes" in summary
    assert "access_denied" in summary
    assert "environment problem" in summary
    assert "constant bias" in summary  # says why repeating cannot detect it


def test_the_fake_significant_saving_is_gone_after_anchoring_healthy(project, monkeypatch):
    """The headline consequence: +99.3% ``significant: true`` on unchanged code.

    Anchor on a healthy run, then re-measure the *same command with the same code*
    under denial. Before the fix this reported ``savings_ET_cpu: 0.9934`` with
    ``significant: true`` and a reassuring ``cv 0.5%``.
    """
    _feed(monkeypatch, _healthy(), _blind())

    anchor = measure(command=PASSING, cwd=project, label="drift", repeat=1)
    assert anchor["baseline"]["is_baseline_snapshot"] is True

    denied = measure(command=PASSING, cwd=project, label="drift", repeat=1)

    assert denied["savings"] == {}
    assert denied["savings_significance"] == {}
    assert denied["savings"] == {}
    assert denied["baseline"]["not_comparable_reason"] == "process_tree_unreadable"
    assert "Savings withheld" in denied["headline"]["summary"]
    # No number anywhere in the report claims an improvement.
    assert "significant" not in json.dumps(denied["savings_significance"])


def test_a_fully_denied_run_withholds_convergence_too(project, monkeypatch):
    """Marginal change vs. the previous run is the same lie in a different key."""
    _feed(monkeypatch, _healthy(), _blind())
    measure(command=PASSING, cwd=project, label="conv", repeat=1)
    denied = measure(command=PASSING, cwd=project, label="conv", repeat=1)

    assert denied["convergence"]["per_metric"] == {}
    assert denied["convergence"]["marginal_savings"] == {}
    assert "improved" not in denied["headline"]["summary"]


def test_a_denied_run_does_not_poison_the_next_honest_comparison(project, monkeypatch):
    """A blinded run must not become the ``previous`` that the next run is scored on.

    Recording it would move the damage one step forward: the next healthy run would
    show a spectacular regression against the wrapper shell instead of against the
    last real measurement.
    """
    _feed(monkeypatch, _healthy(), _blind(), _healthy())
    measure(command=PASSING, cwd=project, label="hist", repeat=1)
    denied = measure(command=PASSING, cwd=project, label="hist", repeat=1)
    recovered = measure(command=PASSING, cwd=project, label="hist", repeat=1)

    assert denied["convergence"]["iterations"] == 1  # the blinded run is not an iteration
    assert recovered["convergence"]["iterations"] == 2
    # Compared against the first healthy run, so identical code shows no change — not the
    # ~150x "regression" the blinded record would have implied (its wrapper-only ET_cpu is
    # the *smaller* number, so the honest run measured against it reads as far worse).
    assert recovered["convergence"]["marginal_savings"]["savings_ET_cpu"] == pytest.approx(0.0)
    assert not recovered["convergence"]["per_metric"]["savings_ET_cpu"]["significant"]


def test_a_denied_first_run_cannot_permanently_anchor_the_label(project, monkeypatch):
    """The mirror case. Baselines are write-once, so this one is forever.

    An anchor holding the wrapper shell's ~0.004 s would make every later honest run
    of the same code report a ~150x regression, indistinguishable from a real one.
    """
    _feed(monkeypatch, _blind(), _healthy())
    first = measure(command=PASSING, cwd=project, label="mirror", repeat=1)
    assert first["baseline"]["is_baseline_snapshot"] is False

    later = measure(command=PASSING, cwd=project, label="mirror", repeat=1)

    assert later["baseline"]["is_baseline_snapshot"] is True  # the honest run anchors
    assert later["baseline"]["metrics"]["ET_cpu_s"] == pytest.approx(0.55)


def test_one_blinded_repeat_is_enough_to_withhold(project, monkeypatch):
    """Strict across repeats, like the ``sampled`` gate it sits beside.

    A blinded repeat drags the median toward the wrapper shell, and a host that
    refused one repeat is refusing rather than glitching.
    """
    _feed(monkeypatch, _healthy(), _healthy(), _blind())
    rep = measure(command=PASSING, cwd=project, label="mixed", repeat=3)

    assert rep["baseline"]["is_baseline_snapshot"] is False
    assert rep["baseline"]["not_captured_reason"] == "process_tree_unreadable"
    assert rep["measurement"]["confidence"] == "tree_unsampled"


# --- total blindness where the kernel still counted the CPU ----------------


def test_a_blinded_run_still_reports_the_kernel_cpu_figure(project, monkeypatch):
    """``rusage`` does not care whether we may read /proc.

    The sampled series sees 0.0036 s of a real 0.55 s; the kernel counted the whole tree
    at reap time. Reporting the sampled number here would be the original bug, and
    withholding everything would be the opposite error — the difference between a
    sandboxed host having a usable tool and a useless one.
    """
    _feed(monkeypatch, _blind_kernel())
    rep = measure(command=PASSING, cwd=project, label="blind", repeat=1)

    assert rep["metrics"]["ET_cpu_s"] == pytest.approx(0.55)
    assert rep["measurement"]["cpu_accounting"] == "kernel"
    assert rep["measurement"]["confidence"] == "tree_unsampled"  # about the sampled series
    assert rep["measurement"]["degraded_metrics"] == {
        "MP_bytes": "process_tree_unreadable",
        "MI_byte_seconds": "process_tree_unreadable",
    }
    # parallelism is ET_cpu/ET_wall, so it recovers with ET_cpu instead of reading ~0.007.
    assert rep["derived"]["parallelism"] > 1.0


def test_a_blinded_run_compares_cpu_and_withholds_memory(project, monkeypatch):
    """The per-metric machinery, applied to the case that used to withhold everything."""
    _feed(monkeypatch, _healthy(), _blind_kernel())
    measure(command=PASSING, cwd=project, label="blind", repeat=1)
    rep = measure(command=PASSING, cwd=project, label="blind", repeat=1)

    assert set(rep["savings"]) == {"savings_ET_wall", "savings_ET_cpu"}
    assert rep["savings"]["savings_ET_cpu"] == pytest.approx(0.0)  # unchanged code, honestly
    assert rep["baseline"]["savings_withheld"] == {
        "savings_MP": "process_tree_unreadable",
        "savings_MI": "process_tree_unreadable",
    }
    assert "not_comparable_reason" not in rep["baseline"]


def test_a_blinded_run_anchors_the_metrics_it_could_measure_and_omits_the_rest(
    project, monkeypatch
):
    """The anchor argument was about *memory*, so the refusal should have been too.

    Refusing the whole anchor was right while an anchor was all-or-nothing, but it had a
    cliff: a sandbox that refuses process-tree enumeration does so as policy, on every run
    forever, so that user never anchored anything and had nothing to compare their
    kernel-counted ET_cpu against. Storing ET_wall and ET_cpu and omitting MP/MI keeps the
    original argument intact — nothing wrong is frozen — while leaving the host with the
    comparison it can actually support.
    """
    _feed(monkeypatch, _blind_kernel())
    first = measure(command=PASSING, cwd=project, label="anchor", repeat=1)

    assert first["baseline"]["is_baseline_snapshot"] is True
    assert "not_captured_reason" not in first["baseline"]

    stored = server._store(project).get("anchor")
    assert set(stored.metrics) == {"ET_wall_s", "ET_cpu_s"}
    assert stored.omitted_metrics == {
        "MP_bytes": "process_tree_unreadable",
        "MI_byte_seconds": "process_tree_unreadable",
    }
    # The convenience duplicates go with their canonical field: a snapshot holding `MP_gb`
    # but not `MP_bytes` would show a memory number in `get_baseline` while
    # `compute_savings`, which reads the canonical key, reported no reference at all.
    assert "MP_gb" not in stored.metrics
    assert "MI_gb_seconds" not in stored.metrics
    # The spread describes the metrics, so it loses the same fields — otherwise
    # `assess_significance` gets a baseline noise floor for a comparison never made.
    assert set(stored.spread) <= {"ET_wall_s", "ET_cpu_s"}


def test_a_blinded_run_with_kernel_cpu_does_not_claim_the_whole_report_is_invalid(
    project, monkeypatch
):
    """ "Nothing here reflects a change in your code" is a lie when ET_cpu is kernel-sourced.

    It is also a lie in the expensive direction: an agent told the measurement is invalid
    stops using the tool, when in fact it just handed back a correct CPU number.
    """
    _feed(monkeypatch, _blind_kernel())
    summary = measure(command=PASSING, cwd=project, label="blind", repeat=1)["headline"]["summary"]

    assert "MEASUREMENT INVALID" not in summary
    assert "PARTIALLY INVALID" in summary
    assert "counted by the kernel" in summary
    assert "ET_wall and ET_cpu stand" in summary
    assert "environment problem" in summary
    assert "holds ET_wall and ET_cpu only" in summary
    # ...and it does not overclaim: the leak check needs the series this host denied, so
    # the one way ET_cpu could still be wrong here is stated rather than glossed over.
    assert "left running" in summary


def test_energy_and_io_stay_unavailable_when_only_the_cpu_total_survived(project, monkeypatch):
    """The kernel gives a total, not a curve.

    Modeled energy integrates a utilization *series* and IO volume is per-process sampled,
    so both still rest on the unusable series and must keep saying so.
    """
    _feed(monkeypatch, _blind_kernel())
    rep = measure(command=PASSING, cwd=project, label="blind", repeat=1, io=True)

    assert rep["energy"] == {"available": False, "reason": "process_tree_unreadable"}
    assert rep["io"] == {"available": False, "reason": "process_tree_unreadable"}


# --- a transient denial is disclosed, not disqualifying --------------------


def test_a_partially_denied_run_keeps_cpu_savings_and_withholds_memory(project, monkeypatch):
    """One denial, two failure modes, so two policies.

    CPU counters are cumulative and carried forward per PID, so a tick that
    could not read a process loses nothing permanently — the next readable tick recovers
    the total, and ET_wall/ET_cpu stand. Live-tree RSS has no carry-forward at all: MP and
    MI ask what was resident *at instant t*, so an unread process is simply gone from the
    series. Reporting those two as a significant improvement would repeat the fake
    ``+99.5%`` in miniature.
    """
    _feed(monkeypatch, _healthy(), _partial(cpu=0.50, rss=8 * MiB, denials=12))
    measure(command=PASSING, cwd=project, label="partial", repeat=1)
    rep = measure(command=PASSING, cwd=project, label="partial", repeat=1)

    assert set(rep["savings"]) == {"savings_ET_wall", "savings_ET_cpu"}
    assert set(rep["savings_significance"]) == {"savings_ET_wall", "savings_ET_cpu"}
    assert rep["savings"]["savings_ET_cpu"] is not None
    # The memory halving is a permission artefact and must not be reported at all.
    assert "savings_MP" not in rep["savings"]
    assert "savings_MI" not in rep["savings"]
    assert rep["baseline"]["savings_withheld"] == {
        "savings_MP": "memory_not_carried_forward",
        "savings_MI": "memory_not_carried_forward",
    }
    # ...and the same withholding in the convergence block, which is the same arithmetic.
    assert set(rep["convergence"]["per_metric"]) == {"savings_ET_cpu"}
    assert "savings_MP" not in rep["convergence"]["marginal_savings"]


def test_a_partially_denied_run_flags_the_metric_values_not_only_the_savings(project, monkeypatch):
    """``metrics`` and ``metrics_spread`` understate MP/MI too, not just the comparison.

    A consumer reading ``metrics.MP_bytes`` never looks at ``savings``, so the metric
    fields are named directly. One key covers ``metrics`` and ``metrics_spread`` because
    both are keyed by the same field names.
    """
    denied = _partial(cpu=0.55, rss=8 * MiB, denials=7)
    _feed(monkeypatch, denied, _partial(cpu=0.55, rss=8 * MiB, denials=7))
    rep = measure(command=PASSING, cwd=project, label="degraded", repeat=2)

    degraded = rep["measurement"]["degraded_metrics"]
    assert degraded == {
        "MP_bytes": "memory_not_carried_forward",
        "MI_byte_seconds": "memory_not_carried_forward",
    }
    # The one key has to label all three places, so it must be keyed like all three.
    assert set(degraded) <= set(rep["metrics"])
    assert set(degraded) <= set(rep["metrics_spread"])
    assert rep["measurement"]["confidence"] == "measured"  # the CPU series is fine
    assert "process_tree_unavailable_reason" not in rep["measurement"]
    assert "not_comparable_reason" not in rep["baseline"]
    # Summed across the repeats: a denial in a non-representative run is still a denial.
    assert rep["measurement"]["process_tree_denials"] == 14
    assert "14 sample tick(s)" in rep["headline"]["summary"]
    assert "MEASUREMENT INVALID" not in rep["headline"]["summary"]


def test_a_partially_denied_run_explains_the_asymmetry_in_prose(project, monkeypatch):
    """The savings line beside this says ET_cpu improved; a reader needs to know why
    MP and MI are simply missing rather than assume they did not move."""
    _feed(monkeypatch, _healthy(), _partial(cpu=0.50, rss=8 * MiB, denials=12))
    measure(command=PASSING, cwd=project, label="partial", repeat=1)
    rep = measure(command=PASSING, cwd=project, label="partial", repeat=1)
    summary = rep["headline"]["summary"]

    assert "carried forward per PID" in summary
    assert "understated" in summary
    assert "savings are withheld" in summary
    assert "does not anchor a baseline" in summary


def test_a_transiently_denied_run_refuses_the_anchor_so_the_next_clean_run_gets_it(
    project, monkeypatch
):
    """A partial anchor here would trade a temporary problem for a permanent one.

    ``process_tree_denials`` without ``process_tree_unavailable_reason`` means some child
    *was* read, so the refusal was chance rather than policy — a flaky tick, not a sandbox.
    Anchoring ET-only on it would let one such tick on the first run of a label deny that
    label its memory comparison forever, since an anchor is written once and a later run
    may not complete it. Refusing outright keeps the damage temporary, which is the whole
    difference between this path and the sandboxed one.
    """
    _feed(monkeypatch, _partial(cpu=0.55, rss=8 * MiB, denials=3), _healthy())
    first = measure(command=PASSING, cwd=project, label="partial", repeat=1)

    assert first["baseline"]["is_baseline_snapshot"] is False
    # The casualty that actually triggered the refusal: memory, not CPU — the per-PID
    # counters carried the CPU total through the denied ticks.
    assert first["baseline"]["not_captured_reason"] == "memory_not_carried_forward"
    assert server._store(project).get("partial") is None

    # ...and the next clean run takes the label with all four metrics, as it always did.
    later = measure(command=PASSING, cwd=project, label="partial", repeat=1)
    assert later["baseline"]["is_baseline_snapshot"] is True
    assert later["baseline"]["metrics"]["MP_bytes"] == 16 * MiB
    assert "anchor_omitted_metrics" not in later["baseline"]


def test_a_transiently_denied_run_does_not_become_the_next_run_reference(project, monkeypatch):
    """The history record gets the same treatment as the anchor, for the same reason.

    Its understated MP/MI would be the next run's ``previous``, moving the error forward a
    step — and a transient denial is exactly the case where waiting one run costs nothing,
    because the next clean run supplies a complete reference.
    """
    _feed(monkeypatch, _healthy(), _partial(cpu=0.50, rss=8 * MiB, denials=9), _healthy())
    measure(command=PASSING, cwd=project, label="hist2", repeat=1)
    degraded = measure(command=PASSING, cwd=project, label="hist2", repeat=1)
    recovered = measure(command=PASSING, cwd=project, label="hist2", repeat=1)

    assert degraded["convergence"]["iterations"] == 1  # not an iteration of the loop
    assert recovered["convergence"]["iterations"] == 2
    # Scored against the last clean run, so identical memory shows no change — not the
    # "regression" the understated record would have implied (it holds the *smaller*
    # number, so the honest run measured against it reads as worse).
    assert recovered["convergence"]["marginal_savings"]["savings_MP"] == pytest.approx(0.0)


# --- a healthy run pays nothing -------------------------------------------


def test_a_healthy_run_gains_only_the_provenance_key(project, monkeypatch):
    """Keys for non-news are a cost every caller pays on every call.

    ``cpu_accounting`` is the deliberate exception, and the only one. It is unconditional
    because it is the provenance of the headline cost metric — kernel and sampled ET_cpu
    differ by a factor on spawn-heavy work, so a caller holding two numbers has to know
    which kind each is — and because it goes into the baseline fingerprint, where
    ``compare_context`` can only compare keys that both sides carry. A key that vanished
    whenever it was "normal" could never flag the migration it exists to flag.
    """
    _feed(monkeypatch, _healthy(), _healthy())
    anchor = measure(command=PASSING, cwd=project, label="clean", repeat=1)
    compared = measure(command=PASSING, cwd=project, label="clean", repeat=1)

    for rep in (anchor, compared):
        assert rep["measurement"]["confidence"] == "measured"
        assert "process_tree_unavailable_reason" not in rep["measurement"]
        assert "process_tree_denials" not in rep["measurement"]
        assert "not_captured_reason" not in rep["baseline"]
        assert "not_comparable_reason" not in rep["baseline"]
        assert "degraded_metrics" not in rep["measurement"]
        assert "savings_withheld" not in rep["baseline"]
        assert rep["measurement"]["cpu_accounting"] == "kernel"
        assert "cpu_accounting_reason" not in rep["measurement"]  # nothing to explain
        blob = json.dumps(rep)
        assert "process_tree" not in blob
        assert "tree_unsampled" not in blob
        assert "memory_not_carried_forward" not in blob
        assert "cpu_accounting_changed" not in blob
        assert "MEASUREMENT INVALID" not in blob
        assert "PARTIALLY INVALID" not in blob
    assert compared["savings"]["savings_ET_cpu"] is not None
    assert set(compared["savings"]) == {
        "savings_ET_wall",
        "savings_ET_cpu",
        "savings_MP",
        "savings_MI",
    }


# --- CPU the kernel never got to count ------------------------------------


def test_a_leaked_process_is_disclosed_and_its_cpu_comparison_withheld(project, monkeypatch):
    """The mirror of sub-tick loss, and the reason kernel-authoritative is not enough alone.

    ``rusage`` covers reaped descendants, so a workload that leaves a process running has
    its CPU attributed to nobody. Reported at 0.007 s against 0.41 s in a real measurement.
    ET_cpu is therefore a degraded *value* here — unlike the accounting-change case, where
    the value is fine and only the reference is wrong.
    """
    _feed(monkeypatch, _healthy(), _run(cpu=0.55, rss=16 * MiB, kernel_cpu=0.02))
    measure(command=PASSING, cwd=project, label="leak", repeat=1)
    rep = measure(command=PASSING, cwd=project, label="leak", repeat=1)

    assert rep["measurement"]["cpu_unattributed_s"] == pytest.approx(0.53, abs=0.01)
    assert rep["measurement"]["degraded_metrics"] == {"ET_cpu_s": "processes_left_unreaped"}
    assert rep["baseline"]["savings_withheld"] == {"savings_ET_cpu": "processes_left_unreaped"}
    assert set(rep["savings"]) == {"savings_ET_wall", "savings_MP", "savings_MI"}

    summary = rep["headline"]["summary"]
    assert "still running when the run ended" in summary
    assert "left a process behind" in summary
    assert "0.53" in summary  # the magnitude, so the disclosure is actionable


def test_a_run_that_leaked_a_process_cannot_anchor_either(project, monkeypatch):
    """The write-once trap, applied to the metric we just refused to compare.

    An anchor holding 0.005 s for a workload that really burned 0.39 s would make every
    later honest run of the same code report an enormous regression, forever and
    indistinguishably from a real one. Exactly the argument that keeps a blinded run from
    anchoring, so it has to reach this case too.
    """
    _feed(monkeypatch, _run(cpu=0.55, rss=16 * MiB, kernel_cpu=0.02), _healthy())
    leaked = measure(command=PASSING, cwd=project, label="leak", repeat=1)

    assert leaked["baseline"]["is_baseline_snapshot"] is False
    assert leaked["baseline"]["not_captured_reason"] == "processes_left_unreaped"
    assert server._store(project).get("leak") is None

    later = measure(command=PASSING, cwd=project, label="leak", repeat=1)
    assert later["baseline"]["is_baseline_snapshot"] is True
    assert later["baseline"]["metrics"]["ET_cpu_s"] == pytest.approx(0.55)


def test_a_blinded_run_does_not_publish_a_wrapper_only_wattage_in_prose(project, monkeypatch):
    """The `energy` block and the sentence beside it must make the same call.

    A block reading ``available: false`` next to a summary quoting a confident wattage is
    worse than either alone: the summary is the part an agent acts on, and the number in it
    came from a utilization series covering the wrapper shell.
    """
    _feed(monkeypatch, _blind_kernel())
    summary = measure(command=PASSING, cwd=project, label="blind", repeat=1)["headline"]["summary"]

    assert "Energy≈" not in summary
    assert "peak power" not in summary
    # ...while the sentence that *reports* energy as unavailable is still there.
    assert "modeled energy and IO rest on the same series" in summary


def test_a_blinded_sampler_is_never_mistaken_for_a_leaked_process(project, monkeypatch):
    """The two disclosures must not collide.

    Under tree blindness the sampled figure is tiny and the kernel figure is whole, which
    is the *opposite* inequality — so a sandboxed host gets the blindness warning and not a
    spurious accusation of leaking processes.
    """
    _feed(monkeypatch, _blind_kernel())
    rep = measure(command=PASSING, cwd=project, label="blind", repeat=1)

    assert "cpu_unattributed_s" not in rep["measurement"]
    assert "ET_cpu_s" not in rep["measurement"]["degraded_metrics"]
    assert "left a process behind" not in rep["headline"]["summary"]


# --- the permanently sandboxed host, end to end ----------------------------


def test_a_permanently_sandboxed_host_can_still_iterate_on_cpu(project, monkeypatch):
    """The outcome the partial anchor exists for, start to finish.

    Every other denial response treats the problem as environmental and therefore
    temporary. On a host whose sandbox refuses process-tree enumeration as *policy* it is
    permanent, so an all-or-nothing anchor was never captured and kernel accounting handed
    that user a correct ET_cpu with nothing to compare it against — the tool measured
    perfectly and told them nothing.
    """
    _feed(
        monkeypatch,
        _blind_kernel(),
        _run(
            cpu=0.0036,
            rss=2 * MiB,
            tree_reason="access_denied",
            denials=53,
            processes=1,
            kernel_cpu=0.44,
        ),
    )
    first = measure(command=PASSING, cwd=project, label="sandboxed", repeat=1)
    second = measure(command=PASSING, cwd=project, label="sandboxed", repeat=1)

    assert first["baseline"]["is_baseline_snapshot"] is True
    # 0.55 s -> 0.44 s of kernel-counted CPU is a real 20% improvement, and it is reported.
    assert second["savings"]["savings_ET_cpu"] == pytest.approx(0.2, abs=0.01)
    assert second["savings_significance"]["savings_ET_cpu"]["significant"] is True
    # ...and nothing anywhere claims a memory comparison, in either direction.
    assert "savings_MP" not in second["savings"]
    assert "savings_MI" not in second["savings"]
    assert second["baseline"]["savings_withheld"] == {
        "savings_MP": "process_tree_unreadable",
        "savings_MI": "process_tree_unreadable",
    }
    assert second["baseline"]["metrics"].keys() == {"ET_wall_s", "ET_cpu_s"}


def test_the_partial_anchor_says_it_is_partial_and_why(project, monkeypatch):
    """A snapshot missing two metrics must be distinguishable from a corrupt one.

    Support conversations turn on this: "the baseline has no MP" is either a deliberate,
    explained decision or a sign the state file is damaged, and the difference is one key.
    """
    _feed(monkeypatch, _blind_kernel(), _blind_kernel())
    measure(command=PASSING, cwd=project, label="why", repeat=1)
    rep = measure(command=PASSING, cwd=project, label="why", repeat=1)

    assert rep["baseline"]["anchor_omitted_metrics"] == {
        "MP_bytes": "process_tree_unreadable",
        "MI_byte_seconds": "process_tree_unreadable",
    }


def test_a_healthy_run_cannot_quietly_complete_a_partial_anchor(project, monkeypatch):
    """Write-once holds for a partial snapshot exactly as for a full one.

    Letting a later run contribute the missing MP/MI would build a reference that never
    existed as a measurement, with its memory half and its CPU half dating from different
    points in the optimization loop — and silently, since nothing would mark the blend.
    """
    _feed(monkeypatch, _blind_kernel(), _healthy(), _healthy())
    measure(command=PASSING, cwd=project, label="mixed", repeat=1)
    healthy = measure(command=PASSING, cwd=project, label="mixed", repeat=1)

    assert set(server._store(project).get("mixed").metrics) == {"ET_wall_s", "ET_cpu_s"}
    # The healthy run measures memory fine; there is simply no reference for it, which
    # `None` already means ("the baseline had no such value") without new machinery.
    assert healthy["metrics"]["MP_bytes"] == 16 * MiB
    assert healthy["savings"]["savings_MP"] is None
    assert healthy["savings_significance"]["savings_MP"]["significant"] is None
    assert healthy["savings"]["savings_ET_cpu"] is not None
    # ...and the reader is told why, and how to get the memory comparison back, since
    # nothing else in an otherwise perfectly healthy report explains the absence.
    summary = healthy["headline"]["summary"]
    assert "captured without MI_byte_seconds, MP_bytes" in summary
    assert "reset_baseline" in summary

    # Resetting is the documented remedy, and it does produce a complete anchor.
    getattr(server.reset_baseline, "fn", server.reset_baseline)(label="mixed", cwd=project)
    fresh = measure(command=PASSING, cwd=project, label="mixed", repeat=1)
    assert set(server._store(project).get("mixed").metrics) == {
        "ET_wall_s",
        "ET_cpu_s",
        "MP_bytes",
        "MP_gb",
        "MI_byte_seconds",
        "MI_gb_seconds",
    }
    assert "anchor_omitted_metrics" not in fresh["baseline"]


def test_policy_blindness_and_a_flaky_tick_are_told_apart_by_the_anchor(project, monkeypatch):
    """The whole narrowing in one test: same denial machinery, opposite anchoring decision.

    ``process_tree_unavailable_reason`` is set only when no tick ever read past the root,
    which is what a sandbox policy produces on every run forever; a denial count on its own
    means some child was read, so the refusal was chance. The first deserves a partial
    anchor because waiting for a clean run is waiting for something that will never come.
    The second must not have one, because a partial anchor is permanent and the problem is
    not — one flaky tick on run 1 would otherwise cost that label its memory comparison for
    good.
    """
    _feed(
        monkeypatch,
        _blind_kernel(),  # policy: nothing past the root, ever
        _partial(cpu=0.55, rss=8 * MiB, denials=1),  # chance: one refused tick
    )
    policy = measure(command=PASSING, cwd=project, label="policy", repeat=1)
    chance = measure(command=PASSING, cwd=project, label="chance", repeat=1)

    assert policy["baseline"]["is_baseline_snapshot"] is True
    assert set(server._store(project).get("policy").metrics) == {"ET_wall_s", "ET_cpu_s"}

    assert chance["baseline"]["is_baseline_snapshot"] is False
    assert server._store(project).get("chance") is None
    # Both runs flag the same damaged metrics — the difference is only what may be frozen.
    assert policy["measurement"]["degraded_metrics"].keys() == {"MP_bytes", "MI_byte_seconds"}
    assert chance["measurement"]["degraded_metrics"].keys() == {"MP_bytes", "MI_byte_seconds"}


def test_a_transient_denial_on_a_sampled_cpu_host_blames_memory_not_cpu(project, monkeypatch):
    """Docker and Windows have no kernel figure, but that does not make ET_cpu the casualty.

    Under a partial denial the per-PID counters carry forward, so a child read
    on any tick keeps its CPU and the sampled total survives — which is what the prose
    beside these numbers already tells the reader. Only *total* blindness leaves the
    sampled ET_cpu covering the wrapper alone. Reporting `memory_not_carried_forward` here
    is therefore right, and it was reachable through a path that meant something else.
    """
    _feed(monkeypatch, _run(cpu=0.55, rss=8 * MiB, denials=4, kernel_cpu=None))
    rep = measure(command=PASSING, cwd=project, label="docker_partial", repeat=1)

    assert rep["measurement"]["cpu_accounting"] == "sampled"
    assert rep["baseline"]["is_baseline_snapshot"] is False
    assert rep["baseline"]["not_captured_reason"] == "memory_not_carried_forward"


def test_a_host_with_no_kernel_accounting_still_refuses_the_anchor_outright(project, monkeypatch):
    """Docker mode and Windows: the denial damaged the only source of ET_cpu there.

    What is left is ET_wall alone, and an anchor holding wall-clock time cannot answer the
    question this tool exists for. The partial anchor is a floor on usefulness, not a rule
    to apply until nothing remains.
    """
    _feed(monkeypatch, _blind())
    rep = measure(command=PASSING, cwd=project, label="docker", repeat=1)

    assert rep["baseline"]["is_baseline_snapshot"] is False
    assert rep["baseline"]["not_captured_reason"] == "process_tree_unreadable"
    assert server._store(project).get("docker") is None


def test_a_leaked_process_still_refuses_the_anchor_outright(project, monkeypatch):
    """Not a partial-anchor case, and worth keeping distinct.

    The sampler saw the whole tree here, so MP and MI are sound — but ET_cpu is an
    undercount by a factor. An anchor whose memory half is trustworthy and whose CPU half
    is arbitrary invites exactly the comparison it cannot support, and unlike a sandbox the
    cause is in the workload, where the user can fix it.
    """
    _feed(monkeypatch, _run(cpu=0.55, rss=16 * MiB, kernel_cpu=0.02))
    rep = measure(command=PASSING, cwd=project, label="leak", repeat=1)

    assert rep["baseline"]["is_baseline_snapshot"] is False
    assert rep["baseline"]["not_captured_reason"] == "processes_left_unreaped"
    assert server._store(project).get("leak") is None


# --- processes too short-lived for the sampler to see at all ---------------


def _subtick() -> RunResult:
    """A spawn storm: the kernel counted 3.2 s, the sampler witnessed 0.54 s of it.

    The measured shape of a 3000-process loop. Nothing is *denied* here — every read the
    sampler attempted succeeded — so none of the denial machinery applies; the processes
    simply began and ended between two ticks.
    """
    return _run(cpu=0.54, rss=16 * MiB, kernel_cpu=3.2, processes=1)


def test_a_run_full_of_sub_tick_processes_says_its_memory_is_understated(project, monkeypatch):
    """The metric with no kernel source is the one that stays wrong, so it must be flagged.

    Kernel accounting repaired ET_cpu, and in doing so it removed the only visible symptom:
    the run now reports a correct CPU total beside an MP and MI built from a series that
    never saw most of the processes. MI is the sharper end of it — it degrades like a sum
    rather than a maximum, and GB-seconds is what serverless billing is denominated in.
    """
    _feed(monkeypatch, _subtick())
    rep = measure(command=PASSING, cwd=project, label="storm", repeat=1)

    degraded = rep["measurement"]["degraded_metrics"]
    assert degraded["MP_bytes"] == "processes_too_short_to_sample"
    assert degraded["MI_byte_seconds"] == "processes_too_short_to_sample"
    # ET_cpu came from the kernel and is *not* degraded — that is the whole asymmetry.
    assert "ET_cpu_s" not in degraded
    assert rep["metrics"]["ET_cpu_s"] == pytest.approx(3.2)
    # The evidence, and a scale for how much memory went unseen.
    assert rep["measurement"]["cpu_unwitnessed_s"] == pytest.approx(3.2 - 0.54, abs=0.01)


def test_missed_processes_flag_the_memory_values_without_withholding_the_comparison(
    project, monkeypatch
):
    """Flagged, not withheld — the one case where those two come apart deliberately.

    The denial errors were environmental: they arrived when the host changed, so the error
    appeared as a *change* and a savings ratio carried all of it. This error is a property
    of the workload's own shape, so it reproduces run to run and largely cancels in the
    ratio. Withholding would delete the memory comparison permanently for every spawn-heavy
    suite, which is the class whose memory most needs optimizing.
    """
    _feed(monkeypatch, _subtick(), _subtick())
    measure(command=PASSING, cwd=project, label="storm", repeat=1)
    rep = measure(command=PASSING, cwd=project, label="storm", repeat=1)

    assert set(rep["savings"]) == {"savings_ET_wall", "savings_ET_cpu", "savings_MP", "savings_MI"}
    assert rep["savings"]["savings_MP"] is not None
    assert rep["savings"]["savings_MI"] is not None
    assert "savings_withheld" not in rep["baseline"]
    assert rep["measurement"]["degraded_metrics"]["MP_bytes"] == "processes_too_short_to_sample"


def test_a_run_that_missed_processes_may_still_anchor(project, monkeypatch):
    """Anchoring stays open here, unlike every denial case, and for a concrete reason.

    A blinded run must not anchor because its error is environmental: the anchor would
    freeze a wrapper-only number that a later healthy run on a normal host contradicts by a
    factor. This error travels with the command instead, so the anchor and everything
    compared against it are wrong in the same direction by the same amount. Refusing to
    anchor would leave a spawn-heavy workload with no baseline at all, forever.
    """
    _feed(monkeypatch, _subtick())
    rep = measure(command=PASSING, cwd=project, label="storm", repeat=1)

    assert rep["baseline"]["is_baseline_snapshot"] is True
    assert "not_captured_reason" not in rep["baseline"]
    assert server._store(project).get("storm") is not None


def test_the_sub_tick_loss_is_explained_in_prose(project, monkeypatch):
    """A CPU-seconds figure reporting on a memory problem cannot stand on its own.

    ``cpu_unwitnessed_s`` is evidence, not the damage; without a sentence tying it to MP and
    MI a reader has no way to know which numbers it indicts. The prose also has to say the
    comparison still stands, or a flagged metric reads as a withheld one.
    """
    _feed(monkeypatch, _subtick())
    summary = measure(command=PASSING, cwd=project, label="storm", repeat=1)["headline"]["summary"]

    assert "too short-lived for the sampler" in summary
    assert "MP and MI" in summary
    assert "understated" in summary
    assert "sample_hz" in summary  # the actionable mitigation


def test_ordinary_sampling_error_is_never_read_as_missed_processes(project, monkeypatch):
    """A false positive silently marks a metric a paying user came for as untrustworthy.

    Every sampled total is a little under the kernel's — the sampler's last tick lands
    before the process exits — so the detector needs both a ratio and an absolute floor.
    Calibrated across 22 healthy shapes at 20-500 Hz; the worst that clears the floor scores
    0.641 against a 0.40 bound.
    """
    _feed(monkeypatch, _run(cpu=0.52, rss=16 * MiB, kernel_cpu=0.55))
    rep = measure(command=PASSING, cwd=project, label="fine", repeat=1)

    assert "cpu_unwitnessed_s" not in rep["measurement"]
    assert "degraded_metrics" not in rep["measurement"]


def test_a_short_run_is_not_accused_of_missing_processes(project, monkeypatch):
    """The floor's own case: a ratio far below the bound on an amount too small to matter.

    ``python -c pass`` samples 0.38 of its kernel total, as low as a 3000-process storm,
    purely because the run is ~20 ms and the first tick lands after some of it. Ratio alone
    would flag the most ordinary workload there is.
    """
    _feed(monkeypatch, _run(cpu=0.008, rss=2 * MiB, kernel_cpu=0.021, processes=1))
    rep = measure(command=PASSING, cwd=project, label="tiny", repeat=1)

    assert "cpu_unwitnessed_s" not in rep["measurement"]
    assert "degraded_metrics" not in rep["measurement"]


def test_a_denied_tree_is_not_also_reported_as_missed_processes(project, monkeypatch):
    """Two causes, one symptom — and the reader can only act on one of them.

    A blinded sampler also witnesses far less CPU than the kernel counted, so this detector
    would fire on every sandboxed run and name the wrong cause: nothing is wrong with the
    workload's process lifetimes, the host refused the reads. `access_denied` is the reason
    that tells a user what to fix.

    The suppression is deliberate and costs no disclosure, which is what the assertions
    below check: in the intersection — a sandboxed host running a spawn-heavy suite — the
    two memory metrics are already called wrong by the stronger and more actionable reason,
    IO is already reported unavailable, and ET_cpu is kernel-counted and so untouched by
    sub-tick loss in the first place. There is nothing the sub-tick flag would add there
    except a second, weaker name for the same damage.
    """
    _feed(monkeypatch, _blind_kernel())
    rep = measure(command=PASSING, cwd=project, label="blind", repeat=1, io=True)

    assert "cpu_unwitnessed_s" not in rep["measurement"]
    assert rep["measurement"]["degraded_metrics"]["MP_bytes"] == "process_tree_unreadable"
    assert rep["measurement"]["degraded_metrics"]["MI_byte_seconds"] == "process_tree_unreadable"
    assert rep["io"] == {"available": False, "reason": "process_tree_unreadable"}
    assert "too short-lived for the sampler" not in rep["headline"]["summary"]


# --- a sampled ET_cpu is a lower bound, and only says so where it matters --


def test_a_sampled_cpu_total_is_caveated_when_the_run_forked(project, monkeypatch):
    """Where no kernel figure exists, the undercount is back and nothing else detects it.

    Docker mode and Windows fall back to the sampled series, which is the exact quantity
    kernel accounting was introduced to replace — 17% of the truth on a spawn-heavy loop.
    The detector above cannot help here: it works by comparing against the kernel figure
    this run does not have. Prose is all that is left.
    """
    _feed(monkeypatch, _run(cpu=0.55, rss=16 * MiB, kernel_cpu=None, processes=7))
    rep = measure(command=PASSING, cwd=project, label="docker", repeat=1)

    summary = rep["headline"]["summary"]
    assert rep["measurement"]["cpu_accounting"] == "sampled"
    assert "sampled rather than counted by the kernel" in summary
    assert "platform_unsupported" in summary  # the existing reason vocabulary, reused
    assert "lower bound" in summary


def test_a_single_process_run_gets_no_sampled_cpu_caveat(project, monkeypatch):
    """A caveat on every Docker run becomes wallpaper, and wallpaper is not read.

    The undercount needs forked children to exist, so it cannot bite a single-process run.
    Gated at three for the same reason as ``_stale_anchor_note``: a plain command is the
    shell plus itself, and sequential children that can vanish need one more.
    """
    _feed(monkeypatch, _run(cpu=0.55, rss=16 * MiB, kernel_cpu=None, processes=2))
    summary = measure(command=PASSING, cwd=project, label="solo", repeat=1)["headline"]["summary"]

    assert "sampled rather than counted by the kernel" not in summary


def test_a_kernel_sourced_run_gets_no_sampled_cpu_caveat(project, monkeypatch):
    """The ordinary POSIX path stays silent, however many processes it forked."""
    _feed(monkeypatch, _run(cpu=0.55, rss=16 * MiB, kernel_cpu=0.55, processes=200))
    summary = measure(command=PASSING, cwd=project, label="many", repeat=1)["headline"]["summary"]

    assert "sampled rather than counted by the kernel" not in summary


# --- energy prose must not pass a machine-wide total off as the workload's --


def test_the_energy_line_separates_the_machine_s_draw_from_the_workload_s(project, monkeypatch):
    """The headline energy figure is not the workload's, in either path.

    The modeled integral is ``∫(P_idle + span·U) dt``, so it carries the idle draw the host
    consumes whether or not the code runs — 88.9% of the printed figure on a real run here.
    The old line named only the *source* (``modeled`` / ``measured, RAPL``) and never the
    scope, which left the one wrong reading as the natural one. ``energy_dynamic_kwh`` is
    the part that is actually about the code.
    """
    _feed(monkeypatch, _healthy())
    rep = measure(command=PASSING, cwd=project, label="e", repeat=1)

    summary = rep["headline"]["summary"]
    assert "whole-machine over the run" in summary
    assert "workload's own draw" in summary
    assert rep["energy"]["scope"] == "machine"
    # The two figures the sentence quotes must be the two the block carries, not one twice.
    assert rep["energy"]["energy_dynamic_kwh"] < rep["energy"]["energy_kwh"]


# --- migrating an anchor captured under the old accounting source ----------


def test_an_anchor_from_before_kernel_accounting_withholds_only_the_cpu_comparison(
    project, monkeypatch
):
    """The migration, through machinery that already existed.

    An anchor captured this morning holds a sampled ET_cpu, which on a spawn-heavy
    workload is several times too small. Comparing a kernel figure against it reports a
    large regression on unchanged code — the same class of lie as the fake savings, in
    the other direction, and not caught by ``anchor_predates_cpu_fix`` because these
    anchors do carry a fingerprint.
    """
    _feed(monkeypatch, _run(cpu=0.09, rss=16 * MiB), _healthy())
    old = measure(command=PASSING, cwd=project, label="mig", repeat=1)
    assert old["baseline"]["is_baseline_snapshot"] is True
    assert old["measurement"]["cpu_accounting"] == "sampled"

    now = measure(command=PASSING, cwd=project, label="mig", repeat=1)

    assert "cpu_accounting" in now["baseline"]["context_changed"]
    assert now["baseline"]["savings_withheld"] == {"savings_ET_cpu": "cpu_accounting_changed"}
    # The other three are unaffected by *how* CPU was counted, so they still compare.
    assert set(now["savings"]) == {"savings_ET_wall", "savings_MP", "savings_MI"}
    assert "not_comparable_reason" not in now["baseline"]
    # ...and it is a degraded *comparison*, not a degraded metric: this run's ET_cpu is
    # the better number, so nothing warns against using its value.
    assert "degraded_metrics" not in now["measurement"]


def test_the_accounting_migration_is_explained_in_prose(project, monkeypatch):
    """Every other withheld comparison is the host's fault or the code's. This one is ours.

    Without saying so, an agent reads a missing ET_cpu saving as a measurement failure
    and goes looking for the problem in its own change.
    """
    _feed(monkeypatch, _run(cpu=0.09, rss=16 * MiB), _healthy())
    measure(command=PASSING, cwd=project, label="mig", repeat=1)
    summary = measure(command=PASSING, cwd=project, label="mig", repeat=1)["headline"]["summary"]

    assert "counted by the kernel" in summary
    assert "different quantities" in summary
    assert "Reset this baseline" in summary


def test_an_anchor_with_no_fingerprint_at_all_is_not_broken_by_the_backfill(project, monkeypatch):
    """``compare_context`` treats a key only one side carries as unknown, not changed.

    That rule is right in general — otherwise every pre-fingerprint baseline would claim
    everything differs — and wrong for exactly this key, since a fingerprint written
    before kernel accounting existed was necessarily sampled. The backfill has to apply to
    a fingerprint that merely lacks the key, and not resurrect one that never existed.
    """
    _feed(monkeypatch, _healthy())
    store = server._store(project)
    store.set_if_absent("legacy", {"ET_wall_s": 0.5, "ET_cpu_s": 0.09}, context=None)

    rep = measure(command=PASSING, cwd=project, label="legacy", repeat=1)

    assert "context_changed" not in rep["baseline"]  # conditional key, nothing to report
    assert "savings_withheld" not in rep["baseline"]
    assert rep["savings"]["savings_ET_wall"] is not None  # still a usable comparison


# --- the energy and io blocks stop presenting root-only numbers ------------


def test_the_energy_block_refuses_to_publish_a_wrapper_only_wattage(project, monkeypatch):
    """Modeled energy is integrated from the utilization series it is handed.

    Under blindness that series is the wrapper shell's, so ``avg_power_w`` beside
    ``confidence: "modeled"`` is a block-local lie — and a machine consumer reading only
    ``report["energy"]`` never sees the top-level ``confidence`` that would warn it. The
    two-key shape ``io`` already uses means a consumer that skips the check gets a
    KeyError rather than a fiction.
    """
    _feed(monkeypatch, _blind())
    rep = measure(command=PASSING, cwd=project, label="blind", repeat=1)

    assert rep["energy"] == {"available": False, "reason": "process_tree_unreadable"}
    assert "avg_power_w" not in rep["energy"]


def test_the_io_block_refuses_to_publish_wrapper_only_volume(project, monkeypatch):
    """Root-only IO is not a small figure, it is a wrong one.

    Reuses the existing ``available: false`` / ``reason`` contract rather than inventing
    a second way to say the same thing.
    """
    _feed(monkeypatch, _blind())
    rep = measure(command=PASSING, cwd=project, label="blind", repeat=1, io=True)

    assert rep["io"] == {"available": False, "reason": "process_tree_unreadable"}


def test_a_healthy_run_keeps_its_full_energy_block(project, monkeypatch):
    _feed(monkeypatch, _healthy())
    rep = measure(command=PASSING, cwd=project, label="clean", repeat=1)

    assert "available" not in rep["energy"]
    assert rep["energy"]["confidence"] == "modeled"
    assert rep["energy"]["avg_power_w"] > 0


def test_a_partially_denied_run_keeps_its_energy_block(project, monkeypatch):
    """Energy integrates CPU utilization, which carries forward like the CPU totals."""
    _feed(monkeypatch, _partial(cpu=0.55, rss=8 * MiB, denials=4))
    rep = measure(command=PASSING, cwd=project, label="partial", repeat=1)

    assert "available" not in rep["energy"]
    assert rep["energy"]["confidence"] == "modeled"


# --- end to end, with the real exception injected -------------------------


def test_injected_permission_error_reaches_the_report(project, monkeypatch):
    """The whole path: psutil -> sampler -> RunResult -> report, on a real workload.

    The fabricated cases above pin the gating; this pins the plumbing between them,
    which no amount of fabrication can. Reproduces the sandboxed host by making the
    real ``psutil.Process.children`` refuse.
    """

    def _denied(self, recursive=False):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(psutil.Process, "children", _denied)

    py = shlex.quote(sys.executable)
    burn = f"{py} -c 'x=sum(i*i for i in range(2_000_000))'"
    rep = measure(
        command=f"for i in 1 2 3 4 5 6; do {burn} & done; wait",
        cwd=project,
        label="injected",
        repeat=1,
    )

    assert rep["passed"] is True
    assert rep["measurement"]["process_count"] == 1  # only the wrapper was ever visible
    assert rep["measurement"]["confidence"] == "tree_unsampled"
    assert rep["measurement"]["process_tree_unavailable_reason"] == "children_access_denied"
    assert rep["measurement"]["process_tree_denials"] > 0
    # Anchors what the host can measure and nothing else, so a permanently sandboxed user
    # still gets a CPU reference to iterate against.
    assert rep["baseline"]["is_baseline_snapshot"] is True
    assert set(server._store(project).get("injected").metrics) == {"ET_wall_s", "ET_cpu_s"}
    # The sampler is blind — `process_count` proves it — yet ET_cpu is right, because the
    # kernel accounted for six burners it was never allowed to look at.
    assert rep["measurement"]["cpu_accounting"] == "kernel"
    assert rep["metrics"]["ET_cpu_s"] > 0.3
    assert "PARTIALLY INVALID" in rep["headline"]["summary"]


class _UnreadableChild:
    """A child the host lists but will not let us read.

    The reads themselves cannot be monkeypatched on ``psutil.Process``: psutil wraps
    ``memory_info``/``cpu_times`` in ``memoize_when_activated`` and ``oneshot()`` reaches
    into those wrappers, so replacing them breaks psutil rather than denying it. Handing
    the sampler an object that refuses instead reproduces the same arrival — a raw
    ``PermissionError`` out of a per-process read — through the real sampler thread,
    runner and report path.
    """

    def __init__(self, pid: int) -> None:
        self.pid = pid

    def oneshot(self):
        return contextlib.nullcontext()

    def is_running(self) -> bool:
        return True

    def memory_info(self):
        raise PermissionError(1, "Operation not permitted")

    def cpu_times(self):
        raise PermissionError(1, "Operation not permitted")


def test_injected_per_process_denial_also_reaches_the_report(project, monkeypatch):
    """The sibling call site, end to end, on a real workload.

    Here ``children()`` works, so ``process_count`` is *correct* while the metrics cover
    only the wrapper — the combination that made this the worse of the two bugs. The
    report must still refuse to anchor and still say ``tree_unsampled``.
    """
    monkeypatch.setattr(
        psutil.Process,
        "children",
        lambda self, recursive=False: [_UnreadableChild(900_000 + i) for i in range(6)],
    )

    py = shlex.quote(sys.executable)
    burn = f"{py} -c 'x=sum(i*i for i in range(2_000_000))'"
    rep = measure(
        command=f"for i in 1 2 3 4 5 6; do {burn} & done; wait",
        cwd=project,
        label="perproc",
        repeat=1,
    )

    assert rep["passed"] is True
    assert rep["measurement"]["process_count"] == 7  # listed and counted — hence the trap
    assert rep["measurement"]["confidence"] == "tree_unsampled"
    assert rep["measurement"]["process_tree_unavailable_reason"] == "process_access_denied"
    assert rep["baseline"]["is_baseline_snapshot"] is True
    assert set(server._store(project).get("perproc").metrics) == {"ET_wall_s", "ET_cpu_s"}
    # This host has kernel accounting, so the six burners' CPU is recovered in full even
    # though not one of them could be read: ~0.1 s each, against the 0.004 s the sampler
    # could see. The memory is still gone, and the prose says exactly that much.
    assert rep["measurement"]["cpu_accounting"] == "kernel"
    assert rep["metrics"]["ET_cpu_s"] > 0.3
    assert set(rep["measurement"]["degraded_metrics"]) == {"MP_bytes", "MI_byte_seconds"}
    assert "PARTIALLY INVALID" in rep["headline"]["summary"]
