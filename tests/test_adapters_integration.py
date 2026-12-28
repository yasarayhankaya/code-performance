"""End-to-end adapter validation against real toolchains.

These exercise the *full* `measure` path (detect → default command → spawn →
sample → report) on minimal Go/Node/JVM projects — the reproducible version of the
manual end-to-end check. They are marked ``integration`` and **skip** when
the toolchain isn't installed, so they no-op on a laptop without Go/Node/JVM and
run for real in CI (which installs the toolchains). Run locally with::

    pytest -m integration

Kept fast/deterministic (``repeat=1, warmup=0``): we assert the pipeline works and
attributes the right language/command, not statistical robustness (covered by the
unit tests in ``test_robustness.py``).
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from code_performance import server

pytestmark = pytest.mark.integration

# `measure` is registered as a FastMCP tool; unwrap to the plain callable.
measure = getattr(server.measure, "fn", server.measure)


def _measure(cwd: Path, label: str) -> dict:
    return measure(cwd=str(cwd), label=label, repeat=1, warmup=0)


@pytest.mark.skipif(shutil.which("go") is None, reason="Go toolchain not installed")
def test_go_end_to_end(tmp_path: Path):
    (tmp_path / "go.mod").write_text("module demo\n\ngo 1.21\n", encoding="utf-8")
    (tmp_path / "main_test.go").write_text(
        'package demo\n\nimport "testing"\n\n'
        "func TestWork(t *testing.T) {\n"
        "\tbuf := make([]int, 0, 100000)\n"
        "\tfor i := 0; i < 100000; i++ { buf = append(buf, i) }\n"
        '\tif len(buf) != 100000 { t.Fatal("bad") }\n}\n',
        encoding="utf-8",
    )
    rep = _measure(tmp_path, "it-go")
    assert rep["passed"] is True, rep.get("stderr_tail")
    assert rep["command"] == "go test ./..."
    assert rep["measurement"]["language"] == "go"
    # Wall time is the robust "a real process was measured" signal; ET_cpu can
    # round to 0 for very short/cached runs whose short-lived children exit
    # between samples (a resolution artifact, not a failure) — see test docstring.
    assert rep["metrics"]["ET_wall_s"] > 0
    assert rep["metrics"]["ET_cpu_s"] >= 0


@pytest.mark.skipif(shutil.which("npm") is None, reason="Node/npm not installed")
def test_node_end_to_end(tmp_path: Path):
    (tmp_path / "package.json").write_text(
        '{\n  "name": "demo",\n  "version": "1.0.0",\n  "private": true,\n'
        '  "scripts": {"test": "node test.js"}\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "test.js").write_text(
        "const a = require('node:assert');\n"
        "const buf = [];\n"
        "for (let i = 0; i < 100000; i++) buf.push(i);\n"
        "a.strictEqual(buf.length, 100000);\n"
        "console.log('ok');\n",
        encoding="utf-8",
    )
    rep = _measure(tmp_path, "it-node")
    assert rep["passed"] is True, rep.get("stderr_tail")
    assert rep["command"] == "npm test"
    assert rep["measurement"]["language"] == "node"
    assert rep["metrics"]["ET_wall_s"] > 0
    assert rep["metrics"]["ET_cpu_s"] >= 0


@pytest.mark.skipif(shutil.which("mvn") is None, reason="Maven not installed")
def test_jvm_end_to_end(tmp_path: Path):
    (tmp_path / "pom.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<project xmlns="http://maven.apache.org/POM/4.0.0">\n'
        "  <modelVersion>4.0.0</modelVersion>\n"
        "  <groupId>demo</groupId>\n  <artifactId>demo</artifactId>\n"
        "  <version>1.0.0</version>\n  <packaging>jar</packaging>\n"
        "  <properties>\n    <maven.compiler.release>17</maven.compiler.release>\n"
        "    <project.build.sourceEncoding>UTF-8</project.build.sourceEncoding>\n"
        "  </properties>\n  <dependencies>\n    <dependency>\n"
        "      <groupId>org.junit.jupiter</groupId>\n"
        "      <artifactId>junit-jupiter</artifactId>\n"
        "      <version>5.10.2</version>\n      <scope>test</scope>\n"
        "    </dependency>\n  </dependencies>\n  <build>\n    <plugins>\n"
        "      <plugin>\n        <groupId>org.apache.maven.plugins</groupId>\n"
        "        <artifactId>maven-surefire-plugin</artifactId>\n"
        "        <version>3.2.5</version>\n      </plugin>\n"
        # Older Mavens default to a compiler plugin that ignores the release set above.
        "      <plugin>\n        <groupId>org.apache.maven.plugins</groupId>\n"
        "        <artifactId>maven-compiler-plugin</artifactId>\n"
        "        <version>3.13.0</version>\n      </plugin>\n"
        "    </plugins>\n  </build>\n</project>\n",
        encoding="utf-8",
    )
    test_dir = tmp_path / "src" / "test" / "java" / "demo"
    test_dir.mkdir(parents=True)
    (test_dir / "WorkTest.java").write_text(
        "package demo;\n\n"
        "import static org.junit.jupiter.api.Assertions.assertEquals;\n"
        "import java.util.ArrayList;\nimport java.util.List;\n"
        "import org.junit.jupiter.api.Test;\n\n"
        "class WorkTest {\n  @Test\n  void work() {\n"
        "    List<Integer> buf = new ArrayList<>();\n"
        "    for (int i = 0; i < 100000; i++) buf.add(i);\n"
        "    assertEquals(100000, buf.size());\n  }\n}\n",
        encoding="utf-8",
    )
    # First Maven run resolves plugins/deps; allow generous time.
    rep = measure(cwd=str(tmp_path), label="it-jvm", repeat=1, warmup=0, timeout_s=900)
    assert rep["passed"] is True, rep.get("stderr_tail")
    assert rep["command"] == "mvn -q -B test"
    assert rep["measurement"]["language"] == "jvm"
    assert rep["metrics"]["ET_wall_s"] > 0
    assert rep["metrics"]["ET_cpu_s"] >= 0


@pytest.mark.skipif(shutil.which("cargo") is None, reason="Rust/cargo not installed")
def test_rust_end_to_end(tmp_path: Path):
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    src = tmp_path / "src"
    src.mkdir()
    (src / "lib.rs").write_text(
        "pub fn work() -> usize {\n"
        "    (0..100_000usize).collect::<Vec<_>>().len()\n}\n\n"
        "#[cfg(test)]\nmod tests {\n    use super::*;\n"
        "    #[test]\n    fn it_works() { assert_eq!(work(), 100_000); }\n}\n",
        encoding="utf-8",
    )
    rep = measure(cwd=str(tmp_path), label="it-rust", repeat=1, warmup=0, timeout_s=900)
    assert rep["passed"] is True, rep.get("stderr_tail")
    assert rep["command"] == "cargo test"
    assert rep["measurement"]["language"] == "rust"
    assert rep["metrics"]["ET_wall_s"] > 0
    assert rep["metrics"]["ET_cpu_s"] >= 0


@pytest.mark.skipif(shutil.which("dotnet") is None, reason=".NET SDK not installed")
def test_dotnet_end_to_end(tmp_path: Path):
    # Minimal xUnit project; `dotnet test` restores → builds → runs.
    (tmp_path / "Demo.Tests.csproj").write_text(
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        "  <PropertyGroup>\n"
        "    <TargetFramework>net8.0</TargetFramework>\n"
        "    <Nullable>enable</Nullable>\n"
        "    <IsPackable>false</IsPackable>\n"
        "  </PropertyGroup>\n"
        "  <ItemGroup>\n"
        '    <PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.10.0" />\n'
        '    <PackageReference Include="xunit" Version="2.8.1" />\n'
        '    <PackageReference Include="xunit.runner.visualstudio" Version="2.8.1" />\n'
        "  </ItemGroup>\n"
        "</Project>\n",
        encoding="utf-8",
    )
    (tmp_path / "WorkTest.cs").write_text(
        "using System.Linq;\nusing Xunit;\n\n"
        "public class WorkTest\n{\n"
        "    [Fact]\n    public void Work()\n    {\n"
        "        var buf = Enumerable.Range(0, 100000).ToList();\n"
        "        Assert.Equal(100000, buf.Count);\n    }\n}\n",
        encoding="utf-8",
    )
    # First run restores NuGet packages + builds; allow generous time.
    rep = measure(cwd=str(tmp_path), label="it-dotnet", repeat=1, warmup=0, timeout_s=900)
    assert rep["passed"] is True, rep.get("stderr_tail")
    assert rep["command"] == "dotnet test"
    assert rep["measurement"]["language"] == "dotnet"
    assert rep["metrics"]["ET_wall_s"] > 0
    assert rep["metrics"]["ET_cpu_s"] >= 0


@pytest.mark.skipif(shutil.which("rake") is None, reason="Ruby/rake not installed")
def test_ruby_end_to_end(tmp_path: Path):
    # Rakefile-only project: detected as ruby, runs `rake test` (no bundler needed).
    (tmp_path / "Rakefile").write_text(
        'require "rake/testtask"\n\n'
        "Rake::TestTask.new(:test) do |t|\n"
        '  t.test_files = FileList["test/**/*_test.rb"]\nend\n\n'
        "task default: :test\n",
        encoding="utf-8",
    )
    test_dir = tmp_path / "test"
    test_dir.mkdir()
    (test_dir / "work_test.rb").write_text(
        'require "minitest/autorun"\n\n'
        "class WorkTest < Minitest::Test\n"
        "  def test_work\n"
        "    buf = (0...100_000).to_a\n"
        "    assert_equal 100_000, buf.length\n  end\nend\n",
        encoding="utf-8",
    )
    rep = measure(cwd=str(tmp_path), label="it-ruby", repeat=1, warmup=0, timeout_s=300)
    assert rep["passed"] is True, rep.get("stderr_tail")
    assert rep["command"] == "rake test"
    assert rep["measurement"]["language"] == "ruby"
    assert rep["metrics"]["ET_wall_s"] > 0
    assert rep["metrics"]["ET_cpu_s"] >= 0
