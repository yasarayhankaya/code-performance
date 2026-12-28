"""Baseline-snapshot persistence.

The reference is the code itself at baseline: we capture metrics the first time
we see a given label, hold that snapshot fixed, and score every later version
as cumulative improvement from it.

Storage location — **zero footprint in the project by default.** The tool is
meant to ride along in the agent's existing test loop and write *nothing* into the
working tree. So state lives **outside** the project, in the OS cache dir keyed by
the project's absolute path (``project_state_root``): e.g. on macOS
``~/Library/Caches/code-performance/<project>-<hash>/.code_performance/baselines.json``
(the stores nest ``DEFAULT_DIR`` under whatever root they are given). Keying by
path keeps repos isolated; nothing ever appears in ``git status`` because nothing
is written inside the repo at all.

Escape hatch: set ``CODE_PERFORMANCE_ROOT`` to a directory to store state there
instead (e.g. ``CODE_PERFORMANCE_ROOT=.`` to keep baselines *in* the repo so a team
can commit/share them). An override that lands outside the project is shareable
across projects, so it gets the same per-project ``project_state_key`` subdirectory
as the cache dir — see ``server._state_root`` for the resolution rules. Wherever
the dir lands, we still drop a ``.gitignore``
(``*``) in it as belt-and-suspenders, so even an in-tree override never shows up in
a diff or PR. We never create or modify any other file in the project; ``measure``
only *runs* the project's existing test command.

Concurrency — both stores hold *one* JSON document per file and every mutation is
a read-modify-write, while MCP calls can overlap (an agent driving several labels,
or several projects sharing one state dir). Serializing only the write is not
enough: two writers that each load the same snapshot still drop one entry. So the
whole load→mutate→save cycle runs under ``_JsonStore._exclusive`` (see there), and
the save itself goes through a uniquely named temp file so that concurrent savers
cannot ``os.replace`` each other's half-written file.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # non-POSIX (Windows): degrade to in-process locking only
    fcntl = None  # type: ignore[assignment]

DEFAULT_DIR = ".code_performance"
DEFAULT_FILE = "baselines.json"
APP_NAME = "code-performance"

# Dropped into our state dir the first time we create it, so the tool leaves
# **no trace in the user's version control** — the directory is local
# measurement state, never source code. Mirrors pytest/ruff/mypy cache dirs
# (`*` ignores the dir's whole contents, including this file itself), honouring
# the "we don't touch your code" contract even on disk.
_GITIGNORE_BODY = (
    "# Created automatically by code-performance.\n"
    "# This directory is local measurement state (baselines/history), not source\n"
    "# code. It is safe to delete and is intentionally excluded from version\n"
    "# control so the tool leaves no trace in your repository.\n"
    "*\n"
)


def _ensure_state_dir(directory: Path) -> None:
    """Create our state dir and self-ignore it from git (idempotent, best-effort)."""
    directory.mkdir(parents=True, exist_ok=True)
    gitignore = directory / ".gitignore"
    if not gitignore.exists():
        # Best-effort: never let bookkeeping fail a measurement.
        with contextlib.suppress(OSError):
            gitignore.write_text(_GITIGNORE_BODY, encoding="utf-8")


def os_cache_dir() -> Path:
    """The OS-appropriate per-user cache dir for our state (no extra dependency)."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / APP_NAME
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_NAME / "Cache"
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / APP_NAME


def project_state_key(project_dir: str | os.PathLike | None) -> str:
    """The per-project subdirectory name every shared state root is keyed by.

    Keyed by the project's absolute path so distinct repos never collide — in the
    OS cache dir *and* under a shared ``CODE_PERFORMANCE_ROOT``, which is the same
    many-projects-one-directory shape arrived at by configuration instead of
    default. A readable ``<name>-<hash>`` keeps it debuggable; moving the repo
    simply re-anchors the (self-relative) baseline, which is harmless.
    """
    project = (Path(project_dir) if project_dir else Path.cwd()).resolve()
    digest = hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", project.name) or "project"
    return f"{safe}-{digest}"


def project_state_root(project_dir: str | os.PathLike | None) -> Path:
    """Map a project directory to a private state dir **outside** the project tree.

    Placed in the OS cache dir and keyed per project (``project_state_key``), so
    the tool writes nothing into the working tree.
    """
    return os_cache_dir() / project_state_key(project_dir)


# One lock object per state file, shared by every store instance that points at it:
# the server builds a fresh ``BaselineStore`` per MCP call, so a per-instance lock
# would serialize nothing. Keyed by realpath so two spellings of the same file (a
# symlinked cache dir, a relative root) share one lock; the map is bounded by the
# number of projects a single server process touches.
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock(path: Path) -> threading.Lock:
    key = os.path.realpath(path)
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = _PROCESS_LOCKS[key] = threading.Lock()
        return lock


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Replace ``path`` with ``data``, all-or-nothing.

    The temp file is unique (``mkstemp``) and in the *target's* directory: a fixed
    name lets concurrent writers ``os.replace`` a file another writer is still
    filling, and a temp file elsewhere would make the rename cross-filesystem and
    therefore non-atomic. Serializing first means a payload we cannot encode fails
    before anything touches the disk; anything that fails later takes its temp file
    with it so a crash never leaves debris in the state dir.
    """
    payload = json.dumps(data, indent=2, sort_keys=True)
    _ensure_state_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    # Durability of the rename itself needs the directory entry on disk too, but a
    # state dir we cannot fsync (some network filesystems) must not fail a run.
    with contextlib.suppress(OSError):
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


class _JsonStore:
    """A single JSON document, mutated read-modify-write under one lock.

    ``_exclusive`` is the whole critical section and is deliberately **not**
    re-entrant: ``_load``/``_save`` never take it themselves, so public mutators
    take it exactly once and no path can nest it. Readers stay lock-free — writes
    land via ``os.replace``, so a reader sees either the entire old document or the
    entire new one, and taking the lock would make a mere ``get`` create the state
    dir and lock file as a side effect.
    """

    filename = ""

    def __init__(self, root: str | os.PathLike | None = None) -> None:
        self.root = Path(root) if root else Path.cwd()
        self.path = self.root / DEFAULT_DIR / self.filename

    @contextlib.contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Serialize load+mutate+save against other threads *and* other processes.

        Two layers because neither covers the other: ``flock`` is per open file
        description and does not arbitrate between threads of one process, and a
        ``threading.Lock`` says nothing about the second MCP server or a CLI run
        sharing the state dir. The lock lives on its own file in the state dir
        (never in the measured project — that is the zero-footprint rule) so it
        survives the ``os.replace`` that swaps the document's inode. It is left
        behind on purpose: unlinking it would let two processes hold locks on
        different inodes. ``fcntl`` is POSIX-only and can be absent or unsupported
        by the filesystem; that degrades to in-process safety rather than failing a
        measurement, which is the pre-existing behavior everywhere.
        """
        with _process_lock(self.path):
            if fcntl is None:
                yield
                return
            _ensure_state_dir(self.path.parent)
            lock_path = self.path.with_name(f"{self.path.name}.lock")
            try:
                fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
            except OSError:
                yield
                return
            try:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)  # releases the flock

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _save(self, data: dict[str, Any]) -> None:
        _atomic_write_json(self.path, data)


@dataclass(frozen=True)
class BaselineSnapshot:
    captured_at: str  # ISO-8601 UTC
    metrics: dict  # serialized Metrics.as_dict()
    notes: str = ""
    spread: dict = field(default_factory=dict)  # per-metric cv at capture (noise floor)
    # How the baseline was produced (command, isolation, sample_hz, host, ...). A
    # snapshot is only a valid reference for runs measured the same way; reusing
    # `label="default"` under a different command or isolation mode otherwise
    # reports meaningless "savings". Free-form on purpose: callers decide what is
    # worth fingerprinting without a storage change, and unknown keys survive a
    # round-trip. Empty for baselines captured before this existed.
    context: dict[str, Any] = field(default_factory=dict)
    # Metrics this snapshot deliberately does not hold, and why: field name -> reason,
    # the same vocabulary the report uses. A host whose sandbox refuses process-tree
    # enumeration as *policy* can never produce a trustworthy MP/MI, so requiring all four
    # metrics at once would leave it with no anchor at all and nothing to compare its
    # (kernel-counted, correct) ET_cpu against. Such a run anchors what it could measure
    # and omits the rest — `compute_savings` reports `None` for a field the reference does
    # not have, so the memory comparison is simply absent rather than wrong. This key is
    # what separates that from a corrupt or truncated snapshot.
    omitted_metrics: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "captured_at": self.captured_at,
            "metrics": self.metrics,
            "notes": self.notes,
            "spread": self.spread,
            "context": self.context,
            # Conditional: this serves the stored file *and* `get_baseline`'s
            # reply, so an always-present empty dict would cost tokens on every normal
            # lookup to say nothing. `from_json` defaults it, so the round-trip is exact.
            **({"omitted_metrics": self.omitted_metrics} if self.omitted_metrics else {}),
        }

    @classmethod
    def from_json(cls, data: dict) -> BaselineSnapshot:
        return cls(
            captured_at=data.get("captured_at", ""),
            metrics=data.get("metrics", {}),
            notes=data.get("notes", ""),
            spread=data.get("spread", {}),
            context=data.get("context", {}),
            omitted_metrics=data.get("omitted_metrics", {}),
        )


# Context keys that are *records*, not compared conditions. The artifact (the resolved
# executable's identity) is expected to change on every iteration of a compiled
# optimization loop — the rebuild IS the change being measured — so treating its drift
# like the fingerprint's would disqualify every honest iteration. It is persisted for
# audit (`get_baseline` shows what bytes anchored) and surfaced as its own conditional
# disclosure (`baseline.artifact_changed`), never as `context_changed` drift.
UNCOMPARED_CONTEXT_KEYS = frozenset({"artifact", "min_sample_count"})


def compare_context(stored: dict[str, Any] | None, current: dict[str, Any] | None) -> list[str]:
    """Names of the context keys the two fingerprints disagree on, sorted.

    Only keys present on *both* sides count. A key one side never recorded is
    unknown, not changed: baselines captured before fingerprints existed would
    otherwise look like "everything differs" and push the agent to re-anchor a
    perfectly good reference. Sorted so callers can put the result straight into a
    report without it churning between runs. ``UNCOMPARED_CONTEXT_KEYS`` are
    records riding along in the context and are never reported as drift.
    """
    if not stored or not current:
        return []
    return sorted(
        key
        for key in stored.keys() & current.keys()
        if key not in UNCOMPARED_CONTEXT_KEYS and stored[key] != current[key]
    )


class BaselineStore(_JsonStore):
    """File-backed key/value store of baseline snapshots, keyed by label."""

    filename = DEFAULT_FILE

    def get(self, label: str) -> BaselineSnapshot | None:
        raw = self._load().get(label)
        return BaselineSnapshot.from_json(raw) if raw else None

    def set_if_absent(
        self,
        label: str,
        metrics: dict,
        notes: str = "",
        spread: dict | None = None,
        context: dict[str, Any] | None = None,
        omitted_metrics: dict[str, str] | None = None,
    ) -> tuple[BaselineSnapshot, bool]:
        """Return (snapshot, created). Never overwrites existing baselines.

        The "first-seen anchor" semantics are enforced here: only
        the *first* call for a label persists a snapshot. Callers that need to
        reset use ``reset``. The check and the write share one critical section,
        so concurrent first calls for the same label agree on a single winner
        instead of both believing they created it.

        Write-once applies to a *partial* snapshot exactly as it does to a full one: a
        later run on a host that can see the process tree does not get to fill in the
        missing MP/MI. Blending two runs' measurements into one reference would produce a
        baseline that never existed as a measurement, and the memory half would silently
        date from a different point in the optimization loop than the CPU half.
        ``reset`` remains the only way to get a complete anchor.
        """
        with self._exclusive():
            data = self._load()
            if label in data:
                return BaselineSnapshot.from_json(data[label]), False
            snap = BaselineSnapshot(
                captured_at=datetime.now(timezone.utc).isoformat(),
                metrics=metrics,
                notes=notes,
                spread=spread or {},
                context=context or {},
                omitted_metrics=omitted_metrics or {},
            )
            data[label] = snap.to_json()
            self._save(data)
            return snap, True

    def reset(self, label: str) -> bool:
        with self._exclusive():
            data = self._load()
            if label not in data:
                return False
            del data[label]
            self._save(data)
            return True

    def list_labels(self) -> list[str]:
        return sorted(self._load().keys())


HISTORY_FILE = "history.json"


@dataclass(frozen=True)
class RunRecord:
    """The most recent run for a label — the *mutable* counterpart to the
    immutable baseline. Used to compute marginal (vs. previous) improvement and
    the iterate-to-convergence stop signal. Overwritten every ``measure``.
    """

    metrics: dict
    spread: dict
    iterations: int
    updated_at: str
    # What produced this record, in the same vocabulary as the baseline's fingerprint.
    # The anchor's context cannot stand in for it: this record is overwritten even on
    # runs whose *anchor* comparison is withheld (a changed command still iterates its
    # own series and deserves a reference), so the last run and the anchor can
    # legitimately describe different commands. Without its own fingerprint the
    # marginal comparison has no way to notice — measured before this existed, an
    # A→B→A command sequence reported the return to A as a ~90% marginal
    # "improvement" over B. Empty for records written before contexts existed;
    # ``compare_context`` treats those as unknown, not changed, which is
    # self-limiting the same way the anchor's backfill is.
    context: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "metrics": self.metrics,
            "spread": self.spread,
            "iterations": self.iterations,
            "updated_at": self.updated_at,
            "context": self.context,
        }

    @classmethod
    def from_json(cls, data: dict) -> RunRecord:
        return cls(
            metrics=data.get("metrics", {}),
            spread=data.get("spread", {}),
            iterations=int(data.get("iterations", 0)),
            updated_at=data.get("updated_at", ""),
            context=data.get("context", {}),
        )


class RunHistoryStore(_JsonStore):
    """File-backed store of the *previous* run per label (``history.json``).

    Unlike ``BaselineStore`` (first-seen, never overwritten), this is updated on
    every ``measure`` so the next call can compute "did the last change help?".
    """

    filename = HISTORY_FILE

    def get(self, label: str) -> RunRecord | None:
        raw = self._load().get(label)
        return RunRecord.from_json(raw) if raw else None

    def record(
        self,
        label: str,
        metrics: dict,
        spread: dict,
        iterations: int,
        context: dict[str, Any] | None = None,
    ) -> RunRecord:
        """Overwrite the stored last-run for ``label`` and return it."""
        rec = RunRecord(
            metrics=metrics,
            spread=spread or {},
            iterations=iterations,
            updated_at=datetime.now(timezone.utc).isoformat(),
            context=context or {},
        )
        with self._exclusive():
            data = self._load()
            data[label] = rec.to_json()
            self._save(data)
        return rec

    def reset(self, label: str) -> bool:
        with self._exclusive():
            data = self._load()
            if label not in data:
                return False
            del data[label]
            self._save(data)
            return True
