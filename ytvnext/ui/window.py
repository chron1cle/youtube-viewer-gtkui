"""The main window: a sidebar, a stack of pages, and the actions shared by all of them."""

from __future__ import annotations

import os

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from .cards import action_detail  # noqa: F401 - used in f-strings
from .cards import youtube_url  # noqa: F401 - re-exported for existing callers
from .channel import ChannelPage
from .details import DetailsPage
from .. import downloader
from ..parse_input import parse as parse_input
from .playlist import PlaylistPage
from .playlist import browsable as playlist_browsable
from .pages import BrowsePage, LocalListPage, SearchPage, SubscriptionsPage  # noqa: E402

NAV_ITEMS = [
    ("home", "Home", "user-home-symbolic"),
    ("search", "Search", "system-search-symbolic"),
    ("subscriptions", "Subscriptions", "view-list-symbolic"),
    ("history", "Watch history", "document-open-recent-symbolic"),
    ("saved", "Saved videos", "starred-symbolic"),
]

# Alt+1..5 jump to the sidebar entries, in sidebar order. The shortcuts window
# and the key handler both read this so they cannot drift apart.
PAGE_SHORTCUTS = {f"<alt>{i + 1}": page_id for i, (page_id, _label, _icon) in enumerate(NAV_ITEMS)}


def _walk_cards(widget):
    """Every VideoCard in a widget subtree (cards never nest)."""
    from .cards import VideoCard

    child = widget.get_first_child()
    while child is not None:
        if isinstance(child, VideoCard):
            yield child
        else:
            yield from _walk_cards(child)
        child = child.get_next_sibling()


class SidebarRow(Gtk.ListBoxRow):
    """A sidebar entry. libadwaita's NavigationRow is not exposed here."""

    __gtype_name__ = "YtvSidebarRow"

    def __init__(self, page_id: str, label: str, icon: str):
        super().__init__()

        self.page_id = page_id
        self.set_activatable(True)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        box.set_margin_start(6)
        box.set_margin_end(6)
        box.set_margin_top(7)
        box.set_margin_bottom(7)

        icon_widget = Gtk.Image.new_from_icon_name(icon)
        text = Gtk.Label(label=label, xalign=0)
        text.set_ellipsize(Pango.EllipsizeMode.END)

        box.append(icon_widget)
        box.append(text)
        self.set_child(box)


class MainWindow(Adw.ApplicationWindow):
    __gtype_name__ = "YtvMainWindow"

    # Tests opt out of mainw_size / mainw_maximized persistence entirely,
    # so neither the restore nor the save side touches the user's conf.
    restore_geometry = True

    def __init__(self, app):
        super().__init__(application=app, default_width=1200, default_height=780)
        self.set_title("YouTube Viewer")

        self.ctx = app
        self.pages: dict[str, object] = {}

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        self.toolbar = Adw.ToolbarView()
        self.toast_overlay.set_child(self.toolbar)

        self.header = Gtk.HeaderBar()
        self.title_widget = Adw.WindowTitle(title="Home", subtitle="")
        self.header.set_title_widget(self.title_widget)
        self.toolbar.add_top_bar(self.header)

        self._build_header_buttons()
        self._build_actions()

        # Videos waiting to be played, and the local playlist names shown in
        # each card's "Add to Playlist" submenu.
        self._queue: list[dict] = []
        self._playlist_names: list[str] = []
        from .cards import VideoCard

        VideoCard.playlists_provider = lambda: self._playlist_names
        self.refresh_playlist_names()

        # Preferences that shape the UI load asynchronously with the settings.
        self._watched_loaded = False
        self.ctx.settings.connect_changed(lambda _key: self._apply_settings())
        self._apply_settings()
        self.connect("close-request", self._save_geometry)

        # The card menu shows Subscribe or Unsubscribe depending on whether
        # the channel is already saved; this local file read seeds that.
        from .cards import VideoCard as _VC

        self.ctx.bridge.call_async(
            "subs.list",
            on_result=lambda r: _VC.subscribed_ids.update(
                i.get("id") for i in (r or {}).get("items", []) if i.get("id")
            ),
            on_error=lambda _exc: None,
        )

        self.view_stack = Adw.ViewStack()
        self.view_stack.set_vexpand(True)
        self._build_pages()

        self.split = Adw.NavigationSplitView()
        self.split.set_content(Adw.NavigationPage.new(self.view_stack, "Content"))
        self.split.set_min_sidebar_width(230)
        self.split.set_max_sidebar_width(300)
        self.split.set_show_content(True)
        self.toolbar.set_content(self.split)

        self._build_sidebar()

        self.view_stack.connect("notify::visible-child", self._on_page_changed)
        self._on_page_changed()

        self.present_page("home")

    # -- construction ------------------------------------------------------

    def _build_header_buttons(self):
        # Back lives in the top bar, not on the page: while a video is playing
        # the details page has no room for it, and stop should not be the only
        # way out.
        self.back_btn = Gtk.Button(icon_name="go-previous-symbolic")
        self.back_btn.set_tooltip_text("Back  (Esc)")
        self.back_btn.add_css_class("flat")
        self.back_btn.set_visible(False)
        self.back_btn.connect("clicked", lambda *_: self._leave_details())
        self.header.pack_start(self.back_btn)

        search_button = Gtk.Button(icon_name="system-search-symbolic")
        search_button.set_tooltip_text("Search  (Ctrl+F)")
        search_button.add_css_class("flat")
        search_button.connect("clicked", lambda *_: self.present_page("search", focus=True))
        self.header.pack_start(search_button)

        # Queue: hidden until something is enqueued; the menu is rebuilt on
        # every enqueue so it always lists what is actually waiting. It sits on
        # the right so the (wide) popover has room to open on screen.
        self.queue_button = Gtk.MenuButton()
        self.queue_button.set_icon_name("media-playlist-consecutive-symbolic")
        self.queue_button.add_css_class("flat")
        self.queue_button.set_visible(False)
        self.header.pack_end(self.queue_button)

        menu = Gio.Menu()
        menu.append("Refresh", "win.refresh")
        menu.append("_Open from Clipboard", "win.open_clipboard")
        menu.append("_Preferences", "app.preferences")
        menu.append("_Keyboard Shortcuts", "app.shortcuts")
        menu.append("_About YouTube Viewer", "app.about")
        menu.append("_Quit", "app.quit")

        button = Gtk.MenuButton()
        button.set_icon_name("open-menu-symbolic")
        button.set_menu_model(menu)
        button.add_css_class("flat")
        self.menu_btn = button
        self.header.pack_end(button)

    def _build_actions(self):
        refresh = Gio.SimpleAction.new("refresh", None)
        refresh.connect("activate", lambda *_: self._refresh_current())
        self.add_action(refresh)

        queue_play = Gio.SimpleAction.new("queue_play", None)
        queue_play.connect("activate", lambda *_: self._queue_play())
        self.add_action(queue_play)

        queue_clear = Gio.SimpleAction.new("queue_clear", None)
        queue_clear.connect("activate", lambda *_: self._queue_clear())
        self.add_action(queue_clear)

        queue_remove = Gio.SimpleAction.new("queue_remove", GLib.VariantType.new("i"))
        queue_remove.connect("activate", lambda _a, p: self._queue_remove(p.get_int32()))
        self.add_action(queue_remove)

        open_clip = Gio.SimpleAction.new("open_clipboard", None)
        open_clip.connect("activate", lambda *_: self._open_from_clipboard())
        self.add_action(open_clip)

        controller = Gtk.EventControllerKey.new()
        controller.connect(
            "key-pressed",
            lambda _c, key, code, state: self._on_key(key, state),
        )
        self.add_controller(controller)

        # Space is the player's play/pause, always — never a re-trigger of
        # whatever button was clicked last. Capture phase runs before the
        # focused button's own key handling gets the press.
        space = Gtk.EventControllerKey.new()
        space.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        space.connect("key-pressed", self._on_space)
        self.add_controller(space)

    def _on_space(self, _ctrl, key, _code, _state):
        if key != Gdk.KEY_space:
            return False
        player = self.pages["details"].player
        if not player.is_playing:
            return False
        focus = self.get_focus()
        if isinstance(focus, (Gtk.Entry, Gtk.Text)):
            return False  # typing a space somewhere, e.g. the search row
        player.toggle_pause()
        return True

    def refresh_playlist_names(self):
        """Re-read the local playlists: card submenu names and sidebar rows."""

        def ok(result):
            items = (result or {}).get("items", [])
            self._playlist_names = [
                item["name"] for item in items if not item.get("special")
            ]
            self.refresh_sidebar_playlists(items)

        def failed(_exc):
            pass  # the submenu simply stays empty

        self.ctx.bridge.call_async("local.playlists", on_result=ok, on_error=failed)

    def _queue_remove(self, index: int):
        if 0 <= index < len(self._queue):
            card = self._queue.pop(index)
            self._update_queue_button()
            self.toast(f"Removed {card.get('title') or card.get('id')} from queue")

    def _build_pages(self):
        ctx = self.ctx

        self.pages["home"] = BrowsePage(
            ctx,
            "trending",
            {"max_results": 20},
            empty_title="Nothing trending",
            empty_desc="YouTube returned no popular videos.",
            empty_icon="starred-symbolic",
        )
        self.pages["search"] = SearchPage(ctx)
        self.pages["subscriptions"] = SubscriptionsPage(ctx)
        self.pages["history"] = LocalListPage(
            ctx,
            "history",
            empty_title="Nothing watched yet",
            empty_desc="Videos you play show up here.",
            empty_icon="document-open-recent-symbolic",
        )
        self.pages["saved"] = LocalListPage(
            ctx,
            "saved",
            empty_title="No saved videos",
            empty_desc="Use “Save to Saved Videos” in a card's menu.",
            empty_icon="starred-symbolic",
        )
        # Not in the sidebar: opened from a card's menu, so it has no row of
        # its own and is added to the stack after the navigable pages.
        self.pages["details"] = DetailsPage(self)
        self.pages["channel"] = ChannelPage(self)
        self.pages["playlist"] = PlaylistPage(self)

        for page_id, label, _icon in NAV_ITEMS:
            stack_page = self.view_stack.add_titled(self.pages[page_id], page_id, label)
            stack_page.set_icon_name(_icon)
        self.view_stack.add_titled(self.pages["details"], "details", "Details")
        self.view_stack.add_titled(self.pages["channel"], "channel", "Channel")
        self.view_stack.add_titled(self.pages["playlist"], "playlist", "Playlist")

    def _build_sidebar(self):
        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        listbox.add_css_class("navigation-sidebar")
        listbox.connect("row-selected", self._on_row_selected)

        for page_id, label, icon in NAV_ITEMS:
            listbox.append(SidebarRow(page_id, label, icon))

        # Local playlists, shared with the original app. The section is
        # rebuilt whenever the files change.
        section = Gtk.Label(label="Playlists", xalign=0)
        section.add_css_class("caption")
        section.add_css_class("dim-label")
        section.set_margin_start(14)
        section.set_margin_top(12)
        section.set_margin_bottom(2)
        self._sidebar_section = section
        listbox.append(section)

        self._sidebar_lists = listbox
        self._playlist_rows: dict[str, Gtk.ListBoxRow] = {}

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        scrolled.set_child(listbox)

        new_button = Gtk.Button(label="New Playlist")
        new_button.add_css_class("flat")
        new_button.set_margin_start(10)
        new_button.set_margin_end(10)
        new_button.set_margin_top(4)
        new_button.set_margin_bottom(10)
        new_button.connect("clicked", lambda *_: self._new_playlist_dialog())

        # A header for the sidebar. Adw.NavigationSidebarPage is not available
        # in this typelib, so the title is drawn by hand.
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.add_css_class("ytv-sidebar-header")
        header.set_margin_start(14)
        header.set_margin_end(14)
        header.set_margin_top(14)
        header.set_margin_bottom(6)

        title = Gtk.Label(label="YouTube Viewer")
        title.add_css_class("title-5")
        title.set_xalign(0)
        title.set_hexpand(True)
        header.append(title)

        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sidebar.append(header)
        sidebar.append(scrolled)
        sidebar.append(new_button)

        self.split.set_sidebar(Adw.NavigationPage.new(sidebar, "Sidebar"))

        self._rows = listbox

    def refresh_sidebar_playlists(self, items: list[dict]):
        """Rebuild the sidebar's playlist rows from local.playlists results."""
        lists = [item for item in items if not item.get("special")]

        # Drop rows whose playlist is gone.
        for name in list(self._playlist_rows):
            if name not in {item["name"] for item in lists}:
                self._sidebar_lists.remove(self._playlist_rows.pop(name))

        for item in lists:
            name = item["name"]
            if name not in self._playlist_rows:
                row = SidebarRow(f"list:{item['file']}", name, "folder-documents-symbolic")
                self._sidebar_lists.append(row)
                self._playlist_rows[name] = row
            else:
                self._playlist_rows[name].set_tooltip_text(f"{item['count']} videos")

        self._sidebar_section.set_visible(bool(lists))

    def _new_playlist_dialog(self):
        # Adw.MessageDialog's entry API is newer than the typelib installed
        # here, so the name prompt is a small Adw.Dialog instead.
        dialog = Adw.Dialog()
        dialog.set_title("New Playlist")
        dialog.set_content_width(360)
        dialog.set_follows_content_size(True)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_start(18)
        box.set_margin_end(18)
        box.set_margin_top(18)
        box.set_margin_bottom(18)

        # Adw.EntryRow insists on living inside a GtkListBox.
        listbox = Gtk.ListBox()
        listbox.add_css_class("boxed-list")
        entry = Adw.EntryRow(title="Playlist name")
        listbox.append(entry)
        box.append(listbox)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        buttons.set_halign(Gtk.Align.END)

        cancel = Gtk.Button(label="Cancel")
        cancel.add_css_class("flat")
        cancel.connect("clicked", lambda *_: dialog.force_close())
        buttons.append(cancel)

        create = Gtk.Button(label="Create")
        create.add_css_class("suggested-action")
        buttons.append(create)
        box.append(buttons)

        dialog.set_child(box)

        def create_clicked(*_):
            name = entry.get_text().strip()
            if not name:
                self.toast("Pick a name for the playlist.", error=True)
                return
            dialog.force_close()
            self._create_playlist(name)

        create.connect("clicked", create_clicked)
        entry.connect("entry-activated", create_clicked)
        dialog.present(self)

    def _create_playlist(self, name: str):
        def ok(result):
            self.refresh_playlist_names()
            page_id = f"list:{result['file']}"
            GLib.idle_add(lambda: self.present_page(page_id))

        def failed(exc):
            self.toast(str(exc), error=True)

        self.ctx.bridge.call_async(
            "local.create", on_result=ok, on_error=failed, name=name
        )

    def delete_list_page(self, name: str):
        """After a playlist file is deleted: drop its page and sidebar row."""
        page_id = f"list:{name}"
        base = name[:-4] if name.endswith(".txt") else name
        was_visible = self.view_stack.get_visible_child_name() == page_id
        page = self.pages.pop(page_id, None)
        if page is not None:
            self.view_stack.remove(page)
        for row_name, row in list(self._playlist_rows.items()):
            if row_name == base or f"list:{row_name}" == page_id:
                self._sidebar_lists.remove(row)
                del self._playlist_rows[row_name]
        self.refresh_playlist_names()
        if was_visible:
            self.present_page("home")

    # -- navigation --------------------------------------------------------

    def _sidebar_rows(self):
        child = self._rows.get_first_child()
        while child is not None:
            # Only SidebarRows are navigable; the "Playlists" section label
            # is wrapped in a plain ListBoxRow by Gtk.ListBox.
            if isinstance(child, SidebarRow):
                yield child
            child = child.get_next_sibling()

    def present_page(self, page_id: str, focus: bool = False):
        if page_id.startswith("list:"):
            self._ensure_list_page(page_id)

        for row in self._sidebar_rows():
            if getattr(row, "page_id", None) == page_id:
                self._rows.select_row(row)
                break

        self.view_stack.set_visible_child_name(page_id)
        self.split.set_show_content(True)

        page = self.pages.get(page_id)
        if focus and isinstance(page, SearchPage):
            page.focus_entry()
        if isinstance(page, (BrowsePage, LocalListPage)) and not page._loaded:
            page.refresh()

    def _ensure_list_page(self, page_id: str):
        """Local playlist pages are built the first time they are opened."""
        if page_id in self.pages:
            return

        name = page_id[len("list:"):]
        display = name[:-4] if name.endswith(".txt") else name
        page = LocalListPage(
            self.ctx,
            name,
            empty_title="Empty playlist",
            empty_desc="Add videos to it from a card's menu.",
            empty_icon="folder-documents-symbolic",
            deletable=True,
        )
        self.pages[page_id] = page
        stack_page = self.view_stack.add_titled(page, page_id, display)
        stack_page.set_icon_name("folder-documents-symbolic")

    def _on_row_selected(self, _listbox, row):
        if row is not None:
            self.present_page(row.page_id)

    def _on_page_changed(self, *_):
        name = self.view_stack.get_visible_child_name()
        if name != "details":
            # Audio from a page that is not on screen would be a ghost.
            self.pages["details"].player.stop()
        self.back_btn.set_visible(name == "details")
        if name == "details":
            card = self.pages["details"]._card or {}
            self.title_widget.set_title(card.get("title") or "Details")
            self.title_widget.set_subtitle(card.get("channel") or "")
            return
        if name == "channel":
            card = getattr(self.pages["channel"], "_card", None) or {}
            self.title_widget.set_title(card.get("title") or card.get("channel") or "Channel")
            self.title_widget.set_subtitle("Channel")
            return
        if name == "playlist":
            card = getattr(self.pages["playlist"], "_card", None) or {}
            self.title_widget.set_title(card.get("title") or "Playlist")
            self.title_widget.set_subtitle("Playlist")
            return
        if name.startswith("list:"):
            display = name[len("list:"):]
            if display.endswith(".txt"):
                display = display[:-4]
            self.title_widget.set_title(display)
            self.title_widget.set_subtitle("Local playlist")
            return
        titles = {page_id: label for page_id, label, _icon in NAV_ITEMS}
        self.title_widget.set_title(titles.get(name, "YouTube Viewer"))
        self.title_widget.set_subtitle("")

    def _refresh_current(self):
        page = self.view_stack.get_visible_child()
        if isinstance(page, (BrowsePage, LocalListPage)):
            page.refresh()
        elif isinstance(page, SearchPage):
            page.search()

    def _focused_card(self):
        """The VideoCard holding keyboard focus, if any."""
        from .cards import VideoCard

        widget = self.get_focus()
        while widget is not None and not isinstance(widget, VideoCard):
            widget = widget.get_parent()
        return widget

    def _channel_of_focused(self, mode: str):
        """Open the focused card's channel in one of the original's modes."""
        card = self._focused_card()
        if card is None:
            return False
        self.show_channel(card.card, mode)
        return True

    def _on_key(self, key, state):
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(state & Gdk.ModifierType.ALT_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if ctrl and shift and key in (Gdk.KEY_v, ord("V")):
            self._open_from_clipboard()
            return True
        if ctrl and key in (Gdk.KEY_f, ord("F")):
            self.present_page("search", focus=True)
            return True
        if ctrl and key in (Gdk.KEY_r, ord("R")):
            self._refresh_current()
            return True
        # The original's Ctrl+B / Ctrl+D, applied to the focused card.
        if ctrl and key in (Gdk.KEY_b, ord("B")):
            card = self._focused_card()
            if card is not None:
                self.play_card(card.card, audio_only=True)
                return True
            return False
        if ctrl and key in (Gdk.KEY_d, ord("D")):
            card = self._focused_card()
            if card is not None:
                self.show_details(card.card)
                return True
            return False
        # The original's remaining chords. Ctrl+R is refresh here instead of
        # the original's "related videos": the details page (Ctrl+D) shows
        # related videos, and Ctrl+R as refresh is the modern convention.
        if ctrl and key in (Gdk.KEY_e, ord("E")):
            card = self._focused_card()
            if card is not None:
                self.enqueue_card(card.card)
                return True
            return False
        if ctrl and key in (Gdk.KEY_g, ord("G")):
            return self._channel_of_focused("favorites")
        if ctrl and key in (Gdk.KEY_k, ord("K")):
            return self._channel_of_focused("playlists")
        if ctrl and key in (Gdk.KEY_m, ord("M")):
            return self._channel_of_focused("videos")
        if ctrl and key in (Gdk.KEY_s, ord("S")):
            card = self._focused_card()
            if card is not None:
                self._subscribe_card(card.card)
                return True
            return False
        if ctrl and key in (Gdk.KEY_n, ord("N")):
            self.present_page("subscriptions")
            return True
        if ctrl and key in (Gdk.KEY_w, ord("W")):
            self.present_page("history")
            return True
        if ctrl and key in (Gdk.KEY_u, ord("U")):
            self.present_page("subscriptions")
            self.pages["subscriptions"]._manage_channels()
            return True
        if ctrl and key in (Gdk.KEY_h, ord("H")):
            self.get_application().activate_action("shortcuts", None)
            return True
        if key == Gdk.KEY_Delete:
            card = self._focused_card()
            if card is not None:
                self._remove_from_list(card.card)
                return True
            return False
        if key == Gdk.KEY_F11:
            # The original's F11 toggles maximized, not fullscreen.
            if self.is_maximized():
                self.unmaximize()
            else:
                self.maximize()
            return True
        if key == Gdk.KEY_slash:
            self.present_page("search", focus=True)
            return True
        if key == Gdk.KEY_Escape:
            if self.is_fullscreen():
                self.set_player_fullscreen(False)
                return True
            if self.view_stack.get_visible_child_name() == "details":
                self._leave_details()
                return True
            if self.view_stack.get_visible_child_name() == "channel":
                self._leave_channel()
                return True
            if self.view_stack.get_visible_child_name() == "playlist":
                self._leave_playlist()
                return True
        # Alt+1..5 jump to the sidebar entries, in sidebar order.
        if alt and not ctrl and Gdk.KEY_1 <= key <= Gdk.KEY_9:
            index = key - Gdk.KEY_1
            page_id = list(PAGE_SHORTCUTS.values())[index] if index < len(PAGE_SHORTCUTS) else None
            if page_id is not None:
                self.present_page(page_id, focus=page_id == "search")
                return True
        return False

    # -- shared actions ----------------------------------------------------

    def toast(self, message: str, error: bool = False):
        toast = Adw.Toast(title=message)
        toast.set_timeout(4 if error else 3)
        if error:
            # An overlay shows one toast at a time and queues the rest;
            # an error should interrupt the routine toast on screen, not
            # wait behind it.
            toast.set_priority(Adw.ToastPriority.HIGH)
        self.toast_overlay.add_toast(toast)

    def play_card(self, card: dict, audio_only: bool = False):
        kind = card.get("kind", "video")

        if kind == "channel":
            self.show_channel(card)
            return
        if kind == "playlist":
            if playlist_browsable(card):
                self.show_playlist(card)
            else:
                self.open_url(youtube_url(card, self.ctx.settings))
            return
        if kind != "video":
            self.open_url(youtube_url(card, self.ctx.settings))
            return

        if self.embed_available:
            self._play_embedded(card, audio_only)
        else:
            self._play_external(card, audio_only)

    @property
    def embed_available(self) -> bool:
        """Embedded playback is on in preferences and this interpreter can do it."""
        if not self.ctx.settings.get_bool("embedded_player"):
            return False
        if not hasattr(self, "_embed_ok"):
            from .. import mpv_embed

            self._embed_ok = mpv_embed.available()
        return self._embed_ok

    def _play_embedded(self, card: dict, audio_only: bool = False):
        """Play in the window: open the details page and pin the video on top."""
        page = self.pages["details"]
        current = self.view_stack.get_visible_child_name()
        if current != "details" or (page._card or {}).get("id") != card["id"]:
            self.show_details(card)
        self._embedded_card = card
        # The player area appears right away with a spinner, where the video
        # will be: no layout jump when the stream resolves.
        page.player.show_loading()

        def ready(result):
            # The user may have left the page or picked another video while
            # the stream was resolving; a late reply must not hijack either.
            if self._embedded_card is not card:
                return
            page.player.play(
                result["video_url"],
                audio_url=result.get("audio_url"),
                title=result.get("title") or card.get("title") or "",
                srt_file=result.get("srt_file"),
                audio_only=audio_only,
            )
            self.ctx.bridge.call_async("history.add", video_id=card["id"])
            self._mark_watched(card["id"])
            self._title_to_history(card)

        def failed(exc):
            page.player.abort_loading()
            self.toast(str(exc), error=True)

        self.ctx.bridge.call_async("video.stream_url", on_result=ready, on_error=failed, video_id=card["id"])

    def play_current_externally(self):
        """The player's External button: hand the video that is playing to mpv."""
        card = getattr(self, "_embedded_card", None)
        if card is not None:
            self.pages["details"].player.stop()
            self._play_external(card)

    def _play_external(self, card: dict, audio_only: bool = False):
        self.toast(f"Loading {card.get('title') or 'video'}…")

        # The audio_only preference makes every playback audio-only, like
        # the original; the menu action forces it for one video.
        audio_only = audio_only or bool(self.ctx.settings.get_bool("audio_only"))

        def ready(result):
            found = self.ctx.player_path
            if not found:
                self.toast("No media player found (install mpv)", error=True)
                return
            try:
                self.ctx.player.play(
                    found,
                    result["video_url"],
                    result.get("audio_url"),
                    result.get("title") or card.get("title") or "",
                    fullscreen=bool(self.ctx.settings.get_bool("fullscreen")),
                    audio_only=audio_only,
                    srt_file=result.get("srt_file"),
                )
            except OSError as exc:
                self.toast(f"Could not start the player: {exc}", error=True)
                return

            self.toast(f"Playing in {GLib.path_get_basename(found)}")
            self.ctx.bridge.call_async("history.add", video_id=card["id"])
            self._mark_watched(card["id"])
            self._title_to_history(card)

        def failed(exc):
            self.toast(str(exc), error=True)

        self.ctx.bridge.call_async("video.stream_url", on_result=ready, on_error=failed, video_id=card["id"])

    def card_menu(self, action: str, card: dict, param: str = ""):
        if action == "card.play":
            self.play_card(card)
        elif action == "card.audio":
            self.play_card(card, audio_only=True)
        elif action == "card.enqueue":
            self.enqueue_card(card)
        elif action == "card.details":
            self.show_details(card)
        elif action == "card.external":
            self._play_external(card)
        elif action == "card.channel":
            self.show_channel(card)
        elif action == "card.copy":
            self.copy_text(youtube_url(card, self.ctx.settings))
        elif action == "card.browser":
            self.open_url(youtube_url(card, self.ctx.settings))
        elif action == "card.save":
            self._add_to_list("saved", card)
        elif action == "card.addto":
            self._add_to_list(param, card)
        elif action == "card.remove":
            self._remove_from_list(card)
        elif action == "card.download":
            self.download_video(card)
        elif action == "card.subscribe":
            self._subscribe_card(card)
        elif action == "card.saveplaylist":
            self.save_playlist_local(card.get("id"), card.get("title"))

    # -- watch history -------------------------------------------------------

    def _apply_settings(self):
        """Preferences that shape the UI, applied once and on every change."""
        from .cards import VideoCard
        from .results import ResultsGrid

        self._apply_saved_geometry()

        ResultsGrid.min_seconds = self.ctx.settings.get_int("video_min_seconds", 0)
        ResultsGrid.hide_shorts = self.ctx.settings.get_bool("hide_shorts")

        VideoCard.show_thumbs = self.ctx.settings.get_bool("show_thumbs")
        VideoCard.tooltips = self.ctx.settings.get_bool("tooltips")
        VideoCard.tooltip_max_len = self.ctx.settings.get_int("tooltip_max_len", 512)
        if hasattr(self, "view_stack"):
            for card in _walk_cards(self.view_stack):
                card._apply_prefs()
            self.pages["details"].apply_related_pref()

        color = str(self.ctx.settings.get("watch_history_color") or "blue")
        if color != VideoCard.watch_color:
            VideoCard.watch_color = color
            self._repaint_watched()
        if self._watched_loaded or not self.ctx.settings.ready:
            return
        self._watched_loaded = True
        if not self.ctx.settings.get_bool("watch_history"):
            return

        def ok(result):
            VideoCard.watched_ids.update(i for i in (result or {}).get("items", []) if i)
            # Cards rendered before the file was read need a repaint.
            self._repaint_watched()

        self.ctx.bridge.call_async(
            "history.ids", on_result=ok, on_error=lambda _exc: None
        )

    def _apply_saved_geometry(self):
        """The original restores mainw_size / mainw_maximized on startup."""
        if (getattr(self, "_geometry_applied", False)
                or not MainWindow.restore_geometry
                or not self.ctx.settings.ready):
            return
        self._geometry_applied = True
        size = self.ctx.settings.get_str("mainw_size", "")
        try:
            width, height = (int(part) for part in size.lower().split("x"))
        except ValueError:
            return
        if width >= 400 and height >= 300:
            self.set_default_size(width, height)
        if self.ctx.settings.get_bool("mainw_maximized"):
            self.maximize()

    def _save_geometry(self, *_ignored):
        """Remember the window size for the next start (and for the original
        app, which reads the same keys). Like the original, the size is stored
        whatever the maximized state; the flag decides how it is restored."""
        settings = self.ctx.settings
        if not settings.ready or not MainWindow.restore_geometry:
            return False
        settings.set("mainw_size", f"{self.get_width()}x{self.get_height()}")
        settings.set("mainw_maximized", 1 if self.is_maximized() else 0)
        return False

    def _repaint_watched(self):
        for page in self.pages.values():
            grid = getattr(page, "grid", None)
            if grid is not None:
                grid.repaint_watched()

    def _mark_watched(self, video_id: str | None):
        """A video was just played: color its title everywhere it's shown."""
        from .cards import VideoCard

        if not video_id:
            return
        VideoCard.watched_ids.add(video_id)
        for page in self.pages.values():
            grid = getattr(page, "grid", None)
            if grid is not None:
                grid.mark_watched(video_id)

    # -- local subscriptions -------------------------------------------------

    def _subscribe_card(self, card: dict):
        """Toggle the card's channel in youtube_users.txt (the original app's
        "Save channel"), shared with the Subscriptions page."""
        if card.get("kind") == "channel":
            channel_id, name = card.get("id"), card.get("title") or ""
        else:
            channel_id, name = card.get("channel_id"), card.get("channel") or ""
        if not channel_id:
            return

        from .cards import VideoCard

        if channel_id in VideoCard.subscribed_ids:

            def ok_unsub(_result):
                VideoCard.subscribed_ids.discard(channel_id)
                self.toast(f"Unsubscribed from {name or channel_id}")

            self.ctx.bridge.call_async(
                "subs.remove",
                on_result=ok_unsub,
                on_error=lambda exc: self.toast(str(exc), error=True),
                channel_id=channel_id,
            )
            return

        def ok(_result):
            VideoCard.subscribed_ids.add(channel_id)
            self.toast(f"Subscribed to {name or channel_id}")

        self.ctx.bridge.call_async(
            "subs.add",
            on_result=ok,
            on_error=lambda exc: self.toast(str(exc), error=True),
            channel_id=channel_id,
            name=name,
        )

    # -- saving a playlist locally -------------------------------------------

    def save_playlist_local(self, playlist_id: str | None, title: str | None):
        """Download a playlist's video IDs into a local list (the original
        app's "Save playlist"), then show it in the sidebar."""
        if not playlist_id:
            return

        def ok(result):
            self.refresh_playlist_names()
            self.toast(f"Saved {result['count']} videos to {result['name']}")
            page_id = f"list:{result['file']}"
            GLib.idle_add(lambda: self._ensure_list_page(page_id))

        self.ctx.bridge.call_async(
            "local.save_playlist",
            on_result=ok,
            on_error=lambda exc: self.toast(str(exc), error=True),
            playlist_id=playlist_id,
            title=title or "",
        )

    # -- downloading ---------------------------------------------------------

    def download_video(self, card: dict):
        if card.get("kind", "video") != "video" or not card.get("id"):
            return

        configured = self.ctx.settings.get_str("ytdl_cmd").strip() or None
        found = downloader.find_downloader(configured)
        if not found:
            self.toast("Install yt-dlp to download videos", error=True)
            return

        directory = downloader.downloads_dir(
            self.ctx.settings.get_str("downloads_dir").strip() or None
        )
        try:
            pid = downloader.download(found, youtube_url(card, self.ctx.settings), directory)
        except OSError as exc:
            self.toast(f"Could not start the download: {exc}", error=True)
            return

        title = card.get("title") or card["id"]
        self.toast(f"Downloading “{title}” to {directory}")

        def watch(_pid, _status, *_rest):
            name = title if len(title) <= 48 else title[:47] + "…"
            ok = os.WIFEXITED(_status) and os.WEXITSTATUS(_status) == 0
            if ok:
                self.toast(f"Downloaded “{name}”")
            else:
                self.toast(f"Download failed: {name}", error=True)
            return False

        GLib.child_watch_add(pid, watch)

    # -- saving to local lists ----------------------------------------------

    def _list_pages(self, name: str):
        """Pages showing the list `name`, which may be a display name or a
        file name (the bridge accepts both)."""
        base = name[:-4] if name.endswith(".txt") else name
        for page in self.pages.values():
            list_name = getattr(page, "list_name", None)
            if list_name and (list_name == name or list_name == f"{base}.txt"):
                yield page

    def _add_to_list(self, name: str, card: dict):
        if card.get("kind", "video") != "video" or not card.get("id"):
            return

        def ok(_result):
            self.toast(f"Saved to {name}")
            # If that list is on screen, show the new entry right away.
            for page in self._list_pages(name):
                page.refresh()

        def failed(exc):
            self.toast(str(exc), error=True)

        self.ctx.bridge.call_async(
            "local.add", on_result=ok, on_error=failed, name=name, video_id=card["id"]
        )

    def _remove_from_list(self, card: dict):
        name = card.get("list")
        if not name or not card.get("id"):
            return

        def ok(_result):
            for page in self._list_pages(name):
                page.grid.remove_card(card["id"])
            self.toast("Removed from list")

        def failed(exc):
            self.toast(str(exc), error=True)

        self.ctx.bridge.call_async(
            "local.remove", on_result=ok, on_error=failed, name=name, video_id=card["id"]
        )

    # -- queue ---------------------------------------------------------------

    def enqueue_card(self, card: dict):
        if card.get("kind", "video") != "video" or not card.get("id"):
            return
        self._queue.append(card)
        self._update_queue_button()
        self.toast(f"Enqueued {card.get('title') or card['id']}  ({len(self._queue)} in queue)")

    def _update_queue_button(self):
        n = len(self._queue)
        self.queue_button.set_visible(n > 0)
        self.queue_button.set_tooltip_text(f"Play queue ({n})")

        menu = Gio.Menu()
        for i, card in enumerate(self._queue):
            title = (card.get("title") or card.get("id") or "video")
            if len(title) > 48:
                title = title[:47] + "…"
            menu.append(title, f"win.queue_remove::{action_detail(i)}")
        menu.append("Play Enqueued Videos", "win.queue_play")
        menu.append("Clear Queue", "win.queue_clear")
        self.queue_button.set_menu_model(menu)

    def _queue_play(self):
        if not self._queue:
            return
        cards = list(self._queue)
        self._queue.clear()
        self._update_queue_button()
        self._play_cards(cards)

    def _play_cards(self, cards: list[dict]):
        """Resolve each stream (merged, so audio travels with the video) and
        hand mpv the whole list at once."""
        if not cards:
            return
        found = self.ctx.player_path
        if not found:
            self.toast("No media player found (install mpv)", error=True)
            return

        self.toast(f"Playing {len(cards)} video{'s' if len(cards) != 1 else ''}…")

        urls = [None] * len(cards)
        state = {"left": len(cards), "failed": 0}

        def launch():
            picked = [u for u in urls if u]
            if not picked:
                self.toast("None of the videos could be resolved", error=True)
                return
            if state["failed"]:
                self.toast(f"{state['failed']} of {len(cards)} videos were skipped", error=True)
            try:
                self.ctx.player.play_list(
                    found, picked,
                    title=cards[0].get("title") or "",
                    fullscreen=bool(self.ctx.settings.get_bool("fullscreen")),
                )
            except OSError as exc:
                self.toast(f"Could not start the player: {exc}", error=True)

        def one_done(i, result, exc):
            if exc is None and result and result.get("video_url"):
                urls[i] = result["video_url"]
            else:
                state["failed"] += 1
            state["left"] -= 1
            if state["left"] == 0:
                launch()

        for i, card in enumerate(cards):
            self.ctx.bridge.call_async(
                "video.stream_url",
                on_result=lambda r, i=i: one_done(i, r, None),
                on_error=lambda e, i=i: one_done(i, None, e),
                video_id=card["id"],
                merged=1,
            )
            self.ctx.bridge.call_async("history.add", video_id=card["id"])
            self._mark_watched(card["id"])
            self._title_to_history(card)

    def _title_to_history(self, card: dict):
        """The original's save_titles_to_history: watched video titles join
        gtk-history.txt as ~-prefixed lines (never offered as keywords)."""
        title = card.get("title")
        if title and self.ctx.settings.get_bool("save_titles_to_history"):
            self.ctx.bridge.call_async("search.history.add", text=title,
                                       title=1)

    def _queue_clear(self):
        n = len(self._queue)
        self._queue.clear()
        self._update_queue_button()
        self.toast(f"Cleared {n} queued video{'s' if n != 1 else ''}")

    def _open_from_clipboard(self):
        """Open the YouTube link or ID on the clipboard, if there is one.

        Same recognition as the search box (parse_input), so a watch URL,
        a shorts link, a playlist, a channel, an @handle or a bare ID all
        work; anything else gets a toast instead of a wrong turn.
        """

        def on_text(clipboard, result):
            try:
                text = clipboard.read_text_finish(result)
            except GLib.Error:
                text = None
            parsed = parse_input(text or "")
            if parsed is None:
                self.toast("No YouTube link in the clipboard", error=True)
                return
            self.open_parsed(*parsed)

        self.get_clipboard().read_text_async(None, on_text)

    def open_parsed(self, kind: str, target: str):
        """Open a pasted URL/ID: video, channel, playlist, or @handle."""
        if kind == "video":
            self.show_details({"kind": "video", "id": target})
        elif kind == "playlist":
            self.show_playlist({"kind": "playlist", "id": target})
        elif kind == "channel":
            self.show_channel({"kind": "channel", "id": target})
        elif kind == "handle":
            # @handle or legacy username: resolve to a channel id first.
            def ok(result):
                self.show_channel({"kind": "channel", "id": (result or {}).get("channel_id")})

            def failed(exc):
                self.toast(str(exc).strip() or "Channel not found", error=True)

            self.ctx.bridge.call_async(
                "channels.resolve", on_result=ok, on_error=failed, name=target
            )

    def show_details(self, card: dict):
        """Open the details page for one video and remember where to go back."""
        if card.get("kind", "video") != "video":
            return
        current = self.view_stack.get_visible_child_name()
        self._details_return = None if current == "details" else current
        self.pages["details"].open_card(card)
        self.view_stack.set_visible_child_name("details")
        self.split.set_show_content(True)

    def _leave_details(self):
        target = getattr(self, "_details_return", None) or "home"
        self._details_return = None
        self.present_page(target)

    def set_player_fullscreen(self, on: bool):
        """Fullscreen means the player owns the whole window: the sidebar and
        the header bar step out too, not just the details content."""
        page = self.pages["details"]
        page.player.set_fullscreen(on)
        page.set_content_visible(not on)
        self.header.set_visible(not on)
        if on:
            # set_sidebar(None) alone leaves the pane allocated at its last
            # width (a blank band beside the video on libadwaita 1.10), so
            # the widths must collapse to 0 as well.
            self._saved_sidebar = self.split.get_sidebar()
            self._saved_sidebar_widths = (self.split.get_min_sidebar_width(),
                                          self.split.get_max_sidebar_width())
            self.split.set_sidebar(None)
            self.split.set_min_sidebar_width(0)
            self.split.set_max_sidebar_width(0)
        elif getattr(self, "_saved_sidebar", None) is not None:
            lo, hi = getattr(self, "_saved_sidebar_widths", (230, 300))
            self.split.set_sidebar(self._saved_sidebar)
            self.split.set_min_sidebar_width(lo)
            self.split.set_max_sidebar_width(hi)
            self._saved_sidebar = None
            self._saved_sidebar_widths = None
        if on:
            self.fullscreen()
        else:
            self.unfullscreen()

    def show_channel(self, card: dict, mode: str = "videos"):
        """Open the channel page for a channel card, or a video's channel."""
        if not self.pages["channel"].channel_id_for(card):
            return
        current = self.view_stack.get_visible_child_name()
        self._channel_return = None if current == "channel" else current
        self.pages["channel"].open_card(card, mode)
        self.view_stack.set_visible_child_name("channel")
        self.split.set_show_content(True)

    def _leave_channel(self):
        target = getattr(self, "_channel_return", None) or "home"
        self._channel_return = None
        self.present_page(target)

    def show_playlist(self, card: dict):
        """Open the playlist page for a playlist card."""
        if not card or card.get("kind") != "playlist":
            return
        current = self.view_stack.get_visible_child_name()
        self._playlist_return = None if current == "playlist" else current
        self.pages["playlist"].open_card(card)
        self.view_stack.set_visible_child_name("playlist")
        self.split.set_show_content(True)

    def _leave_playlist(self):
        target = getattr(self, "_playlist_return", None) or "home"
        self._playlist_return = None
        self.present_page(target)

    def copy_text(self, text: str):
        display = self.get_display()
        clipboard = display.get_clipboard()
        clipboard.set(text)
        self.toast("Link copied to clipboard")

    def open_url(self, url: str):
        try:
            Gio.AppInfo.launch_default_for_uri(url, None)
        except GLib.Error as exc:
            self.toast(f"Could not open a browser: {exc.message}", error=True)
