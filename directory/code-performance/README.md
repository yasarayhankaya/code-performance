# Code Performance

Helps Claude check whether a change made your code cheaper or costlier to run: CPU time, peak memory,
memory over time and energy. For a web service, it compares the cost of each request and whether the
responses changed. Claude measures before and after each edit and keeps only what helped.

When four AI models optimized 89 correct solutions, they broke 13 without this tool and none with
it. [All results and limits](https://github.com/yasarayhankaya/code-performance#readme).

**What it contains:** one skill. It has Claude run the open-source
[code-performance](https://pypi.org/project/code-performance/) command, version 0.2.0, through uv.

**What it runs:** the test or start command Claude chooses, several times, with your permissions. For
a web service, it starts the service on your machine and sends it the requests listed.

**What it downloads:** the first use gets the command and its Python packages from PyPI. The command
makes no network calls of its own after that.

**What it keeps:** measurements, the command and the project path, in a cache folder on your machine
until you delete it. No telemetry, and nothing is sent to us. See the
[privacy page](https://github.com/yasarayhankaya/code-performance/blob/main/PRIVACY.md).

**Needs:** Claude Code or Cowork working on your own computer, Linux or macOS, Python 3.10 or later,
and [uv](https://docs.astral.sh/uv/getting-started/installation/).

**Try:**

- "Make `parse()` use less CPU and prove it."
- "Did my last commit make the tests slower?"
- "Compare this checkout with `../main` and tell me which uses more memory."

**Limits:** it measures a whole command or request and doesn't say which function is slow. Windows is
not supported.

**If it doesn't run:** check that uv works in the terminal you start Claude from. For anything else,
[open an issue](https://github.com/yasarayhankaya/code-performance/issues).

**Security problems:** please
[report them privately](https://github.com/yasarayhankaya/code-performance/security/advisories/new).
