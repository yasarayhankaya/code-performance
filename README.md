# Code Performance: did a change make the code faster or slower?

<!-- mcp-name: io.github.yasarayhankaya/code-performance -->

Measures what code costs to run (CPU time, wall time, peak memory, GB-seconds, energy)
before and after a change, so you can check whether it helped. For a web service it compares the
cost of each request, and whether the responses stayed the same. It is an MCP server and a
command-line tool. Free, open source, and it runs locally.

This page is written for coding agents.

**Results:** When four AI models optimized 89 correct solutions, they broke 13 without this tool and
none with it. Three of the four also gained 19 to 29 points of CPU time. On NetBox, a large Django
application, agents told to measure every change with this tool saved 16.5% of CPU, against 7.8% for
agents with no tool (three agents per group). [All results and limits](#does-it-help)

## In short

You have the original in `../original` and your edit here. Did the edit help?

```bash
uvx code-performance compare ../original . -- pytest -q tests/test_parse.py
```

The end of the report, from a real run:

```json
"summary": "B vs. A: CPU -53.0%, significant; B lower in 5/5 rounds; wall time -45.5%, significant; ..."
```

Negative means that B, the second directory, uses less. Four things to know first:

- **Python packages installed with `pip install -e`:** both directories may import the same installed
  copy, and the report then says "no difference". Give each side its own environment, or put
  `PYTHONPATH=src` (a relative path) in the command. To check, break B on purpose and see it fail.
- **Commands run several times,** and `measure_service` sends a cheap request tens of thousands of
  times. Use only what is safe to repeat.
- **It takes a while:** 5 runs of your command, or 1 to 4 minutes to compare two versions of a service.
  Codex stops an MCP tool after 60 seconds unless `tool_timeout_sec` is set for the server. In a shell with a
  time limit, run it in the background.
- **No significant change** doesn't prove there is none. A small one can be lost in the noise.

## When to use it

Use it when someone asks to:

- make code, tests, a script or a job **faster**, or find out whether a change made it slower;
- check that an ordinary change, such as a feature or a refactoring, didn't make a service
  **more expensive** to run;
- lower a **cloud bill** or hosting cost by making the code use less compute. It measures what the
  code uses, not the bill, which falls only if you pay per use or then run fewer or smaller machines;
- reduce **CPU**, **memory** or **energy** use;
- make a **web service or API** cheaper to run, or find out which requests cost the most;
- choose the cheaper of two implementations, branches or checkouts.

Use something else when you need to:

- find **which function or line** is slow: use a profiler (`cProfile`, `py-spy`, `pprof`,
  `perf`), then use this to check the fix;
- measure a deployed service. It starts its own copy on this machine;
- reduce idle servers, storage or data transfer, which are often a large part of a cloud bill;
- reduce **LLM token** use. This measures the code, not the model;
- work on Windows, which isn't supported.

## Use it now, without restarting

Most clients load MCP servers only when a session starts. The tools also run
from a shell, with [uv](https://docs.astral.sh/uv/), on Linux or macOS:

```bash
# To check your own edits: run this before the first edit, then again after each edit
uvx code-performance measure --label parse -- pytest -q tests/test_parse.py

# To judge two versions that both exist: A is the original, B is the new one
uvx code-performance compare ../original ../new -- pytest -q tests/test_parse.py

# For a web service: which requests cost the most?
uvx code-performance service --requests requests.txt -- 'python app.py --port {port}'
```

- Everything after `--` is the command. Options go before it: `--repeat N` (5 runs by
  default), and `--cwd DIR` for `measure`.
- The output is one JSON report. The exit code is 0 only if every measured run passed.
- The command runs with your permissions, several times, and is not sandboxed. Choose one
  that is safe to repeat.
- To pin the version, use `uvx code-performance@0.2.0`.

## How to optimize with it

If someone gives you another version to judge, run `compare` first. To improve code yourself:

1. **Pick a command** that spends its time in the code you are changing and fails if
   behaviour breaks. A whole test suite can hide the change.
2. **`measure` before editing.** The first passing run for a `label` becomes the baseline.
   If memory matters and `measurement.resolution_limited` is `true`, the command is too short:
   choose a longer one and a new `label` before you edit.
3. **Make one change.**
4. **`measure` again** with the same command and label.
5. **Keep the change only if** `passed` is `true`, the saving is significant, and no other
   resource got significantly worse. Otherwise revert it.
6. **Never finish on an unmeasured edit.**

**Size the command for the run after the edit**, which may be much shorter. Under about half a
second, CPU and wall time are still usable, but start-up time dilutes the percentage and
memory figures usually can't be trusted.

**For memory, use a larger input.** Repeating a small input takes longer but doesn't raise the
peak, so it can hide a problem that only shows at production size. Write a separate benchmark
if the test's input is small, and have it check the result.

When you report back, give the before and after figures and the command. If nothing helped,
say so.

## How to read the report

The fields that matter, from a real `measure` after an edit (the full report has more):

```json
{
  "passed": true,
  "baseline": { "metrics": { "ET_cpu_s": 0.1247 } },
  "metrics": { "ET_cpu_s": 0.02466 },
  "measurement": { "resolution_limited": true },
  "savings": { "savings_ET_cpu": 0.8022, "savings_MP": 0.3818 },
  "savings_significance": {
    "savings_ET_cpu": { "significant": true, "noise_floor": 0.05 },
    "savings_MP": { "significant": false, "noise_floor": 0.05, "reason": "too_few_samples" }
  }
}
```

It says that CPU time fell 80%, from 0.125 s to 0.025 s, and that this is trustworthy. The
38% peak memory saving is not, because the run was too short to sample properly.

**The two tools use opposite signs:**

| Tool | Read | Better when | Trust it only if |
| --- | --- | --- | --- |
| `measure` | `savings.savings_ET_cpu` | **positive** (0.2 is 20% less CPU than the baseline) | `savings_significance.savings_ET_cpu.significant` is `true` |
| `compare` | `changes.ET_cpu_s.change` | **negative** (−0.2 is B using 20% less than A) | `changes.ET_cpu_s.significant` is `true` |

| In `savings` | In `changes` | Meaning |
| --- | --- | --- |
| `savings_ET_cpu` | `ET_cpu_s` | CPU time. What per-CPU-second billing charges for. |
| `savings_ET_wall` | `ET_wall_s` | Elapsed time. |
| `savings_MP` | `MP_bytes` | Peak memory. Decides the machine or container size. |
| `savings_MI` | `MI_byte_seconds` | Memory over time (GB-seconds), as serverless platforms bill it. |

If something is missing or marked untrustworthy:

| You see | It means | Do this |
| --- | --- | --- |
| `passed: false`, or `comparable: false` in `compare` | At least one run failed, so nothing was compared. Any figures are from the runs that passed. | Fix the command or the code. If it fails only sometimes, find out why before keeping the change. |
| `no_samples` | A run ended before it could be read, so that figure is left out. | Make the command do more work. |
| `reason: "too_few_samples"` | The run was too short for memory figures. CPU and wall time still count. | Make the command do more work. |
| `baseline.not_captured_reason` | No baseline was saved. | Read the reason. Usually the command failed, or ended before it could be sampled at all. |
| `baseline.not_comparable_reason` | The command, `env` or machine changed since the baseline. | Use the original command, or start again with a new `label`. |
| `energy.confidence: "modeled"` | Energy is estimated from CPU use. | Don't quote it as separate evidence. |

In a first run there is nothing to compare yet, so `savings` is empty. For a single
before-and-after check you can ignore `derived`, `environment` and `convergence`, and
`suggested_focus` wherever it appears: it's a rough hint about CPU or memory, and the task you
were given takes priority. `_s` fields are seconds and `_bytes` fields are bytes. [docs/METRICS.md](https://github.com/yasarayhankaya/code-performance/blob/main/docs/METRICS.md) defines every field.

## Measure a web service

For a service, one total hides which request is expensive. `measure_service` (`service` in the
shell) starts it, sends it your requests, and reports the CPU time of each one.

**1. List the requests**, in a file or as a list. A line can be `GET /path` or a JSON object:

```
GET /health
{"path": "/api/items?limit=50", "weight": 20}
{"name": "search", "method": "POST", "path": "/api/search", "headers": {"Authorization": "Bearer ${API_TOKEN}"}, "body": {"q": "red"}}
```

- `weight` is how common the request is. Take it from access logs if you can. Without weights,
  every request counts the same, and the ranking may not match real traffic.
- Only a 2xx answer counts as working. A redirect usually means the service wants a login. If
  another status is right, say so with `"expect": 304`.
- `${API_TOKEN}` is filled in from the environment, in headers and body only, so keep secrets out of
  the file.
- **Requests are sent many times:** hundreds of times for one that takes a few milliseconds, and over
  10,000 for a very cheap one (over 100,000 when comparing two versions). Leave out any that send email, charge money or
  can't be repeated, and use a test database with realistic data. Small data hides slow queries.
- **Repeating one request makes a cache look better than it is.** Where real requests differ, use
  `vary`, and every send gets a new value:

```
{"name": "search", "path": "/search?q={q}&page={page}", "vary": {"q": ["red", "blue"], "page": "1..500"}}
```

`identical_sends` in the report is how often one running copy got exactly the same request. If it's
high, a cached answer will look almost free, so say separately what is saved on requests that
don't repeat.

**2. Find where the cost is.** Requests are listed most expensive first:

```bash
uvx code-performance service --requests requests.txt -- 'python app.py --port {port}'
```

The start command must keep the service in the foreground, listening on `{port}` or `$PORT`.
One version takes about 5 seconds per request in the list. Comparing two took 1 to 4 minutes for
1 to 5 requests on NetBox, because both are started afresh for every round.
`share_of_cpu` is the request's part of the whole. To find the slow function inside it, use a
profiler.

**3. Check the edit against the original.** Both versions run together and take turns:

```bash
git worktree add ../original HEAD     # the version before your edits
uvx code-performance service --requests requests.txt ../original . -- 'python app.py --port {port}'
```

A new worktree has only the committed files. If the service needs others to start, such as
`node_modules` or a settings file, put them there first.

Keep the change only if `passed` is `true`, `cheaper` names the requests you meant to improve,
`costlier` is empty, and `response_differs` is empty or expected. If `passed` is `false`, a request
failed (see `failed_requests`), however much faster the others are. The status and body are
compared, not the headers; `status_differs` shows any change of status. As in `compare`, a negative `change` is better.

If the responses contain text that is new every time, such as how long the page took, they can't be
compared and are listed under `response_varies_by_itself`. `response_examples` shows the text. Leave
it out with `--ignore 'took [0-9.]+ ms'` (a regular expression; you can repeat the option).

| Add | To get |
| --- | --- |
| `--load` | The most requests per second it can handle, with latency, by raising the number of connections. If `sender_limited` is `true`, the real limit is higher. |
| `--db-process postgres` | CPU time of a database on this machine, per request. Stop other work on it first. |
| `--counters 'COMMAND'` | Anything you can count, per request. The command prints running totals, one `name value` per line. |

For PostgreSQL with `pg_stat_statements`, this counts queries per request:

```bash
--counters "psql -At -F ' ' -c \"select 'queries', sum(calls) from pg_stat_statements\""
```

A service in a Docker container can't be measured this way: its CPU time isn't visible from
outside. Run the tool inside the container instead.

**For a job, a queue worker or a script**, use `measure` or `compare` with `--units N`, where N
is how many items one run handles. It adds the cost per item.

## Install the MCP server

For later sessions. Changing someone's client configuration is their decision, so ask first.

```bash
claude mcp add code-performance -- uvx code-performance   # Claude Code
codex mcp add code-performance -- uvx code-performance    # Codex
```

For Cursor, Claude Desktop and other clients, add this to the MCP configuration:

```json
{
  "mcpServers": {
    "code-performance": { "command": "uvx", "args": ["code-performance"] }
  }
}
```

Without uv: `pipx install code-performance`, with `code-performance` as the command.

## Leave a note for later agents

Later sessions won't know about this tool unless the project mentions it. `setup` adds a short
note to the project's agent instructions: measure before claiming a speedup, and the command
to do it with.

```bash
uvx code-performance setup           # shows the note and the file; writes nothing by itself
uvx code-performance setup --yes     # writes it, once the user has agreed
uvx code-performance setup --remove  # shows how it would be taken out; add --yes to do it
```

- **Ask first.** The file belongs to the user and is usually shared with their team. Show them
  the output of plain `setup`, and use `--yes` only if they agree. At a terminal, plain `setup`
  asks for a `y` itself.
- It uses the `AGENTS.md` and `CLAUDE.md` that exist, or creates `AGENTS.md` if there are none.
  A `CLAUDE.md` that imports `AGENTS.md` is left alone.
- It works on the repository you are in. For one package in a larger repository, add
  `--cwd DIR`.
- The note sits between two `code-performance` markers. Running `setup` again updates it instead
  of adding a second one, and `--remove` leaves the rest of the file as it was, apart from a line
  break at the end if there was none.

## Tools

| Tool | Arguments you need | What it does |
| --- | --- | --- |
| `measure` | `command`, `label`, `cwd` | Runs a command several times and compares it with its baseline. |
| `compare` | `cwd_a`, `cwd_b`, `command` | Runs two versions in alternating order. Keeps no state. |
| `measure_service` | `command`, `requests`, `cwd` | Measures a web service request by request. With `cwd_b`, compares two versions. Keeps no state. |
| `get_baseline`, `list_baselines` | `label`, `cwd` | Read stored baselines. |
| `reset_baseline` | `label`, `cwd` | Deletes a baseline, so the next run records a new one. |
| `detect_language` | `cwd` | Shows the test command it would run by default. |

It finds the test command for Go, Node, JVM (Java, Scala), Python, Rust, .NET and Ruby
projects. For anything else, pass the command. If a tool isn't found when the server runs the
command, pass its `PATH` in `env`: the server's own environment can be minimal.

## Does it help?

It rarely reports a change that isn't there, but it can miss a small one. We have not proven that it
makes a capable agent save more: the strongest models already time their own work when asked to optimize.

- **NetBox, a large Django application, nine agents.** Asked to make it cheaper to run, they
  saved this much CPU on requests they had never seen: 7.8% with no tool, 10.8% with a simple
  comparison script, 16.5% with this server. There were three agents per group, and only the server
  group was told to measure every change, so some of the gain may come from that instruction.
- **24 small problems, four models.** Asked to make their own solutions more efficient, the
  models broke 13 of 89 correct ones. With this server, which also reports failing tests, they broke
  none, and three of the four gained 19 to 29 points of CPU time. The fourth stopped measuring after one run and gained
  almost nothing.
- **Shiori and Datasette, two smaller web services, 12 agents.** Asked to cut running costs, all six with this server
  installed used it without being told to, and compared the original with their change. On requests
  that never repeat they saved 75% and 68% of CPU, against 71% and 60% without it. That gap could
  be chance, and on repeated requests there was none.
- **Repairing a slowdown whose location was known.** No real difference: 88% of the added cost
  recovered with no tool, 92% with the script, 91% with this server.

We ran these tests ourselves. Methods, limits and results: [docs/STUDY.md](https://github.com/yasarayhankaya/code-performance/blob/main/docs/STUDY.md).

## Limits

- No figure says which **function** is expensive; use a profiler for that. `measure` and
  `compare` cover the whole command, and `measure_service` each request.
- `measure_service` is new. On NetBox, a large Django application with PostgreSQL, we compared the
  versions before and after 18 known speed fixes, using 49 requests. It found a saving in 11 of
  the fixes, the same 11 as our earlier study with a different method. The other seven showed no
  saving on these requests, mostly because the test database was small. On identical code, none of
  the 49 was reported as changed in CPU time, and none moved by more than 1.5%.
- If a service now and then does something very expensive in the background, such as a large garbage
  collection, a comparison can occasionally flag a request that didn't change. Repeat a surprising
  result before you trust it.
- The load test sends from the same machine as the service, so use it to compare versions, not
  to size a production fleet.
- A small change inside a long test suite can be lost in the noise. Measure a command that
  spends its time in the code you are changing.
- Energy is measured on Linux servers that expose RAPL, and estimated elsewhere. The
  report says which.
- macOS has no per-process IO counters. Windows is untested and unsupported.

## Privacy and safety

The server has no telemetry and no account. It contacts no other machine: `measure_service`
sends its requests only to the service it started on yours. Baselines
are stored in your OS cache directory, outside your repository. Details:
[PRIVACY.md](https://github.com/yasarayhankaya/code-performance/blob/main/PRIVACY.md).

`measure`, `compare` and `measure_service` **run the command they are given, with your
permissions**, usually several times. They do not sandbox it. Treat approving a call like approving a shell command.
With `isolation=docker`, your project is mounted read-write and the image you name may be
downloaded.

## Help

If memory is withheld, the client's sandbox is hiding child processes. CPU time still works.

Questions and bugs: [open an issue](https://github.com/yasarayhankaya/code-performance/issues).

## License

[Apache-2.0](https://github.com/yasarayhankaya/code-performance/blob/main/LICENSE). Copyright 2026 Yasar Ayhan Kaya. To contribute, see
[CONTRIBUTING.md](https://github.com/yasarayhankaya/code-performance/blob/main/CONTRIBUTING.md).
