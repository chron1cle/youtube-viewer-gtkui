#!/usr/bin/env bash
# Run the whole smoke-test suite.
#
#   ./tests/run.sh            everything
#   ./tests/run.sh static     one suite (static | backend | frontend)
#
# The frontend suite needs a display: it drives real windows and takes real
# screenshots into $YTV_SHOT_DIR (default: shots/ in the repo root).
set -uo pipefail

cd "$(dirname "${0}")"
export YTV_SHOT_DIR="${YTV_SHOT_DIR:-$(cd .. && pwd)/shots}"
mkdir -p "$YTV_SHOT_DIR"

# Sandbox the config dir so tests never touch the user's real lists: a test
# run killed mid-swap once left the real youtube_users.txt holding test
# data. The bridge honours YTV_CONFIG_DIR; seed it with the real conf (with
# its absolute file paths redirected) and the API key.
if [[ -z "${YTV_CONFIG_DIR:-}" ]]; then
  SANDBOX=$(mktemp -d "${TMPDIR:-/tmp}/ytv-test-conf.XXXXXX")
  real="${XDG_CONFIG_HOME:-$HOME/.config}/youtube-viewer"
  if [[ -f "$real/gtk-youtube-viewer.conf" ]]; then
    sed 's|\$ENV{HOME}/\.config/youtube-viewer|'"$SANDBOX"'|g' \
        "$real/gtk-youtube-viewer.conf" > "$SANDBOX/gtk-youtube-viewer.conf"
  fi
  [[ -f "$real/api.json" ]] && cp "$real/api.json" "$SANDBOX/"
  mkdir -p "$SANDBOX/playlists"
  # The two special lists exist in any used config dir; local.playlists marks
  # them by path, so seed them or the "special" assertion has nothing to see.
  touch "$SANDBOX/playlists/watched_videos.txt" "$SANDBOX/playlists/saved_videos.txt"
  export YTV_CONFIG_DIR="$SANDBOX"
fi

suites=("${@:-static backend frontend}")
[[ $# -gt 0 ]] && suites=("$@")

# Same interpreter as run.sh: .venv carries python-mpv, so the embedded
# player tests actually run there instead of skipping.
# (run.sh has already cd'd into tests/, so the path is plain relative)
PYTHON="python3"
[[ -x ../.venv/bin/python ]] && PYTHON=../.venv/bin/python

status=0
for suite in ${suites[@]}; do
    file="test_${suite}.py"
    if [[ ! -f "$file" ]]; then
        echo "no such suite: $suite"
        status=1
        continue
    fi
    if ! "$PYTHON" "$file"; then
        status=1
    fi
done

if (( status )); then
    echo -e "\n\033[31mFAILED\033[0m  screenshots in $YTV_SHOT_DIR"
else
    echo -e "\n\033[32mALL SUITES PASSED\033[0m  screenshots in $YTV_SHOT_DIR"
fi
exit $status
