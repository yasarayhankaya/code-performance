"""FastMCP server exposing the measurement tools.

Tools (see ``docs/METRICS.md`` for what they return):

- ``measure``           Run the given test command, sample it, return the report.
                        First call for a label captures the baseline snapshot;
                        subsequent calls compute savings vs. it.
- ``compare``           Run two versions interleaved and report B's change vs. A
                        per metric. Stateless.
- ``get_baseline``      Read the current baseline snapshot for a label.
- ``reset_baseline``    Drop the baseline for a label (next ``measure`` re-anchors).
- ``list_baselines``    List all labels with a stored baseline.
- ``detect_language``   Detect a project's language + its default test command.

Run the server (stdio transport, the standard for MCP clients)::

    python -m code_performance.server
    # or, after install:
    code-performance
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import math
import os
import platform
import re
import shlex
import shutil
import sys
from pathlib import Path
from statistics import median
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, setup_note
from .adapters import ADAPTERS, detect_adapter, get_adapter, resolve_adapter
from .core import service
from .core.analyzer import (
    DEFAULT_BALANCED_BAND,
    DEFAULT_REPEAT,
    DEFAULT_RHO_GB_PER_VCPU,
    NO_SAMPLES_REASON,
    Metrics,
    aggregate_runs,
    compute_derived,
    compute_metrics,
    unmeasured_fields,
)
from .core.baseline import (
    BaselineStore,
    RunHistoryStore,
    compare_context,
    project_state_key,
    project_state_root,
)
from .core.collector import DEFAULT_SAMPLE_HZ, MIN_RELIABLE_SAMPLES
from .core.compare import Side, compare_sides
from .core.energy import compute_energy
from .core.environment import probe_environment
from .core.io import compute_io
from .core.io import unavailable as io_unavailable
from .core.reporter import (
    DEFAULT_NOISE_FLOOR,
    DEGRADED_MEMORY_REASON,
    MEMORY_FIELDS,
    SCHEMA_VERSION,
    TREE_UNREADABLE_REASON,
    UNREAPED_REASON,
    build_report,
    context_not_comparable_reason,
    disqualifying_context_changes,
    drop_untrusted,
)
from .core.runner import run_and_measure, stop_commands_on_signals
from .core.sandbox import IsolationPlan, docker_image_digest, plan_isolation
from .core.types import RunResult

# Sent once per session. Under tool deferral this and the tool names may be all a
# client loads up front, so it says when to use the server, not how it works.
INSTRUCTIONS = (
    "Measures what code costs to run: CPU-seconds, wall time, peak memory, GB-seconds, "
    "energy and optional IO. Use it when asked to make code faster, cheaper or lighter, or "
    "to check whether a change made it slower. Asking alone does not make code efficient; "
    "verify each edit by measuring.\n"
    "Typical loop: `measure` the test command before editing (this anchors the baseline for "
    "`label`), edit, `measure` again with the same command and label, and keep an edit only "
    "if the saving is significant and the tests pass. To compare two versions side by side, "
    "use `compare`. For a web service or API use `measure_service`: it reports the cost of each "
    "request, and compares two versions request by request.\n"
    "All three run the shell command you pass. None says which function is expensive: use a "
    "profiler for that. This is not a measure of LLM token use."
)

mcp = FastMCP("code-performance", instructions=INSTRUCTIONS)
# FastMCP takes no version, and without one clients are shown the SDK's own.
mcp._mcp_server.version = __version__  # noqa: SLF001 — no public hook


def _state_root(cwd: str | None = None) -> str | os.PathLike:
    """Resolve where measurement state lives — **outside the project by default**.

    Precedence:
      1. ``CODE_PERFORMANCE_ROOT`` env var — explicit override; store state there
         (e.g. ``CODE_PERFORMANCE_ROOT=.`` to keep baselines *in* the repo so a team
         can commit/share them). A **relative** override resolves against the
         *measured project's* ``cwd``, not this process's: an MCP client launches
         the server from wherever it pleases, so resolving ``.`` against the server
         would scatter state (and a ``.gitignore``) into whatever directory that
         happened to be — the documented "keep it in the repo" use is only
         deliverable per project. An override that lands **outside** the measured
         project (an absolute path, or a relative one that escapes via ``..``) is a
         directory that several projects can legitimately share — one fleet-wide
         state dir on a shared server is the *point* of setting it — so state under
         it is still keyed per project (``project_state_key``). Two projects
         measured under one root each get their own ``baselines.json``; before this
         keying they shared one file and labels collided across projects. An
         override *inside* the project is per-project by construction and is used
         literally, which keeps the documented in-repo layout
         (``<project>/.code_performance/``) stable.
      2. Otherwise the OS cache dir, keyed the same way (``project_state_root``),
         so the tool writes **nothing** into the working tree — it just rides
         along in the agent's existing test loop.
    """
    override = os.environ.get("CODE_PERFORMANCE_ROOT")
    if override:
        project = Path(cwd or os.getcwd()).resolve()
        root = Path(override)
        if not root.is_absolute():
            root = project / root
        resolved = root.resolve()
        if resolved == project or project in resolved.parents:
            return root
        return root / project_state_key(project)
    return project_state_root(cwd)


def _store(cwd: str | None = None) -> BaselineStore:
    """Resolve the baseline store each call (testable + reloadable)."""
    return BaselineStore(root=_state_root(cwd))


def _history(cwd: str | None = None) -> RunHistoryStore:
    """Mutable per-label last-run store (for marginal/convergence), same root rules."""
    return RunHistoryStore(root=_state_root(cwd))


def _representative_run(runs: list[RunResult], per_run: list[Metrics], rep: Metrics) -> RunResult:
    """Pick the run whose wall time is closest to the median (for stdout/exit code)."""
    idx = min(range(len(runs)), key=lambda i: abs(per_run[i].ET_wall_s - rep.ET_wall_s))
    return runs[idx]


# Practical input bounds. These exist so a mistyped or hallucinated argument fails
# fast instead of committing the caller to an unbounded run (`repeat=10000` is hours
# of test execution) or to nonsense the sampler cannot honor (a NaN sample rate
# yields a NaN sleep interval; a zero timeout kills the workload immediately). They
# are guardrails on the call, not opinions about how to measure.
MAX_REPEAT = 50
MAX_WARMUP = 20
MIN_SAMPLE_HZ, MAX_SAMPLE_HZ = 1.0, 1000.0
MAX_TIMEOUT_S = 24 * 3600.0


def _measurement_context(
    *,
    command: str,
    language: str | None,
    plan: IsolationPlan,
    sample_hz: float,
    warmup_runs: int,
    cpu_accounting: str,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> dict:
    """Fingerprint of what produced a measurement, stored with the baseline.

    Everything here changes *what* gets measured, so a mismatch makes a savings
    comparison suspect. ``warmup_runs`` belongs
    in the set because it decides whether one-time build cost sits inside the
    measured window; ``repeat`` deliberately does **not** — it changes only the
    precision of the estimate, which ``metrics_spread`` already reports.

    ``cpu_accounting`` earns its place for the strongest version of that reason: kernel
    and sampled ET_cpu are not the same quantity measured two ways but two different
    quantities, differing by every process that lived and died between two sample ticks
    — a factor of six on a spawn-heavy workload. Recording it here means an anchor
    captured under the old source flags itself through machinery that already exists,
    and the per-metric withholding then invalidates the ET_cpu comparison alone.

    The isolation *mode* alone is not the isolation: ``pinned_cpus`` is the number of
    cores the run was confined to, which bounds parallelism and scales modeled power
    by construction — re-pinning from 2 cores to 8 changes ET_wall the way a hardware
    change does, and ``cpu_count`` (the host's) never moves to say so. The count alone
    is not the pinning either: ``cpuset`` records *which* cores, because on a hybrid
    CPU two cores are not two cores — a run confined to performance cores and one
    confined to efficiency cores differ the way two machines do, and the count never
    moves to say so. ``image`` is the toolchain in docker mode, which decides what
    actually executed — and the tag alone is not the toolchain: a mutable tag names
    different images on different days, so ``image_digest`` records what the tag
    *resolved to*, omitted (never ``None``) when it could not be resolved so an
    unknown digest stays unknown rather than reading as drift. All recorded so drift
    flags itself instead of reading as a savings; keys absent from older fingerprints
    are unknown, not changed (``compare_context``), so nothing re-flags on upgrade.
    """
    context = {
        "command": command,
        "language": language,
        # The caller-supplied overlay only, not the resolved environment: fingerprinting
        # all of `os.environ` would flag drift on every irrelevant variable, while the
        # overlay is exactly the part the caller asserts the measurement depends on
        # (DOTNET_ROOT, a toolchain PATH). It changes what executes, so it is
        # disqualifying drift like the command itself. Values are stored as digests,
        # never verbatim — the overlay is where credentials go (`_env_fingerprint`).
        "env": _env_fingerprint(env),
        "isolation": plan.mode,
        "pinned_cpus": plan.pinned_cpu_count,
        "cpuset": plan.cpuset,
        "image": plan.image,
        "sample_hz": float(sample_hz),
        "warmup_runs": int(warmup_runs),
        "platform": platform.system(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count() or 0,
        "cpu_accounting": cpu_accounting,
    }
    # Resolved after the run (the caller builds the context then), so docker has
    # already pulled the image and the lookup is local.
    digest = docker_image_digest(plan.image) if plan.mode == "docker" else None
    if digest:
        context["image_digest"] = digest
    # A record, not a compared condition (`UNCOMPARED_CONTEXT_KEYS`): the executable
    # is expected to change on every compiled-loop iteration, so its drift is a
    # disclosure (`baseline.artifact_changed`), never disqualifying. Omitted when
    # unresolvable, so unknown stays unknown.
    artifact = _resolve_artifact(command, cwd, env)
    if artifact:
        context["artifact"] = artifact
    return context


# Above this, hashing the executable costs real time on every measure; below it the
# hash is cheap insurance. Large binaries fall back to size + mtime, which still moves
# on every rebuild — the disclosure survives, only content-identity does not.
_ARTIFACT_HASH_CAP_BYTES = 256 * 1024 * 1024

_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_ENV_HASH_PREFIX = "sha256:"


def _env_fingerprint(env: dict[str, str] | None) -> dict[str, str] | None:
    """The env overlay with values reduced to digests — names clear, values never.

    The fingerprint only needs *equality* of values, and the overlay is exactly
    where an agent puts an API token so the test suite can run — field-confirmed:
    ``env={"API_TOKEN": "super-secret"}`` was written verbatim into
    ``baselines.json``. Names stay readable (they are what makes
    ``context_changed: ["env"]`` diagnosable; a name is not a secret), values are
    hashed unconditionally because the server cannot tell ``DOTNET_ROOT`` from a
    credential. Truncated digest: this is an equality token, not an integrity
    proof, and it is paid for in every ``get_baseline`` reply.
    """
    if not env:
        return None
    return {
        name: _ENV_HASH_PREFIX + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
        for name, value in env.items()
    }


def _resolve_artifact(
    command: str, cwd: str | None, env: dict[str, str] | None = None
) -> dict | None:
    """Identify the executable the command names: path, size, content hash.

    The command string is what the fingerprint binds, but the *artifact behind it* is
    what actually executes — and it can change while the string stays identical (a
    rebuild, a binary swapped in at the same path, a stale artifact after a source
    edit). Measured in the field: an AOT binary swapped in at the anchor's exact path
    produced a +78% "win" whose provenance nothing in the report disclosed. This is
    the host-side sibling of the docker ``image_digest``.

    Resolution is deliberately modest: the first ``shlex`` token after any leading
    ``env`` / ``VAR=value`` prefixes, resolved against ``cwd`` when it contains a
    path separator and against PATH (the overlay's, if given) otherwise. A shell
    keyword (``for``, pipelines' later stages), an unresolvable name, or any OS error
    yields ``None`` and the record is simply absent — unknown, never wrong.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    exe = next(
        (t for t in tokens if t != "env" and not _ENV_ASSIGNMENT.match(t)),
        None,
    )
    if not exe:
        return None
    if os.sep in exe:
        path = Path(cwd or os.getcwd()) / exe  # absolute exe paths win the join
    else:
        overlay_path = (env or {}).get("PATH")
        found = shutil.which(exe, path=overlay_path) if overlay_path else shutil.which(exe)
        if not found:
            return None
        path = Path(found)
    try:
        path = path.resolve()
        if not path.is_file():
            return None
        size = path.stat().st_size
        info: dict = {"path": str(path), "size_bytes": size}
        if size > _ARTIFACT_HASH_CAP_BYTES:
            info["mtime_ns"] = path.stat().st_mtime_ns
            return info
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        info["sha256"] = digest.hexdigest()
        return info
    except OSError:
        return None


def _stored_context(stored: dict | None) -> dict | None:
    """A stored fingerprint with the CPU accounting source filled in where it is absent.

    ``compare_context`` deliberately ignores keys that only one side carries: a key the
    anchor never recorded is unknown, not changed, or every baseline written before
    fingerprints existed would claim that everything differs. That rule is right in
    general and wrong for exactly this key — a fingerprint written before kernel
    accounting existed was necessarily produced by the sampled path, which is not unknown
    but known by construction. Without this backfill the one migration the flag was added
    for is the single case it would silently miss.
    """
    if not stored:
        return stored
    out = dict(stored)
    if "cpu_accounting" not in out:
        out["cpu_accounting"] = "sampled"
    return _with_hashed_env(out)


def _with_hashed_env(context: dict) -> dict:
    """A stored fingerprint with its `env` values hashed, if they were stored as they were.

    Same shape of migration as above: fingerprints written in the brief window when values
    were stored verbatim compare as if they had been hashed, so upgrading does not flag drift
    on an unchanged environment. (The stored file keeps its raw values until the label is
    re-anchored; only what is compared or shown is migrated.)
    """
    env = context.get("env")
    if isinstance(env, dict) and any(not str(v).startswith(_ENV_HASH_PREFIX) for v in env.values()):
        return {**context, "env": _env_fingerprint({k: str(v) for k, v in env.items()})}
    return context


def _finite(value: float | None) -> bool:
    """A usable finite number — and a ``bool`` is not one here.

    ``bool`` is a subclass of ``int``, so without the exclusion ``repeat=True``
    validates as 1 and ``warmup=False`` as 0 — a type confusion accepted silently,
    when every prose error below promises an integer or a number. The same loud
    failure as ``repeat=2.9``: report the field, don't reinterpret it.
    """
    return value is None or (
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    )


def _integral(value) -> bool:
    """Whether a validated-finite value names a whole number (``2.9`` does not).

    ``int()`` truncation would quietly turn ``repeat=2.9`` into two runs while the
    error text promises an integer — a mistyped argument should fail the loud way
    every other bound here does, not round to something plausible.
    """
    return float(value).is_integer()


def _validate(**kwargs) -> dict | None:
    """Return an error report for out-of-range arguments, or ``None`` if all are sane.

    Reported as a structured result rather than raised: the caller is an agent, and a
    named field with a stated range is actionable where a traceback is not.
    """
    repeat, warmup = kwargs["repeat"], kwargs["warmup"]
    sample_hz, timeout_s = kwargs["sample_hz"], kwargs["timeout_s"]
    noise_floor, band = kwargs["noise_floor"], kwargs["balanced_band"]
    rho, p_max_w, p_idle_w = kwargs["rho_gb_per_vcpu"], kwargs["p_max_w"], kwargs["p_idle_w"]
    pin_cores, language = kwargs["pin_cores"], kwargs["language"]
    units = kwargs["units"]

    bad: dict[str, str] = {}
    # A wrong `env` shape fails loudly for the same reason booleans do above: silently
    # coercing (or ignoring) it would run the command under a different environment
    # than the caller asserted, which is a measurement change, not an ergonomic one.
    # `=` in a name and NUL anywhere are checked here because the OS enforces them at
    # spawn time with a bare ValueError — field-reproduced as a crash that bypassed
    # this structured report, which is exactly what this function exists to prevent.
    env = kwargs["env"]
    if env is not None and (
        not isinstance(env, dict)
        or not all(
            isinstance(k, str)
            and k
            and "=" not in k
            and "\x00" not in k
            and isinstance(v, str)
            and "\x00" not in v
            for k, v in env.items()
        )
    ):
        bad["env"] = (
            "must be a mapping of non-empty string names to string values;"
            " names must not contain '=' and neither side may contain NUL"
        )
    if not _finite(repeat) or not _integral(repeat) or not 1 <= int(repeat) <= MAX_REPEAT:
        bad["repeat"] = f"must be an integer in 1..{MAX_REPEAT}"
    if warmup is not None and (
        not _finite(warmup) or not _integral(warmup) or not 0 <= int(warmup) <= MAX_WARMUP
    ):
        bad["warmup"] = f"must be an integer in 0..{MAX_WARMUP}"
    if not _finite(sample_hz) or not MIN_SAMPLE_HZ <= float(sample_hz) <= MAX_SAMPLE_HZ:
        bad["sample_hz"] = f"must be in {MIN_SAMPLE_HZ}..{MAX_SAMPLE_HZ} Hz"
    if not _finite(timeout_s) or not 0 < float(timeout_s) <= MAX_TIMEOUT_S:
        bad["timeout_s"] = f"must be > 0 and <= {MAX_TIMEOUT_S} s"
    if not _finite(noise_floor) or not 0 <= float(noise_floor) < 1:
        bad["noise_floor"] = "must be a fraction in 0..1 (0.05 = 5%)"
    if not _finite(band) or not 0 <= float(band) < 1:
        bad["balanced_band"] = "must be a fraction in 0..1"
    if not _finite(rho) or float(rho) <= 0:
        bad["rho_gb_per_vcpu"] = "must be > 0"
    for name, watts in (("p_max_w", p_max_w), ("p_idle_w", p_idle_w)):
        if watts is not None and (not _finite(watts) or float(watts) <= 0):
            bad[name] = "must be > 0 watts when set"
    # Both overrides given but inverted: `resolve_power_model` would clamp idle to
    # 0.95·max and measure on, silently discarding half of what the caller asserted
    # about their hardware. A stated contradiction is a mistake to report, not repair.
    if (
        p_max_w is not None
        and p_idle_w is not None
        and "p_max_w" not in bad
        and "p_idle_w" not in bad
        and float(p_idle_w) >= float(p_max_w)
    ):
        bad["p_idle_w"] = "must be < p_max_w when both are set"
    if units is not None and (not _finite(units) or float(units) <= 0):
        bad["units"] = "must be > 0 when set"
    # `resolve_cores` treats an out-of-range count as "use all available", which is
    # the right degradation for an honest request on a small host — but a negative or
    # zero count is not a request at all, and honoring it would *widen* the pinning
    # the caller asked to narrow (the opposite of isolation) without a word.
    if pin_cores is not None and (
        not _finite(pin_cores) or not _integral(pin_cores) or int(pin_cores) < 1
    ):
        bad["pin_cores"] = "must be an integer >= 1 when set"
    # An unknown language is far more likely a typo than an intent — the alias table
    # exists so natural names work — and silently proceeding without an adapter drops
    # that language's warmup policy and detection, which is a measurement change, not
    # an ergonomic one. When a command was given the run would even *succeed*, which
    # is what made this silent.
    if language and get_adapter(language) is None:
        names = "|".join(a.name for a in ADAPTERS)
        bad["language"] = (
            f"unknown language '{language}'; use one of {names} or an alias (java, ts, rs, ...)"
        )
    if not bad:
        return None
    return {
        "error": "invalid_input",
        "invalid": bad,
        "message": "; ".join(f"{k}: {v}" for k, v in sorted(bad.items())),
    }


def measure(
    command: Annotated[
        str | None,
        Field(
            description=(
                "Shell command to run (e.g. 'pytest -q'). Default: the detected "
                "language's test command."
            )
        ),
    ] = None,
    label: Annotated[
        str,
        Field(description=("Baseline label; the first fully-passing call anchors it.")),
    ] = "default",
    cwd: Annotated[
        str | None, Field(description=("Working directory (default: server CWD)."))
    ] = None,
    language: Annotated[
        str | None,
        Field(
            description=(
                "Force an adapter (python|go|node|jvm|rust|dotnet|ruby, or aliases). "
                "Default: detected from cwd marker files."
            )
        ),
    ] = None,
    warmup: Annotated[
        int | None,
        Field(
            description=(
                "Leading runs discarded (one-time build cost). None = adapter default "
                "(Go/Node 1, JVM 2, Python 0)."
            )
        ),
    ] = None,
    repeat: Annotated[
        int,
        Field(
            description=("Measured runs after warmup (default 5); median reported, with spread.")
        ),
    ] = DEFAULT_REPEAT,
    sample_hz: Annotated[
        float, Field(description=("Sampling rate, Hz (default 100)."))
    ] = DEFAULT_SAMPLE_HZ,
    timeout_s: Annotated[
        float, Field(description=("Per-run timeout, seconds (default 600)."))
    ] = 600.0,
    env: Annotated[
        dict[str, str] | None,
        Field(
            description=(
                "Extra env vars merged over the server's own (minimal) environment — "
                "toolchain vars like DOTNET_ROOT or an nvm PATH go here, not in the "
                "command string. Fingerprinted separately; values stored hashed."
            )
        ),
    ] = None,
    noise_floor: Annotated[
        float,
        Field(description=("Min relative change counted significant (default 0.05 = 5%).")),
    ] = DEFAULT_NOISE_FLOOR,
    rho_gb_per_vcpu: Annotated[
        float,
        Field(description=("Reference GB-per-vCPU for the focus hint (default 4).")),
    ] = DEFAULT_RHO_GB_PER_VCPU,
    balanced_band: Annotated[
        float,
        Field(
            description=("±band around the reference ratio treated as 'balanced' (default 0.15).")
        ),
    ] = DEFAULT_BALANCED_BAND,
    p_max_w: Annotated[
        float | None,
        Field(
            description=(
                "Machine full-load watts for modeled energy (or env CODE_PERFORMANCE_P_MAX_W). "
                "Default: per-core estimate."
            )
        ),
    ] = None,
    p_idle_w: Annotated[
        float | None,
        Field(
            description=(
                "Machine idle watts (or env CODE_PERFORMANCE_P_IDLE_W). Default: ~40% of P_max."
            )
        ),
    ] = None,
    isolation: Annotated[
        str,
        Field(
            description=(
                "none (default) | cpuset (pin cores, Linux) | docker (needs image, Linux) | "
                "auto. Falls back gracefully; the report records what ran. Keep it "
                "consistent per label."
            )
        ),
    ] = "none",
    pin_cores: Annotated[
        int | None,
        Field(description=("Cores to pin for cpuset/docker (default 2).")),
    ] = None,
    image: Annotated[
        str | None,
        Field(description=("Toolchain image for isolation='docker'; project mounted at /work.")),
    ] = None,
    io: Annotated[
        bool,
        Field(
            description=(
                "Also sample IO (bytes/ops/rates; Linux/Windows). Off by default: costs "
                "sampling and tokens. Useful when parallelism is well below 1."
            )
        ),
    ] = False,
    units: Annotated[
        float | None,
        Field(
            description=(
                "Requests, rows or other items one run handles; adds cost per item (`per_unit`)."
            )
        ),
    ] = None,
) -> dict:
    """Measure what a command costs to run: CPU and wall time, peak memory, GB-seconds,
    energy. To optimize code, call it before editing and again after each edit, with the
    same `command` and `label`. It runs the command several times.

    The first passing call for a `label` is the baseline. Later calls report `savings`
    against it: positive is cheaper, negative is costlier, 0.2 is 20%. Trust a saving only
    where `savings_significance` marks it significant. If any run fails, `passed` is false
    and nothing is compared. If the command, env or machine changed, savings are withheld
    and the report says why.

    The command runs with the server's own, often minimal, environment — pass
    `env` for toolchain variables (DOTNET_ROOT, an nvm PATH). Omitting `command`
    uses the language adapter's default. Field reference:
    https://github.com/yasarayhankaya/code-performance/blob/main/docs/METRICS.md
    """
    invalid = _validate(
        env=env,
        repeat=repeat,
        warmup=warmup,
        sample_hz=sample_hz,
        timeout_s=timeout_s,
        noise_floor=noise_floor,
        balanced_band=balanced_band,
        rho_gb_per_vcpu=rho_gb_per_vcpu,
        p_max_w=p_max_w,
        p_idle_w=p_idle_w,
        pin_cores=pin_cores,
        language=language,
        units=units,
    )
    if invalid is not None:
        return invalid
    if cwd is not None and not Path(cwd).is_dir():
        return {
            "error": "invalid_input",
            "invalid": {"cwd": "must be an existing directory"},
            "message": "cwd: must be an existing directory",
        }

    repeat = int(repeat)
    command = command.strip() if command else None  # whitespace is not a command
    # Detection falls back to the server's CWD when no `cwd` was given, because that
    # is where the command will actually run (`subprocess` inherits it) — refusing to
    # detect there while running there answered "where is your project?" with two
    # different directories. `detect_language` has always used the same fallback.
    adapter = resolve_adapter(language, cwd or os.getcwd())
    if not command:
        command = adapter.default_test_command(cwd or ".") if adapter else None
        if not command:
            return {
                "error": "no_command",
                "message": (
                    "No command was given and no language default could be inferred"
                    f"{' for language=' + language if language else ' from cwd'}."
                    " Pass `command`, or run in a project dir with a recognized"
                    " marker file (go.mod, package.json, pom.xml/build.gradle,"
                    " pyproject.toml)."
                ),
                "detected_language": adapter.name if adapter else None,
            }

    warmup_runs = warmup if warmup is not None else (adapter.warmup_runs if adapter else 0)
    warmup_runs = max(0, int(warmup_runs))

    plan = plan_isolation(isolation, cores=pin_cores, image=image)

    all_runs = [
        run_and_measure(
            command, cwd=cwd, sample_hz=sample_hz, timeout_s=timeout_s, plan=plan, env=env, io=io
        )
        for _ in range(warmup_runs + repeat)
    ]
    # Discard the leading runs that pay one-time build/dependency cost (not JIT —
    # each run is a fresh process; see the warmup rationale in adapters/registry.py).
    runs = all_runs[warmup_runs:]

    # Correctness gate (EffiBench-X §4). A run that
    # failed its own test gate measures the crash, not the workload — a compile error
    # exits in milliseconds having allocated nothing — so failed repeats are excluded
    # from the median and the spread. When *nothing* passed we still report the
    # numbers (they help debug the failure) but treat them as non-comparable below.
    passing = [r for r in runs if r.passed]
    runs_failed = len(runs) - len(passing)
    measured = passing or runs

    per_run = [compute_metrics(r) for r in measured]
    metrics, stats = aggregate_runs(per_run)
    derived = compute_derived(metrics, rho_gb_per_vcpu=rho_gb_per_vcpu, balanced_band=balanced_band)

    spread_cv = {fieldname: stat.cv for fieldname, stat in stats.items()}
    # The anchor is written once and never overwritten, so it earns the
    # strictest bar: every measured repeat must have passed. Otherwise we leave the
    # label unanchored rather than freezing a flaky or broken run as "what it was".
    # A run the sampler never attached to (process too short-lived, or a Docker attach
    # failure) has no measured memory at all and an ET_cpu copied from wall time. That
    # is a placeholder, not a measurement, so it must not become the permanent anchor.
    sampled = all(r.samples for r in measured)
    # Where ET_cpu came from. Strict across repeats for the same reason `sampled` is:
    # kernel and sampled CPU are different quantities, so a median mixing them would be a
    # median of two populations. Only the plain subprocess path on a POSIX host can
    # supply it — see runner._wait_kernel for what it does and does not cover.
    cpu_kernel = all(r.cpu_kernel_s is not None for r in measured)
    cpu_accounting = "kernel" if cpu_kernel else "sampled"
    cpu_accounting_reason = (
        None
        if cpu_kernel
        else next((r.cpu_accounting_reason for r in measured if r.cpu_accounting_reason), None)
    )
    # The kernel's own blind spot: CPU burned by a process the workload never waited for,
    # which the sampler saw and `rusage` will never attribute to us. The largest across
    # repeats, because this is a lower bound on what is missing and the worst repeat gives
    # the least misleading one.
    cpu_unattributed = max((r.cpu_unattributed_s or 0.0 for r in measured), default=0.0) or None
    # And the sampler's blind spot, which the kernel cannot repair for MP/MI because those
    # are a curve and a maximum rather than a total. Largest across repeats for the same
    # reason: it is a lower bound on what the memory series missed.
    cpu_unwitnessed = max((r.cpu_unwitnessed_s or 0.0 for r in measured), default=0.0) or None

    # A run whose child processes were never readable measured the wrapper shell, not the
    # workload (see collector.ResourceSampler.process_tree_unavailable_reason). What that
    # costs now depends on where CPU came from, and the difference is the difference
    # between a usable tool and a useless one on a sandboxed host: `rusage` does not care
    # whether we may read /proc, so kernel-counted ET_wall and ET_cpu survive intact and
    # only the sampled quantities — MP, MI, process_count, the energy curve, IO — are
    # lost. Strict across repeats: one blinded run poisons the median, and a host that
    # denied one repeat is denying rather than glitching.
    tree_unavailable_reason = next(
        (r.process_tree_unavailable_reason for r in measured if r.process_tree_unavailable_reason),
        None,
    )
    # Denials on *some* ticks cost less, but cost it in the same place: the per-PID CPU
    # counters carried forward mean a child seen on any tick still counts,
    # while live-tree RSS has no carry-forward and MP/MI are understated for good. Summed
    # over the measured repeats, since a denial in a non-representative run is still a
    # denial the reader should see.
    tree_denials = sum(r.process_tree_denials for r in measured)
    # One statement of what the sampled memory series can no longer support, and how
    # badly, which is now the only thing either denial path actually costs when the kernel
    # is counting CPU. The reporter derives the same distinction for its per-metric keys.
    memory_unusable_reason = (
        TREE_UNREADABLE_REASON
        if tree_unavailable_reason
        else (DEGRADED_MEMORY_REASON if tree_denials else None)
    )
    # Blindness only reaches ET_cpu when ET_cpu was sampled. On a host without kernel
    # accounting this is the old, wholesale gate, unchanged.
    cpu_blinded = bool(tree_unavailable_reason) and not cpu_kernel
    # Everything a comparison rests on: every run passed *and* the headline cost metric
    # is about the workload. One failure in five is still code that fails.
    trustworthy = bool(passing) and not runs_failed and not cpu_blinded
    # The stricter bar, for the two write-once decisions: an anchor and a history record
    # are frozen and every later run is scored against them, so a metric that is merely
    # *flagged* in a report is still poison here. What each damaged metric is, and why,
    # so the decision below can be made per metric where that is safe and wholesale
    # where it is not. The distinction that governs which — policy blindness versus a
    # chance refusal — is drawn at `anchorable`.
    untrusted_metrics: dict[str, str] = {}
    if memory_unusable_reason:
        untrusted_metrics.update({f: memory_unusable_reason for f in MEMORY_FIELDS})
        if tree_unavailable_reason and not cpu_kernel:
            # Docker mode and Windows with *nothing* past the root ever read: the sampled
            # series is the only source of ET_cpu there and it covers the wrapper shell,
            # so only ET_wall is left standing. That is too little to anchor on — see
            # `anchorable` below — but it is named here rather than special-cased, so the
            # rule stays "store what you can trust".
            #
            # Deliberately gated on total blindness, not on any denial. Under a *partial*
            # denial the per-PID counters carry forward, so a child read on any
            # tick keeps its CPU and the sampled total survives — which is exactly what the
            # prose beside these numbers tells the reader. Marking ET_cpu untrusted there
            # would refuse the anchor over a casualty that did not occur, and report
            # `memory_not_carried_forward` — a reason about memory — as the cause.
            untrusted_metrics["ET_cpu_s"] = memory_unusable_reason
    if cpu_unattributed:
        # A leaked process is not a partial-anchor case: the sampler saw the whole tree, so
        # MP and MI are sound, but ET_cpu is an undercount *by a factor* and the workload
        # itself is what needs fixing. An anchor whose memory half is trustworthy and whose
        # CPU half is arbitrary invites exactly the comparison it cannot support, so this
        # keeps refusing wholesale via `anchorable`.
        untrusted_metrics["ET_cpu_s"] = UNREAPED_REASON
    # A partial anchor is admissible only where the blindness looks like *policy* rather
    # than chance, and `process_tree_unavailable_reason` is exactly that signal: it is set
    # only when no tick ever read past the root, which is what a seatbelt or seccomp rule
    # produces on every run forever. A bare denial count means some child *was* read, so
    # the refusal was transient — and a partial anchor there would be the worse trade,
    # because one flaky tick on the first run of a label would permanently deny that label
    # its memory comparison, where refusing outright leaves the next clean run free to
    # anchor all four. Rare and temporary beats rare and permanent.
    policy_blind = bool(tree_unavailable_reason)
    # Worth freezing at all: the tests passed, and the headline cost metric survived. An
    # anchor holding ET_wall alone cannot answer the question this tool exists for.
    anchorable = (
        bool(passing)
        and not runs_failed
        and "ET_cpu_s" not in untrusted_metrics
        and (policy_blind or not untrusted_metrics)
    )
    # What was never read at all. Kernel-counted CPU survives a run too short to sample, so
    # such a run still counts as an iteration, without the memory it doesn't have. A run
    # without CPU must not become the reference for the next one.
    unmeasured = unmeasured_fields(measured)
    untrusted_metrics.update(unmeasured)
    anchorable = anchorable and "ET_cpu_s" not in unmeasured

    context = _measurement_context(
        command=command,
        language=adapter.name if adapter else None,
        plan=plan,
        sample_hz=sample_hz,
        warmup_runs=warmup_runs,
        cpu_accounting=cpu_accounting,
        env=env,
        cwd=cwd,
    )
    # A record, like `artifact`: it says how far the stored memory figures can be trusted.
    min_samples = min(len(r.samples) for r in measured)
    context["min_sample_count"] = min_samples

    store = _store(cwd)
    baseline_not_captured: str | None = None
    if passing and runs_failed == 0 and sampled and anchorable:
        snapshot, created = store.set_if_absent(
            label,
            drop_untrusted(metrics.as_dict(), untrusted_metrics),
            # The spread describes the metrics, so it has to lose the same fields: a
            # baseline cv for a metric the baseline does not hold would feed
            # `assess_significance` a noise floor for a comparison that never happens.
            spread=drop_untrusted(spread_cv, untrusted_metrics),
            context=context,
            omitted_metrics=untrusted_metrics,
        )
    else:
        snapshot, created = store.get(label), False
        if snapshot is None:
            if runs_failed or not passing:
                baseline_not_captured = "run_failed"
            elif not sampled:
                baseline_not_captured = NO_SAMPLES_REASON
            else:
                # Write-once: anchoring a number we would refuse to *compare*
                # makes every later honest run of the same code look like a permanent,
                # enormous regression, with no way to tell it from a real one. Each of the
                # three cases that reach here names the casualty that actually triggered
                # it, in the same vocabulary as the per-metric keys: a leaked process or a
                # blinded ET_cpu via the field entry, and a transient denial via the memory
                # reason, because memory is the only thing such a run got wrong.
                baseline_not_captured = (
                    untrusted_metrics.get("ET_cpu_s") or memory_unusable_reason or UNREAPED_REASON
                )

    # What produced the anchor vs. what produced this run. Everything the fingerprint
    # records changes *what* gets measured (that is its admission rule), so any drift
    # disqualifies the comparison outright — a different command is a different
    # measurement, a different warmup moves one-time build cost in or out of the
    # window, a different isolation shape or host is a different machine — except the
    # two keys whose damage is provably confined to named metrics (`cpu_accounting`,
    # `sample_hz`; see `PER_METRIC_CONTEXT_KEYS`), which withhold those metrics'
    # savings and let the rest compare. "Reported but not disqualifying" was the old
    # policy for non-command drift, and it published arithmetic on differently
    # measured numbers: a warmup change alone read as a 14% CPU improvement.
    context_changed = (
        compare_context(_stored_context(snapshot.context), context)
        if (snapshot and not created)
        else []
    )
    anchor_not_comparable = context_not_comparable_reason(context_changed)
    # The artifact is a record, not drift (see `_measurement_context`): both sides
    # having one and disagreeing is disclosed, one side lacking one is unknown.
    artifact_changed = bool(
        snapshot
        and not created
        and snapshot.context.get("artifact")
        and context.get("artifact")
        and snapshot.context["artifact"] != context["artifact"]
    )

    # Marginal / convergence: compare against the *previous* run, then record this one.
    history = _history(cwd)
    prev = history.get(label)
    # What produced the previous record vs. this run — the anchor's fingerprint cannot
    # answer this, because the record below is overwritten even on runs whose anchor
    # comparison is withheld (a changed command still iterates its own series), so the
    # last run and the anchor can legitimately describe different commands. Judged by
    # the record's own fingerprint, under the same policy as the anchor: any
    # disqualifying drift — command, warmup, isolation shape, host — withholds the
    # marginal comparison, while the two per-metric keys withhold only their own
    # metrics (see `PER_METRIC_CONTEXT_KEYS`). Gating on the *baseline's* command was
    # the old proxy for this and got both directions wrong: an A→B→A command sequence
    # read the return to A as a ~90% marginal "improvement" over B, and a B-series
    # iterated under an A-anchored label was denied the marginal signal it could
    # honestly have. Gating on the command *alone* was the second wrong proxy: a
    # warmup change against the previous run read as a 14% CPU improvement and
    # advanced the convergence signal.
    # Records written before contexts existed are unknown, not changed (the
    # `compare_context` rule), which is self-limiting: every record since carries one.
    prev_context_changed = compare_context(_stored_context(prev.context) if prev else None, context)
    prev_disqualified = bool(disqualifying_context_changes(prev_context_changed))
    # The anchor-relative `artifact_changed` above decays to a constant after the first
    # rebuild — true on every later run, which says nothing about whether *this*
    # iteration's rebuild landed. The stale-build tell is vs-previous, and here the
    # `false` reading is the news, so the key is emitted in both directions — but only
    # for artifacts inside the measured project (a build output being iterated on).
    # A toolchain binary (`/usr/bin/python`) is stable by nature, and reporting
    # `false` for it on every call of an interpreted project would be a permanent
    # non-news key. Absent remains "unknown".
    prev_artifact = prev.context.get("artifact") if prev else None
    cur_artifact = context.get("artifact")
    previous_artifact_changed: bool | None = None
    if (
        prev_artifact
        and cur_artifact
        and Path(cur_artifact["path"]).is_relative_to(Path(cwd or os.getcwd()).resolve())
    ):
        previous_artifact_changed = prev_artifact != cur_artifact
    # A run with nothing passing, or one whose headline cost metric is not about the
    # workload, is not an iteration of the optimization loop and neither advances the count
    # nor overwrites the last-good record below. A denied tree used to be excluded whole;
    # it now contributes the metrics it could measure, on the same reasoning as the anchor.
    # Otherwise a permanently sandboxed host would sit at iteration 1 forever and never see
    # a convergence signal, having done the optimization work all the same. The count is
    # label-scoped — recorded runs under this label — not per-command-series.
    prior_iterations = prev.iterations if prev else 0
    iterations = prior_iterations + 1 if anchorable else prior_iterations

    rep_run = _representative_run(measured, per_run, metrics)
    failed_run = next((r for r in runs if not r.passed), None)
    resolution_limited = min_samples < MIN_RELIABLE_SAMPLES
    # Median distinct-PID count across runs (sampling-miss-robust) → spawn-heavy flag.
    process_count = int(median(r.process_count for r in measured))

    # Tier-2 modeled power/energy from the representative run's utilization series.
    # Core pinning narrows the utilization denominator: without this, a run confined
    # to 2 of 16 CPUs looks 12.5% busy at full load and its modeled power collapses.
    env = probe_environment(
        p_idle_w=p_idle_w,
        p_max_w=p_max_w,
        pinned_cpus=(plan.pinned_cpu_count or None),
    )
    energy = compute_energy(rep_run.samples, metrics, env)

    # IO comes from the representative run too (same choice as energy): the
    # counters are per-run cumulative, so there is no median to take across runs.
    io_measures = None
    if io:
        # A blinded tree makes the IO counters the wrapper shell's own, which is not a
        # small IO figure but a wrong one. `io` already has an "asked for, cannot have
        # it" shape, so say that rather than publishing root-only volume as a result.
        if tree_unavailable_reason:
            io_measures = io_unavailable(TREE_UNREADABLE_REASON)
        else:
            io_measures = compute_io(rep_run.samples, metrics, rep_run.io_scope) or io_unavailable(
                rep_run.io_unavailable_reason or "no_samples"
            )

    report = build_report(
        label=label,
        command=command,
        run=rep_run,
        metrics=metrics,
        derived=derived,
        baseline=snapshot,
        is_baseline_snapshot=created,
        sample_hz=sample_hz,
        metric_stats=stats,
        baseline_spread=snapshot.spread if snapshot else None,
        previous_metrics=(
            prev.metrics if (prev and trustworthy and not prev_disqualified) else None
        ),
        previous_spread=(prev.spread if (prev and trustworthy and not prev_disqualified) else None),
        previous_context_changed=prev_context_changed,
        previous_min_sample_count=prev.context.get("min_sample_count") if prev else None,
        iterations=iterations,
        repeat=repeat,
        noise_floor=noise_floor,
        resolution_limited=resolution_limited,
        min_sample_count=min_samples,
        language=adapter.name if adapter else None,
        warmup_runs=warmup_runs,
        process_count=process_count,
        isolation=plan.as_dict(),
        energy=energy,
        environment=env,
        io=io_measures,
        runs_passed=len(passing),
        runs_failed=runs_failed,
        baseline_not_captured=baseline_not_captured,
        comparable=trustworthy and anchor_not_comparable is None,
        context_changed=context_changed,
        artifact_changed=artifact_changed,
        previous_artifact_changed=previous_artifact_changed,
        # Ordered by how fundamental the problem is, since only one is reported: fix the
        # tests, then the host that will not show us the process tree *and* gave us no
        # kernel figure either, then worry about what conditions anchored. The first two
        # mean no number here is about the workload; the third means only that the
        # reference is wrong — `command_changed` when the command itself moved, else
        # `context_changed` with the keys in `baseline.context_changed`. A blinded tree
        # on a host that did count the CPU is absent from this list deliberately — it
        # withholds two metrics, not the comparison.
        not_comparable_reason=(
            "run_failed"
            if not passing
            else "some_runs_failed"
            if runs_failed
            else (TREE_UNREADABLE_REASON if cpu_blinded else anchor_not_comparable)
        ),
        process_tree_unavailable_reason=tree_unavailable_reason,
        process_tree_denials=tree_denials,
        cpu_accounting=cpu_accounting,
        cpu_accounting_reason=cpu_accounting_reason,
        cpu_unattributed_s=cpu_unattributed,
        cpu_unwitnessed_s=cpu_unwitnessed,
        unmeasured=unmeasured,
        failed_run=failed_run,
    )
    if units and passing:
        trusted = drop_untrusted(report["metrics"], untrusted_metrics)
        report["per_unit"] = _per_unit(trusted, units)
    if anchorable:
        # Same filter as the anchor, for the same reason: this record is the next run's
        # reference, so a metric it cannot vouch for must be absent rather than wrong —
        # and the same fingerprint as the anchor, so the next run can tell "previous
        # step of this series" from "a different measurement that happens to share the
        # label" (see `prev_context_changed` above).
        history.record(
            label,
            drop_untrusted(metrics.as_dict(), untrusted_metrics),
            drop_untrusted(spread_cv, untrusted_metrics),
            iterations,
            context=context,
        )
    # Output tails are diagnostics, not results. The field report read stdout exactly
    # once — to eyeball correctness when the label anchored — and then paid ~40 lines
    # of tokens on every passing call after it. So the tails appear when
    # they carry news: on a failed representative run (often the only clue to why)
    # and on the anchor run (the one-time correctness read). An ordinary passing run
    # omits them — the command is the caller's own and rerunnable outside measurement.
    if failed_run or created:
        shown = failed_run or rep_run
        if shown.stdout:
            report["stdout_tail"] = shown.stdout[-2000:]
        if shown.stderr:
            report["stderr_tail"] = shown.stderr[-2000:]
    return report


def measure_service(
    command: Annotated[
        str,
        Field(
            description=(
                "Starts the service in the foreground, listening on {port} or $PORT, "
                "e.g. `python app.py --port {port}`."
            )
        ),
    ],
    requests: Annotated[
        str | list[dict | str],
        Field(
            description=(
                "Requests to send, or a file of them (JSON list, JSON lines, or lines like "
                "`GET /path`). Object keys: path, method, name, headers, body, weight (share of "
                "traffic), expect (status; default any 2xx), vary. ${VAR} in headers and body is "
                "filled from the environment. Cheap ones are sent over 10,000 times: include only "
                "ones safe to repeat. Repeats flatter caches, so where real requests differ, "
                "`vary` them: "
                '{"path": "/item/{id}?q={q}", "vary": {"id": "1..5000", "q": ["red", "blue"]}} '
                "sends new values each time."
            )
        ),
    ],
    cwd: Annotated[str | None, Field(description=("The service's directory."))] = None,
    cwd_b: Annotated[
        str | None,
        Field(description=("A second version's directory: compares it (B) with `cwd` (A).")),
    ] = None,
    ready: Annotated[
        str, Field(description=("Path polled until the service answers (default /)."))
    ] = "/",
    load: Annotated[
        bool,
        Field(description=("Also find the most requests per second it can handle, and latency.")),
    ] = False,
    db_process: Annotated[
        str | None,
        Field(description=("Local database to charge CPU for: process name (`postgres`) or PID.")),
    ] = None,
    counters: Annotated[
        str | None,
        Field(
            description=(
                "Command printing running totals as `name value` lines, e.g. a query count from "
                "pg_stat_statements; reported per request."
            )
        ),
    ] = None,
    ignore: Annotated[
        list[str] | None,
        Field(
            description=(
                "Regexes for text that changes on every response, such as a page's timing or a "
                'token (`"took_ms": [0-9.]+`). Not counted as a difference between versions.'
            )
        ),
    ] = None,
    repeat: Annotated[int, Field(description=("Rounds (default 5)."))] = DEFAULT_REPEAT,
    port: Annotated[
        int | None, Field(description=("Only if the service can't be told its port; one version."))
    ] = None,
    env: Annotated[dict[str, str] | None, Field(description=("Extra env vars."))] = None,
    top: Annotated[int, Field(description=("Requests to show in detail (default 10)."))] = 10,
    timeout_s: Annotated[float, Field(description=("Stop starting rounds after this."))] = 900.0,
    noise_floor: Annotated[
        float, Field(description=("Min relative change counted significant (default 0.05)."))
    ] = DEFAULT_NOISE_FLOOR,
) -> dict:
    """Measure a running service request by request: CPU per request, which requests cost the
    most, memory, and optionally database cost and behaviour under load. Use it instead of
    `measure` for a web service or API, where one total hides which request is expensive.

    It starts the service on this machine, sends `requests`, and stops it. To check an edit,
    pass the original as `cwd` (e.g. a git worktree) and the edited copy as `cwd_b`: both run
    together and take turns. Negative `change` means B is cheaper. Trust a change only where
    `significant` is true, and check `costlier` and `response_differs` before keeping it.
    Requests under `response_varies_by_itself` were not compared: `response_examples` shows
    what changes, for `ignore`.
    """
    invalid = _validate(
        env=env,
        repeat=repeat,
        warmup=None,
        sample_hz=DEFAULT_SAMPLE_HZ,
        timeout_s=timeout_s,
        noise_floor=noise_floor,
        balanced_band=DEFAULT_BALANCED_BAND,
        rho_gb_per_vcpu=DEFAULT_RHO_GB_PER_VCPU,
        p_max_w=None,
        p_idle_w=None,
        pin_cores=None,
        language=None,
        units=None,
    )
    bad: dict[str, str] = dict(invalid["invalid"]) if invalid else {}
    if not isinstance(command, str) or not command.strip():
        bad["command"] = "must start the service"
    dirs = [cwd or os.getcwd(), *([cwd_b] if cwd_b is not None else [])]
    for name, d in zip(("cwd", "cwd_b"), dirs, strict=False):
        if not isinstance(d, str) or not Path(d).is_dir():
            bad[name] = "must be an existing directory"
    if not isinstance(ready, str) or not ready.startswith("/"):
        bad["ready"] = "must be a path starting with /"
    if port is not None and (not _integral(port) or not 1 <= port <= 65535):
        bad["port"] = "must be in 1..65535"
    elif port is not None and cwd_b is not None:
        bad["port"] = "two versions run together and need a port each: use {port} or $PORT"
    if not _integral(top) or top < 1:
        bad["top"] = "must be an integer >= 1"
    patterns = []
    for text in ignore or []:
        try:
            patterns.append(re.compile(text.encode()))
        except re.error as e:
            bad["ignore"] = f"{text!r} is not a valid regex: {e}"
            continue
        if patterns[-1].fullmatch(b""):
            bad["ignore"] = f"{text!r} also matches no text at all; make it more exact"
    if bad:
        return {
            "error": "invalid_input",
            "invalid": bad,
            "message": "; ".join(f"{k}: {v}" for k, v in sorted(bad.items())),
        }
    full_env = {**os.environ, **(env or {})}
    try:
        wanted = service.load_requests(requests, Path(dirs[0]), full_env)
        result = service.measure(
            command,
            [str(Path(d).resolve()) for d in dirs],
            wanted,
            full_env,
            service.Options(
                repeat=int(repeat),
                ready=ready,
                timeout_s=float(timeout_s),
                noise_floor=float(noise_floor),
                port=port,
                load=load,
                db_process=db_process,
                counters=counters,
                top=int(top),
                ignore=patterns,
            ),
        )
    except service.ServiceError as e:
        return {"error": e.code, "message": str(e), **e.extra}
    head = {"schema_version": SCHEMA_VERSION, "tool": "measure_service"}
    sides = {"cwd": dirs[0]} if cwd_b is None else {"a": dirs[0], "b": dirs[1]}
    return {**head, **sides, **result}


def _per_unit(metrics: dict, units: float) -> dict:
    """The run's cost divided over the items it handled. Includes start-up."""
    out: dict = {"units": units}
    cpu, mi = metrics.get("ET_cpu_s"), metrics.get("MI_byte_seconds")
    if cpu:
        out["cpu_ms"] = 1000 * cpu / units
        out["units_per_cpu_second"] = units / cpu
    if mi:
        out["gb_seconds"] = mi / 1024**3 / units
    return out


def compare(
    cwd_a: Annotated[str, Field(description=("Side A's working directory (e.g. the old tree)."))],
    cwd_b: Annotated[str, Field(description=("Side B's working directory (e.g. the new tree)."))],
    command: Annotated[
        str | None,
        Field(description=("Command run on both sides. Default: A's detected test command.")),
    ] = None,
    command_b: Annotated[
        str | None,
        Field(description=("A different command for side B only (then the workloads differ).")),
    ] = None,
    repeat: Annotated[
        int,
        Field(description=("Measured rounds; each runs A and B once (default 5).")),
    ] = DEFAULT_REPEAT,
    warmup: Annotated[
        int | None,
        Field(description=("Discarded leading rounds. None = adapter default.")),
    ] = None,
    timeout_s: Annotated[float, Field(description=("Per-run timeout, seconds."))] = 600.0,
    env: Annotated[
        dict[str, str] | None, Field(description=("Extra env vars for both sides."))
    ] = None,
    noise_floor: Annotated[
        float, Field(description=("Min relative change counted significant (default 0.05)."))
    ] = DEFAULT_NOISE_FLOOR,
    io: Annotated[bool, Field(description=("Also sample IO per side."))] = False,
    units: Annotated[
        float | None, Field(description=("Items one run handles; adds cost per item."))
    ] = None,
) -> dict:
    """Compare two versions that both exist now, such as two checkouts: run A and B in
    alternating order and report B's `change` against A for CPU, wall time, peak memory and
    GB-seconds. Negative means B is cheaper, positive means B is costlier (the opposite sign
    to `measure`'s savings); -0.2 is 20% less. Trust a change only where `significant` is
    true. Reads and writes no baseline. To track edits to one version, use `measure`.
    """
    invalid = _validate(
        env=env,
        repeat=repeat,
        warmup=warmup,
        sample_hz=DEFAULT_SAMPLE_HZ,
        timeout_s=timeout_s,
        noise_floor=noise_floor,
        balanced_band=DEFAULT_BALANCED_BAND,
        rho_gb_per_vcpu=DEFAULT_RHO_GB_PER_VCPU,
        p_max_w=None,
        p_idle_w=None,
        pin_cores=None,
        language=None,
        units=units,
    )
    bad_dirs = {
        name: "must be an existing directory"
        for name, d in (("cwd_a", cwd_a), ("cwd_b", cwd_b))
        if not isinstance(d, str) or not d or not Path(d).is_dir()
    }
    if bad_dirs:
        invalid = invalid or {"error": "invalid_input", "invalid": {}}
        invalid["invalid"].update(bad_dirs)
        invalid["message"] = "; ".join(f"{k}: {v}" for k, v in sorted(invalid["invalid"].items()))
    if invalid is not None:
        return invalid

    repeat = int(repeat)
    command = command.strip() if command else None
    command_b = command_b.strip() if command_b else None
    adapter = resolve_adapter(None, cwd_a)
    if not command:
        command = adapter.default_test_command(cwd_a) if adapter else None
        if not command:
            return {
                "error": "no_command",
                "message": "No command was given and none could be inferred from cwd_a.",
            }
    cmd_b = command_b or command
    warmup_runs = warmup if warmup is not None else (adapter.warmup_runs if adapter else 0)
    warmup_runs = max(0, int(warmup_runs))
    plan = plan_isolation("none")

    runs_a: list[RunResult] = []
    runs_b: list[RunResult] = []
    for i in range(warmup_runs + repeat):
        # Alternate who goes first, so a drift or a warm cache favours neither side.
        order = (("a", command, cwd_a), ("b", cmd_b, cwd_b))
        for side, cmd, cwd in order if i % 2 == 0 else reversed(order):
            result = run_and_measure(
                cmd,
                cwd=cwd,
                sample_hz=DEFAULT_SAMPLE_HZ,
                timeout_s=timeout_s,
                plan=plan,
                env=env,
                io=io,
            )
            (runs_a if side == "a" else runs_b).append(result)
    a = Side(runs_a[warmup_runs:])
    b = Side(runs_b[warmup_runs:])

    machine = probe_environment()

    def describe(side: Side, cmd: str, cwd: str) -> dict:
        out: dict = {
            "command": cmd,
            "cwd": cwd,
            "runs_passed": side.runs_passed,
            "runs_failed": side.runs_failed,
        }
        if side.runs_failed:
            failed = next(r for r in side.runs if not r.passed)
            out["exit_code"] = failed.exit_code
            if failed.stderr:
                out["stderr_tail"] = failed.stderr[-1500:]
            elif failed.stdout:
                out["stdout_tail"] = failed.stdout[-1500:]
        if side.metrics is None:
            return out
        out["metrics"] = drop_untrusted(side.metrics.as_dict(), side.untrusted)
        if units:
            out["per_unit"] = _per_unit(out["metrics"], units)
        out["spread_cv"] = {f: s.cv for f, s in side.stats.items() if f not in side.untrusted}
        out["cpu_accounting"] = side.cpu_accounting
        out["min_sample_count"] = side.min_samples
        out["resolution_limited"] = side.resolution_limited
        rep = side.representative()
        # Both are read off the sampled tree, so what blinds the sampler blinds them too.
        blind = next(
            (
                r
                for r in side.untrusted.values()
                if r in (TREE_UNREADABLE_REASON, NO_SAMPLES_REASON)
            ),
            None,
        )
        if blind is None:
            energy = compute_energy(rep.samples, side.metrics, machine)
            wh = energy.energy_kwh * 1000.0 if energy.energy_kwh is not None else None
            out["energy_wh"], out["energy_confidence"] = wh, energy.confidence
        else:
            out["energy_wh"], out["energy_confidence"] = None, "unavailable"
        if io:
            measures = (
                compute_io(rep.samples, side.metrics, rep.io_scope) if blind is None else None
            ) or io_unavailable(blind or rep.io_unavailable_reason or NO_SAMPLES_REASON)
            out["io"] = measures.as_dict()
        return out

    report: dict = {
        "schema_version": SCHEMA_VERSION,
        "tool": "compare",
        "order": "interleaved, alternating (A B, B A, ...)",
        "repeat": repeat,
        "warmup_runs": warmup_runs,
        "a": describe(a, command, cwd_a),
        "b": describe(b, cmd_b, cwd_b),
        "workload_differs": cmd_b != command,
    }
    failed_sides = [s for s, side in (("a", a), ("b", b)) if side.runs_failed]
    if failed_sides:
        report["comparable"] = False
        report["not_comparable_reason"] = "run_failed_" + "_".join(failed_sides)
        report["summary"] = (
            "Not compared: "
            + " and ".join(
                f"side {s.upper()} failed in {side.runs_failed} of {repeat} runs"
                for s, side in (("a", a), ("b", b))
                if side.runs_failed
            )
            + ". Figures for a side are from its passing runs, and are no evidence that it is"
            " safe to keep."
        )
        return report
    changes, withheld = compare_sides(a, b, noise_floor)
    report["comparable"] = True
    report["changes"] = changes
    if withheld:
        report["withheld"] = withheld
    report["summary"] = _compare_summary(changes, withheld, cmd_b != command, cwd_a == cwd_b)
    return report


_COMPARE_NAMES = {
    "ET_cpu_s": "CPU",
    "ET_wall_s": "wall time",
    "MP_bytes": "peak memory",
    "MI_byte_seconds": "memory integral",
}


def _compare_summary(changes: dict, withheld: dict, workload_differs: bool, same_dir: bool) -> str:
    parts = []
    for f in ("ET_cpu_s", "ET_wall_s", "MP_bytes", "MI_byte_seconds"):
        if f in withheld:
            parts.append(f"{_COMPARE_NAMES[f]} withheld ({withheld[f]})")
            continue
        c = changes.get(f)
        if not c or c["change"] is None:
            continue
        pct = f"{c['change'] * 100:+.1f}%"
        agree = f"B lower in {c['b_lower']}/{c['rounds']} rounds"
        if c.get("reason"):
            verdict = "too few samples to trust"
        elif c["significant"]:
            verdict = "significant"
        elif c["exceeds_noise"]:
            verdict = "above the noise floor but the rounds disagree"
        else:
            verdict = f"within noise (floor {c['noise_floor'] * 100:.1f}%)"
        parts.append(f"{_COMPARE_NAMES[f]} {pct}, {verdict}; {agree}")
    text = "B vs. A: " + "; ".join(parts) + "."
    if workload_differs:
        text += (
            " The two sides ran different commands, so part of any change is the change"
            " of workload, not of efficiency."
        )
    elif same_dir:
        text += " Both sides are the same command in the same directory: an A/A noise check."
    return text


def get_baseline(
    label: Annotated[str, Field(description=("Baseline label to look up."))] = "default",
    cwd: Annotated[
        str | None, Field(description=("Project dir whose baselines to read. Defaults to CWD."))
    ] = None,
) -> dict:
    """Return the stored baseline snapshot for ``label``, or an empty object if none.

    Includes the ``context`` fingerprint of what produced the anchor, which is how a
    ``baseline.context_changed`` flag becomes actionable: it names the command the
    anchor was captured for, so the caller can tell "I changed the test selection"
    from "I moved to a different machine" without guessing.
    """
    snap = _store(cwd).get(label)
    if snap is None:
        return {"label": label, "exists": False}
    out = snap.to_json()
    if out.get("context"):
        out["context"] = _with_hashed_env(out["context"])  # an old file may hold the values
    return out


def reset_baseline(
    label: Annotated[str, Field(description=("Baseline label to drop."))] = "default",
    cwd: Annotated[
        str | None, Field(description=("Project dir whose baseline to drop. Defaults to CWD."))
    ] = None,
) -> dict:
    """Delete the baseline for ``label`` (and its run history). Next ``measure`` re-anchors."""
    removed = _store(cwd).reset(label)
    history_removed = _history(cwd).reset(label)
    return {"label": label, "removed": removed, "history_removed": history_removed}


def list_baselines(
    cwd: Annotated[
        str | None, Field(description=("Project dir whose baselines to list. Defaults to CWD."))
    ] = None,
) -> dict:
    """List every label that currently has a baseline snapshot."""
    return {"labels": _store(cwd).list_labels()}


def detect_language(
    cwd: Annotated[
        str | None, Field(description=("Project dir to inspect. Defaults to CWD."))
    ] = None,
) -> dict:
    """Detect the project's language from marker files and show its default command.

    Read-only helper: returns the matched adapter, the command ``measure`` would
    run by default, and how many warmup runs it would discard. ``detected`` is
    ``false`` when no known language is recognized.
    """
    root = cwd or os.getcwd()
    adapter = detect_adapter(root)
    if adapter is None:
        return {"detected": False, "cwd": root}
    return {
        "detected": True,
        "cwd": root,
        "language": adapter.name,
        "display": adapter.display,
        "default_command": adapter.default_test_command(root),
        "warmup_runs": adapter.warmup_runs,
        "notes": adapter.notes,
    }


# --- wire boundary -----------------------------------------------------------
#
# Implementations above return dicts: tests and in-process callers read them
# directly, and the shape is the METRICS.md reporting contract. What crosses the
# wire is a *string* of the same JSON, because FastMCP serializes non-str results
# with `indent=2` — measured at 25% of every response being whitespace — while a
# str result passes through verbatim (mcp func_metadata `_convert_to_content`).
# The boundary also rounds floats to 4 significant figures: we emitted
# `"ET_wall_s": 0.06342612497974187` when cv is ~1e-3 at best, so digits past the
# fourth describe the noise, not the measurement .


def _round_floats(value, sig: int = 4):
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return float(f"{value:.{sig}g}")
    if isinstance(value, dict):
        return {k: _round_floats(v, sig) for k, v in value.items()}
    if isinstance(value, list):
        return [_round_floats(v, sig) for v in value]
    return value


def _wire(result: dict) -> str:
    return json.dumps(_round_floats(result), separators=(",", ":"), ensure_ascii=False)


def _wire_tool(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return _wire(fn(*args, **kwargs))

    return wrapper


def _reads(title: str) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )


def _runs_a_command(title: str) -> ToolAnnotations:
    # The command is the caller's and can do anything they could do themselves, so
    # the hints describe that worst case rather than a typical test suite.
    return ToolAnnotations(
        title=title,
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    )


_TOOLS = (
    (measure, _runs_a_command("Measure a command")),
    (compare, _runs_a_command("Compare two versions")),
    (measure_service, _runs_a_command("Measure a service")),
    (get_baseline, _reads("Read a baseline")),
    (
        reset_baseline,
        ToolAnnotations(
            title="Delete a baseline",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=True,
            openWorldHint=False,
        ),
    ),
    (list_baselines, _reads("List baselines")),
    (detect_language, _reads("Detect language and test command")),
)

for _impl, _hints in _TOOLS:
    mcp.tool(name=_impl.__name__, annotations=_hints)(_wire_tool(_impl))


def _strip_schema_titles(schema) -> None:
    """Remove pydantic's auto-generated `title` keys from tool input schemas.

    `"title": "Rho Gb Per Vcpu"` repeats the parameter name in prose case for
    every parameter — 148 static tokens across the five tools saying nothing the
    key beside them doesn't. Reaches into the tool manager because the SDK offers
    no schema hook; guarded so an SDK layout change degrades to paying the tokens
    again rather than failing the server.
    """
    if isinstance(schema, dict):
        schema.pop("title", None)
        for value in schema.values():
            _strip_schema_titles(value)
    elif isinstance(schema, list):
        for value in schema:
            _strip_schema_titles(value)


try:
    for _tool in mcp._tool_manager.list_tools():  # noqa: SLF001 — no public hook
        _strip_schema_titles(_tool.parameters)
except AttributeError:  # pragma: no cover — SDK internals moved; tokens > crash
    pass


def _run_cli(args: argparse.Namespace, command: str | None) -> int:
    """`code-performance measure|compare|service`: the same tools from a shell, one JSON report out.

    For an agent that finds the package mid-session, when its client has already fixed the
    list of MCP servers. Baselines are shared with the server, so a label anchored here
    carries over.
    """
    if args.tool == "service":
        report = measure_service(
            command=command or "",
            # A shell user means a path from where they are, not from the service's directory.
            requests=os.path.abspath(args.requests),
            cwd=args.dir_a,
            cwd_b=args.dir_b,
            ready=args.ready,
            load=args.load,
            db_process=args.db_process,
            counters=args.counters,
            ignore=args.ignore,
            repeat=args.repeat,
            port=args.port,
            top=args.top,
        )
        print(_wire(report))
        return 0 if report.get("passed") is True else 1
    options = {"command": command, "repeat": args.repeat, "io": args.io, "units": args.units}
    if args.tool == "measure":
        report = measure(label=args.label, cwd=args.cwd, **options)
        ok = report.get("passed") is True
    else:
        report = compare(cwd_a=args.cwd_a, cwd_b=args.cwd_b, **options)
        ok = report.get("comparable") is True
    print(_wire(report))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    """Console-script entry: the stdio server, one measurement from a shell, or `setup`."""
    argv = list(sys.argv[1:] if argv is None else argv)
    command = None
    if "--" in argv:  # everything after it is the command to measure
        at = argv.index("--")
        argv, rest = argv[:at], argv[at + 1 :]
        # One argument is a shell command line as written; several are its words.
        command = (rest[0] if len(rest) == 1 else shlex.join(rest)) if rest else None

    parser = argparse.ArgumentParser(
        prog="code-performance",
        description="Measure what code costs to run. With no arguments, starts the MCP server.",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio"],
        default="stdio",
        help="MCP transport (only stdio is supported).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    tools = parser.add_subparsers(dest="tool", metavar="{measure,compare,service,setup}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repeat", type=int, default=DEFAULT_REPEAT, help="measured runs")
    common.add_argument("--io", action="store_true", help="also sample IO (Linux)")
    common.add_argument("--units", type=float, help="items one run handles: adds cost per item")
    m = tools.add_parser(
        "measure",
        parents=[common],
        usage="code-performance measure [options] -- COMMAND",
        help="measure a command and print the report as JSON",
    )
    m.add_argument("--label", default="default", help="baseline name")
    m.add_argument("--cwd", help="directory to run in (default: here)")
    c = tools.add_parser(
        "compare",
        parents=[common],
        usage="code-performance compare [options] DIR_A DIR_B -- COMMAND",
        help="compare two directories and print the report as JSON",
    )
    c.add_argument("cwd_a", metavar="DIR_A", help="the original")
    c.add_argument("cwd_b", metavar="DIR_B", help="the new version")
    v = tools.add_parser(
        "service",
        usage="code-performance service --requests FILE [options] [DIR_A [DIR_B]] -- START_COMMAND",
        help="measure a web service request by request, or compare two versions of it",
        description="Starts the service on this machine, sends the requests and stops it. "
        "START_COMMAND must keep it in the foreground, listening on {port} or $PORT.",
    )
    v.add_argument("dir_a", nargs="?", metavar="DIR_A", help="its directory (default: here)")
    v.add_argument("dir_b", nargs="?", metavar="DIR_B", help="a second version to compare")
    v.add_argument("--requests", required=True, help="file: JSON, or lines like GET /path")
    v.add_argument("--ready", default="/", help="path polled until it answers")
    v.add_argument("--load", action="store_true", help="also find the most requests per second")
    v.add_argument("--db-process", help="local database to charge CPU for: name or PID")
    v.add_argument("--counters", help="command printing running totals as `name value` lines")
    v.add_argument(
        "--ignore",
        action="append",
        metavar="REGEX",
        help="text that changes on every response, such as a timing; repeatable",
    )
    v.add_argument("--repeat", type=int, default=DEFAULT_REPEAT, help="rounds")
    v.add_argument("--port", type=int, help="if the service can't be told its port")
    v.add_argument("--top", type=int, default=10, help="requests to show in detail")
    s = tools.add_parser(
        "setup",
        help="add a note to this project's AGENTS.md or CLAUDE.md, after asking",
        description="Add a short note to the project's AGENTS.md or CLAUDE.md, so that coding "
        "agents measure before claiming a speedup. Shows the change and writes nothing until "
        "you agree.",
    )
    s.add_argument("--yes", action="store_true", help="the user has agreed: write the change")
    s.add_argument("--remove", action="store_true", help="take the note out again")
    s.add_argument("--cwd", help="project directory (default: the repository you are in)")
    args = parser.parse_args(argv)
    stop_commands_on_signals()
    if args.tool == "setup":
        if command is not None:
            parser.error("`setup` doesn't take a command")
        return setup_note.run(args.cwd, yes=args.yes, remove=args.remove)
    if args.tool:
        return _run_cli(args, command)
    if command is not None:
        parser.error("a command needs `measure`, `compare` or `service` before it")
    mcp.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
