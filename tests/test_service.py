"""`measure_service`: cost per request, on small services started for real."""

import json
import os
import socket
import subprocess
import sys
import textwrap
import time

import psutil
import pytest

from code_performance.core import service
from code_performance.server import compare, main, measure, measure_service

APP = """
import json, os, socket, socketserver, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MID = 20000
CACHING = False
CACHE = set()

def burn(n):
    return sum(i * i for i in range(n))

def ask_db(n):
    with socket.create_connection(("127.0.0.1", int(os.environ["DB_PORT"]))) as s:
        s.sendall(b"%d\\n" % n)
        s.recv(10)

class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    count = 0
    def log_message(self, *a):
        pass
    def reply(self, code, out):
        self.send_response(code)
        if code == 302:
            self.send_header("Location", "/login?next=/private")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)
    def do_GET(self):
        p, code, body = self.path, 200, "ok"
        if p == "/mid": burn(MID)
        elif p == "/slow": burn(60000)
        elif p == "/wait": time.sleep(0.02)
        elif p == "/db": ask_db(20000)
        elif p == "/crash": os._exit(3)
        elif p == "/varies":
            H.count += 1
            body = str(H.count)
        elif p.startswith("/item/"):
            n = int(p.split("/")[2])
            if n not in CACHE: burn(MID)
            if CACHING: CACHE.add(n)
            code, body = (404, "none") if n > 5000 else (200, f"item {n} took {time.time()} s")
        elif p == "/self": body = f"http://localhost:{self.server.server_port}/"
        elif p == "/private":
            code, body = 302, ""
        elif p != "/": code, body = 404, "no such page"
        self.reply(code, body.encode())
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        good = self.headers.get("X-Key") == "s3cret-value"
        self.reply(200 if good else 401, b"")

class Server(ThreadingHTTPServer):
    def server_bind(self):
        # The stock one looks up this machine's name, which took 35 s on GitHub's Macs.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

Server(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""
DB = """
import socketserver, sys, threading
class H(socketserver.StreamRequestHandler):
    def handle(self):
        n = int(self.rfile.readline())
        sum(i * i for i in range(n))
        H.calls += 1
        open(sys.argv[2], "w").write(f"queries {H.calls}\\n")
        self.wfile.write(b"done")
H.calls = 0
socketserver.TCPServer.allow_reuse_address = True
open(sys.argv[2], "w").write("queries 0\\n")
socketserver.TCPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""
START = f"{sys.executable} app.py {{port}}"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(service, "BATCH_CPU_S", 0.03)


@pytest.fixture
def app(tmp_path):
    def make(name="a", **edits):
        d = tmp_path / name
        d.mkdir()
        text = APP
        for old, new in edits.values():
            assert old in text
            text = text.replace(old, new)
        (d / "app.py").write_text(text)
        return str(d)

    return make


def by_name(report):
    return {r["name"]: r for r in report["requests"]}


def test_ranks_requests_by_what_they_cost_the_whole(app):
    here = app()
    r = measure_service(
        START, ["/mid", "GET /slow", {"path": "/", "name": "home", "weight": 98}], cwd=here
    )
    assert r["passed"] is True, r
    rows = by_name(r)
    # More work per request, whatever the traffic; the shares follow the weights.
    assert rows["GET /slow"]["cpu_ms"] > 2 * rows["GET /mid"]["cpu_ms"] > 0
    assert sum(x["share_of_cpu"] for x in r["requests"]) == pytest.approx(1)
    shares = [x["share_of_cpu"] for x in r["requests"]]
    assert shares == sorted(shares, reverse=True)
    mix = (
        rows["GET /slow"]["cpu_ms"] + rows["GET /mid"]["cpu_ms"] + 98 * rows["home"]["cpu_ms"]
    ) / 100
    assert r["per_1000_requests"]["cpu_s"] == pytest.approx(mix, rel=0.2)
    assert r["memory"]["peak_bytes"] >= r["memory"]["after_warmup_bytes"] > 1e6


def test_finds_the_one_request_that_changed_and_only_that_one(app):
    a, b = app("a"), app("b", edit=("MID = 20000", "MID = 10000"))
    r = measure_service(START, ["/mid", "/slow", "/self"], cwd=a, cwd_b=b)
    assert r["passed"] is True, r
    assert r["cheaper"] == ["GET /mid"] and r["costlier"] == []
    assert by_name(r)["GET /mid"]["cpu_ms"]["change"] < -0.2
    # /self prints its own port, which differs by design and is not a changed answer.
    assert r["response_differs"] == []


def test_housekeeping_that_lands_on_one_request_is_not_that_requests_cost(app):
    # Like a garbage collector: every 150th request, whichever it is, pays for a big job. The
    # versions do the same work, but B's job falls on other requests than A's.
    def housekeeping(start):
        return {
            "one": ("MID = 20000", f"MID = 20000; SEEN = [{start}]"),
            "two": (
                "        p, code",
                "        SEEN[0] += 1; SEEN[0] % 150 or burn(1500000)\n        p, code",
            ),
        }

    a, b = app("a", **housekeeping(0)), app("b", **housekeeping(75))
    # The job costs more than a whole batch, so now and then it still tips a request over. That
    # is a known limit (README), and a second run is the advice given there.
    for _ in range(2):
        r = measure_service(START, ["/mid", "/slow", "/self"], cwd=a, cwd_b=b)
        if not r["cheaper"] and not r["costlier"]:
            break
    assert (r["cheaper"], r["costlier"]) == ([], []), r["requests"]


def test_replies_on_a_reused_connection_are_not_held_up(app):
    # Linux adds 40 ms to each otherwise, which leaves batches too short to time.
    r = measure_service(START, ["/"], cwd=app(), repeat=2)
    assert by_name(r)["GET /"]["latency_ms"] < 20


def test_a_comparison_starts_both_versions_afresh_every_round(app):
    note = ("MID = 20000", "MID = 20000; open('starts', 'a').write('x')")
    a, b = app("a", e=note), app("b", e=note)
    measure_service(START, ["/"], cwd=a, cwd_b=b, repeat=3)
    assert [os.path.getsize(f"{d}/starts") for d in (a, b)] == [3, 3]


def test_a_costlier_request_and_a_changed_answer_are_named(app):
    a = app("a")
    b = app("b", one=("MID = 20000", "MID = 40000"), two=('body = f"http', 'body = f"https'))
    r = measure_service(START, ["/mid", "/self", "/varies"], cwd=a, cwd_b=b)
    assert r["costlier"] == ["GET /mid"]
    assert r["response_differs"] == ["GET /self"]
    assert r["response_varies_by_itself"] == ["GET /varies"]


def test_varied_requests_show_what_a_cache_is_worth_without_repeats(app):
    a, b = app("a"), app("b", edit=("CACHING = False", "CACHING = True"))
    item = {"path": "/item/{id}", "vary": {"id": "1..5000"}, "name": "varied"}
    r = measure_service(START, ["/item/1", item], cwd=a, cwd_b=b, ignore=[r"took [0-9.]+"])
    assert r["passed"] is True, r
    rows = by_name(r)
    assert rows["GET /item/1"]["cpu_ms"]["change"] < -0.5
    assert abs(rows["varied"]["cpu_ms"]["change"]) < 0.15
    assert r["cheaper"] == ["GET /item/1"]
    assert rows["GET /item/1"]["identical_sends"] > 20 and rows["varied"]["identical_sends"] == 1
    # The timing in the text is ignored; what is left is compared, value by value.
    assert r["response_differs"] == [] and "response_varies_by_itself" not in r


def test_a_varied_request_with_a_changed_answer_is_named_and_shown(app):
    a, b = app("a"), app("b", edit=('f"item {n} took', 'f"thing {n} took'))
    item = {"path": "/item/{id}", "vary": {"id": "1..5000"}, "name": "varied"}
    r = measure_service(START, [item], cwd=a, cwd_b=b, repeat=1, ignore=[r"took [0-9.]+"])
    assert r["response_differs"] == ["varied"]
    old, new = r["response_examples"]["varied"]
    assert old.startswith("item ") and new.startswith("thing ")
    # Without `ignore` the clock hides that, and the example says what to ignore.
    r = measure_service(START, [item], cwd=a, cwd_b=b, repeat=1)
    assert r["response_varies_by_itself"] == ["varied"]
    assert all("took" in text for text in r["response_examples"]["varied"])


def test_a_value_that_fails_is_reported_with_the_request(app):
    item = {"path": "/item/{id}", "vary": {"id": [1, 9999]}, "name": "varied"}
    r = measure_service(START, [item, "/"], cwd=app(), repeat=1)
    assert r["passed"] is False
    assert r["failed_requests"]["varied"]["values"] == {"id": 9999}


def test_a_request_that_mostly_waits_is_never_called_significant(app):
    a, b = app("a"), app("b")
    r = measure_service(START, ["/wait"], cwd=a, cwd_b=b, repeat=3)
    row = by_name(r)["GET /wait"]
    assert row["cpu_ms"]["reason"] == "too_small_to_time"
    assert row["cpu_ms"]["significant"] is False
    assert row["latency_ms"]["a"] >= 20


def test_a_failing_request_fails_the_report_and_is_left_out(app):
    r = measure_service(START, ["/mid", "/nope"], cwd=app(), repeat=2)
    assert r["passed"] is False
    assert r["failed_requests"]["GET /nope"] == {"statuses": [404], "answer": "no such page"}
    assert set(by_name(r)) == {"GET /mid"}
    ok = measure_service(START, [{"path": "/nope", "expect": 404}], cwd=str(app("c")), repeat=2)
    assert ok["passed"] is True


def test_a_redirect_to_a_login_page_is_not_the_page(app):
    t0 = time.monotonic()
    r = measure_service(START, ["/private"], cwd=app())
    assert r["passed"] is False
    failed = r["failed_requests"]["GET /private"]
    assert failed == {"statuses": [302], "answer": "/login?next=/private"}
    assert time.monotonic() - t0 < 10  # found by trying once, not after all the rounds


def test_secrets_come_from_the_environment_and_never_reach_the_report(app, monkeypatch):
    monkeypatch.setenv("SVC_KEY", "s3cret-value")
    wanted = {"method": "POST", "path": "/x", "headers": {"X-Key": "${SVC_KEY}"}, "body": {"a": 1}}
    r = measure_service(START, [wanted], cwd=app(), repeat=2)
    assert r["passed"] is True, r
    assert "s3cret" not in json.dumps(r)


@pytest.fixture
def database(tmp_path, monkeypatch):
    port, totals = service.free_port(), tmp_path / "totals"
    (tmp_path / "db.py").write_text(DB)
    proc = subprocess.Popen([sys.executable, str(tmp_path / "db.py"), str(port), str(totals)])
    monkeypatch.setenv("DB_PORT", str(port))
    while not service._listening(port):
        time.sleep(0.05)
    # The readiness probe opened a connection that sent nothing; wait for it to be dropped.
    yield str(proc.pid), f"cat '{totals}'"
    proc.kill()
    proc.wait()


def test_database_work_is_charged_to_the_request_that_caused_it(app, database):
    pid, counters = database
    r = measure_service(
        START, ["/db", "/mid"], cwd=app(), db_process=pid, counters=counters, repeat=3
    )
    assert r["passed"] is True, r
    rows = by_name(r)
    assert rows["GET /db"]["queries"] == pytest.approx(1)
    assert rows["GET /mid"]["queries"] == 0
    assert rows["GET /db"]["database_cpu_ms"] > 0.2
    assert rows["GET /mid"]["database_cpu_ms"] < 0.1 * rows["GET /db"]["database_cpu_ms"]
    assert r["per_1000_requests"]["queries"] == pytest.approx(500)


def test_a_query_more_per_request_is_caught_exactly(app, database):
    _, counters = database
    b = app("b", twice=("ask_db(20000)", "(ask_db(10), ask_db(20000))"))
    r = measure_service(START, ["/db"], cwd=app("a"), cwd_b=b, counters=counters, repeat=3)
    q = by_name(r)["GET /db"]["queries"]
    assert (round(q["a"], 2), round(q["b"], 2), q["significant"]) == (1, 2, True)
    assert r["costlier"] == ["GET /db"]


def test_load_reports_throughput_and_latency(app, monkeypatch):
    monkeypatch.setattr(service, "LOAD_LEVELS", (1, 4))
    monkeypatch.setattr(service.Options, "load_seconds", 0.5, raising=False)
    r = measure_service(START, ["/slow", "/"], cwd=app(), load=True, repeat=2)
    peak = r["load"]["peak"]
    assert peak["requests_per_s"] > 0 and peak["failed"] == 0
    assert peak["p95_ms"] >= peak["p50_ms"] > 0
    assert 0 < peak["service_cores_used"] <= os.cpu_count() + 1
    assert [x["connections"] for x in r["load"]["levels"]] == [1, 4]


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        (
            {"command": f"{sys.executable} -c 'print(\"boom\"); raise SystemExit(3)'"},
            "service_exited",
        ),
        ({"requests": []}, "invalid_requests"),
        ({"requests": ["/a b"]}, "invalid_requests"),
        ({"requests": ["http://example.com/"]}, "invalid_requests"),
        ({"requests": ["/", "/"]}, "invalid_requests"),
        ({"requests": [{"path": "/", "wieght": 2}]}, "invalid_requests"),
        (
            {"requests": [{"path": "/", "headers": {"A": "${NOT_SET_ANYWHERE}"}}]},
            "invalid_requests",
        ),
        ({"requests": "no-such-file.txt"}, "invalid_requests"),
        ({"requests": [{"path": "/{id}", "vary": {"id": "5..1"}}]}, "invalid_requests"),
        ({"requests": [{"path": "/{id}", "vary": {"id": []}}]}, "invalid_requests"),
        ({"requests": [{"path": "/", "vary": {"id": "1..5"}}]}, "invalid_requests"),
        ({"ignore": ["(unclosed"]}, "invalid_input"),
        ({"ignore": [".*"]}, "invalid_input"),
        ({"db_process": "no-such-database"}, "database_not_readable"),
        ({"counters": "echo hello there"}, "counters_failed"),
        ({"requests": ["/", "/crash"]}, "service_exited"),
        ({"cwd_b": "/no/such/dir"}, "invalid_input"),
        ({"port": 0}, "invalid_input"),
        ({"ready": "health"}, "invalid_input"),
    ],
)
def test_what_can_go_wrong_is_a_named_error(app, kwargs, code):
    r = measure_service(
        **{"command": START, "requests": ["/"], "cwd": app(), "repeat": 1, **kwargs}
    )
    assert r["error"] == code, r
    assert r["message"]


SELF = 'elif p == "/self"'
TWO_ITEMS = 'elif p in ("/n/1", "/n/2"): code, body = CODES[p[-1]], "x"\n        '


def test_statuses_swapped_between_two_values_are_a_difference(app):
    def version(name, one, two):
        codes = f"MID = 20000; CODES = {{'1': {one}, '2': {two}}}"
        return app(name, codes=("MID = 20000", codes), items=(SELF, TWO_ITEMS + SELF))

    a, b, same = version("a", 200, 201), version("b", 201, 200), version("same", 200, 201)
    requests = [{"name": "n", "path": "/n/{id}", "vary": {"id": [1, 2]}}]
    r = measure_service(START, requests, cwd=a, cwd_b=b, repeat=1)
    assert r["passed"] is True and r["response_differs"] == ["n"]
    moved = r["status_differs"]["n"]
    assert moved["a"] != moved["b"] and moved["values"]["id"] in (1, 2)
    r = measure_service(START, requests, cwd=a, cwd_b=same, repeat=1)
    assert r["response_differs"] == [] and "status_differs" not in r


@pytest.mark.parametrize(
    "a, b, differs, varies",
    [
        ({1: "200 x", 2: "201 x"}, {1: "201 x", 2: "200 x"}, True, False),
        ({1: "200 x", 2: "201 x"}, {1: "200 x", 2: "201 x"}, False, False),
        ({1: "200 x|200 y"}, {1: "201 x|201 y"}, True, True),  # the text varies as well
        ({1: "200 x|201 x"}, {1: "201 x|200 x"}, False, True),  # unstable in both alike
        ({1: "200 x"}, {1: "200 x|201 x"}, True, False),  # only one version is unstable
        ({1: "200 x"}, {1: "200 y"}, True, False),
    ],
)
def test_status_and_text_are_judged_value_by_value(a, b, differs, varies):
    r = service.Request(name="n", method="GET", path="/n/{id}", vary={"id": [1, 2]})
    sides = []
    for answers in (a, b):
        s = service.Series(batches=[service.Batch(0.01, 0.01, {}, 10, 0.01)] * 3)
        for k in range(2):
            for answer in answers.get(r.values(k)["id"], "").split("|"):
                if answer:
                    s.answered(r, k, int(answer[:3]), answer[4:].encode())
        sides.append({"n": s})
    out = service._figures([r], sides, set(), service.Options())
    assert out["response_differs"] == (["n"] if differs else [])
    assert out.get("response_varies_by_itself", []) == (["n"] if varies else [])


def test_a_port_already_in_use_is_refused_not_measured(app):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        r = measure_service(START, ["/"], cwd=app(), port=s.getsockname()[1])
    assert r["error"] == "port_in_use"


def test_a_service_whose_cpu_is_elsewhere_is_an_error_not_a_zero(app, tmp_path):
    here = app()
    port = service.free_port()
    # Stands for a container: the starter stays in the foreground, the work happens outside.
    detach = textwrap.dedent(f"""
        import subprocess, sys, time
        p = subprocess.Popen([sys.executable, "app.py", "{port}"], start_new_session=True)
        open("pid", "w").write(str(p.pid))
    """)
    (tmp_path / "a" / "detach.py").write_text(detach)
    try:
        r = measure_service(
            f"{sys.executable} detach.py; sleep 60", ["/"], cwd=here, port=port, repeat=1
        )
        assert r["error"] == "no_service_cpu", r
    finally:
        psutil.Process(int((tmp_path / "a" / "pid").read_text())).kill()


def test_nothing_is_left_running(app):
    here = app()
    measure_service(f"{sys.executable} app.py {{port}} & wait", ["/"], cwd=here, repeat=1)
    time.sleep(0.2)
    left = []
    for p in psutil.process_iter():
        try:
            if p.cwd() == os.path.realpath(here):
                left.append(p)
        except (psutil.Error, OSError):
            continue
    assert left == []


def test_request_file_formats(tmp_path):
    lines = tmp_path / "r.txt"
    lines.write_text('# note\nGET /a\n/b\n\n{"path": "/c", "method": "post", "body": {"x": 1}}\n')
    got = service.load_requests("r.txt", tmp_path, {})
    assert [(r.method, r.path) for r in got] == [("GET", "/a"), ("GET", "/b"), ("POST", "/c")]
    assert got[2].headers == {"Content-Type": "application/json"}
    (tmp_path / "r.json").write_text('["/a", {"path": "/b", "weight": 3}]')
    assert [r.weight for r in service.load_requests("r.json", tmp_path, {})] == [1, 3]


def test_values_do_not_repeat_until_all_were_used():
    def one(**kw):
        return service.load_requests([kw], None, {})[0]

    r = one(path="/a/{id}?q={q}", vary={"id": "1..50", "q": ["x y", "b&c", 3]})
    sent = [r.filled(k)[0] for k in range(150)]
    assert len(set(sent)) == r.different == 150 and r.filled(150) == r.filled(0)
    assert "/a/1?q=x%20y" in sent and "/a/50?q=b%26c" in sent
    assert {r.values(k)["id"] > 25 for k in range(4)} == {True, False}  # spread out at once
    r = one(
        path="/s",
        method="POST",
        body={"id": "{id}", "q": "say {q}", "n": "{other}"},
        headers={"X-Id": "{id}"},
        vary={"id": "7..7", "q": ['"hi"']},
    )
    _, headers, body = r.filled(0)
    assert json.loads(body) == {"id": 7, "q": 'say "hi"', "n": "{other}"}
    assert headers["X-Id"] == "7"


def test_varied_rounds_are_judged_by_their_ratio():
    # Each round sent other values, so its cost moved a lot; B was 20% cheaper in every one.
    a = [1.0, 2.0, 1.5, 3.0]
    b = [0.8 * x for x in a]
    assert service.change(a, b, 0.05)["significant"] is False
    assert service.change(a, b, 0.05, varied=True)["significant"] is True


def test_change_needs_size_agreement_and_enough_rounds():
    steady = [1.0, 1.01, 0.99]
    assert service.change(steady, [0.8, 0.81, 0.79], 0.05)["significant"] is True
    assert service.change(steady, [0.98, 0.97, 0.99], 0.05)["significant"] is False  # too small
    assert service.change([1.0, 1.0, 1.0, 1.0], [0.8, 0.8, 0.8, 1.1], 0.05)["significant"] is False
    assert service.change([1.0, 1.0], [0.5, 0.5], 0.05)["significant"] is False  # too few


def test_from_the_shell_the_request_file_is_found_from_here(app, tmp_path, monkeypatch, capsys):
    here = app()
    (tmp_path / "reqs.txt").write_text("GET /mid\n")
    monkeypatch.chdir(tmp_path)
    args = ["service", "--requests", "reqs.txt", "--ignore", "x+", "--repeat", "1", here, "--"]
    assert main([*args, *START.split()]) == 0
    row = json.loads(capsys.readouterr().out)["requests"][0]
    assert row["name"] == "GET /mid"
    assert row["spread"] is None  # one round says nothing about spread


def test_units_give_cost_per_item(tmp_path):
    cmd = f"{sys.executable} -c 'sum(i*i for i in range(2000000))'"
    r = measure(cmd, cwd=str(tmp_path), repeat=1, units=500)
    per = r["per_unit"]
    assert per["cpu_ms"] == pytest.approx(1000 * r["metrics"]["ET_cpu_s"] / 500)
    assert per["units_per_cpu_second"] == pytest.approx(500 / r["metrics"]["ET_cpu_s"])
    c = compare(str(tmp_path), str(tmp_path), cmd, repeat=1, units=500)
    assert c["a"]["per_unit"]["units"] == c["b"]["per_unit"]["units"] == 500
    assert "per_unit" not in measure(cmd, cwd=str(tmp_path), repeat=1, label="x")
    assert measure(cmd, cwd=str(tmp_path), units=0)["error"] == "invalid_input"


def test_a_filled_in_value_cannot_break_the_json_or_show_in_a_path(tmp_path):
    env = {"TOKEN": 'a"b\\c'}
    [r] = service.load_requests([{"path": "/", "body": {"k": ["${TOKEN}"]}}], tmp_path, env)
    assert json.loads(r.filled(0)[2]) == {"k": [env["TOKEN"]]}
    for item in ({"path": "/?t=${TOKEN}"}, {"path": "/", "headers": {"X": "\u2603"}}):
        with pytest.raises(service.ServiceError):
            service.load_requests([item], tmp_path, env)
