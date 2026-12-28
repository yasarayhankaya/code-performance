"""Cost of a running service, request by request.

``measure`` and ``compare`` price a whole command. For a service that hides the answer: a
change to one endpoint disappears in the total of all of them. This module starts the
service, sends it a list of requests, and reads the CPU time of its process tree around
each small batch of one request, so every request gets its own figure.

Repeating one request makes any cache look perfect. A request can therefore ``vary``: each
send gets the next of its values.

With two directories, both versions run at the same time on ports of their own and take
turns, request by request, so drift lands on both. Every round starts them afresh, so one
lucky process can't decide the result. A change is ``significant`` only if it
exceeds the noise floor *and* every round agrees on its direction.

Everything is local: requests go to the loopback address only. CPU can't be read from
another machine, and a load test must never be pointed at one.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import math
import os
import random
import re
import signal
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from urllib.parse import quote

import psutil

from .collector import _PROC_ERRORS, cpu_user_system
from .runner import RUNNING, _kill_tree

MAX_REQUESTS = 500
MAX_BATCH = 2000
# Each round sends several short batches of every request and keeps the middle one (see
# `measure`). Together they are the 0.25 s of CPU that a round spends on a request.
PASSES = 5
BATCH_CPU_S = 0.05
MIN_BATCH_CPU_S = 0.02  # below this a figure is too small to judge
MIN_DATABASE_CPU_S = 0.005
MAX_BATCH_WALL_S = 0.4
WARMUP_WALL_S = 2.0
MIN_ROUNDS = 3  # fewer can't show agreement: two agree by chance half the time
COUNTER_FLOOR = 0.01  # counters such as "queries" repeat almost exactly
LOAD_LEVELS = (1, 2, 4, 8, 16, 32, 64)
_REQUEST_TIMEOUT_S = 60.0
_STOP_GRACE_S = 5.0
_VAR = re.compile(r"\$\{(\w+)\}")
_RANGE = re.compile(r"(\d{1,12})\.\.(\d{1,12})")
_TRIED = 3  # different values of a varied request tried before measuring
MAX_EXAMPLES = 5
_MAX_ANSWERS = 1000  # different values whose answers are kept for comparison


class ServiceError(Exception):
    """Nothing could be measured. ``code`` is for programs, the message for the caller."""

    def __init__(self, code: str, message: str, **extra) -> None:
        super().__init__(message)
        self.code, self.extra = code, extra


# ---- requests ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    name: str
    method: str
    path: str
    headers: dict[str, str] = field(default_factory=dict)
    body: str | None = None
    weight: float = 1.0
    expect: int | None = None
    vary: dict[str, range | list] = field(default_factory=dict)
    json_body: bool = False

    @property
    def different(self) -> int:
        """How many different requests this one stands for."""
        return math.prod(map(len, self.vary.values()))

    def values(self, k: int) -> dict:
        """The values of the ``k``-th send. None repeats until all combinations were used, and
        neighbours are far apart, so a short batch isn't all low numbers or all high ones."""
        n = self.different
        step = max(1, int(n * 0.618))
        while math.gcd(step, n) > 1:
            step += 1
        i, out = k * step % n, {}
        for name, choices in self.vary.items():
            i, at = divmod(i, len(choices))
            out[name] = choices[at]
        return out

    def filled(self, k: int) -> tuple[str, dict[str, str], bytes | None]:
        """Path, headers and body of the ``k``-th send."""
        path, headers, body = self.path, self.headers, self.body
        if self.vary:
            values = self.values(k)
            path = _put(path, values, lambda v: quote(str(v), safe=""))
            headers = {name: _put(text, values, str) for name, text in headers.items()}
            if body is not None and self.json_body:
                # "{id}" alone becomes the value itself, so that a number stays a number.
                body = _put(body, values, json.dumps, '"{%s}"')
                body = _put(body, values, lambda v: json.dumps(str(v))[1:-1])
            elif body is not None:
                body = _put(body, values, str)
        return path, headers, body.encode() if body is not None else None

    def ok(self, status: int) -> bool:
        # Not 3xx: a service that wants a login answers with a redirect, and that must not be
        # measured in place of the page.
        return status == self.expect if self.expect is not None else 200 <= status < 300


def _put(text: str, values: dict, how, form: str = "{%s}") -> str:
    for name, value in values.items():
        text = text.replace(form % name, how(value))
    return text


def load_requests(source: str | list, base: Path, env: dict[str, str]) -> list[Request]:
    """Requests from a list, or a file: a JSON list, JSON lines, or lines like `GET /path`."""
    items: list
    if isinstance(source, str):
        path = base / source
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise ServiceError("invalid_requests", f"can't read {path}: {e}") from e
        if text.lstrip().startswith("["):
            try:
                items = json.loads(text)
            except ValueError as e:
                raise ServiceError("invalid_requests", f"{path} is not valid JSON: {e}") from e
        else:
            items = [s for s in map(str.strip, text.splitlines()) if s and not s.startswith("#")]
    else:
        items = source
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_REQUESTS:
        raise ServiceError("invalid_requests", f"give a list of 1 to {MAX_REQUESTS} requests")
    requests = [_parse(item, i, env) for i, item in enumerate(items, 1)]
    names = [r.name for r in requests]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise ServiceError("invalid_requests", f"give these a `name` of their own: {twice[:5]}")
    return requests


def _parse(item, i: int, env: dict[str, str]) -> Request:
    def bad(why: str) -> ServiceError:
        return ServiceError("invalid_requests", f"request {i}: {why}")

    if isinstance(item, str) and item.startswith("{"):
        try:
            item = json.loads(item)
        except ValueError as e:
            raise bad(f"not valid JSON: {e}") from e
    if isinstance(item, str):
        method, _, path = item.rpartition(" ")
        item = {"method": method.strip() or "GET", "path": path}
    if not isinstance(item, dict):
        raise bad("must be an object or a line like `GET /path`")
    unknown = set(item) - {
        *("name", "method", "path", "headers", "body", "weight", "expect", "vary")
    }
    if unknown:
        raise bad(f"unknown keys {sorted(unknown)}")

    def fill(text: str) -> str:
        def value(m: re.Match) -> str:
            if m[1] not in env:
                raise bad(f"environment variable {m[1]} is not set")
            return env[m[1]]

        return _VAR.sub(value, text)

    def fill_all(value):
        if isinstance(value, dict):
            return {fill(k): fill_all(v) for k, v in value.items()}
        if isinstance(value, list):
            return [fill_all(v) for v in value]
        return fill(value) if isinstance(value, str) else value

    method, path = str(item.get("method", "GET")).upper(), item.get("path")
    if not re.fullmatch(r"[A-Z]+", method):
        raise bad("`method` must be a word such as GET")
    if not isinstance(path, str) or not re.fullmatch(r"/[!-~]*", path):
        raise bad("`path` must start with / and contain no spaces (percent-encode them)")
    if _VAR.search(path):
        raise bad("${NAME} works in headers and body only, because paths are in the report")
    headers = item.get("headers") or {}
    if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
        raise bad("`headers` must map names to text")
    headers = {k: fill(v) for k, v in headers.items()}
    if any(c in text for pair in headers.items() for text in pair for c in "\r\n"):
        raise bad("`headers` can't contain line breaks")
    if any(ord(c) > 255 for pair in headers.items() for text in pair for c in text):
        raise bad("`headers` can't contain characters outside Latin-1")
    body = item.get("body")
    json_body = body is not None and not isinstance(body, str)
    if json_body:
        body = json.dumps(fill_all(body))  # filled first, so quotes get escaped
        if not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"
    elif body is not None:
        body = fill(body)
    weight, expect = item.get("weight", 1.0), item.get("expect")
    if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not 0 < weight < 1e12:
        raise bad("`weight` must be a number above 0")
    if expect is not None and (isinstance(expect, bool) or not isinstance(expect, int)):
        raise bad("`expect` must be a status code")
    vary = item.get("vary") or {}
    if not isinstance(vary, dict):
        raise bad("`vary` must map names to values")
    vary = {name: _choices(name, given, bad) for name, given in vary.items()}
    for name, choices in vary.items():
        spot = f"{{{name}}}"
        if not any(spot in text for text in (path, body or "", *headers.values())):
            raise bad(f"`vary` has {name!r}, but {spot} is not in the path, headers or body")
        in_header = any(spot in text for text in headers.values())
        if in_header and not all(re.fullmatch(r"[ -~]*", str(v)) for v in choices[:10_000]):
            raise bad(f"`vary` {name!r}: a header can hold only plain ASCII text")
    return Request(
        name=str(item.get("name") or f"{method} {path}"),
        method=method,
        path=path,
        headers=headers,
        body=body,
        weight=float(weight),
        expect=expect,
        vary=vary,
        json_body=json_body,
    )


def _choices(name, given, bad) -> range | list:
    if isinstance(given, str) and (m := _RANGE.fullmatch(given)) and int(m[1]) <= int(m[2]):
        return range(int(m[1]), int(m[2]) + 1)
    if (
        isinstance(given, list)
        and 1 <= len(given) <= 10_000
        and all(isinstance(v, (str, int, float)) and not isinstance(v, bool) for v in given)
    ):
        return list(dict.fromkeys(given))
    raise bad(f'`vary` {name!r} must be a list of values, or a range of numbers like "1..5000"')


# ---- CPU, memory and counters ------------------------------------------------------------


def _exact_cpu(pid: int) -> float | None:
    """CPU seconds of a process, to the nanosecond, from its own kernel clock (Linux).

    /proc counts in ticks of 10 ms, too coarse for a database that spends 1 ms per request.
    The clock's number is built as the kernel's ``MAKE_PROCESS_CPUCLOCK(pid, CPUCLOCK_SCHED)``.
    """
    try:
        return time.clock_gettime((~pid << 3) | 2)
    except (OSError, OverflowError, ValueError, AttributeError):
        return None


class ProcessCpu:
    """Cumulative CPU seconds of a changing set of processes.

    On Linux a process also reports the CPU of the children it has already waited for, so
    live processes are enough and short-lived children are not lost. Elsewhere the last
    figure seen for each process is kept after it exits; one that starts and exits between
    two reads is missed.
    """

    def __init__(self, processes) -> None:
        self._processes = processes  # () -> iterable of psutil.Process
        self._last: dict[tuple[int, float], float] = {}
        self._lock = threading.Lock()
        self.denied = False
        self.seen = 0
        self.rss = 0

    def read(self) -> float:
        with self._lock:
            live, rss, seen = 0.0, 0, 0
            for p in self._processes():
                try:
                    with p.oneshot():
                        t, own = p.cpu_times(), sum(cpu_user_system(p))
                        rss += p.memory_info().rss
                        key = (p.pid, p.create_time())
                except psutil.AccessDenied:
                    self.denied = True
                    continue
                except PermissionError:
                    self.denied = True
                    continue
                except _PROC_ERRORS:
                    continue
                if psutil.LINUX:
                    exact = _exact_cpu(p.pid)
                    own = exact if exact is not None else own
                seen += 1
                self._last[key] = own
                live += own + getattr(t, "children_user", 0) + getattr(t, "children_system", 0)
            self.rss, self.seen = rss, max(self.seen, seen)
            return live if psutil.LINUX else sum(self._last.values())


def _tree(pid: int):
    def processes():
        try:
            root = psutil.Process(pid)
            return [root, *root.children(recursive=True)]
        except _PROC_ERRORS:
            return []

    return processes


def _matching(which: str):
    """Processes with this PID (and its children), or whose name starts with this text."""
    if which.isdigit():
        return _tree(int(which))

    def processes():
        for p in psutil.process_iter(["name"]):
            if (p.info["name"] or "").lower().startswith(which.lower()):
                yield p

    return processes


def read_counters(command: str, cwd: str, env: dict[str, str]) -> dict[str, float]:
    """Run the caller's command; its output is running totals, one `name value` per line."""
    try:
        done = subprocess.run(  # noqa: S602 — the caller's own command, as in `measure`
            command,
            shell=True,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ServiceError("counters_failed", f"the counters command failed: {e}") from e
    out: dict[str, float] = {}
    for line in done.stdout.splitlines():
        name, _, value = line.strip().rpartition(" ")
        with contextlib.suppress(ValueError):
            out[name.strip() or "count"] = float(value)
    if done.returncode or not out:
        raise ServiceError(
            "counters_failed",
            "the counters command must exit 0 and print running totals, one `name value` per line",
            exit_code=done.returncode,
            stderr_tail=done.stderr[-500:],
        )
    return out


# ---- the service under test --------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _listening(port: int) -> str | None:
    for host in ("127.0.0.1", "::1"):
        with contextlib.suppress(OSError), socket.create_connection((host, port), timeout=0.5):
            return host
    return None


@dataclass
class Reply:
    status: int
    body: bytes
    location: str | None
    seconds: float

    def start(self) -> str:
        """Shown only when the request fails."""
        return self.location or self.body[:200].decode("utf-8", "replace")


class Service:
    """One started copy of the service."""

    def __init__(self, command: str, cwd: str, env: dict[str, str], port: int | None) -> None:
        self.cwd = cwd
        self.port = port or free_port()
        if _listening(self.port):
            raise ServiceError(
                "port_in_use",
                f"something is already listening on port {self.port}; it would be measured instead",
            )
        self.host = "127.0.0.1"
        self.command = command.replace("{port}", str(self.port))
        self._log = tempfile.TemporaryFile()  # noqa: SIM115 — closed in stop()
        self.proc = subprocess.Popen(  # noqa: S602 — the caller's own command, as in `measure`
            self.command,
            shell=True,
            cwd=cwd,
            env={**env, "PORT": str(self.port)},
            stdin=subprocess.DEVNULL,
            stdout=self._log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        RUNNING[self.proc.pid] = lambda: self.stop(grace_s=1.0)
        self.cpu = ProcessCpu(_tree(self.proc.pid))
        self.peak_rss = 0
        self._done = threading.Event()
        self._watcher = threading.Thread(target=self._watch, daemon=True)
        self._watcher.start()

    def _watch(self) -> None:
        while not self._done.wait(0.1):
            self.cpu.read()
            self.peak_rss = max(self.peak_rss, self.cpu.rss)

    def log_tail(self) -> str:
        with contextlib.suppress(OSError, ValueError):
            size = self._log.seek(0, os.SEEK_END)
            self._log.seek(max(0, size - 1500))
            return self._log.read().decode("utf-8", "replace")
        return ""

    def check_alive(self) -> None:
        if self.proc.poll() is not None:
            raise ServiceError(
                "service_exited",
                "the start command exited; it must keep the service in the foreground",
                exit_code=self.proc.returncode,
                cwd=self.cwd,
                output_tail=self.log_tail(),
            )

    def wait_ready(self, path: str, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self.check_alive()
            host = _listening(self.port)
            if host:
                self.host = host
                with contextlib.suppress(OSError, http.client.HTTPException):
                    if self.send(Request("ready", "GET", path)).status < 500:
                        return
            time.sleep(0.1)
        raise ServiceError(
            "not_ready",
            f"no answer below 500 from GET {path} on port {self.port} within {timeout_s:g} s."
            " The service must listen on the port in {port} or $PORT, or on `port`.",
            cwd=self.cwd,
            output_tail=self.log_tail(),
        )

    def connect(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self.host, self.port, timeout=_REQUEST_TIMEOUT_S)

    def send(self, r: Request, conn: http.client.HTTPConnection | None = None, k: int = 0) -> Reply:
        """Send ``r``; if it varies, with its ``k``-th values."""
        own = conn is None
        conn = conn or self.connect()
        path, headers, sent = r.filled(k)
        began = time.perf_counter()
        try:
            headers = {"Host": f"localhost:{self.port}", **headers}
            conn.request(r.method, path, body=sent, headers=headers)
            # Linux delays acknowledgements on a reused connection, and a server that sends the
            # headers and body separately then waits 40 ms per reply. Has to be set per request.
            if hasattr(socket, "TCP_QUICKACK") and conn.sock:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1)
            response = conn.getresponse()
            body = response.read()
        except (OSError, http.client.HTTPException):
            conn.close()  # the next request opens a new connection
            raise
        finally:
            if own:
                conn.close()
        took = time.perf_counter() - began
        return Reply(response.status, body, response.getheader("Location"), took)

    def comparable(self, body: bytes, ignore: list[re.Pattern[bytes]]) -> bytes:
        """The answer without what may differ: this copy's own port, and what the caller said."""
        body = re.sub(rb"(?<=:)%d(?!\d)" % self.port, b"PORT", body)
        for pattern in ignore:
            body = pattern.sub(b"[ignored]", body)
        return body

    def stop(self, grace_s: float = _STOP_GRACE_S) -> None:
        self._done.set()
        self._watcher.join(timeout=2)
        if self.proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(self.proc.pid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=grace_s)
        # Workers can outlive the parent, and the group outlives both.
        with contextlib.suppress(OSError):
            os.killpg(self.proc.pid, signal.SIGKILL)
        _kill_tree(self.proc)
        RUNNING.pop(self.proc.pid, None)
        self._log.close()


# ---- measuring ---------------------------------------------------------------------------


@dataclass
class Batch:
    cpu_s: float  # all per request
    latency_s: float
    extra: dict[str, float]
    n: int = 1
    mean_cpu_s: float = 0.0  # over a round's batches, with whatever housekeeping fell in them


def _middle(batches: list[Batch]) -> Batch:
    """One figure per round from its batches."""
    names = [k for k in batches[0].extra if all(k in b.extra for b in batches)]
    total = sum(b.n for b in batches)
    return Batch(
        cpu_s=median(b.cpu_s for b in batches),
        latency_s=median(b.latency_s for b in batches),
        extra={k: median(b.extra[k] for b in batches) for k in names},
        n=total,
        mean_cpu_s=sum(b.cpu_s * b.n for b in batches) / total,
    )


@dataclass
class Series:
    """Every round of one request on one side."""

    batches: list[Batch] = field(default_factory=list)
    statuses: set[int] = field(default_factory=set)
    # By which of its values was sent; always 0 for a request that doesn't vary.
    digests: dict[int, set[bytes]] = field(default_factory=dict)
    codes: dict[int, set[int]] = field(default_factory=dict)  # statuses, likewise
    size: int = 0
    errors: int = 0
    failed_with: dict = field(default_factory=dict)  # the first values that failed

    def answered(self, r: Request, k: int, status: int, body: bytes) -> None:
        self.statuses.add(status)
        if r.vary and not r.ok(status) and not self.failed_with:
            self.failed_with = r.values(k)
        k %= r.different
        if k in self.digests or len(self.digests) < _MAX_ANSWERS:
            self.codes.setdefault(k, set()).add(status)
            seen = self.digests.setdefault(k, set())
            if len(seen) < 3:
                seen.add(hashlib.sha256(body).digest()[:8])

    def values(self, key: str) -> list[float]:
        if key in ("cpu_s", "latency_s", "mean_cpu_s"):
            return [getattr(b, key) for b in self.batches]
        return [b.extra[key] for b in self.batches if key in b.extra]


def status_change(r: Request, a: Series, b: Series) -> dict | None:
    """Where the versions answer with another status, value by value: ``{values, a, b}``.

    Pooling the statuses of a varied request hides two values that swapped theirs. A status
    that also changes within *both* versions is unstable, not a difference between them.
    """
    unstable = [any(len(c) > 1 for c in s.codes.values()) for s in (a, b)]
    if not all(unstable):
        for k in sorted(a.codes.keys() & b.codes.keys()):
            if a.codes[k] != b.codes[k]:
                where = {"values": r.values(k)} if r.vary else {}
                return {**where, "a": sorted(a.codes[k]), "b": sorted(b.codes[k])}
    if a.statuses != b.statuses:
        return {"a": sorted(a.statuses), "b": sorted(b.statuses)}
    return None


class Meter:
    """Reads everything that is charged to a batch, for one side."""

    def __init__(self, service: Service, database: ProcessCpu | None, counters, ignore=()) -> None:
        self.service, self.database, self.counters = service, database, counters
        self.ignore = ignore
        self.sent: dict[str, int] = {}
        self.overhead: dict[str, float] = {}
        if counters:  # what reading the counters itself adds to them
            first, second, third = counters(), counters(), counters()
            self.overhead = {
                k: min(second[k] - first[k], third[k] - second[k])
                for k in first
                if k in second and k in third
            }

    def batch(
        self,
        r: Request,
        n: int,
        into: Series | None = None,
        wall_s: float = float("inf"),
        k: int = 0,
    ) -> tuple[Batch, float]:
        """Send ``r`` ``n`` times, or for ``wall_s``, from its ``k``-th values on. Returns the
        cost per request, and the CPU of the whole batch."""
        into = into if into is not None else Series()
        latencies = []
        conn = self.service.connect()
        # Order matters: the counters command must not be billed to the database's CPU.
        count0 = self.counters() if self.counters else {}
        if self.counters and self.database:
            time.sleep(0.01)  # let the database finish off the counters command's connection
        db0 = self.database.read() if self.database else 0.0
        cpu0 = self.service.cpu.read()
        began = time.perf_counter()
        try:
            for sent in range(n):
                t0 = time.perf_counter()
                if sent and t0 - began > wall_s:
                    n = sent
                    break
                try:
                    reply = self.service.send(r, conn, k + sent)
                except (OSError, http.client.HTTPException):
                    into.errors += 1
                    self.service.check_alive()
                    continue
                latencies.append(reply.seconds)
                plain = self.service.comparable(reply.body, self.ignore)
                into.answered(r, k + sent, reply.status, plain)
                into.size = len(reply.body)
        finally:
            conn.close()
        self.sent[r.name] = self.sent.get(r.name, 0) + n
        cpu = max(0.0, self.service.cpu.read() - cpu0)
        extra = {}
        if self.database:
            extra["database_cpu_s"] = max(0.0, self.database.read() - db0) / n
        if self.counters:
            for name, value in self.counters().items():
                if name in count0:
                    used = value - count0[name] - self.overhead.get(name, 0.0)
                    extra[name] = max(0.0, used) / n
        done = Batch(cpu / n, median(latencies) if latencies else 0.0, extra, n)
        return done, cpu


def _batch_size(meters: list[Meter], r: Request, target_s: float, take) -> int:
    """How many repeats make a batch long enough to read, the same for every side."""
    n = 1
    while n < MAX_BATCH:
        t0 = time.monotonic()
        k = take(r, n)
        cpu = min(m.batch(r, n, k=k)[1] for m in meters)
        wall = (time.monotonic() - t0) / len(meters)
        if cpu >= target_s or wall >= MAX_BATCH_WALL_S:
            break
        # Aim straight for the target, but never trust one short reading for a big jump.
        grow = min(target_s / cpu if cpu > 0.002 else 8, MAX_BATCH_WALL_S / max(wall, 1e-4), 8)
        n = min(MAX_BATCH, max(n + 1, int(n * grow * 1.1)))
        if grow <= 1.05:
            break
    return n


def spread(values: list[float]) -> float:
    """Typical distance from the median, relative to it (scaled to match a deviation)."""
    m = median(values)
    return 1.4826 * median(abs(v - m) for v in values) / m if m > 0 else 0.0


def change(a: list[float], b: list[float], noise_floor: float, varied: bool = False) -> dict:
    """B against A. Negative is cheaper.

    If the requests ``varied``, rounds differ because they sent different values, but both
    sides sent the same ones. So the noise is how much the ratio moves, not each side."""
    ma, mb = median(a), median(b)
    if ma <= 0:
        return {"change": None if mb > 0 else 0.0, "significant": False}
    rel = mb / ma - 1
    pairs = list(zip(a, b, strict=False))
    if varied and min(a) > 0:
        noise = spread([y / x for x, y in pairs])
    else:
        noise = (spread(a) ** 2 + spread(b) ** 2) ** 0.5
    floor = max(noise_floor, 2 * noise)
    agree = all((y < x) if rel < 0 else (y > x) for x, y in pairs)
    return {
        "change": rel,
        "significant": abs(rel) > floor and agree and len(pairs) >= MIN_ROUNDS,
        "noise_floor": floor,
    }


# ---- behaviour under load ----------------------------------------------------------------


def _load_window(
    service: Service, plan: list[Request], workers: int, seconds: float, window: int
) -> dict:
    """``workers`` connections, each sending its next request as soon as the last is answered.
    ``window`` numbers the windows, so that varied requests go on instead of starting over."""
    stop_at = time.monotonic() + seconds
    lock, latencies, failed = threading.Lock(), [], [0]

    def work(k: int) -> None:
        conn, mine, bad, i = service.connect(), [], 0, k * 7919
        first = window * 10_000_019 + k * 100_003 - i
        while time.monotonic() < stop_at:
            r = plan[i % len(plan)]
            i += 1
            try:
                reply = service.send(r, conn, first + i)
                ok = r.ok(reply.status)
            except (OSError, http.client.HTTPException):
                ok = False
            bad += not ok
            if ok:
                mine.append(reply.seconds)
        conn.close()
        with lock:
            latencies.extend(mine)
            failed[0] += bad

    cpu0, own0, t0 = service.cpu.read(), time.process_time(), time.monotonic()
    threads = [threading.Thread(target=work, args=(k,), daemon=True) for k in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.monotonic() - t0
    cpu, own = service.cpu.read() - cpu0, time.process_time() - own0
    service.check_alive()
    latencies.sort()
    n = len(latencies)
    rps = n / wall
    return {
        "connections": workers,
        "requests_per_s": rps,
        "p50_ms": 1000 * latencies[n // 2] if n else None,
        "p95_ms": 1000 * latencies[min(n - 1, int(n * 0.95))] if n else None,
        "failed": failed[0],
        "service_cores_used": cpu / wall,
        "requests_per_s_per_core": n / cpu if cpu > 0 else None,
        # The sender shares this machine and one interpreter lock; near a full core it, not
        # the service, sets the pace.
        "sender_limited": own / wall > 0.8,
    }


def load_test(services: list[Service], requests: list[Request], seconds: float) -> dict:
    """Raise the number of connections until throughput stops growing, then report the peak."""
    rng = random.Random(1)
    plan = rng.choices(requests, weights=[r.weight for r in requests], k=1000)
    ramps = []
    for s in services:
        levels: list[dict] = []
        for window, workers in enumerate(LOAD_LEVELS, 1):
            level = _load_window(s, plan, workers, seconds, window)
            levels.append(level)
            best = max(x["requests_per_s"] for x in levels[:-1]) if len(levels) > 1 else 0
            flat = level["requests_per_s"] < best * 1.05
            if level["failed"] > 0.01 * (level["requests_per_s"] * seconds + 1) or (
                flat and len(levels) > 2 and levels[-2]["requests_per_s"] < best * 1.05 + 1e-9
            ):
                break
        ramps.append(levels)

    def peak(levels: list[dict]) -> dict:
        clean = [x for x in levels if not x["failed"]] or levels
        top = max(x["requests_per_s"] for x in clean)
        # The fewest connections that already reach it: beyond that only waiting grows.
        return next(x for x in clean if x["requests_per_s"] >= 0.95 * top)

    if len(services) == 1:
        return {"peak": peak(ramps[0]), "levels": ramps[0]}
    workers = max(peak(x)["connections"] for x in ramps)
    rounds: tuple[list, list] = ([], [])
    for i in range(MIN_ROUNDS):
        for k in (0, 1) if i % 2 == 0 else (1, 0):
            window = len(LOAD_LEVELS) + 1 + i
            rounds[k].append(_load_window(services[k], plan, workers, seconds, window))
    out: dict = {"connections": workers}
    for side, runs in zip("ab", rounds, strict=True):
        out[side] = {
            k: median(r[k] for r in runs)
            for k in ("requests_per_s", "p50_ms", "p95_ms", "failed", "service_cores_used")
            if all(r[k] is not None for r in runs)
        }
        out[side]["sender_limited"] = any(r["sender_limited"] for r in runs)
    a, b = ([r["requests_per_s"] for r in runs] for runs in rounds)
    out["requests_per_s_change"] = change(a, b, 0.05)  # here, and only here, positive is better
    return out


# ---- the whole measurement ---------------------------------------------------------------


@dataclass
class Options:
    repeat: int = 5
    warmup: int = 20
    ready: str = "/"
    ready_timeout_s: float = 60.0
    budget_s: float = 120.0
    timeout_s: float = 900.0
    noise_floor: float = 0.05
    port: int | None = None
    load: bool = False
    load_seconds: float = 3.0
    db_process: str | None = None
    counters: str | None = None
    top: int = 10
    ignore: list[re.Pattern[bytes]] = field(default_factory=list)


def measure(
    command: str, cwds: list[str], requests: list[Request], env: dict[str, str], opt: Options
) -> dict:
    """One version: one start, several rounds. Two versions: both start afresh every round.

    A process can settle into a faster or slower state for its whole life (a just-in-time
    compiler's choices, hash seeds, memory layout). Rounds inside one pair of processes all
    repeat that luck and agree with each other: identical Node services once came out 12% apart
    with every round in agreement. Fresh processes make the rounds independent evidence.

    Fresh processes sent the same requests also do their housekeeping at the same moment every
    time. A garbage collection can cost more than the whole batch it lands in, and in NetBox it
    turned a request that was 24% cheaper into one 45% costlier, in most rounds. Two identical
    versions never show this, since both are hit alike. So each side first sends a random number
    of extra requests, the order is shuffled, and a round's figure is the middle one of several
    short batches. What the housekeeping costs is kept in the total, which uses the mean.

    A request that varies gets new values on every send, so a cache can't answer it, and both
    sides get the same values in the same turn.
    """
    deadline = time.monotonic() + opt.timeout_s
    database = _open_database(opt)
    series = [{r.name: Series() for r in requests} for _ in cwds]
    batch_cpu: dict[str, list[float]] = {r.name: [] for r in requests}
    share = opt.budget_s / (len(requests) * len(cwds) * opt.repeat * PASSES)
    rng = random.Random()  # noqa: S311 — spreads the timing, guards nothing
    target = min(BATCH_CPU_S, max(MIN_BATCH_CPU_S, share))
    sizes: dict[str, int] = {}
    memory = [{"after_warmup_bytes": 0, "peak_bytes": 0} for _ in cwds]
    pair = len(cwds) == 2
    rounds, denied, load = 0, False, None
    refused: dict[str, dict] | None = None
    examples: dict[str, list[str]] = {}
    used = {r.name: _TRIED for r in requests}
    repeats: dict[str, float] = {}

    def take(r: Request, n: int) -> int:
        """Where the next ``n`` values of ``r`` start."""
        used[r.name] += n
        return used[r.name] - n

    for start in range(opt.repeat if pair else 1):
        if rounds and time.monotonic() > deadline:
            break
        with _running(command, cwds, env, opt, flip=bool(start % 2)) as services:
            if refused is None:
                refused, examples = _try_once(services, requests, series, opt.ignore)
                requests = [r for r in requests if r.name not in refused]
                if not requests:
                    return {"rounds": 0, "passed": False, "failed_requests": refused}
            meters = [
                Meter(s, database, _counters(opt, cwds[0], env), opt.ignore) for s in services
            ]
            for r in requests:  # caches, connection pools and just-in-time compilers
                n = PASSES * sizes[r.name] if sizes else opt.warmup
                k = take(r, n)
                for m, side in zip(meters, series, strict=True):
                    if r.vary:  # the same values every round: does the answer vary by itself?
                        m.batch(r, 1, side[r.name])
                    m.batch(r, n, wall_s=WARMUP_WALL_S, k=k)
            for s, mem in zip(services, memory, strict=True):
                s.cpu.read()
                mem["after_warmup_bytes"] = max(mem["after_warmup_bytes"], s.cpu.rss)
            if not sizes:
                sizes = {r.name: _batch_size(meters, r, target, take) for r in requests}
            for i in [start] if pair else range(opt.repeat):
                if rounds and time.monotonic() > deadline:
                    break
                for m in meters:
                    for r in rng.sample(requests, min(3, len(requests))):
                        n = rng.randint(1, 2 * sizes[r.name])
                        m.batch(r, n, wall_s=MAX_BATCH_WALL_S, k=take(r, n))
                got: list[dict[str, list[Batch]]] = [{r.name: [] for r in requests} for _ in cwds]
                for turn in range(PASSES):
                    for r in rng.sample(requests, len(requests)):
                        order = list(range(len(services)))
                        n = sizes[r.name]
                        first = take(r, n)
                        for k in order if (i + turn) % 2 == 0 else reversed(order):
                            done, cpu = meters[k].batch(r, n, series[k][r.name], k=first)
                            got[k][r.name].append(done)
                            batch_cpu[r.name].append(cpu)
                for side, batches in zip(series, got, strict=True):
                    for name, those in batches.items():
                        side[name].batches.append(_middle(those))
                rounds += 1
            for r in requests:
                sent = meters[0].sent[r.name]
                repeats[r.name] = sent / min(sent, r.different)
            for s, mem in zip(services, memory, strict=True):
                mem["peak_bytes"] = max(mem["peak_bytes"], s.peak_rss)
            last = rounds == opt.repeat or time.monotonic() > deadline
            if opt.load and last and load is None:
                good = [r for r in requests if r.name not in _failures(requests, series)]
                if good:
                    load = load_test(services, good, opt.load_seconds)
                    for s, mem in zip(services, memory, strict=True):
                        mem["peak_under_load_bytes"] = s.peak_rss
            denied = denied or any(s.cpu.denied for s in services)
    report = _report(requests, series, batch_cpu, rounds, memory, load, denied, refused, opt)
    for row in report.get("requests", []):
        row["identical_sends"] = round(repeats[row["name"]], 1)
    unsure = [*report.get("response_differs", []), *report.get("response_varies_by_itself", [])]
    shown = {name: examples[name] for name in unsure if name in examples}
    if shown:
        report["response_examples"] = dict(list(shown.items())[:MAX_EXAMPLES])
    return report


@contextlib.contextmanager
def _running(command: str, cwds: list[str], env: dict[str, str], opt: Options, flip: bool):
    """The service(s), started, answering, and stopped on the way out whatever happens."""
    services: dict[int, Service] = {}
    try:
        order = list(range(len(cwds)))
        for k in reversed(order) if flip else order:
            services[k] = Service(command, cwds[k], env, opt.port)
        for s in services.values():
            s.wait_ready(opt.ready, opt.ready_timeout_s)
        yield [services[k] for k in order]
    finally:
        for s in services.values():
            s.stop()


def _open_database(opt: Options) -> ProcessCpu | None:
    if not opt.db_process:
        return None
    database = ProcessCpu(_matching(opt.db_process))
    database.read()
    if not database.seen:
        why = "this user may not read its CPU time" if database.denied else "no process matches"
        raise ServiceError("database_not_readable", f"db_process {opt.db_process!r}: {why}")
    return database


def _counters(opt: Options, cwd: str, env: dict[str, str]):
    if not opt.counters:
        return None
    return lambda: read_counters(opt.counters, cwd, env)


def _report(
    requests, series, batch_cpu, rounds, memory, load, denied, refused, opt: Options
) -> dict:
    total = [sum(sum(b.cpu_s for b in s.batches) for s in side.values()) for side in series]
    if min(total) <= 0:
        raise ServiceError(
            "no_service_cpu",
            "the service answered but used no CPU that could be seen. The process that answers"
            " must be started by the command: a container or a background daemon is not.",
        )
    report: dict = {"rounds": rounds}
    if rounds < opt.repeat:
        report["stopped_early"] = "timeout_s"
    failed = {**refused, **_failures(requests, series)}
    good = [r for r in requests if r.name not in failed]
    coarse = {
        r.name
        for r in good
        if median(batch_cpu[r.name]) < MIN_BATCH_CPU_S and len(batch_cpu[r.name]) > 0
    }
    report["passed"] = not failed
    if failed:
        report["failed_requests"] = failed
    if good:
        report.update(_figures(good, series, coarse, opt))
    report["memory"] = memory[0] if len(memory) == 1 else dict(zip("ab", memory, strict=True))
    if load:
        report["load"] = load
    if denied:
        report["cpu_incomplete"] = "some of the service's processes could not be read"
    return report


def _try_once(
    services: list[Service], requests: list[Request], series: list[dict[str, Series]], ignore
) -> tuple[dict[str, dict], dict[str, list[str]]]:
    """Requests that don't work at all, found before any time is spent measuring them; and
    for each whose answers differ, the two texts around the first difference."""
    refused: dict[str, dict] = {}
    examples: dict[str, list[str]] = {}
    for r in requests:
        for k in range(min(_TRIED, r.different)):
            answers = []
            for side, s, seen in zip("ab", services, series, strict=False):
                where: dict = {"side": side} if len(services) == 2 else {}
                if r.vary:
                    where["values"] = r.values(k)
                try:
                    # Twice, to see whether the answer varies by itself.
                    replies = [s.send(r, k=k), s.send(r, k=k)]
                except (OSError, http.client.HTTPException) as e:
                    s.check_alive()
                    refused[r.name] = {**where, "no_answer": str(e) or type(e).__name__}
                    break
                bad = [x for x in replies if not r.ok(x.status)]
                if bad:
                    statuses = sorted({x.status for x in replies})
                    refused[r.name] = {**where, "statuses": statuses, "answer": bad[0].start()}
                    break
                for x in replies:
                    answers.append(s.comparable(x.body, ignore))
                    seen[r.name].answered(r, k, x.status, answers[-1])
            if r.name in refused:
                break
            other = next((x for x in answers if x != answers[0]), None)
            if other is not None and r.name not in examples:
                examples[r.name] = _around_difference(answers[0], other)
    return refused, examples


def _around_difference(a: bytes, b: bytes) -> list[str]:
    at = next(
        (i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(map(len, (a, b)))
    )
    return [x[max(0, at - 40) : at + 40].decode("utf-8", "replace") for x in (a, b)]


def _failures(requests: list[Request], series: list[dict[str, Series]]) -> dict[str, dict]:
    out = {}
    for r in requests:
        for side, by_name in zip("ab", series, strict=False):
            s = by_name[r.name]
            if s.errors or not s.statuses or not all(map(r.ok, s.statuses)):
                where = {"side": side} if len(series) == 2 else {}
                if s.failed_with:
                    where["values"] = s.failed_with
                out[r.name] = {**where, "statuses": sorted(s.statuses), "no_answer": s.errors}
                break
    return out


def _figures(
    requests: list[Request], series: list[dict[str, Series]], coarse: set[str], opt: Options
) -> dict:
    """Per-request rows, most expensive first, and the total for the given traffic mix."""
    weights = {r.name: r.weight for r in requests}
    whole = sum(weights.values())
    extras = sorted({k for s in series[0].values() for b in s.batches for k in b.extra})

    def per_1000(side: dict[str, Series], key: str) -> list[float]:
        """The mix's cost per 1,000 requests, one figure per round."""
        key = "mean_cpu_s" if key == "cpu_s" else key
        columns = [[weights[r.name] * v for v in side[r.name].values(key)] for r in requests]
        return [1000 * sum(row) / whole for row in zip(*columns, strict=False)]

    cost = {r.name: r.weight * median(series[0][r.name].values("cpu_s")) for r in requests}
    ranked = sorted(requests, key=lambda r: -cost[r.name])
    spent = sum(cost.values()) or 1.0
    out: dict = {}

    def label(key: str) -> tuple[str, float]:
        if key == "cpu_s":
            return "cpu_ms", 1000.0
        if key == "database_cpu_s":
            return "database_cpu_ms", 1000.0
        return key, 1.0

    if len(series) == 1:
        side = series[0]
        cpu = median(per_1000(side, "cpu_s"))
        out["per_1000_requests"] = {
            "cpu_s": cpu,
            **{k: median(per_1000(side, k)) for k in extras},
        }
        out["requests_per_cpu_second"] = 1000 / cpu if cpu > 0 else None
        rows = []
        for r in ranked:
            s = side[r.name]
            row = {
                "name": r.name,
                "share_of_cpu": cost[r.name] / spent,
                "cpu_ms": 1000 * median(s.values("cpu_s")),
                "latency_ms": 1000 * median(s.values("latency_s")),
                "bytes": s.size,
                # One round has no spread; zero would read as certainty.
                "spread": spread(s.values("cpu_s")) if len(s.batches) > 1 else None,
            }
            for k in extras:
                name, scale = label(k)
                row[name] = scale * median(s.values(k))
            if r.name in coarse:
                row["too_small_to_time"] = True
            rows.append(row)
        out["requests"] = rows[: opt.top]
        if len(rows) > opt.top:
            out["requests_not_shown"] = len(rows) - opt.top
        return out

    a, b = series
    out["per_1000_requests"] = {}
    for k in ("cpu_s", *extras):
        x, y = per_1000(a, k), per_1000(b, k)
        floor = opt.noise_floor if k.endswith("cpu_s") else COUNTER_FLOOR
        c = change(x, y, floor, varied=any(r.vary for r in requests))
        out["per_1000_requests"][k] = {"a": median(x), "b": median(y), **c}
    rows, cheaper, costlier = [], [], []
    differs, unstable, statuses = [], [], {}
    for r in ranked:
        sa, sb = a[r.name], b[r.name]
        row = {"name": r.name, "share_of_cpu": cost[r.name] / spent}
        verdicts = []
        for k in ("cpu_s", *extras):
            name, scale = label(k)
            x, y = sa.values(k), sb.values(k)
            timed = k.endswith("cpu_s")
            c = change(x, y, opt.noise_floor if timed else COUNTER_FLOOR, bool(r.vary))
            if k == "database_cpu_s":
                n = median(b.n for b in sa.batches) / PASSES
                tiny = n * max(median(x), median(y)) < MIN_DATABASE_CPU_S
            else:
                tiny = timed and r.name in coarse
            if tiny:
                c = {**c, "significant": False, "reason": "too_small_to_time"}
            row[name] = {"a": scale * median(x), "b": scale * median(y), **c}
            if c["significant"]:
                verdicts.append(c["change"] < 0)
        row["latency_ms"] = {
            "a": 1000 * median(sa.values("latency_s")),
            "b": 1000 * median(sb.values("latency_s")),
        }
        if verdicts and all(verdicts):
            cheaper.append(r.name)
        elif verdicts:
            costlier.append(r.name)
        both = [(sa.digests[k], sb.digests[k]) for k in sa.digests.keys() & sb.digests.keys()]
        varies = any(len(x) > 1 or len(y) > 1 for x, y in both)
        moved = status_change(r, sa, sb)
        if moved:
            statuses[r.name] = moved
        if moved or (not varies and any(x != y for x, y in both)):
            differs.append(r.name)
        codes = [*sa.codes.values(), *sb.codes.values()]
        if varies or (not moved and any(len(c) > 1 for c in codes)):
            unstable.append(r.name)
        rows.append(row)
    flagged = {*cheaper, *costlier}
    shown = [x for x in rows if x["name"] in flagged]
    shown += [x for x in rows if x["name"] not in flagged][: max(0, opt.top - len(shown))]
    out.update(cheaper=cheaper, costlier=costlier, response_differs=differs)
    if statuses:
        out["status_differs"] = statuses
    if unstable:
        out["response_varies_by_itself"] = unstable
    out["requests"] = sorted(shown, key=lambda x: -x["share_of_cpu"])
    if len(rows) > len(shown):
        out["requests_not_shown"] = len(rows) - len(shown)
    return out
