# Code Performance

Lets Claude measure whether a change made your code cheaper or costlier to run: CPU time, peak
memory, memory over time, energy and optional IO. For a web service, it compares each request. It includes the Code Performance server and a skill
that has Claude measure before and after each edit and keep only what helped.

When four AI models optimized 89 correct solutions, they broke 13 without this tool and none with
it. [All results and limits](https://github.com/yasarayhankaya/code-performance#readme).

**What it runs:** the test or start command Claude gives it, several times, with your permissions.
For a web service, it starts the service on your machine and sends it the requests you list.

**What it downloads:** the first start gets the server and its Python packages from PyPI, at the
exact versions in `uv.lock`. After that, the server makes no network calls of its own.

**What it keeps:** measurements, the command and the project path, in a cache folder on your machine
until you delete it. No telemetry, and nothing is sent to us. See the
[privacy page](https://github.com/yasarayhankaya/code-performance/blob/main/PRIVACY.md).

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

**Security problems:** please
[report them privately](https://github.com/yasarayhankaya/code-performance/security/advisories/new).
