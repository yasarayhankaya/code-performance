"""Tests for the modeled power/energy math (METRICS.md §4).

Power's **peak** is the provisioning number; **energy** is the integral (billed
consumption). We assert both, plus the dynamic-vs-total split and the few-sample
fallback.
"""

from __future__ import annotations

import pytest

from code_performance.core.analyzer import Metrics
from code_performance.core.energy import compute_energy
from code_performance.core.environment import EnvironmentInfo, PowerModel

_JOULES_PER_KWH = 3.6e6


def _env(logical: int = 2, p_idle: float = 40.0, p_max: float = 140.0) -> EnvironmentInfo:
    return EnvironmentInfo(
        env_type="host",
        logical_cpus=logical,
        physical_cpus=logical,
        power=PowerModel(p_idle_w=p_idle, p_max_w=p_max, source="test"),
        energy_source="modeled",
        measured_energy_available=False,
    )


def _samples(cpu_points: list[tuple[float, float]]):
    """Build samples from (t, cumulative_cpu_seconds) points (rss fixed)."""
    from code_performance.core.types import Sample

    return [
        Sample(t=t, rss_bytes=1_000_000, cpu_user_s=cpu, cpu_system_s=0.0) for t, cpu in cpu_points
    ]


_DUMMY_METRICS = Metrics(ET_wall_s=2.0, ET_cpu_s=2.0, MP_bytes=1_000_000, MI_byte_seconds=2e6)


def test_full_utilization_draws_p_max():
    # 2 cores fully busy: cpu advances by 2s per 1s of wall -> U=1.
    samples = _samples([(0.0, 0.0), (1.0, 2.0), (2.0, 4.0)])
    e = compute_energy(samples, _DUMMY_METRICS, _env())
    assert e.peak_power_w == pytest.approx(140.0)
    assert e.avg_power_w == pytest.approx(140.0)
    assert e.peak_utilization == pytest.approx(1.0)
    # E_total = 140 W * 2 s = 280 J
    assert e.energy_kwh == pytest.approx(280.0 / _JOULES_PER_KWH)
    # Dynamic = (140-40) * 1.0 * 2 s = 200 J
    assert e.energy_dynamic_kwh == pytest.approx(200.0 / _JOULES_PER_KWH)


def test_zero_utilization_draws_idle_only():
    samples = _samples([(0.0, 5.0), (1.0, 5.0), (2.0, 5.0)])  # no CPU progress
    e = compute_energy(samples, _DUMMY_METRICS, _env())
    assert e.peak_power_w == pytest.approx(40.0)
    assert e.avg_power_w == pytest.approx(40.0)
    assert e.energy_dynamic_kwh == pytest.approx(0.0)
    assert e.energy_kwh == pytest.approx(40.0 * 2 / _JOULES_PER_KWH)


def test_half_utilization():
    # 1 of 2 cores busy -> U=0.5 -> P = 40 + 100*0.5 = 90 W.
    samples = _samples([(0.0, 0.0), (1.0, 1.0), (2.0, 2.0)])
    e = compute_energy(samples, _DUMMY_METRICS, _env())
    assert e.peak_power_w == pytest.approx(90.0)
    assert e.energy_kwh == pytest.approx(90.0 * 2 / _JOULES_PER_KWH)


def test_peak_exceeds_average_for_spiky_load():
    # Idle then a full-utilization spike: peak (provisioning) > average.
    samples = _samples([(0.0, 0.0), (1.0, 0.0), (2.0, 2.0)])
    e = compute_energy(samples, _DUMMY_METRICS, _env())
    assert e.peak_power_w > e.avg_power_w
    assert e.peak_power_w == pytest.approx(140.0)  # the busy interval hit U=1


def test_utilization_clamped_to_one():
    # Impossibly fast CPU accrual (>cores) must clamp U at 1, not overshoot P_max.
    samples = _samples([(0.0, 0.0), (1.0, 10.0)])  # 10 core-s on 2 cores
    e = compute_energy(samples, _DUMMY_METRICS, _env())
    assert e.peak_power_w == pytest.approx(140.0)
    assert e.peak_utilization == pytest.approx(1.0)


def test_fallback_uses_aggregate_et_when_too_few_samples():
    # No usable intervals -> fall back to ET_cpu/ET_wall. 2 core-s over 2 s wall on
    # 2 cores -> avg 1 core busy -> U=0.5 -> P=90 W over 2 s.
    e = compute_energy([], _DUMMY_METRICS, _env())
    assert e.peak_power_w == pytest.approx(90.0)
    assert e.energy_kwh == pytest.approx(90.0 * 2 / _JOULES_PER_KWH)


def test_confidence_is_modeled():
    e = compute_energy(_samples([(0.0, 0.0), (1.0, 1.0)]), _DUMMY_METRICS, _env())
    assert e.confidence == "modeled"
    assert e.model == "fan2007_linear"
    # `scope` says what `energy_kwh` covers, and the modeled integral is
    # ∫(P_idle + span·U) dt — the machine's whole draw, idle included. Calling that
    # "workload" made the headline figure read as the code's own consumption when 88.9%
    # of it was idle draw on a real run. `energy_dynamic_kwh` is the workload's part.
    assert e.scope == "machine"
    assert e.energy_dynamic_kwh < e.energy_kwh
    assert e.cpu_share is None


def _samples_e(points: list[tuple[float, float, float]]):
    """Build samples from (t, cumulative_cpu_s, accumulated_energy_uj) points."""
    from code_performance.core.types import Sample

    return [
        Sample(t=t, rss_bytes=1_000_000, cpu_user_s=cpu, cpu_system_s=0.0, energy_uj=e)
        for t, cpu, e in points
    ]


def test_measured_path_uses_rapl_energy_when_present():
    # Energy accrues 100 J then 50 J over two 1 s intervals (100 W then 50 W).
    samples = _samples_e([(0.0, 0.0, 0.0), (1.0, 1.0, 100_000_000), (2.0, 2.0, 150_000_000)])
    metrics = Metrics(ET_wall_s=2.0, ET_cpu_s=2.0, MP_bytes=1_000_000, MI_byte_seconds=2e6)
    e = compute_energy(samples, metrics, _env())  # 2 cores
    assert e.confidence == "measured"
    assert e.scope == "package"
    assert e.model == "rapl"
    assert e.peak_power_w == pytest.approx(100.0)
    assert e.avg_power_w == pytest.approx(75.0)  # 150 J / 2 s
    assert e.idle_power_w == pytest.approx(50.0)  # lowest observed
    assert e.energy_kwh == pytest.approx(150.0 / _JOULES_PER_KWH)
    # CPU-time share attribution: ET_cpu / (eff_cpus * ET_wall) = 2 / (2*2) = 0.5
    assert e.cpu_share == pytest.approx(0.5)
    assert e.energy_dynamic_kwh == pytest.approx(150.0 / _JOULES_PER_KWH * 0.5)


def test_falls_back_to_modeled_when_too_few_energy_points():
    # Only one sample carries energy → cannot form a measured interval → modeled.
    from code_performance.core.types import Sample

    samples = [
        Sample(t=0.0, rss_bytes=1_000_000, cpu_user_s=0.0, cpu_system_s=0.0, energy_uj=10.0),
        Sample(t=1.0, rss_bytes=1_000_000, cpu_user_s=1.0, cpu_system_s=0.0, energy_uj=None),
        Sample(t=2.0, rss_bytes=1_000_000, cpu_user_s=2.0, cpu_system_s=0.0, energy_uj=None),
    ]
    e = compute_energy(samples, _DUMMY_METRICS, _env())
    assert e.confidence == "modeled"


def test_effective_cpus_from_cgroup_limit_changes_utilization():
    # 1 busy core: on 4 logical cores U=0.25, but with a 1-core cgroup limit U=1.
    env4 = _env(logical=4)
    env_limited = EnvironmentInfo(
        env_type="container",
        logical_cpus=4,
        physical_cpus=4,
        power=PowerModel(p_idle_w=40.0, p_max_w=140.0, source="test"),
        energy_source="modeled",
        measured_energy_available=False,
        cpu_limit=1.0,
    )
    samples = _samples([(0.0, 0.0), (1.0, 1.0), (2.0, 2.0)])  # 1 core busy
    u_unlimited = compute_energy(samples, _DUMMY_METRICS, env4).peak_utilization
    u_limited = compute_energy(samples, _DUMMY_METRICS, env_limited).peak_utilization
    assert u_unlimited == pytest.approx(0.25)
    assert u_limited == pytest.approx(1.0)
