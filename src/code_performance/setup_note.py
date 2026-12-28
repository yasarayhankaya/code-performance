"""`code-performance setup`: leave a note in a project's agent instructions.

Coding agents read a project's own instruction files far more often than they go looking for
tools, so a measuring tool that isn't mentioned there is easily forgotten. The note is plain
text between two markers. Nothing is written until the user has agreed: without ``--yes`` or
an answer at a terminal, the command only shows what it would do.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

START = "<!-- code-performance:start -->"
END = "<!-- code-performance:end -->"
NOTE = f"""{START}
## Performance changes

Measure before claiming that a change makes code faster or cheaper to run. Run this before
the first edit, then again after each edit with the same label and command:

`uvx code-performance measure --label NAME -- COMMAND`

COMMAND runs several times, so choose one that is safe to repeat, exercises the changed code
and fails if behaviour breaks. Keep a change only if it passes and the saving is marked
`significant`. If the `measure` tool from the code-performance MCP server is available, use that.
{END}
"""

# Every agent instruction file at a project's root that a client loads by itself.
CLAUDE_FILES = ("CLAUDE.md", ".claude/CLAUDE.md")
_BLOCK = re.compile(re.escape(START) + r".*?" + re.escape(END) + r"(?:\r?\n)?", re.DOTALL)
_IMPORT = re.compile(r"(?<![\w`])@([^\s`]*AGENTS\.md)\b")


class SetupError(Exception):
    """The files can't be changed safely; the message says why."""


@dataclass(frozen=True)
class Edit:
    path: Path
    before: str | None  # None: the file doesn't exist yet
    after: str | None  # None: the file is deleted


def project_root(start: Path) -> Path:
    """The enclosing repository, or ``start`` itself outside one."""
    start = start.resolve()
    return next((d for d in (start, *start.parents) if (d / ".git").exists()), start)


def _read(path: Path) -> str:
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise SetupError(f"can't read {path}: {e}") from e
    starts, ends = text.count(START), text.count(END)
    if (starts, ends) not in ((0, 0), (1, 1)) or text.find(START) > text.find(END):
        raise SetupError(
            f"{path} has incomplete or repeated code-performance markers; fix it by hand"
        )
    return text


def _instruction_files(root: Path) -> list[tuple[Path, str]]:
    """Existing instruction files with their text, each underlying file once."""
    found, seen = [], set()
    for name in ("AGENTS.md", *CLAUDE_FILES):
        path = root / name
        if path.is_file() and path.resolve() not in seen:
            seen.add(path.resolve())
            found.append((path, _read(path)))
    return found


def _imports(path: Path, text: str, target: Path) -> bool:
    """Whether a CLAUDE.md pulls ``target`` in with ``@path``, which is relative to itself."""
    return any((path.parent / name).resolve() == target.resolve() for name in _IMPORT.findall(text))


def _with_note(text: str) -> str:
    newline = "\r\n" if "\r\n" in text else "\n"
    note = NOTE.replace("\n", newline)
    if START in text:
        return _BLOCK.sub(lambda _: note, text, count=1)
    if text and not text.endswith("\n"):
        text += newline
    return text + (newline if text.strip() else "") + note


def _without_note(text: str) -> str | None:
    at = text.find(START)
    if at < 0:
        return text
    head, tail = text[:at], text[text.find(END) + len(END) :]
    tail = re.sub(r"\A\r?\n", "", tail)
    head = re.sub(r"(\r?\n)\r?\n\Z", r"\1", head)  # the blank line that setup added
    rest = head + tail
    return rest if rest.strip() else None


def plan(root: Path, remove: bool = False) -> list[Edit]:
    """The edits that add (or remove) the note. Empty when there is nothing to do."""
    files = _instruction_files(root)
    if remove:
        edits = [Edit(path, text, _without_note(text)) for path, text in files]
        # Deleting a link would leave the note in the file it points to.
        edits = [
            Edit(e.path, e.before, "") if e.after is None and e.path.is_symlink() else e
            for e in edits
        ]
    elif not files:
        edits = [Edit(root / "AGENTS.md", None, NOTE)]
    else:
        has_agents = files[0][0].name == "AGENTS.md"
        edits = [
            Edit(path, text, _with_note(text))
            for path, text in files
            # A CLAUDE.md that imports AGENTS.md gets the note from there.
            if not (has_agents and _imports(path, text, files[0][0]))
        ]
    return [e for e in edits if e.before != e.after]


def _describe(edit: Edit, remove: bool) -> str:
    if edit.after is None:
        action = "delete (it holds nothing but the note)"
    elif edit.before is None:
        action = "create"
    elif remove:
        action = "remove the note from"
    else:
        action = "update the note in" if START in edit.before else "add the note to"
    target = f" (a link to {edit.path.resolve()})" if edit.path.is_symlink() else ""
    return f"  {action}: {edit.path}{target}"


def _apply(edit: Edit) -> None:
    try:
        if edit.after is None:
            edit.path.unlink()
        else:
            edit.path.write_bytes(edit.after.encode("utf-8"))
    except OSError as e:
        raise SetupError(f"can't change {edit.path}: {e}") from e


def _ask() -> bool | None:
    """The answer from a person at a terminal, or None when there isn't one."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    try:
        return input("Make this change? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def run(
    cwd: str | None,
    yes: bool = False,
    remove: bool = False,
    ask: Callable[[], bool | None] = _ask,
) -> int:
    root = Path(cwd).resolve() if cwd else project_root(Path.cwd())
    try:
        if not root.is_dir():
            raise SetupError(f"not a directory: {root}")
        edits = plan(root, remove)
        if not edits:
            print(f"Nothing to do: the note is {'not' if remove else 'already'} in {root}")
            return 0
        print("This would:")
        print("\n".join(_describe(e, remove) for e in edits))
        if not remove:
            print(f"\nThe note:\n\n{NOTE}", end="")
        print()
        agreed = True if yes else ask()
        if agreed is None:
            print(
                "Nothing has been changed. If you are a coding agent, show this to the user "
                "and ask first. With their OK, run the same command again with --yes."
            )
            return 0
        if not agreed:
            print("Nothing has been changed.")
            return 0
        for edit in edits:
            _apply(edit)
        print(
            f"Done. {'' if remove else 'To undo it: uvx code-performance setup --remove'}".rstrip()
        )
        return 0
    except SetupError as e:
        print(f"code-performance setup: {e}", file=sys.stderr)
        return 1
