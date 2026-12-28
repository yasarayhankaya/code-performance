"""Regression tests for baseline-store root resolution in the server.

Default storage is **outside the project tree** (the 2026-06-27 zero-footprint
change): the tool rides along in the agent's test loop and writes nothing into the
working directory. State lives in the OS cache dir, keyed by the project's absolute
path so repos never collide. ``CODE_PERFORMANCE_ROOT`` overrides this (e.g. to keep
baselines in-repo for a team to share).
"""

from __future__ import annotations

from pathlib import Path

from code_performance.core.baseline import (
    DEFAULT_DIR,
    DEFAULT_FILE,
    os_cache_dir,
    project_state_key,
)
from code_performance.server import _store


def test_default_store_is_outside_the_project_tree(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CODE_PERFORMANCE_ROOT", raising=False)
    project = tmp_path / "project"
    project.mkdir()

    store = _store(str(project))
    # Nothing is written under the project; state lives in the OS cache dir.
    assert project not in store.path.parents
    assert os_cache_dir() in store.path.parents


def test_default_store_is_stable_and_per_project(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CODE_PERFORMANCE_ROOT", raising=False)
    a = tmp_path / "alpha"
    b = tmp_path / "beta"
    a.mkdir()
    b.mkdir()

    # Same project → same location (deterministic); different projects → different.
    assert _store(str(a)).path == _store(str(a)).path
    assert _store(str(a)).path != _store(str(b)).path


def test_store_env_override_wins(tmp_path: Path, monkeypatch):
    """An override outside the project is honored, but still keyed per project."""
    override = tmp_path / "override"
    project = tmp_path / "project"
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(override))
    store = _store(str(project))
    key = project_state_key(str(project))
    assert store.path == override / key / DEFAULT_DIR / DEFAULT_FILE


def test_shared_absolute_override_does_not_collide_across_projects(tmp_path: Path, monkeypatch):
    """Two projects under one absolute CODE_PERFORMANCE_ROOT get distinct state files.

    Before per-project keying, every project measured under a shared root landed
    in one ``baselines.json`` and labels collided across projects — significant
    on a shared cloud server where one fleet-wide root is the natural setup.
    """
    override = tmp_path / "shared"
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(override))
    a = tmp_path / "alpha"
    b = tmp_path / "beta"
    a.mkdir()
    b.mkdir()
    assert _store(str(a)).path != _store(str(b)).path
    # Both still live under the override — the point of setting it.
    assert override in _store(str(a)).path.parents
    assert override in _store(str(b)).path.parents


def test_relative_override_escaping_the_project_is_keyed_too(tmp_path: Path, monkeypatch):
    """`CODE_PERFORMANCE_ROOT=../shared` from two sibling projects must not collide.

    The collision is a property of where the directory *lands* (outside the
    project), not of how the override was spelled.
    """
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(Path("..") / "shared"))
    a = tmp_path / "alpha"
    b = tmp_path / "beta"
    a.mkdir()
    b.mkdir()
    assert _store(str(a)).path != _store(str(b)).path


def test_env_override_can_keep_state_in_repo(tmp_path: Path, monkeypatch):
    """`CODE_PERFORMANCE_ROOT=<project>` opts back in to in-repo baselines.

    An in-tree root is per-project by construction, so it stays *unkeyed* —
    the documented ``<project>/.code_performance/`` layout a team commits.
    """
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(project))
    store = _store(str(project))
    assert store.path == project / DEFAULT_DIR / DEFAULT_FILE


def test_relative_override_inside_repo_stays_unkeyed(tmp_path: Path, monkeypatch):
    """`CODE_PERFORMANCE_ROOT=.` — the documented in-repo use — keeps its layout."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", ".")
    store = _store(str(project))
    assert store.path == project / DEFAULT_DIR / DEFAULT_FILE
