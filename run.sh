#!/usr/bin/env bash
# Launch the GTK4 front end.
#
# The embedded player needs python-mpv + cffi; those live in .venv when it
# exists (created with `uv venv --system-site-packages`). Without it the app
# still runs and plays through the external mpv.
set -euo pipefail
cd "$(dirname "$0")"
if [[ -x .venv/bin/python ]]; then
    exec .venv/bin/python -m ytvnext "$@"
fi
exec python3 -m ytvnext "$@"
