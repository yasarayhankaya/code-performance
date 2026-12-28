# Privacy

Code Performance runs entirely on your machine.

- **Nothing is sent to us.** The server has no telemetry, analytics, account or license
  check, and contacts no other machine. `measure_service` sends the requests you list only to the
  service it started on your own machine.
- **What it stores:** baselines and the last run for each label, in your OS cache directory
  (`~/Library/Caches/code-performance` on macOS, `$XDG_CACHE_HOME/code-performance` or
  `~/.cache/code-performance` on Linux), or under `CODE_PERFORMANCE_ROOT` if you set it. They
  hold measurements, the command, the project path and basic machine details. Values passed
  in `env` are stored only as hashes. Delete the directory at any time.
- **Your project's files:** only `code-performance setup` edits them. It adds a note to
  `AGENTS.md` or `CLAUDE.md`, shows the change first, and writes it only with `--yes` or a `y`
  at the prompt.
- **What your AI client sees:** the report, which can include the last part of the
  command's output. How the client handles it is covered by that client's own policy.
- **Secrets in requests:** a request can take a value from the environment with `${NAME}`. Those
  values are never stored, or put in the report by this tool. What is in the report: request names
  and paths; the values you list under `vary` for a request that fails; the first 200 characters of
  the answer to a request that fails; and, where answers differ, up to 80 characters around the first
  difference. If your service puts private data in its answers, use test data.
- **Your command is yours.** It runs with your permissions and may use the network, for
  example to download dependencies. With `isolation=docker`, Docker may download the image
  you name.

Questions: [open an issue](https://github.com/yasarayhankaya/code-performance/issues).
Please don't include private code or credentials.
