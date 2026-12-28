#!/usr/bin/env bash
# Pin the plugin to the released package. Run after the version is on PyPI, then commit
# plugins/code-performance/uv.lock. Claude's directory requires the lock file.
set -euo pipefail
cd "$(dirname "$0")/../plugins/code-performance"
uv lock --upgrade --no-config
