# Metric Definitions

Formal definitions, formulas, and provenance for every metric Code
Performance reports. Citation keys refer to
[`references.bib`](references.bib).

Two tiers:

- **Tier 1 — Directly measured** from hardware/OS counters (ground truth where
  available).
- **Tier 2 — Derived** from models when counters are unavailable, plus
  business-facing translations (cost, carbon, normalized scores). Every Tier 2
  value carries a **confidence tag** (`measured` | `modeled`).


---

## Naming alignment with the literature

We use the **same metrics** as the efficiency benchmarks. Where the papers use
different names for the same concept, this table is the authoritative mapping.
Symbols below are used throughout this document.

| Concept | EffiBench (`huang2024effibench`) | EffiBench-X (`qing2025effibenchx`) | Soap (`huang2024soap`) | **Our name** |
| --- | --- | --- | --- | --- |
| Execution time (absolute) | `ET` | `ET` (as input to ratio) | `ET` | **`ET`** |
| Peak memory (absolute) | `MU` | `MP` (as input to ratio) | `MU` | **`MP`** |
| Memory integral (absolute) | `TMU` | `MI` (as input to ratio) | `TMU` | **`MI`** |
| Execution time vs. baseline | `NET` | `ET %` (clipped ratio) | `NET` | **`savings_ET`** |
| Peak memory vs. baseline | `NMU` | `MP %` (clipped ratio) | `NMU` | **`savings_MP`** |
| Memory integral vs. baseline | `NTMU` | `MI %` (clipped ratio) | `NTMU` | **`savings_MI`** |
| Correctness | — | `Pass@1` | `pass@1` | (gate; tests must pass) |

**Absolute metrics are identical to the papers.** The normalized/relative
metrics keep the same *form* but change the *reference* from a canonical/expert
solution (unavailable in production) to a self-relative baseline — see §9.

The energy/power papers use a different family of metrics: power in **watts**
via the linear model (`ismail2020powermodeling`, `radovanovic2021powermodeling`,
model accuracy reported as **MAPE**) and **PUE** for facility overhead
(`iea4e2022metrics`). These feed §4 and §6 below.

---

## Notation

- `t` — wall-clock time during execution.
- `T_total` — total execution time of the workload (passing its tests).
- `M(t)` — resident memory (RSS) sampled at time `t`.
- `U_cpu(t)` — CPU utilization in `[0, 1]` (normalized across allotted cores).
- `P(t)` — instantaneous power draw (watts).

---

## Tier 1 — Directly measured

### 1. Execution Time (ET)

Wall-time and CPU-time to run the workload to passing tests.

```
ET_wall = T_total
ET_cpu  = ∫ (sum over cores) U_cpu_core(t) dt      [CPU-seconds]
```

- **Provenance:** EffiBench `ET` (`huang2024effibench`), refined in EffiBench-X
  (`qing2025effibenchx`). Soap (`huang2024soap`) profiles this per line.
- **Cost mapping:** vCPU-seconds — the billing unit for AWS Lambda, GCP Cloud
  Run, Fargate, and most batch/compute.
- **Notes:** We report CPU-seconds as the primary cost driver and wall-time for
  user-perceived latency. `ET_wall` is a monotonic clock around the run. `ET_cpu` comes from
  **kernel process accounting** (`os.wait4` `rusage`) where the platform supplies it, and from
  the `psutil` sampled series otherwise; `measurement.cpu_accounting` says which, on every run.
- **Counted by the kernel, not sampled (changed 2026-07-29 — the second `ET_cpu` change that
  day).** Sampling a process tree at a finite rate structurally cannot see a process that is
  born and reaped between two ticks, and a spawn-heavy workload is mostly such processes.
  Measured against independent kernel accounting: a 4.2 s, ~3000-process workload reported
  **16.9% of its true CPU** — with `confidence: "measured"`, `spawn_heavy: false`,
  `resolution_limited: false` and no flag of any kind — and a 20-long-lived-process workload
  reported 63%. `resolution_limited` cannot catch this, because it counts *samples* (270 was
  plenty) and the shortfall is in *processes that never met one*.
  `ET_cpu` is now `ru_utime + ru_stime` from `os.wait4`, which covers the child **and every
  descendant it reaped**, at unbounded depth: the 3000-process case reports **1.03–1.08** of
  truth and the 20-process case 0.99–1.01. `ET_wall` is unaffected, and `MP`, `MI`, the
  energy model and the whole time-resolved series remain **sampled**, because the kernel
  gives a total and not a curve. `parallelism` is the exception in the derived layer: it is
  `ET_cpu / ET_wall`, so it inherits the kernel figure and became materially more accurate
  with it — the six-sequential-children reproduction moved from 0.72 to **0.95**, which is
  the right answer for six single-threaded children run back to back. It propagates one step
  further, but **only above the clamp**: `mem_per_core = MP / max(parallelism, 1)`, so the
  0.72 → 0.95 case divides by 1 either way and does not move at all. `mem_per_core_gb` falls,
  and a borderline `suggested_focus` can move from `memory` toward `cpu`, only where kernel
  accounting pushes occupancy *above* one core — a genuinely parallel forking workload. The
  hint is non-authoritative by design (§8), but a reader comparing hints across the change
  should know the input improved rather than drifted.
  Rationale, the choice of `wait4` over
  `getrusage(RUSAGE_CHILDREN)` (which is process-global, so a concurrent `measure` call billed
  a trivial workload 0.6876 s of its neighbour's CPU against 0.0198 s via `wait4`), and the
  full set of limits are in §12.
- **Provenance is reported on every run.** `measurement.cpu_accounting` is `"kernel"` or
  `"sampled"` — unconditional, unlike almost every other key, because the two are different
  quantities rather than one quantity measured twice, and because the value is part of the
  baseline fingerprint (§9). When it is not `"kernel"`,
  `measurement.cpu_accounting_reason` names why: `platform_unsupported` (no `os.wait4`, i.e.
  Windows), `docker_indirect` (the container's processes are not our descendants),
  `timed_out`, or `child_already_reaped`. On a sampled run with three or more processes the
  summary additionally says in prose that `ET_cpu` is a lower bound — gated on the process
  count so it does not become wallpaper on single-process Docker runs.
- **Kernel accounting covers *reaped* descendants — the one shape where sampling was better.**
  A workload that leaves a background server or worker running when its shell exits has that
  process re-parented away, and `rusage` never attributes its CPU to us: **0.007 s reported
  against 0.41 s burned**. The two sources have mirror-image blind spots, so the gap between
  them detects it — 58× on a leaky workload, never above 1.0 across eight ordinary shapes —
  reported as `measurement.cpu_unattributed_s` (the size of the gap, so adding it to `ET_cpu`
  gives a usable estimate). That run's `ET_cpu` comparison is withheld and it does not anchor.
  It doubles as a **process-leak detector**: a run that leaks a process is also leaving it on
  the developer's machine. The residual escape is the same one the timeout concedes — a process
  that re-parents itself via `setsid` — so `ET_cpu` is a much tighter lower bound, not an exact
  figure.
- **Accounted per PID, exited children included (fixed 2026-07-29) — still how the sampled
  path works.** On hosts without kernel accounting, and for every other quantity built from the
  series, `ET_cpu` is the `last − first` difference of a sampled cumulative counter, and that
  counter sums each observed PID's **last seen** CPU total — including processes that have since
  exited. The sampled series is therefore **monotonic non-decreasing**, which is the invariant
  the difference depends on and a guarantee downstream code (`analyzer.py`, `energy.py`) is
  entitled to assume. It previously summed only the **live** tree, so every child that
  exited between two ticks subtracted its whole history and `ET_cpu` collapsed to whatever
  was still running at the end (measured: 0.086 s of a real 0.46–0.51 s, with the series
  stepping backwards 5 times).
  Two limits survive that fix, and kernel accounting removes only the first, and only for
  `ET_cpu`: a process that **lives entirely between two ticks** is never sampled and
  contributes nothing (under ~10 ms at 100 Hz), so a *sampled* `ET_cpu` — and `MP`, `MI`,
  IO volume and `process_count` on every host — remains a **lower bound**; and **PID reuse**
  inside one run conflates two processes, which can make the total dip. Consumers floor their
  deltas at zero, so both failure modes undercount and neither can report a negative.
- **Two migrations, two detectors, both self-limiting.** Baselines anchored **before** the
  per-PID fix carry no `context` fingerprint — that shipped the same day — so a forking run
  compared against one is flagged with `baseline.anchor_predates_cpu_fix` and a summary caveat
  rather than silently reporting the under-counted anchor as a regression. Baselines anchored
  **between** the two fixes do carry a fingerprint, and `cpu_accounting` is part of it, so a
  mismatch withholds `savings_ET_cpu` alone (`baseline.savings_withheld:
  {"savings_ET_cpu": "cpu_accounting_changed"}`) while `ET_wall`, `MP` and `MI` still compare.
  A fingerprint written before `cpu_accounting` existed is **backfilled** as `"sampled"` before
  comparison, because it was necessarily produced by the sampled path — otherwise the one
  migration the flag exists for is the single case the "unknown keys are not mismatches" rule
  (§9) would miss. `reset_baseline` clears either flag for good.
- **Spawn-heavy workloads (shipped 2026-06-27).** When a workload **spawns many
  short-lived processes** (a per-item CLI loop, per-test process, etc.), `ET_wall`
  is dominated by **repeated fixed per-process startup** (OS fork/exec + language
  runtime init), which can mask a real algorithmic change. We count the **distinct
  PIDs** observed in the process tree during sampling (`measurement.process_count` —
  a lower bound, since 100 Hz sampling can miss sub-10 ms processes) and set
  `measurement.spawn_heavy` / `headline.spawn_heavy` when it reaches
  `SPAWN_HEAVY_MIN_PROCESSES` (default **50**; ordinary test runs spawn far fewer).
  The summary then carries a **neutral note** stating the observed fact and that
  `ET_cpu` / `MI` track the per-invocation work more directly — *not* a directive
  about whether the change worked. This is interpretation/UX, not a correctness fix:
  the metrics already report faithfully (it was the human read of a flat wall time
  that was the trap). Motivated by a trial on a small Go CLI (an 800-process
  `add` workload: significant MI win, flat wall time). Distinct from **warmup
  discards**, which drop whole leading *runs* to shed one-time on-disk build cost
  (§10); this is the inverse concern — *many* short-lived processes inside one run.
  **That note took two fixes on 2026-07-29 to become sound, and only the second one finished
  the job** — and the same goes for the "the metrics already report faithfully" claim above it.
  Until the per-PID fix, the very forking that raises `spawn_heavy` was what destroyed `ET_cpu`
  outright; after it, `ET_cpu`
  was still missing every process that lived and died between two ticks, which on a
  spawn-heavy workload is most of them (16.9% of truth in the reproduction). Only with
  kernel-counted `ET_cpu` does "prefer
  `ET_cpu` over a startup-dominated wall time" describe a number that actually holds the
  work — and then only where `cpu_accounting` is `"kernel"`. Read any report produced before
  that date with `ET_cpu` treated as a severe undercount whenever `spawn_heavy` is set, and any
  report where `cpu_accounting` is `"sampled"` the same way. **The other half of the note has
  not been fixed and cannot be by this route:** `MI` is built from the sampled memory series,
  so on the same workloads it is understated for exactly the same reason — see §2, §3 and
  §12 item 1.

### 2. Peak Memory (MP ≡ MU)

Maximum resident set size observed during execution.

> **Name equivalence:** EffiBench calls this **MU** (Max Memory Usage);
> EffiBench-X calls the identical concept **MP** (Memory Peak). They are the
> same metric — we use `MP` and treat `MU` as a synonym.

```
MP = max_t M(t)
```

- **Provenance:** EffiBench `MU` (`huang2024effibench`); EffiBench-X `MP`
  (`qing2025effibenchx`).
- **Cost mapping:** Determines the smallest instance / pod memory tier or
  serverless memory setting you must provision.
- **Notes:** EffiBench-X samples at ~10 kHz to catch short-lived peaks; the MVP
  starts with a best-effort sampling loop and documents its resolution.
- **A lower bound on every host, always — and there is no kernel figure to fix it.** `MP` and
  `MI` still have the defect that kernel accounting removed from `ET_cpu` (§1): a process that
  lives entirely between two sample ticks contributes no memory to the series at all. Measured:
  eight parallel 40 MB processes exiting quickly report a **267 MB peak against 441 MB** when
  the same processes are held alive — **61% of truth**, previously with nothing in the report to
  say so. The kernel cannot supply the missing part, because `ru_maxrss` is a maximum over
  *reaped children* rather than a curve, and a peak and an integral cannot be recovered from a
  total. The rate of loss is set by `sample_hz` against the workload's process lifetimes: a
  process living 8 ms at 100 Hz is invisible and always will be
  ([§12](#12-known-limitations-ordered-by-how-likely-you-are-to-hit-one) item 3).
- **The extreme case is detected, and the detector is the CPU gap.** A sampler that
  demonstrably missed processes for CPU missed them for memory, so
  `runner._unwitnessed_cpu` compares the kernel total against the sampler's **last absolute
  reading** (not the first-to-last delta `compute_metrics` uses — per-PID counters are
  cumulative from process start, and using the delta would charge every short run for a startup
  it never lost, making `python -c pass` look exactly as blind as a 3000-process storm). The
  rule is **conjunctive** — ratio `< 0.40` **and** unwitnessed `> 0.03 s` — because neither
  axis separates alone: the worst healthy *ratio* is 0.32 for nested shells and 0.42 for
  `git status` (both ~20 ms runs whose first tick lands after some of the work), while the worst
  healthy *amount* is 0.63 s for 60 sequential children whose sampling was 90% fine. Margins
  over 22 healthy and 6 degraded shapes at 20–500 Hz, 5 trials each: **1.60× clear** of the
  worst healthy observation (0.641), **2.40× clear** of the worst genuine case caught (0.167),
  **zero false positives across 21 shapes** including `git status`, `pytest --collect-only` and
  a threads-not-processes workload. When it fires, `measurement.cpu_unwitnessed_s` gives the
  scale and `measurement.degraded_metrics` names `MP_bytes` / `MI_byte_seconds` with reason
  `processes_too_short_to_sample`. It is **not** computed on a run where a read was refused:
  there the sampler is blind for a different and better-named reason, and both denial paths
  already flag the same two metrics (§10).
- **Flagged, not withheld — the opposite call from a permission denial, deliberately.** The
  savings comparison is **kept**. A denial is *environmental*, so it can arrive between runs and
  a ratio may straddle a good measurement and a bad one; this error travels with the
  **command**, so it is present in the anchor and in every comparison equally and largely
  cancels in the ratio. Withholding would delete the memory comparison **permanently** for
  every spawn-heavy suite — precisely the class whose memory most needs optimizing — rather
  than temporarily. Where the cancellation breaks is a change to the process-lifetime
  distribution, which is exactly what optimizing a spawn-heavy loop does, and the flag is what
  tells the reader that. Such a run may also still anchor a baseline, for the same reason. Read
  the absolute GB and GB·s as a floor; the mitigation is a higher `sample_hz`, which is in the
  fingerprint (§9) and therefore self-flags rather than silently moving the numbers.
- **A denied process tree is a different failure, and is withheld.** Where the host refuses to
  enumerate or read the workload's children, `MP` and `MI` are not understated but *about
  something else* (the wrapper shell), and their savings are withheld rather than reported.
- **Live tree only — the deliberate asymmetry with `ET_cpu`.** Each sample sums RSS across
  the processes **alive at that instant**; unlike the cumulative counters (§1, §3b), a dead
  child's last RSS is *not* carried forward. Memory is genuinely returned when a process
  exits, so carrying it would bill the run for reclaimed pages and make `MP` unfalsifiable
  in a spawn loop — every child's peak summed as though simultaneous. Cumulative quantities
  carry forward, instantaneous ones do not; the split is a contract, not an oversight, and the 2026-07-29 change
  to `ET_cpu` left the `MP` median identical (43.7 MB in the A/B) and `MI` within noise.

### 3. Memory Integral (MI ≡ TMU)

Area under the memory-vs-time curve — captures both *how much* memory and *for
how long*.

> **Name equivalence:** EffiBench calls this **TMU** (Total Memory Usage);
> EffiBench-X calls the identical concept **MI** (Memory Integral). They are the
> same metric — we use `MI` and treat `TMU` as a synonym.

```
MI = ∫_0^{T_total} M(t) dt      [byte-seconds → reported as GB-seconds]
```

Computed by numeric integration (trapezoidal rule) over the sampled `M(t)`.

- **Provenance:** EffiBench `TMU` (`huang2024effibench`); EffiBench-X `MI`
  (`qing2025effibenchx`).
- **Cost mapping:** **GB-seconds** — the exact memory billing unit for AWS
  Lambda and GCP Cloud Run. This is the metric most teams overlook, so we treat
  it as a headline number.
- **Integrates the live-tree `M(t)`** from §2, so the same instantaneous-vs-cumulative
  asymmetry applies: a child's memory leaves the curve when the child exits, while its CPU
  and IO totals stay counted.
- **Inherits every caveat in §2**, since it integrates the same series: it is a **lower bound**
  on every host at a rate set by `sample_hz`, the extreme case is flagged via
  `degraded_metrics` / `cpu_unwitnessed_s` (and the comparison deliberately kept), and a denied
  process tree makes it wrong rather than small. `MI` is the metric §1's spawn-heavy note points
  at alongside `ET_cpu`, and unlike `ET_cpu` it has **not** been repaired by kernel accounting —
  an integral cannot come from a total.

### 3b. IO volume and rate (opt-in — the third resource class)

Work is conventionally classified **CPU-, memory-, or IO-bound**, and the USE
method we follow (§8, `gregg2013usemethod`) asks for per-resource signals for
*every* resource. §§1–3 cover CPU and memory. Without IO, a workload that spends
its wall time waiting on disk or network reports a low `ET_cpu`, a `parallelism`
far below 1, and **nothing about what it was doing instead** — and IO-bound
services are provisioned against **IOPS and bandwidth**, not cores.

Numbered `3b` deliberately: these are *directly measured* counters (Tier 1), added
without renumbering §§4–11, which other documents and the code reference by number.

```
read_bytes      = Σ_tree read  counters, last − first     [cumulative deltas]
write_bytes     = Σ_tree write counters, last − first
ops             = read_ops + write_ops                    [IOPS analogue]
bytes_per_s     = (read_bytes + write_bytes) / ET_wall    [bandwidth to provision]
ops_per_s       = ops / ET_wall
bytes_per_cpu_s = (read_bytes + write_bytes) / ET_cpu     [intensity; null if ET_cpu = 0]
```

**`scope` — which bytes, and why it matters.** On Linux we prefer the
**syscall-level** counters (`read_chars`/`write_chars`, i.e. bytes the code asked
for) over the block-device ones (`read_bytes`/`write_bytes`, bytes that reached the
device). Device counters move with **page-cache warmth**, so a baseline captured on
a cold cache is not comparable to a later run on a warm one — they would report
"savings" that are an artifact of cache state, violating the reproducibility
requirement in §10. Syscall bytes are code-intrinsic. Where only device counters
exist the report says `scope: "device"` so the reader can discount cross-run
deltas. `ops` are read/write **syscalls** on Linux.

**Opt-in, and why.** IO is off by default (`measure(io=True)` turns it on). It costs
a third per-process read per sample tick, and every
always-on field is paid in tokens by every caller on every call. The raw `parallelism`
measure (§8) is the cue: an occupancy well below 1.0 is the signal that asking for
IO will tell you something. When IO is requested but unreadable (macOS has no
per-process counters; Linux `/proc/<pid>/io` needs a matching uid) the block
degrades to `{available: false, reason}` — the same absent-not-zero discipline as
RAPL energy (§4) — so the agent learns not to ask again. Measured cost of asking:
**~152 bytes** of compact JSON for the full block (~40 for the unavailable form);
rates are rounded on the way out, since full-precision floats spend tokens on
digits nobody acts on.

- **Known limitations (stated, not papered over):**
  - **Volume is a lower bound, and short runs undercount badly.** Counters are only
    read at tick boundaries, so what is lost is the IO a process did after its **last
    successful read** — the final partial period, and everything done by a process that
    was never sampled at all. Since 2026-07-29 an exited child no longer takes its whole
    history with it: its last-read totals are carried forward per PID, the same accounting
    (and the same two residual limits, sub-tick processes and PID reuse) as `ET_cpu`. At 100 Hz a
    workload that writes 8 MiB and exits in 34 ms still reports **zero bytes written**
    (observed in CI, 2026-07-29) — it is never sampled. Read IO volume together with
    `resolution_limited` / `sample_count`: for sub-100 ms runs treat it as
    presence-absence evidence at best. Counter drops are floored at 0 rather than
    reported as negative IO. **The block says this about itself when there is evidence for it:**
    the sub-tick detector added for memory (§2) proves the sampler missed whole processes, which
    did their IO unsampled as well, so an available block carries
    `lower_bound_reason: "processes_too_short_to_sample"` on such a run. Deliberately *not*
    `available: false` — these bytes are real and merely incomplete, and marking the block
    unavailable would discard a true reading and tell a caller to stop asking. It is a
    block-local key because `degraded_metrics` is keyed by metric field and `io` is not one.
  - **"Unavailable" means never read, not "not read this tick."** The counters appear in a
    sample once *some* process has been read successfully, and from then on the
    carried-forward totals stand on their own — a tick where every live process refuses to
    be read repeats the previous totals instead of emitting nothing, which used to look
    like IO going backwards. The absent-not-zero discipline is unchanged: nothing read,
    nothing reported.
  - **A blinded process tree makes the counters the wrapper shell's own** — not a small IO
    figure but a wrong one — so the block reports
    `{available: false, reason: "process_tree_unreadable"}` rather than publishing root-only
    volume as a result (§10).
  - **We do not measure time *blocked* on IO.** Volume and rate are *utilization*
    signals; the USE *saturation* signal (queueing / wait time) needs delay
    accounting (`/proc/<pid>/schedstat`, taskstats), which is planned. **A run can move few bytes and still be
    IO-latency-bound** — many small round-trips to a slow dependency. Low
    `parallelism` with low IO volume is therefore consistent with both latency-bound
    IO *and* lock contention or sleeping; these numbers narrow the question, they do
    not close it.
  - **Not in savings or baselines.** IO is reported as a measure of the run, not
    tracked in the baseline snapshot, so there is no `savings_IO` yet.
- **Cost mapping:** provisioned IOPS / throughput tiers (e.g. EBS `gp3`,
  Persistent Disk), and egress volume where the IO is network-bound.
- **No verdict.** As with §8, we surface the numbers; pairing a low `parallelism`
  with a high `bytes_per_cpu_s` to conclude "IO-bound" is the **agent's** call.

---

## Tier 2 — Derived

### 4. Energy and Power

Preferred path is **measurement**; fall back to a **model** when counters are
absent. The confidence tag records which path was used.

**4a. Measured energy** (confidence: `measured`) — **shipped 2026-06-27 (RAPL).**

- Linux Intel/AMD: RAPL via `/sys/class/powercap/intel-rapl:N`. The cumulative
  `energy_uj` counter is sampled **per tick alongside CPU/memory** (top-level
  package zones only; sub-zones skipped to avoid double counting), and per-interval
  deltas become a **measured power series** — the same peak/avg/integral shape as the
  modeled path, but real. Counter **wraparound** (at `max_energy_range_uj`) is added
  back, so the accumulated value is monotonic from run start. A fresh reader per run
  means deltas are run-scoped.
- **Scope + attribution.** RAPL is **package-wide** (`scope: "package"`), so the
  measured energy/power is the whole socket. We attribute it to the workload by its
  **CPU-time share** `cpu_share = ET_cpu / (effective_cpus · ET_wall)` (clamped
  `[0,1]`), reported as `energy_dynamic_kwh`. `peak_power_w`/`avg_power_w` and
  `energy_kwh` are the measured package totals; `idle_power_w` is the lowest observed
  interval power (a measured idle proxy).
- **Graceful fallback.** Since the 2020 "platypus" mitigation `energy_uj` is often
  root-only; if it can't be read (non-Linux, no perms, no powercap) we silently fall
  back to the modeled path (§4b). `environment.energy_source` is the *capability*
  (`rapl` when present, else `modeled`); the `energy` block's `confidence` records
  what was actually used for that run.
- macOS `powermetrics` sampling needs root and is not wired (stays modeled there).

**4b. Modeled energy** (confidence: `modeled`)

Utilization-based linear power model (the **Fan et al. 2007** model,
`dayarathna2016survey` Eq. 22):

```
P(t) = P_idle + (P_max − P_idle) · U_cpu(t)
E    = ∫_0^{T_total} P(t) dt          [joules → reported as kWh]
```

- **Provenance (three converging sources):** the standard utilization-based
  linear model from the power-modeling survey (`ismail2020powermodeling`);
  identified as the canonical server model in the data-center energy survey
  (`dayarathna2016survey`, which classifies server models as
  *additive / utilization-based / queuing* and centers Fan et al.); and validated
  at hyperscale (piecewise-linear in CPU, <5% MAPE) by Google
  (`radovanovic2021powermodeling`). Fan's original Google measurement reports
  **<5% error** for this linear form.
- **Why `P_idle` is non-zero and matters:** an idle server still draws
  **~30–70% of peak power** (`iea4e2022metrics`); a naïve "energy ∝ utilization"
  model would be badly wrong, so the idle term is load-bearing, not cosmetic.
- **Optional upgrade path (deferred):** Fan's empirical non-linear variant
  (`dayarathna2016survey` Eq. 23) `P = P_idle + (P_max − P_idle)·(2U − U^r)` with
  fitted `r ≈ 1.4` reaches **<1% error** but requires calibrating `r`; and
  multi-resource forms `P = f(U_cpu, U_mem, U_disk, U_net)` exist. Not implemented yet.
- `P_idle` / `P_max` come from: RAPL-derived calibration → cloud instance-type
  TDP lookup → conservative default table. The source is recorded per run.

**4c. Power vs. energy — two different cost questions (shipped 2026-06-27).**
We report **both**, because they answer different questions and mirror the
peak-vs-integral split we already use for memory (MP vs MI):

| Quantity | Definition | What it answers | Memory analogue |
| --- | --- | --- | --- |
| **Power** (W) | instantaneous draw `P(t)`; we report **peak** and **avg** | how much you must **provision** capacity to *be able to pull* (grid feed / PSU / instance size) — sized by the **peak** | **MP** (peak memory you must allocate) |
| **Energy** (kWh) | `∫ P(t) dt` | what the grid **bills** for *consumption* | **MI** (GB·seconds consumed) |

- **Peak power = `P_idle + (P_max − P_idle)·max_t U(t)`** is the provisioning number.
- **Energy = `∫ P(t) dt`** over the run; we also split out the **dynamic** part
  `∫ (P_max − P_idle)·U(t) dt` (attributable to the workload, since we sample the
  *workload's* process-tree CPU) from the idle baseline the machine draws anyway.
- **Implementation (modeled path).** `U(t)` comes from the cumulative CPU-seconds
  delta per sampling interval divided by **`effective_cpus`** (clamped to `[0,1]`);
  energy integrates per-interval. `P_idle`/`P_max` resolve **caller arg → env var
  (`CODE_PERFORMANCE_P_{IDLE,MAX}_W`) → default per-physical-core estimate**, with the
  `source` and `confidence: modeled` recorded every run.
- **Environment probe.** Supplies CPU counts + `env_type`
  (`laptop|host|vm|container|kubernetes`) and now reads the **cgroup v2 CPU limit**
  (`/sys/fs/cgroup/cpu.max`, `quota/period` → cores). `effective_cpus = min(cpu_limit,
  logical_cpus)` when a limit is set, else `logical_cpus`. This is the correct
  utilization denominator on **constrained containers/VMs/k8s pods** — a workload
  pinned to 1 of 12 host cores reads as near-100% busy on its allocation, not ~8% of
  the host. `measured_energy_available` still flags whether a hardware counter exists.
- **Scope:** energy/power are reported as **absolute per-run Tier-2 proxies** (the
  bridge to carbon, §6). The actionable, *measured* savings remain the Tier-1
  metrics (ET/MP/MI); energy savings vs. baseline stay a documented follow-up, not part of the baseline comparison yet.
- **`energy.scope` corrected in the code, 2026-07-29 — this document was already right.** The
  modeled path reported `scope: "workload"`, which was simply the wrong value: `energy_kwh` is
  `∫ (P_idle + span·U) dt`, i.e. **the machine's whole draw**, exactly as the table above says.
  It now reports `machine` (`package` for RAPL, unchanged). Both paths were mislabeled and the
  modeled one worse, because the idle term is the larger part: on a real run here the workload's
  own share was **11.0%** of the printed headline, and a RAPL package total attributed at a 10%
  CPU share is off by 10×. The summary line went from
  `Energy≈0.00408 Wh (peak power≈52 W to provision, avg≈51 W; modeled)` to
  `Energy≈0.00408 Wh whole-machine over the run, of which ≈0.000449 Wh (11%) is the workload's
  own draw (…)`. `energy_dynamic_kwh` is the only figure in the block that is about the code
  under test, and it always was; what changed is that the label and the prose now agree with
  it. This was a case of the code disagreeing with the documentation rather than the reverse.
- **The block reports itself unavailable rather than describing the wrapper shell.** Modeled
  energy is integrated from the run's utilization series, so where the host refused to let the
  sampler read the workload's children (§10) there is no honest number: `energy` becomes
  `{available: false, reason: "process_tree_unreadable"}` — the same two-key shape `io` already
  used — and the summary makes the same call instead of publishing a wrapper-only wattage
  beside a block that says unavailable. A consumer that skips the `available` check now gets a
  `KeyError` rather than a plausible fiction.
- **It is a model, not a measurement, without RAPL**, and no labeling improves that. The
  residual error is the Fan et al. model's own accuracy (§12 item 6).

### 5. Estimated Cost (confidence inherits from inputs)

A pluggable price model over Tier 1 + energy:

```
cost = ET_cpu · price_vcpu_second
     + MI     · price_gb_second
     + E_kWh  · price_per_kWh
```

- Each price term is configurable and optional, so a user can model serverless
  (vCPU-s + GB-s), provisioned (instance-hours), or energy-only billing.
- **Provenance:** Cost/carbon-aware framing follows
  `radovanovic2021powermodeling`.
- **Scope note (cost layer deferred — 2026-06-27):** The core product requires
  **no user-supplied deployment profile** and **does not emit dollars yet**.
  Billing models differ too much to hardcode: *elastic/serverless-per-use* buyers
  save **$**, while *reserved/committed-capacity* buyers (e.g. Databricks
  serverless reserved) instead gain **throughput headroom** (run more workloads on
  the same capacity). The billing-agnostic deliverable is the **bottleneck
  resource's % reduction** (§8); converting it to $ *or* workloads-gained is an
  **optional, pluggable, deferred** interpretation layer. The % itself is
  profile-free (target utilization cancels in the ratio).

### 6. Carbon (CO₂e)

```
CO2e = E_kWh · PUE · grid_carbon_intensity
```

- **PUE** (Power Usage Effectiveness) accounts for facility overhead
  (cooling, distribution); central metric of the IEA-4E EDNA study
  (`iea4e2022metrics`). Configurable; defaults documented.
- `grid_carbon_intensity` (gCO₂e/kWh) is region-configurable.

### 7. Empirical Complexity / Scaling (optional, code-intrinsic)

Algorithmic complexity (time and space Big-O) is the **root cause** of the
largest efficiency gaps. At scale, an O(n²) vs. O(n log n) difference dominates
any constant-factor tuning, and it predicts how cost grows as load grows. Soap's
case studies attribute its biggest reductions to **complexity-class changes**
(e.g. O(n) membership-in-loop → O(1); unidirectional → bidirectional BFS),
not micro-optimizations.

**Method — empirical, not static.** We do **not** try to statically prove Big-O
(undecidable in general, unreliable in practice). We *estimate* it by running the
code across a geometric sweep of input sizes and fitting growth classes:

```
for n in {n0, 2·n0, 4·n0, ...}:                 # geometric input-size sweep
    measure y(n)   for y in {ET_cpu, MP, MI}
fit y(n) to {O(1), O(log n), O(n), O(n log n), O(n²), O(n³), O(2ⁿ)}
report best-fit class + coefficient + fit quality (R²) + confidence + n-range
```

- **Time complexity** from `ET_cpu(n)`; **space complexity** from `MP(n)`
  (and `MI(n)`).
- Example output: `time ≈ O(n²) (R²=0.98, high)`, `space ≈ O(n)`.

**Requirements & honesty:**

- Needs **size-parametrized inputs**. Many unit tests use fixed inputs, so this
  is **opt-in / best-effort**: enabled when the harness exposes a size parameter
  or the caller supplies a scalable driver. When unavailable we **skip it and say
  so** — never fabricate a class.
- It is an **estimate over the measured range**, not a proof. We report fit
  quality, the `n`-range covered, and require a minimum number of points and a
  minimum `n` to damp small-`n` noise and constant-factor artifacts.
- **Not part of the standard per-test-cycle pass.** A size sweep is N extra
  executions, which would violate the "run only during the existing test loop"
  constraint if applied on every run. Complexity is a **separate, opt-in
  mode** — invoked explicitly (e.g. on a release branch, in a CI nightly, or
  on user request), not implicitly on every test cycle. The single-run metrics
  (§§1–6, §8) remain the test-loop default.
- Pairs with the bottleneck (§8): the complexity of the **binding** resource is
  the highest-leverage thing to improve.

- **Provenance:** complexity-class change as the dominant savings lever is
  evidenced in the Soap case studies (`huang2024soap`) and the efficiency-
  benchmark literature (`huang2024effibench`, `qing2025effibenchx`). Empirical
  complexity estimation via curve-fitting over input sizes is a standard
  technique.

### 8. Resource-shape measures (code-intrinsic, no profile, no verdict)

> **Reframe implemented (schema 1.9).** The
> literature on bottleneck identification (roofline `williams2009roofline`, top-down
> `yasin2014topdown`, USE `gregg2013usemethod`) is **measures-first**: it surfaces
> per-resource signals and leaves the verdict to the analyst. We adopt the same
> stance. The server **reports the measures** below (`parallelism`, `mem_per_core`,
> per-metric savings, ρ as context) and lets the **agent** decide the binding
> resource (memory-heaviness can be intentional). We no longer assert a
> `memory_bound`/`cpu_bound` verdict; the classification is now an **optional,
> clearly-labeled hint** (`suggested_focus`). An optional PMU/roofline probe (true
> operational intensity / top-down slots) is a possible extension.

Engineers provision capacity against a utilization target on the **binding
resource**: they add VMs/pods until the resource that saturates first sits at the
target with headroom. Reducing a non-binding resource saves nothing; reducing the
binding one shrinks the fleet. Which resource binds depends on the deployment
(packing, instance family, autoscaling policy, serverless vs. reserved), so the
server surfaces the **measures** and lets the agent — which has that context —
decide, rather than baking in a verdict from a single reference ratio.

We compute the resource shape **from the measurements alone**, with no deployment
profile. `ρ` is a **built-in reference instance ratio** (default: memory-per-vCPU
of a balanced cloud instance, e.g. 4 GB/vCPU; configurable) used only as *context*
for the optional hint.

```
parallelism      = ET_cpu / ET_wall            # avg cores the task actually uses
mem_per_core     = MP / max(parallelism, 1)    # task's GB per core
suggested_focus  = "memory" if mem_per_core > ρ·(1+band)   # HINT ONLY, not a verdict
                   "cpu"    if mem_per_core < ρ·(1−band)
                   "balanced" otherwise
```

`parallelism` is reported **raw**, including values **below 1.0**: `0.02` means the
run occupied 2% of one core (IO-bound or mostly idle), which is exactly the
occupancy signal a USE-style reading wants. What it was doing instead is not in
these two measures — request the opt-in IO block (§3b) to find out whether it was
moving data. The `max(·, 1)` floor is a guard on the
`mem_per_core` **divisor only** — without it a run at 1% of a core would be credited
100× its peak RSS per core and look spuriously memory-bound — and it must not reach
the emitted measure. (Multiply by `100/n_cores` for the conventional CPU-utilization
percentage; we report the machine-invariant cores-busy form instead.)

**Where these numbers come from, since 2026-07-29 they are no longer one source.**
`parallelism` inherits whatever `ET_cpu` is: on a host with kernel accounting it is a
**kernel-counted** numerator over a monotonic-clock denominator, which is why the
six-sequential-children reproduction moved from 0.72 to **0.95** without the workload changing
(§1). `mem_per_core` is then the one number in the report with a **sampled numerator over a
kernel-derived denominator** — and because of the `max(·, 1)` floor, the mixing only bites where
kernel accounting pushes occupancy *above* one core: a run whose `parallelism` rose from 0.72 to
0.95 divides by 1 either way and does not move at all. Above the floor it does: `mem_per_core`
falls as `parallelism` rises, so a **borderline `suggested_focus` can shift from `memory` toward
`cpu`** on a forking workload compared against pre-2026-07-29 numbers. Two consequences worth
stating rather than leaving to be discovered:

- The hint's ingredients now have **different failure modes**. `MP` is a lower bound on every
  host (§2) and can be wrapper-only under a denied tree, while `ET_cpu` may be exact — so a
  degraded `MP` degrades `mem_per_core` and `suggested_focus` with it.
- **Nothing in the report says so.** `measurement.degraded_metrics` is keyed by *metric field*,
  and `derived.mem_per_core_gb` and `suggested_focus` are neither metrics nor savings, so they
  are not named there. Read them as inheriting `MP_bytes`' entry: when `MP_bytes` is flagged, the
  hint rests on a flagged number. Same shape of gap as `io` (§3b), which got a block-local key
  instead; the hint is a hint, so it did not.

- **Measures (authoritative):** `parallelism`, `mem_per_core_gb`, and the
  per-metric savings (§9) for `ET_cpu`, `MP`, `MI`. These are surfaced neutrally;
  the agent picks which to act on.
- **`suggested_focus` (hint, non-authoritative):** `"memory"` when the code is
  heavier in memory than the reference balance, `"cpu"` when lighter, `"balanced"`
  within `band` of ρ, `"unknown"` for degenerate runs. Carries a
  `suggested_focus_basis` string stating it is a measure, not a verdict, and
  `suggested_focus_margin` (signed `mem_per_core/ρ − 1`) for direction.

**Report contract:** the headline exposes `resource_measures` (parallelism,
mem/core, ρ), the full per-metric `savings` + `savings_significance`, and the
`suggested_focus` hint. No metric is promoted to a single "primary"; the agent
decides the binding resource and which savings to optimize.

**Load-dependence caveat.** These measures — and the `suggested_focus` hint — are
**point-in-time at the tested load**. The binding resource is a property of *code ×
load*, not code alone: a workload can be CPU-bound at low load and **flip to
memory-bound** as concurrency / working-set grows (queuing, cache pressure, GC),
sometimes ending with **low CPU utilization while memory saturates**. A single run is
therefore a point sample; to find the **load at which the binding resource crosses
over**, use the size-sweep / scaling mode (§7). This is a further reason the server
reports measures and lets the agent decide, rather than fixing a label from one run.

- **Provenance:** the utilization-target provisioning model is the rightsizing use
  case formalized by Google (`radovanovic2021powermodeling`) and reflected in the
  data-centre efficiency metrics literature (`iea4e2022metrics`); the measures-first
  framing follows roofline/top-down/USE (`williams2009roofline`, `yasin2014topdown`,
  `gregg2013usemethod`).

### 9. Normalized / Savings Scores

Because production has **no canonical solution** (unlike the benchmarks), the
reference is **the code itself at baseline** — its metrics the first time we see
it (the *baseline snapshot*, "what it was"). Every later version is scored as
improvement from that fixed anchor.

```
savings_X = (X_baseline − X_current) / X_baseline      for X in {ET, MP, MI, E, cost}
```

where `X_baseline` is the baseline snapshot. Reported as a percentage reduction
(positive = improvement). This **cumulative improvement from baseline** is the
headline of the user-facing report. A secondary **previous-iteration delta**
(current vs. the immediately prior version) shows whether the latest change
helped, hurt, or stalled.

**The correctness gate comes first** (EffiBench-X §4). Numbers from a run that failed its own tests describe the
failure, not the workload — a compile error exits in milliseconds having allocated
nothing, which would look like a spectacular saving. So:

- **One failed repeat fails the call.** `passed` is false, `exit_code` and the output tails are the
  first failed run's, and savings and convergence are withheld
  (`not_comparable_reason: "some_runs_failed"`): code that fails some of the time is not a safe
  improvement. Warmup runs don't count.
- **Failed repeats are excluded** from the median and the spread; the aggregate
  covers the passing runs only (`metrics_spread[*].n`), and
  `measurement.runs_passed` / `runs_failed` appear when any run failed. These figures are there
  to help find the cause.
- **A baseline is anchored only when every measured repeat passed.** The anchor is
  written once and never overwritten, so it earns the strictest bar; otherwise the
  label stays unanchored with `baseline.not_captured_reason: "run_failed"` and the
  first fully-passing call anchors it.
- **An anchor may hold fewer than four metrics** (2026-07-29). Where the host could not measure
  the sampled series — a sandbox that refuses process-tree enumeration as policy — the snapshot
  holds `ET_cpu` and `ET_wall`, omits `MP`/`MI`, and names them in
  `baseline.anchor_omitted_metrics`; their savings are then `null` for the life of the label,
  because there is no reference, and `reset_baseline` from a host that can read the tree is the
  only way to a complete anchor (§10).
- **After any failure** the run does not advance `iterations`, and the last-good history
  record is left intact, so the next real run still compares against the last call in which
  every run passed.
- **What was never read is left out, not filled in.** If any repeat ended before it could be
  sampled, memory has no reading. Neither has CPU, unless the kernel counted it: sampled CPU is a
  difference, so it takes two samples. Such fields are missing from `metrics`, `per_unit` and the
  savings, and named with the reason `no_samples`. `derived` and energy, which rest on them, are
  unknown and unavailable. A run without a CPU reading does not advance `iterations` or replace
  the history record.
- **Warmup runs are discarded before any of this**, so a managed runtime's cold first
  runs never reach the metrics, the baseline, or the spread.

**Savings also require the same measurement context**. A snapshot records **how it was
produced** — `command`, `language`, `env` (the caller's overlay from `measure(env=...)`, not
the resolved environment; names in the clear, values stored as `sha256:` digests — the
overlay is where credentials go, and equality is all a fingerprint needs), `isolation`,
`pinned_cpus`, `cpuset` (*which* cores, not
just how many: on a hybrid CPU two performance cores and two efficiency cores are both "2"),
`image`, `image_digest` (what the mutable tag *resolved to*; omitted when unresolvable, so an
unknown digest never reads as drift), `sample_hz`, `warmup_runs`, `platform`, `machine`,
`cpu_count`, `cpu_accounting` (§1) — and every later run
is compared against that fingerprint. The context additionally carries `artifact` (the
resolved executable's path/size/sha256), which is a **record, not a compared condition**: in
a compiled optimization loop the binary changes on every honest iteration, so its drift is
disclosed as `baseline.artifact_changed` instead of invalidating the comparison — and its
*absence* despite a claimed code change is what catches a stale binary measuring a no-op. The fingerprint only admits keys that change what gets
measured, so **any** drift withholds savings and convergence outright
(`baseline.not_comparable_reason: "command_changed"` when the command itself moved — anchoring
on `pytest tests/unit` and then measuring `pytest tests/` would report a smaller test selection
as an improvement — and `"context_changed"` otherwise, e.g. a warmup change moving one-time
build cost out of the measured window used to read as a 14% CPU improvement), with
`baseline.context_changed` naming the differing keys. Two keys are excepted because their
damage is confined to named metrics and they withhold per metric via
`baseline.savings_withheld` instead: `cpu_accounting` drops only `savings_ET_cpu`
(`cpu_accounting_changed`, §1), `sample_hz` only `savings_MP`/`savings_MI`
(`sample_rate_changed` — MP/MI are read off the sampled series, while kernel-counted times
never see the sampler). The `sample_hz` carve-out is itself conditional on the counting:
where `cpu_accounting` is `"sampled"` (docker mode, hosts without `wait4`), ET_cpu is read
off the same rate-sensitive series and its comparison is withheld too — field-reproduced as
a 50% ET_cpu "marginal" from a rate change alone. The **marginal** comparison is judged the same way against the
*previous record's own* fingerprint (`convergence.previous_context_changed` /
`previous_not_compared_reason`). All keys are absent when nothing differs, and a mismatch never
re-anchors the snapshot; keys only one side recorded (older anchors carry no fingerprint) count
as unknown, not changed.

**Side-by-side with the papers' normalized metrics.** The benchmarks express
the same idea as a ratio to a *canonical/expert* solution; we express it as a
ratio to the code's *own baseline snapshot*. Same shape, production-usable
reference:

| Paper metric | Paper formula (reference = canonical solution) | Our equivalent (reference = self-relative baseline) |
| --- | --- | --- |
| `NET` (EffiBench) / `ET %` (EffiBench-X) | \( \frac{T_{code}}{T_{canonical}} \) / \( \text{clip}(\frac{T_H}{T_L},0,1) \) | `savings_ET = (ET_base − ET_cur) / ET_base` |
| `NMU` (EffiBench) / `MP %` (EffiBench-X) | \( \frac{M_{code}}{M_{canonical}} \) / \( \text{clip}(\frac{M_H}{M_L},0,1) \) | `savings_MP = (MP_base − MP_cur) / MP_base` |
| `NTMU` (EffiBench) / `MI %` (EffiBench-X) | \( \frac{TMU_{code}}{TMU_{canonical}} \) / \( \text{clip}(\frac{A_H}{A_L},0,1) \) | `savings_MI = (MI_base − MI_cur) / MI_base` |

> The only divergence from the literature is the **denominator**: a
> canonical/expert solution exists in a benchmark dataset but not in production. If an absolute reference
> solution is ever available (e.g. a known-good library implementation), the
> paper formulas can be computed verbatim as an optional add-on.

### 10. Measurement Robustness (variance, resolution, significance)

A saving is only meaningful if it exceeds the measurement noise. Three signals
make every report self-describing about its own reliability (added 2026-06-22
after the first trial observed ~13% run-to-run variance and a too-coarse
sampler on sub-0.1 s workloads):

**Repeat runs → spread.** `measure(repeat=N)` runs the command N times. **N
defaults to 5**, matching EffiBench's published methodology (`huang2024effibench`
Table 18 reports **mean ± stdev over 5 executions**). On their *dedicated* server
the stdev is ≈ 0; we repeat precisely to recover that stability on **noisy/shared
hardware**, where a single run is untrustworthy. Set `repeat=1` to opt out (faster,
but no spread or significance). Each metric carries a spread block:

```
cv_X = stdev(X over runs) / median(X over runs)     # coefficient of variation
```

reported as `metrics_spread[X] = {median, min, max, mean, stdev, cv, n}`, and the
human summary shows the bottleneck metric as `mean ± stdev (cv%)` over N runs.

**Median vs. mean (deliberate).** We report EffiBench's `mean`/`stdev` in the
spread block, but the **representative value used for the savings comparison is
the median** (`measurement.central_estimate = "median"`). On noisy hardware a lone
noisy-neighbour spike skews a mean; the median resists it. Both are exposed, so a
consumer wanting strict EffiBench parity can read `metrics_spread[X].mean`.

**Cost of the default.** `repeat=5` means a `measure` call runs the test command
5×. That is the price of trustworthy numbers; for very long suites, lower `repeat`.

**Warmup discards (managed runtimes).** Language adapters
declare `warmup_runs`; `measure` runs `warmup_runs + repeat` times and **discards
the leading warmup runs** before aggregating, so one-time cold-start costs don't
pollute steady-state numbers. What a warmup actually removes is the work that
persists *outside* the process: compiled artifacts (Go build cache, Maven
`target/`, cargo `target/`), resolved and downloaded dependencies, and filesystem
page-cache warmth. It does **not** carry JIT or class-loading state forward —
every measured run is a fresh process, which re-JITs and re-loads from cold. Only
the on-disk caches survive between runs. Defaults: Python 0, Go 1, Node 1, JVM 2
(the heaviest dependency-resolution and build step). Reuses the same repeat
machinery; `measure(warmup=...)` overrides. Reported as `measurement.warmup_runs`
and `measurement.language`.

**Significance / noise floor.** A saving is flagged significant only if it
exceeds the combined relative spread of the baseline and current runs:

```
floor_X        = max(noise_floor, sqrt(cv_X_baseline² + cv_X_current²))
significant_X  = |savings_X| > floor_X
```

`noise_floor` defaults to 0.05 (5%) and is the minimum change treated as real
when no measured spread is available (single run). The baseline's cv is stored
with its snapshot so later comparisons account for both sides' jitter.
`savings_significance[X] = {significant, noise_floor}`; `significant` is `null`
when the saving itself is unknown (no baseline yet).

**Resolution floor.** Sampling defaults to ~100 Hz. Workloads that yield fewer
than `MIN_RELIABLE_SAMPLES` (10) snapshots have unreliable MP/MI (too few points
to integrate or to catch a transient peak). Such runs set
`measurement.resolution_limited = true` and `measurement.min_sample_count`, and
the human summary says so. This is a transparency flag, not an error — short test
suites simply can't be memory-profiled at this rate (true high-resolution
profiling needs the sandboxed runner). The comparisons do act on
it: where the current run or its reference had too few samples, an MP or MI saving is never
`significant` and carries `reason: "too_few_samples"`, and `convergence.per_metric` leaves
it out. `compare` applies the same rule and reports `resolution_limited` per side.

**Variance reduction at the source — isolation (shipped 2026-06-27).** The signals
above *measure around* jitter; the optional isolation runner (`core/sandbox.py`) *reduces* it, so smaller deltas clear the floor. `measure(isolation=...)`
is a graceful capability ladder:

- `cpuset` (Linux) — pins the workload's process tree to fixed **logical CPUs** via
  `sched_setaffinity`, cutting core-migration / noisy-neighbor variance. No
  container, no dependency, no trace. (Logical, not physical: on an SMT host two of the
  pinned ids can share one core, so the count is an upper bound on parallelism rather than
  a count of independent execution units.)
- `docker` (Linux host + `image`) — runs the command in a `--cpuset-cpus` container
  (EffiBench-X style) and samples its host-side PID; best isolation (filesystem +
  runtime). Refuses + falls back off-Linux, where container PIDs aren't host-visible.
- `none` (default) — the plain measured subprocess; keeps a baseline series
  comparable. `auto` uses `cpuset` when available (never silently containerizes).

The mode actually used (vs. requested) is reported in `measurement.isolation`
(`{isolation, requested, cpuset, image, fallback_reason}`). Keep it consistent across
a baseline series, since isolation shifts the absolute numbers.

**Bounded runs: the timeout is a real deadline and the output is capped (fixed
2026-07-29).** A measurement tool that leaks processes or memory is worse than no
measurement, and both were possible:

- **`timeout_s` now kills the whole process tree.** The workload starts in its own session
  (`start_new_session=True`), so it heads its own process group, and a timeout `SIGKILL`s
  that group — pipeline members, background jobs and test workers included. Previously only
  the shell PID was signalled, so the survivors kept burning the CPUs we had just measured
  and kept the capture pipes open: a 0.3 s timeout took **3.032 s** to return, and now takes
  **0.321 s**. It is a single `SIGKILL` with no `SIGTERM` grace ladder, because a grace
  period reintroduces exactly the fuzziness the deadline exists to remove.
- **The limit of that guarantee:** it covers the child's process group. A workload that
  calls `setsid` itself leaves the group and escapes the kill.
- **A timed-out run is labelled.** `[timeout: killed after Ns]` is appended to the captured
  stderr, because exit `-9` on its own cannot distinguish our kill from a workload that was
  `SIGKILL`ed for its own reasons; whatever output was captured before the kill is returned.
- **`isolation=docker` carries a second, separate deadline.** Waiting for the container's
  host-side PID is bounded at 15 s independently of `timeout_s`, so a docker run's worst
  case is 15 s + `timeout_s` (the common case is now ~0, since the wait ends as soon as the
  `docker run` CLI exits). A container that outlives the CLI is stopped by id, since `--rm`
  only removes a container the CLI itself waited on.
- **Captured output cannot exhaust the server.** stdout and stderr stream to unnamed temp
  files in the **system temp dir** — never the measured project — and only the last
  **64 KiB** of each is read back, with `stdout_truncated` / `stderr_truncated` set only
  when bytes were actually dropped. Buffering both streams in memory instead cost
  **195.0 MiB** of RSS for a workload that emitted 128 MiB; it now costs **1.9 MiB**.

**Repetition cannot detect systematic bias — this is the limit of everything above (stated
2026-07-29).** Every signal in this section is computed from run-to-run *variation*: the spread
block, `cv`, the combined noise floor, the `significant` flag, and the isolation runner that
narrows all of them. An error that is **the same size on every run** passes all of them, and
passes them looking *better* than an honest measurement, because a constant wrong number has a
lower `cv` than a correct noisy one. Measured, on a host that refused to let us read the
workload's child processes: re-measuring **unchanged code** against a healthy anchor reported
`savings_ET_cpu: 0.9934, significant: true` at **`cv 0.5%`**, where the honest run's `cv` was
2.0%; the mirror case (anchor the denied run, then measure the same code honestly) reported a
**21,103% regression**. The pre-existing `confidence: "unsampled"` guard missed it entirely,
because it fires on *zero* samples and a blinded tree produces plenty.

**Which direction a wrong number reads as** — the same defect produced an *improvement* in one of
those cases and a *regression* in the other, and the rule that tells them apart is worth knowing
before reading any withheld saving. A damaged measurement is almost always **too small**, and a
saving is `(baseline − current) / baseline`, so **whichever side holds the damaged number sets the
sign**: a damaged **anchor** makes every later honest run read as a **regression**, a damaged
**current run** reads as an **improvement**.

The consequence is that credibility here cannot be bought with more runs, only with
**disclosure**. So the report says which numbers describe the workload and which do not:

- **Process-tree visibility.** A host can refuse to *enumerate* the children
  (`children_access_denied` / `children_unreadable`, in which case `process_count` is wrong too)
  or to *read* them once enumerated (`process_access_denied` / `process_unreadable`, in which
  case `process_count` stays correct — so the one number a suspicious reader would check looks
  right). `measurement.process_tree_unavailable_reason` appears only for **total** blindness,
  meaning the only process ever read successfully was the wrapper shell;
  `measurement.process_tree_denials` counts **sample ticks** on which some read was refused,
  not individual refusals, because a tick is the unit of the series a reader reasons about.
  Neither key appears on a healthy run, and "this process has ended" is deliberately not
  counted as a refusal — the root is reaped before the final tick on *every* healthy run, so
  conflating the two would flag every measurement (0 spurious denials in 18 runs across six
  deliberately racy shapes).
- **The damage is per metric, because CPU carries forward and RSS does not.** Kernel-counted
  `ET_wall`/`ET_cpu` do not depend on being able to read the tree at all (§1), and per-PID CPU
  counters mean a child read on any tick still counts. Live-tree RSS has no carry-forward, so
  `MP` and `MI` are understated by a partial denial and describe the wrapper shell under total
  blindness. Only where `ET_cpu` was itself *sampled* does blindness invalidate the whole
  comparison.
- **Two keys, two different statements.** `measurement.degraded_metrics` names metric **fields**
  whose *values* are wrong — the same key space as `metrics` and `metrics_spread`, both of which
  misreport exactly those fields. `baseline.savings_withheld` names the **comparisons** that are
  invalid. They are not the same set: a changed `cpu_accounting` invalidates a comparison while
  this run's value is the *better* one, and sub-tick memory loss (§2) degrades a value while its
  comparison is deliberately kept. Withheld savings are **dropped, not nulled**, because `None`
  already means "the baseline had no such value".
- **`confidence` gains `tree_unsampled`** — ticks were taken, but nothing past the root was ever
  read. It needs its own name because the samples look ordinary; without it a blinded run is
  indistinguishable from a genuinely single-process one. `confidence` describes the **sampled
  series** and says nothing about a kernel-counted `ET_cpu`, which can be perfectly sound on a
  run reported as `tree_unsampled`.
- **A write-once decision is taken per metric, not per run.** An anchor is never overwritten, so a value that is merely *flagged* in a
  report is still poison in a reference: freezing wrapper-only `MP`/`MI` would make every later
  honest run report a permanent memory regression. So the damaged **fields** are omitted and the
  rest are anchored — `baseline.anchor_omitted_metrics` names what is missing and why. The two
  absences then read differently, deliberately: on a **later healthy** run against such an anchor
  `savings_MP`/`savings_MI` are `null` ("the baseline had no such value"), while on a run that is
  **itself** denied they are dropped and listed in `savings_withheld`, because there the current
  value is wrong as well as unreferenced. One trust floor now governs all three write-once decisions — the anchor, the
  run-history record and the `iterations` counter — so a host that can anchor also gets a
  convergence signal instead of sitting at iteration 1 forever; the anchor keeps its two
  additional conditions from the correctness gate (§9: every repeat passed, and the sampler
  attached at all). Three shapes still refuse outright and
  report `baseline.not_captured_reason`: a **leaked process** (the memory half is sound while
  `ET_cpu` is off by a factor, which invites exactly the comparison it cannot support), a
  **denied tree with no kernel accounting** (Docker, Windows — only `ET_wall` would survive, and
  an anchor holding wall-clock time cannot answer the question this tool exists for), and a
  **transient** denial (next bullet). A partial anchor is never completed later; `reset_baseline`
  is the remedy and the summary says so.
- **A partial anchor answers a permanent condition only.** It is admissible where nothing past the
  root was *ever* read (`process_tree_unavailable_reason`), which is what a sandbox policy produces
  on every run forever, and refused where some child *was* read, because that refusal was chance:
  one flaky tick on a label's first run would otherwise deny it memory comparisons for good, while
  refusing leaves the next clean run free to anchor all four. Note this is **stricter than the
  comparison** on the very same run, which keeps the CPU savings and withholds only the memory
  ones — deliberately, because a comparison is recomputed every run and can afford to salvage
  half, while an anchor is frozen and cannot afford to be half-right.
- **It is an environment problem, and the prose says so.** Every other caveat in a report is
  about the code; this one's remedy is to fix a sandbox or permission restriction and re-measure.
  The summary states that explicitly, and states how much of the report it costs — "nothing here
  reflects a change in your code" is only used where `ET_cpu` was sampled too, because it would
  be a lie about a kernel-counted figure, and a lie in the direction that makes a usable
  measurement look worthless.

> Stays advice-free: these are *measurement-quality* signals, not optimization
> advice. They also supply the noise floor that the iterate-to-convergence loop
> (§11) uses as its stop condition.

### 11. Iterate-to-Convergence (marginal savings + stop signal)

§9 reports **cumulative** savings vs. the immutable baseline. To drive a
"optimize until it plateaus" loop we also report the **marginal** change vs. the
**previous run** (the mutable last-run record, stored separately from the
baseline):

```
marginal_X = (X_previous − X_current) / X_previous
```

From the marginal change we report two **neutral, factual** classifications
**per metric** (schema 1.9; ET_cpu, MP, MI), each relative to the §10 noise floor:

```
floor                    = max(noise_floor, sqrt(cv_prev² + cv_current²))   # §10, per metric
diminishing_returns[m]   = NOT (marginal_m > floor)   # plateau OR regression (within/below floor)
regressed_last_step[m]   = marginal_m < −floor        # last change significantly worse
```

The marginal comparison carries the same context binding as the cumulative one (§9):
the previous record stores its own fingerprint, and drift against it withholds the
marginal block — whole for disqualifying keys (`previous_not_compared_reason`), per
metric for `cpu_accounting`/`sample_hz` — while the record is still overwritten, so a
run measured under new conditions starts a series rather than joining one.

A marginal gain made from a previously-regressed position carries
`per_metric[m].includes_recovery: true` (field-measured need: after a regression was
reverted, the next — no-op — edit was credited with +20.8% ET_cpu marginal that was
entirely the climb back). The comparison stands, because the run genuinely improved on
its predecessor; the flag names what the gain contains. It appears only where the
anchor comparison itself is valid, and only on significant positive marginals.

Reporting per metric (rather than for a single server-chosen "primary") is part of
the §8 measures-first reframe: the agent chooses which metric to watch. These are
**descriptive state, not directives.** The server reports, for each metric, whether
the last step moved it beyond the noise; **the agent decides** how many iterations
to spend and whether a plateau/regression means stop, revert, or try a different
approach. An agent that *chooses* to loop until `diminishing_returns`
captures multi-pass gains a single pass leaves on the table (the 2026-06-22
trial saw a second pass cut ~96% of the *remaining* time) — but the loop length is entirely its call.

> Advice-free by construction: we report "improved / no significant change /
> regressed vs. previous (relative to noise)," never "keep going," "stop," or
> *what* to change. `iterations` just counts measures seen for the label.

### 11b. Paired comparison of two versions (`compare`)

§9 and §11 compare a run with *stored* runs of the same label, and a label is bound to
one command (§9's context binding). Neither answers "is version B cheaper than version
A, now?" when A and B are two directories (the original tree and an edited copy) or two
commands. Field-measured need: in a trial on a large Django service, an agent with
`measure` anchored one label per tree and compared their medians by hand, with no noise
floor and no verdict.

`compare(cwd_a, cwd_b, command, [command_b], repeat, warmup, ...)` runs both sides in
one sitting, **interleaved with alternating order** (round 1 A then B, round 2 B then
A, ...), so slow drift and cache warmth fall on both sides. It is **stateless**: no
baseline or history is read or written. Per metric (ET_wall, ET_cpu,
MP, MI) it reports:

```
change          = (median_B − median_A) / median_A        # negative = B cheaper
noise_floor     = max(noise_floor, sqrt(cv_A² + cv_B²))     # §10, per metric
exceeds_noise   = |change| > noise_floor
rounds, b_lower, b_higher                                   # paired, rounds where both passed
significant     = exceeds_noise AND the rounds agree with the sign of change
```

The rounds agree when every round points the medians' way, or all but one from five
rounds on; fewer than three rounds never agree. The paired count guards against what a
median comparison misses: one outlier run can move a median of five but cannot make B
lower in five rounds out of five.

The §10 trust rules apply per side. If any measured run fails, nothing is compared
(`not_comparable_reason: run_failed_a|b|a_b`, with that side's output tail, and the figures of
its passing runs). Metrics a side cannot vouch for (unreadable process tree, leaked
processes, no samples) and ET_cpu when the two sides' CPU accounting differs are listed under
`withheld` with the reason, never compared. Energy (§4) and, with `io`, IO (§3b) are
reported per side from the representative run, without a significance test. When
`command_b` differs from `command`, `workload_differs` is true and the summary says that
part of any change is the change of workload; the same directory and command on both
sides is reported as an A/A noise check.

---

### 11c. A service, request by request (`measure_service`)

The service is started on this machine and sent one request at a time, many times in a row.
The CPU time of its process tree is read before and after each such batch.

- **`cpu_ms`** (per request) = CPU time of a batch / requests in it. Each round sends five short
  batches of every request, in shuffled order, and keeps the middle one; the figure is the median
  over the rounds. Together the five take about 0.25 s of CPU. If a batch uses less than 0.02 s the
  row says `too_small_to_time` and is never significant. That is usual for requests that mostly
  wait. Start-up and the first requests are left out.
- **Occasional work**, such as garbage collection, lands on whichever request is running, and can
  cost more than the request. Taking the middle batch keeps it out of the rows. The total,
  `per_1000_requests`, uses the mean, so it includes that work.
- **`share_of_cpu`** = `weight × cpu_ms`, over the sum for all requests.
- **`per_1000_requests`** = the weighted mean over the given requests, × 1,000. It is a cost for
  *this mix*: if the weights don't match real traffic, neither does the total.
- **`spread`** covers the rounds of one process, so another start can differ by more. To judge a
  change, compare two versions instead of two separate reports.
- **`latency_ms`** is the median with one request at a time, and includes the sender's own time. On
  Linux the sender acknowledges replies at once, so the 40 ms that delayed acknowledgement can add
  for some servers and clients doesn't show.
- **`change`** (two versions) = B / A − 1, so negative is cheaper. Both versions run at once and
  take turns, in alternating order, and both are started afresh for every round. A process can be
  faster or slower than an identical one for its whole life, and rounds inside one process would
  all repeat that. It is `significant` only if it exceeds the larger of
  `noise_floor` and twice the combined spread, there were at least 3 rounds, *and* B was on the same
  side of A in every round. Counters repeat almost exactly, so their floor is 1%.
- **`cheaper`** and **`costlier`** name the requests with a significant change in CPU time, database
  CPU time or a counter. A request with changes in both directions is `costlier`.
- **`vary`**: each send takes the next combination of the given values, in a fixed scattered order,
  and none repeats until all were used. Both versions get the same ones in the same turn, and
  never again in a later round unless they run out. Rounds then differ because their values do, so
  the noise is the spread of the B / A ratios, not of each version.
- **`identical_sends`** = requests sent to one running copy of the service / different ones among
  them. A request that doesn't vary is sent identically every time, so a version that caches its
  answer looks almost free. Only varied requests show what it costs when the answer isn't cached.
- **`response_differs`** names requests whose status or body differs between the versions. The
  service's own port and text matching `ignore` are left out. Varied requests are compared value by
  value, for the first 1,000 values. `status_differs` gives the first value whose status differs, and
  both statuses. A status is compared even when the text can't be; one that changes by itself in
  both versions is not a difference. `response_examples` shows the text around the first difference,
  for up to five requests, when it was seen before measuring began. Requests whose answers vary within one version are listed under
  `response_varies_by_itself` instead, because they can't be compared this way.
- **`database_cpu_ms`** and **counters** are read around the same batches. Below 5 ms per batch the
  database's CPU time is never significant. The figure
  includes everything it did meanwhile, so nothing else should be using it. What the counters
  command adds to its own totals is measured first and subtracted.
- **`load`**: each connection sends its next request when the last one is answered, and connections
  double until throughput stops growing. `peak` is the fewest connections within 5% of the best
  rate. `sender_limited` means the sender was near a full core, so the service may be capable of
  more. The rate is a comparison on this machine, not a capacity figure for another.
- **Not seen:** work in processes the command didn't start, such as a container or a remote
  database. If no CPU time is visible at all, the result is an error (`no_service_cpu`), not a zero.
  On macOS, a child process that starts and ends inside one batch is missed; on Linux it is counted
  once its parent has waited for it.

### 11d. Cost per item (`units`)

`per_unit` on `measure` and `compare` divides CPU time and GB-seconds by the number of items one
run handles. It includes start-up, so use enough items for start-up not to matter. `units` isn't
checked: if an edit changes how many items a run handles, pass the new number.

## Limitations

### 12. Known limitations, ordered by how likely you are to hit one

Cross-cutting, and deliberately not written as a roadmap: each entry states what is wrong, how
big it is, whether anything detects it, and — where we are not fixing it — **why not**. The
governing preference is to **ship a documented limitation rather than an over-fitted detector**:
a flag that cries wolf is read as noise on the runs where it is right, which costs more than the
case it buys. The first group is work we intend to do, ordered by how likely a real user is to
hit it rather than by severity; the second is where the honest answer is a stated limit and the
judgment has not changed.

**Would fix** — open work:

1. **Long runs of *parallel* sub-tick processes escape the memory detector.** 60 batches of 8
   memory-holding processes reports `MP` **339 MB against 442 MB** of truth, scoring **0.533**
   against the 0.40 bound in §2 — so it is not flagged, and it is not
   `resolution_limited` either. Left open deliberately: the worst *healthy* observation is 0.641,
   so catching this shape means a threshold with only ~1.2× of room on either side, which would
   fire on ordinary short parallel bursts. A build system or a parallel test runner could
   plausibly produce this shape, so this is the most likely of these to be met in the field.
2. **Docker and Windows lose the kernel `ET_cpu` figure entirely.** `ET_cpu` reverts to the
   sampled undercount (§1) **and** the sub-tick memory detector cannot run at all — it works by
   comparing the sampled total against the kernel figure those hosts do not have. A third
   consequence, sharpened by the partial-anchor work: on those platforms **total** blindness
   refuses to anchor anything, because `ET_cpu` is sampled too and only `ET_wall` would survive
   (§10).    Narrowed on 2026-07-29: a *partial* denial there no longer claims `ET_cpu` as a
   casualty, because the per-PID counters carry forward and the sampled total survives a tick that
   could not be read. That carry-forward rescues a child read **at least once**, which is what a
   racing per-tick refusal looks like; a child the host refuses *consistently* — a setuid or
   otherwise unreadable process, denied on every tick of its life — is lost from the sampled total
   entirely, and on these platforms nothing names that loss, because the run still reads as a
   partial denial rather than a blinded one. It does not produce a wrong **anchor** (a partial denial
   refuses to anchor at all, §10), only a slightly short comparison. The prose caveat (`cpu_accounting_reason`, plus the gated summary note at
   three or more processes) is the only signal; nothing detects the magnitude. Windows is
   unsupported anyway; Docker isolation is a supported mode, so this one matters.
3. **Sampled `MP` / `MI` are a lower bound on every host, always**, at a rate set by `sample_hz`
   against the workload's process lifetimes. The detector in §2 catches the extreme; a process
   living 8 ms at 100 Hz is invisible and always will be. Inherent to sampling — closing it
   needs cgroup `memory.peak` (Linux-only) or ptrace, and
   even `memory.peak` would fix `MP` only: an *integral* cannot come from a watermark any more
   than from a total. **IO volume (§3b) sits under the same limit** by the same mechanism, and
   now says so itself (`io.lower_bound_reason`). What still inherits the damage without being
   named anywhere is the *derived* layer: `mem_per_core_gb` and `suggested_focus` are computed
   from `MP` and are neither metrics nor savings, so `degraded_metrics` cannot carry them (§8).
4. **A permanently sandboxed host never gets memory savings at all** — new on 2026-07-29, and
   introduced deliberately by the partial-anchor decision (§10). It is the honest answer, since `MP`/`MI`
   genuinely cannot be measured where the process tree cannot be read, but it is a **standing**
   limitation rather than a transient state: the anchor is write-once, so the omission is
   permanent for that label. Sharp edge worth stating on its own, and **verified directly**: a
   label anchored on such a host and later measured on a healthy one reports `savings_MP: null`,
   `significant: null`, carries `anchor_omitted_metrics` and prints the `reset_baseline` sentence —
   so it **keeps** withholding memory savings until that call is made. The trade this bought is in
   §10 and is worth it: that host used to get *no* savings and no convergence signal at all. What
   the policy-versus-chance narrowing changed is *who* reaches this state — no longer anyone whose
   first run caught a flaky tick, only hosts where the withholding is correct.
5. **A single-process workload with a flaky denial gets a partial anchor it did not need** — new,
   narrow, and the project's oldest ambiguity resurfacing. The admissibility test asks whether
   anything past the root was ever read, and a workload with no children has nothing past the root
   *to* read, so it is indistinguishable from a host that hid the children. Its memory was fine.
   `process_count == 1` meaning either "one process" or "we could only see one" is precisely the
   ambiguity this disclosure work started from, and no signal available at that point separates
   them. Costs a comparison, **never a wrong number**, and needs two rare events at once.

**Would not fix** — judgment, not backlog:

6. **`energy` remains a model, not a measurement, without RAPL.** The residual error is the
   Fan et al. model's own accuracy (§4b), which no amount of labeling improves. The honest
   response is the `confidence` tag and the `scope` correction, both of which are in place.
7. **`rusage` misses re-parented processes.** Detected and disclosed via `cpu_unattributed_s`
   while the sampler is healthy (§1); **undetectable when the tree is also denied**, since the
   detector needs the sampled series. That intersection is rare enough to document rather than
   engineer for.
8. **PID reuse within one run conflates two processes' counters.** It needs the PID space to
   wrap inside a single run, so it is documented in `collector.py` and **never reported**.
   Disambiguating would cost a process-start-time read per PID per tick. Consumers floor their
   deltas at zero, so the failure mode is an undercount, never a negative.

**Two entries have left this list, both on 2026-07-29.** The first was the highest-impact one it
ever carried — "a permanently sandboxed host can never anchor, so its correct `ET_cpu` has nothing
to compare against" — closed by partial anchors (§10), with item 4 as the residue. The second was
on the list for less than a day: a *transient* denial producing the same permanent partial anchor,
closed by the policy-versus-chance test, which is the right outcome for a limitation introduced by
a fix rather than inherited. Item 5 is what remains of it.

**What would falsify "nothing else is silently wrong":** a workload whose sampled CPU tracks the
kernel's within 40% while its memory series still misses a material fraction of the tree. That
is item 1 — so the claim is **known** to be false in one named shape, which is the state we are
shipping in rather than a state we believe is clean. Items 4 through 8 are not counter-examples:
each is a limit the report *states*, which is a different thing from a wrong number nobody
mentions.

---

## Reporting contract (draft)

Each measurement run emits a JSON object (`schema_version`) containing per-metric
values with units, the confidence tag, the baseline used (if any), the savings
deltas, and — since schema 1.1 — measurement-robustness fields:

- `measurement`: `language` + `warmup_runs` (schema 1.4), `sample_hz`,
  `sample_count`, `repeat`, `central_estimate` (`"median"`, schema 1.3),
  `min_sample_count`, `resolution_limited`, `noise_floor`, `confidence`,
  `cpu_accounting`, and — **only when a run failed** — `runs_passed` / `runs_failed`
  (§9 correctness gate).
  - `confidence` is `"measured"` | `"tree_unsampled"` | `"unsampled"`. It describes the
    **sampled series** (and therefore `MP`, `MI`, `process_count`, the energy curve and IO),
    not `ET_cpu` — see §10. `"tree_unsampled"` is new on 2026-07-29.
  - `cpu_accounting` is `"kernel"` | `"sampled"` and is the one **unconditional** addition of
    the 2026-07-29 disclosure work: the two are different quantities, and the value is part of
    the baseline fingerprint, where a key absent on one side cannot flag a mismatch (§1, §9).
  - **Conditional, absent unless there is something to say**:
    `cpu_accounting_reason` (only when accounting is not `"kernel"`; `platform_unsupported` |
    `docker_indirect` | `timed_out` | `child_already_reaped`) ·
    `cpu_unattributed_s` (CPU the workload left in an unreaped process, §1) ·
    `cpu_unwitnessed_s` (CPU the kernel counted that the sampler never saw, i.e. the evidence
    that `MP`/`MI` are understated, §2) ·
    `process_tree_unavailable_reason` (total blindness only; `children_access_denied` |
    `children_unreadable` | `process_access_denied` | `process_unreadable`, §10) ·
    `process_tree_denials` (count of **sample ticks** on which a read was refused, §10) ·
    `degraded_metrics`, a map from metric **field** (`ET_cpu_s`, `MP_bytes`,
    `MI_byte_seconds` — the `metrics_spread` key space, which is also `metrics`' canonical-unit
    key space) to a reason from the shared vocabulary below. It names the byte-valued field
    only, so a consumer reading the convenience duplicates `metrics.MP_gb` /
    `metrics.MI_gb_seconds` should treat them as covered by the corresponding `*_bytes` /
    `*_byte_seconds` entry.
- `baseline`: `{is_baseline_snapshot, captured_at, metrics, notes}`, plus
  `not_captured_reason` when this run could have anchored the label and was refused outright
  (`"run_failed"` | `"no_samples"` | `"process_tree_unreadable"` |
  `"memory_not_carried_forward"` | `"processes_left_unreaped"` — §10's per-metric write-once rule).
  Each names the loss that actually triggered the refusal: `process_tree_unreadable` where a
  sampled `ET_cpu` covered the wrapper alone, `memory_not_carried_forward` where a **transient**
  denial cost only memory, `processes_left_unreaped` where the kernel figure is short. The first
  two values are tested **after** `run_failed` and `no_samples`, so the more fundamental problem
  always wins the explanation. Plus `anchor_omitted_metrics` — a map from metric **field** to
  reason, present
  when the anchor deliberately holds fewer than four metrics, which is what distinguishes a
  partial anchor from a truncated or corrupt one. It appears on **every** run compared against
  such an anchor, not only the run that captured it, because that is when a reader is looking for
  the missing savings. The savings themselves are `null` here rather than dropped: `null` means
  "the baseline had no such value", which is exactly the case. Plus —
  **only when this run was produced differently
  from the anchor** (§9) — `context_changed`, the sorted names of the recorded conditions
  that differ (`command`, `language`, `env`, `isolation`, `pinned_cpus`, `cpuset`, `image`,
  `image_digest`, `sample_hz`, `warmup_runs`, `platform`, `machine`, `cpu_count`,
  `cpu_accounting` — never `artifact`, which is a record, not a condition; §9), and — **only when that
  difference makes the comparison meaningless** — `not_comparable_reason` (`"run_failed"` | `"some_runs_failed"` |
  `"process_tree_unreadable"` | `"command_changed"` | `"context_changed"`), which
  says why `savings` is empty; since 2026-07-30 every drift outside the two per-metric keys
  (`cpu_accounting`, `sample_hz`) is such a difference (§9). A fourth conditional key,
  `anchor_predates_cpu_fix: true`, appears when a run with three or more processes is
  compared against an anchor that carries **no** fingerprint: such an anchor was captured
  before the 2026-07-29 per-PID CPU fix (§1) and under-counts `ET_cpu` for forking
  workloads, so an apparent regression may be the reference rather than the code. The
  headline summary carries the same caveat in prose. A fifth, `savings_withheld`, maps a
  **savings** name to the reason its comparison is invalid; those savings are **dropped** from
  `savings` rather than set to `null`, since `null` already means "the baseline had no such
  value".
- **One reason vocabulary** across `degraded_metrics`, `baseline.savings_withheld` and
  `baseline.not_captured_reason`, so an anchor refusal always uses the same word as the
  withholding that caused it: `process_tree_unreadable` (the series covers the wrapper process
  only) · `memory_not_carried_forward` (some ticks denied; live-tree RSS has no carry-forward) ·
  `processes_left_unreaped` (the workload left a process running, so the kernel never counted
  it) · `cpu_accounting_changed` (the anchor's `ET_cpu` was counted the other way) ·
  `sample_rate_changed` (the reference's memory series was sampled at another resolution) ·
  `processes_too_short_to_sample` (the sampler never saw processes the kernel did). The two
  keys are **not** the same set: `cpu_accounting_changed` and `sample_rate_changed` only ever
  reach `savings_withheld` (this run's value is fine; the *comparison* crosses two ways of
  measuring), and `processes_too_short_to_sample` only ever reaches
  `degraded_metrics` (the comparison is deliberately kept — §2) and `io.lower_bound_reason`.
  `baseline.anchor_omitted_metrics` draws from the same vocabulary, so the word on a missing
  reference matches the word on the damage that caused it.
- `metrics_spread` (when `repeat > 1`): per-metric `{median, min, max, mean,
  stdev, cv, n}` — `mean`/`stdev` are the EffiBench Table 18 statistics.
- `savings_significance`: per-saving `{significant, noise_floor}`.
- `derived` (schema 1.9): `{parallelism, mem_per_core_gb, suggested_focus,
  suggested_focus_margin, suggested_focus_basis, reference_ratio_gb_per_vcpu}` —
  measures + an optional, non-authoritative focus hint (§8).
- `headline` (schema 1.9; slimmed in 1.10): `{suggested_focus, spawn_heavy, summary}` —
  measures-first; no single "primary" metric is promoted. Since 1.10 the constant
  `suggested_focus_basis` string lives only in `derived` (it was emitted twice
  verbatim per response), and the former `resource_measures` / `savings` /
  `savings_significance` members are gone: they were byte-identical copies of
  `derived` fields and the top-level blocks, measured at 172 tokens per
  steady-state call saying nothing twice (field-reported token cost).
- `convergence` (schema 1.2; per-metric since 1.9): `{iterations,
  marginal_savings, marginal_significance, per_metric}` where `per_metric[m]` =
  `{marginal_pct, significant, diminishing_returns, regressed_last_step}` plus a
  conditional `includes_recovery: true` when the gain is climbing back from a
  previous run that stood significantly worse than the anchor (§11). Plus,
  **only when this run was produced differently from the previous record** (judged by that
  record's own fingerprint, not the anchor's): `previous_context_changed`, the differing
  keys, and — when the drift disqualifies the marginal comparison outright —
  `previous_not_compared_reason` (`"command_changed"` | `"context_changed"`), so an empty
  marginal block cannot be mistaken for "first run of a label" (§9, §11).
- `energy` (§4): the power/energy block, carrying `scope` (`"machine"` for the modeled path,
  `"package"` for RAPL), `confidence`, `energy_kwh` and the workload's own
  `energy_dynamic_kwh` — **or** `{available: false, reason: "process_tree_unreadable"}` when
  the utilization series it integrates covered the wrapper process only (§10). Since
  2026-07-29 it shares that two-key unavailable shape with `io`, so a consumer that skips the
  `available` check raises rather than reading a fiction.
- `io` — **present only when `io=True`** was requested (§3b): `{read_bytes,
  write_bytes, ops, bytes_per_s, ops_per_s, bytes_per_cpu_s, scope}`, or
  `{available: false, reason}` where the counters cannot be read. Absent by
  default so callers who did not ask pay no tokens for it. Plus `lower_bound_reason:
  "processes_too_short_to_sample"` when the sub-tick detector fired on an *available* block:
  these bytes are real and merely incomplete, which is why the block is not marked unavailable —
  that would discard a true reading and tell a caller to stop asking.

- `stdout_tail` / `stderr_tail` (conditional since 1.10): the last 2000 characters of the
  representative run's output, present only when the run **failed** (often the only
  diagnostic) or when this run **anchored the baseline** (the one-time correctness read).
  An ordinary passing run omits them: field measurement showed the tail being paid for on
  every call of a loop and read exactly once.
- `baseline.artifact_changed` (conditional, 1.10): the executable resolved from the
  (unchanged) command is not the bytes that anchored — a disclosure, never a withhold; see
  §9. The anchored artifact itself is auditable via `get_baseline` (`context.artifact`).
- `convergence.previous_artifact_changed` (conditional, 1.10): the vs-*previous* sibling,
  emitted in **both directions** when known — the anchor-relative flag above decays to a
  constant `true` after the first rebuild, while here `false` is the stale-build tell (a
  claimed code change measured against a byte-identical executable is a no-op measurement).
  Scoped to artifacts inside the measured project, so a stable toolchain binary
  (`/usr/bin/python`) never turns it into a permanent non-news key; absent means unknown.

**The wire format (1.10).** The report crosses the wire as **compact JSON** (no
indentation — FastMCP's default `indent=2` serialization measured as 25% of every response
being whitespace) with **floats at 4 significant figures**: cv is ~1e-3 at best, so digits
past the fourth describe the noise, not the measurement. Integers (byte counts, sample
counts, exit codes) are exact and untouched. The *shape* is identical to this contract —
the wire is a serialization of the report, not a different report.

The cost/carbon fields (§§5–6) remain planned. Every key added on 2026-07-29 is additive, and
all but `measurement.cpu_accounting` are conditional, so `schema_version` stayed **1.9**.
**1.10** (2026-07-30) is the first *removing* bump, driven by field-measured token cost:
`headline.suggested_focus_basis` dropped (the `derived` copy is canonical) and the output
tails made conditional as above; the same release adds the conditional
`baseline.artifact_changed` and `convergence.per_metric[*].includes_recovery` keys and the
`measure(env=...)` parameter (fingerprinted as `context.env`). Also in 1.10: the `headline` duplicates removed (above), the wire
format (above), and three nulls that said "nothing here" made absent instead —
`baseline.captured_at`/`metrics`/`notes` when no baseline exists (`is_baseline_snapshot`
plus `not_captured_reason` already carry the state) and `measurement.language` when no
adapter matched. **Savings `null`s are unaffected**: there `null` means "the reference had
no such value", a per-field statement this contract keeps.
