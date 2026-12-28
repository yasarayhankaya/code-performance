"""Tests for language adapters: detection, default commands, warmup policy."""

from __future__ import annotations

from pathlib import Path

from code_performance.adapters import (
    detect_adapter,
    get_adapter,
    resolve_adapter,
)


def _touch(d: Path, name: str, content: str = "") -> None:
    (d / name).write_text(content)


def test_detect_python(tmp_path: Path):
    _touch(tmp_path, "pyproject.toml")
    a = detect_adapter(tmp_path)
    assert a is not None and a.name == "python"
    assert a.default_test_command(tmp_path) == "pytest -q"
    assert a.warmup_runs == 0


def test_detect_go(tmp_path: Path):
    _touch(tmp_path, "go.mod", "module x\n")
    a = detect_adapter(tmp_path)
    assert a is not None and a.name == "go"
    assert a.default_test_command(tmp_path) == "go test ./..."
    assert a.warmup_runs == 1  # primes build cache


def test_detect_node_npm(tmp_path: Path):
    _touch(tmp_path, "package.json", "{}")
    a = detect_adapter(tmp_path)
    assert a is not None and a.name == "node"
    assert a.default_test_command(tmp_path) == "npm test"
    assert a.warmup_runs == 1


def test_node_respects_lockfiles(tmp_path: Path):
    _touch(tmp_path, "package.json", "{}")
    _touch(tmp_path, "pnpm-lock.yaml")
    assert get_adapter("node").default_test_command(tmp_path) == "pnpm test"
    (tmp_path / "pnpm-lock.yaml").unlink()
    _touch(tmp_path, "yarn.lock")
    assert get_adapter("node").default_test_command(tmp_path) == "yarn test"


def test_detect_jvm_maven(tmp_path: Path):
    _touch(tmp_path, "pom.xml", "<project/>")
    a = detect_adapter(tmp_path)
    assert a is not None and a.name == "jvm"
    assert a.default_test_command(tmp_path) == "mvn -q -B test"
    assert a.warmup_runs == 2


def test_detect_jvm_gradle_prefers_wrapper(tmp_path: Path):
    _touch(tmp_path, "build.gradle")
    assert get_adapter("jvm").default_test_command(tmp_path) == "gradle test"
    _touch(tmp_path, "gradlew")
    assert get_adapter("jvm").default_test_command(tmp_path) == "./gradlew test"


def test_detect_jvm_sbt_scala(tmp_path: Path):
    _touch(tmp_path, "build.sbt", 'name := "x"\n')
    a = detect_adapter(tmp_path)
    assert a is not None and a.name == "jvm"
    assert a.default_test_command(tmp_path) == "sbt test"
    assert a.warmup_runs == 2


def test_detect_rust(tmp_path: Path):
    _touch(tmp_path, "Cargo.toml", '[package]\nname = "x"\n')
    a = detect_adapter(tmp_path)
    assert a is not None and a.name == "rust"
    assert a.default_test_command(tmp_path) == "cargo test"
    assert a.warmup_runs == 1  # primes build cache


def test_detect_dotnet_csproj_glob(tmp_path: Path):
    _touch(tmp_path, "MyApp.csproj", "<Project/>")
    a = detect_adapter(tmp_path)
    assert a is not None and a.name == "dotnet"
    assert a.default_test_command(tmp_path) == "dotnet test"
    assert a.warmup_runs == 2


def test_detect_dotnet_sln_glob(tmp_path: Path):
    _touch(tmp_path, "Solution.sln", "")
    assert detect_adapter(tmp_path).name == "dotnet"


def test_detect_ruby_prefers_rspec(tmp_path: Path):
    _touch(tmp_path, "Gemfile", "source 'https://rubygems.org'\n")
    a = detect_adapter(tmp_path)
    assert a is not None and a.name == "ruby"
    assert a.default_test_command(tmp_path) == "bundle exec rake test"  # Gemfile present
    assert a.warmup_runs == 0
    (tmp_path / "spec").mkdir()
    assert get_adapter("ruby").default_test_command(tmp_path) == "bundle exec rspec"


def test_ruby_without_gemfile_skips_bundle_exec(tmp_path: Path):
    # Detected via Rakefile alone; no Gemfile → don't require bundler.
    _touch(tmp_path, "Rakefile")
    a = detect_adapter(tmp_path)
    assert a is not None and a.name == "ruby"
    assert a.default_test_command(tmp_path) == "rake test"


def test_no_markers_detects_nothing(tmp_path: Path):
    assert detect_adapter(tmp_path) is None


def test_detection_priority_go_over_node(tmp_path: Path):
    # A polyglot dir with both go.mod and package.json resolves to Go (build-system
    # specificity order); explicit `language=` can always override.
    _touch(tmp_path, "go.mod", "module x\n")
    _touch(tmp_path, "package.json", "{}")
    assert detect_adapter(tmp_path).name == "go"


def test_detection_priority_rust_over_node(tmp_path: Path):
    # Cargo.toml (Rust) is more build-system-specific than package.json (Node).
    _touch(tmp_path, "Cargo.toml", "[package]\n")
    _touch(tmp_path, "package.json", "{}")
    assert detect_adapter(tmp_path).name == "rust"


def test_aliases():
    assert get_adapter("java").name == "jvm"
    assert get_adapter("scala").name == "jvm"
    assert get_adapter("sbt").name == "jvm"
    assert get_adapter("golang").name == "go"
    assert get_adapter("typescript").name == "node"
    assert get_adapter("py").name == "python"
    assert get_adapter("rs").name == "rust"
    assert get_adapter("cargo").name == "rust"
    assert get_adapter("c#").name == "dotnet"
    assert get_adapter("csharp").name == "dotnet"
    assert get_adapter("f#").name == "dotnet"
    assert get_adapter("rb").name == "ruby"
    assert get_adapter("nope") is None


def test_resolve_prefers_explicit_language(tmp_path: Path):
    _touch(tmp_path, "go.mod", "module x\n")
    # explicit override wins over detection
    assert resolve_adapter("python", tmp_path).name == "python"
    # falls back to detection when no override
    assert resolve_adapter(None, tmp_path).name == "go"
    # nothing to go on
    assert resolve_adapter(None, None) is None
