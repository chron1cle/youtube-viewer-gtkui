"""Downloading videos with yt-dlp (or youtube-dl).

The original app shells out to youtube-dl for its Download menu item and
keeps the tool choice in the config (`ytdl_cmd`, `downloads_dir`); we read
the same keys so both apps agree on where files land.
"""

from __future__ import annotations

import os
import shutil
import subprocess

from gi.repository import GLib


def find_downloader(configured: str | None = None) -> str | None:
    """The downloader to use: the configured command if it exists, else
    yt-dlp, else youtube-dl (the original app's order)."""
    for candidate in (configured, "yt-dlp", "youtube-dl"):
        if candidate:
            found = shutil.which(candidate)
            if found:
                return found
    return None


def downloads_dir(configured: str | None = None) -> str:
    """Where downloads go. The original app defaults to "." (the directory
    it was started in), which means nothing to a desktop app: fall back to
    the XDG Downloads folder instead."""
    if configured:
        expanded = os.path.expanduser(configured)
        if expanded not in (".", ""):
            return expanded
    xdg = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
    return xdg or os.path.expanduser("~/Downloads")


def download(found: str, url: str, directory: str) -> int:
    """Start a download detached; returns the pid so the caller can watch
    for it to finish."""
    os.makedirs(directory, exist_ok=True)
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [found, "--no-playlist", "-P", directory, url],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc.pid
