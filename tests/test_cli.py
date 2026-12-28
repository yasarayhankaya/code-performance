"""`code-performance measure|compare`: the tools from a shell."""

import asyncio
import json
import sys

import pytest

from code_performance import server

WORK = "sum(i * i for i in range(300_000))"


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(tmp_path / "state"))
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "work.py").write_text(WORK)
    return tmp_path


def _report(capsys):
    return json.loads(capsys.readouterr().out)


def test_measure_anchors_then_reports_savings(project, capsys):
    args = ["measure", "--label", "t", "--cwd", str(project / "a"), "--repeat", "2", "--"]
    args += [sys.executable, "work.py"]
    assert server.main(args) == 0
    assert _report(capsys)["baseline"]["is_baseline_snapshot"] is True
    assert server.main(args) == 0
    assert "savings_ET_cpu" in _report(capsys)["savings"]


def test_measure_exits_nonzero_when_the_command_fails(project, capsys):
    args = ["measure", "--cwd", str(project / "a"), "--repeat", "1", "--"]
    assert server.main([*args, f"{sys.executable} -c 'raise SystemExit(3)'"]) == 1
    assert _report(capsys)["passed"] is False


def test_compare_two_directories(project, capsys):
    args = ["compare", "--repeat", "2", str(project / "a"), str(project / "b"), "--"]
    assert server.main([*args, sys.executable, "work.py"]) == 0
    assert _report(capsys)["comparable"] is True


# Fails the first time it runs in a directory without the file `seen`.
FLAKY = "if [ -f seen ]; then sleep 0.07; else touch seen; exit 7; fi"


def _call(name, **arguments):
    content = asyncio.run(server.mcp.call_tool(name, arguments))
    content = content[0] if isinstance(content, tuple) else content
    return json.loads(content[0].text)


def test_one_failed_run_fails_a_measurement(project, capsys):
    args = ["measure", "--cwd", str(project / "a"), "--repeat", "3", "--", FLAKY]
    assert server.main(args) == 1
    r = _report(capsys)
    assert (r["passed"], r["exit_code"], r["measurement"]["runs_failed"]) == (False, 7, 1)
    assert server.main(args) == 0  # and passing throughout, it passes
    assert _report(capsys)["passed"] is True
    r = _call("measure", command=FLAKY, cwd=str(project / "b"), repeat=3)
    assert (r["passed"], r["exit_code"]) == (False, 7)


@pytest.mark.parametrize("bad", ["a", "b"])
def test_one_failed_run_on_either_side_fails_a_comparison(project, capsys, bad):
    dirs = [str(project / "a"), str(project / "b")]
    (project / ("b" if bad == "a" else "a") / "seen").touch()
    args = ["compare", "--repeat", "3", *dirs, "--", FLAKY]
    assert server.main(args) == 1
    first = _report(capsys)
    (project / bad / "seen").unlink()
    for r in (first, _call("compare", cwd_a=dirs[0], cwd_b=dirs[1], command=FLAKY, repeat=3)):
        assert r["comparable"] is False and "changes" not in r
        assert r["not_comparable_reason"] == f"run_failed_{bad}"
        assert f"side {bad.upper()} failed in 1 of 3 runs" in r["summary"]
        assert (r[bad]["runs_failed"], r[bad]["exit_code"]) == (1, 7)
        assert r[bad]["metrics"]["ET_wall_s"] > 0.05  # the passing runs, to help find out why
    assert server.main(args) == 0


def test_words_with_spaces_stay_one_argument(project, capsys):
    args = ["measure", "--cwd", str(project / "a"), "--repeat", "1", "--"]
    code = "import sys; sys.exit(0 if sys.argv[1] == 'two words' else 1)"
    assert server.main([*args, sys.executable, "-c", code, "two words"]) == 0


def test_a_command_without_a_tool_is_an_error(capsys):
    with pytest.raises(SystemExit) as e:
        server.main(["--", "pytest"])
    assert e.value.code == 2


def test_signs_are_opposite_and_the_descriptions_say_so():
    # A saving is good when positive; a change is good when negative.
    assert "positive is cheaper" in server.measure.__doc__
    assert "Negative means B is cheaper" in server.compare.__doc__
