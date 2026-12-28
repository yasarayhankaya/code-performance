"""Measured CPU-package energy via Linux RAPL (``/sys/class/powercap``).

RAPL exposes a per-package **cumulative energy** counter (``energy_uj``,
microjoules) for Intel/AMD CPUs. Sampling it over a run turns the deltas into a
**measured** power time series — the same shape as our modeled one, but real — so
the energy/power report can be upgraded from ``confidence: modeled`` to
``measured`` on the Linux servers engineers actually run on before a PR.

Caveats handled here:
- **Wraparound:** the counter wraps at ``max_energy_range_uj``; ``read()`` returns a
  monotonically increasing total since the reader was created, adding the range back
  on each wrap, per package.
- **Multiple packages/sockets:** summed across top-level ``intel-rapl:N`` zones
  (sub-zones like ``intel-rapl:0:0`` are *parts* of a package — skipped to avoid
  double counting).
- **Permissions:** since the 2020 platypus mitigation, ``energy_uj`` is often
  root-only. We probe readability once at construction; if it can't be read,
  ``available`` is ``False`` and callers fall back to the modeled path.

The reader is testable: pass ``base`` to point at a fake sysfs tree.
"""

from __future__ import annotations

import re
from pathlib import Path

_DEFAULT_BASE = Path("/sys/class/powercap")
# Top-level package zones only: "intel-rapl:0", "intel-rapl:1", ... (no sub-zones).
_PACKAGE_RE = re.compile(r"^intel-rapl:\d+$")


class RaplReader:
    """Reads accumulated package energy (µJ) across RAPL package zones."""

    def __init__(self, base: Path | str = _DEFAULT_BASE) -> None:
        self._packages: list[Path] = []
        self._max_range: list[int] = []
        self._last_raw: list[int] = []
        self._accumulated: float = 0.0
        self.available: bool = False
        self._discover(Path(base))

    def _discover(self, base: Path) -> None:
        if not base.exists():
            return
        for entry in sorted(base.iterdir()):
            if not _PACKAGE_RE.match(entry.name):
                continue
            energy = entry / "energy_uj"
            try:
                raw = int(energy.read_text().strip())
            except (OSError, ValueError):
                continue  # unreadable (perms) or malformed → skip this package
            try:
                rng = int((entry / "max_energy_range_uj").read_text().strip())
            except (OSError, ValueError):
                rng = 0
            self._packages.append(energy)
            self._max_range.append(rng)
            self._last_raw.append(raw)
        self.available = len(self._packages) > 0

    def read(self) -> float | None:
        """Total microjoules consumed since construction (monotonic), or None.

        Returns ``None`` only if the reader is unavailable; transient per-package
        read errors hold that package's contribution flat for the tick rather than
        failing the whole sample.
        """
        if not self.available:
            return None
        for i, path in enumerate(self._packages):
            try:
                cur = int(path.read_text().strip())
            except (OSError, ValueError):
                continue
            delta = cur - self._last_raw[i]
            if delta < 0:  # counter wrapped
                delta += self._max_range[i] if self._max_range[i] > 0 else -delta
            self._accumulated += delta
            self._last_raw[i] = cur
        return self._accumulated


def make_reader(base: Path | str = _DEFAULT_BASE) -> RaplReader | None:
    """Construct a reader, returning None when RAPL is unavailable/unreadable."""
    reader = RaplReader(base)
    return reader if reader.available else None
