"""The video/channel/playlist card shown in every results grid."""

from __future__ import annotations

import re

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gio, GLib, GObject, Gtk, Pango  # noqa: E402

THUMB_WIDTH = 300
THUMB_HEIGHT = 169


def youtube_url(card: dict, settings=None) -> str:
    """The canonical youtube.com URL for a card of any kind. With *settings*
    the original's youtube_*_url templates are honoured (they can point at a
    front-end other than youtube.com)."""
    kind = card.get("kind", "video")
    if settings is not None:
        key = {"playlist": "youtube_playlist_url",
               "channel": "youtube_channel_url"}.get(kind, "youtube_video_url")
        template = settings.get_str(key)
        if "%s" in template:
            return template % card["id"]
    if kind == "playlist":
        return f"https://www.youtube.com/playlist?list={card['id']}"
    if kind == "channel":
        return f"https://www.youtube.com/channel/{card['id']}"
    return f"https://www.youtube.com/watch?v={card['id']}"


def action_detail(value) -> str:
    """The GVariant literal for a detailed action's parameter, e.g. the
    playlist name in `card.addto::"Mix"`."""
    if isinstance(value, int):
        return str(value)
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


class ThumbPicture(Gtk.Picture):
    """A Picture whose size is fixed, not dictated by the loaded texture.

    Gtk.Picture reports the paintable's intrinsic size as its natural size, and
    `set_size_request` only raises the minimum. Since thumbnails are decoded at
    2x for HiDPI, an unconstrained Picture asks for 600px and the grid collapses
    to a single column. Pinning the measurement keeps the card at its design
    width whatever image arrives.
    """

    __gtype_name__ = "YtvThumbPicture"

    def do_measure(self, orientation, for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            return (THUMB_WIDTH, THUMB_WIDTH, -1, -1)
        return (THUMB_HEIGHT, THUMB_HEIGHT, -1, -1)


class VideoCard(Gtk.Button):
    """A single result. Emits `play` and `menu` with the card dict."""

    __gtype_name__ = "YtvVideoCard"

    __gsignals__ = {
        # The card is a plain dict, so it travels as a pyobject rather than a
        # GObject; declaring GObject.Object here makes `emit` raise.
        "play": (GObject.SignalFlags.RUN_FIRST, None, (GObject.TYPE_PYOBJECT,)),
        # The trailing string carries an extra argument for the action, e.g.
        # the playlist name for "card.addto"; empty for everything else.
        "menu": (GObject.SignalFlags.RUN_FIRST, None, (str, GObject.TYPE_PYOBJECT, str)),
    }

    # Set by the app: a callable returning the names of the local playlists,
    # used to build the "Add to Playlist" submenu when the menu opens.
    playlists_provider = None

    # Shared watched-ID set and title color (the original's %WATCHED_VIDEOS
    # and watch_history_color): already-watched videos get a colored title.
    # The set object is shared, so adding an ID shows up on the next update.
    watched_ids: set = set()
    subscribed_ids: set = set()

    @staticmethod
    def subscribe_label(card: dict) -> str:
        """Menu label: Unsubscribe once the channel is in youtube_users.txt."""
        channel_id = (card.get("id") if card.get("kind") == "channel"
                      else card.get("channel_id")) or ""
        return ("Unsubscribe from Channel"
                if channel_id in VideoCard.subscribed_ids
                else "Subscribe to Channel")
    watch_color = "blue"

    # Display preferences (the original's show_thumbs, tooltips and
    # tooltip_max_len), pushed by the window on every settings change.
    show_thumbs = True
    tooltips = True
    tooltip_max_len = 512

    # The shared ThumbLoader, set by ResultsGrid so a card can fetch its own
    # art when show_thumbs is switched back on.
    loader = None

    def __init__(self, card: dict):
        super().__init__()

        self.card = card
        self.add_css_class("ytv-card")
        self.add_css_class("flat")
        self.set_has_frame(False)
        # FlowBox hands each child the whole cell, which turns a 4-column grid
        # into four very wide cards. Keep the card at its natural width and let
        # the extra space become the gap between columns instead.
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.START)
        self.set_size_request(THUMB_WIDTH, -1)

        self._picture = ThumbPicture()
        self._picture.set_can_shrink(True)
        self._picture.set_content_fit(Gtk.ContentFit.FILL)
        self._picture.set_size_request(THUMB_WIDTH, THUMB_HEIGHT)
        self._picture.add_css_class("ytv-thumb")

        self._placeholder = Gtk.Image.new_from_icon_name("video-x-generic-symbolic")
        self._placeholder.set_pixel_size(56)
        self._placeholder.add_css_class("ytv-thumb-placeholder")

        self._badge = Gtk.Label()
        self._badge.add_css_class("ytv-badge")
        self._badge.set_halign(Gtk.Align.END)
        self._badge.set_valign(Gtk.Align.END)
        self._badge.set_margin_end(8)
        self._badge.set_margin_bottom(8)

        thumb = Gtk.Overlay()
        thumb.add_css_class("ytv-thumbwrap")
        thumb.set_child(self._placeholder)
        thumb.add_overlay(self._badge)

        self._thumb = thumb

        self._title = Gtk.Label(xalign=0)
        self._title.add_css_class("ytv-card-title")
        self._title.set_wrap(True)
        self._title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._title.set_ellipsize(Pango.EllipsizeMode.END)
        self._title.set_lines(2)
        self._title.set_max_width_chars(28)
        self._title.set_width_chars(24)

        self._subtitle = Gtk.Label(xalign=0)
        self._subtitle.add_css_class("ytv-card-sub")
        self._subtitle.set_ellipsize(Pango.EllipsizeMode.END)
        self._subtitle.set_max_width_chars(28)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        body.set_margin_start(4)
        self._body = body
        body.set_margin_end(4)
        body.set_margin_top(8)
        body.set_margin_bottom(4)
        body.append(self._title)
        body.append(self._subtitle)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer.append(thumb)
        outer.append(body)

        self.set_child(outer)
        self.connect("clicked", lambda *_: self.emit("play", self.card))

        self._build_menu()

        gesture = Gtk.GestureClick.new()
        gesture.set_button(3)
        gesture.connect("pressed", self._on_secondary)
        self.add_controller(gesture)

        # The menu has to be reachable without a mouse: Menu, or Shift+F10.
        keys = Gtk.EventControllerKey.new()
        keys.connect("key-pressed", self._on_card_key)
        self.add_controller(keys)

        self.update(card)

    # -- content -----------------------------------------------------------

    def update(self, card: dict):
        self.card = card
        kind = card.get("kind", "video")

        title = card.get("title") or "(untitled)"
        if (
            kind == "video"
            and VideoCard.watch_color
            and card.get("id") in VideoCard.watched_ids
        ):
            self._title.set_markup(
                f'<span color="{GLib.markup_escape_text(VideoCard.watch_color)}">'
                f"{GLib.markup_escape_text(title)}</span>"
            )
        else:
            self._title.set_text(title)

        meta = "  ·  ".join(
            part
            for part in (
                card.get("views") and f"{card['views']} views",
                card.get("published"),
            )
            if part
        )

        if kind == "playlist":
            count = card.get("count")
            parts = [p for p in (card.get("channel"), count and f"{count} videos") if p]
        elif kind == "channel":
            subs = card.get("subs")
            parts = [p for p in (card.get("channel") or card.get("title"),) if p]
            if subs:
                parts.append(f"{subs} subscribers")
        else:
            parts = [p for p in (card.get("channel"), meta) if p]

        self._subtitle.set_text("  ·  ".join(parts))

        duration = card.get("duration") or ""
        if kind == "video" and duration:
            self._badge.set_text(duration)
            self._badge.show()
        else:
            self._badge.hide()

        self._update_menu(card)
        self._apply_prefs(load=False)

    def _apply_prefs(self, load: bool = True):
        """Apply the thumbnail/tooltip display preferences to this card.

        Mirrors the original's show_thumbs, tooltips and tooltip_max_len;
        `load` also fetches the thumbnail, which add_cards does explicitly
        and a live show_thumbs toggle needs too.
        """
        self._thumb.set_visible(VideoCard.show_thumbs)
        if load and VideoCard.show_thumbs and VideoCard.loader is not None:
            if self._picture.get_paintable() is None:
                try:
                    self.load_thumbnail(VideoCard.loader)
                except Exception:  # noqa: BLE001 - no art is not a reason to fail
                    pass

        text = self.card.get("description") or self.card.get("title") or ""
        if not VideoCard.tooltips or not text:
            self.set_tooltip_text("")
            return
        text = re.sub(r"\n{3,}", "\n\n", text)  # the original collapses runs
        limit = VideoCard.tooltip_max_len
        if limit > 0 and len(text) > limit:
            text = text[:limit] + "..."
        self.set_tooltip_text(text)

    def set_thumbnail(self, texture):
        if texture is None:
            return
        self._picture.set_paintable(texture)
        self._thumb.set_child(self._picture)
        self._placeholder.hide()

    def load_thumbnail(self, loader):
        url = self.card.get("thumbnail") or ""
        cached = loader.texture_for(url)
        if cached is not None:
            self.set_thumbnail(cached)
            return

        def ready(texture, card=self):
            # The card may have been recycled while the image was in flight.
            if card.get_parent() is not None and card.card.get("thumbnail") == url:
                card.set_thumbnail(texture)

        loader.load(url, ready)

    # -- context menu ------------------------------------------------------

    def _build_menu(self):
        group = Gio.SimpleActionGroup()
        self._menu_actions = {}

        for name in ("play", "details", "channel", "copy", "browser",
                     "audio", "external", "enqueue", "save", "remove", "download", "subscribe",
                     "saveplaylist"):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, n=name: self.emit("menu", f"card.{n}", self.card, ""))
            group.add_action(action)
            self._menu_actions[name] = action

        addto = Gio.SimpleAction.new("addto", GLib.VariantType.new("s"))
        addto.connect("activate", lambda _a, param: self.emit("menu", "card.addto", self.card, param.get_string()))
        group.add_action(addto)
        self._menu_actions["addto"] = addto

        self.insert_action_group("card", group)

        self._menu = Gtk.PopoverMenu.new_from_model(self._menu_model())
        self._menu.set_parent(self)
        self._menu.set_has_arrow(False)

    def _menu_model(self) -> Gio.Menu:
        """Built fresh at popup time: the playlist submenu must reflect the
        playlists as they are now, not as they were when the card was made."""
        model = Gio.Menu()
        model.append("_Play", "card.play")
        model.append("Play as _Audio", "card.audio")
        model.append("Open E_xternally", "card.external")
        model.append("_Enqueue", "card.enqueue")
        model.append("_Details", "card.details")
        model.append("Go to _Channel", "card.channel")
        model.append("Save to _Saved Videos", "card.save")

        provider = VideoCard.playlists_provider
        names = [n for n in (provider() if provider else []) if n]
        if names:
            submenu = Gio.Menu()
            for name in names:
                submenu.append(name, f"card.addto::{action_detail(name)}")
            model.append_submenu("_Add to Playlist", submenu)

        model.append("_Copy Link", "card.copy")
        model.append("_Open in Browser", "card.browser")
        model.append("_Download", "card.download")
        model.append(VideoCard.subscribe_label(self.card), "card.subscribe")
        model.append("Save as Local Playlist", "card.saveplaylist")
        model.append("_Remove from This List", "card.remove")
        return model

    def _update_menu(self, card: dict):
        """Disabled menu items are hidden by the popover, so the menu only
        ever shows what makes sense for this card."""
        kind = card.get("kind", "video")
        video = kind == "video"

        self._menu_actions["details"].set_enabled(video)
        self._menu_actions["channel"].set_enabled(
            kind == "channel" or bool(card.get("channel_id"))
        )
        self._menu_actions["audio"].set_enabled(video)
        self._menu_actions["external"].set_enabled(video)
        self._menu_actions["enqueue"].set_enabled(video)
        self._menu_actions["save"].set_enabled(video)
        self._menu_actions["download"].set_enabled(video)
        self._menu_actions["subscribe"].set_enabled(
            kind == "channel" or bool(card.get("channel_id"))
        )
        self._menu_actions["saveplaylist"].set_enabled(kind == "playlist")
        self._menu_actions["remove"].set_enabled(bool(card.get("list")))

    def _on_secondary(self, _gesture, _npress, x, y):
        self.popup_menu(int(x), int(y))

    def _on_card_key(self, _controller, key, _keycode, state):
        from gi.repository import Gdk

        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if key == Gdk.KEY_Menu or (shift and key in (Gdk.KEY_F10, ord("F10"))):
            self.popup_menu(self.get_width() // 2, self.get_height() // 2)
            return True
        return False

    def popup_menu(self, x: int, y: int):
        from gi.repository import Gdk

        # Fresh model: the "Add to Playlist" submenu lists the playlists as
        # they are right now.
        self._menu.set_menu_model(self._menu_model())
        self._update_menu(self.card)

        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = x, y, 1, 1
        self._menu.set_pointing_to(rect)
        self._menu.popup()
