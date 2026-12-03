#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
rm -f apply_ai.db*
.venv/bin/pytest -v
rm -f apply_ai.db*
