"""Tests for the environment probe + power-model resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_performance.core.environment import (
    DEFAULT_IDLE_FRACTION,
    EnvironmentInfo,
    PowerModel,
    probe_environment,
    read_cgroup_cpu_limit,
    resolve_power_model,
)


def _env(cpu_limit: float | None, logical: int = 8) -> EnvironmentInfo:
    return EnvironmentInfo(
        env_type="container",
        logical_cpus=logical,
        physical_cpus=logical,
        power=PowerModel(p_idle_w=40.0, p_max_w=140.0, source="test"),
        energy_source="modeled",
        measured_energy_available=False,
        cpu_limit=cpu_limit,
    )


def test_probe_returns_sane_environment():
    env = probe_environment()
    assert isinstance(env, EnvironmentInfo)
    assert env.logical_cpus >= 1
    assert env.physical_cpus >= 1
    assert env.env_type in {"laptop", "host", "vm", "container", "kubernetes"}
    # The default power model must satisfy 0 < P_idle < P_max.
    assert 0 < env.power.p_idle_w < env.power.p_max_w
    assert env.power.confidence == "modeled"


def test_default_power_scales_with_cores_and_idle_fraction():
    pm = resolve_power_model(physical_cpus=8)
    assert pm.source == "default_estimate"
    assert pm.p_max_w == pytest.approx(30.0 + 7.0 * 8)
    assert pm.p_idle_w == pytest.approx(DEFAULT_IDLE_FRACTION * pm.p_max_w)


def test_caller_override_takes_precedence():
    pm = resolve_power_model(physical_cpus=8, p_idle_w=50.0, p_max_w=200.0)
    assert pm.source == "caller_override"
    assert pm.p_idle_w == 50.0
    assert pm.p_max_w == 200.0


def test_partial_override_fills_idle_from_fraction():
    pm = resolve_power_model(physical_cpus=8, p_max_w=200.0)
    assert pm.source == "caller_override"
    assert pm.p_max_w == 200.0
    assert pm.p_idle_w == pytest.approx(DEFAULT_IDLE_FRACTION * 200.0)


def test_env_var_override(monkeypatch):
    monkeypatch.setenv("CODE_PERFORMANCE_P_MAX_W", "300")
    monkeypatch.setenv("CODE_PERFORMANCE_P_IDLE_W", "120")
    pm = resolve_power_model(physical_cpus=8)
    assert pm.source == "env_override"
    assert pm.p_max_w == 300.0
    assert pm.p_idle_w == 120.0


def test_idle_clamped_below_max_even_with_bad_override():
    # An absurd idle >= max is clamped to keep the invariant.
    pm = resolve_power_model(physical_cpus=8, p_idle_w=999.0, p_max_w=100.0)
    assert pm.p_idle_w < pm.p_max_w


def test_power_model_as_dict_shape():
    d = PowerModel(p_idle_w=40.0, p_max_w=100.0, source="default_estimate").as_dict()
    assert d["model"] == "fan2007_linear"
    assert d["confidence"] == "modeled"
    assert set(d) == {"model", "p_idle_w", "p_max_w", "source", "confidence"}


def test_cgroup_cpu_limit_parses_quota_over_period(tmp_path: Path):
    (tmp_path / "cpu.max").write_text("200000 100000\n")
    assert read_cgroup_cpu_limit(tmp_path) == 2.0


def test_cgroup_cpu_limit_unlimited_returns_none(tmp_path: Path):
    (tmp_path / "cpu.max").write_text("max 100000\n")
    assert read_cgroup_cpu_limit(tmp_path) is None


def test_cgroup_cpu_limit_absent_returns_none(tmp_path: Path):
    assert read_cgroup_cpu_limit(tmp_path) is None


def test_effective_cpus_uses_limit_then_logical():
    assert _env(cpu_limit=2.0, logical=8).effective_cpus == 2.0
    assert _env(cpu_limit=None, logical=8).effective_cpus == 8.0
    # A limit above the physical count can't exceed the logical CPUs.
    assert _env(cpu_limit=100.0, logical=8).effective_cpus == 8.0


def test_environment_as_dict_includes_cpu_fields():
    d = _env(cpu_limit=2.0, logical=8).as_dict()
    assert d["cpu_limit"] == 2.0
    assert d["effective_cpus"] == 2.0
    assert "energy_source" in d and "measured_energy_available" in d
