"""`code-performance setup`: a note in the project's agent instructions, only with consent."""

import builtins

import pytest

from code_performance import server
from code_performance.setup_note import END, NOTE, START


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    return root


def _setup(*args):
    return server.main(["setup", *args])


def _files(root):
    return sorted(p.name for p in root.iterdir() if p.name != ".git")


def test_without_consent_it_only_shows_the_change(repo, capsys):
    (repo / "CLAUDE.md").write_text("# Rules\n")
    assert _setup() == 0
    out = capsys.readouterr().out
    assert "add the note to" in out and NOTE in out
    assert "Nothing has been changed" in out and "ask first" in out
    assert (repo / "CLAUDE.md").read_text() == "# Rules\n"


@pytest.mark.parametrize("answer, written", [("y", True), ("", False), ("n", False), (None, False)])
def test_a_person_at_a_terminal_is_asked(repo, monkeypatch, answer, written):
    def reply(_prompt):
        if answer is None:
            raise EOFError
        return answer

    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    monkeypatch.setattr(builtins, "input", reply)
    assert _setup() == 0
    assert (repo / "AGENTS.md").exists() is written


def test_creates_agents_md_at_the_repository_root(repo, monkeypatch):
    (repo / "src").mkdir()
    monkeypatch.chdir(repo / "src")
    assert _setup("--yes") == 0
    assert (repo / "AGENTS.md").read_text() == NOTE
    assert not list((repo / "src").iterdir())


def test_cwd_is_used_exactly(repo):
    (repo / "pkg").mkdir()
    assert _setup("--yes", "--cwd", "pkg") == 0
    assert _files(repo) == ["pkg"]
    assert (repo / "pkg" / "AGENTS.md").exists()


def test_running_twice_changes_nothing(repo, capsys):
    (repo / "AGENTS.md").write_text("# Rules\n")
    _setup("--yes")
    once = (repo / "AGENTS.md").read_text()
    assert once == f"# Rules\n\n{NOTE}"
    capsys.readouterr()
    assert _setup("--yes") == 0
    assert "already" in capsys.readouterr().out
    assert (repo / "AGENTS.md").read_text() == once


def test_an_older_note_is_replaced_in_place(repo):
    (repo / "AGENTS.md").write_text(f"above\n\n{START}\nold text\n{END}\n\nbelow\n")
    _setup("--yes")
    assert (repo / "AGENTS.md").read_text() == f"above\n\n{NOTE}\nbelow\n"


@pytest.mark.parametrize("name", ["CLAUDE.md", ".claude/CLAUDE.md"])
def test_an_existing_claude_file_is_used_instead_of_a_new_agents_file(repo, name):
    (repo / ".claude").mkdir()
    (repo / name).write_text("# Rules\n")
    _setup("--yes")
    assert START in (repo / name).read_text()
    assert not (repo / "AGENTS.md").exists()


def test_both_files_get_the_note_when_both_are_independent(repo):
    for name in ("AGENTS.md", "CLAUDE.md"):
        (repo / name).write_text("# Rules\n")
    _setup("--yes")
    assert all(START in (repo / n).read_text() for n in ("AGENTS.md", "CLAUDE.md"))


@pytest.mark.parametrize(
    "name, line, skipped",
    [
        ("CLAUDE.md", "@AGENTS.md", True),
        ("CLAUDE.md", "See @./AGENTS.md first.", True),
        ("CLAUDE.md", "`@AGENTS.md` is not an import", False),
        (".claude/CLAUDE.md", "@../AGENTS.md", True),
        (".claude/CLAUDE.md", "@AGENTS.md", False),  # that is .claude/AGENTS.md
    ],
)
def test_a_claude_file_that_imports_agents_md_is_left_alone(repo, name, line, skipped):
    (repo / ".claude").mkdir()
    (repo / "AGENTS.md").write_text("# Rules\n")
    (repo / name).write_text(line + "\n")
    _setup("--yes")
    assert START in (repo / "AGENTS.md").read_text()
    assert (START not in (repo / name).read_text()) is skipped


def test_a_link_gets_one_note_and_stays_a_link(repo, capsys):
    (repo / "CLAUDE.md").write_text("# Rules\n")
    (repo / "AGENTS.md").symlink_to("CLAUDE.md")
    _setup("--yes")
    assert "a link to" in capsys.readouterr().out
    assert (repo / "AGENTS.md").is_symlink()
    assert (repo / "CLAUDE.md").read_text().count(START) == 1


@pytest.mark.parametrize(
    "original", ["# Rules\n", "# Rules\r\nTwo\r\n", "# Rules\n\n", "\ufeffé\n"]
)
def test_remove_restores_the_file_byte_for_byte(repo, original):
    path = repo / "AGENTS.md"
    path.write_bytes(original.encode())
    _setup("--yes")
    if "\r\n" in original:
        assert b"\n" not in path.read_bytes().replace(b"\r\n", b"")
    _setup("--remove", "--yes")
    assert path.read_bytes() == original.encode()


def test_remove_keeps_text_on_both_sides_and_needs_consent(repo):
    path = repo / "AGENTS.md"
    path.write_text("above\n")
    _setup("--yes")
    path.write_text(path.read_text() + "\nbelow\n")
    before = path.read_text()
    _setup("--remove")
    assert path.read_text() == before
    _setup("--remove", "--yes")
    assert path.read_text() == "above\n\nbelow\n"


def test_remove_deletes_a_file_that_held_only_the_note(repo, capsys):
    _setup("--yes")
    _setup("--remove", "--yes")
    assert "delete" in capsys.readouterr().out
    assert _files(repo) == []
    assert _setup("--remove") == 0
    assert "Nothing to do" in capsys.readouterr().out


@pytest.mark.parametrize(
    "content",
    [f"{START}\nno end\n".encode(), f"{END}\n{START}\n".encode(), NOTE.encode() * 2, b"\xff"],
)
def test_a_file_it_cannot_edit_safely_is_refused(repo, capsys, content):
    (repo / "AGENTS.md").write_text("# Rules\n")
    (repo / "CLAUDE.md").write_bytes(content)
    assert _setup("--yes") == 1
    assert "CLAUDE.md" in capsys.readouterr().err
    assert (repo / "CLAUDE.md").read_bytes() == content
    assert (repo / "AGENTS.md").read_text() == "# Rules\n"  # all or nothing


def test_bad_arguments(repo):
    assert _setup("--cwd", str(repo / "missing"), "--yes") == 1
    with pytest.raises(SystemExit) as e:
        _setup("--", "pytest")
    assert e.value.code == 2


def test_the_note_gives_the_command_that_exists():
    assert "uvx code-performance measure --label" in NOTE
    assert len(NOTE) < 900  # it is loaded into every session
