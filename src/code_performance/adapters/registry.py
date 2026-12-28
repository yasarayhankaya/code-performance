"""The built-in language adapters and detection helpers.

Tier-1 targets, chosen by where compute cost concentrates:
Go, JS/TypeScript (Node), Java/JVM — plus Python (the validated MVP language).
Tier-2 additions (2026-06-27): Rust, C#/.NET, Ruby, and Scala (sbt) — the next
cost-relevant enterprise languages (perf-critical services, the Microsoft stack,
and the Spark/Databricks/JVM data world).

Warmup rationale — what discarding leading runs can and cannot buy. Every measured
run launches a **fresh process**, so an earlier run cannot warm a later process's
JIT: that state dies with the process, and class loading / JIT / CLR startup are
re-paid on every run (we measure those costs, we do not warm them away). What
*does* survive between runs is on-disk and kernel state — build and compile caches,
resolved and downloaded dependencies, daemons, and the filesystem page cache — and
that is what makes a first run unrepresentative. Discarding leading runs therefore
removes **one-time build/fetch cost**, not JIT cold-start:
- **Python** 0 — interpreted; a plain test run has nothing to build or resolve.
- **Ruby** 0 — interpreted (MRI); Bundler resolution is cheap and already cached.
- **Go** 1 — `go test` compiles the package test binary on the first invocation;
  one warmup primes the build cache so we measure test *runtime*, not compilation.
- **Rust** 1 — `cargo test` compiles first; one warmup primes the build cache.
- **Node** 1 — the first run resolves the dependency tree and pays transpile-cache
  costs (ts-node/SWC/Babel). V8's JIT warms *within* a run, not across runs.
- **JVM** 2 — Maven/Gradle/sbt resolve plugins and compile classes on the first
  run, and Gradle's daemon starts; two warmups clear both.
- **.NET** 2 — the first run restores NuGet packages and builds.
These are defaults; ``measure(warmup=...)`` overrides per call.
"""

from __future__ import annotations

from pathlib import Path

from .base import LanguageAdapter


def _python_command(_: Path) -> str:
    return "pytest -q"


def _go_command(_: Path) -> str:
    return "go test ./..."


def _node_command(p: Path) -> str:
    # Honor the project's package manager when its lockfile is present.
    if (p / "pnpm-lock.yaml").exists():
        return "pnpm test"
    if (p / "yarn.lock").exists():
        return "yarn test"
    return "npm test"


def _jvm_command(p: Path) -> str | None:
    if (p / "pom.xml").exists():
        return "mvn -q -B test"
    if (p / "build.gradle").exists() or (p / "build.gradle.kts").exists():
        # Prefer the project's wrapper for a reproducible Gradle version.
        return "./gradlew test" if (p / "gradlew").exists() else "gradle test"
    if (p / "build.sbt").exists():
        return "sbt test"  # Scala (Spark/Databricks world)
    return None


def _rust_command(_: Path) -> str:
    return "cargo test"


def _dotnet_command(_: Path) -> str:
    # `dotnet test` discovers the test project(s) from the .sln/.csproj in cwd.
    return "dotnet test"


def _ruby_command(p: Path) -> str:
    # Use `bundle exec` only when a Gemfile is present; prefer RSpec when the
    # project uses it, else the conventional `rake test` task.
    prefix = "bundle exec " if (p / "Gemfile").exists() else ""
    if (p / ".rspec").exists() or (p / "spec").is_dir():
        return prefix + "rspec"
    return prefix + "rake test"


PYTHON = LanguageAdapter(
    name="python",
    display="Python",
    markers=(
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "tox.ini",
        "pytest.ini",
        "requirements.txt",
    ),
    command_resolver=_python_command,
    warmup_runs=0,
    notes="Interpreted; nothing to build or resolve for a plain test run.",
)

GO = LanguageAdapter(
    name="go",
    display="Go",
    markers=("go.mod", "go.sum"),
    command_resolver=_go_command,
    warmup_runs=1,
    notes="First `go test` compiles; one warmup primes the build cache.",
)

NODE = LanguageAdapter(
    name="node",
    display="JavaScript/TypeScript (Node)",
    markers=("package.json",),
    command_resolver=_node_command,
    warmup_runs=1,
    notes="First run resolves deps + primes transpile caches; respects pnpm/yarn/npm lockfile.",
)

JVM = LanguageAdapter(
    name="jvm",
    display="Java/JVM",
    markers=("pom.xml", "build.gradle", "build.gradle.kts", "build.sbt"),
    command_resolver=_jvm_command,
    warmup_runs=2,
    notes=(
        "First runs resolve plugins, compile classes, start the Gradle daemon; "
        "Maven, Gradle, or sbt (Scala)."
    ),
)

RUST = LanguageAdapter(
    name="rust",
    display="Rust",
    markers=("Cargo.toml",),
    command_resolver=_rust_command,
    warmup_runs=1,
    notes="First `cargo test` compiles; one warmup primes the build cache.",
)

DOTNET = LanguageAdapter(
    name="dotnet",
    display="C#/.NET",
    markers=("*.sln", "*.csproj", "*.fsproj", "*.vbproj", "global.json"),
    command_resolver=_dotnet_command,
    warmup_runs=2,
    notes="First runs restore NuGet packages and build.",
)

RUBY = LanguageAdapter(
    name="ruby",
    display="Ruby",
    markers=("Gemfile", ".rspec", "Rakefile", "*.gemspec"),
    command_resolver=_ruby_command,
    warmup_runs=0,
    notes="Interpreted (MRI); no build step. Prefers RSpec, else Rake.",
)

# Detection order: more build-system-specific markers first. Detection is
# best-effort for polyglot repos and is always overridable via `language=`.
# Broad markers (Python's requirements.txt, etc.) are matched last.
ADAPTERS: tuple[LanguageAdapter, ...] = (GO, RUST, DOTNET, JVM, NODE, RUBY, PYTHON)
_BY_NAME = {a.name: a for a in ADAPTERS}

# Friendly aliases so callers can pass natural names.
_ALIASES = {
    "py": "python",
    "python3": "python",
    "golang": "go",
    "js": "node",
    "javascript": "node",
    "ts": "node",
    "typescript": "node",
    "nodejs": "node",
    "java": "jvm",
    "kotlin": "jvm",
    "scala": "jvm",
    "sbt": "jvm",
    "rs": "rust",
    "cargo": "rust",
    "c#": "dotnet",
    "csharp": "dotnet",
    "cs": "dotnet",
    ".net": "dotnet",
    "net": "dotnet",
    "f#": "dotnet",
    "fsharp": "dotnet",
    "rb": "ruby",
}


def get_adapter(name: str) -> LanguageAdapter | None:
    """Look up an adapter by canonical name or a friendly alias."""
    key = name.strip().lower()
    key = _ALIASES.get(key, key)
    return _BY_NAME.get(key)


def detect_adapter(cwd: str | Path) -> LanguageAdapter | None:
    """Return the first adapter whose markers are present in ``cwd``."""
    for adapter in ADAPTERS:
        if adapter.detect(cwd):
            return adapter
    return None


def resolve_adapter(language: str | None, cwd: str | Path | None) -> LanguageAdapter | None:
    """Pick an adapter from an explicit ``language`` override, else by detection."""
    if language:
        return get_adapter(language)
    if cwd:
        return detect_adapter(cwd)
    return None
