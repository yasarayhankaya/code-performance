"""Tests for the baseline snapshot store."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from code_performance.core import baseline as baseline_mod
from code_performance.core.baseline import (
    DEFAULT_DIR,
    DEFAULT_FILE,
    BaselineStore,
    RunHistoryStore,
    compare_context,
)


def test_first_call_creates_snapshot(tmp_path: Path):
    store = BaselineStore(root=tmp_path)
    snap, created = store.set_if_absent("alpha", {"ET_cpu_s": 1.0, "MP_bytes": 100})
    assert created
    assert snap.metrics["ET_cpu_s"] == 1.0
    assert snap.captured_at  # ISO timestamp set


def test_second_call_does_not_overwrite(tmp_path: Path):
    store = BaselineStore(root=tmp_path)
    first, _ = store.set_if_absent("alpha", {"ET_cpu_s": 1.0})
    second, created2 = store.set_if_absent("alpha", {"ET_cpu_s": 2.0})
    assert not created2
    assert second.metrics == first.metrics  # original snapshot preserved


def test_reset_then_recapture(tmp_path: Path):
    store = BaselineStore(root=tmp_path)
    store.set_if_absent("alpha", {"ET_cpu_s": 1.0})
    assert store.reset("alpha") is True
    assert store.get("alpha") is None
    _, created = store.set_if_absent("alpha", {"ET_cpu_s": 2.0})
    assert created
    assert store.get("alpha").metrics["ET_cpu_s"] == 2.0


def test_list_labels(tmp_path: Path):
    store = BaselineStore(root=tmp_path)
    store.set_if_absent("alpha", {"x": 1})
    store.set_if_absent("beta", {"x": 2})
    assert store.list_labels() == ["alpha", "beta"]


def test_reset_missing_returns_false(tmp_path: Path):
    store = BaselineStore(root=tmp_path)
    assert store.reset("nope") is False


def test_state_dir_self_ignores_from_git(tmp_path: Path):
    """The tool must leave no VCS trace: creating state drops a `.gitignore` (`*`)."""
    store = BaselineStore(root=tmp_path)
    store.set_if_absent("alpha", {"x": 1})
    gitignore = tmp_path / DEFAULT_DIR / ".gitignore"
    assert gitignore.exists()
    # `*` ignores the whole state dir (and itself) so nothing is ever committed.
    assert "*" in gitignore.read_text().splitlines()


def test_history_store_also_self_ignores(tmp_path: Path):
    history = RunHistoryStore(root=tmp_path)
    history.record("alpha", {"x": 1}, {}, iterations=1)
    assert (tmp_path / DEFAULT_DIR / ".gitignore").exists()


# --- concurrency ----------------------------------------------------------
#
# Every mutation is a read-modify-write of one JSON document and MCP calls can
# overlap, so these pin the property that used to be violated outright: with a
# fixed `.tmp` name and no lock, 12 racing writers kept 0-1 of their 12 labels and
# the rest died with FileNotFoundError as one writer's `os.replace` consumed the
# temp file another was still filling. A barrier (not a sleep) is what makes the
# contention reliable, so these stay deterministic and take milliseconds.

_THREADS = 16


def _run_concurrently(work) -> list[BaseException]:
    """Run ``work(i)`` on ``_THREADS`` threads released together; collect failures."""
    barrier = threading.Barrier(_THREADS)
    errors: list[BaseException] = []

    def target(i: int) -> None:
        barrier.wait()
        try:
            work(i)
        except BaseException as exc:  # noqa: BLE001 - the point is that none escape
            errors.append(exc)

    threads = [threading.Thread(target=target, args=(i,)) for i in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return errors


def test_concurrent_writers_keep_every_label(tmp_path: Path):
    """Concurrent baselines for distinct labels must all survive, with no errors.

    This is the data-loss regression: a lost baseline is unrecoverable (the code
    that produced it is gone), and every later run then scores against whatever
    anchor happened to win the race.
    """
    store = BaselineStore(root=tmp_path)
    errors = _run_concurrently(lambda i: store.set_if_absent(f"label{i}", {"ET_cpu_s": float(i)}))
    assert errors == []
    assert store.list_labels() == sorted(f"label{i}" for i in range(_THREADS))
    for i in range(_THREADS):
        assert store.get(f"label{i}").metrics["ET_cpu_s"] == float(i)


def test_concurrent_writers_through_separate_store_instances(tmp_path: Path):
    """The server builds a fresh store per MCP call, so the lock cannot be per-instance."""
    errors = _run_concurrently(
        lambda i: BaselineStore(root=tmp_path).set_if_absent(f"label{i}", {"x": i})
    )
    assert errors == []
    assert len(BaselineStore(root=tmp_path).list_labels()) == _THREADS


def test_concurrent_first_capture_of_one_label_has_a_single_winner(tmp_path: Path):
    """`created` is the signal that a baseline was anchored; only one racer may see it.

    The check and the write have to share the critical section, or several callers
    each report "baseline captured" for the same label.
    """
    store = BaselineStore(root=tmp_path)
    created: list[bool] = []
    lock = threading.Lock()

    def capture(i: int) -> None:
        snap, was_created = store.set_if_absent("shared", {"ET_cpu_s": float(i)})
        with lock:
            created.append(was_created)

    assert _run_concurrently(capture) == []
    assert created.count(True) == 1
    # And every caller was handed the one snapshot that actually persisted.
    assert store.get("shared").metrics["ET_cpu_s"] in {float(i) for i in range(_THREADS)}


def test_concurrent_history_records_keep_every_label(tmp_path: Path):
    """History has the same read-modify-write shape, so it needs the same guarantee."""
    history = RunHistoryStore(root=tmp_path)
    errors = _run_concurrently(lambda i: history.record(f"label{i}", {"x": i}, {}, iterations=i))
    assert errors == []
    for i in range(_THREADS):
        assert history.get(f"label{i}").iterations == i


def test_concurrent_writes_leave_no_temp_files_behind(tmp_path: Path):
    """Temp files are unique per write, so they must not accumulate in the state dir.

    Debris here is both litter and a hint that a rename was skipped; the state dir
    is meant to hold exactly the documents, their lock files and the `.gitignore`.
    """
    store = BaselineStore(root=tmp_path)
    _run_concurrently(lambda i: store.set_if_absent(f"label{i}", {"x": i}))
    assert list((tmp_path / DEFAULT_DIR).glob("*.tmp")) == []


def test_threads_are_still_safe_without_fcntl(tmp_path: Path, monkeypatch):
    """`fcntl` is POSIX-only: where it is missing we degrade, never crash.

    Cross-process safety is genuinely unavailable there, but a single server
    process must still be internally consistent.
    """
    monkeypatch.setattr(baseline_mod, "fcntl", None)
    store = BaselineStore(root=tmp_path)
    errors = _run_concurrently(lambda i: store.set_if_absent(f"label{i}", {"x": i}))
    assert errors == []
    assert len(store.list_labels()) == _THREADS
    assert list((tmp_path / DEFAULT_DIR).glob("*.lock")) == []  # nothing to lock with


@pytest.mark.skipif(baseline_mod.fcntl is None, reason="advisory file locks need POSIX fcntl")
def test_separate_processes_do_not_lose_labels(tmp_path: Path):
    """Two servers (or a server and a CLI run) can share one state dir.

    An in-process lock says nothing about them, which is why the critical section
    is anchored on an advisory file lock. Kept to four short-lived children so it
    stays a second-scale test rather than a flaky stress test.
    """
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys\n"
                "from code_performance.core.baseline import BaselineStore\n"
                "store = BaselineStore(root=sys.argv[1])\n"
                "for i in range(10):\n"
                "    store.set_if_absent(f'{sys.argv[2]}-{i}', {'x': i})\n",
                str(tmp_path),
                f"proc{n}",
            ],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        )
        for n in range(4)
    ]
    assert [p.wait(timeout=60) for p in procs] == [0, 0, 0, 0]
    assert len(BaselineStore(root=tmp_path).list_labels()) == 40


def test_lock_file_never_lands_in_the_measured_project(tmp_path: Path):
    """Zero footprint is a hard rule: locking must not write into the project tree."""
    project = tmp_path / "project"
    project.mkdir()
    state = tmp_path / "state"
    before = set(project.rglob("*"))

    BaselineStore(root=state).set_if_absent("alpha", {"x": 1})
    RunHistoryStore(root=state).record("alpha", {"x": 1}, {}, iterations=1)

    assert set(project.rglob("*")) == before
    locks = list((state / DEFAULT_DIR).glob("*.lock"))
    assert locks  # the lock is a real file, and it lives with the state it guards


def test_unserializable_payload_leaves_the_store_untouched(tmp_path: Path):
    """A write that cannot be encoded must not truncate the store or leave debris.

    Encoding happens before the temp file exists, so the previous document stays
    the current one.
    """
    store = BaselineStore(root=tmp_path)
    store.set_if_absent("alpha", {"x": 1})
    with pytest.raises(TypeError):
        store.set_if_absent("beta", {"x": object()})
    assert store.list_labels() == ["alpha"]
    assert list((tmp_path / DEFAULT_DIR).glob("*.tmp")) == []


# --- context fingerprint --------------------------------------------------


def test_context_fingerprint_round_trips(tmp_path: Path):
    """A baseline is only a valid reference for runs measured the same way.

    The fingerprint is what makes that checkable later, so it has to survive the
    trip through disk verbatim — including keys this version knows nothing about.
    """
    context = {
        "command": "pytest -q",
        "language": "python",
        "isolation": "none",
        "sample_hz": 100.0,
        "repeat": 3,
        "warmup_runs": 1,
        "platform": "darwin",
        "machine": "arm64",
        "cpu_count": 10,
        "future_field": ["anything"],
    }
    BaselineStore(root=tmp_path).set_if_absent("alpha", {"x": 1}, context=context)
    assert BaselineStore(root=tmp_path).get("alpha").context == context


def test_context_defaults_to_empty_when_not_supplied(tmp_path: Path):
    store = BaselineStore(root=tmp_path)
    snap, _ = store.set_if_absent("alpha", {"x": 1})
    assert snap.context == {}
    assert store.get("alpha").context == {}


def test_baselines_written_before_fingerprints_still_load(tmp_path: Path):
    """Old baselines on disk have no `context` key and must not be invalidated by it.

    They are the whole point of the store: silently dropping or re-anchoring them
    on upgrade would throw away every improvement measured so far.
    """
    legacy = {
        "alpha": {
            "captured_at": "2026-01-01T00:00:00+00:00",
            "metrics": {"ET_cpu_s": 1.0},
            "notes": "before fingerprints existed",
            "spread": {"ET_cpu_s": 0.02},
        }
    }
    (tmp_path / DEFAULT_DIR).mkdir(parents=True)
    (tmp_path / DEFAULT_DIR / DEFAULT_FILE).write_text(json.dumps(legacy), encoding="utf-8")

    snap = BaselineStore(root=tmp_path).get("alpha")
    assert snap.metrics["ET_cpu_s"] == 1.0
    assert snap.spread == {"ET_cpu_s": 0.02}
    assert snap.context == {}
    # An unknown provenance is not a mismatch: no re-anchor is demanded of the user.
    assert compare_context(snap.context, {"command": "pytest -q", "isolation": "none"}) == []


def test_compare_context_lists_differing_keys_sorted():
    stored = {"command": "pytest -q", "isolation": "none", "sample_hz": 100.0, "repeat": 3}
    current = {"command": "pytest -x", "isolation": "docker", "sample_hz": 100.0, "repeat": 3}
    assert compare_context(stored, current) == ["command", "isolation"]


def test_compare_context_ignores_keys_only_one_side_knows():
    """Comparing on the intersection keeps a widened fingerprint from crying wolf.

    Adding a field to the recorded set must not make every existing baseline
    report a mismatch on the next run.
    """
    stored = {"command": "pytest -q"}
    current = {"command": "pytest -q", "cpu_count": 10, "isolation": "none"}
    assert compare_context(stored, current) == []
    assert compare_context({}, current) == []
    assert compare_context(None, current) == []
    assert compare_context(stored, {}) == []


def test_compare_context_tolerates_json_number_widening():
    """`sample_hz: 100` round-trips out of JSON as an int; that is not a real change."""
    assert compare_context({"sample_hz": 100}, {"sample_hz": 100.0}) == []
