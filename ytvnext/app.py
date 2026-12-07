"""Application object: owns the backend bridge, settings, thumbnails and window."""

from __future__ import annotations

import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import log
from . import player  # noqa: E402
from .bridge import Bridge, find_repo  # noqa: E402
from .settings import Settings  # noqa: E402
from .thumbs import ThumbLoader  # noqa: E402
from .ui.cards import THUMB_HEIGHT, THUMB_WIDTH  # noqa: E402
from .ui.channel import AVATAR_SIZE  # noqa: E402
from .ui.window import MainWindow  # noqa: E402

APP_ID = "app.youtubeviewer.next"
HERE = os.path.dirname(os.path.abspath(__file__))


class Application(Adw.Application):
    __gtype_name__ = "YtvApplication"

    def __init__(self, repo_dir: str, verbose: bool = False):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        self.repo_dir = repo_dir
        self.verbose = verbose

        self.bridge: Bridge | None = None
        self.settings: Settings | None = None
        self.loader: ThumbLoader | None = None
        self.avatar_loader: ThumbLoader | None = None
        self.player = player
        self.player_path = player.find_player()

        self._window: MainWindow | None = None

    # -- lifecycle ---------------------------------------------------------

    def do_startup(self):
        Adw.Application.do_startup(self)

        self._load_css()
        self._build_app_actions()

        self.bridge = Bridge.for_repo(self.repo_dir, verbose=self.verbose)
        self.settings = Settings(self.bridge)
        self.loader = ThumbLoader(THUMB_WIDTH, THUMB_HEIGHT)
        # Channel avatars: square, fully rounded into a circle (GTK4 CSS does
        # not clip children, so the circle is baked into the pixels).
        self.avatar_loader = ThumbLoader(AVATAR_SIZE, AVATAR_SIZE, radius=AVATAR_SIZE // 2)

        if not self.player_path:
            log.warn("no mpv or vlc found on PATH")

    def do_activate(self):
        if self._window is None:
            self._window = MainWindow(self)

        self._window.present()

        def loaded(_settings):
            if self.verbose and self._window:
                self._window.toast("Settings loaded")

        def failed(exc):
            log.warn(f"settings: {exc}")

        if not self.settings.ready:
            self.settings.load(on_done=loaded, on_error=failed)

    def do_shutdown(self):
        if self.settings is not None:
            self.settings.flush_now()
        if self.bridge is not None:
            self.bridge.quit()
        Adw.Application.do_shutdown(self)

    # -- css ---------------------------------------------------------------

    def _load_css(self):
        path = os.path.join(HERE, "data", "style.css")
        if not os.path.exists(path):
            return

        provider = Gtk.CssProvider()
        try:
            with open(path, "rb") as handle:
                provider.load_from_bytes(GLib.Bytes.new(handle.read()))
        except (OSError, GLib.Error) as exc:
            log.warn(f"stylesheet: {exc}")
            return

        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    # -- actions -----------------------------------------------------------

    def _build_app_actions(self):
        preferences = Gio.SimpleAction.new("preferences", None)
        preferences.connect("activate", lambda *_: self._show_preferences())
        self.add_action(preferences)

        about = Gio.SimpleAction.new("about", None)
        about.connect("activate", lambda *_: self._show_about())
        self.add_action(about)

        shortcuts = Gio.SimpleAction.new("shortcuts", None)
        shortcuts.connect("activate", lambda *_: self._show_shortcuts())
        self.add_action(shortcuts)

        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)

        # The shortcuts window promises these, so they have to be real.
        self.set_accels_for_action("app.preferences", ["<ctrl>comma"])
        self.set_accels_for_action("app.shortcuts", ["<ctrl>question", "<ctrl>slash"])
        self.set_accels_for_action("app.quit", ["<ctrl>q"])

    def _present_or_build(self, kind, build):
        """Show the open window of this class, or build exactly one.

        `get_windows()` is the only trustworthy record of what is on screen: a
        closed AdwWindow leaves that list without emitting "destroy", so a
        cached reference quietly goes stale and presenting it again draws the
        "window is shown after it has been destroyed" warning.
        """
        for window in self.get_windows():
            if isinstance(window, kind) and window.get_visible():
                window.present()
                return window

        window = build()
        window.set_transient_for(self._window)
        # Without this the window is not part of the application: it would not
        # keep the app alive, and nothing could find it again to focus it.
        self.add_window(window)
        window.present()
        return window

    def _show_preferences(self):
        from .ui.preferences import PreferencesWindow

        window = self._present_or_build(PreferencesWindow, lambda: PreferencesWindow(self.ctx))
        window.set_modal(False)

    def _show_about(self):
        def build():
            about = Adw.AboutWindow()
            about.set_application_name("YouTube Viewer")
            about.set_application_icon("youtube-viewer-gtkui")
            about.set_version("next")
            about.set_developer_name("chron1cle")
            about.set_developers(["Trizen, for the youtube-viewer Perl backend"])
            about.set_comments(
                "A modern front end for youtube-viewer. Browsing runs on this toolkit; "
                "all YouTube access still goes through the original Perl backend."
            )
            about.set_website("https://github.com/chron1cle/youtube-viewer-gtkui")
            about.set_issue_url("https://github.com/chron1cle/youtube-viewer-gtkui/issues")
            about.set_license_type(Gtk.License.MIT_X11)
            return about

        self._present_or_build(Adw.AboutWindow, build)

    def _show_shortcuts(self):
        from .ui.shortcuts import build_shortcuts_window

        self._present_or_build(Gtk.ShortcutsWindow, build_shortcuts_window)

    # -- context passed to pages ------------------------------------------

    @property
    def ctx(self):
        return self


def run(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)

    verbose = "--verbose" in argv or "-v" in argv
    repo_dir = find_repo(HERE)

    for flag in ("--verbose", "-v"):
        if flag in argv:
            argv.remove(flag)

    app = Application(repo_dir, verbose=verbose)
    return app.run(argv)
