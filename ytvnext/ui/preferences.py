"""A real preferences window.

The original frontend dumped the %CONFIG hash into a text view and asked you to
edit Perl by hand. This edits the same keys through proper widgets and saves
them automatically.
"""

from __future__ import annotations

import weakref

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk  # noqa: E402

RESOLUTIONS = [
    ("best", "Best available"),
    ("2160", "2160p"),
    ("1440", "1440p"),
    ("1080", "1080p"),
    ("720", "720p"),
    ("480", "480p"),
    ("360", "360p"),
    ("240", "240p"),
]

AUDIO_QUALITY = [("best", "Best available"), ("low", "Low (save bandwidth)")]

THUMBNAIL_SIZES = [
    ("default", "Default"),
    ("medium", "Medium"),
    ("high", "High"),
    ("standard", "Standard"),
    ("maxres", "Maximum resolution"),
]

SAFE_SEARCH = [("none", "Off"), ("moderate", "Moderate"), ("strict", "Strict")]

COMMENT_ORDER = [("time", "Newest first"), ("relevance", "Most relevant")]

THEMES = [("default", "Follow system"), ("light", "Light"), ("dark", "Dark")]

ENTRY_DEBOUNCE_MS = 700


# -- row builders ----------------------------------------------------------


def _switch(group, settings, key, title, subtitle=None):
    row = Adw.SwitchRow(title=title, subtitle=subtitle)
    row.set_active(settings.get_bool(key))
    # notify:: passes (widget, pspec): a one-argument lambda raises and the
    # setting is silently never written.
    row.connect("notify::active", lambda r, _p: settings.set(key, r.get_active()))
    group.add(row)
    return row


def _combo(group, settings, key, title, options, subtitle=None):
    values = [value for value, _label in options]
    row = Adw.ComboRow(
        title=title,
        subtitle=subtitle,
        model=Gtk.StringList.new([label for _value, label in options]),
    )

    current = settings.get_str(key, values[0])
    row.set_selected(values.index(current) if current in values else 0)

    def on_changed(widget, _pspec):
        index = widget.get_selected()
        if 0 <= index < len(values):
            settings.set(key, values[index])

    row.connect("notify::selected", on_changed)
    group.add(row)
    return row


def _spin(group, settings, key, title, lower, upper, step, subtitle=None):
    adjustment = Gtk.Adjustment(
        value=settings.get_int(key, lower),
        lower=lower,
        upper=upper,
        step_increment=step,
        page_increment=step * 5,
    )
    row = Adw.SpinRow(adjustment=adjustment, title=title, subtitle=subtitle)
    row.connect("notify::value", lambda r, _p: settings.set(key, int(r.get_value())))
    group.add(row)
    return row


# Every live text row, so the window can flush them all when it closes. A
# WeakKeyDictionary: rows the window drops stop being flushed automatically.
_ENTRY_ROWS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


class _EntryRow:
    """A text row that writes itself back to the backend config.

    The debounce state lives on an object, not in a closure: the row outlives the
    function that built it, and Python 3.14 clears frame cells when a frame is
    collected, which turned a captured variable into a NameError on window close.
    """

    def __init__(self, group, settings, key, title, hint=""):
        self.settings = settings
        self.key = key
        self._pending = None

        # Adw.EntryRow is a two-line row: it has a title and a text field, but no
        # subtitle and no placeholder. Asking for either raises at runtime, so the
        # hint goes on the tooltip instead.
        self.row = Adw.EntryRow(title=title)
        self.row.set_text(settings.get_str(key))
        if hint:
            self.row.set_tooltip_text(hint)

        self.row.connect("changed", self._on_changed)
        _ENTRY_ROWS[self.row] = self
        group.add(self.row)

    def flush(self):
        """Write the current text to the config right now."""
        if self._pending is not None:
            GLib.source_remove(self._pending)
            self._pending = None
        self.settings.set(self.key, self.row.get_text().strip() or None)

    def _on_changed(self, _row):
        if self._pending is not None:
            GLib.source_remove(self._pending)
        self._pending = GLib.timeout_add(ENTRY_DEBOUNCE_MS, self._flush_now)
        return GLib.SOURCE_REMOVE

    def _flush_now(self):
        self._pending = None
        self.settings.set(self.key, self.row.get_text().strip() or None)
        return GLib.SOURCE_REMOVE


def _descendants(widget):
    """Every widget under `widget`, in depth-first order."""
    out = []
    child = widget.get_first_child()
    while child is not None:
        out.append(child)
        out.extend(_descendants(child))
        child = child.get_next_sibling()
    return out


def flush_entry_rows(widget):
    """Save every pending text row inside `widget`, right now.

    The debounce timer is the only thing holding the last keystroke, and a
    closed window never runs it again. Rows cannot flush themselves on unmap:
    a row on a page that was never shown was never mapped either, so unmap
    never fires for it. The window's close-request is the one dependable moment.
    """
    for row in _descendants(widget):
        controller = _ENTRY_ROWS.get(row)
        if controller is not None:
            controller.flush()


def _page(title, icon_name, description=None):
    page = Adw.PreferencesPage(title=title, icon_name=icon_name)
    if description:
        page.set_description(description)
    return page


def _group(page, title=None, description=None):
    group = Adw.PreferencesGroup()
    if title:
        group.set_title(title)
    if description:
        group.set_description(description)
    page.add(group)
    return group


# -- pages -----------------------------------------------------------------


def _playback_page(settings):
    page = _page("Playback", "media-playback-start-symbolic")

    group = _group(page, "Streams", "How the stream handed to mpv is chosen.")
    _combo(group, settings, "resolution", "Maximum resolution", RESOLUTIONS)
    _combo(group, settings, "audio_quality", "Audio quality", AUDIO_QUALITY)
    _switch(
        group,
        settings,
        "split_videos",
        "Separate audio and video",
        "Higher quality; mpv receives two streams instead of one file",
    )
    _switch(group, settings, "dash_segmented", "Use DASH streams")
    _switch(group, settings, "hfr", "Allow high frame rate video", "Prefer 60fps when available")
    _switch(group, settings, "prefer_mp4", "Prefer MP4 / H.264")
    _switch(group, settings, "ignore_av1", "Avoid AV1", "Useful on hardware without AV1 decoding")

    group = _group(page, "Subtitles")
    _switch(group, settings, "get_captions", "Download subtitles when available")
    _switch(group, settings, "auto_captions", "Allow auto-generated subtitles")

    group = _group(page, "Behaviour")
    _switch(
        group,
        settings,
        "embedded_player",
        "Play videos in this window",
        "Turn off to always hand videos to the external mpv",
    )
    _switch(
        group,
        settings,
        "related_videos",
        "Show recommended videos",
        "The row of suggestions under the player on the details page",
    )
    _switch(group, settings, "fullscreen", "Start the player fullscreen")
    _switch(group, settings, "audio_only", "Audio only", "Play the audio track without video")
    _switch(
        group,
        settings,
        "autolike_watched",
        "Automatically like what I play",
        "Requires being signed in",
    )

    return page


def _appearance_page(settings, style_manager):
    page = _page("Appearance", "preferences-desktop-appearance-symbolic")

    group = _group(page, "Theme")
    row = _combo(group, settings, "appearance", "Colour scheme", THEMES)

    # `DEFAULT` is libadwaita's name for "follow the system preference"; there is
    # no FOLLOW_PREFERRED, and asking for one used to take the whole window down.
    schemes = {
        "default": Adw.ColorScheme.DEFAULT,
        "light": Adw.ColorScheme.FORCE_LIGHT,
        "dark": Adw.ColorScheme.FORCE_DARK,
    }

    def apply_theme(_row, _pspec):
        style_manager.set_color_scheme(schemes.get(settings.get_str("appearance", "default"), Adw.ColorScheme.DEFAULT))

    row.connect("notify::selected", apply_theme)
    apply_theme(row, None)

    group = _group(page, "Results")
    _switch(group, settings, "show_thumbs", "Show thumbnails")
    _switch(group, settings, "tooltips", "Show description tooltips on cards")
    _spin(group, settings, "tooltip_max_len", "Maximum tooltip length", 0, 2000, 50)

    return page


def _browse_page(settings):
    page = _page("Browse", "system-search-symbolic")

    group = _group(page, "Search")
    _spin(group, settings, "maxResults", "Results per page", 5, 50, 5)
    _combo(group, settings, "safe_search", "Safe search", SAFE_SEARCH)
    _combo(group, settings, "thumbnail_type", "Thumbnail size", THUMBNAIL_SIZES)
    _switch(group, settings, "clear_search_list", "Replace results with each new search")
    _spin(
        group,
        settings,
        "video_min_seconds",
        "Skip videos shorter than",
        0,
        600,
        10,
        "Seconds; 0 keeps everything",
    )
    _switch(
        group,
        settings,
        "hide_shorts",
        "Hide Shorts",
        "Exclude YouTube Shorts (a minute or less) from search and subscription results",
    )

    group = _group(page, "History")
    _switch(group, settings, "watch_history", "Remember watched videos",
            "Watched titles are tinted in the results")
    _switch(group, settings, "save_titles_to_history",
            "Save watched video titles to history",
            "Stored alongside search keywords, never offered as keywords")
    _spin(group, settings, "recent_history", "Recent searches to show", 0, 50, 1)

    group = _group(page, "Subscriptions")
    _spin(group, settings, "subscription_videos_per_channel", "Videos per channel", 1, 50, 1)

    group = _group(page, "Downloads")
    _EntryRow(
        group,
        settings,
        "downloads_dir",
        "Downloads folder",
        hint="Where yt-dlp saves videos. Empty uses the Downloads folder.",
    )
    _EntryRow(
        group,
        settings,
        "ytdl_cmd",
        "Downloader command",
        hint="Empty auto-detects: yt-dlp, then youtube-dl.",
    )

    group = _group(page, "Comments")
    _combo(group, settings, "comments_order", "Comment order", COMMENT_ORDER)
    _spin(group, settings, "comments_width", "Wrap comments at", 40, 200, 10, "Characters")

    return page


def _network_page(settings):
    page = _page("Network", "network-server-symbolic")

    group = _group(page, "Connection")
    _switch(group, settings, "env_proxy", "Use proxies from the environment")
    _EntryRow(group, settings, "http_proxy", "Proxy", hint="e.g. http://proxy:3128. Empty means no proxy.")
    _EntryRow(group, settings, "user_agent", "User agent", hint="Leave empty to use the default user agent.")
    _spin(group, settings, "timeout", "Request timeout", 0, 120, 5, "Seconds; 0 uses the default")

    return page


def _api_key_group(page, ctx):
    group = _group(
        page,
        "API Key",
        "YouTube Data API v3 credentials, stored in api.json next to the "
        "config file and shared with the original frontend. Press Enter or "
        "the check icon to save; the new key takes effect immediately.",
    )

    rows = {}
    for name, title, secret in (
        ("key", "API key", True),
        ("client_id", "Client ID", False),
        ("client_secret", "Client secret", True),
    ):
        # Adw.EntryRow has no password mode on this libadwaita; the
        # dedicated PasswordEntryRow does the dots and the reveal toggle.
        row = (Adw.PasswordEntryRow if secret else Adw.EntryRow)(title=title)
        row.set_show_apply_button(True)
        rows[name] = row
        group.add(row)

    status = Adw.ActionRow(title="Reading api.json…")
    status.set_subtitle_selectable(True)
    group.add(status)

    def show(creds):
        for name, row in rows.items():
            row.set_text(creds.get(name) or "")
        has_key = bool((creds.get("key") or "").strip())
        status.set_title("API key is set" if has_key else "No API key set yet")
        status.set_subtitle(creds.get("file") or "")

    def load():
        def ok(result):
            show(result or {})

        def failed(exc):
            status.set_title(f"Could not read api.json: {exc}")

        ctx.bridge.call_async("api.get", on_result=ok, on_error=failed)

    def save(_row):
        args = {name: row.get_text().strip() for name, row in rows.items()}

        def ok(result):
            show({**args, "file": (result or {}).get("file")})
            ctx._window.toast("API key saved")

        def failed(exc):
            ctx._window.toast(f"Could not save the API key: {exc}", error=True)

        ctx.bridge.call_async("api.set", on_result=ok, on_error=failed, **args)

    for row in rows.values():
        row.connect("apply", save)

    load()
    return group


def _advanced_page(ctx):
    settings = ctx.settings
    page = _page("Advanced", "applications-system-symbolic")

    _api_key_group(page, ctx)

    group = _group(page, "Backend")
    _EntryRow(group, settings, "hl", "Language", hint="Language code, e.g. en_US.")
    _EntryRow(group, settings, "regionCode", "Region", hint="Two-letter region code, e.g. US.")
    _switch(group, settings, "ytdl", "Fall back to youtube-dl", "For videos the API cannot resolve")
    _switch(group, settings, "debug", "Verbose logging", "Written to the terminal that started the app")

    group = _group(page, "Configuration")
    row = Adw.ActionRow(title="Configuration file", subtitle=settings.path or "~/.config/youtube-viewer/gtk-youtube-viewer.conf")
    row.set_subtitle_selectable(True)
    group.add(row)

    note = Adw.ActionRow(
        title="Shared with the original frontend",
        subtitle="Every change here is written straight to gtk-youtube-viewer.conf, so the "
        "Perl app and this one always agree.",
    )
    note.set_subtitle_lines(0)  # 0 = as many lines as the text needs
    group.add(note)

    return page


class PreferencesWindow(Adw.PreferencesWindow):
    __gtype_name__ = "YtvPreferencesWindow"

    def __init__(self, ctx):
        super().__init__()

        self.set_title("Preferences")
        self.set_search_enabled(True)

        style_manager = Adw.StyleManager.get_default()

        # Kept as a list so the window can be inspected (and tested) without
        # reaching into Adw.PreferencesWindow's internals.
        self.pages = [
            _playback_page(ctx.settings),
            _appearance_page(ctx.settings, style_manager),
            _browse_page(ctx.settings),
            _network_page(ctx.settings),
            _advanced_page(ctx),
        ]
        for page in self.pages:
            self.add(page)

        # Never lose the last keystroke to a window closed mid-debounce.
        self.connect("close-request", self._on_close)

    def _on_close(self, *_):
        flush_entry_rows(self)
        return False
