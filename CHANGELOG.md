# Changelog

This project follows [Semantic Versioning](https://semver.org/) from 1.0.0. Until then,
minor versions may change the report format; `schema_version` in every report says which
format it uses.

## 0.2.0 — unreleased

First public release.

- `measure`: CPU time, wall time, peak memory, memory integral, energy and optional IO,
  over repeated runs, against a stored baseline.
- `compare`: two versions in alternating order, with no stored state.
- `measure_service`: CPU time per request for a web service, ranked by cost, or two versions
  compared request by request. Optionally the database's CPU, any counter you can print, and the
  most requests per second it can handle. Requests can `vary`, so that a cache isn't flattered by
  repeats, and `ignore` leaves out text such as timings when responses are compared.
- `units` on `measure` and `compare`: cost per item, for jobs and workers.
- `code-performance measure`, `compare` and `service` run the same tools from a shell.
- `code-performance setup` adds a note to a project's `AGENTS.md` or `CLAUDE.md`, once the user
  agrees, so that later agents measure before claiming a speedup. `--remove` takes it out.
- Memory savings from runs too short to sample properly are never marked significant.
- Test commands detected for Go, Node, JVM, Python, Rust, .NET and Ruby.
- One failed run fails the whole measurement or comparison, and a run too short to read claims
  nothing about CPU or memory.
- Commands get no standard input, and stop when the tool is stopped.
- Optional isolation on Linux: pinned cores or a Docker container.
