#!/usr/bin/env sh
# Start the demo board: seeds a synthetic history, runs a live crew, prints the URL.
# Extra arguments are passed through, e.g.  scripts/demo.sh --port 9000
set -eu
cd "$(dirname "$0")/.."
command -v uv >/dev/null 2>&1 || { echo "uv is required: https://docs.astral.sh/uv/" >&2; exit 1; }
uv sync --quiet
exec uv run dispatch serve --demo "$@"
