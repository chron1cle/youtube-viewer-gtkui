"""The sidebar pages: trending, search, subscriptions, history and saved."""

from __future__ import annotations

import datetime
import re
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from ..parse_input import parse as parse_input  # noqa: E402
from .cards import action_detail, youtube_url  # noqa: E402
from .results import ResultsGrid  # noqa: E402


def _shrink_dropdown(labels):
    """A DropDown that collapses instead of dictating the window's width.

    A default DropDown's button measures the longest item at full width,
    which gave the search filter bar a 759px floor and clipped the header
    menu in a half-screen tiled window. Drawing the selected item through
    a factory whose label ellipsizes lets the button shrink instead.
    """
    dropdown = Gtk.DropDown()
    dropdown.set_model(Gtk.StringList.new(labels))
    factory = Gtk.SignalListItemFactory()

    def setup(_factory, item):
        label = Gtk.Label()
        label.set_ellipsize(Pango.EllipsizeMode.END)
        item.set_child(label)

    def bind(_factory, item):
        item.get_child().set_text(item.get_item().get_string())

    factory.connect("setup", setup)
    factory.connect("bind", bind)
    dropdown.set_factory(factory)
    return dropdown

SORT_OPTIONS = [
    ("relevance", "Relevance"),
    ("viewCount", "View count"),
    ("rating", "Rating"),
    ("uploadDate", "Upload date"),
]

DURATION_OPTIONS = [
    ("", "Any length"),
    ("short", "Under 4 minutes"),
    ("medium", "4 - 20 minutes"),
    ("long", "Over 20 minutes"),
]

# Days back in time; the original app's "published within" combo.
PUBLISHED_OPTIONS = [
    ("", "Any time"),
    (1, "Today"),
    (7, "This week"),
    (30, "This month"),
    (365, "This year"),
]

# The original's SafeSearch combobox items, in its order.
SAFE_SEARCH_OPTIONS = ["none", "moderate", "strict"]

# The original's niche search-panel filters, passed straight to the API.
CAPTION_OPTIONS = ["any", "closedCaption", "none"]
DEFINITION_OPTIONS = ["any", "high", "standard"]
LICENSE_OPTIONS = ["any", "creativeCommon", "youtube"]


class BrowsePage(Gtk.Box):
    """A page whose content is one backend call, with paging and error states."""

    def __init__(self, ctx, method: str, args: dict | None = None, *, empty_title="Nothing here yet", empty_desc="", empty_icon="folder-open-symbolic"):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)

        self.ctx = ctx
        self.method = method
        self.base_args = dict(args or {})
        self.empty_title = empty_title
        self.empty_desc = empty_desc
        self.empty_icon = empty_icon

        self._token = None
        self._loaded = False
        self._in_flight = False
        # Generation of the latest fetch request. A refresh that lands while
        # a fetch is in flight must not be dropped (the in-flight reply is
        # stale by definition then -- it started before whatever changed),
        # so refresh bumps the generation, the stale reply is discarded when
        # it arrives, and a fresh fetch takes its place. Without this, an
        # import finishing during the page's first load left the pre-import
        # feed on screen until the app restarted.
        self._gen = 0
        self._refresh_pending = False
        # Set by refresh() overrides that must bypass the backend cache
        # (subscriptions after the channel list changed); consumed by the
        # next fetch.
        self._force_next = False

        self.grid = ResultsGrid(ctx.loader)
        # ctx is the Application; the play/menu actions live on its window,
        # which does not exist yet while this page is being built.
        self.grid.connect("play", lambda _w, card: ctx._window.play_card(card))
        self.grid.connect("menu", lambda _w, name, card, param: ctx._window.card_menu(name, card, param))
        self.grid.connect("load-more", lambda *_: self._fetch(self._token))
        self.append(self.grid)

    # -- loading -----------------------------------------------------------

    def refresh(self, *_):
        self._token = None
        self._loaded = False
        self._gen += 1
        self.grid.clear()
        if self._in_flight:
            # The reply still on its way predates this refresh; drop it on
            # arrival and fetch again instead of showing its results.
            self._refresh_pending = True
            return
        self._fetch()

    def _fetch(self, token=None):
        if self._in_flight:
            return

        self._in_flight = True
        self.grid.set_loading(True)

        args = dict(self.base_args)
        if token:
            args["page_token"] = token
        if self._force_next:
            args["force"] = 1
            self._force_next = False

        gen = self._gen
        self.ctx.bridge.call_async(
            self.method,
            on_result=lambda result, g=gen: self._dispatch_results(g, result),
            on_error=lambda exc, g=gen: self._dispatch_error(g, exc),
            **args,
        )

    def _dispatch_results(self, gen, result):
        if gen != self._gen:
            self._in_flight = False
            if self._refresh_pending:
                self._refresh_pending = False
                self._fetch()
            return
        self._on_results(result)

    def _dispatch_error(self, gen, exc):
        if gen != self._gen:
            self._in_flight = False
            if self._refresh_pending:
                self._refresh_pending = False
                self._fetch()
            return
        self._on_error(exc)

    def _on_results(self, result):
        self._in_flight = False
        items = (result or {}).get("items") or []
        self._token = (result or {}).get("next")
        self._loaded = True

        self.grid.add_cards(items)
        self.grid.set_has_more(bool(self._token))

        if self.grid.count == 0:
            self.grid.show_empty(self.empty_title, self.empty_desc, self.empty_icon, self.refresh)

    def _on_error(self, exc):
        self._in_flight = False
        self.grid.set_loading(False)
        self.grid.show_error(str(exc), self.refresh)


class SearchPage(Gtk.Box):
    """Search with the filters that actually get used, kept in plain sight."""

    def __init__(self, ctx):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.ctx = ctx
        self._debounce = None
        self._last_searched = None

        # -- filter bar
        self.entry = Gtk.SearchEntry()
        self.entry.set_placeholder_text("Search YouTube")
        self.entry.set_hexpand(True)
        self.entry.connect("search-changed", self._on_entry_changed)
        self.entry.connect("activate", lambda *_: self.search())

        # Recent searches, the original's "Activities" menu: the last
        # `recent_history` keywords, newest first, re-runnable.
        self._recent: list[str] = []
        self.recent_button = Gtk.MenuButton()
        self.recent_button.add_css_class("flat")
        self.recent_button.set_icon_name("document-open-recent-symbolic")
        self.recent_button.set_tooltip_text("Recent searches")
        self.recent_button.set_sensitive(False)
        self._recent_popover = Gtk.PopoverMenu()
        self.recent_button.set_popover(self._recent_popover)
        recent_action = Gio.SimpleAction.new("recent", GLib.VariantType.new("s"))
        recent_action.connect("activate", self._on_recent_activated)
        recent_group = Gio.SimpleActionGroup()
        recent_group.add_action(recent_action)
        self.insert_action_group("search", recent_group)
        self._load_recent()

        self.type_group = Gtk.Box()
        self.type_group.add_css_class("linked")
        self._type_buttons = {}
        for key, label in (("video", "Videos"), ("channel", "Channels"), ("playlist", "Playlists")):
            button = Gtk.ToggleButton()
            text = Gtk.Label(label=label)
            text.set_ellipsize(Pango.EllipsizeMode.END)
            button.set_child(text)
            button.set_active(key == "video")
            button.connect("toggled", self._on_type_toggled, key)
            self.type_group.append(button)
            self._type_buttons[key] = button

        self.sort = _shrink_dropdown([label for _key, label in SORT_OPTIONS])
        self.sort.set_tooltip_text("Sort by")

        self.duration = _shrink_dropdown([label for _key, label in DURATION_OPTIONS])
        self.duration.set_tooltip_text("Video length")

        self.published = _shrink_dropdown([label for _label, label in PUBLISHED_OPTIONS])
        self.published.set_tooltip_text("Upload date")

        # SafeSearch filter, the original's "Safe Search" combobox; the
        # chosen index is stored under the original's own config key.
        self.safe_search = _shrink_dropdown(SAFE_SEARCH_OPTIONS)
        self.safe_search.set_tooltip_text("SafeSearch filtering")
        self.safe_search.set_selected(1)
        self._safe_default = 1

        for widget in (self.sort, self.duration, self.published):
            widget.add_css_class("flat")
            widget.connect("notify::selected", self._on_filter_changed)

        # The original's less-used search-panel filters, tucked into a popover
        # so the bar stays short even in a narrow window.
        self.caption = _shrink_dropdown(CAPTION_OPTIONS)
        self.definition = _shrink_dropdown(DEFINITION_OPTIONS)
        self.license = _shrink_dropdown(LICENSE_OPTIONS)
        self.category = Gtk.Entry()
        self.category.set_width_chars(6)
        self.category.set_max_width_chars(6)
        self.category.set_placeholder_text("e.g. 10")
        self.category.set_tooltip_text(
            "YouTube category ID (10 = Music, 20 = Gaming, ...)"
        )
        self.category.connect("changed", lambda *_: self._update_filter_hint())
        self.category.connect("activate", self._on_filter_changed)
        for widget in (self.caption, self.definition, self.license):
            widget.add_css_class("flat")
            widget.connect("notify::selected", self._on_filter_changed)
        self.safe_search.add_css_class("flat")
        self.safe_search.connect("notify::selected", self._on_safe_search)
        self.more_filters = Gtk.MenuButton(icon_name="view-more-symbolic")
        self.more_filters.set_tooltip_text("More filters")
        self.more_filters.set_popover(self._build_filter_popover())
        ctx.settings.connect_changed(self._sync_safe_search)
        self._sync_safe_search(None)
        self._update_filter_hint()

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        bar.add_css_class("ytv-filterbar")
        bar.set_margin_start(18)
        bar.set_margin_end(18)
        bar.set_margin_top(12)
        bar.set_margin_bottom(6)
        bar.append(self.type_group)
        bar.append(self.recent_button)
        bar.append(self.entry)
        bar.append(self.sort)
        bar.append(self.duration)
        bar.append(self.more_filters)

        self.grid = ResultsGrid(ctx.loader)
        self.grid.filter_shorts = True
        self.grid.connect("play", lambda _w, card: ctx._window.play_card(card))
        self.grid.connect("menu", lambda _w, name, card, param: ctx._window.card_menu(name, card, param))
        self.grid.connect("load-more", lambda *_: self._fetch(self._token))

        self.append(bar)
        self.append(self.grid)

        self._token = None
        self._in_flight = False
        self.grid.show_empty(
            "Search YouTube",
            "Find videos, channels and playlists. Results open in mpv.",
            "system-search-symbolic",
        )

    # -- filters -----------------------------------------------------------

    @property
    def types(self) -> list[str]:
        chosen = [key for key, button in self._type_buttons.items() if button.get_active()]
        return chosen or ["video"]

    def _on_type_toggled(self, button, key):
        # At least one type must stay selected.
        if not button.get_active() and not any(b.get_active() for b in self._type_buttons.values()):
            button.set_active(True)
            return
        if self.grid.count:
            self.search()

    def _on_entry_changed(self, entry):
        text = entry.get_text().strip()
        if self._debounce:
            GLib.source_remove(self._debounce)
            self._debounce = None
        if len(text) < 3:
            return
        self._debounce = GLib.timeout_add(500, self._auto_search)

    def _auto_search(self):
        self._debounce = None
        # GtkSearchEntry emits search-changed a beat after the text actually
        # changes, so a paste-then-Enter arms this timer even though search()
        # already ran for that exact text. Re-running it would fetch the same
        # results again and yank the view back to them, so skip when the text
        # is what the last explicit search already used.
        if self.entry.get_text().strip() == self._last_searched:
            return GLib.SOURCE_REMOVE
        self.search()
        return GLib.SOURCE_REMOVE

    def _maybe_auto_search(self):
        if self.entry.get_text().strip():
            self.search()

    def focus_entry(self):
        self.entry.grab_focus()

    # -- recent searches -----------------------------------------------------

    def _load_recent(self):
        def ok(result):
            self._recent = [t for t in (result or {}).get("items", []) if t]
            self._rebuild_recent_menu()

        self.ctx.bridge.call_async(
            "search.history", on_result=ok, on_error=lambda _exc: None
        )

    def _rebuild_recent_menu(self):
        model = Gio.Menu() if self._recent else None
        if model is not None:
            for term in self._recent:
                label = term if len(term) <= 30 else term[:30] + "..."
                model.append(label, f"search.recent::{action_detail(term)}")
        self._recent_popover.set_menu_model(model)
        self.recent_button.set_sensitive(bool(self._recent))

    def _on_recent_activated(self, _action, param):
        term = param.get_string() if param is not None else ""
        if term:
            self.entry.set_text(term)
            self.search()

    def _record_recent(self, keywords: str):
        top = self.ctx.settings.get_int("recent_history", 10)
        if top > 0 and keywords not in self._recent:
            self._recent.insert(0, keywords)
            del self._recent[top:]
            self._rebuild_recent_menu()
        if self.ctx.settings.get_bool("history"):
            self.ctx.bridge.call_async("search.history.add", text=keywords)

    # -- extra filters -------------------------------------------------------

    def _build_filter_popover(self):
        grid = Gtk.Grid(
            row_spacing=8,
            column_spacing=10,
            margin_top=6,
            margin_bottom=6,
            margin_start=6,
            margin_end=6,
        )
        rows = (
            ("Published:", self.published),
            ("SafeSearch:", self.safe_search),
            ("Caption:", self.caption),
            ("Definition:", self.definition),
            ("License:", self.license),
            ("Category:", self.category),
        )
        for row, (label, widget) in enumerate(rows):
            name = Gtk.Label(label=label, xalign=0)
            name.add_css_class("dim-label")
            grid.attach(name, 0, row, 1, 1)
            grid.attach(widget, 1, row, 1, 1)
        popover = Gtk.Popover()
        popover.set_child(grid)
        return popover

    def _on_filter_changed(self, *_):
        self._update_filter_hint()
        self._maybe_auto_search()

    def _update_filter_hint(self):
        # Light the button while anything in the popover narrows the results.
        active = any(
            dropdown.get_selected() != base
            for dropdown, base in (
                (self.published, 0),
                (self.safe_search, self._safe_default),
                (self.caption, 0),
                (self.definition, 0),
                (self.license, 0),
            )
        ) or self.category.get_text().strip() != ""
        self.more_filters.add_css_class("suggested-action" if active else "flat")
        self.more_filters.remove_css_class("flat" if active else "suggested-action")

    # -- SafeSearch ----------------------------------------------------------

    def _on_safe_search(self, dropdown, _pspec):
        # Same config key as the original app, so both frontends agree.
        self._safe_updating = True
        try:
            self.ctx.settings.set("active_safeSearch_combobox", dropdown.get_selected())
        finally:
            self._safe_updating = False
        self._on_filter_changed()

    def _sync_safe_search(self, key):
        if key not in (None, "active_safeSearch_combobox"):
            return
        if not self.ctx.settings.ready:
            return
        index = max(0, min(2, self.ctx.settings.get_int("active_safeSearch_combobox", 1)))
        if index != self.safe_search.get_selected():
            self.safe_search.set_selected(index)
        if not getattr(self, "_safe_updating", False):
            self._safe_default = index
        self._update_filter_hint()

    # -- searching ---------------------------------------------------------

    def search(self):
        # An explicit search (Enter, a filter change, a test) supersedes any
        # auto-search still pending from typing: leaving it armed would re-run
        # the same query a beat later and yank the view back to these results.
        if self._debounce:
            GLib.source_remove(self._debounce)
            self._debounce = None

        keywords = self.entry.get_text().strip()
        if not keywords:
            return
        self._last_searched = keywords

        # A pasted URL or ID opens directly instead of being searched for,
        # exactly like the original app's search box.
        parsed = parse_input(keywords)
        if parsed is not None:
            self.ctx._window.open_parsed(*parsed)
            return

        self._record_recent(keywords)
        self._token = None
        # The original's clear_search_list preference: off means new results
        # append to the ones already on screen.
        if self.ctx.settings.get_bool("clear_search_list"):
            self.grid.clear()
        self._sort_index = self.sort.get_selected()
        self._duration_index = self.duration.get_selected()
        self._fetch()

    def _args(self, token=None):
        args = {
            "keywords": self.entry.get_text().strip(),
            "types": self.types,
            "order": SORT_OPTIONS[self.sort.get_selected()][0],
            "safe_search": SAFE_SEARCH_OPTIONS[self.safe_search.get_selected()],
            "max_results": self.ctx.settings.get_int("maxResults", 10),
        }
        duration = DURATION_OPTIONS[self.duration.get_selected()][0]
        if duration:
            args["duration"] = duration
        for key, dropdown, options in (
            ("caption", self.caption, CAPTION_OPTIONS),
            ("definition", self.definition, DEFINITION_OPTIONS),
            ("license", self.license, LICENSE_OPTIONS),
        ):
            value = options[dropdown.get_selected()]
            if value != "any":
                args[key] = value
        category = self.category.get_text().strip()
        if category.isdigit():
            args["category_id"] = category
        days = PUBLISHED_OPTIONS[self.published.get_selected()][0]
        if days:
            since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
            args["published_after"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        if token:
            args["page_token"] = token
        return args

    def _fetch(self, token=None):
        if self._in_flight:
            return
        self._in_flight = True
        self.grid.set_loading(True)

        self.ctx.bridge.call_async(
            "search",
            on_result=self._on_results,
            on_error=self._on_error,
            **self._args(token),
        )

    def _on_results(self, result):
        self._in_flight = False
        items = (result or {}).get("items") or []
        self._token = (result or {}).get("next")

        self.grid.add_cards(items)
        self.grid.set_has_more(bool(self._token))

        if self.grid.count == 0:
            self.grid.show_empty("No results", "Try different keywords or filters.", "system-search-symbolic", self.search)

    def _on_error(self, exc):
        self._in_flight = False
        self.grid.set_loading(False)
        self.grid.show_error(str(exc), self.search)


def _dialog_header(title: str, on_close) -> Gtk.Widget:
    """Adw.Dialog only draws a title bar when its child provides one, and this
    typelib has no Adw.ToolbarPage, so the header is built by hand."""
    header = Gtk.CenterBox()
    label = Gtk.Label(label=title)
    label.add_css_class("title-4")
    close = Gtk.Button(icon_name="window-close-symbolic")
    close.add_css_class("flat")
    close.add_css_class("circular")
    close.set_valign(Gtk.Align.CENTER)
    close.set_tooltip_text("Close")
    close.connect("clicked", lambda *_: on_close())
    header.set_start_widget(Gtk.Box())
    header.set_center_widget(label)
    header.set_end_widget(close)
    return header


class SubscriptionsPage(BrowsePage):
    """Newest videos from the locally saved channels (youtube_users.txt).

    This is the original app's subscription feed: no sign-in required, and
    the same files, so channels saved by either app show up in both.
    """

    def __init__(self, ctx):
        super().__init__(
            ctx,
            "subs.feed",
            {"limit": 60},
            empty_title="No subscriptions yet",
            empty_desc="Open a channel and subscribe to it; its newest videos "
                       "will appear here.",
            empty_icon="avatar-default-symbolic",
        )

        # The original's user-list window let you add a channel by name;
        # this is the same affordance, without the separate window.
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bar.set_margin_start(18)
        bar.set_margin_end(18)
        bar.set_margin_top(10)

        add_channel = Gtk.Button(label="Add Channel")
        add_channel.add_css_class("flat")
        add_channel.set_tooltip_text("Subscribe to a channel by name, @handle or ID")
        add_channel.connect("clicked", lambda *_: self._add_channel())
        bar.append(add_channel)

        manage = Gtk.Button(label="Manage Channels")
        manage.add_css_class("flat")
        manage.set_tooltip_text("Open or unsubscribe from your saved channels")
        manage.connect("clicked", lambda *_: self._manage_channels())
        bar.append(manage)

        self.grid.filter_shorts = True

        # The API wants OAuth for your own subscriptions; a logged-in browser
        # already has the answer. See ytvnext/import_subs.py.
        self._import_btn = Gtk.Button(label="Import from Browser")
        self._import_btn.add_css_class("flat")
        self._import_btn.set_tooltip_text(
            "Copy your YouTube subscriptions out of a running browser\n"
            "(the browser must be started with --remote-debugging-port)")
        self._import_btn.connect("clicked", lambda *_: self._import_from_browser())
        bar.append(self._import_btn)

        bar.append(Gtk.Box())  # push the buttons left
        self.prepend(bar)

    def refresh(self, *_):
        # Every subscription refresh bypasses the backend feed cache: this
        # page is where channels get added, removed and imported (the import
        # rewrites youtube_users.txt in this process, outside the bridge),
        # and a cached feed rebuild that started before such a change can
        # otherwise be served back as current. The rebuild is cheap when
        # nothing changed -- uploads come from subscriptions.dat.
        self._force_next = True
        super().refresh()

    def _toast(self, message, error=False):
        win = getattr(self.ctx, "_window", None)
        if win is not None:
            win.toast(message, error=error)

    def _import_from_browser(self):
        """Merge the signed-in browser's subscriptions into youtube_users.txt.

        The scraping runs in a worker thread (yt-dlp can take a minute); the
        live-session cookie file it needs is created and destroyed inside
        import_subs, never in the config dir.
        """
        from .. import import_subs

        btn = self._import_btn
        btn.set_sensitive(False)
        btn.set_label("Importing…")

        def finish(result, error):
            btn.set_sensitive(True)
            btn.set_label("Import from Browser")
            if error is not None:
                self._toast(str(error).strip() or "Import failed.", error=True)
                return
            added, total = result["added"], result["total"]
            self._toast(f"Imported {added} new channel{'s' if added != 1 else ''}"
                        f" — {total} saved.")
            if added:
                self.refresh()

        def worker():
            try:
                result = import_subs.import_from_browser()
            except Exception as exc:  # noqa: BLE001 - surfaced as a toast
                GLib.idle_add(finish, None, exc)
            else:
                GLib.idle_add(finish, result, None)
            return False

        threading.Thread(target=worker, name="ytv-import-subs", daemon=True).start()

    def _add_channel(self):
        win = getattr(self.ctx, "_window", None)
        bridge = self.ctx.bridge

        dialog = Adw.Dialog(title="Add Channel", content_width=420)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.set_margin_start(18)
        content.set_margin_end(18)
        content.set_margin_top(12)
        content.set_margin_bottom(18)
        content.append(_dialog_header("Add Channel", dialog.force_close))

        # Adw.EntryRow insists on living inside a GtkListBox.
        listbox = Gtk.ListBox()
        listbox.add_css_class("boxed-list")
        entry = Adw.EntryRow(title="Channel name, @handle or UC… ID")
        listbox.append(entry)
        content.append(listbox)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        buttons.set_halign(Gtk.Align.END)
        cancel = Gtk.Button(label="Cancel")
        cancel.add_css_class("flat")
        cancel.connect("clicked", lambda *_: dialog.force_close())
        subscribe = Gtk.Button(label="Subscribe")
        subscribe.add_css_class("suggested-action")
        buttons.append(cancel)
        buttons.append(subscribe)
        content.append(buttons)

        # Adw.Bin is the simplest AdwPresentable this typelib has (no
        # Adw.ToolbarPage); the dialog brings its own title bar and close X.
        sheet = Adw.Bin()
        sheet.set_child(content)
        dialog.set_child(sheet)

        def fail(exc):
            subscribe.set_sensitive(True)
            self._toast(str(exc).strip() or "Could not find that channel.", error=True)

        def do_subscribe(channel_id, name):
            def ok(_result):
                from .cards import VideoCard

                VideoCard.subscribed_ids.add(channel_id)
                dialog.force_close()
                self._toast(f"Subscribed to {name or channel_id}.")
                self.refresh()

            bridge.call_async("subs.add", on_result=ok, on_error=fail,
                              channel_id=channel_id, name=name)

        def on_search(result):
            channels = [c for c in (result or {}).get("items") or []
                        if c.get("kind") == "channel"]
            if not channels:
                fail("No channel found with that name.")
                return
            do_subscribe(channels[0]["id"], channels[0].get("title") or "")

        def on_resolve(result):
            channel_id = (result or {}).get("channel_id")
            if not channel_id:
                fail("No channel found with that handle.")
                return
            do_subscribe(channel_id, "")  # the bridge looks the title up

        def submit(*_):
            text = entry.get_text().strip()
            if not text:
                return
            subscribe.set_sensitive(False)
            if re.fullmatch(r"UC[\w-]{22}", text):
                do_subscribe(text, "")  # the bridge looks the title up
            elif text.startswith("@"):
                bridge.call_async("channels.resolve", on_result=on_resolve,
                                  on_error=fail, name=text)
            else:
                bridge.call_async("search", on_result=on_search, on_error=fail,
                                  keywords=text, types=["channel"], max_results=3)

        entry.connect("entry-activated", submit)
        subscribe.connect("clicked", submit)
        # Kept on the page so the test can drive the dialog.
        self._add_dialog = dialog
        self._add_entry = entry
        self._add_button = subscribe
        dialog.present(win)

    def _manage_channels(self):
        """The original's Ctrl+U "Saved channels" window: every channel in
        youtube_users.txt, with a jump-to-channel and an unsubscribe button
        on each row. A real window, not a sheet: people keep hundreds of
        subscriptions, and the rows need the room. A filter box keeps that
        many browsable."""
        win = getattr(self.ctx, "_window", None)
        bridge = self.ctx.bridge

        existing = getattr(self, "_manage_dialog", None)
        if existing is not None and existing.get_visible():
            existing.present()
            # Re-presented: the list may be stale (unsubscribed elsewhere).
            reload = getattr(self, "_manage_reload", None)
            if reload is not None:
                reload()
            return

        window = Adw.ApplicationWindow(title="Saved Channels")
        window.set_application(self.ctx)
        if win is not None:
            window.set_transient_for(win)
        window.set_default_size(760, 640)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        search = Gtk.SearchEntry()
        search.set_placeholder_text("Filter channels")
        search.set_margin_top(8)
        search.set_margin_bottom(8)
        search.set_margin_start(18)
        search.set_margin_end(18)
        body.append(search)

        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        listbox = Gtk.ListBox()
        listbox.add_css_class("boxed-list")
        listbox.set_margin_start(18)
        listbox.set_margin_end(18)
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        scroller.set_child(listbox)
        body.append(scroller)

        toolbar.set_content(body)
        window.set_content(toolbar)

        key = Gtk.EventControllerKey.new()

        def on_escape(_c, keyval, _code, _state):
            if keyval == Gdk.KEY_Escape:
                window.close()
                return True
            return False

        key.connect("key-pressed", on_escape)
        window.add_controller(key)

        empty = Gtk.Label(label="No saved channels yet.")
        empty.set_margin_top(24)
        empty.add_css_class("dim-label")

        # (row, haystack) so the filter box can hide rows without rebuilding.
        rows: list[tuple[Gtk.ListBoxRow, str]] = []

        def on_filter_changed(entry, *_):
            needle = entry.get_text().strip().casefold()
            for row, haystack in rows:
                row.set_visible(not needle or needle in haystack)

        # notify::text, not search-changed: the latter only fires on user
        # typing, and the filter must follow programmatic edits too.
        search.connect("notify::text", on_filter_changed)

        def on_list(result):
            from .cards import VideoCard

            self._manage_rows = {}
            # Materialize: observe_children() is live, and unparenting while
            # iterating it skips children (the reload path hits this).
            for child in list(listbox.observe_children()):
                child.unparent()
            rows.clear()
            items = (result or {}).get("items") or []
            VideoCard.subscribed_ids.clear()
            VideoCard.subscribed_ids.update(i["id"] for i in items if i.get("id"))
            window.set_title(f"Saved Channels ({len(items)})" if items
                             else "Saved Channels")
            if not items:
                listbox.append(empty)
                return
            for item in items:
                listbox.append(_channel_row(item))
            on_filter_changed(search)

        def _channel_row(item):
            row = Adw.ActionRow()
            row.set_title(item.get("name") or item["id"])
            row.set_subtitle(item["id"])
            row.set_activatable(True)
            # The title column takes the slack; the buttons keep their size.
            row.set_title_lines(1)
            row.set_subtitle_lines(1)
            row.add_prefix(Gtk.Image.new_from_icon_name("avatar-default-symbolic"))

            open_btn = Gtk.Button(label="Open")
            open_btn.add_css_class("flat")
            open_btn.connect("clicked", lambda *_: open_channel(item))
            row.add_suffix(open_btn)

            # The original's saved-users list pops a menu with every author
            # view on it; the row's Open button covers "Uploads".
            menu = Gio.Menu()
            for mode, label in (("popular", "Most Popular"),
                                ("playlists", "Playlists"),
                                ("favorites", "Favorites")):
                menu.append(label, f"chan.{mode}")
            menu.append("YouTube Page", "chan.browser")
            group = Gio.SimpleActionGroup.new()
            for mode in ("popular", "playlists", "favorites"):
                group.add_action(Gio.SimpleAction.new(mode, None))
            group.add_action(Gio.SimpleAction.new("browser", None))

            def on_menu_action(action, _param):
                name = action.get_name()
                if name == "browser":
                    window.close()
                    win.open_url(youtube_url({"kind": "channel", "id": item["id"]},
                                             self.ctx.settings))
                else:
                    window.close()
                    win.show_channel({"kind": "channel", "id": item["id"],
                                      "title": item.get("name") or ""}, name)

            for name in ("popular", "playlists", "favorites", "browser"):
                group.lookup_action(name).connect("activate", on_menu_action)
            row.insert_action_group("chan", group)

            def right_clicked(_gesture, _n, _x, _y):
                # Built per popup so it never outlives the row (GTK4 warns
                # about popovers parented to a finalizing widget).
                popover = Gtk.PopoverMenu.new_from_model(menu)
                popover.set_parent(row)
                popover.set_halign(Gtk.Align.END)
                popover.connect("closed", lambda p: p.unparent())
                popover.popup()

            gesture = Gtk.GestureClick.new()
            gesture.set_button(3)
            gesture.connect("pressed", right_clicked)
            row.add_controller(gesture)

            unsub = Gtk.Button(label="Unsubscribe")
            unsub.add_css_class("flat")

            def unsubscribe(*_):
                def ok(_result):
                    from .cards import VideoCard

                    VideoCard.subscribed_ids.discard(item["id"])
                    row.unparent()
                    self._manage_rows.pop(item["id"], None)
                    rows[:] = [r for r in rows if r[0] is not row]
                    self._toast(f"Unsubscribed from {row.get_title()}.")
                    self.refresh()
                    if not any(isinstance(c, Adw.ActionRow)
                               for c in listbox.observe_children()):
                        listbox.append(empty)

                def fail(exc):
                    self._toast(str(exc).strip() or "Could not unsubscribe.",
                                error=True)

                bridge.call_async("subs.remove", on_result=ok, on_error=fail,
                                  channel_id=item["id"])

            unsub.connect("clicked", unsubscribe)
            row.add_suffix(unsub)
            row.connect("activated", lambda *_: open_channel(item))
            haystack = f"{item.get('name') or ''} {item['id']}".casefold()
            rows.append((row, haystack))
            self._manage_rows[item["id"]] = {"row": row, "unsub": unsub,
                                             "menu": group}
            return row

        def open_channel(item):
            window.close()
            win.show_channel({"kind": "channel", "id": item["id"],
                              "title": item.get("name") or ""})

        def load():
            bridge.call_async("subs.list", on_result=on_list,
                              on_error=lambda exc: on_list({"items": []}))

        self._manage_reload = load
        # Kept on the page so the test can drive the window.
        self._manage_dialog = window
        self._manage_list = listbox
        self._manage_rows = {}
        load()
        window.present()


class LocalListPage(BrowsePage):
    """Watch history, saved videos and local playlists: plain files of video
    IDs shared with the original app."""

    def __init__(self, ctx, name: str, *, empty_title, empty_desc, empty_icon,
                 deletable: bool = False):
        self.list_name = name
        self.deletable = deletable

        super().__init__(
            ctx,
            "local.list",
            {"name": name, "limit": 60},
            empty_title=empty_title,
            empty_desc=empty_desc,
            empty_icon=empty_icon,
        )

        # A slim toolbar above the grid: what a list is for is playing it all
        # and tidying it up.
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bar.set_margin_start(18)
        bar.set_margin_end(18)
        bar.set_margin_top(10)

        play_all = Gtk.Button(label="Play All")
        play_all.add_css_class("suggested-action")
        play_all.connect("clicked", lambda *_: self._play_all())
        bar.append(play_all)

        clear = Gtk.Button(label="Clear List")
        clear.add_css_class("flat")
        clear.connect("clicked", lambda *_: self._clear_list())
        bar.append(clear)

        if deletable:
            delete = Gtk.Button(label="Delete Playlist")
            delete.add_css_class("flat")
            delete.add_css_class("destructive-action")
            delete.connect("clicked", lambda *_: self._delete_playlist())
            bar.append(delete)

        bar.append(Gtk.Box())  # push the buttons left
        self.prepend(bar)

    def _on_results(self, result):
        # The card menu offers "Remove from This List" only when the card
        # knows which list it came from.
        for item in (result or {}).get("items") or []:
            item["list"] = self.list_name
        super()._on_results(result)

    def _play_all(self):
        cards = [c for c in self.grid._cards if c.get("kind", "video") == "video"]
        win = getattr(self.ctx, "_window", None)
        if win is not None:
            win._play_cards(cards)

    def _clear_list(self):
        win = getattr(self.ctx, "_window", None)
        dialog = Adw.MessageDialog(
            transient_for=win,
            heading="Clear this list?",
            body="Every entry will be removed from the list on disk.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("clear", "Clear List")
        dialog.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("clear")
        dialog.connect(
            "response",
            lambda _d, r: r == "clear" and self._do_clear(),
        )
        dialog.present()

    def _do_clear(self):
        def ok(_result):
            self.refresh()

        def failed(exc):
            win = getattr(self.ctx, "_window", None)
            if win is not None:
                win.toast(str(exc), error=True)

        self.ctx.bridge.call_async("local.clear", on_result=ok, on_error=failed, name=self.list_name)

    def _delete_playlist(self):
        win = getattr(self.ctx, "_window", None)
        dialog = Adw.MessageDialog(
            transient_for=win,
            heading="Delete this playlist?",
            body="The playlist file will be deleted from disk.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("delete")
        dialog.connect(
            "response",
            lambda _d, r: r == "delete" and self._do_delete(),
        )
        dialog.present()

    def _do_delete(self):
        def ok(_result):
            win = getattr(self.ctx, "_window", None)
            if win is not None:
                win.delete_list_page(self.list_name)

        def failed(exc):
            win = getattr(self.ctx, "_window", None)
            if win is not None:
                win.toast(str(exc), error=True)

        self.ctx.bridge.call_async("local.delete", on_result=ok, on_error=failed, name=self.list_name)
