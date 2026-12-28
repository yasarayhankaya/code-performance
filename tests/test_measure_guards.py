"""Input bounds, unsampled runs, and the pinned-core utilization denominator.

Three unrelated hardening fixes from the 2026-07-29 review, grouped because they all
guard the boundary between what a caller asks for and what we can honestly report:

- an out-of-range argument fails fast with a named field instead of committing the
  caller to an unbounded run or a NaN sleep interval;
- a run the sampler never attached to is a placeholder (ET_cpu copied from wall time,
  zero memory), so it is labelled `unsampled` and cannot anchor a baseline;
- a run pinned to a subset of CPUs is scored against *those* CPUs, or modeled power
  collapses by the pinning ratio.
"""

from __future__ import annotations

import pytest

from code_performance import server
from code_performance.core.environment import probe_environment
from code_performance.core.types import RunResult
from tests.hostcaps import requires_child_enumeration

measure = getattr(server.measure, "fn", server.measure)

PASSING = "python -c 'pass'"


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(tmp_path / "state"))


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return str(path)


# --- input bounds ---------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"repeat": 0}, "repeat"),
        ({"repeat": 10_000}, "repeat"),  # would run for hours
        ({"warmup": -1}, "warmup"),
        ({"warmup": 500}, "warmup"),
        ({"sample_hz": 0}, "sample_hz"),
        ({"sample_hz": float("nan")}, "sample_hz"),  # NaN sleep interval spins
        ({"sample_hz": float("inf")}, "sample_hz"),
        ({"sample_hz": 1e9}, "sample_hz"),
        ({"timeout_s": 0}, "timeout_s"),  # would kill the workload instantly
        ({"timeout_s": -5}, "timeout_s"),
        ({"timeout_s": float("nan")}, "timeout_s"),
        ({"noise_floor": 1.5}, "noise_floor"),
        ({"balanced_band": -0.1}, "balanced_band"),
        ({"rho_gb_per_vcpu": 0}, "rho_gb_per_vcpu"),
        ({"p_max_w": -50}, "p_max_w"),
        ({"p_idle_w": float("inf")}, "p_idle_w"),
        # `int()` truncation would silently run 2 repeats against a promise of an
        # integer — a mistyped argument should fail the loud way the others do.
        ({"repeat": 2.9}, "repeat"),
        ({"warmup": 1.5}, "warmup"),
        # `bool` is a subclass of `int`, so these validated as 1 and 0 — a type
        # confusion accepted silently against a prose promise of an integer.
        ({"repeat": True}, "repeat"),
        ({"warmup": False}, "warmup"),
        ({"sample_hz": True}, "sample_hz"),
        ({"timeout_s": True}, "timeout_s"),
        ({"pin_cores": True}, "pin_cores"),
        # `resolve_cores` treats out-of-range as "all available", which would *widen*
        # the pinning the caller asked to narrow; 0 silently became the default.
        ({"pin_cores": -4}, "pin_cores"),
        ({"pin_cores": 0}, "pin_cores"),
        # A typo, not an intent: silently proceeding without an adapter drops that
        # language's warmup policy while the run itself succeeds.
        ({"language": "pyhton"}, "language"),
        # A wrong env shape silently coerced (or ignored) would run the command under
        # a different environment than the caller asserted — a measurement change.
        ({"env": "DOTNET_ROOT=/usr/share/dotnet"}, "env"),
        ({"env": {"DOTNET_ROOT": 42}}, "env"),
        ({"env": {"": "value"}}, "env"),
        # The OS enforces these at spawn with a bare ValueError, which used to crash
        # the tool instead of producing this structured report (field-reproduced).
        ({"env": {"A=B": "x"}}, "env"),
        ({"env": {"A\x00B": "x"}}, "env"),
        ({"env": {"A": "x\x00y"}}, "env"),
        # Both power overrides given but inverted: clamping to 0.95·max would discard
        # half of what the caller asserted about their hardware.
        ({"p_max_w": 100.0, "p_idle_w": 150.0}, "p_idle_w"),
    ],
)
def test_out_of_range_arguments_are_rejected_by_name(project, kwargs, field):
    rep = measure(command=PASSING, cwd=project, label="guard", **kwargs)

    assert rep["error"] == "invalid_input"
    assert field in rep["invalid"]
    assert field in rep["message"]
    # Rejected before anything ran, so no baseline was touched.
    assert server._store(project).get("guard") is None


def test_a_whitespace_only_command_is_not_a_command(project):
    rep = measure(command="   ", cwd=project, label="guard")
    assert rep["error"] == "no_command"


def test_valid_arguments_at_the_bounds_are_accepted(project):
    rep = measure(
        command=PASSING,
        cwd=project,
        label="guard",
        repeat=1,
        warmup=0,
        sample_hz=server.MIN_SAMPLE_HZ,
        noise_floor=0.0,
        balanced_band=0.0,
    )
    assert "error" not in rep
    assert rep["passed"] is True


def test_env_reaches_the_command(project):
    """The field ask this closes: MCP clients launch servers with a minimal env, so
    toolchain variables (DOTNET_ROOT, an nvm PATH) never reach the workload — and the
    only workaround was welding them into the fingerprinted command string. The
    command itself is the witness that the overlay arrived.
    """
    probe = (
        'python -c "import os, sys;'
        " sys.exit(0 if os.environ.get('EFM_PROBE') == 'reached' else 1)\""
    )
    denied = measure(command=probe, cwd=project, label="env-a", repeat=1)
    assert denied["passed"] is False  # nothing leaked it in; the probe means something

    rep = measure(command=probe, cwd=project, label="env-b", repeat=1, env={"EFM_PROBE": "reached"})
    assert rep["passed"] is True


def test_env_values_are_never_persisted_verbatim(project):
    """The overlay is where an agent puts an API token so the tests can run —
    field-confirmed as written verbatim into baselines.json. Names stay readable
    (they make `context_changed: ["env"]` diagnosable); values are digests.
    """
    secret = "super-secret-credential"
    measure(
        command="python -c 'pass'",
        cwd=project,
        label="sec",
        repeat=1,
        env={"API_TOKEN": secret},
    )

    store = server._store(project)
    on_disk = store.path.read_text()
    assert secret not in on_disk
    history_disk = server._history(project).path.read_text()
    assert secret not in history_disk
    stored_env = store.get("sec").context["env"]
    assert list(stored_env) == ["API_TOKEN"]
    assert stored_env["API_TOKEN"].startswith("sha256:")

    # Equality still compares: same value → no drift; changed value → drift.
    same = measure(
        command="python -c 'pass'",
        cwd=project,
        label="sec",
        repeat=1,
        env={"API_TOKEN": secret},
    )
    assert "context_changed" not in same["baseline"]
    drifted = measure(
        command="python -c 'pass'",
        cwd=project,
        label="sec",
        repeat=1,
        env={"API_TOKEN": "rotated"},
    )
    assert drifted["baseline"]["context_changed"] == ["env"]


def test_raw_env_anchors_from_the_unhashed_window_still_compare(project):
    """Fingerprints written while values were stored verbatim are migrated at
    compare time, so upgrading does not flag drift on an unchanged environment."""
    measure(
        command="python -c 'pass'",
        cwd=project,
        label="legacy-env",
        repeat=1,
        env={"A": "1"},
    )
    store = server._store(project)
    data = store._load()
    data["legacy-env"]["context"]["env"] = {"A": "1"}  # as the unhashed window wrote it
    store._save(data)

    rep = measure(
        command="python -c 'pass'",
        cwd=project,
        label="legacy-env",
        repeat=1,
        env={"A": "1"},
    )
    assert "context_changed" not in rep["baseline"]


def test_env_is_fingerprinted_as_its_own_field(project):
    """Changing the environment changes what executes, so it is disqualifying drift —
    and because it is its own field, the command string stays clean of it."""
    probe = "python -c 'pass'"
    measure(command=probe, cwd=project, label="env-fp", repeat=1, env={"A": "1"})
    stored = server._store(project).get("env-fp")
    assert stored.context["env"] == server._env_fingerprint({"A": "1"})

    same = measure(command=probe, cwd=project, label="env-fp", repeat=1, env={"A": "1"})
    assert "context_changed" not in same["baseline"]

    drifted = measure(command=probe, cwd=project, label="env-fp", repeat=1, env={"A": "2"})
    assert drifted["baseline"]["context_changed"] == ["env"]
    assert drifted["baseline"]["not_comparable_reason"] == "context_changed"
    assert drifted["savings"] == {}


def test_output_tails_appear_only_where_they_carry_news(project):
    """Field-measured token cost: 40 lines of stdout on every passing call, read once.

    The anchor run keeps the tail (the one-time correctness eyeball), a failed run
    keeps it (often the only diagnostic), an ordinary passing run omits it.
    """
    chatty = "python -c 'print(\"line of output\")'"
    anchor = measure(command=chatty, cwd=project, label="tails", repeat=1)
    assert anchor["baseline"]["is_baseline_snapshot"] is True
    assert "line of output" in anchor.get("stdout_tail", "")

    passing = measure(command=chatty, cwd=project, label="tails", repeat=1)
    assert "stdout_tail" not in passing
    assert "stderr_tail" not in passing

    failing = measure(
        command="python -c 'import sys; print(\"boom\", file=sys.stderr); sys.exit(3)'",
        cwd=project,
        label="tails-fail",
        repeat=1,
    )
    assert failing["passed"] is False
    assert "boom" in failing.get("stderr_tail", "")


def test_the_focus_basis_string_appears_exactly_once(project):
    """`suggested_focus_basis` is a constant; one canonical copy lives in `derived`."""
    rep = measure(command=PASSING, cwd=project, label="basis", repeat=1)
    assert "suggested_focus_basis" in rep["derived"]
    assert "suggested_focus_basis" not in rep["headline"]


def test_a_language_alias_is_still_a_language(project):
    """The alias table is the reason an unknown value reads as a typo, not an intent."""
    rep = measure(command=PASSING, cwd=project, label="guard", repeat=1, language="py")
    assert "error" not in rep
    assert rep["measurement"]["language"] == "python"


def test_detection_falls_back_to_the_servers_cwd_like_execution_does(tmp_path, monkeypatch):
    """``measure()`` with neither ``command`` nor ``cwd`` runs in the server's CWD —
    so that is where detection must look, exactly as ``detect_language`` always has.
    Refusing to detect there while running there answered "where is your project?"
    with two different directories.
    """
    (tmp_path / "go.mod").write_text("module example.test\n")
    monkeypatch.chdir(tmp_path)

    rep = measure(repeat=1, timeout_s=30.0)

    assert rep.get("error") != "no_command"
    assert rep["measurement"]["language"] == "go"
    assert rep["command"] == "go test ./..."


def test_a_relative_state_root_resolves_against_the_measured_project(tmp_path, monkeypatch):
    """``CODE_PERFORMANCE_ROOT=.`` means "keep baselines in the repo" — the *measured*
    repo. Resolved against the server process's CWD it scattered state (and a
    ``.gitignore``) into whatever directory the MCP client happened to launch us from.
    """
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", ".")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # the MCP client launched us from an unrelated dir
    project = tmp_path / "project"
    project.mkdir()

    rep = measure(command=PASSING, cwd=str(project), label="root", repeat=1)

    assert "error" not in rep
    assert (project / ".code_performance" / "baselines.json").exists()
    assert not (elsewhere / ".code_performance").exists()


# --- unsampled runs -------------------------------------------------------


def test_a_run_with_no_samples_is_labelled_unsampled_and_cannot_anchor(project, monkeypatch):
    """A Docker attach failure (or a process gone before we attach) yields no samples.

    `compute_metrics` then fills in ET_cpu = ET_wall and zero memory. Anchoring that would
    freeze an unbeatable fake baseline, and reporting it would claim readings nobody took.
    """
    monkeypatch.setattr(
        server,
        "run_and_measure",
        lambda *a, **k: RunResult(exit_code=0, duration_wall_s=0.4, samples=[], process_count=1),
    )
    rep = measure(command=PASSING, cwd=project, label="unsampled", repeat=2)

    assert rep["passed"] is True  # the tests themselves were fine
    assert rep["measurement"]["confidence"] == "unsampled"
    assert set(rep["metrics"]) == {"ET_wall_s"}
    assert rep["baseline"]["is_baseline_snapshot"] is False
    assert rep["baseline"]["not_captured_reason"] == "no_samples"
    assert server._store(project).get("unsampled") is None


@requires_child_enumeration
def test_a_normally_sampled_run_still_reports_measured(project):
    rep = measure(command="python -c 'import time; time.sleep(0.15)'", cwd=project, label="ok")
    assert rep["measurement"]["confidence"] == "measured"
    assert rep["baseline"]["is_baseline_snapshot"] is True


# --- pinned-core utilization denominator ----------------------------------


def test_core_pinning_narrows_the_utilization_denominator():
    unpinned = probe_environment()
    if unpinned.logical_cpus < 2:  # nothing to narrow on a single-CPU host
        pytest.skip("needs >= 2 logical CPUs")

    pinned = probe_environment(pinned_cpus=2)
    assert pinned.effective_cpus == 2
    assert pinned.cpu_limit == 2
    # Two busy cores out of two is full utilization; dividing by every host CPU
    # would understate modeled dynamic power by the pinning ratio.
    assert pinned.effective_cpus <= unpinned.effective_cpus


def test_the_tighter_of_cgroup_limit_and_pinning_wins():
    env = probe_environment(pinned_cpus=1)
    assert env.effective_cpus == 1

    # A pin wider than an existing cgroup quota must not loosen the quota.
    base = probe_environment()
    if base.cpu_limit:
        widened = probe_environment(pinned_cpus=base.cpu_limit + 4)
        assert widened.cpu_limit == base.cpu_limit


def test_no_pinning_leaves_the_environment_untouched():
    assert probe_environment(pinned_cpus=None).cpu_limit == probe_environment().cpu_limit
