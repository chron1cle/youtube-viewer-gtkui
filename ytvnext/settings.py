"""Settings backed by the original ``gtk-youtube-viewer.conf``.

The file is Perl source, so the backend owns reading and writing it. This class
is a cache in front of that: the UI reads synchronously, writes are coalesced
and flushed back through the bridge a moment later.
"""

from __future__ import annotations

from gi.repository import GLib

from . import log

# Mirrors the defaults in gtk-youtube-viewer, used only until the real file
# has been read (and for keys the file has never carried).
DEFAULTS = {
    "show_thumbs": 1,
    "clear_search_list": 1,
    "maxResults": 10,
    "resolution": "best",
    "audio_quality": "best",
    "split_videos": 1,
    "dash_segmented": 1,
    "prefer_mp4": 0,
    "prefer_av1": 0,
    "ignore_av1": 0,
    "hfr": 1,
    "get_captions": 1,
    "auto_captions": 0,
    "thumbnail_type": "medium",
    "video_min_seconds": 0,
    "hide_shorts": 0,
    "watch_history": 1,
    "watch_history_color": "blue",
    "save_titles_to_history": 0,
    "recent_history": 10,
    "history": 1,
    "save_watched_to_history": 0,
    "autolike_watched": 0,
    "single_click_play": 0,
    "fullscreen": 0,
    "audio_only": 0,
    "embedded_player": 1,
    "related_videos": 1,
    "safe_search": "moderate",
    "active_safeSearch_combobox": 1,
    "hl": "en_US",
    "youtube_video_url": "https://www.youtube.com/watch?v=%s",
    "youtube_playlist_url": "https://www.youtube.com/playlist?list=%s",
    "youtube_channel_url": "https://www.youtube.com/channel/%s",
    "regionCode": None,
    "timeout": None,
    "http_proxy": None,
    "user_agent": None,
    "env_proxy": 1,
    "debug": 0,
    "ytdl": 1,
    "tooltips": 1,
    "tooltip_max_len": 512,
    "comments_order": "time",
    "comments_width": 80,
    "subscription_videos_per_channel": 20,
    "downloads_dir": None,
    "web_browser": None,
    "video_player_selected": None,
    "appearance": "default",
}

FLUSH_DELAY_MS = 400


class Settings:
    def __init__(self, bridge):
        self._bridge = bridge
        self._data = dict(DEFAULTS)
        self._dirty: dict = {}
        self._flush_source = None
        self._listeners: list = []
        self.ready = False
        self.path = None

    # -- loading -----------------------------------------------------------

    def load(self, on_done=None, on_error=None):
        def done(result):
            config = (result or {}).get("config") or {}
            self._data.update(config)
            self.path = (result or {}).get("file")
            self.ready = True
            self._notify()
            if on_done:
                on_done(self)

        def failed(exc):
            if on_error:
                on_error(exc)

        self._bridge.call_async("config.get", on_result=done, on_error=failed)

    # -- access ------------------------------------------------------------

    def get(self, key, default=None):
        value = self._data.get(key, DEFAULTS.get(key, default))
        return default if value is None and default is not None else value

    def get_bool(self, key) -> bool:
        return bool(self.get(key, 0))

    def get_int(self, key, fallback: int = 0) -> int:
        try:
            return int(self.get(key, fallback))
        except (TypeError, ValueError):
            return fallback

    def get_str(self, key, fallback: str = "") -> str:
        value = self.get(key, fallback)
        return fallback if value is None else str(value)

    def set(self, key, value):
        if isinstance(value, bool):
            value = int(value)
        if self._data.get(key) == value:
            return
        self._data[key] = value
        self._dirty[key] = value
        self._notify(key)
        self._schedule_flush()

    # -- saving ------------------------------------------------------------

    def _schedule_flush(self):
        if self._flush_source is not None:
            GLib.source_remove(self._flush_source)
        self._flush_source = GLib.timeout_add(FLUSH_DELAY_MS, self._flush)

    def _flush(self):
        self._flush_source = None
        patch, self._dirty = self._dirty, {}
        if not patch:
            return GLib.SOURCE_REMOVE

        self._bridge.call_async("config.set", on_error=self._save_failed, config=patch)
        return GLib.SOURCE_REMOVE

    def flush_now(self):
        """Write pending changes synchronously; called before the bridge dies."""
        if self._flush_source is not None:
            GLib.source_remove(self._flush_source)
            self._flush_source = None
        patch, self._dirty = self._dirty, {}
        if not patch or not self._bridge.alive:
            return
        try:
            self._bridge.call("config.set", config=patch)
        except Exception as exc:  # noqa: BLE001 - shutdown path
            self._save_failed(exc)

    def _save_failed(self, exc):
        log.warn(f"could not save settings: {exc}")

    # -- change notification ----------------------------------------------

    def connect_changed(self, callback):
        self._listeners.append(callback)

    def _notify(self, key: str | None = None):
        for listener in list(self._listeners):
            listener(key)
