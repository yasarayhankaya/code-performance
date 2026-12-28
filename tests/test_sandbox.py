"""Unit tests for the isolation planner (logic only; real execution is in CI).

Capabilities (affinity / docker / platform) are monkeypatched so the fallback ladder
can be tested deterministically on any host.
"""

from __future__ import annotations

import pytest

from code_performance.core import sandbox


@pytest.fixture
def linux_caps(monkeypatch):
    """Pretend we're on a Linux host with affinity + docker available."""
    monkeypatch.setattr(sandbox, "_affinity_supported", lambda: True)
    monkeypatch.setattr(sandbox, "docker_available", lambda: True)
    monkeypatch.setattr(sandbox, "_available_cores", lambda: list(range(8)))
    monkeypatch.setattr(sandbox.sys, "platform", "linux")


def test_format_cpuset_contiguous_and_sparse():
    assert sandbox.format_cpuset([8, 9, 10, 11]) == "8-11"
    assert sandbox.format_cpuset([2, 4, 6]) == "2,4,6"
    assert sandbox.format_cpuset([0, 1, 2, 5, 6]) == "0-2,5-6"
    assert sandbox.format_cpuset([]) == ""


def test_resolve_cores_picks_top_n(monkeypatch):
    monkeypatch.setattr(sandbox, "_available_cores", lambda: list(range(8)))
    assert sandbox.resolve_cores(2) == [6, 7]
    assert sandbox.resolve_cores(4) == [4, 5, 6, 7]
    assert sandbox.resolve_cores(99) == list(range(8))  # clamp to all
    assert sandbox.resolve_cores(0) == list(range(8))


def test_none_is_passthrough():
    p = sandbox.plan_isolation("none")
    assert p.mode == "none" and p.fallback_reason is None


def test_cpuset_when_supported(linux_caps):
    p = sandbox.plan_isolation("cpuset", cores=2)
    assert p.mode == "cpuset"
    assert p.cpuset == "6-7"
    assert p.cores == (6, 7)
    assert p.fallback_reason is None


def test_cpuset_falls_back_when_unsupported(monkeypatch):
    monkeypatch.setattr(sandbox, "_affinity_supported", lambda: False)
    p = sandbox.plan_isolation("cpuset")
    assert p.mode == "none"
    assert "sched_setaffinity" in p.fallback_reason


def test_auto_uses_cpuset_when_supported(linux_caps):
    assert sandbox.plan_isolation("auto").mode == "cpuset"


def test_auto_never_uses_docker(linux_caps):
    # auto must not silently containerize, even when docker is available.
    assert sandbox.plan_isolation("auto", image="python:3.12-slim").mode == "cpuset"


def test_docker_when_available_with_image(linux_caps):
    p = sandbox.plan_isolation("docker", cores=4, image="python:3.12-slim")
    assert p.mode == "docker"
    assert p.image == "python:3.12-slim"
    assert p.cpuset == "4-7"
    assert p.fallback_reason is None


def test_docker_without_image_falls_back_to_cpuset(linux_caps):
    p = sandbox.plan_isolation("docker")
    assert p.mode == "cpuset"  # affinity still available
    assert "image" in p.fallback_reason
    assert p.requested == "docker"


def test_docker_unavailable_falls_back(linux_caps, monkeypatch):
    monkeypatch.setattr(sandbox, "docker_available", lambda: False)
    p = sandbox.plan_isolation("docker", image="python:3.12-slim")
    assert p.mode == "cpuset"
    assert "docker unavailable" in p.fallback_reason


def test_docker_non_linux_falls_back(monkeypatch):
    monkeypatch.setattr(sandbox.sys, "platform", "darwin")
    monkeypatch.setattr(sandbox, "_affinity_supported", lambda: False)
    p = sandbox.plan_isolation("docker", image="python:3.12-slim")
    assert p.mode == "none"
    assert "Linux host" in p.fallback_reason


def test_unknown_mode_falls_back_to_none():
    p = sandbox.plan_isolation("warp-drive")
    assert p.mode == "none"
    assert "unknown isolation mode" in p.fallback_reason


def test_pinned_cpu_count_reports_the_confinement(linux_caps):
    """Per-CPU quantities must be scaled by the CPUs the run could actually use.

    Modeled power divided by the host's CPU count would over-report a run pinned to
    two of them, so the plan states the confinement; ``0`` is the honest answer for
    an unpinned run (the whole host was available), not a divisor.
    """
    assert sandbox.plan_isolation("cpuset", cores=2).pinned_cpu_count == 2
    assert sandbox.plan_isolation("docker", cores=4, image="py").pinned_cpu_count == 4
    assert sandbox.plan_isolation("none").pinned_cpu_count == 0


def test_plan_as_dict_shape(linux_caps):
    d = sandbox.plan_isolation("cpuset", cores=2).as_dict()
    assert set(d) == {"isolation", "requested", "cpuset", "image", "fallback_reason"}
    assert d["isolation"] == "cpuset"


# --- image digest resolution ----------------------------------------------


def test_image_digest_resolves_the_tag_to_its_content_id(monkeypatch):
    """The digest is what the mutable tag pointed at, straight from `docker image
    inspect {{.Id}}` — which also exists for locally built images, unlike RepoDigests."""
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(argv)

        class R:
            returncode = 0
            stdout = "sha256:deadbeef\n"

        return R()

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    assert sandbox.docker_image_digest("python:3.12-slim") == "sha256:deadbeef"
    assert calls[0][:3] == ["docker", "image", "inspect"]
    assert "python:3.12-slim" in calls[0]


@pytest.mark.parametrize(
    "failure",
    ["nonzero_exit", "empty_output", "raises"],
)
def test_image_digest_failure_is_none_never_an_error(monkeypatch, failure):
    """Every failure shape degrades to None: the measurement is already over, and
    callers omit the key, so an unresolved digest stays unknown rather than drift."""

    def fake_run(argv, **kwargs):
        if failure == "raises":
            raise OSError("no docker CLI")

        class R:
            returncode = 1 if failure == "nonzero_exit" else 0
            stdout = "" if failure != "nonzero_exit" else "Error: no such image"

        return R()

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    assert sandbox.docker_image_digest("busybox") is None


def test_image_digest_of_no_image_is_none_without_a_cli_call(monkeypatch):
    def fake_run(argv, **kwargs):
        raise AssertionError("no image, no subprocess")

    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    assert sandbox.docker_image_digest(None) is None
    assert sandbox.docker_image_digest("") is None
