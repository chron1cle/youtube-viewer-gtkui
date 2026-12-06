"""Recognise pasted YouTube URLs and IDs in the search box.

The original app runs the search text through a handful of regexes first
(check_keywords in bin/gtk-youtube-viewer): a pasted video link plays or
opens instead of being searched for literally. Same rules, same order of
precedence: playlist URL, video URL, channel URL, then bare IDs.
"""

from __future__ import annotations

import re

# Mirrors WWW::YoutubeViewer::RegularExpressions from the original app.
_VIDEO_ID = r"[0-9A-Za-z_\-]{11}"
_GENERIC_NAME = r"[a-zA-Z0-9_.\-]{11,64}"
_CHANNEL_ID = rf"(?:[-.\w]+|{_GENERIC_NAME})"

_RE_PLAYLIST_URL = re.compile(rf"(?:playlist\?list|view_play_list\?p|list)=(?P<id>{_GENERIC_NAME})")
_RE_VIDEO_URL = re.compile(rf"(?:%3F|%2F|\b)(?:v|embed|shorts|youtu\.?be)(?:[=/]|%3D|%2F)(?P<id>{_VIDEO_ID})")
_RE_CHANNEL_URL = re.compile(rf"/channel/(?P<id>{_CHANNEL_ID})")
_RE_HANDLE_URL = re.compile(r"youtube\.com/@(?P<id>[\w.\-]{2,})(?:[/?]|%3F|%2F|\z)")
_RE_USER_URL = re.compile(r"/user/(?P<id>[-.\w]+)")
_RE_HANDLE = re.compile(r"^@[\w.\-]{2,}$")

_RE_BARE_VIDEO = re.compile(rf"^{_VIDEO_ID}$")
_RE_BARE_CHANNEL = re.compile(r"^UC[-\w]{10,61}$")
_RE_BARE_PLAYLIST = re.compile(rf"^(?:PL|UU|PU|RD){_GENERIC_NAME}$")


def parse(text: str) -> tuple[str, str] | None:
    """(kind, id) for pasted URLs/IDs, or None for ordinary search text.

    kind is one of "video", "channel", "playlist", "handle".
    """
    text = text.strip()
    if not text:
        return None

    # URLs first: a watch?v=X&list=Y link is about the playlist.
    if "://" in text or "www." in text or text.startswith("youtu"):
        if (m := _RE_PLAYLIST_URL.search(text)):
            return ("playlist", m.group("id"))
        if (m := _RE_VIDEO_URL.search(text)):
            return ("video", m.group("id"))
        if (m := _RE_CHANNEL_URL.search(text)):
            return ("channel", m.group("id"))
        if (m := _RE_HANDLE_URL.search(text)):
            return ("handle", m.group("id"))
        if (m := _RE_USER_URL.search(text)):
            return ("handle", m.group("id"))
        return None

    if text.startswith("@"):
        return ("handle", text[1:]) if _RE_HANDLE.match(text) else None

    # Bare IDs. UC... is a channel; other PL/UU/PU/RD-prefixed IDs are
    # playlists; a bare 11-char ID is a video (the original app's order).
    if _RE_BARE_CHANNEL.match(text):
        return ("channel", text)
    if _RE_BARE_PLAYLIST.match(text):
        return ("playlist", text)
    if _RE_BARE_VIDEO.match(text):
        return ("video", text)
    return None
