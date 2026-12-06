"""The playlist page: header and its videos.

Opened from a playlist card, not from the sidebar. The header comes from
`playlists.info`, the video grid from `playlists.videos` (which pages through
the playlist items).
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk, Pango  # noqa: E402

from .cards import ThumbPicture  # noqa: E402
from .results import ResultsGrid  # noqa: E402

COVER_WIDTH, COVER_HEIGHT = 300, 169
MAX_WIDTH = 860
DESCRIPTION_FOLD = 240

# playlists.list answers for these prefixes only; RD... radio mixes and
# other auto-generated ids have to go to the browser instead.
BROWSABLE_PREFIXES = ("PL", "UU", "PU", "FL", "OL")


def browsable(card: dict | None) -> bool:
    return bool(card) and card.get("kind") == "playlist" and str(card.get("id", "")).startswith(
        BROWSABLE_PREFIXES
    )


class PlaylistPage(Gtk.Box):
    """Header + videos for one playlist."""

    __gtype_name__ = "YtvPlaylistPage"

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.ctx = win.ctx
        self._card: dict | None = None
        self._playlist_id: str | None = None
        self._token = None
        self._in_flight = False
        self._pending_videos_error = None

        back = Gtk.Button(label="Back")
        back.add_css_class("flat")
        back.set_halign(Gtk.Align.START)
        back.set_margin_start(18)
        back.set_margin_top(12)
        back.connect("clicked", lambda *_: self.win._leave_playlist())
        self.append(back)

        self._stack = Gtk.Stack()
        self._stack.set_vexpand(True)
        self._stack.set_hexpand(True)
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        spinner = Adw.Spinner()
        spinner.set_size_request(48, 48)
        spinner.set_halign(Gtk.Align.CENTER)
        spinner.set_valign(Gtk.Align.CENTER)
        spinner.set_vexpand(True)

        self._content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._content.set_halign(Gtk.Align.CENTER)
        # GTK4 has no max-width request: keep the column at most MAX_WIDTH
        # wide by asking for exactly min(MAX_WIDTH, page width) as its
        # minimum. A fixed 860 floor would clip on narrow windows.
        self.connect("notify::width", self._fit_width)

        self._header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._header.set_margin_top(20)
        self._header.set_margin_bottom(12)
        self._header.set_margin_start(18)
        self._header.set_margin_end(18)

        self.grid = ResultsGrid(self.ctx.loader)
        self.grid.connect("play", lambda _w, card: win.play_card(card))
        self.grid.connect("menu", lambda _w, name, card, param: win.card_menu(name, card, param))
        self.grid.connect("load-more", lambda *_: self._fetch_videos(self._token))

        self._content.append(self._header)
        self._content.append(self.grid)

        self._status = Adw.StatusPage()
        self._status.set_vexpand(True)
        self._status_button = Gtk.Button(label="Retry")
        self._status_button.add_css_class("suggested-action")
        self._status_button.set_halign(Gtk.Align.CENTER)
        self._status_button.connect("clicked", lambda *_: self.open_card(self._card))
        self._status.set_child(self._status_button)

        self._stack.add_named(self._content, "content")
        self._stack.add_named(spinner, "loading")
        self._stack.add_named(self._status, "status")
        self.append(self._stack)

    def _fit_width(self, *_):
        self._content.set_size_request(min(MAX_WIDTH, self.get_width()), -1)

    # -- opening -----------------------------------------------------------

    def open_card(self, card: dict | None):
        if not card or card.get("kind") != "playlist":
            return

        self._card = card
        self._playlist_id = card.get("id")
        self._token = None
        self._in_flight = False
        self._pending_videos_error = None

        while (child := self._header.get_first_child()) is not None:
            self._header.remove(child)
        self.grid.clear()
        self._stack.set_visible_child_name("loading")

        self.ctx.bridge.call_async(
            "playlists.info",
            on_result=self._show_header,
            on_error=self._on_info_error,
            playlist_id=self._playlist_id,
        )
        self._fetch_videos()

    # -- header ------------------------------------------------------------

    def _show_header(self, info):
        info = info or {}

        self.win.title_widget.set_title(info.get("title") or "Playlist")
        self.win.title_widget.set_subtitle("Playlist")

        cover = ThumbPicture()
        cover.set_size_request(COVER_WIDTH, COVER_HEIGHT)
        cover.set_content_fit(Gtk.ContentFit.COVER)
        cover.add_css_class("ytv-thumb")
        cover.set_valign(Gtk.Align.START)
        self.ctx.loader.load(
            info.get("thumbnail") or "",
            lambda tex, p=cover: tex is not None and p.set_paintable(tex),
        )

        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        column.set_hexpand(True)
        column.set_valign(Gtk.Align.CENTER)

        title = Gtk.Label(label=info.get("title") or "(playlist)")
        title.add_css_class("title-2")
        title.set_wrap(True)
        title.set_xalign(0)

        meta = Gtk.Label(xalign=0)
        meta.add_css_class("caption")
        meta.add_css_class("dim-label")
        meta.set_wrap(True)
        count = info.get("count") or 0
        meta.set_text("  ·  ".join(b for b in (
            info.get("author"),
            f"{count} videos" if count else "",
        ) if b))

        play_all = Gtk.Button(label="Play All")
        play_all.add_css_class("suggested-action")
        play_all.set_halign(Gtk.Align.START)
        play_all.connect("clicked", lambda *_: self._play_all(info))

        save = Gtk.Button(label="Save to My Playlists")
        save.add_css_class("pill")
        save.set_halign(Gtk.Align.START)
        save.connect(
            "clicked",
            lambda *_: self.win.save_playlist_local(self._playlist_id, info.get("title")),
        )

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        actions.set_halign(Gtk.Align.START)
        actions.append(play_all)
        actions.append(save)

        column.append(title)
        column.append(meta)
        column.append(actions)

        header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
        header_row.append(cover)
        header_row.append(column)
        self._header.append(header_row)

        description = (info.get("description") or "").strip()
        if description:
            self._header.append(self._description(description))

        author_id = info.get("author_id")
        if author_id:
            by_channel = Gtk.Button(label=f"More by {info.get('author') or 'this channel'}")
            by_channel.add_css_class("flat")
            by_channel.set_halign(Gtk.Align.START)
            by_channel.connect(
                "clicked",
                lambda *_: self.win.show_channel({"kind": "channel", "id": author_id,
                                                  "title": info.get("author") or ""}),
            )
            self._header.append(by_channel)

        self._header.append(Gtk.Separator())

        self._stack.set_visible_child_name("content")
        if self._pending_videos_error:
            message = self._pending_videos_error
            self._pending_videos_error = None
            self._show_videos_error(message)

    def _description(self, text: str) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        label = Gtk.Label(xalign=0)
        label.set_wrap(True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_selectable(True)
        label.set_xalign(0)

        if len(text) <= DESCRIPTION_FOLD:
            label.set_text(text)
            box.append(label)
            return box

        head = text[:DESCRIPTION_FOLD].rsplit("\n", 1)[0]
        label.set_text(head + "…")

        toggle = Gtk.Button(label="Show more")
        toggle.add_css_class("flat")
        toggle.set_halign(Gtk.Align.START)

        def unfold(*_):
            if toggle.get_label() == "Show more":
                label.set_text(text)
                toggle.set_label("Show less")
            else:
                label.set_text(head + "…")
                toggle.set_label("Show more")

        toggle.connect("clicked", unfold)
        box.append(label)
        box.append(toggle)
        return box

    def _play_all(self, info: dict):
        """Hand the playlist URL to mpv; it expands the entries itself."""
        found = self.ctx.player_path
        if not found:
            self.win.toast("No media player found (install mpv)", error=True)
            return
        from .cards import youtube_url

        url = youtube_url({"kind": "playlist", "id": info.get("id") or self._playlist_id}, self.ctx.settings)
        try:
            self.ctx.player.play(found, url, title=info.get("title") or "playlist")
            self.win.toast(f"Playing {info.get('title') or 'playlist'} in mpv")
        except Exception as exc:  # noqa: BLE001
            self.win.toast(f"Could not start mpv: {exc}", error=True)

    # -- videos ------------------------------------------------------------

    def _fetch_videos(self, token=None):
        if self._in_flight or not self._playlist_id:
            return
        self._in_flight = True
        self.grid.set_loading(True)

        args = {"playlist_id": self._playlist_id}
        if token:
            args["page_token"] = token

        self.ctx.bridge.call_async(
            "playlists.videos",
            on_result=self._on_videos,
            on_error=self._on_videos_error,
            **args,
        )

    def _on_videos(self, result):
        self._in_flight = False
        items = (result or {}).get("items") or []
        self._token = (result or {}).get("next")

        self.grid.add_cards(items)
        self.grid.set_has_more(bool(self._token))
        self._stack.set_visible_child_name("content")

        if self.grid.count == 0:
            self.grid.show_empty(
                "No videos",
                "This playlist has no public videos.",
                "folder-open-symbolic",
            )

    def _on_videos_error(self, exc):
        self._in_flight = False
        message = str(exc).strip()

        if self._header.get_first_child() is not None:
            self._show_videos_error(message)
        else:
            # The header has not landed yet; show this once it does.
            self._pending_videos_error = message

    def _show_videos_error(self, message: str):
        self.grid.set_loading(False)
        self.grid.show_error(message, lambda: self._fetch_videos())

    def _on_info_error(self, exc):
        self._in_flight = False
        self._stack.set_visible_child_name("status")
        self._status.set_title("Could not open the playlist")
        self._status.set_description(str(exc).strip())
