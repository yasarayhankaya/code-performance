"""IO measures for the measured run (opt-in third resource class).

Work is conventionally classified CPU-, memory-, or IO-bound, and the USE method
we follow asks for utilization and saturation for
*every* resource. ET/MP/MI cover the first two classes; without IO an IO-bound
workload reports a low ``ET_cpu``, a low ``parallelism``, and nothing about what
it was waiting on. This module closes that gap.

Design constraints, in order:

1. **Measures, not a verdict**. We report volume, rate and intensity;
   pairing a low ``parallelism`` with a high ``bytes_per_cpu_s`` to conclude
   "IO-bound" is the agent's call, not ours.
2. **Opt-in**. Four more always-on keys would be paid by every caller
   on every call, and sampling them costs a third ``/proc`` read per process per
   tick. The unclamped ``parallelism`` measure is the cue to ask for IO.
3. **Provenance over guessing**. ``scope`` says whether the bytes are
   syscall-level or block-device level, because the two are not interchangeable;
   when IO cannot be read we say so instead of reporting zero.

**What this does not measure:** time *blocked* on IO. Volume and rate are
utilization signals; the saturation signal (queueing/wait) needs delay accounting
(``/proc/<pid>/schedstat``, taskstats), which is a separate, more invasive probe —
A run can move few bytes and still be IO-latency-bound.
"""

from __future__ import annotations

from dataclasses import dataclass

from .analyzer import Metrics
from .types import Sample


@dataclass(frozen=True)
class IoMeasures:
    """Per-run IO volume, rate and intensity — or an explicit "unavailable".

    ``scope`` is ``syscall`` when the counters are the bytes the code asked for
    (Linux ``read_chars``/``write_chars``, independent of page-cache warmth, so
    comparable across runs) and ``device`` when they are bytes that reached the
    block layer (cache-state dependent — treat cross-run deltas with care).

    ``ops`` is the read+write operation count: on Linux these are read/write
    *syscalls*, which is the closest cheap analogue of the IOPS figure IO-bound
    services are provisioned against.

    ``bytes_per_cpu_s`` is the intensity measure: bytes moved per CPU-second, the
    roofline-flavored ratio that pairs with ``parallelism``. It is ``None`` when
    ``ET_cpu`` is 0 (nothing to divide by) rather than an invented number.
    """

    read_bytes: int = 0
    write_bytes: int = 0
    ops: int = 0
    bytes_per_s: float = 0.0
    ops_per_s: float = 0.0
    bytes_per_cpu_s: float | None = None
    scope: str = "syscall"  # syscall | device
    available: bool = True
    reason: str | None = None  # why unavailable, when it is

    @property
    def total_bytes(self) -> int:
        return self.read_bytes + self.write_bytes

    def as_dict(self) -> dict:
        if not self.available:
            # Two keys, so an agent that asked for IO learns it will never arrive
            # (and does not spend another call re-asking).
            return {"available": False, "reason": self.reason}
        # Rates are rounded on the way out: a full-precision float can
        # spend a dozen tokens on digits no reader acts on. The dataclass keeps the
        # exact values for anything computing on them.
        return {
            "read_bytes": self.read_bytes,
            "write_bytes": self.write_bytes,
            "ops": self.ops,
            "bytes_per_s": round(self.bytes_per_s, 1),
            "ops_per_s": round(self.ops_per_s, 2),
            "bytes_per_cpu_s": (
                None if self.bytes_per_cpu_s is None else round(self.bytes_per_cpu_s, 1)
            ),
            "scope": self.scope,
        }


def unavailable(reason: str) -> IoMeasures:
    """IO was requested but could not be read on this platform/permission set."""
    return IoMeasures(available=False, reason=reason)


def compute_io(
    samples: list[Sample],
    metrics: Metrics,
    scope: str | None,
) -> IoMeasures | None:
    """IO measures for one run, or ``None`` when IO was not sampled.

    Counters are cumulative, so the run's volume is ``last − first`` — the same
    aggregation ``ET_cpu`` uses, and it inherits the same known limitation: counters
    are only seen at tick boundaries and disappear with the process, so IO in the
    final partial period, and the IO of a child that exits between two ticks, is
    lost. Volume is a **lower bound**, and severely so for very short runs (a run
    that writes 8 MiB and exits in 34 ms can report zero) — pair it with the
    ``resolution_limited`` flag the report already carries.
    """
    io_samples = [s for s in samples if s.io_sampled]
    if not io_samples or scope is None:
        return None

    first, last = io_samples[0], io_samples[-1]
    read_bytes = max((last.io_read_bytes or 0) - (first.io_read_bytes or 0), 0)
    write_bytes = max((last.io_write_bytes or 0) - (first.io_write_bytes or 0), 0)
    read_ops = max((last.io_read_ops or 0) - (first.io_read_ops or 0), 0)
    write_ops = max((last.io_write_ops or 0) - (first.io_write_ops or 0), 0)

    total_bytes = read_bytes + write_bytes
    ops = read_ops + write_ops
    wall = metrics.ET_wall_s
    cpu = metrics.ET_cpu_s
    return IoMeasures(
        read_bytes=read_bytes,
        write_bytes=write_bytes,
        ops=ops,
        bytes_per_s=(total_bytes / wall) if wall > 0 else 0.0,
        ops_per_s=(ops / wall) if wall > 0 else 0.0,
        bytes_per_cpu_s=(total_bytes / cpu) if cpu > 0 else None,
        scope=scope,
    )
