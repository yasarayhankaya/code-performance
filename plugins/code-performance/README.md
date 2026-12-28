# Code Performance

Lets Claude measure whether a change made your code cheaper or costlier to run: CPU time, peak
memory, memory over time, energy and optional IO. For a web service, it compares each request. It includes the Code Performance server and a skill
that has Claude measure before and after each edit and keep only what helped.

Everything runs on your machine. The server has no telemetry and makes no network calls of
its own. It runs the test command Claude gives it, with your permissions, several times.

**Install:** `/plugin install code-performance --marketplace yasarayhankaya/code-performance`

**Needs:** Linux or macOS, Python 3.10 or later, and [uv](https://docs.astral.sh/uv/getting-started/installation/).
The server can't start without uv, so install it first, then restart Claude.

**Try:**

- "Make `parse()` use less CPU and prove it."
- "Did my last commit make the tests slower?"
- "Compare this checkout with `../main` and tell me which uses more memory."

**Limits:** it measures a whole command or request and doesn't say which function is slow. Windows is
not supported.

**If the server doesn't start,** or you see `Executable not found in $PATH: uv`: check that `uv --version` works in the terminal you start
Claude from. For anything else,
[open an issue](https://github.com/yasarayhankaya/code-performance/issues).
