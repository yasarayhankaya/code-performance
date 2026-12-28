"""Tests for the RAPL reader (measured package energy) with a fake sysfs tree."""

from __future__ import annotations

from pathlib import Path

from code_performance.core.rapl import RaplReader, make_reader


def _pkg(base: Path, name: str, energy_uj: int, max_range: int = 1_000_000) -> Path:
    p = base / name
    p.mkdir(parents=True)
    (p / "energy_uj").write_text(str(energy_uj))
    (p / "max_energy_range_uj").write_text(str(max_range))
    return p


def test_reads_accumulated_delta(tmp_path: Path):
    pkg = _pkg(tmp_path, "intel-rapl:0", 1000)
    r = RaplReader(tmp_path)
    assert r.available
    assert r.read() == 0  # nothing consumed since construction yet
    (pkg / "energy_uj").write_text("1500")
    assert r.read() == 500
    (pkg / "energy_uj").write_text("2000")
    assert r.read() == 1000  # monotonic accumulation


def test_handles_counter_wraparound(tmp_path: Path):
    pkg = _pkg(tmp_path, "intel-rapl:0", 900_000, max_range=1_000_000)
    r = RaplReader(tmp_path)
    (pkg / "energy_uj").write_text("100000")  # wrapped past the 1e6 range
    # delta = (100000 - 900000) + 1_000_000 = 200_000
    assert r.read() == 200_000


def test_sums_multiple_packages(tmp_path: Path):
    p0 = _pkg(tmp_path, "intel-rapl:0", 1000)
    p1 = _pkg(tmp_path, "intel-rapl:1", 2000)
    r = RaplReader(tmp_path)
    (p0 / "energy_uj").write_text("1500")
    (p1 / "energy_uj").write_text("2500")
    assert r.read() == 1000  # 500 + 500


def test_skips_subzones(tmp_path: Path):
    pkg = _pkg(tmp_path, "intel-rapl:0", 1000)
    _pkg(tmp_path, "intel-rapl:0:0", 5000)  # a sub-zone (part of the package)
    r = RaplReader(tmp_path)
    (pkg / "energy_uj").write_text("2000")
    (tmp_path / "intel-rapl:0:0" / "energy_uj").write_text("9000")
    assert r.read() == 1000  # only the top-level package, not the sub-zone


def test_unavailable_when_absent(tmp_path: Path):
    r = RaplReader(tmp_path / "does-not-exist")
    assert not r.available
    assert r.read() is None
    assert make_reader(tmp_path / "does-not-exist") is None


def test_make_reader_returns_reader_when_present(tmp_path: Path):
    _pkg(tmp_path, "intel-rapl:0", 1000)
    assert make_reader(tmp_path) is not None
