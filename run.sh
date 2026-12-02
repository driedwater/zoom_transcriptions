#!/bin/bash
set -e
cd "$(dirname "$0")"

if ! command -v uv >/dev/null 2>&1; then
    echo "uv is required to run zoom-transcriptions: https://docs.astral.sh/uv/"
    exit 1
fi

# Both are no-ops when already done; running them every time self-heals a
# failed first run and a Playwright upgrade that needs a newer Chromium.
uv sync
uv run playwright install chromium

exec uv run zoom-transcriptions --menu
