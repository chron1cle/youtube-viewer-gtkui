"""The details page: everything about one video, with its comments.

Opened from a card's menu, or by playing a video. When something is playing
the embedded player is pinned at the top of the pane, full width, and the
title, buttons, description and comments scroll underneath it in their own
scrolled window — the video never scrolls out of view.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from datetime import datetime, timezone  # noqa: E402

from gi.repository import Adw, Gtk, Pango  # noqa: E402

from .cards import youtube_url  # noqa: E402
from .player import PlayerWidget  # noqa: E402

MAX_WIDTH = 860
DESCRIPTION_FOLD = 300
RELATED_LIMIT = 8
RELATED_WIDTH, RELATED_HEIGHT = 200, 112

AVATAR_CLASSES = ("ytv-avatar-c0", "ytv-avatar-c1", "ytv-avatar-c2",
                  "ytv-avatar-c3", "ytv-avatar-c4", "ytv-avatar-c5")


def _ago(iso: str) -> str:
    """'2026-12-01T10:00:00Z' -> '5d ago'."""
    if not iso:
        return ""
    try:
        when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return ""
    secs = int((datetime.now(timezone.utc) - when).total_seconds())
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    if secs < 86400 * 31:
        return f"{secs // 86400}d ago"
    if secs < 86400 * 365:
        return f"{secs // (86400 * 30)}mo ago"
    return f"{secs // (86400 * 365)}y ago"


def _likes(count: int) -> str:
    if count <= 0:
        return ""
    if count >= 1000:
        return f"{count / 1000:.1f}K likes" if count < 1_000_000 else f"{count / 1_000_000:.1f}M likes"
    return f"{count} like{'s' if count != 1 else ''}"


class CommentRow(Gtk.Box):
    """One top-level comment, with its replies indented underneath."""

    __gtype_name__ = "YtvCommentRow"

    def __init__(self, comment: dict, reply: bool = False):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.add_css_class("ytv-comment")
        if reply:
            self.set_margin_start(46)

        author = comment.get("author") or "?"
        initial = author.lstrip("@")[:1].upper() or "?"
        avatar = Gtk.Label(label=initial)
        avatar.add_css_class("ytv-avatar")
        avatar.add_css_class(AVATAR_CLASSES[sum(map(ord, author)) % len(AVATAR_CLASSES)])
        avatar.set_valign(Gtk.Align.START)

        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        column.set_hexpand(True)

        meta = Gtk.Label(xalign=0)
        meta.add_css_class("caption")
        meta.add_css_class("dim-label")
        meta.set_text("  ·  ".join(p for p in (
            _ago(comment.get("published") or ""),
            _likes(int(comment.get("likes") or 0)),
        ) if p))

        text = Gtk.Label(xalign=0)
        text.set_wrap(True)
        text.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        text.set_selectable(True)
        text.set_text((comment.get("text") or "").strip())

        column.append(self._author_label(author))
        column.append(meta)
        column.append(text)

        replies = comment.get("replies") or []
        for one in replies:
            column.append(CommentRow(one, reply=True))

        extra = int(comment.get("reply_count") or 0) - len(replies)
        if extra > 0:
            more = Gtk.Label(xalign=0)
            more.add_css_class("caption")
            more.add_css_class("dim-label")
            more.set_text(f"+{extra} more repl{'ies' if extra != 1 else 'y'}")
            column.append(more)

        self.append(avatar)
        self.append(column)

    @staticmethod
    def _author_label(author: str) -> Gtk.Label:
        label = Gtk.Label(xalign=0)
        label.add_css_class("ytv-comment-author")
        label.set_text(author)
        return label


class DetailsPage(Gtk.Box):
    """Header + description + comments for one video."""

    __gtype_name__ = "YtvDetailsPage"

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.ctx = win.ctx
        self._card: dict | None = None
        self._token = None
        self._comments_box: Gtk.Box | None = None
        self._comments_count: Gtk.Widget | None = None
        self._load_more: Gtk.Widget | None = None
        self._loaded_comments = 0
        self._related_box: Gtk.Widget | None = None

        self._stack = Gtk.Stack()
        self._stack.set_vexpand(True)
        self._stack.set_hexpand(True)
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        # Pinned above everything: when playing, the video spans the full
        # width of the pane and the scrollable content moves below it.
        self.player = PlayerWidget(self.win)
        self.append(self.player)

        # The back button lives in the window's top bar (see MainWindow), so
        # it stays reachable even while the player owns this pane.

        spinner = Adw.Spinner()
        spinner.set_size_request(48, 48)
        spinner.set_halign(Gtk.Align.CENTER)
        spinner.set_valign(Gtk.Align.CENTER)
        spinner.set_vexpand(True)

        self._scroller = Gtk.ScrolledWindow()
        self._scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self._content.set_halign(Gtk.Align.CENTER)
        self._content.set_margin_top(24)
        self._content.set_margin_bottom(24)
        self._content.set_margin_start(18)
        self._content.set_margin_end(18)
        self._scroller.set_child(self._content)
        # GTK4 has no max-width request: keep the column at most MAX_WIDTH
        # wide by asking for exactly min(MAX_WIDTH, viewport) as its minimum.
        # A fixed 860 floor would clip on narrow windows (no horizontal bar).
        self._scroller.connect("notify::width", self._fit_width)

        self._status = Adw.StatusPage()
        self._status.set_vexpand(True)
        self._status_button = Gtk.Button(label="Retry")
        self._status_button.add_css_class("suggested-action")
        self._status_button.set_halign(Gtk.Align.CENTER)
        self._status_button.connect("clicked", lambda *_: self.open_card(self._card))
        self._status.set_child(self._status_button)

        self._stack.add_named(self._scroller, "content")
        self._stack.add_named(spinner, "loading")
        self._stack.add_named(self._status, "status")
        self.append(self._stack)

    def _fit_width(self, *_):
        self._content.set_size_request(min(MAX_WIDTH, self._scroller.get_width()), -1)

    # -- opening -----------------------------------------------------------

    def open_card(self, card: dict):
        if not card or card.get("kind", "video") != "video":
            return

        self._card = card
        self._token = None
        self._loaded_comments = 0
        self._related_box = None
        self._clear()
        self._stack.set_visible_child_name("loading")

        self.ctx.bridge.call_async(
            "videos.details",
            on_result=self._show_video,
            on_error=self._on_header_error,
            ids=[card["id"]],
        )
        self.ctx.bridge.call_async(
            "video.comments",
            on_result=self._on_comments,
            on_error=self._on_comments_error,
            video_id=card["id"],
        )
        self._related_error = None
        self._related_empty = False
        if self.ctx.settings.get_bool("related_videos"):
            self.ctx.bridge.call_async(
                "related.videos",
                on_result=self._show_related,
                # A missing sidebar of ideas is not news, but keep the reason:
                # it tells a quiet video from a dead API.
                on_error=lambda exc: setattr(self, "_related_error", str(exc)),
                video_id=card["id"],
            )

    def _clear(self):
        while (child := self._content.get_first_child()) is not None:
            self._content.remove(child)

    # -- preferences ----------------------------------------------------------

    def apply_related_pref(self):
        """The recommended-videos switch can change while this page is open."""
        if self._related_box is not None:
            self._related_box.set_visible(
                self.ctx.settings.get_bool("related_videos")
                and self._related_box.get_first_child() is not None
            )

    def set_content_visible(self, on: bool):
        """Fullscreen hides everything but the player."""
        self._stack.set_visible(on)

    # -- header ------------------------------------------------------------

    def _show_video(self, result):
        items = (result or {}).get("items") or []
        video = items[0] if items else self._card
        if video is None:
            return

        title = Gtk.Label(label=video.get("title") or "(untitled)")
        title.add_css_class("title-3")
        title.set_wrap(True)
        title.set_xalign(0)

        meta_bits = [
            video.get("channel"),
            f"{video['views']} views" if video.get("views") else None,
            video.get("published") and f"{video['published']} ago",
            _likes(int(video.get("likes") or 0)) or None,
        ]
        meta = Gtk.Label(xalign=0)
        meta.add_css_class("caption")
        meta.add_css_class("dim-label")
        meta.set_wrap(True)
        meta.set_text("  ·  ".join(b for b in meta_bits if b))

        # FlowBox, not Box: the buttons do not fit in a row on a narrow
        # window, and a Box would clip them instead of wrapping.
        actions = Gtk.FlowBox()
        actions.add_css_class("ytv-actions")
        actions.set_selection_mode(Gtk.SelectionMode.NONE)
        actions.set_homogeneous(False)
        actions.set_column_spacing(6)
        actions.set_row_spacing(6)
        actions.set_max_children_per_line(4)
        actions.set_valign(Gtk.Align.START)
        actions.set_margin_top(6)

        copy = Gtk.Button(label="Copy Link")
        copy.connect("clicked", lambda *_: self.win.copy_text(youtube_url(video, self.ctx.settings)))
        browser = Gtk.Button(label="Open in Browser")
        browser.connect("clicked", lambda *_: self.win.open_url(youtube_url(video, self.ctx.settings)))
        download = Gtk.Button(label="Download")
        download.set_tooltip_text("Save this video to the downloads folder")
        download.connect("clicked", lambda *_: self.win.download_video(video))
        self._download_btn = download
        channel = Gtk.Button(label="Channel")
        channel.set_sensitive(bool(video.get("channel_id")))
        channel.connect("clicked", lambda *_: self.win.show_channel(video))
        for button in (copy, browser, download, channel):
            button.set_halign(Gtk.Align.START)
            actions.insert(button, -1)

        # No thumbnail and no Play button up here: the embedded player owns
        # the top of this page, and playing is what opening it already did.
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        column.set_valign(Gtk.Align.CENTER)
        column.set_hexpand(True)
        column.append(title)
        column.append(meta)
        column.append(actions)
        header.append(column)
        self._content.append(header)

        description = (video.get("description") or "").strip()
        if description:
            self._content.append(self._description(description))

        # Filled in by _show_related when the related feed lands.
        self._related_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._related_box.set_visible(False)
        self._content.append(self._related_box)

        self._content.append(Gtk.Separator())

        heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        heading.set_margin_top(6)
        comments_title = Gtk.Label(label="Comments")
        comments_title.add_css_class("title-4")
        heading.append(comments_title)
        self._comments_count = Gtk.Label(label="")
        self._comments_count.add_css_class("title-4")
        self._comments_count.add_css_class("dim-label")
        try:
            total_comments = int(video.get("comments_total") or 0)
        except (TypeError, ValueError):
            total_comments = 0
        if total_comments:
            self._comments_count.set_text(f"({total_comments:,})")
        heading.append(self._comments_count)
        self._content.append(heading)

        self._comments_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._content.append(self._comments_box)

        self._load_more = Gtk.Button(label="Load more comments")
        self._load_more.add_css_class("flat")
        self._load_more.set_halign(Gtk.Align.CENTER)
        self._load_more.connect("clicked", lambda *_: self._fetch_comments())
        self._load_more.set_visible(False)
        self._content.append(self._load_more)

        self._stack.set_visible_child_name("content")

    # -- related -----------------------------------------------------------

    def _show_related(self, result):
        if not self.ctx.settings.get_bool("related_videos"):
            return
        items = [c for c in ((result or {}).get("items") or []) if c.get("kind", "video") == "video"]
        items = items[:RELATED_LIMIT]
        box = self._related_box
        if box is None:
            return
        if not items:
            # YouTube deprecated relatedToVideoId, so an empty feed is the
            # normal answer now. Record that it resolved so the UI (and the
            # tests) can tell "nothing related" from "still loading".
            self._related_empty = True
            return

        title = Gtk.Label(label="Related videos")
        title.add_css_class("title-4")
        title.set_xalign(0)
        box.append(title)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        for card in items:
            row.append(self._related_card(card))

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        scroller.set_child(row)
        box.append(scroller)
        box.set_visible(True)

    def _related_card(self, card: dict) -> Gtk.Widget:
        button = Gtk.Button()
        button.add_css_class("flat")
        button.add_css_class("ytv-related-card")
        button.set_valign(Gtk.Align.START)
        button.connect("clicked", lambda *_: self.win.play_card(card))

        picture = Gtk.Picture()
        picture.set_size_request(RELATED_WIDTH, RELATED_HEIGHT)
        picture.set_content_fit(Gtk.ContentFit.COVER)
        picture.add_css_class("ytv-thumb")
        self.ctx.loader.load(
            card.get("thumbnail") or "",
            lambda tex, p=picture: tex is not None and p.set_paintable(tex),
        )

        title = Gtk.Label(xalign=0)
        title.set_wrap(True)
        title.set_lines(2)
        title.set_ellipsize(Pango.EllipsizeMode.END)
        title.set_max_width_chars(26)
        title.set_text(card.get("title") or "")

        meta = Gtk.Label(xalign=0)
        meta.add_css_class("caption")
        meta.add_css_class("dim-label")
        meta.set_ellipsize(Pango.EllipsizeMode.END)
        meta.set_max_width_chars(26)
        meta.set_text("  ·  ".join(
            p for p in (card.get("channel"), card.get("views") and f"{card['views']} views") if p
        ))

        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        column.append(picture)
        column.append(title)
        column.append(meta)
        button.set_child(column)
        return button

    def _description(self, text: str) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        label = Gtk.Label(xalign=0)
        label.set_wrap(True)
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

    def _on_header_error(self, exc):
        self._status.set_icon_name("network-offline-symbolic")
        self._status.set_title("Could not load the video")
        self._status.set_description(str(exc))
        self._stack.set_visible_child_name("status")

    # -- comments ----------------------------------------------------------

    def _fetch_comments(self):
        if not self._token or not self._card:
            return
        self.ctx.bridge.call_async(
            "video.comments",
            on_result=self._on_comments,
            on_error=self._on_comments_error,
            video_id=self._card["id"],
            page_token=self._token,
        )

    def _on_comments(self, result):
        if self._comments_box is None:  # header not rendered yet
            self._after_header(lambda: self._on_comments(result))
            return

        items = (result or {}).get("items") or []
        self._token = (result or {}).get("next")
        self._loaded_comments += len(items)

        for comment in items:
            self._comments_box.append(CommentRow(comment))

        if self._loaded_comments:
            if not self._comments_count.get_text():
                # No exact total from the API; show how many we have.
                self._comments_count.set_text(f"({self._loaded_comments})")
        else:
            self._comments_count.set_text("")
            note = Gtk.Label(label="No comments on this video.")
            note.add_css_class("dim-label")
            note.set_margin_top(8)
            self._comments_box.append(note)

        if self._load_more is not None:
            self._load_more.set_visible(bool(self._token))

    def _on_comments_error(self, exc):
        if self._comments_box is None:
            self._after_header(lambda: self._on_comments_error(exc))
            return
        note = Gtk.Label(xalign=0)
        note.add_css_class("dim-label")
        note.set_wrap(True)
        note.set_margin_top(8)
        note.set_text(f"Could not load comments: {exc}")
        self._comments_box.append(note)

    def _after_header(self, callback):
        """Queue a comments callback that arrived before the header rendered."""
        from gi.repository import GLib

        GLib.idle_add(lambda: (callback(), GLib.SOURCE_REMOVE)[1])
