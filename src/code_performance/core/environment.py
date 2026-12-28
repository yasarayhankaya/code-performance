"""Environment probe + power-model parameters (METRICS.md §4).

The server is environment-agnostic: it detects what it is running on (laptop / VM /
container / Kubernetes), counts CPUs, and resolves the parameters the utilization
power model needs — always recording the **source** and a **confidence** tag so a
modeled estimate is never mistaken for a measured one.

Phase 2 scope (2026-06-27): the **modeled** path is implemented (works everywhere,
including this dev laptop). Measured energy counters (Linux RAPL / macOS
``powermetrics``) are *detected and reported as available* but not yet read; wiring
them in is the next rung on the source priority ladder.

Power-model parameters (Fan et al. linear model, ``dayarathna2016survey`` Eq. 22):

    P(t) = P_idle + (P_max − P_idle) · U_cpu(t)

- ``P_max`` defaults to a per-physical-core estimate plus a board baseline.
- ``P_idle`` defaults to a fraction of ``P_max`` — the **idle term is load-bearing**:
  an idle server still draws ~30–70% of peak (``iea4e2022metrics``), so it is never
  zero. Default fraction (0.4) sits in the low-middle of that range.
- Both are overridable (caller args → env vars → default estimate), because a cloud
  user who knows their instance TDP can supply real numbers and upgrade the
  estimate. The resolved ``source`` is reported every run.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import psutil

# Defaults for the conservative TDP estimate (whole machine), clearly labelled as
# `default_estimate` so they are never mistaken for measured calibration.
DEFAULT_BASE_W = 30.0  # board/uncore baseline draw independent of core count
DEFAULT_PER_PCORE_W = 7.0  # active watts added per physical core at full load
DEFAULT_IDLE_FRACTION = 0.4  # idle = fraction of peak (IEA-4E: 30–70% of peak)

_ENV_P_IDLE = "CODE_PERFORMANCE_P_IDLE_W"
_ENV_P_MAX = "CODE_PERFORMANCE_P_MAX_W"


@dataclass(frozen=True)
class PowerModel:
    """Resolved parameters for the utilization-based linear power model."""

    p_idle_w: float
    p_max_w: float
    source: str  # caller_override | env_override | default_estimate
    confidence: str = "modeled"

    def as_dict(self) -> dict:
        return {
            "model": "fan2007_linear",
            "p_idle_w": self.p_idle_w,
            "p_max_w": self.p_max_w,
            "source": self.source,
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class EnvironmentInfo:
    """What we run on + how to model its power."""

    env_type: str  # laptop | host | vm | container | kubernetes
    logical_cpus: int
    physical_cpus: int
    power: PowerModel
    energy_source: str  # capability: "rapl" if a measured counter is present, else "modeled"
    measured_energy_available: bool  # RAPL (Linux) or powermetrics (macOS) present
    # Cores the workload was actually allowed: a cgroup CPU quota, or the core count
    # our own cpuset/Docker pinning confined it to, whichever is tighter.
    cpu_limit: float | None = None

    @property
    def effective_cpus(self) -> float:
        """Cores to use as the utilization denominator: the cgroup limit if one is
        set (containers/k8s), else the logical CPU count."""
        if self.cpu_limit is not None and self.cpu_limit > 0:
            return min(self.cpu_limit, self.logical_cpus)
        return float(self.logical_cpus)

    def as_dict(self) -> dict:
        return {
            "env_type": self.env_type,
            "logical_cpus": self.logical_cpus,
            "physical_cpus": self.physical_cpus,
            "cpu_limit": self.cpu_limit,
            "effective_cpus": self.effective_cpus,
            "energy_source": self.energy_source,
            "measured_energy_available": self.measured_energy_available,
            "power_model": self.power.as_dict(),
        }


def _cpu_counts() -> tuple[int, int]:
    logical = psutil.cpu_count(logical=True) or os.cpu_count() or 1
    physical = psutil.cpu_count(logical=False) or logical
    return int(logical), int(max(physical, 1))


def _in_container() -> bool:
    if Path("/.dockerenv").exists():
        return True
    for cgroup in ("/proc/1/cgroup", "/proc/self/cgroup"):
        try:
            text = Path(cgroup).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(marker in text for marker in ("docker", "kubepods", "containerd", "lxc")):
            return True
    return False


def _has_battery() -> bool:
    try:
        return psutil.sensors_battery() is not None  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - battery probe is best-effort across OSes
        return False


def _detect_env_type() -> str:
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        return "kubernetes"
    if _in_container():
        return "container"
    if _has_battery():
        return "laptop"
    return "host"


def read_cgroup_cpu_limit(base: Path | str = "/sys/fs/cgroup") -> float | None:
    """Effective CPU allocation in cores from cgroup v2 ``cpu.max``, else None.

    ``cpu.max`` is ``"<quota> <period>"`` (or ``"max <period>"`` when unlimited);
    cores = quota / period. This is what a container/VM/k8s pod is actually allowed
    to use, which is the correct denominator for utilization on "their servers".
    """
    path = Path(base) / "cpu.max"
    try:
        quota_s, period_s = path.read_text().split()[:2]
    except (OSError, ValueError):
        return None
    if quota_s == "max":
        return None
    try:
        quota, period = float(quota_s), float(period_s)
    except ValueError:
        return None
    return (quota / period) if period > 0 and quota > 0 else None


def _rapl_available() -> bool:
    base = Path("/sys/class/powercap")
    return base.exists() and any(base.glob("intel-rapl:*"))


def _powermetrics_available() -> bool:
    # macOS only; reading it needs root, so we only note availability for now.
    return sys.platform == "darwin"


def _float_env(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    try:
        val = float(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def resolve_power_model(
    physical_cpus: int,
    p_idle_w: float | None = None,
    p_max_w: float | None = None,
) -> PowerModel:
    """Resolve P_idle/P_max with precedence: caller → env vars → default estimate.

    A partial override is completed via the idle fraction (e.g. a caller giving only
    ``p_max_w`` gets ``p_idle_w = 0.4 · p_max_w``), so the two stay consistent.
    """
    src = "default_estimate"

    max_w = p_max_w if (p_max_w and p_max_w > 0) else None
    idle_w = p_idle_w if (p_idle_w and p_idle_w > 0) else None
    if max_w is not None or idle_w is not None:
        src = "caller_override"
    else:
        env_max, env_idle = _float_env(_ENV_P_MAX), _float_env(_ENV_P_IDLE)
        if env_max is not None or env_idle is not None:
            max_w, idle_w, src = env_max, env_idle, "env_override"

    if max_w is None:
        max_w = DEFAULT_BASE_W + DEFAULT_PER_PCORE_W * physical_cpus
    if idle_w is None:
        idle_w = DEFAULT_IDLE_FRACTION * max_w
    # Keep the invariant 0 < P_idle < P_max even with odd overrides.
    idle_w = min(max(idle_w, 0.0), max_w * 0.95)
    return PowerModel(p_idle_w=idle_w, p_max_w=max_w, source=src)


@lru_cache(maxsize=1)
def _base_probe() -> tuple[str, int, int, bool, bool, float | None]:
    logical, physical = _cpu_counts()
    return (
        _detect_env_type(),
        logical,
        physical,
        _rapl_available(),
        _powermetrics_available(),
        read_cgroup_cpu_limit(),
    )


def probe_environment(
    p_idle_w: float | None = None,
    p_max_w: float | None = None,
    pinned_cpus: float | None = None,
) -> EnvironmentInfo:
    """Detect the environment and resolve the power model (the per-call overrides
    are applied on top of the cached hardware/OS detection).

    ``pinned_cpus`` is the number of logical CPUs the workload was actually confined
    to by our own isolation (``cpuset``/Docker core pinning). It narrows the
    utilization denominator the same way a cgroup quota does: a run pinned to 2 of 16
    CPUs that keeps both busy is at 100% of what it was given, not 12.5%, and
    dividing by the host's CPU count would understate modeled dynamic power ~8x.
    """
    env_type, logical, physical, rapl, powermetrics, cpu_limit = _base_probe()
    if pinned_cpus is not None and pinned_cpus > 0:
        # Whichever constraint binds tighter is the one the workload actually felt.
        cpu_limit = min(cpu_limit, pinned_cpus) if cpu_limit else pinned_cpus
    power = resolve_power_model(physical, p_idle_w=p_idle_w, p_max_w=p_max_w)
    measured_available = bool(rapl or powermetrics)
    return EnvironmentInfo(
        env_type=env_type,
        logical_cpus=logical,
        physical_cpus=physical,
        power=power,
        # Capability tag: RAPL is the path we can actually *read* per-tick today
        # (powermetrics needs root). The `energy` block's confidence records what
        # was actually used for a given run.
        energy_source="rapl" if rapl else "modeled",
        measured_energy_available=measured_available,
        cpu_limit=cpu_limit,
    )
