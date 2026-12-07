"""Keyboard shortcuts, shown from the main menu.

Built from a UI string rather than by hand: `GtkShortcutsWindow` is a `GtkWindow`
in GTK4, so it has no `add()`/`append()` for its sections, and GtkBuilder is the
documented way to fill one in. Getting this wrong used to mean the shortcuts
window simply never appeared.

The chords live in one table here so the window, the key handlers and the tests
cannot drift apart.
"""

from __future__ import annotations

from xml.sax.saxutils import escape

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gtk  # noqa: E402

# (window section name, window section title, group title, [(accelerator, description), ...])
SHORTCUTS = [
    (
        "browsing",
        "Browsing",
        "Navigation",
        [
            ("<ctrl>f", "Search YouTube"),
            ("slash", "Search YouTube"),
            ("<ctrl>r", "Refresh the current page"),
            ("<alt>1", "Home"),
            ("<alt>2", "Search"),
            ("<alt>3", "Subscriptions"),
            ("<alt>4", "Watch history"),
            ("<alt>5", "Saved videos"),
            ("<ctrl>n", "Subscriptions"),
            ("<ctrl>w", "Watch history"),
            ("<ctrl>u", "Manage saved channels"),
            ("<ctrl><shift>v", "Open the YouTube link on the clipboard"),
        ],
    ),
    (
        "playback",
        "Playback",
        "Playing",
        [
            ("space", "Play the focused card"),
            ("<ctrl>b", "Play the focused card as audio"),
            ("<ctrl>e", "Enqueue the focused card"),
            ("<ctrl>d", "Details for the focused card"),
            ("<ctrl>m", "Videos from the focused card's author"),
            ("<ctrl>k", "Playlists from the focused card's author"),
            ("<ctrl>g", "Favorites of the focused card's author"),
            ("<ctrl>s", "Subscribe to the focused card's author"),
            ("Delete", "Remove the focused card from this list"),
            ("Menu", "Card menu on the focused card"),
            ("F11", "Maximize or unmaximize the window"),
        ],
    ),
    (
        "app",
        "Application",
        "Window",
        [
            ("<ctrl>comma", "Preferences"),
            ("<ctrl>question", "Keyboard shortcuts"),
            ("<ctrl>h", "Keyboard shortcuts"),
            ("<ctrl>q", "Quit"),
        ],
    ),
]

ALL_ACCELERATORS = [keys for _s, _t, _g, items in SHORTCUTS for keys, _d in items]


def _ui_string() -> str:
    parts = [
        "<interface>",
        '<object class="GtkShortcutsWindow" id="win">',
        # Without a title Hyprland reports the window as "python3", which is
        # both poor UX and impossible to screenshot by title.
        '<property name="title">Keyboard Shortcuts</property>',
        "<property name=\"default-width\">640</property>",
    ]
    for section_name, section_title, group_title, items in SHORTCUTS:
        parts.append(
            f'<child><object class="GtkShortcutsSection">'
            f'<property name="section-name">{escape(section_name)}</property>'
            f'<property name="title">{escape(section_title)}</property>'
            f'<property name="max-height">100</property>'
            f'<child><object class="GtkShortcutsGroup">'
            f'<property name="title">{escape(group_title)}</property>'
        )
        for keys, description in items:
            parts.append(
                f'<child><object class="GtkShortcutsShortcut">'
                f'<property name="title">{escape(description)}</property>'
                f'<property name="accelerator">{escape(keys)}</property>'
                f"</object></child>"
            )
        parts.append("</object></child></object></child>")
    parts.append("</object></interface>")
    return "\n".join(parts)


def build_shortcuts_window():
    """A fresh shortcuts window. The caller owns it and adds it to the app."""
    return Gtk.Builder.new_from_string(_ui_string(), -1).get_object("win")
