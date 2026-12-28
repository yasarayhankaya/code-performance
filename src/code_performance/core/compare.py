"""Paired A/B comparison of two measured sides (the ``compare`` tool).

``measure`` answers "vs. where this label started": every call is scored against a
write-once anchor captured earlier, possibly much earlier. That cannot answer the
question an agent most often has mid-change — *is version B cheaper than version A,
right now, on this machine?* — because the two versions are different directories
or different commands, and a label is bound to one command (field report: the
product pilot's agent compared medians of two labels by hand, without a verdict).

This module is the stateless answer. Both sides run in one sitting, **interleaved**
and with the order alternated each round (A B, B A, A B, ...), so slow drift (thermal,
a background job, page-cache warmth) lands on both sides instead of on whichever ran
second. Nothing is read from or written to the baseline store.

Two pieces of evidence are reported per metric, because they fail differently:

- the relative change of the medians against the same noise floor ``measure`` uses
  (the larger of ``noise_floor`` and the two sides' spreads in quadrature;
  ``reporter.assess_significance``), and
- the **paired** count: in how many interleaved rounds B was lower than A. A real
  difference shows up as B lower (or higher) in every round; a difference made by one
  outlier run does not, whatever the medians say.

``significant`` requires both: the change exceeds the floor *and* the rounds agree with
its direction (``rounds_agree``). Measures, not verdicts: the caller still decides what
a significant change is worth.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .analyzer import (
    Metrics,
    MetricStat,
    aggregate_runs,
    compute_metrics,
    unmeasured_fields,
)
from .reporter import (
    DEGRADED_MEMORY_REASON,
    MEMORY_FIELDS,
    TREE_UNREADABLE_REASON,
    UNREAPED_REASON,
    assess_significance,
    compute_savings,
    too_few_samples,
)
from .types import RunResult

COMPARED_FIELDS = ("ET_wall_s", "ET_cpu_s", "MP_bytes", "MI_byte_seconds")
_SAVINGS_KEY = {
    "ET_wall_s": "savings_ET_wall",
    "ET_cpu_s": "savings_ET_cpu",
    "MP_bytes": "savings_MP",
    "MI_byte_seconds": "savings_MI",
}
# Fewer paired rounds than this cannot show agreement: with two rounds, "both the same
# way" happens by chance half the time.
MIN_ROUNDS_FOR_AGREEMENT = 3


@dataclass
class Side:
    """One side's measured repeats (warmup already removed), in round order."""

    runs: list[RunResult]
    passing_idx: list[int] = field(init=False)
    metrics: Metrics | None = field(init=False, default=None)
    stats: dict[str, MetricStat] = field(init=False, default_factory=dict)
    per_run: dict[int, Metrics] = field(init=False, default_factory=dict)
    cpu_accounting: str = field(init=False, default="sampled")
    untrusted: dict[str, str] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        self.passing_idx = [i for i, r in enumerate(self.runs) if r.passed]
        if not self.passing_idx:
            return
        passing = [self.runs[i] for i in self.passing_idx]
        self.per_run = {i: compute_metrics(self.runs[i]) for i in self.passing_idx}
        self.metrics, self.stats = aggregate_runs(list(self.per_run.values()))
        kernel = all(r.cpu_kernel_s is not None for r in passing)
        self.cpu_accounting = "kernel" if kernel else "sampled"
        # The same casualties `measure` names, applied per side: a metric one side cannot
        # vouch for is withheld from the comparison, never compared.
        blind = next(
            (
                r.process_tree_unavailable_reason
                for r in passing
                if r.process_tree_unavailable_reason
            ),
            None,
        )
        denials = sum(r.process_tree_denials for r in passing)
        if blind or denials:
            reason = TREE_UNREADABLE_REASON if blind else DEGRADED_MEMORY_REASON
            self.untrusted.update({f: reason for f in MEMORY_FIELDS})
            if blind and not kernel:
                self.untrusted["ET_cpu_s"] = TREE_UNREADABLE_REASON
        if any(r.cpu_unattributed_s for r in passing):
            self.untrusted["ET_cpu_s"] = UNREAPED_REASON
        self.untrusted.update(unmeasured_fields(passing))

    @property
    def min_samples(self) -> int:
        """Samples in the most thinly sampled passing run."""
        return min((len(self.runs[i].samples) for i in self.passing_idx), default=0)

    @property
    def resolution_limited(self) -> bool:
        return too_few_samples(self.min_samples)

    @property
    def runs_passed(self) -> int:
        return len(self.passing_idx)

    @property
    def runs_failed(self) -> int:
        return len(self.runs) - len(self.passing_idx)

    def representative(self) -> RunResult:
        """The passing run whose wall time is closest to the median (energy, IO)."""
        assert self.metrics is not None
        idx = min(
            self.passing_idx,
            key=lambda i: abs(self.per_run[i].ET_wall_s - self.metrics.ET_wall_s),
        )
        return self.runs[idx]


def paired_rounds(a: Side, b: Side, fieldname: str) -> dict:
    """Per-round direction of B against A, over rounds where both sides passed.

    Round ``i`` is the i-th measured run of each side; they ran next to each other.
    """
    rounds = [i for i in a.passing_idx if i in b.per_run]
    lower = higher = 0
    for i in rounds:
        va = float(getattr(a.per_run[i], fieldname))
        vb = float(getattr(b.per_run[i], fieldname))
        if vb < va:
            lower += 1
        elif vb > va:
            higher += 1
    return {"rounds": len(rounds), "b_lower": lower, "b_higher": higher}


def rounds_agree(paired: dict, change: float | None) -> bool:
    """The paired rounds point the way the medians do.

    Every round must agree below five rounds; from five on, one dissenting round is
    tolerated (one slow run on either side should not veto ten agreeing ones). Fewer
    than three rounds can never agree.
    """
    n = paired["rounds"]
    if n < MIN_ROUNDS_FOR_AGREEMENT or not change:
        return False
    agreeing = paired["b_lower"] if change < 0 else paired["b_higher"]
    allowed_dissent = 1 if n >= 5 else 0
    return agreeing >= n - allowed_dissent


def compare_sides(a: Side, b: Side, noise_floor: float) -> tuple[dict, dict[str, str]]:
    """Per-metric change of B against A, and the metrics withheld with their reasons.

    ``change`` is ``(B − A) / A`` of the medians: negative means B is cheaper. (The
    sign is the reverse of ``measure``'s ``savings_*``, on purpose: "B vs. A" reads
    naturally as a change, and the key names say so.)
    """
    withheld: dict[str, str] = {}
    for f in COMPARED_FIELDS:
        reason = a.untrusted.get(f) or b.untrusted.get(f)
        if reason:
            withheld[f] = reason
    if a.cpu_accounting != b.cpu_accounting:
        # Kernel and sampled CPU are different quantities, not one quantity
        # measured two ways, so their ratio is not a change.
        withheld.setdefault("ET_cpu_s", "cpu_accounting_differs")
    assert a.metrics is not None and b.metrics is not None
    savings = compute_savings(b.metrics, a.metrics.as_dict())
    spread_a = {f: s.cv for f, s in a.stats.items()}
    sig = assess_significance(
        savings,
        b.stats,
        spread_a,
        noise_floor,
        a.resolution_limited or b.resolution_limited,
    )
    out: dict[str, dict] = {}
    for f in COMPARED_FIELDS:
        if f in withheld:
            continue
        key = _SAVINGS_KEY[f]
        frac = savings[key]
        paired = paired_rounds(a, b, f)
        change = None if frac is None else -frac
        exceeds = bool(sig[key]["significant"])
        out[f] = {
            "a": float(getattr(a.metrics, f)),
            "b": float(getattr(b.metrics, f)),
            "change": change,
            "noise_floor": sig[key]["noise_floor"],
            "exceeds_noise": exceeds,
            **paired,
            "significant": exceeds and rounds_agree(paired, change),
        }
        if "reason" in sig[key]:
            out[f]["reason"] = sig[key]["reason"]
    return out, withheld
