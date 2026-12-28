"""Baselines are bound to what produced them.

A baseline used to record only metrics, a timestamp and a spread. Reusing
``label="default"`` with a different test command therefore produced confident
"savings" that were arithmetic over two unrelated measurements — `pytest tests/unit`
against `pytest tests/` is not an optimization, and a 90% "improvement" is just a
smaller test selection.

The policy (2026-07-30 revision) is: **any** fingerprint drift disqualifies the
comparison — the fingerprint only admits keys that change what gets measured, so a
mismatch means the two numbers are not about the same thing. A changed command is the
canonical case and keeps its own reason (``command_changed``); everything else reports
``context_changed`` with the keys named. The two exceptions are the keys whose damage
is provably confined to named metrics (``PER_METRIC_CONTEXT_KEYS``): a changed
``cpu_accounting`` withholds only the ET_cpu comparison, a changed ``sample_hz`` only
the sampled-memory ones — kernel-counted ET_wall/ET_cpu do not care how often the
sampler ticked. The earlier "flagged but still compared" policy for non-command drift
published arithmetic on differently measured numbers: a warmup change alone read as a
14% CPU improvement.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest

from code_performance import server
from code_performance.core import sandbox as _sandbox
from code_performance.core.baseline import compare_context
from code_performance.core.types import RunResult
from tests.hostcaps import requires_child_enumeration

measure = getattr(server.measure, "fn", server.measure)

_PY = shlex.quote(sys.executable)
CMD_A = f"{_PY} -c 'import time; time.sleep(0.12)'"
CMD_B = f"{_PY} -c 'import time; time.sleep(0.13)'"  # different text, same shape


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(tmp_path / "state"))


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return str(path)


def test_the_baseline_records_what_produced_it(project):
    measure(command=CMD_A, cwd=project, label="bind", repeat=2, sample_hz=50.0)

    stored = server._store(project).get("bind")
    assert stored is not None
    assert stored.context["command"] == CMD_A
    assert stored.context["sample_hz"] == 50.0
    assert stored.context["isolation"] == "none"
    assert stored.context["cpuset"] is None  # unpinned: nothing to drift against
    assert "image_digest" not in stored.context  # not docker: unknown, never None
    assert stored.context["warmup_runs"] == 0
    # Hardware identity travels with the anchor: baselines are compared
    # across machines, where the same code legitimately measures differently.
    assert stored.context["machine"]
    assert stored.context["cpu_count"] > 0


def test_an_unchanged_command_compares_normally(project):
    measure(command=CMD_A, cwd=project, label="bind", repeat=2)
    rep = measure(command=CMD_A, cwd=project, label="bind", repeat=2)

    assert "savings_ET_cpu" in rep["savings"]
    assert "context_changed" not in rep["baseline"]
    assert "not_comparable_reason" not in rep["baseline"]


def test_a_different_command_withholds_savings(project):
    measure(command=CMD_A, cwd=project, label="bind", repeat=2)
    rep = measure(command=CMD_B, cwd=project, label="bind", repeat=2)

    assert rep["passed"] is True  # the run itself was fine
    assert rep["baseline"]["context_changed"] == ["command"]
    assert rep["baseline"]["not_comparable_reason"] == "command_changed"
    # No fabricated comparison, and the summary says why rather than going quiet.
    assert rep["savings"] == {}
    assert rep["savings_significance"] == {}
    assert rep["convergence"]["per_metric"] == {}
    assert "Savings withheld" in rep["headline"]["summary"]
    assert "different command" in rep["headline"]["summary"]
    # The original anchor is untouched: it is still the reference for CMD_A.
    assert server._store(project).get("bind").context["command"] == CMD_A


@requires_child_enumeration
def test_sample_rate_drift_withholds_only_the_sampled_metrics(project):
    """`sample_hz` is per-metric drift: MP/MI are read off the sampled series, so a
    different rate measures the sampling, not the code — but ET_wall/ET_cpu are
    kernel-counted and honestly still compare.
    """
    measure(command=CMD_A, cwd=project, label="bind", repeat=2, sample_hz=50.0)
    rep = measure(command=CMD_A, cwd=project, label="bind", repeat=2, sample_hz=100.0)

    assert rep["baseline"]["context_changed"] == ["sample_hz"]
    assert "not_comparable_reason" not in rep["baseline"]
    assert "savings_ET_cpu" in rep["savings"]
    assert "savings_MP" not in rep["savings"]
    assert rep["baseline"]["savings_withheld"] == {
        "savings_MP": "sample_rate_changed",
        "savings_MI": "sample_rate_changed",
    }


def test_warmup_is_part_of_the_fingerprint_but_repeat_is_not(project):
    measure(command=CMD_A, cwd=project, label="bind", repeat=2, warmup=0)

    # `repeat` changes only the precision of the estimate (already in metrics_spread).
    same = measure(command=CMD_A, cwd=project, label="bind", repeat=3, warmup=0)
    assert "context_changed" not in same["baseline"]

    # `warmup` decides whether one-time build cost sits inside the measured window,
    # which changes what the numbers mean — so the comparison is withheld whole.
    drifted = measure(command=CMD_A, cwd=project, label="bind", repeat=2, warmup=1)
    assert drifted["baseline"]["context_changed"] == ["warmup_runs"]
    assert drifted["baseline"]["not_comparable_reason"] == "context_changed"
    assert drifted["savings"] == {}
    assert "Savings withheld" in drifted["headline"]["summary"]
    assert "different measurement conditions" in drifted["headline"]["summary"]


def test_baselines_captured_before_fingerprints_still_compare(project):
    """Anchors already on disk have no context; they must not all look changed."""
    store = server._store(project)
    store.set_if_absent(
        "legacy",
        {"ET_wall_s": 1.0, "ET_cpu_s": 1.0, "MP_bytes": 1_000_000, "MI_byte_seconds": 1e6},
    )
    rep = measure(command=CMD_A, cwd=project, label="legacy", repeat=2)

    assert "context_changed" not in rep["baseline"]
    assert "savings_ET_cpu" in rep["savings"]


def test_a_fingerprintless_anchor_is_flagged_only_for_forking_workloads():
    """A missing fingerprint dates the anchor to before the per-PID CPU fix.

    Such an anchor under-counts ``ET_cpu`` for workloads that fork, so comparing against
    it can manufacture a regression. The gate is "did this run create children at all",
    not the 50-process `spawn_heavy` threshold: the reproduction lost 85% of its CPU with
    seven processes. It must still stay quiet for a single-process run that merely
    happens to have an old baseline.
    """
    from code_performance.core.baseline import BaselineSnapshot

    legacy = BaselineSnapshot(
        captured_at="2026-07-01T00:00:00+00:00",
        metrics={"ET_wall_s": 1.0, "ET_cpu_s": 1.0, "MP_bytes": 1_000_000},
    )
    assert legacy.context == {}
    fingerprinted = BaselineSnapshot(
        captured_at="2026-07-29T00:00:00+00:00",
        metrics=legacy.metrics,
        context={"command": "x"},
    )

    def flagged(baseline, process_count):
        rep = _report(baseline=baseline, process_count=process_count)
        return "anchor_predates_cpu_fix" in rep["baseline"]

    # 7 is the reproduction's shape: a shell plus six sequential children.
    assert flagged(legacy, 7) is True
    assert flagged(legacy, 2) is False  # shell + command only: no child could vanish
    assert flagged(fingerprinted, 7) is False  # captured after the fix
    # Well below the 50-process spawn_heavy threshold, the caveat must still be in prose.
    summary = _report(baseline=legacy, process_count=7)["headline"]["summary"]
    assert "Caveat" in summary and "Spawn-heavy" not in summary


def _report(*, baseline, process_count):
    """Minimal `build_report` call: only the baseline and spawn shape matter here."""
    from code_performance.core.analyzer import Metrics, compute_derived
    from code_performance.core.reporter import build_report
    from code_performance.core.types import RunResult

    metrics = Metrics(ET_wall_s=1.0, ET_cpu_s=1.0, MP_bytes=1_000_000, MI_byte_seconds=1e6)
    return build_report(
        label="legacy",
        command="cmd",
        run=RunResult(exit_code=0, duration_wall_s=1.0),
        metrics=metrics,
        derived=compute_derived(metrics),
        baseline=baseline,
        is_baseline_snapshot=False,
        sample_hz=100.0,
        process_count=process_count,
    )


def test_sample_rate_drift_withholds_sampled_et_cpu_too():
    """The per-metric carve-out's premise — "kernel-counted times never see the
    sampler" — only holds when the counting was kernel. Where the platform gave no
    kernel figure (docker mode, hosts without `wait4`), ET_cpu is read off the same
    rate-sensitive series as MP/MI: field-reproduced as a 50% ET_cpu "marginal" from
    a rate change alone.
    """
    from code_performance.core.analyzer import Metrics, compute_derived
    from code_performance.core.baseline import BaselineSnapshot
    from code_performance.core.reporter import build_report
    from code_performance.core.types import RunResult

    metrics = Metrics(ET_wall_s=1.0, ET_cpu_s=1.0, MP_bytes=1_000_000, MI_byte_seconds=1e6)
    baseline = BaselineSnapshot(
        captured_at="2026-07-30T00:00:00+00:00",
        metrics={"ET_wall_s": 2.0, "ET_cpu_s": 2.0, "MP_bytes": 2_000_000, "MI_byte_seconds": 2e6},
        context={"sample_hz": 50.0},
    )

    def report(accounting):
        return build_report(
            label="rate",
            command="cmd",
            run=RunResult(exit_code=0, duration_wall_s=1.0),
            metrics=metrics,
            derived=compute_derived(metrics),
            baseline=baseline,
            is_baseline_snapshot=False,
            sample_hz=100.0,
            context_changed=["sample_hz"],
            previous_metrics={"ET_wall_s": 2.0, "ET_cpu_s": 2.0},
            previous_context_changed=["sample_hz"],
            cpu_accounting=accounting,
        )

    sampled = report("sampled")
    assert sampled["baseline"]["savings_withheld"]["savings_ET_cpu"] == "sample_rate_changed"
    assert "savings_ET_cpu" not in sampled["savings"]
    assert "savings_ET_cpu" not in sampled["convergence"]["marginal_savings"]
    assert "savings_ET_wall" in sampled["savings"]  # the wall clock is not the sampler's

    kernel = report("kernel")
    assert "savings_ET_cpu" in kernel["savings"]
    assert kernel["baseline"]["savings_withheld"] == {
        "savings_MP": "sample_rate_changed",
        "savings_MI": "sample_rate_changed",
    }


def test_compare_context_only_judges_keys_both_sides_recorded():
    stored = {"command": "pytest -q", "sample_hz": 100}
    assert compare_context(stored, {"command": "pytest -q", "sample_hz": 100.0}) == []
    assert compare_context(stored, {"command": "pytest", "sample_hz": 100}) == ["command"]
    # A field we start recording later is unknown for old anchors, not changed.
    assert compare_context(stored, {**stored, "isolation": "cpuset"}) == []
    assert compare_context(None, stored) == []


# --- the history record is bound the same way -----------------------------------
#
# The last-run record is overwritten even on runs whose *anchor* comparison is
# withheld (a changed command still iterates its own series), so the record and the
# anchor can legitimately describe different commands — which is why the marginal
# comparison must be gated on the record's own fingerprint and not the anchor's.
# Before it was, an A→B→A command sequence reported the return to A as a ~90%
# marginal "improvement" over B.


def test_the_fingerprint_records_which_cores_and_which_image_content(monkeypatch):
    """The count alone is not the pinning, and the tag alone is not the toolchain.

    On a hybrid CPU, two performance cores and two efficiency cores are "2 cores"
    with very different ET_wall; a mutable tag (`python:3.12-slim`) names different
    images on different days. The fingerprint records the *effective* cpuset and
    what the tag *resolved to*, so both drifts flag themselves.
    """
    plan = _sandbox.IsolationPlan(
        mode="docker",
        requested="docker",
        image="python:3.12-slim",
        cpuset="4-5",
        cores=(4, 5),
    )
    monkeypatch.setattr(server, "docker_image_digest", lambda image: "sha256:abc123")
    ctx = server._measurement_context(
        command="x",
        language=None,
        plan=plan,
        sample_hz=100.0,
        warmup_runs=0,
        cpu_accounting="kernel",
    )
    assert ctx["cpuset"] == "4-5"
    assert ctx["pinned_cpus"] == 2
    assert ctx["image_digest"] == "sha256:abc123"

    # An unresolvable digest is unknown, not drift: the key is omitted entirely, so
    # `compare_context` never weighs it against a side that did resolve one.
    monkeypatch.setattr(server, "docker_image_digest", lambda image: None)
    ctx = server._measurement_context(
        command="x",
        language=None,
        plan=plan,
        sample_hz=100.0,
        warmup_runs=0,
        cpu_accounting="kernel",
    )
    assert "image_digest" not in ctx

    # Outside docker mode there is no image to resolve — and no CLI call to pay for.
    def _boom(image):
        raise AssertionError("digest must not be resolved outside docker mode")

    monkeypatch.setattr(server, "docker_image_digest", _boom)
    ctx = server._measurement_context(
        command="x",
        language=None,
        plan=_sandbox.IsolationPlan(mode="none", requested="none"),
        sample_hz=100.0,
        warmup_runs=0,
        cpu_accounting="kernel",
    )
    assert "image_digest" not in ctx


def test_artifact_resolution_identifies_the_executable(tmp_path):
    """The record is the first real token's resolved file — env prefixes skipped,
    shell keywords and unresolvable names yielding no record rather than a wrong one."""
    prog = tmp_path / "prog.sh"
    prog.write_text("#!/bin/sh\nexit 0\n")
    prog.chmod(0o755)

    art = server._resolve_artifact("./prog.sh --fast", str(tmp_path))
    assert art is not None
    assert art["path"] == str(prog.resolve())
    assert art["size_bytes"] == prog.stat().st_size
    assert len(art["sha256"]) == 64

    # env/VAR= prefixes are the workaround this rides along with; skip them.
    prefixed = server._resolve_artifact("env DOTNET_ROOT=/x ./prog.sh", str(tmp_path))
    assert prefixed is not None and prefixed["path"] == str(prog.resolve())

    # A shell keyword is not an executable; unknown must stay absent, never wrong.
    assert server._resolve_artifact("for i in 1 2; do true; done", str(tmp_path)) is None
    assert server._resolve_artifact("definitely-not-on-path-xyz --flag", str(tmp_path)) is None


def test_a_swapped_binary_behind_the_same_command_is_disclosed_not_disqualified(project):
    """The field report's provenance gap: an AOT binary swapped in at the anchor's
    exact path produced a +78% "win" nothing in the report disclosed. The artifact is
    a record, not drift — in a compiled loop it changes on every honest iteration, so
    disqualifying on it would break the optimization loop itself. Disclosed as
    `baseline.artifact_changed`; the savings stand.
    """
    prog = Path(project) / "prog.sh"
    prog.write_text("#!/bin/sh\nsleep 0.05\n")
    prog.chmod(0o755)

    first = measure(command="./prog.sh", cwd=project, label="artifact", repeat=2)
    assert "artifact_changed" not in first["baseline"]
    stored = server._store(project).get("artifact")
    assert stored.context["artifact"]["path"] == str(prog.resolve())

    prog.write_text("#!/bin/sh\nsleep 0.02\n")  # the "optimized" artifact, same command
    rep = measure(command="./prog.sh", cwd=project, label="artifact", repeat=2)

    assert rep["baseline"]["artifact_changed"] is True
    assert "context_changed" not in rep["baseline"]  # a record, never drift
    assert "not_comparable_reason" not in rep["baseline"]
    assert "savings_ET_wall" in rep["savings"] or "savings_ET_cpu" in rep["savings"]
    # Vs-previous: this iteration's rebuild landed.
    assert rep["convergence"]["previous_artifact_changed"] is True

    # A run with *no* rebuild: the anchor-relative flag stays true forever (decayed
    # to a constant), while the vs-previous one reads false — the stale-build tell
    # for a caller who believes they changed the code.
    stale = measure(command="./prog.sh", cwd=project, label="artifact", repeat=2)
    assert stale["baseline"]["artifact_changed"] is True
    assert stale["convergence"]["previous_artifact_changed"] is False


def test_toolchain_artifacts_never_carry_the_previous_run_flag(project):
    """`/usr/bin/python` is stable by nature: reporting `false` for it on every call
    of an interpreted project would be a permanent non-news key. The
    vs-previous disclosure is scoped to artifacts inside the measured project."""
    measure(command=CMD_A, cwd=project, label="tool", repeat=2)
    rep = measure(command=CMD_A, cwd=project, label="tool", repeat=2)

    assert "previous_artifact_changed" not in rep["convergence"]


def test_the_history_record_carries_the_same_fingerprint_as_the_anchor(project):
    measure(command=CMD_A, cwd=project, label="hist", repeat=2, sample_hz=50.0)

    rec = server._history(project).get("hist")
    assert rec is not None
    assert rec.context["command"] == CMD_A
    assert rec.context["sample_hz"] == 50.0


def test_a_command_round_trip_does_not_fabricate_marginal_savings(project):
    """A→B→A: B overwrote the history, so the return to A has only B to compare with.

    Comparing them would present two different workloads as one optimization step. The
    anchor comparison (A against the A anchor) is legitimate and must survive the
    detour; only the marginal one is withheld, and the report says which and why.
    """
    measure(command=CMD_A, cwd=project, label="aba", repeat=2)
    measure(command=CMD_B, cwd=project, label="aba", repeat=2)
    rep = measure(command=CMD_A, cwd=project, label="aba", repeat=2)

    assert rep["convergence"]["marginal_savings"] == {}
    assert rep["convergence"]["per_metric"] == {}
    assert rep["convergence"]["previous_context_changed"] == ["command"]
    assert rep["convergence"]["previous_not_compared_reason"] == "command_changed"
    # The anchor still matches this run's command, so baseline savings stand.
    assert "savings_ET_cpu" in rep["savings"]
    assert "not_comparable_reason" not in rep["baseline"]


def test_marginal_needs_no_anchor_to_refuse_a_cross_command_comparison(project, monkeypatch):
    """The old gate read the *anchor's* command, so an unanchored label had no gate.

    A run too short to sample records its kernel-counted CPU but anchors nothing — and a
    different command measured next used to sail into a marginal comparison with it, unflagged.
    """
    with monkeypatch.context() as m:
        short = RunResult(exit_code=0, duration_wall_s=0.01, samples=[], cpu_kernel_s=0.01)
        m.setattr(server, "run_and_measure", lambda *a, **k: short)
        first = measure(command="true", cwd=project, label="loose", repeat=2)
    assert first["baseline"]["not_captured_reason"] == "no_samples"  # no anchor...
    assert server._history(project).get("loose") is not None  # ...but a record

    rep = measure(command=CMD_A, cwd=project, label="loose", repeat=2)
    assert rep["convergence"]["marginal_savings"] == {}
    assert rep["convergence"]["previous_not_compared_reason"] == "command_changed"


def test_a_new_command_series_keeps_its_marginal_signal_under_a_foreign_anchor(project):
    """The other direction the anchor-command proxy got wrong: B iterated under an
    A-anchored label. The anchor comparison is rightly withheld, but B-vs-previous-B
    is exactly the "did the last step help?" question, and it used to be denied.
    """
    measure(command=CMD_A, cwd=project, label="series", repeat=2)
    measure(command=CMD_B, cwd=project, label="series", repeat=2)
    rep = measure(command=CMD_B, cwd=project, label="series", repeat=2)

    assert rep["baseline"]["not_comparable_reason"] == "command_changed"  # vs the A anchor
    assert rep["savings"] == {}
    assert rep["convergence"]["marginal_savings"].get("savings_ET_cpu") is not None
    assert "previous_context_changed" not in rep["convergence"]


def test_warmup_drift_withholds_the_marginal_comparison_too(project):
    """The reproduction that forced the 2026-07-30 policy revision: changing only
    ``warmup`` flagged ``previous_context_changed: ["warmup_runs"]`` and then reported
    a 14% CPU "improvement" anyway — build cost leaving the measured window, read as
    an optimization step — and advanced the convergence signal on it.
    """
    measure(command=CMD_A, cwd=project, label="warm", repeat=2, warmup=1)
    rep = measure(command=CMD_A, cwd=project, label="warm", repeat=2, warmup=0)

    assert rep["convergence"]["previous_context_changed"] == ["warmup_runs"]
    assert rep["convergence"]["previous_not_compared_reason"] == "context_changed"
    assert rep["convergence"]["marginal_savings"] == {}
    assert rep["convergence"]["per_metric"] == {}


def test_sample_rate_drift_keeps_the_marginal_et_signal(project):
    """Per-metric drift applies to the marginal comparison the same way as to the
    anchor's: a re-sampled series invalidates MP/MI, not the kernel-counted times.
    """
    measure(command=CMD_A, cwd=project, label="rate", repeat=2, sample_hz=50.0)
    rep = measure(command=CMD_A, cwd=project, label="rate", repeat=2, sample_hz=100.0)

    assert rep["convergence"]["previous_context_changed"] == ["sample_hz"]
    assert "previous_not_compared_reason" not in rep["convergence"]
    assert rep["convergence"]["marginal_savings"].get("savings_ET_cpu") is not None
    assert "savings_MP" not in rep["convergence"]["marginal_savings"]


@requires_child_enumeration
def test_anchor_drift_does_not_poison_a_clean_marginal_series(project):
    """Reference-drift withholds bind to their own reference. An anchor from the
    sampled-CPU era (or captured at another sample rate) says nothing about two
    later runs measured identically — folding the anchor's withholds into the
    marginal comparison used to deny exactly that honest signal.
    """
    measure(command=CMD_A, cwd=project, label="poison", repeat=2, sample_hz=50.0)
    measure(command=CMD_A, cwd=project, label="poison", repeat=2, sample_hz=100.0)
    rep = measure(command=CMD_A, cwd=project, label="poison", repeat=2, sample_hz=100.0)

    # Anchor comparison: memory withheld (the anchor sampled at 50 Hz).
    assert rep["baseline"]["savings_withheld"] == {
        "savings_MP": "sample_rate_changed",
        "savings_MI": "sample_rate_changed",
    }
    # Marginal comparison: the previous run matches this one exactly — full signal.
    assert "previous_context_changed" not in rep["convergence"]
    assert rep["convergence"]["marginal_savings"].get("savings_MP") is not None


def test_history_records_before_fingerprints_still_compare(project):
    """Same rule as legacy anchors: an absent context is unknown, not changed."""
    measure(command=CMD_A, cwd=project, label="old", repeat=2)
    history = server._history(project)
    data = history._load()
    data["old"].pop("context")  # a record written before fingerprints existed
    history._save(data)

    rep = measure(command=CMD_A, cwd=project, label="old", repeat=2)
    assert rep["convergence"]["marginal_savings"].get("savings_ET_cpu") is not None


@pytest.mark.skipif(
    not _sandbox._affinity_supported() or len(_sandbox._available_cores()) < 2,
    reason="re-pinning needs Linux sched_setaffinity and >= 2 available CPUs",
)
def test_re_pinning_is_context_drift_that_disqualifies_the_comparison(project):
    """The isolation *mode* alone is not the isolation: pinning to 1 core vs 2 changes
    ET_wall, parallelism and modeled power by construction, and `cpu_count` (the
    host's) never moves to say so. Re-pinning is a machine change, so comparing
    across it would report the pinning, not the code.
    """
    measure(command=CMD_A, cwd=project, label="pin", repeat=2, isolation="cpuset", pin_cores=1)
    rep = measure(
        command=CMD_A, cwd=project, label="pin", repeat=2, isolation="cpuset", pin_cores=2
    )

    assert rep["baseline"]["context_changed"] == ["cpuset", "pinned_cpus"]
    assert rep["baseline"]["not_comparable_reason"] == "context_changed"
    assert rep["savings"] == {}
