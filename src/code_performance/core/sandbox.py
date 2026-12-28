"""Measurement isolation: reduce run-to-run variance at the source.

Repeat-runs + median + a significance noise floor let us *measure around* jitter;
this layer instead *reduces* it, so smaller efficiency deltas become detectable. It
is a capability ladder, always with graceful fallback (never required):

1. ``docker`` — run the command in a container pinned to fixed cores
   (``--cpuset-cpus``), the EffiBench-X approach (`qing2025effibenchx`). Best
   isolation (filesystem + runtime too). Linux host only, because we sample the
   container's process from the host (a Docker Desktop VM hides those PIDs).
2. ``cpuset`` — pin the workload's process tree to fixed logical CPUs via
   ``sched_setaffinity`` (Linux). Cuts core-migration / noisy-neighbor variance with
   no container, no dependency, and **no trace** in the project.

Throughout this module a "core" is a *logical* CPU id, the unit both
``sched_getaffinity`` and ``--cpuset-cpus`` speak. On an SMT host two of them can
share one physical core, so a pinned count is an upper bound on parallelism, not a
count of independent execution units.
3. ``none`` — the plain measured subprocess (default; fully backward compatible).

The planner resolves the best *available* mode for what was requested and records
any ``fallback_reason``, so the report is honest about the isolation actually used.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache

DEFAULT_PIN_CORES = 2  # logical CPUs to pin when a count isn't given


@dataclass(frozen=True)
class IsolationPlan:
    """The isolation mode actually resolved for a measurement, + why."""

    mode: str  # none | cpuset | docker
    requested: str  # what the caller asked for (none|auto|cpuset|docker)
    cpuset: str | None = None  # e.g. "6-11" or "2,4,6"
    cores: tuple[int, ...] = ()  # logical CPU ids the workload is confined to
    image: str | None = None  # docker image (docker mode)
    fallback_reason: str | None = None  # set when we couldn't honor `requested`

    @property
    def pinned_cpu_count(self) -> int:
        """How many logical CPUs the workload was actually confined to; 0 if unpinned.

        Zero means "no confinement", not "no CPUs": in ``none`` mode the workload can
        use the whole host, so a consumer scaling a per-CPU quantity (modeled power,
        say) must fall back to the host CPU count rather than treat this as a divisor.
        """
        return len(self.cores)

    def as_dict(self) -> dict:
        return {
            "isolation": self.mode,
            "requested": self.requested,
            "cpuset": self.cpuset,
            "image": self.image,
            "fallback_reason": self.fallback_reason,
        }


def _affinity_supported() -> bool:
    return sys.platform.startswith("linux") and hasattr(os, "sched_setaffinity")


@lru_cache(maxsize=1)
def docker_available() -> bool:
    """True only if the docker CLI exists *and* the daemon answers."""
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(  # noqa: S603,S607 - fixed, trusted argv
            ["docker", "info"],
            capture_output=True,
            timeout=15,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def docker_image_digest(image: str | None) -> str | None:
    """The content-addressable image ID ``image`` resolves to right now, or ``None``.

    A tag is mutable: ``python:3.12-slim`` names different images on different days,
    so a fingerprint recording the tag alone can call two different toolchains "the
    same conditions". ``{{.Id}}`` is the config digest — it moves exactly when the
    image's content does, and unlike ``RepoDigests`` it also exists for locally
    built images. Callers resolve *after* the run, when ``docker run`` has
    guaranteed the image is local; every failure returns ``None``, and callers
    omit the key rather than store it, so an unresolved digest stays unknown
    instead of reading as drift (the ``compare_context`` rule).
    """
    if not image:
        return None
    try:
        proc = subprocess.run(  # noqa: S603,S607 - fixed, trusted argv
            ["docker", "image", "inspect", "-f", "{{.Id}}", image],
            capture_output=True,
            text=True,
            timeout=5,  # the measurement is already over; a slow daemon must not extend it
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _available_cores() -> list[int]:
    if hasattr(os, "sched_getaffinity"):
        try:
            return sorted(os.sched_getaffinity(0))
        except OSError:
            pass
    return list(range(os.cpu_count() or 1))


def resolve_cores(n: int) -> list[int]:
    """Pick ``n`` logical CPU ids to pin to — the highest-numbered available ones.

    Low CPU ids tend to attract OS/IRQ work, so isolating onto the top ones is a
    cheap way to dodge some of that. If ``n`` is out of range we use all available.
    """
    avail = _available_cores()
    if n <= 0 or n >= len(avail):
        return avail
    return avail[-n:]


def format_cpuset(cores: list[int]) -> str:
    """Compact a logical-CPU-id list to cpuset syntax: contiguous runs as ``a-b``."""
    if not cores:
        return ""
    cores = sorted(set(cores))
    parts: list[str] = []
    start = prev = cores[0]
    for c in cores[1:]:
        if c == prev + 1:
            prev = c
            continue
        parts.append(f"{start}-{prev}" if start != prev else f"{start}")
        start = prev = c
    parts.append(f"{start}-{prev}" if start != prev else f"{start}")
    return ",".join(parts)


def _cpuset_plan(requested: str, cores: int | None, reason: str | None = None) -> IsolationPlan:
    sel = resolve_cores(cores or DEFAULT_PIN_CORES)
    return IsolationPlan(
        mode="cpuset",
        requested=requested,
        cpuset=format_cpuset(sel),
        cores=tuple(sel),
        fallback_reason=reason,
    )


def plan_isolation(
    requested: str | None,
    cores: int | None = None,
    image: str | None = None,
) -> IsolationPlan:
    """Resolve the best available isolation for ``requested``, with fallback.

    ``requested`` is one of ``none`` | ``auto`` | ``cpuset`` | ``docker``. ``auto``
    uses cpuset pinning when supported (never silently reaches for Docker).
    """
    req = (requested or "none").strip().lower()

    if req in ("none", ""):
        return IsolationPlan(mode="none", requested="none")

    if req == "auto":
        if _affinity_supported():
            return _cpuset_plan("auto", cores)
        return IsolationPlan(
            mode="none",
            requested="auto",
            fallback_reason="CPU pinning needs Linux sched_setaffinity",
        )

    if req == "cpuset":
        if _affinity_supported():
            return _cpuset_plan("cpuset", cores)
        return IsolationPlan(
            mode="none",
            requested="cpuset",
            fallback_reason="sched_setaffinity unavailable (needs Linux)",
        )

    if req == "docker":
        reason = _docker_blocker(image)
        if reason is None:
            sel = resolve_cores(cores or DEFAULT_PIN_CORES)
            return IsolationPlan(
                mode="docker",
                requested="docker",
                cpuset=format_cpuset(sel),
                cores=tuple(sel),
                image=image,
            )
        # Fallback ladder: docker → cpuset → none, carrying the reason.
        if _affinity_supported():
            return _cpuset_plan("docker", cores, reason=reason)
        return IsolationPlan(mode="none", requested="docker", fallback_reason=reason)

    return IsolationPlan(
        mode="none",
        requested=req,
        fallback_reason=f"unknown isolation mode '{req}'",
    )


def _docker_blocker(image: str | None) -> str | None:
    """Why docker isolation can't be used here, or None if it can."""
    if not sys.platform.startswith("linux"):
        return (
            "docker measurement needs a Linux host — container PIDs aren't visible "
            "from a Docker Desktop VM, so the sampler can't attach"
        )
    if not image:
        return "docker isolation requires an `image` with your toolchain"
    if not docker_available():
        return "docker unavailable (CLI missing or daemon unreachable)"
    return None
