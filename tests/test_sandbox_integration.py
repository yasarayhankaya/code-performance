"""End-to-end isolation tests — the real cpuset/docker execution paths.

Marked ``integration`` and skipped where the capability is absent (e.g. this macOS
dev box), so they actually run on the Linux + Docker CI runner. They prove the
isolation runner produces real metrics, not that variance drops (that's hardware).
"""

from __future__ import annotations

import shlex
import sys
import time

import pytest

from code_performance.core import sandbox
from code_performance.core.runner import run_and_measure

pytestmark = pytest.mark.integration


@pytest.mark.skipif(not sandbox._affinity_supported(), reason="needs Linux sched_setaffinity")
def test_cpuset_pinned_run_produces_metrics():
    plan = sandbox.plan_isolation("cpuset", cores=1)
    assert plan.mode == "cpuset"
    py = shlex.quote(sys.executable)
    result = run_and_measure(
        f"{py} -c 'x=sum(i*i for i in range(2_000_000)); print(x)'",
        sample_hz=100.0,
        timeout_s=60.0,
        plan=plan,
    )
    assert result.passed
    assert result.samples  # the affinity preexec didn't break sampling
    assert result.process_count >= 1


@pytest.mark.skipif(
    not (sys.platform.startswith("linux") and sandbox.docker_available()),
    reason="needs a Linux host with Docker",
)
def test_docker_cpuset_run_measures_container():
    plan = sandbox.plan_isolation("docker", cores=1, image="python:3.12-slim")
    assert plan.mode == "docker"
    # Runs long enough (~0.4 s) that the 100 Hz sampler attaches to the host PID.
    result = run_and_measure(
        "python -c 'import time;x=sum(i*i for i in range(3_000_000));time.sleep(0.4); print(x)'",
        sample_hz=100.0,
        timeout_s=120.0,
        plan=plan,
    )
    assert result.passed
    assert result.samples, "expected to sample the container's host-side process"


@pytest.mark.skipif(
    not (sys.platform.startswith("linux") and sandbox.docker_available()),
    reason="needs a Linux host with Docker",
)
def test_docker_timeout_stops_the_container(tmp_path):
    """A timeout must stop the container, not just the `docker run` CLI.

    Killing the CLI only detaches us: the container keeps running on the pinned
    cores, so the next measurement is polluted by the previous one's leftovers and
    `--rm` never fires. The workload proves it by touching a file in the mounted
    project dir once its sleep is over — that file must never appear.
    """
    plan = sandbox.plan_isolation("docker", cores=1, image="python:3.12-slim")
    marker = tmp_path / "container-survived"
    result = run_and_measure(
        "sleep 30; touch /work/container-survived",
        cwd=str(tmp_path),
        timeout_s=5.0,
        plan=plan,
    )
    assert not result.passed
    time.sleep(8.0)  # well past the sleep, if the container were still alive
    assert not marker.exists(), "the container outlived the timeout"
