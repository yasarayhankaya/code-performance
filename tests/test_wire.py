"""The wire boundary: what a client actually pays for.

Implementations return dicts (the METRICS.md contract; every other test file reads
them). What crosses the wire is the same JSON as a *compact string* with floats at
4 significant figures — FastMCP serializes non-str results with ``indent=2``
(measured: 25% of every response was whitespace), while a str passes verbatim.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from code_performance import server

measure = getattr(server.measure, "fn", server.measure)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_PERFORMANCE_ROOT", str(tmp_path / "state"))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.06342612497974187, 0.06343),  # the motivating example: cv is ~1e-3 at best
        (1234567.89, 1235000.0),
        (1.234e-05, 1.234e-05),
        (0.0, 0.0),
        (42, 42),  # ints are exact quantities (bytes, counts): untouched
        (True, True),  # bool is not a number here either (see `_finite`)
        ("0.123456789", "0.123456789"),  # strings pass through
    ],
)
def test_round_floats_rounds_only_floats(value, expected):
    assert server._round_floats(value) == expected
    assert type(server._round_floats(value)) is type(expected)


def test_the_wire_is_compact_lossless_json(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    report = measure(command="python -c 'pass'", cwd=str(project), label="wire", repeat=1)

    wire = server._wire(report)
    assert "\n" not in wire  # no indentation — JSON escapes any newline inside strings
    loaded = json.loads(wire)
    # Lossless relative to the rounded report: same keys, same shapes, no re-ordering
    # surprises — the wire is a serialization of the contract, not a different contract.
    assert loaded == server._round_floats(report)
    assert loaded["label"] == "wire"


def test_registered_tools_return_the_compact_string(tmp_path):
    """The MCP-visible tool result is the wire string, not the indent=2 dict path."""

    async def call():
        return await server.mcp.call_tool("list_baselines", {"cwd": str(tmp_path)})

    result = asyncio.run(call())
    content = result[0] if not isinstance(result, tuple) else result[0][0]
    text = content.text if hasattr(content, "text") else content[0].text
    assert json.loads(text) == {"labels": []}
    assert ": " not in text and "\n" not in text


def test_the_schema_carries_descriptions_but_no_titles():
    """Two static-cost regressions pinned at once: pydantic's auto `title` keys said
    the parameter name twice (148 tokens across the tools), and the bare-string
    Annotated era shipped no descriptions at all."""

    async def tools():
        return await server.mcp.list_tools()

    for tool in asyncio.run(tools()):
        text = json.dumps(tool.inputSchema)
        assert '"title"' not in text, tool.name
        if tool.name == "measure":
            props = tool.inputSchema["properties"]
            assert all('"description"' in json.dumps(schema) for schema in props.values()), (
                "every measure parameter stays documented after the tightening"
            )
            assert len(tool.description) < 1024  # the client cap that truncated it
