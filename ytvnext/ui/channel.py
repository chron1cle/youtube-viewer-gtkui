"""The channel page: who the channel is, and its uploads.

Opened from a channel card or a video's "Go to Channel" menu entry, not from
the sidebar. The header comes from `channels.info`, the uploads grid from
`channels.videos` (which pages through the uploads playlist).
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk, Pango  # noqa: E402

from .results import ResultsGrid  # noqa: E402

AVATAR_SIZE = 96
MAX_WIDTH = 860
DESCRIPTION_FOLD = 240


class ChannelPage(Gtk.Box):
    """Header + uploads for one channel."""

    __gtype_name__ = "YtvChannelPage"

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.ctx = win.ctx
        self._card: dict | None = None
        self._channel_id: str | None = None
        self._token = None
        self._in_flight = False
        self._fetch_seq = 0  # bumps per request round; late replies get dropped
        self._pending_videos_error = None
        self._mode = "videos"  # videos | popular | playlists | favorites
        self._resetting_toggles = False
        self._subscribed = False
        self._channel_title = ""

        back = Gtk.Button(label="Back")
        back.add_css_class("flat")
        back.set_halign(Gtk.Align.START)
        back.set_margin_start(18)
        back.set_margin_top(12)
        back.connect("clicked", lambda *_: self.win._leave_channel())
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

    @staticmethod
    def channel_id_for(card: dict | None) -> str | None:
        """The channel this card points at, whether it is one or lives on it."""
        if not card:
            return None
        if card.get("kind") == "channel":
            return card.get("id") or None
        return card.get("channel_id") or None

    def open_card(self, card: dict | None, mode: str = "videos"):
        channel_id = self.channel_id_for(card)
        if not channel_id:
            return

        self._card = card
        self._channel_id = channel_id
        self._token = None
        self._in_flight = False
        self._fetch_seq += 1
        self._pending_videos_error = None
        self._channel_title = "" if card.get("kind") != "channel" else (card.get("title") or "")
        self._set_mode(mode if mode in self.MODE_METHODS else "videos")
        self._subscribed = False  # until subs.list says otherwise
        self._apply_subscribe_label()

        while (child := self._header.get_first_child()) is not None:
            self._header.remove(child)
        self.grid.clear()
        self._stack.set_visible_child_name("loading")

        self.ctx.bridge.call_async(
            "channels.info",
            on_result=self._show_header,
            on_error=self._on_info_error,
            channel_id=channel_id,
        )
        self.ctx.bridge.call_async(
            "subs.list",
            on_result=self._show_subscribed,
            on_error=lambda *_: None,
        )
        self._fetch_videos()

    # -- header ------------------------------------------------------------

    def _show_header(self, info):
        info = info or {}
        self._channel_title = info.get("title") or ""

        # The header's title beats the originating card's (a video card's
        # title is the video, not the channel).
        self.win.title_widget.set_title(info.get("title") or "Channel")
        self.win.title_widget.set_subtitle("Channel")

        avatar = Gtk.Picture()
        avatar.set_size_request(AVATAR_SIZE, AVATAR_SIZE)
        avatar.set_content_fit(Gtk.ContentFit.COVER)
        avatar.add_css_class("ytv-channel-avatar")
        avatar.set_valign(Gtk.Align.START)
        self.ctx.avatar_loader.load(
            info.get("avatar") or "",
            lambda tex, p=avatar: tex is not None and p.set_paintable(tex),
        )

        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        column.set_hexpand(True)
        column.set_valign(Gtk.Align.CENTER)

        title = Gtk.Label(label=info.get("title") or "(channel)")
        title.add_css_class("title-2")
        title.set_wrap(True)
        title.set_xalign(0)

        meta = Gtk.Label(xalign=0)
        meta.add_css_class("caption")
        meta.add_css_class("dim-label")
        meta.set_wrap(True)
        meta.set_text("  ·  ".join(b for b in (
            info.get("subs"),
            info.get("videos"),
            info.get("views"),
        ) if b))

        column.append(title)
        column.append(meta)

        header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
        header_row.append(avatar)
        header_row.append(column)
        self._header.append(header_row)

        description = (info.get("description") or "").strip()
        if description:
            self._header.append(self._description(description))

        # The author views the original app's menu offers: uploads (the
        # default), most popular, playlists and favorites; plus the local
        # subscribe button that feeds the Subscriptions page.
        toggles = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._mode_toggles = {}
        for mode, label in (("popular", "Most popular"),
                            ("playlists", "Playlists"),
                            ("favorites", "Favorites")):
            toggle = Gtk.ToggleButton(label=label)
            toggle.add_css_class("flat")
            toggle.set_active(self._mode == mode)
            toggle.connect("toggled", self._on_mode_toggled, mode)
            toggles.append(toggle)
            self._mode_toggles[mode] = toggle

        self._subscribe_button = Gtk.Button(label="Subscribe")
        self._subscribe_button.add_css_class("pill")
        self._subscribe_button.set_valign(Gtk.Align.CENTER)
        self._subscribe_button.connect("clicked", self._on_subscribe_clicked)
        self._apply_subscribe_label()

        # Left-aligned, subscribe first: the whole row stays under ~450px
        # so it never clips, whatever the window width.
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        actions.set_halign(Gtk.Align.START)
        actions.append(self._subscribe_button)
        actions.append(toggles)
        self._header.append(actions)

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

    # -- uploads and the other author views ----------------------------------

    MODE_METHODS = {
        "videos": "channels.videos",
        "popular": "channels.popular",
        "playlists": "channels.playlists",
        "favorites": "channels.favorites",
    }

    MODE_EMPTY = {
        "videos": ("No uploads", "This channel has no public videos."),
        "popular": ("No popular uploads", "This channel has no viewable videos."),
        "playlists": ("No playlists", "This channel has not published any playlists."),
        "favorites": ("No public favorites", "This channel's favorites list is private or empty."),
    }

    def _fetch_videos(self, token=None):
        if self._in_flight or not self._channel_id:
            return
        self._in_flight = True
        self.grid.set_loading(True)

        args = {"channel_id": self._channel_id}
        if token:
            args["page_token"] = token

        seq = self._fetch_seq
        self.ctx.bridge.call_async(
            self.MODE_METHODS[self._mode],
            on_result=lambda res, s=seq: self._on_videos(res, s),
            on_error=lambda exc, s=seq: self._on_videos_error(exc, s),
            **args,
        )

    def _set_mode(self, mode: str):
        """Switch view mode without touching the grid (open_card uses this)."""
        self._mode = mode
        if not hasattr(self, "_mode_toggles"):
            return
        self._resetting_toggles = True
        for mode_name, mode_toggle in self._mode_toggles.items():
            mode_toggle.set_active(mode_name == mode)
        self._resetting_toggles = False

    def _on_mode_toggled(self, button, mode):
        if self._resetting_toggles:
            return
        # Clicking the active one again turns it off: back to plain uploads.
        self._set_mode(mode if button.get_active() else "videos")
        self._token = None
        self._in_flight = False
        self._fetch_seq += 1
        self.grid.clear()
        self._fetch_videos()

    def _on_videos(self, result, seq=None):
        if seq is not None and seq != self._fetch_seq:
            return  # a reply for a channel or mode we already left behind
        self._in_flight = False
        items = (result or {}).get("items") or []
        self._token = (result or {}).get("next")

        self.grid.add_cards(items)
        self.grid.set_has_more(bool(self._token))
        self._stack.set_visible_child_name("content")

        if self.grid.count == 0:
            title, desc = self.MODE_EMPTY[self._mode]
            self.grid.show_empty(title, desc, "folder-open-symbolic", lambda: self._fetch_videos())

    def _on_videos_error(self, exc, seq=None):
        if seq is not None and seq != self._fetch_seq:
            return  # a reply for a channel or mode we already left behind
        self._in_flight = False
        message = str(exc).strip()

        if self._header.get_first_child() is not None:
            self._show_videos_error(message)
        else:
            # The header has not landed yet; show this once it does. Topic
            # channels, for example, have no uploads playlist at all.
            self._pending_videos_error = message

    def _show_videos_error(self, message: str):
        if "404" in message:
            # Topic channels (auto-generated music channels) expose no
            # uploads playlist; that is an empty channel, not a failure.
            self.grid.set_loading(False)
            self.grid.show_empty(*self.MODE_EMPTY[self._mode][:2], "folder-open-symbolic")
            return
        self.grid.set_loading(False)
        self.grid.show_error(message, lambda: self._fetch_videos())

    # -- local subscription ----------------------------------------------------

    def _show_subscribed(self, result):
        from .cards import VideoCard

        ids = {item.get("id") for item in (result or {}).get("items") or []}
        # subs.list is the whole file: resync the shared cache too.
        VideoCard.subscribed_ids.clear()
        VideoCard.subscribed_ids.update(i for i in ids if i)
        self._subscribed = self._channel_id in ids
        self._apply_subscribe_label()

    def _apply_subscribe_label(self):
        if not hasattr(self, "_subscribe_button"):
            return
        self._subscribe_button.set_label("Unsubscribe" if self._subscribed else "Subscribe")

    def _on_subscribe_clicked(self, *_):
        channel_id = self._channel_id
        if not channel_id:
            return

        if self._subscribed:
            self.ctx.bridge.call_async(
                "subs.remove",
                on_result=lambda _r: self._after_subscribe_toggle(False, channel_id),
                on_error=lambda exc: self.win.toast(str(exc), error=True),
                channel_id=channel_id,
            )
        else:
            self.ctx.bridge.call_async(
                "subs.add",
                on_result=lambda _r: self._after_subscribe_toggle(True, channel_id),
                on_error=lambda exc: self.win.toast(str(exc), error=True),
                channel_id=channel_id,
                name=self._channel_title,
            )

    def _after_subscribe_toggle(self, subscribed: bool, channel_id: str):
        from .cards import VideoCard

        if subscribed:
            VideoCard.subscribed_ids.add(channel_id)
        else:
            VideoCard.subscribed_ids.discard(channel_id)
        # The page may have moved on to another channel meanwhile.
        if self._channel_id != channel_id:
            return
        self._subscribed = subscribed
        self._apply_subscribe_label()
        name = self._channel_title or channel_id
        self.win.toast(f"Subscribed to {name}" if subscribed else f"Unsubscribed from {name}")

    def _on_info_error(self, exc):
        self._in_flight = False
        self._stack.set_visible_child_name("status")
        self._status.set_title("Could not open the channel")
        self._status.set_description(str(exc).strip())
