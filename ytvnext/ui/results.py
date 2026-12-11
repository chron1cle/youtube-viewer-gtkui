"""The results area: a responsive card grid with loading, empty and error states."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GObject, Gtk  # noqa: E402

from .cards import VideoCard  # noqa: E402


class ResultsGrid(Gtk.Box):
    """Shows a list of cards, and everything that can go wrong around it."""

    __gtype_name__ = "YtvResultsGrid"

    # Videos shorter than this many seconds are not shown (the original's
    # video_min_seconds, applied where it displays results). 0 = off.
    min_seconds = 0

    # The hide_shorts preference, shared by every grid; a grid opts in with
    # its own filter_shorts flag (search and subscriptions only).
    hide_shorts = False
    # Seconds at or below which a video counts as a Short. The Data API has
    # no Shorts flag; a minute is the classic Shorts cutoff.
    SHORTS_MAX_SECONDS = 60

    __gsignals__ = {
        "play": (GObject.SignalFlags.RUN_FIRST, None, (GObject.TYPE_PYOBJECT,)),
        "menu": (GObject.SignalFlags.RUN_FIRST, None, (str, GObject.TYPE_PYOBJECT, str)),
        "load-more": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, loader):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)

        # Opt-in per grid: the search and subscriptions pages set this;
        # trending, channels and playlists keep showing everything.
        self.filter_shorts = False
        self._loader = loader
        self._cards: list[dict] = []
        VideoCard.loader = loader  # shared, so cards can refetch art on a prefs flip

        self._flow = Gtk.FlowBox()
        self._flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self._flow.set_min_children_per_line(1)
        self._flow.set_max_children_per_line(6)
        self._flow.set_column_spacing(18)
        self._flow.set_row_spacing(18)
        self._flow.set_homogeneous(False)
        self._flow.set_valign(Gtk.Align.START)
        self._flow.set_halign(Gtk.Align.FILL)
        self._flow.add_css_class("ytv-grid")

        self._more_button = Gtk.Button(label="Load more results")
        self._more_button.add_css_class("pill")
        self._more_button.set_halign(Gtk.Align.CENTER)
        self._more_button.set_margin_top(18)
        self._more_button.set_margin_bottom(24)
        self._more_button.connect("clicked", lambda *_: self.emit("load-more"))
        self._more_button.hide()

        list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        list_box.append(self._flow)
        list_box.append(self._more_button)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_hexpand(True)
        scrolled.set_vexpand(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_child(list_box)

        spinner = Adw.Spinner()
        spinner.set_size_request(48, 48)
        spinner.set_halign(Gtk.Align.CENTER)
        spinner.set_valign(Gtk.Align.CENTER)
        spinner.set_vexpand(True)

        self._status = Adw.StatusPage()
        self._status.set_vexpand(True)
        self._status_button = Gtk.Button(label="Retry")
        self._status_button.add_css_class("suggested-action")
        self._status_button.set_halign(Gtk.Align.CENTER)
        self._status_button.connect("clicked", lambda *_: self._on_retry())
        self._status.set_child(self._status_button)

        self._stack = Gtk.Stack()
        self._stack.set_vexpand(True)
        self._stack.set_hexpand(True)
        self._stack.add_named(scrolled, "grid")
        self._stack.add_named(spinner, "loading")
        self._stack.add_named(self._status, "status")
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        self.append(self._stack)
        self.set_loading(True)

    # -- state -------------------------------------------------------------

    def set_loading(self, loading: bool):
        if loading and not self._cards:
            self._stack.set_visible_child_name("loading")
        else:
            self._stack.set_visible_child_name("grid")

    def show_error(self, message: str, retry=None):
        self._status.set_icon_name("network-offline-symbolic")
        self._status.set_title("Something went wrong")
        self._status.set_description(str(message))
        self._retry = retry
        self._status_button.set_sensitive(retry is not None)
        self._status_button.set_label("Retry")
        if not self._cards:
            self._stack.set_visible_child_name("status")

    def show_empty(self, title: str, description: str = "", icon: str = "folder-open-symbolic", retry=None):
        self._status.set_icon_name(icon)
        self._status.set_title(title)
        self._status.set_description(description)
        self._retry = retry
        self._status_button.set_sensitive(retry is not None)
        self._status_button.set_label("Reload")
        if not self._cards:
            self._stack.set_visible_child_name("status")

    def show_message(self, title: str, description: str, icon: str, action_label: str | None, callback):
        """A state the user has to act on, e.g. 'not signed in'."""
        self._status.set_icon_name(icon)
        self._status.set_title(title)
        self._status.set_description(description)
        self._retry = callback
        self._status_button.set_label(action_label or "Retry")
        self._status_button.set_sensitive(callback is not None)
        self._cards = []
        self._stack.set_visible_child_name("status")

    def _on_retry(self):
        if self._retry:
            self._retry()

    # -- content -----------------------------------------------------------

    def clear(self):
        self._cards = []
        child = self._flow.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._flow.remove(child)
            child = nxt
        self._more_button.hide()

    @staticmethod
    def _duration_seconds(card) -> int:
        parts = (card.get("duration") or "").split(":")
        seconds = 0
        for part in parts:
            if not part.isdigit():
                return 0
            seconds = seconds * 60 + int(part)
        return seconds

    def add_cards(self, cards, thumbnail_urls: bool = True):
        if not cards:
            return

        if ResultsGrid.min_seconds > 0:
            cards = [
                c
                for c in cards
                if c.get("kind", "video") != "video"
                or self._duration_seconds(c) > ResultsGrid.min_seconds
            ]
            if not cards:
                return

        if self.filter_shorts and ResultsGrid.hide_shorts:
            # Unknown durations (0) are kept: hiding those would swallow
            # whichever results the backend could not enrich.
            cards = [
                c
                for c in cards
                if c.get("kind", "video") != "video"
                or not 0 < self._duration_seconds(c) <= ResultsGrid.SHORTS_MAX_SECONDS
            ]
            if not cards:
                return

        if not self._cards:
            self.clear()

        widgets = []
        for card in cards:
            widget = VideoCard(card)
            widget.connect("play", lambda _w, c: self.emit("play", c))
            widget.connect("menu", lambda _w, name, c, param: self.emit("menu", name, c, param))
            self._flow.append(widget)
            widgets.append(widget)
            self._cards.append(card)

        # Show the grid before asking for art: a thumbnail that fails must never
        # be able to leave the results stuck behind the loading spinner.
        self._stack.set_visible_child_name("grid")

        if thumbnail_urls and VideoCard.show_thumbs:
            for widget in widgets:
                try:
                    widget.load_thumbnail(self._loader)
                except Exception:  # noqa: BLE001 - no art is not a reason to fail
                    pass

    def remove_card(self, video_id: str):
        """Drop one card (and its widget) after a removal from a local list."""
        for i, card in enumerate(self._cards):
            if card.get("id") == video_id:
                del self._cards[i]
                child = self._flow.get_child_at_index(i)
                if child is not None:
                    self._flow.remove(child.get_child() or child)
                return

    def mark_watched(self, video_id: str):
        """Re-render cards for a video that just became watched, so its
        title picks up the watch color without a refetch."""
        for i, card in enumerate(self._cards):
            if card.get("id") == video_id:
                child = self._flow.get_child_at_index(i)
                widget = child.get_child() if child is not None else None
                if isinstance(widget, VideoCard):
                    widget.update(widget.card)

    def repaint_watched(self):
        """Re-render every already-watched card (after the watched set
        finishes loading in the background)."""
        from .cards import VideoCard

        for i, card in enumerate(self._cards):
            if card.get("kind", "video") == "video" and card.get("id") in VideoCard.watched_ids:
                child = self._flow.get_child_at_index(i)
                widget = child.get_child() if child is not None else None
                if isinstance(widget, VideoCard):
                    widget.update(widget.card)

    def set_has_more(self, has_more: bool):
        self._more_button.set_visible(bool(has_more))

    @property
    def count(self) -> int:
        return len(self._cards)
