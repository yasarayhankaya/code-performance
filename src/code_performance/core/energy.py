"""Modeled power and energy from the CPU-utilization time series (METRICS.md §4).

Two distinct quantities, deliberately kept separate (they answer different cost
questions):

- **Power (watts)** — the *rate* of draw. Its **peak** is what you must
  **provision** capacity for (the grid connection / PSU / instance you have to be
  able to pull from), the same way **peak memory (MP)** sizes the RAM you must
  allocate.
- **Energy (kWh)** — power integrated over time: what the grid actually **bills**
  for *consumption*, the same way the **memory integral (MI)** is GB·seconds
  consumed.

Model: the Fan et al. utilization-based linear model (``dayarathna2016survey``
Eq. 22), applied to the workload's own CPU utilization (we sample the workload's
process tree, so the dynamic term is attributable to the code under test):

    U(t)   = busy_cores(t) / logical_cpus               # in [0, 1]
    P(t)   = P_idle + (P_max − P_idle) · U(t)            # watts
    E      = ∫ P(t) dt                                    # joules → kWh

``confidence`` is always ``modeled`` here; a measured (RAPL/powermetrics) path is
the next rung on the source ladder.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import islice

from .analyzer import Metrics
from .environment import EnvironmentInfo
from .types import Sample

_JOULES_PER_KWH = 3.6e6


@dataclass(frozen=True)
class Energy:
    """Power/energy for one run, modeled or measured.

    ``confidence`` is ``measured`` when derived from RAPL package counters, else
    ``modeled``. ``scope`` says what ``energy_kwh`` covers, which is never the workload
    alone: ``machine`` for the modeled path, whose ``P_idle + span·U`` integral includes
    the idle draw the host has whether or not the code runs, and ``package`` for the
    measured path, which is the whole socket. ``energy_dynamic_kwh`` is the part
    attributable to the workload (the ``(P_max−P_idle)·U`` term when modeled;
    ``energy·cpu_share`` when measured), and it is the only figure here that is about the
    code under test — on an ordinary run the two differ by roughly 9x.
    """

    energy_kwh: float  # total ∫P dt
    energy_dynamic_kwh: float  # part attributable to the workload
    avg_power_w: float
    peak_power_w: float  # the provisioning number
    idle_power_w: float
    max_power_w: float
    peak_utilization: float  # max CPU U(t) in [0, 1]
    model: str
    confidence: str  # measured | modeled
    scope: str = "machine"  # machine | package — what energy_kwh covers
    cpu_share: float | None = None  # attribution fraction (measured/package scope)

    @property
    def energy_wh(self) -> float:
        return self.energy_kwh * 1000.0

    def as_dict(self) -> dict:
        return {
            "energy_kwh": self.energy_kwh,
            "energy_wh": self.energy_wh,
            "energy_dynamic_kwh": self.energy_dynamic_kwh,
            "avg_power_w": self.avg_power_w,
            "peak_power_w": self.peak_power_w,
            "idle_power_w": self.idle_power_w,
            "max_power_w": self.max_power_w,
            "peak_utilization": self.peak_utilization,
            "model": self.model,
            "confidence": self.confidence,
            "scope": self.scope,
            "cpu_share": self.cpu_share,
        }


def _utilization_intervals(
    samples: list[Sample], effective_cpus: float
) -> list[tuple[float, float]]:
    """Return ``(U, dt)`` per inter-sample interval; ``U`` is clamped to [0, 1].

    ``U`` is the average fraction of the allotted cores (cgroup limit if set, else
    logical CPUs) the workload kept busy over the interval, from the cumulative
    CPU-seconds delta.
    """
    out: list[tuple[float, float]] = []
    cores = max(effective_cpus, 1.0)
    for a, b in zip(samples, samples[1:], strict=False):
        dt = b.t - a.t
        if dt <= 0:
            continue
        busy_cores = (b.cpu_total_s - a.cpu_total_s) / dt
        u = busy_cores / cores
        u = min(max(u, 0.0), 1.0)
        out.append((u, dt))
    return out


def _cpu_share(metrics: Metrics, effective_cpus: float) -> float:
    """Workload's CPU-time share of capacity over the run (for RAPL attribution)."""
    denom = max(effective_cpus, 1.0) * max(metrics.ET_wall_s, 1e-9)
    return min(max(metrics.ET_cpu_s / denom, 0.0), 1.0)


def compute_energy(samples: list[Sample], metrics: Metrics, env: EnvironmentInfo) -> Energy:
    """Power/energy for a run: **measured** from RAPL when present, else **modeled**.

    The measured path turns sampled RAPL package-energy deltas into a real power
    series (whole-socket scope) and attributes it to the workload by CPU-time share;
    the modeled path applies the Fan et al. utilization model. Both report peak power
    (provisioning), average power, and energy (consumption), tagged with confidence.
    """
    measured = _measured_energy(samples, metrics, env)
    if measured is not None:
        return measured
    return _modeled_energy(samples, metrics, env)


def _measured_energy(
    samples: list[Sample], metrics: Metrics, env: EnvironmentInfo
) -> Energy | None:
    """Measured power/energy from RAPL deltas, or None when unavailable.

    Single fused pass over the series: accumulates the energy integral + peak/min
    power from consecutive non-None ``energy_uj`` points, and the peak CPU
    utilization from consecutive samples, without materializing intermediate lists
    or a ``samples[1:]`` slice (the hot path on long series).
    """
    if len(samples) < 2:
        return None
    eff = max(env.effective_cpus, 1.0)

    e_total_j = 0.0
    total_t = 0.0
    peak_w: float | None = None
    min_w: float | None = None
    n_intervals = 0
    peak_u = 0.0
    have_u = False

    first = samples[0]
    prev_t = first.t
    prev_cpu = first.cpu_total_s
    prev_e: tuple[float, float] | None = (
        (first.t, first.energy_uj) if first.energy_uj is not None else None
    )
    for s in islice(samples, 1, None):
        t = s.t
        dt_u = t - prev_t
        if dt_u > 0:  # CPU utilization over every consecutive pair
            u = (s.cpu_total_s - prev_cpu) / dt_u / eff
            u = 0.0 if u < 0.0 else (1.0 if u > 1.0 else u)
            if u > peak_u:
                peak_u = u
            have_u = True
        prev_t = t
        prev_cpu = s.cpu_total_s

        e = s.energy_uj
        if e is not None:  # power from consecutive non-None energy points
            if prev_e is not None:
                pt, pe = prev_e
                dt = t - pt
                if dt > 0 and e >= pe:
                    watts = (e - pe) * 1e-6 / dt  # ΔµJ → ΔJ over dt → W
                    e_total_j += watts * dt
                    total_t += dt
                    n_intervals += 1
                    if peak_w is None or watts > peak_w:
                        peak_w = watts
                    if min_w is None or watts < min_w:
                        min_w = watts
            prev_e = (t, e)

    if n_intervals == 0 or total_t <= 0:
        return None

    share = _cpu_share(metrics, env.effective_cpus)
    if not have_u:
        peak_u = share
    energy_kwh = e_total_j / _JOULES_PER_KWH

    return Energy(
        energy_kwh=energy_kwh,
        energy_dynamic_kwh=energy_kwh * share,  # attributed to the workload
        avg_power_w=e_total_j / total_t,
        peak_power_w=peak_w,
        idle_power_w=min_w,  # lowest observed package draw ≈ measured idle
        max_power_w=peak_w,  # package ceiling unknown; report observed peak
        peak_utilization=peak_u,
        model="rapl",
        confidence="measured",
        scope="package",
        cpu_share=share,
    )


def _modeled_energy(samples: list[Sample], metrics: Metrics, env: EnvironmentInfo) -> Energy:
    """Modeled (Fan et al.) power/energy from the utilization series + power model.

    Falls back to the aggregate ET (cpu/wall) when there are too few samples to form
    intervals; the report's ``resolution_limited`` flag signals that case.
    """
    p_idle = env.power.p_idle_w
    p_max = env.power.p_max_w
    span = p_max - p_idle
    model = env.power.as_dict()["model"]
    confidence = env.power.confidence
    eff = env.effective_cpus

    intervals = _utilization_intervals(samples, eff)

    if not intervals:
        t = max(metrics.ET_wall_s, 0.0)
        avg_busy = (metrics.ET_cpu_s / t) if t > 0 else 0.0
        u = min(max(avg_busy / max(eff, 1.0), 0.0), 1.0)
        p = p_idle + span * u
        return Energy(
            energy_kwh=(p * t) / _JOULES_PER_KWH,
            energy_dynamic_kwh=(span * u * t) / _JOULES_PER_KWH,
            avg_power_w=p if t > 0 else p_idle,
            peak_power_w=p if t > 0 else p_idle,
            idle_power_w=p_idle,
            max_power_w=p_max,
            peak_utilization=u,
            model=model,
            confidence=confidence,
            scope="machine",
        )

    total_t = sum(dt for _, dt in intervals)
    e_total_j = sum((p_idle + span * u) * dt for u, dt in intervals)
    e_dyn_j = sum(span * u * dt for u, dt in intervals)
    peak_u = max(u for u, _ in intervals)

    return Energy(
        energy_kwh=e_total_j / _JOULES_PER_KWH,
        energy_dynamic_kwh=e_dyn_j / _JOULES_PER_KWH,
        avg_power_w=(e_total_j / total_t) if total_t > 0 else p_idle,
        peak_power_w=p_idle + span * peak_u,
        idle_power_w=p_idle,
        max_power_w=p_max,
        peak_utilization=peak_u,
        model=model,
        confidence=confidence,
        scope="machine",
    )
