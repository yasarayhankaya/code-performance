"""Language adapters: the small, language-specific part of measurement.

Per the EffiBench-X
paper (arXiv:2505.13004): our ET/MP/MI metrics are **already language-agnostic**
(the collector samples the whole process tree). So an adapter does *not* touch
metric math. It only supplies the per-language ergonomics:

1. **detection** — recognize the project's language from marker files,
2. **default test/bench command** — what to run when the caller doesn't specify,
3. **warmup discards** — how many leading runs to drop so build-system languages
   (JVM, Node, Go, Rust, .NET) report steady-state rather than one-time
   compile/dependency-fetch cost. Note that this cannot warm a *JIT*: each run is a
   fresh process, so JIT and class loading are re-paid every run — see the warmup
   rationale in `registry.py`.

We deliberately do **not** reproduce EffiBench-X's benchmark scaffolding (per
-language expert baselines, translated canonical solutions, test templates): we
measure the project's own command in place against its self-relative history.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

# A resolver maps a project directory to the command string to run (or None when
# the language is detected but no default command can be inferred).
CommandResolver = Callable[[Path], "str | None"]


class LanguageAdapter:
    """One language's detection markers, default command, and warmup policy."""

    def __init__(
        self,
        name: str,
        display: str,
        markers: tuple[str, ...],
        command_resolver: CommandResolver,
        *,
        warmup_runs: int = 0,
        notes: str = "",
    ) -> None:
        self.name = name
        self.display = display
        self.markers = markers
        self._resolver = command_resolver
        self.warmup_runs = warmup_runs
        self.notes = notes

    def detect(self, cwd: str | Path) -> bool:
        """True if any marker file/glob is present in ``cwd``."""
        root = Path(cwd)
        for marker in self.markers:
            if "*" in marker:
                if next(root.glob(marker), None) is not None:
                    return True
            elif (root / marker).exists():
                return True
        return False

    def default_test_command(self, cwd: str | Path) -> str | None:
        """The command to run for this language in ``cwd`` (may be None)."""
        return self._resolver(Path(cwd))

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "display": self.display,
            "warmup_runs": self.warmup_runs,
            "markers": list(self.markers),
        }
