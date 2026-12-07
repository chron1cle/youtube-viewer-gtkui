#!/usr/bin/env bash
# Install (or remove) the GTK4 YouTube Viewer: dependency checks, a virtualenv
# with the embedded-player extras, and an app-launcher entry.
#
#   ./install.sh               install / update
#   ./install.sh --uninstall   remove the launcher entry and icon
#   ./install.sh --launcher    only (re)install the launcher entry
#
# Safe to re-run: every step is idempotent, and your virtualenv is left alone
# by --uninstall (delete .venv yourself if you want it gone).
set -euo pipefail
cd "$(dirname "$0")"
REPO=$(pwd -P)

APP_ID="app.youtubeviewer.next"
ICON_NAME="youtube-viewer-gtkui"
DESKTOP_FILE="$HOME/.local/share/applications/$APP_ID.desktop"
ICON_FILE="$HOME/.local/share/icons/hicolor/scalable/apps/$ICON_NAME.svg"

step() { printf '\n\033[1;36m==>\033[0m %s\n' "$1"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$1"; }
warn() { printf '  \033[33m[!]\033[0m %s\n' "$1"; }
die()  { printf '  \033[31m[x]\033[0m %s\n' "$1" >&2; exit 1; }

refresh_caches() {
    command -v update-desktop-database >/dev/null &&
        update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
    command -v gtk-update-icon-cache >/dev/null &&
        gtk-update-icon-cache -q "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
}

uninstall() {
    step "Uninstalling launcher"
    rm -f "$DESKTOP_FILE" "$ICON_FILE"
    refresh_caches
    echo "  Removed the launcher entry and icon."
    echo "  The repo and its .venv were left in place: $REPO"
}

install_launcher() {
    step "Installing launcher entry"
    install -Dm644 ytvnext/data/icon.svg "$ICON_FILE"
    cat >"$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=YouTube Viewer
Comment=Search, subscribe and play YouTube videos — GTK4
Exec=$REPO/run.sh
Icon=$ICON_NAME
Terminal=false
Categories=AudioVideo;Network;Player;
StartupWMClass=$APP_ID
EOF
    refresh_caches
    ok "$DESKTOP_FILE"
    echo "  Launch it from the app launcher as \"YouTube Viewer\"."
}

check_deps() {
    step "Checking system dependencies"

    perl -MWWW::YoutubeViewer -e1 2>/dev/null ||
        die "The Perl module WWW::YoutubeViewer is required.
      Arch:   sudo pacman -S youtube-viewer-git   (or build from the AUR)
      other:  sudo cpanm WWW::YoutubeViewer"
    ok "WWW::YoutubeViewer $(perl -MWWW::YoutubeViewer -e 'print $WWW::YoutubeViewer::VERSION')"

    python3 -c '
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw  # noqa
' 2>/dev/null ||
        die "python3 needs PyGObject with GTK 4 and libadwaita (Arch: python-gobject gtk4 libadwaita)."
    ok "python-gobject, GTK 4, libadwaita"

    command -v mpv >/dev/null ||
        warn "mpv not found — playback will not work until it is installed."
    command -v yt-dlp >/dev/null ||
        warn "yt-dlp not found — downloads and the browser subscription import need it."

    if [[ -f "$HOME/.config/youtube-viewer/api.json" ]]; then
        ok "api.json (~/.config/youtube-viewer)"
    else
        warn "No ~/.config/youtube-viewer/api.json — the app needs a YouTube
       Data API v3 key to browse. See the README's Setup section."
    fi
}

install_venv() {
    step "Creating virtualenv (system packages visible)"
    if [[ -x .venv/bin/python ]]; then
        ok ".venv already exists"
    elif command -v uv >/dev/null; then
        uv venv --system-site-packages .venv && ok ".venv (uv)"
    else
        python3 -m venv --system-site-packages .venv && ok ".venv (python3 -m venv)"
    fi

    step "Installing embedded-player extras (python-mpv, cffi, PyOpenGL)"
    if command -v uv >/dev/null; then
        uv pip install --python .venv python-mpv cffi PyOpenGL
    else
        .venv/bin/pip install --quiet python-mpv cffi PyOpenGL
    fi
    .venv/bin/python -c 'import mpv' 2>/dev/null &&
        ok "embedded player ready" ||
        warn "python-mpv did not import; playback will fall back to an external mpv window."
}

case "${1:-}" in
    --uninstall) uninstall ;;
    --launcher)  install_launcher ;;
    "")          check_deps; install_venv; install_launcher ;;
    *)           echo "usage: $0 [--uninstall|--launcher]" >&2; exit 2 ;;
esac
