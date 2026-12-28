"""Memory figures from too few samples are never called significant.

Found by giving the README to an agent: an 80% CPU saving was real, but the same report
called a 98% GB-seconds saving significant on two samples.
"""

import sys

import pytest

from code_performance import server
from code_performance.core.analyzer import Metrics
from code_performance.core.reporter import assess_significance, compute_convergence

REASON = "too_few_samples"


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(tmp_path / "state"))
    return tmp_path


def _write(d, mb, seconds):
    d.mkdir(exist_ok=True)
    (d / "work.py").write_text(
        f"import time\nx = bytearray({mb} * 1024 * 1024)\n"
        f"t = time.process_time()\nwhile time.process_time() - t < {seconds}: pass\n"
    )
    return str(d)


def test_only_memory_loses_its_verdict():
    savings = {"savings_ET_cpu": 0.8, "savings_ET_wall": 0.7, "savings_MP": 0.4, "savings_MI": 0.9}
    sig = assess_significance(savings, None, None, 0.05, memory_too_few_samples=True)
    assert sig["savings_ET_cpu"]["significant"] is sig["savings_ET_wall"]["significant"] is True
    for key in ("savings_MP", "savings_MI"):
        assert sig[key]["significant"] is False and sig[key]["reason"] == REASON
    enough = assess_significance(savings, None, None, 0.05)
    assert all(v["significant"] is True and "reason" not in v for v in enough.values())


def test_measure_flags_a_short_run_and_trusts_a_long_one(project):
    command = f"{sys.executable} work.py"
    for seconds, trusted in ((0.02, False), (1.5, True)):
        label = str(seconds)
        d = _write(project / label, 80, seconds)
        server.measure(command=command, cwd=d, label=label, repeat=3)
        _write(project / label, 5, seconds)
        rep = server.measure(command=command, cwd=d, label=label, repeat=3)
        peak = rep["savings_significance"]["savings_MP"]
        assert rep["savings"]["savings_MP"] > 0.5
        assert peak["significant"] is trusted
        assert (peak.get("reason") == REASON) is not trusted
        assert ("savings_MP" in rep["convergence"]["per_metric"]) is trusted


def test_a_thin_baseline_counts_too(project):
    d = _write(project / "p", 80, 0.02)
    server.measure(command=f"{sys.executable} work.py", cwd=d, label="t", repeat=3)
    _write(project / "p", 5, 1.5)
    rep = server.measure(command=f"{sys.executable} work.py", cwd=d, label="t", repeat=3)
    assert rep["measurement"]["resolution_limited"] is False
    assert rep["savings_significance"]["savings_MP"]["reason"] == REASON
    assert "context_changed" not in rep["baseline"]  # a sample count is not drift


def test_compare_says_so_per_side(project):
    a, b = _write(project / "a", 80, 0.02), _write(project / "b", 5, 0.02)
    rep = server.compare(cwd_a=a, cwd_b=b, command=f"{sys.executable} work.py", repeat=3)
    assert rep["a"]["resolution_limited"] is rep["b"]["resolution_limited"] is True
    peak = rep["changes"]["MP_bytes"]
    assert peak["significant"] is False and peak["reason"] == REASON
    assert "too few samples" in rep["summary"]


def test_an_unknown_reference_count_is_not_too_few():
    from code_performance.core.reporter import too_few_samples

    assert too_few_samples(None) is False
    assert too_few_samples(2) is True and too_few_samples(10) is False


def test_convergence_makes_no_claim_about_unreliable_memory():
    m = Metrics(ET_wall_s=1.0, ET_cpu_s=1.0, MP_bytes=50, MI_byte_seconds=50.0)
    prev = {"ET_wall_s": 2.0, "ET_cpu_s": 2.0, "MP_bytes": 100, "MI_byte_seconds": 100.0}
    c = compute_convergence(m, prev, None, None, 0.05, 2, memory_too_few_samples=True)
    assert set(c["per_metric"]) == {"savings_ET_cpu"}
