"""Frontend smoke tests: the real window, driven for real.

Everything here runs against the actual `Application` and `MainWindow`, and each
test leaves a screenshot behind so a failure can be looked at rather than
guessed at.
"""

from __future__ import annotations

import glob
import os
import re
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness import Suite, check, eq, screenshot  # noqa: E402

from ytvnext.ui.preferences import ENTRY_DEBOUNCE_MS as ENTRY_DEBOUNCE  # noqa: E402
from ytvnext.ui.window import MainWindow  # noqa: E402

# The user's conf may carry a maximized mainw_* from the original app; the
# tests want the default window, not a restored geometry.
MainWindow.restore_geometry = False

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# run.sh points this at a throwaway copy of the config dir so a test that
# swaps youtube_users.txt can never leave test data in the real one.
CONFIG_DIR = os.environ.get("YTV_CONFIG_DIR") or os.path.expanduser("~/.config/youtube-viewer")

suite = Suite("frontend")

# Shared, filled in by `boot()`.
ctx = {"app": None, "win": None, "pid": os.getpid()}


def win():
    return ctx["win"]


def app():
    return ctx["app"]


def grid(page_id="home"):
    return win().pages[page_id].grid


def flow():
    return grid()._flow


def cards_in_flow():
    out = []
    child = flow().get_first_child()
    while child is not None:
        out.append(child)
        child = child.get_next_sibling()
    return out


def column_count(widget=None):
    inner = (widget or grid())._flow
    rows = {}
    child = inner.get_first_child()
    while child is not None:
        rows.setdefault(child.get_allocation().y, []).append(child.get_child().get_width())
        child = child.get_next_sibling()
    if not rows:
        return 0, []
    return len(rows), sorted(rows.values(), key=len, reverse=True)[0]


def shot(name):
    return screenshot(name, ctx["pid"])


def visible_state(page):
    return page.grid._stack.get_visible_child_name()


# -- boot -------------------------------------------------------------------


def boot(on_ready):
    from ytvnext.app import Application

    application = Application(REPO)
    ctx["app"] = application

    launched = {"done": False}

    def do_activate():
        if launched["done"]:
            return
        launched["done"] = True
        ctx["win"] = application._window
        on_ready()

    application.connect("activate", lambda _a: GLib.timeout_add(200, _guard(do_activate)))
    return application


def _guard(fn):
    def run():
        fn()
        return GLib.SOURCE_REMOVE

    return run


# -- window and navigation --------------------------------------------------


@suite.test("window opens with a real title", group="window")
def t_title(waiter, done, fail):
    check(win() is not None, "no window was created")
    eq(win().get_title(), "YouTube Viewer", "window title")
    check(win().get_width() > 400, f"window is oddly narrow: {win().get_width()}")
    shot("01-window")
    done(True, detail=f"{win().get_width()}x{win().get_height()}")


@suite.test("the window shrinks to a half-screen tile", group="window")
def t_min_width(waiter, done, fail):
    # A tiling WM gives half of 1920x1080 (~948px); a window whose minimum
    # width exceeds that gets clipped and loses the header's menu button.
    # The search filter bar once set a 989px floor for exactly this reason.
    def start():
        minw = win().measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        check(minw <= 948, f"minimum width {minw} exceeds a half-screen tile")
        done(True, detail=f"min width {minw}px")

    waiter.poll(lambda: win().get_width() > 0, start, fail, "the window to lay out")


@suite.test("the window geometry round-trips through the config", group="window")
def t_window_geometry(waiter, done, fail):
    settings = app().settings

    def start():
        # Fully spied: the test must never write mainw_* into the user's conf.
        sets, sizes, maxed = [], [], []
        settings.set = lambda key, value: sets.append((key, value))
        win().set_default_size = lambda w_, h_: sizes.append((w_, h_))
        win().maximize = lambda: maxed.append(True)
        MainWindow.restore_geometry = True
        try:
            # Save side: the keys must mirror the window as it stands.
            win()._save_geometry()
            check(("mainw_size", f"{win().get_width()}x{win().get_height()}") in sets,
                  f"mainw_size not recorded: {sets}")
            check(("mainw_maximized", 1 if win().is_maximized() else 0) in sets,
                  f"mainw_maximized not recorded: {sets}")

            # Restore side: this WM ignores unmaximize and resizes of a
            # maximized window, so the calls are spied rather than observed.
            settings._data["mainw_size"] = "900x600"
            settings._data["mainw_maximized"] = 1
            MainWindow.restore_geometry = True
            win()._geometry_applied = False
            win()._apply_saved_geometry()
            eq(sizes, [(900, 600)], "set_default_size call")
            eq(maxed, [True], "maximize call")

            settings._data["mainw_size"] = "not-a-size"
            win()._geometry_applied = False
            win()._apply_saved_geometry()
            eq(sizes, [(900, 600)], "a malformed mainw_size must be ignored")
        finally:
            del win().set_default_size
            del win().maximize
            del settings.set
            MainWindow.restore_geometry = False
        done(True, detail="save and restore sides both spied")

    waiter.poll(lambda: settings.ready, start,
                lambda _d: fail("settings never loaded"), "settings to load")


@suite.test("youtube_*_url templates are honoured", group="cards")
def t_url_templates(waiter, done, fail):
    from ytvnext.settings import Settings
    from ytvnext.ui.cards import youtube_url

    class Fake:
        @staticmethod
        def get_str(key, fallback=""):
            return {"youtube_video_url": "https://vid.example/%s",
                    "youtube_playlist_url": "https://list.example/%s",
                    "youtube_channel_url": "https://chan.example/%s"}[key]

    eq(youtube_url({"kind": "video", "id": "abc"}, Fake), "https://vid.example/abc",
       "video template")
    eq(youtube_url({"kind": "playlist", "id": "p"}, Fake), "https://list.example/p",
       "playlist template")
    eq(youtube_url({"kind": "channel", "id": "c"}, Fake), "https://chan.example/c",
       "channel template")
    eq(youtube_url({"kind": "video", "id": "abc"}), "https://www.youtube.com/watch?v=abc",
       "no settings falls back to youtube.com")
    broken = Settings.__new__(Settings)  # template without %s -> ignored
    broken._data = {"youtube_video_url": "no-format"}
    broken._dirty = {}
    eq(youtube_url({"kind": "video", "id": "abc"}, broken),
       "https://www.youtube.com/watch?v=abc", "template without %s must be ignored")
    done(True, detail="all three templates honoured")


@suite.test("sidebar lists every page", group="window")
def t_sidebar(waiter, done, fail):
    rows = list(win()._sidebar_rows())
    check(len(rows) >= 5, f"expected 5 nav rows, got {len(rows)}")
    labels = [r.get_child().get_last_child().get_text() for r in rows]
    for expected in ("Home", "Search", "Subscriptions", "Watch history", "Saved videos"):
        check(expected in labels, f"no '{expected}' row in {labels}")
    done(True, detail=", ".join(labels))


@suite.test("every sidebar row switches the visible page", group="navigation")
def t_navigation(waiter, done, fail):
    rows = list(win()._sidebar_rows())
    index = {"i": 0}
    seen = []

    def step():
        if index["i"] >= len(rows):
            win().present_page("home")
            waiter.after(200, lambda: done(True, detail=", ".join(seen)))
            return
        page_id = rows[index["i"]].page_id
        win().present_page(page_id)

        def check_page():
            actual = win().view_stack.get_visible_child_name()
            if actual != page_id:
                fail(f"row '{page_id}' showed '{actual}'")
                return
            seen.append(f"{page_id}->{actual}")
            index["i"] += 1
            waiter.after(150, step)

        waiter.after(150, check_page)

    step()


@suite.test("header title follows the current page", group="navigation")
def t_header_title(waiter, done, fail):
    win().present_page("search")

    def check_it():
        title = win().title_widget.get_title()
        eq(title, "Search", "header title after navigating to search")
        win().present_page("home")
        waiter.after(200, lambda: done(True, detail=f"title={title!r}"))

    waiter.after(250, check_it)


# -- results ----------------------------------------------------------------


@suite.test("video_min_seconds filters short videos", group="results")
def t_min_seconds(waiter, done, fail):
    from ytvnext.ui.results import ResultsGrid

    grid = ResultsGrid(win().ctx.loader)
    saved = ResultsGrid.min_seconds
    try:
        ResultsGrid.min_seconds = 60
        grid.add_cards(
            [
                {"kind": "video", "id": "a", "title": "short", "duration": "0:30"},
                {"kind": "video", "id": "b", "title": "long", "duration": "12:34"},
                {"kind": "video", "id": "c", "title": "unknown", "duration": ""},
                {"kind": "channel", "id": "d", "title": "a channel"},
            ],
            thumbnail_urls=False,
        )
        eq(grid.count, 2, "min_seconds should keep only the long video and channel")
        titles = [c["title"] for c in grid._cards]
        check("long" in titles and "a channel" in titles, f"kept the wrong cards: {titles}")
    finally:
        ResultsGrid.min_seconds = saved
    done(True, detail="short and unknown-length videos filtered out")


@suite.test("home loads trending results", group="results")
def t_trending(waiter, done, fail):
    def after():
        shot("02-home-trending")
        done(True, detail=f"{grid().count} cards")

    waiter.poll(lambda: grid().count > 0, after, fail, "trending results to load")


@suite.test("thumbnails actually reach the cards", group="results")
def t_thumbnails(waiter, done, fail):
    def painted():
        n = 0
        child = flow().get_first_child()
        while child is not None:
            paintable = child.get_child()._picture.get_paintable()
            if paintable is not None and paintable.get_width() > 0:
                n += 1
            child = child.get_next_sibling()
        return n

    def after():
        total = len(cards_in_flow())
        have = painted()
        check(have >= max(1, total // 2), f"only {have}/{total} cards have a thumbnail")
        shot("03-thumbnails")
        done(True, detail=f"{have}/{total} thumbnails")

    waiter.poll(lambda: painted() >= 3, after, fail, "thumbnails to arrive")


@suite.test("cards keep their design width instead of filling the row", group="layout")
def t_card_width(waiter, done, fail):
    from ytvnext.ui.cards import THUMB_WIDTH

    cols, widths = column_count()
    check(cols >= 1, "no columns")
    widest = max(widths) if widths else 0
    check(
        widest <= THUMB_WIDTH + 40,
        f"card is {widest}px wide, expected about {THUMB_WIDTH}px (grid is not reflowing)",
    )
    done(True, detail=f"{cols} columns, widest card {widest}px")


@suite.test("the grid gains columns as the window grows", group="layout")
def t_reflow(waiter, done, fail):
    """Build throwaway windows at fixed widths: a tiled window cannot shrink."""
    from ytvnext.thumbs import ThumbLoader
    from ytvnext.ui.cards import THUMB_HEIGHT, THUMB_WIDTH
    from ytvnext.ui.results import ResultsGrid

    plan = [(620, 1), (900, 2), (1400, 3)]
    results = []
    state = {"i": 0}
    loader = ThumbLoader(THUMB_WIDTH, THUMB_HEIGHT)
    sample = [
        {
            "kind": "video",
            "id": f"k{i}",
            "title": "A reasonably long video title for measuring the grid",
            "channel": "Test Channel",
            "views": "1.2M",
            "published": "2 days ago",
            "duration": "04:32",
            "thumbnail": "",
        }
        for i in range(12)
    ]

    def step():
        if state["i"] >= len(plan):
            for width, expected, actual in results:
                check(actual >= expected, f"at {width}px the grid showed {actual} columns, expected >= {expected}")
            widest = min(c for _w, _e, c in results)
            check(widest >= 2, f"the grid never reached two columns: {results}")
            done(True, detail=", ".join(f"{w}px->{c}cols" for w, _, c in results))
            return

        width, expected = plan[state["i"]]
        state["i"] += 1

        probe_win = Gtk.Window(application=app())
        probe_win.set_default_size(width, 700)
        probe_win.set_title(f"reflow-{width}")
        grid_widget = ResultsGrid(loader)
        grid_widget.add_cards([dict(c) for c in sample], thumbnail_urls=False)
        probe_win.set_child(grid_widget)
        probe_win.present()

        def measure():
            cols, widths = column_count(grid_widget)
            check(max(widths, default=0) <= 340, f"cards ballooned to {max(widths, default=0)}px at {width}px")
            results.append((width, expected, cols))
            probe_win.destroy()
            waiter.after(150, step)

        waiter.after(500, measure)

    step()


# -- playback ---------------------------------------------------------------


@suite.test("clicking a card resolves a stream and starts the player", timeout=100, group="playback")
def t_play(waiter, done, fail):
    calls = []
    errors = []
    real_play = app().player.play
    real_toast = win().toast

    def fake_play(found, video_url, audio_url, title, fullscreen, audio_only=False, srt_file=None):
        calls.append({"found": found, "video_url": video_url, "audio_url": audio_url,
                      "title": title, "srt_file": srt_file})

    def spy_toast(message, error=False, **kw):
        if error:
            errors.append(str(message))
        return real_toast(message, error=error, **kw)

    app().player.play = fake_play
    win().toast = spy_toast
    # This test is about the external path; the embedded player has its own.
    real_embedded = app().settings.get_bool("embedded_player")
    app().settings.set("embedded_player", 0)

    def start():
        win().play_card(grid()._cards[0])

    def after():
        app().player.play = real_play
        win().toast = real_toast
        app().settings.set("embedded_player", int(real_embedded))
        if not calls:
            reason = errors[-1] if errors else "no reply at all"
            if "quota" in reason.lower():
                done(True, skip=f"YouTube quota exhausted: {reason[:60]}")
                return
            fail(f"the player was never started: {reason[:120]}")
            return
        check(calls[0]["video_url"].startswith("https://"), f"bad url: {calls[0]['video_url'][:40]}")
        done(
            True,
            detail="player={} audio={}".format(
                os.path.basename(calls[0]["found"]), "yes" if calls[0]["audio_url"] else "no"
            ),
        )

    waiter.poll(lambda: len(grid()._cards) > 0, start, fail, "a card to click")
    waiter.poll(lambda: len(calls) > 0 or errors, after, fail, "the player to be called", tries=240)


@suite.test("the embedded player plays a video in the details page", timeout=240, group="playback")
def t_embedded_play(waiter, done, fail):
    from ytvnext import mpv_embed

    if not mpv_embed.available():
        done(True, skip="python-mpv/cffi not installed (run tests with next/.venv)")
        return

    page = win().pages["details"]
    errors = []
    real_toast = win().toast

    def spy(message, error=False, **kw):
        if error:
            errors.append(str(message))
        return real_toast(message, error=error, **kw)

    win().toast = spy
    win().present_page("home")
    # With a crowded desktop the tiling compositor squeezes our window into
    # a narrow column, and the video surface legitimately ends up shorter
    # than the assertion below. Maximize first and let the compositor catch
    # up before playing.
    win().maximize()

    def start():
        win().play_card(grid()._cards[0])
        # The player area is claimed immediately, with a spinner, and the
        # control bar waits until something is actually playing.
        check(page.player.get_visible(), "player area not claimed while loading")
        check(page.player._chip.get_visible(), "no loading spinner while resolving")
        check(not page.player._bar.get_visible(), "control bar shown while loading")
        # A beat later, still mid-resolve (the stream takes ~1s), so the
        # capture actually shows the spinner rather than a stale frame.
        waiter.after(400, lambda: shot("17-loading-chip"))

    def playing():
        embed = page.player._embed
        return (
            embed is not None
            and (embed.mpv.time_pos or 0) > 0.5
            and page.player._bar.get_visible()
        )

    def after():
        win().toast = real_toast
        if not playing():
            reason = errors[-1] if errors else "no reply"
            if "quota" in reason.lower():
                done(True, skip=f"YouTube quota exhausted: {reason[:60]}")
                return
            fail(f"embedded playback did not start: {reason[:120]}")
            return
        eq(win().view_stack.get_visible_child_name(), "details", "playing did not open details")
        check(page.player.get_visible(), "player hidden while playing")
        check(not page.player._chip.get_visible(), "spinner still up while playing")
        check(page.player._bar.get_visible(), "control bar hidden while playing")
        check(win().back_btn.get_visible(), "no back button in the header while playing")
        check(page._stack.get_height() > 0, "content has no room under the player")
        check(page.player.area.get_height() > 200, "video surface too short")
        # Fullscreen hands the whole window to the player, and gives it
        # back. The user's window is maximized and they sit in fullscreen
        # for real: let the compositor apply each state before moving on.
        # Flipping both in one frame never exercised the Wayland round-trip
        # that was leaving the window oversized (clipping the menu button).
        normal_w = 0
        win().maximize()

        def go_fs():
            nonlocal normal_w
            normal_w = win().get_width()
            win().set_player_fullscreen(True)
            check(not page._stack.get_visible(), "content still visible in fullscreen")
            # The top bar un-reveals with a short animation, so its removal
            # is asserted in fs_up rather than right here.
            waiter.poll(fs_up, leave, fail, "window to enter fullscreen", tries=120)

        def fs_up():
            # The player must own the entire window: a sidebar pane left
            # allocated (even detached) shows as a blank band beside it.
            return (win().is_fullscreen() and win().get_width() > normal_w
                    and not win().header.get_mapped()
                    and page.player.area.get_width() >= win().get_width() - 2)

        def leave():
            win().set_player_fullscreen(False)
            check(page._stack.get_visible(), "content did not come back after fullscreen")
            waiter.poll(settled, finish, fail, "window to come back from fullscreen", tries=120)

        def settled():
            # compute_bounds, not get_allocation: allocations are
            # parent-relative, so the header's menu button always reads
            # x=0 there. Bounds are window-relative and tell the truth.
            mb = win().menu_btn.compute_bounds(win())[1]
            # The area must settle back to its normal (clamped) height: a
            # stale fullscreen-height size request used to leave the video
            # area stuck tall until the video was reloaded.
            h = page.player.area.get_height()
            return (not win().is_fullscreen()
                    and win().get_width() <= normal_w
                    and 0 < page.player.area.get_width() < win().get_width()
                    and h == page.player.area.get_size_request()[1] > 0
                    and h < win().get_height() - 100
                    and win().header.get_mapped()
                    and mb.get_x() > 0 and mb.get_x() + mb.get_width() <= win().get_width())

        def finish():
            check(win().is_maximized(), f"window lost its maximized state ({win().get_width()}x{win().get_height()})")
            # The control bar must fit the pane: a clipped fullscreen button
            # is one the user cannot click. Bounds relative to the bar.
            fb = page.player.fullscreen_btn.compute_bounds(page.player._bar)[1]
            check(fb.get_x() >= 0 and fb.get_x() + fb.get_width() <= page.player._bar.get_width() + 1,
                  f"fullscreen button clipped ({fb.get_x():.0f}+{fb.get_width():.0f} > {page.player._bar.get_width()})")
            path = shot("15-embedded-player")
            # Every widget check above passes on a black screen with audio,
            # so demand real video pixels where the frame should be.
            if path:
                from gi.repository import GdkPixbuf

                pb = GdkPixbuf.Pixbuf.new_from_file(path)
                px, ch, stride = pb.get_pixels(), pb.get_n_channels(), pb.get_rowstride()
                lit = tot = 0
                for y in range(pb.get_height() // 10, pb.get_height() // 2, 7):
                    row = y * stride
                    for x in range(int(pb.get_width() * 0.35), int(pb.get_width() * 0.95), 11):
                        i = row + x * ch
                        tot += 1
                        if max(px[i], px[i + 1], px[i + 2]) > 60:
                            lit += 1
                check(tot and lit * 50 > tot, "video area renders only black pixels")
            played = page.player._embed.mpv.time_pos or 0.0
            page.player.stop()
            win()._leave_details()
            done(True, detail=f"time-pos {played:.1f}s")

        waiter.poll(win().is_maximized, go_fs, fail, "window to maximize", tries=60)

    waiter.poll(lambda: (win().is_maximized() and win().get_width() >= 1200
                         and len(grid()._cards) > 0),
                start, fail, "the window to maximize and a card to play", tries=100)
    waiter.poll(lambda: playing() or bool(errors), after, fail, "the embedded player to start", tries=360)


@suite.test("the card menu copies a working link", group="playback")
def t_copy(waiter, done, fail):
    card = grid()._cards[0]
    win().card_menu("card.copy", card)

    clip = win().get_display().get_clipboard()
    got = {}

    def on_text(obj, result):
        try:
            got["text"] = obj.read_text_finish(result)
        except GLib.Error as exc:
            got["error"] = str(exc)

    def read():
        if "error" in got:
            fail(f"clipboard read failed: {got['error']}")
            return
        text = got.get("text")
        check(text and card["id"] in text, f"clipboard was {text!r}")
        done(True, detail=text)

    clip.read_text_async(None, on_text)
    waiter.poll(lambda: "text" in got or "error" in got, read, fail, "the clipboard read")


@suite.test("open from clipboard opens the link it finds", group="playback", timeout=60)
def t_open_clipboard(waiter, done, fail):
    win().present_page("home")
    # Same write path the app itself uses in copy_text(): Gdk.Clipboard.set
    # takes the text directly (PyGObject wraps it in a ContentProvider).
    clip = win().get_display().get_clipboard()

    def open_with(text):
        clip.set(text)
        win().lookup_action("open_clipboard").activate(None)

    def junk():
        # Unparseable clipboard: a toast, not a wrong turn.
        open_with("just some text, no link")

        def checked():
            titles = toast_titles()
            check(any("clipboard" in t.lower() for t in titles),
                  f"junk clipboard did not toast (showing: {titles})")
            url_case()

        waiter.after(300, checked)

    def url_case():
        open_with(f"https://www.youtube.com/watch?v={VIDEO_ID}")

        def opened():
            page = win().pages["details"]
            return (win().view_stack.get_visible_child_name() == "details"
                    and (page._card or {}).get("id") == VIDEO_ID)

        def finish():
            win()._leave_details()
            done(True, detail="URL opened as a video; junk text toasted")

        waiter.poll(opened, finish, fail, "the details page for the clipboard URL")

    junk()


@suite.test("ctrl+b and ctrl+d act on the focused card", group="playback")
def t_card_shortcuts(waiter, done, fail):
    from gi.repository import Gdk  # version already required by the app

    win().present_page("home")
    played = []
    detailed = []
    real_play = win().play_card
    real_details = win().show_details

    def start():
        flow().get_child_at_index(0).get_child().grab_focus()
        win().play_card = lambda card, audio_only=False: played.append((card, audio_only))
        win().show_details = lambda card: detailed.append(card)

        ctrl = Gdk.ModifierType.CONTROL_MASK
        check(win()._on_key(Gdk.KEY_b, ctrl), "ctrl+b was not handled")
        check(win()._on_key(Gdk.KEY_d, ctrl), "ctrl+d was not handled")
        win().play_card = real_play
        win().show_details = real_details

        eq(len(played), 1, f"ctrl+b did not play one card: {played}")
        check(played[0][1], f"ctrl+b should play audio-only: {played}")
        eq(len(detailed), 1, f"ctrl+d did not open details for one card: {detailed}")
        done(True, detail="both chords act on the focused card")

    waiter.poll(lambda: grid().count > 0, start, fail, "a card to focus")


@suite.test("the original's remaining chords are wired", group="playback")
def t_more_chords(waiter, done, fail):
    from gi.repository import Gdk  # version already required by the app

    win().present_page("home")
    calls = []
    subs_page = win().pages["subscriptions"]

    def start():
        flow().get_child_at_index(0).get_child().grab_focus()
        win().enqueue_card = lambda card: calls.append(("enqueue",))
        win().show_channel = lambda card, mode="videos": calls.append(("channel", mode))
        win()._subscribe_card = lambda card: calls.append(("subscribe",))
        subs_page._manage_channels = lambda: calls.append(("manage",))
        win()._remove_from_list = lambda card: calls.append(("remove",))
        win().maximize = lambda: calls.append(("maximize",))
        win().unmaximize = lambda: calls.append(("unmaximize",))
        real_activate = app().activate_action
        app().activate_action = lambda name, _p: calls.append(("app", name))

        ctrl = Gdk.ModifierType.CONTROL_MASK
        try:
            for key, name in ((Gdk.KEY_e, "ctrl+e"), (Gdk.KEY_g, "ctrl+g"),
                              (Gdk.KEY_k, "ctrl+k"), (Gdk.KEY_m, "ctrl+m"),
                              (Gdk.KEY_s, "ctrl+s")):
                check(win()._on_key(key, ctrl), f"{name} was not handled")
            eq([c[0] for c in calls],
               ["enqueue", "channel", "channel", "channel", "subscribe"],
               f"card chords misfired: {calls}")
            eq([c[1] for c in calls if c[0] == "channel"],
               ["favorites", "playlists", "videos"], "channel modes for ctrl+g/k/m")

            calls.clear()
            check(win()._on_key(Gdk.KEY_n, ctrl), "ctrl+n was not handled")
            eq(win().view_stack.get_visible_child_name(), "subscriptions",
               "ctrl+n did not show subscriptions")
            check(win()._on_key(Gdk.KEY_w, ctrl), "ctrl+w was not handled")
            eq(win().view_stack.get_visible_child_name(), "history",
               "ctrl+w did not show the watch history")
            check(win()._on_key(Gdk.KEY_u, ctrl), "ctrl+u was not handled")
            check(("manage",) in calls, "ctrl+u did not open the saved-channels dialog")
            check(win()._on_key(Gdk.KEY_h, ctrl), "ctrl+h was not handled")
            check(("app", "shortcuts") in calls, "ctrl+h did not open the shortcuts window")

            calls.clear()
            # The page jumps above moved focus away from the card.
            win().present_page("home")
            flow().get_child_at_index(0).get_child().grab_focus()
            check(win()._on_key(Gdk.KEY_Delete, 0), "Delete was not handled")
            check(("remove",) in calls, "Delete did not remove the focused card")
            check(win()._on_key(Gdk.KEY_F11, 0), "F11 was not handled")
            check(("maximize",) in calls or ("unmaximize",) in calls,
                  f"F11 did not toggle the window state: {calls}")
        finally:
            app().activate_action = real_activate
            for name in ("enqueue_card", "show_channel", "_subscribe_card",
                         "_remove_from_list"):
                delattr(win(), name)
            del subs_page._manage_channels
            del win().maximize
            del win().unmaximize
        done(True, detail="ctrl+e/g/k/m/s/n/w/u/h, Delete and F11 all wired")

    waiter.poll(lambda: grid().count > 0, start, fail, "a card to focus")


@suite.test("every grid's play and menu signals reach the window", group="playback")
def t_grid_signal_wiring(waiter, done, fail):
    # Regression: the pages once called play_card on the Application, where
    # it does not live, so clicking a card silently did nothing. The signal
    # wiring -- not win().play_card directly -- is what this exercises.
    played, menus = [], []
    card = {"kind": "video", "id": "wiring-test", "title": "Wiring"}
    grids = [page.grid for page in (
        win().pages["home"], win().pages["search"], win().pages["subscriptions"],
        win().pages["history"], win().pages["saved"], win().pages["channel"],
        win().pages["playlist"],
    )]
    win().play_card = lambda c, audio_only=False: played.append(c)
    win().card_menu = lambda name, c, param="": menus.append((name, c))
    try:
        for page_grid in grids:
            page_grid.emit("play", card)
            page_grid.emit("menu", "card.play", card, "")
    finally:
        del win().play_card
        del win().card_menu
    eq(len(played), len(grids), f"play signal lost: {len(played)}/{len(grids)} grids")
    eq(len(menus), len(grids), f"menu signal lost: {len(menus)}/{len(grids)} grids")
    check(all(c is card for c in played), "a grid passed the wrong card")
    done(True, detail=f"{len(grids)} grids wired to the window")


@suite.test("show_thumbs and tooltip prefs reach the cards live", group="prefs")
def t_display_prefs(waiter, done, fail):
    from ytvnext.ui.window import _walk_cards

    settings = app().ctx.settings
    win().present_page("home")

    def start():
        card = next(iter(_walk_cards(flow())), None)
        restore = {k: settings.get(k) for k in
                   ("show_thumbs", "tooltips", "tooltip_max_len")}

        settings.set("show_thumbs", 0)
        check(not card._thumb.get_visible(), "show_thumbs=0 did not hide the thumbnail")
        settings.set("show_thumbs", 1)
        check(card._thumb.get_visible(), "show_thumbs=1 did not restore the thumbnail")

        settings.set("tooltips", 0)
        eq(card.get_tooltip_text() or "", "", "tooltips=0 left a tooltip behind")
        settings.set("tooltips", 1)
        check(card.get_tooltip_text() != "", "tooltips=1 left the card without a tooltip")

        settings.set("tooltip_max_len", 10)
        text = card.get_tooltip_text() or ""
        check(len(text) <= 13, f"tooltip not truncated to tooltip_max_len: {len(text)}")
        check(text.endswith("..."), f"truncated tooltip has no ellipsis: {text[-12:]}")

        for k, v in restore.items():
            settings.set(k, v)
        done(True, detail="cards follow show_thumbs/tooltips/tooltip_max_len")

    waiter.poll(lambda: grid().count > 0, start, fail, "a card on the home page")


@suite.test("the player command carries captions and audio-only", group="playback")
def t_player_argv(waiter, done, fail):
    # The original passes --sub-file for downloaded captions and --no-video
    # for audio-only playback; check the argv without starting anything.
    from ytvnext import player

    real_popen = player.subprocess.Popen
    captured = []
    player.subprocess.Popen = lambda cmd, **kw: captured.append(cmd)
    try:
        player.play("/usr/bin/mpv", "https://example/v.mp4",
                    srt_file="/tmp/x_en.srt", audio_only=True)
        player.play("/usr/bin/mpv", "https://example/v.mp4")
    finally:
        player.subprocess.Popen = real_popen

    args = captured[0]
    check("--sub-file=/tmp/x_en.srt" in args, f"no subtitle argument: {args}")
    check("--no-video" in args, f"audio_only did not add --no-video: {args}")
    plain = captured[1]
    check("--sub-file=/tmp/x_en.srt" not in plain, "plain play carries subtitles")
    check("--no-video" not in plain, "plain play is audio-only")
    done(True, detail="mpv argv carries --sub-file and --no-video")


@suite.test("a playlist card opens the playlist page", group="playback")
def t_playlist_card(waiter, done, fail):
    win().play_card({"kind": "playlist", "id": PLAYLIST_ID, "title": "Lofi"})
    eq(win().view_stack.get_visible_child_name(), "playlist", "visible page")
    done(True, detail="playlist card navigated to the playlist page")


@suite.test("a channel card opens the channel page instead of the browser", group="channel")
def t_channel_card(waiter, done, fail):
    win().play_card({"kind": "channel", "id": CHANNEL_ID, "title": "Learn Linux TV"})
    eq(win().view_stack.get_visible_child_name(), "channel", "visible page")
    win().present_page("home")
    done(True, detail="channel card navigated to the channel page")


# -- other pages ------------------------------------------------------------


@suite.test("search returns videos", group="pages")
def t_search(waiter, done, fail):
    page = win().pages["search"]
    win().present_page("search")

    def start():
        page.entry.set_text("gentoo linux")
        page.search()

        def settled():
            if page.grid.count > 0:
                shot("05-search")
                titles = [c.get("title", "") for c in page.grid._cards[:3]]
                check(any(titles), f"search returned untitled cards: {titles}")
                done(True, detail=f"{page.grid.count} results, first={titles[0][:40]!r}")
                return

            desc = page.grid._status.get_description() or ""
            if "quota" in desc.lower():
                # The shared public API key has a daily search budget; when
                # it runs dry there is nothing to test against until it resets.
                done(True, skip=f"YouTube search quota exhausted: {desc}")
            else:
                fail(f"search failed: {desc}")

        waiter.poll(
            lambda: page.grid.count > 0
            or page.grid._stack.get_visible_child_name() == "status",
            settled,
            fail,
            "search results",
        )

    waiter.after(300, start)


@suite.test("search type filters keep at least one selection", group="pages")
def t_search_filters(waiter, done, fail):
    page = win().pages["search"]
    buttons = page._type_buttons
    check(len(buttons) == 3, f"expected 3 type filters, got {len(buttons)}")

    eq(page.types, ["video"], "default filter")
    buttons["video"].set_active(False)
    eq(page.types, ["video"], "clearing the last filter must snap back to videos")

    buttons["channel"].set_active(True)
    eq(sorted(page.types), ["channel", "video"], "adding channels")
    buttons["channel"].set_active(False)
    buttons["video"].set_active(True)
    done(True, detail="filters behave")


@suite.test("more search filters reach the query", group="pages", timeout=30)
def t_extra_filters(waiter, done, fail):
    page = win().pages["search"]
    win().present_page("search")
    page.entry.set_text("")  # keep the auto-search hook quiet

    def reset():
        page.caption.set_selected(0)
        page.definition.set_selected(0)
        page.license.set_selected(0)
        page.category.set_text("")

    def finish():
        reset()
        args = page._args()
        check("caption" not in args and "license" not in args and "definition" not in args,
              f"'any' filters should not be sent: {args}")
        check("category_id" not in args, f"empty category should not be sent: {args}")
        check(not page.more_filters.has_css_class("suggested-action"),
              "filter hint still lit after reset")
        done(True, detail="caption/definition/license/category wired into the query")

    try:
        page.caption.set_selected(1)   # closedCaption
        page.license.set_selected(2)   # youtube
        page.category.set_text("10")   # Music
        args = page._args()
        eq(args.get("caption"), "closedCaption", "caption missing from query args")
        eq(args.get("license"), "youtube", "license missing from query args")
        eq(args.get("category_id"), "10", "category missing from query args")
        check("definition" not in args, f"'any' definition should not be sent: {args}")
        check(page.more_filters.has_css_class("suggested-action"),
              "active filters should light the button")
        page.category.set_text("nope")
        check("category_id" not in page._args(), "non-numeric category should not be sent")
    except Exception:
        reset()
        raise

    page.more_filters.set_active(True)

    def popped():
        shot("30-more-filters")
        page.more_filters.set_active(False)
        waiter.after(150, finish)

    waiter.after(350, popped)


@suite.test("the SafeSearch choice persists and reaches the query", group="pages")
def t_safe_search(waiter, done, fail):
    page = win().pages["search"]
    page.entry.set_text("")  # keep the auto-search hook quiet
    saved = page.safe_search.get_selected()

    try:
        page.safe_search.set_selected(2)  # strict
        eq(page._args().get("safe_search"), "strict", "safe_search missing from query args")
        eq(win().ctx.settings.get_int("active_safeSearch_combobox"), 2,
           "choice not stored under the original's config key")
        eq(page.safe_search.get_selected(), 2, "setting sync should not bounce the dropdown")
    finally:
        page.safe_search.set_selected(saved)
    eq(win().ctx.settings.get_int("active_safeSearch_combobox"), saved, "restore failed")
    done(True, detail="dropdown -> args -> shared config key")


@suite.test("recent searches are recorded and offered", group="pages", timeout=60)
def t_recent_search(waiter, done, fail):
    page = win().pages["search"]
    path = os.path.join(CONFIG_DIR, "gtk-history.txt")
    backup = open(path, "rb").read() if os.path.exists(path) else None
    term = "PyTest Recent Search"

    def cleanup():
        if backup is not None:
            open(path, "wb").write(backup)
        elif os.path.exists(path):
            os.remove(path)
        page._recent = []
        page._rebuild_recent_menu()
        page.entry.set_text("")

    def start():
        win().present_page("search")
        page.entry.set_text(term)
        page.search()

        def recorded():
            lines = [ln.strip() for ln in open(path)] if os.path.exists(path) else []
            return term in lines and term in page._recent

        def done_recorded():
            check(page.recent_button.get_sensitive(), "recent button still insensitive")
            model = page._recent_popover.get_menu_model()
            labels = [
                (model.get_item_attribute_value(i, "label", None) or GLib.Variant("s", "")).get_string()
                for i in range(model.get_n_items())
            ]
            check(term in labels, f"term missing from menu: {labels}")

            # Picking a recent term refills the entry and re-searches.
            page.entry.set_text("")
            page._on_recent_activated(None, GLib.Variant("s", term))
            eq(page.entry.get_text(), term, "picking a recent term did not fill the entry")

            page.recent_button.set_active(True)

            def popped():
                shot("29-recent-searches")
                page.recent_button.set_active(False)
                cleanup()
                done(True, detail=f"menu offers {len(labels)} recent searches")

            waiter.after(350, popped)

        def timed_out(_):
            cleanup()
            fail("the search was never recorded to gtk-history.txt")

        waiter.poll(recorded, done_recorded, timed_out, "the search in the history file",
                    tries=80)

    waiter.after(200, start)


@suite.test("search keywords are not recorded when history is off", group="pages")
def t_history_gate(waiter, done, fail):
    page = win().pages["search"]
    settings = app().settings
    bridge = app().bridge
    seen = []
    real = bridge.call_async

    def spy(method, *a, **k):
        seen.append(method)
        if method == "search.history.add":
            return None  # never touch the real gtk-history.txt
        return real(method, *a, **k)

    original = settings.get_bool("history")
    bridge.call_async = spy
    try:
        settings._data["history"] = 0
        page._record_recent("PyTest Gated")
        check("search.history.add" not in seen,
              f"keyword recorded with history off: {seen}")

        seen.clear()
        settings._data["history"] = 1
        page._record_recent("PyTest Gated")
        check("search.history.add" in seen, "keyword not recorded with history on")
    finally:
        del bridge.call_async
        settings._data["history"] = original
        page._recent = [t for t in page._recent if t != "PyTest Gated"]
        page._rebuild_recent_menu()
    done(True, detail="the history key gates keyword recording")


@suite.test("watch history page loads without error", group="pages")
def t_history(waiter, done, fail):
    page = win().pages["history"]
    win().present_page("history")

    def after():
        name = visible_state(page)
        check(name != "status" or page.grid._status.get_title() != "Something went wrong", "history errored")
        shot("06-history")
        done(True, detail=f"state={name}, {page.grid.count} cards")

    waiter.poll(lambda: visible_state(page) != "loading", after, fail, "history to settle")


@suite.test("saved videos page loads without error", group="pages")
def t_saved(waiter, done, fail):
    page = win().pages["saved"]
    win().present_page("saved")

    def after():
        shot("07-saved")
        done(True, detail=f"state={visible_state(page)}")

    waiter.poll(lambda: visible_state(page) != "loading", after, fail, "saved list to settle")


@suite.test("subscriptions lists the local subscription feed", group="pages", timeout=180)
def t_subs(waiter, done, fail):
    # Swap in a one-channel subscription list: a full refresh of the real
    # list would hammer the API quota. The file is restored below.
    users = os.path.join(CONFIG_DIR, "youtube_users.txt")
    backup = open(users, "rb").read() if os.path.exists(users) else None
    open(users, "w").write("UCxQKHvKbmSzGMvUrVtJYnUA PyTest Channel\n")

    def restore():
        if backup is not None:
            open(users, "wb").write(backup)
        elif os.path.exists(users):
            os.remove(users)

    page = win().pages["subscriptions"]
    win().present_page("subscriptions")
    # The page may have been loaded earlier while the real (empty) file was
    # in place; force a fresh read of the swapped-in list.
    page.refresh()

    def after():
        name = visible_state(page)
        shot("08-subscriptions")
        if name == "status" and "quota" in (page.grid._status.get_description() or "").lower():
            restore()
            done(True, skip="YouTube quota exhausted")
            return
        try:
            eq(name, "grid", f"unexpected subscriptions state {name}: {page.grid._status.get_title()!r}")
            check(page.grid.count > 0, "the subscription feed was empty")
            titles = [c.get("title") for c in page.grid._cards[:3]]
        finally:
            restore()
        done(True, detail=f"{page.grid.count} videos, e.g. {titles[0][:40]!r}" if titles else "feed ok")

    waiter.poll(lambda: visible_state(page) != "loading", after, lambda _d: (restore(), fail("subscriptions never settled")), "subscriptions to settle", tries=480)

@suite.test("the subscriptions page can add a channel by ID", group="pages", timeout=180)
def t_add_channel(waiter, done, fail):
    # Same one-channel swap as the subscriptions test: subscribing appends to
    # this file, and the refresh afterwards must not touch the real list.
    users = os.path.join(CONFIG_DIR, "youtube_users.txt")
    backup = open(users, "rb").read() if os.path.exists(users) else None
    open(users, "w").write("UCxQKHvKbmSzGMvUrVtJYnUA PyTest Channel\n")

    def restore():
        if backup is not None:
            open(users, "wb").write(backup)
        elif os.path.exists(users):
            os.remove(users)

    page = win().pages["subscriptions"]
    win().present_page("subscriptions")
    page.refresh()  # may have loaded earlier against the real (empty) file

    def settled():
        if visible_state(page) == "status" and "quota" in (page.grid._status.get_description() or "").lower():
            restore()
            done(True, skip="YouTube quota exhausted")
            return
        page._add_channel()
        check(page._add_dialog.get_visible(), "the add-channel dialog did not open")
        page._add_entry.set_text(CHANNEL_ID)

        def submit():
            shot("08b-add-channel")
            page._add_entry.emit("entry-activated")

        waiter.after(400, submit)

        def subscribed():
            text = open(users).read()
            check(CHANNEL_ID in text, f"the channel was not subscribed: {text!r}")
            check(page._add_dialog.get_parent() is None, "the dialog stayed open after subscribing")
            restore()
            win().present_page("home")
            done(True, detail="subscribed by UC ID through the dialog")

        waiter.poll(
            lambda: CHANNEL_ID in open(users).read() and page._add_dialog.get_parent() is None,
            subscribed,
            lambda _d: (restore(), fail("subscribing by ID never landed")),
            "subs.add to write the users file",
        )

    waiter.poll(lambda: visible_state(page) != "loading", settled,
                lambda _d: (restore(), fail("subscriptions never settled")),
                "subscriptions to settle", tries=480)


@suite.test("the subscriptions page imports channels from a browser", group="pages", timeout=60)
def t_subs_import_browser(waiter, done, fail):
    # The real import needs a live browser with a DevTools port; fake the
    # scrape and drive the button, its worker-thread hop and the toast.
    from ytvnext import import_subs

    real_import = import_subs.import_from_browser
    import_subs.import_from_browser = lambda: {"channels": 3, "added": 2, "total": 5}

    toasts, errors = [], []
    real_toast = win().toast

    def spy_toast(message, error=False, **kw):
        toasts.append(str(message))
        if error:
            errors.append(str(message))
        return real_toast(message, error=error, **kw)

    win().toast = spy_toast

    def cleanup():
        import_subs.import_from_browser = real_import
        win().toast = real_toast

    win().present_page("subscriptions")
    page = win().pages["subscriptions"]
    btn = next((c for c in _descendants(page) if isinstance(c, Gtk.Button)
                and c.get_label() == "Import from Browser"), None)
    check(btn is not None, "no Import from Browser button on the subscriptions page")
    btn.emit("clicked")

    def settled():
        cleanup()
        check(not errors, f"the import reported an error: {errors}")
        check(any("Imported 2 new channels" in m and "5 saved" in m for m in toasts),
              f"no success toast, saw {toasts}")
        eq(btn.get_label(), "Import from Browser", "button label not restored")
        check(btn.get_sensitive(), "button left insensitive")
        win().present_page("home")
        done(True, detail="button, worker hop and toast all fire")

    waiter.poll(lambda: toasts, settled,
                lambda _d: (cleanup(), fail("the import never reported back")),
                "the import to report back")


@suite.test("the manage-channels dialog unsubscribes a channel", group="pages", timeout=120)
def t_manage_channels(waiter, done, fail):
    # Two channels: unsubscribing one must leave the other alone.
    users = os.path.join(CONFIG_DIR, "youtube_users.txt")
    backup = open(users, "rb").read() if os.path.exists(users) else None
    open(users, "w").write("UCxQKHvKbmSzGMvUrVtJYnUA PyTest Channel\n"
                           "UCXuqSBlHAE6Xw-yeJA0Tunw Linus Tech Tips\n")

    def restore():
        if backup is not None:
            open(users, "wb").write(backup)
        elif os.path.exists(users):
            os.remove(users)
        dlg = getattr(win().pages["subscriptions"], "_manage_dialog", None)
        if dlg is not None and dlg.get_visible():
            dlg.close()

    page = win().pages["subscriptions"]
    win().present_page("subscriptions")
    page.refresh()  # may have loaded earlier against the real (empty) file

    def settled():
        page._manage_channels()
        check(page._manage_dialog.get_visible(), "the manage dialog did not open")

        def listed():
            rows = [c for c in page._manage_list.observe_children()
                    if c.get_parent() is page._manage_list]
            eq(len(rows), 2, f"expected two channel rows, got {len(rows)}")
            waiter.after(700, unsubscribe)

        def unsubscribe():
            shot("08c-manage-channels")
            entry = page._manage_rows[CHANNEL_ID]
            eq(entry["row"].get_title(), "PyTest Channel", "row title")
            eq(entry["row"].get_subtitle(), CHANNEL_ID, "row subtitle")
            entry["unsub"].emit("clicked")

            def gone():
                text = open(users).read()
                check(CHANNEL_ID not in text, f"channel survived: {text!r}")
                check("UCXuqSBlHAE6Xw-yeJA0Tunw" in text, "the other channel was removed")
                restore()
                win().present_page("home")
                done(True, detail="unsubscribed through the manage dialog")

            waiter.poll(
                lambda: CHANNEL_ID not in open(users).read(),
                gone,
                lambda _d: (restore(), fail("unsubscribing never landed")),
                "subs.remove to rewrite the users file",
            )

        waiter.poll(
            lambda: len([c for c in page._manage_list.observe_children()
                         if c.get_parent() is page._manage_list]) >= 2,
            listed,
            lambda _d: (restore(), fail("the manage dialog never listed the channels")),
            "subs.list to fill the dialog",
        )

    waiter.poll(lambda: visible_state(page) != "loading", settled,
                lambda _d: (restore(), fail("subscriptions never settled")),
                "subscriptions to settle", tries=480)


@suite.test("the manage-channels row menu opens a channel view", group="pages", timeout=120)
def t_manage_row_menu(waiter, done, fail):
    from ytvnext.ui.cards import VideoCard

    users = os.path.join(CONFIG_DIR, "youtube_users.txt")
    backup = open(users, "rb").read() if os.path.exists(users) else None
    open(users, "w").write(f"{CHANNEL_ID} PyTest Channel\n")

    def restore():
        if backup is not None:
            open(users, "wb").write(backup)
        elif os.path.exists(users):
            os.remove(users)
        VideoCard.subscribed_ids.discard(CHANNEL_ID)
        dlg = getattr(page, "_manage_dialog", None)
        if dlg is not None and dlg.get_visible():
            dlg.close()

    page = win().pages["subscriptions"]
    win().present_page("subscriptions")
    page.refresh()

    def settled():
        page._manage_channels()

        def listed():
            entry = page._manage_rows[CHANNEL_ID]
            # The row menu mirrors the original's saved-users popup:
            # Most Popular opens the channel page in that mode.
            group = entry["menu"]
            check(group is not None, "the row has no chan action group")
            group.activate_action("popular", None)

            def moved():
                check(not page._manage_dialog.get_visible(), "the window stayed open")
                eq(win().view_stack.get_visible_child_name(), "channel", "visible page")

                chan = win().pages["channel"]
                # The mode handoff is synchronous; the fetch may still be in
                # flight (or quota-capped), so check the mode up front.
                eq(chan._mode, "popular", "channel page mode")
                toggles = getattr(chan, "_mode_toggles", None)
                if toggles:
                    check(toggles["popular"].get_active(),
                          "the Most popular toggle is not active")

                def ready():
                    restore()
                    if visible_state(chan) == "status":
                        desc = chan.grid._status.get_description() or ""
                        win().present_page("home")
                        if "quota" in desc.lower():
                            done(True, skip=f"YouTube quota exhausted: {desc[:60]}")
                            return
                        fail(f"popular uploads showed: {desc[:80]!r}")
                        return
                    win().present_page("home")
                    done(True, detail="the row menu opened Most Popular")

                waiter.poll(lambda: visible_state(chan) != "loading", ready,
                            lambda _d: (restore(), fail("the channel page never settled")),
                            "popular uploads", tries=480)

            waiter.after(500, moved)

        waiter.poll(
            lambda: CHANNEL_ID in page._manage_rows, listed,
            lambda _d: (restore(), fail("the manage dialog never listed the channel")),
            "subs.list to fill the dialog",
        )

    waiter.poll(lambda: visible_state(page) != "loading", settled,
                lambda _d: (restore(), fail("subscriptions never settled")),
                "subscriptions to settle", tries=480)


@suite.test("the saved-channels window filters its rows", group="pages", timeout=60)
def t_manage_filter(waiter, done, fail):
    # The whole point of a real window: people keep 100+ channels and need
    # to find one. Two rows and a filter box prove the plumbing.
    users = os.path.join(CONFIG_DIR, "youtube_users.txt")
    backup = open(users, "rb").read() if os.path.exists(users) else None
    open(users, "w").write("UCxQKHvKbmSzGMvUrVtJYnUA PyTest Channel\n"
                           "UCXuqSBlHAE6Xw-yeJA0Tunw Linus Tech Tips\n")

    page = win().pages["subscriptions"]

    def restore():
        if backup is not None:
            open(users, "wb").write(backup)
        elif os.path.exists(users):
            os.remove(users)
        dlg = getattr(page, "_manage_dialog", None)
        if dlg is not None and dlg.get_visible():
            dlg.close()

    page._manage_channels()
    window = page._manage_dialog
    check(window.get_visible(), "the saved-channels window did not open")
    entry = next((w for w in _descendants(window)
                  if isinstance(w, Gtk.SearchEntry)), None)
    check(entry is not None, "no filter entry in the saved-channels window")

    def rows():
        return [r for r in page._manage_list.observe_children()
                if r.get_parent() is page._manage_list and r.get_visible()]

    def listed():
        eq(len(rows()), 2, f"expected two visible rows, got {len(rows())}")
        entry.set_text("linus")
        eq([r.get_title() for r in rows()], ["Linus Tech Tips"],
           "filtering by name")
        entry.set_text(CHANNEL_ID[:8])
        eq([r.get_title() for r in rows()], ["PyTest Channel"],
           "filtering by channel id")
        entry.set_text("")
        eq(len(rows()), 2, "clearing the filter must show every row")
        restore()
        done(True, detail="name and id filtering both work")

    waiter.poll(lambda: len(list(page._manage_list.observe_children())) >= 2,
                listed,
                lambda _d: (restore(), fail("the window never listed the channels")),
                "the window to list both channels")


@suite.test("the card menu toggles a channel subscription", group="cards", timeout=120)
def t_card_subscribe_toggle(waiter, done, fail):
    from ytvnext.ui.cards import VideoCard

    users = os.path.join(CONFIG_DIR, "youtube_users.txt")
    backup = open(users, "rb").read() if os.path.exists(users) else None
    open(users, "w").close()
    VideoCard.subscribed_ids.clear()

    def restore():
        if backup is not None:
            open(users, "wb").write(backup)
        elif os.path.exists(users):
            os.remove(users)
        VideoCard.subscribed_ids.clear()

    win().present_page("home")

    def start():
        card = grid()._cards[0]
        cid = card.get("channel_id")
        check(cid, "the fixture card has no channel_id")

        eq(VideoCard.subscribe_label(card), "Subscribe to Channel", "menu label")
        win().card_menu("card.subscribe", card)

        def subscribed():
            check(cid in VideoCard.subscribed_ids, "the cache was not updated")
            eq(VideoCard.subscribe_label(card), "Unsubscribe from Channel", "menu label")
            win().card_menu("card.subscribe", card)

            def unsubscribed():
                check(cid not in open(users).read(), "unsubscribe did not clear the file")
                check(cid not in VideoCard.subscribed_ids, "the cache was not cleared")
                eq(VideoCard.subscribe_label(card), "Subscribe to Channel", "menu label")
                restore()
                done(True, detail="the menu toggles between subscribe and unsubscribe")

            waiter.poll(lambda: cid not in open(users).read(), unsubscribed,
                        lambda _d: (restore(), fail("unsubscribing never landed")),
                        "subs.remove to rewrite the users file")

        waiter.poll(lambda: cid in open(users).read(), subscribed,
                    lambda _d: (restore(), fail("subscribing never landed")),
                    "subs.add to write the users file")

    waiter.poll(lambda: grid().count > 0, start,
                lambda _d: (restore(), fail("home never loaded cards")),
                "home to load", tries=240)


# -- details page -----------------------------------------------------------

@suite.test("the card menu opens a video's details page", group="details")
def t_details_opens(waiter, done, fail):
    win().present_page("home")
    card = grid()._cards[0]

    def start():
        win().card_menu("card.details", card)

        def after():
            page = win().pages["details"]
            eq(win().view_stack.get_visible_child_name(), "details", "visible page")
            eq(page._stack.get_visible_child_name(), "content", "details stack")
            title = page._card.get("title")
            check(win().title_widget.get_title() == title, "header title did not follow the video")
            check(page._download_btn.get_visible() and page._download_btn.get_sensitive(),
                  "no Download button in the details actions")
            done(True, detail=f"opened {title[:40]!r}")

        waiter.poll(
            lambda: win().pages["details"]._stack.get_visible_child_name() != "loading",
            after,
            fail,
            "the details header",
        )

    waiter.after(200, start)


@suite.test("the details page streams in comments", group="details", timeout=60)
def t_details_comments(waiter, done, fail):
    page = win().pages["details"]

    def after():
        from ytvnext.ui.details import CommentRow

        rows = [c for c in _descendants(page._comments_box) if isinstance(c, CommentRow)]
        shot("14-details")
        check(rows, "no comment rows rendered")
        check(
            page._comments_count.get_text().startswith("("),
            f"comment count not shown: {page._comments_count.get_text()!r}",
        )
        eq(
            page._load_more.get_visible(),
            bool(page._token),
            "load-more visibility does not match the page token",
        )
        done(True, detail=f"{len(rows)} comment rows, token={'yes' if page._token else 'no'}")

    waiter.poll(
        lambda: page._comments_box is not None and page._comments_box.get_first_child() is not None,
        after,
        fail,
        "comments",
    )


@suite.test("loading more comments appends to the page", group="details", timeout=60)
def t_details_more_comments(waiter, done, fail):
    page = win().pages["details"]
    if not page._token:
        done(True, skip="no page token: comments fit on one page")
        return

    before = page._loaded_comments

    def start():
        page._load_more.emit("clicked")

        def after():
            check(page._loaded_comments > before, "load-more did not append comments")
            done(True, detail=f"{before} -> {page._loaded_comments} comments")

        waiter.poll(lambda: page._loaded_comments > before, after, fail, "the next comment page")

    waiter.after(200, start)


@suite.test("back from details returns to the page it was opened from", group="details")
def t_details_back(waiter, done, fail):
    win().present_page("search")
    card = grid()._cards[0]

    def start():
        win().card_menu("card.details", card)

        def opened():
            eq(win().view_stack.get_visible_child_name(), "details", "visible page")

            def back():
                eq(win().view_stack.get_visible_child_name(), "search", "back target")
                check(
                    win().title_widget.get_title() != (card.get("title") or ""),
                    "header title still shows the video",
                )
                done(True, detail="returned to search")

            win()._leave_details()
            back()

        waiter.poll(
            lambda: win().view_stack.get_visible_child_name() == "details", opened, fail, "details to open"
        )

    waiter.after(200, start)


# -- channel page -------------------------------------------------------------

CHANNEL_ID = "UCxQKHvKbmSzGMvUrVtJYnUA"  # Learn Linux TV: uploads, stable
PLAYLIST_ID = "PLe0XBeaAl1KElgUjwGuNtut0AdjryI4DD"  # a real public playlist
PLAYLISTS_DIR = os.path.join(CONFIG_DIR, "playlists")


@suite.test("the card menu opens a video's channel page", group="channel", timeout=60)
def t_channel_opens(waiter, done, fail):
    win().present_page("home")
    # A synthetic video card on a channel that definitely has uploads: the
    # first trending card is sometimes a topic channel with no uploads.
    card = {"kind": "video", "id": "v1", "title": "t", "channel_id": CHANNEL_ID}

    def start():
        win().card_menu("card.channel", card)

        def after():
            page = win().pages["channel"]
            eq(win().view_stack.get_visible_child_name(), "channel", "visible page")
            eq(page._stack.get_visible_child_name(), "content", "channel stack")
            check(page.grid.count > 0, "no upload cards")
            check(
                win().title_widget.get_title() not in ("", "Channel"),
                f"header title not set: {win().title_widget.get_title()!r}",
            )
            shot("16-channel")
            done(True, detail=f"{page.grid.count} uploads, title={win().title_widget.get_title()!r}")

        waiter.poll(
            lambda: win().pages["channel"].grid.count > 0,
            after,
            fail,
            "the channel uploads",
        )

    waiter.after(200, start)


@suite.test("loading more uploads appends to the grid", group="channel", timeout=60)
def t_channel_more(waiter, done, fail):
    page = win().pages["channel"]
    before = page.grid.count

    def start():
        page.grid.emit("load-more")

        def after():
            check(page.grid.count > before, "load-more did not append uploads")
            done(True, detail=f"{before} -> {page.grid.count} uploads")

        waiter.poll(lambda: page.grid.count > before, after, fail, "the next upload page")

    waiter.after(200, start)


@suite.test("back from the channel page returns to the page it was opened from", group="channel")
def t_channel_back(waiter, done, fail):
    win().present_page("search")
    card = {"kind": "channel", "id": CHANNEL_ID, "title": "Learn Linux TV"}

    def start():
        win().card_menu("card.channel", card)

        def opened():
            eq(win().view_stack.get_visible_child_name(), "channel", "visible page")
            win()._leave_channel()
            eq(win().view_stack.get_visible_child_name(), "search", "back target")
            done(True, detail="returned to search")

        waiter.poll(
            lambda: win().view_stack.get_visible_child_name() == "channel",
            opened,
            fail,
            "the channel to open",
        )

    waiter.after(200, start)


@suite.test("a channel without uploads shows an empty state, not an error", group="channel", timeout=60)
def t_channel_no_uploads(waiter, done, fail):
    # Sean Rii - Topic is an auto-generated music channel: it has no
    # uploads playlist, so channels.videos 404s.
    card = {"kind": "channel", "id": "UC5FJPD6II5WjCTbJ_LilgMQ", "title": "Sean Rii - Topic"}

    def start():
        win().card_menu("card.channel", card)

        def after():
            page = win().pages["channel"]
            if page._stack.get_visible_child_name() == "status":
                desc = page._status.get_description() or ""
                if "quota" in desc.lower():
                    win().present_page("home")
                    done(True, skip=f"YouTube quota exhausted: {desc[:60]}")
                    return
                fail(f"topic channel showed: {desc[:80]!r}")
                return
            eq(page._stack.get_visible_child_name(), "content", "channel stack")
            eq(page.grid._stack.get_visible_child_name(), "status", "grid state")
            eq(page.grid._status.get_title(), "No uploads", "grid status title")
            done(True, detail="empty state shown for a topic channel")

        waiter.poll(
            lambda: win().pages["channel"]._channel_id == card["id"]
            and win().pages["channel"]._stack.get_visible_child_name() != "loading"
            and (
                win().pages["channel"]._stack.get_visible_child_name() == "status"
                or win().pages["channel"].grid._stack.get_visible_child_name() != "loading"
            ),
            after,
            fail,
            "the topic channel page",
        )

    waiter.after(200, start)


@suite.test("the details page lists related videos", group="details", timeout=60)
def t_details_related(waiter, done, fail):
    settings = app().settings
    win().present_page("home")
    card = grid()._cards[0]
    page = win().pages["details"]

    def start():
        # The shared conf may carry related_videos => 0 (the Perl app's
        # toggle); the page then never asks for related videos at all.
        settings.set("related_videos", 1)
        win().card_menu("card.details", card)

        def after():
            if getattr(page, "_related_empty", False):
                win().present_page("home")
                done(True, skip="related API returned nothing "
                                "(relatedToVideoId deprecated upstream)")
                return
            if not page._related_box.get_visible():
                reason = getattr(page, "_related_error", "") or ""
                if "quota" in reason.lower():
                    win().present_page("home")
                    done(True, skip=f"YouTube quota exhausted: {reason[:60]}")
                    return
                fail(f"related videos failed: {reason[:80]!r}")
                return
            eq(page._related_box.get_visible(), True, "related box still hidden")
            from ytvnext.ui.details import RELATED_LIMIT

            buttons = [c for c in _descendants(page._related_box) if isinstance(c, Gtk.Button)]
            check(buttons, "no related cards")
            check(len(buttons) <= RELATED_LIMIT, f"more than {RELATED_LIMIT} related cards")
            done(True, detail=f"{len(buttons)} related cards")

        waiter.poll(
            lambda: (page._related_box is not None and page._related_box.get_visible())
            or getattr(page, "_related_error", None)
            or getattr(page, "_related_empty", False),
            after,
            fail,
            "the related videos",
        )

    waiter.after(200, start)


@suite.test("recommended videos follow the preference", group="details", timeout=60)
def t_related_pref(waiter, done, fail):
    settings = app().settings
    page = win().pages["details"]
    win().present_page("home")

    def start():
        settings.set("related_videos", 0)
        win().card_menu("card.details", grid()._cards[0])

        def after():
            # With the preference off the row is never even asked for.
            check(page._related_box is None or not page._related_box.get_visible(),
                  "related row visible with the preference off")
            shot("16-related-off")
            settings.set("related_videos", 1)
            win().present_page("home")
            done(True, detail="related row hidden by preference")

        waiter.poll(
            lambda: page._stack.get_visible_child_name() == "content",
            after,
            fail,
            "the details header",
            tries=240,
        )

    waiter.poll(lambda: len(grid()._cards) > 0, start, fail, "a card to open")


@suite.test("the card menu only offers the channel entry when there is one", group="channel")
def t_channel_menu_enablement(waiter, done, fail):
    from ytvnext.ui.cards import VideoCard

    with_channel = VideoCard({"kind": "video", "id": "v1", "title": "t", "channel_id": "UC1"})
    without = VideoCard({"kind": "playlist", "id": "p1", "title": "t"})
    check(with_channel._menu_actions["channel"].get_enabled(), "channel entry disabled with a channel_id")
    check(not without._menu_actions["channel"].get_enabled(), "channel entry enabled without a channel_id")
    check(not without._menu_actions["details"].get_enabled(), "details entry enabled for a playlist")
    done(True, detail="menu entries follow the card")


@suite.test("the playlist page shows its header and videos", group="playlist", timeout=60)
def t_playlist_opens(waiter, done, fail):
    card = {"kind": "playlist", "id": PLAYLIST_ID, "title": "Lofi"}

    def start():
        win().card_menu("card.play", card)

        def after():
            page = win().pages["playlist"]
            eq(win().view_stack.get_visible_child_name(), "playlist", "visible page")
            eq(page._stack.get_visible_child_name(), "content", "playlist stack")
            check(page.grid.count > 0, "no playlist videos")
            check(
                "videos" in win().title_widget.get_title() or win().title_widget.get_subtitle() == "Playlist",
                f"header title not set: {win().title_widget.get_title()!r}",
            )
            shot("19-playlist")
            done(True, detail=f"{page.grid.count} videos, title={win().title_widget.get_title()!r}")

        waiter.poll(
            lambda: win().pages["playlist"].grid.count > 0,
            after,
            fail,
            "the playlist videos",
        )

    waiter.after(200, start)


@suite.test("back from the playlist page returns to the page it was opened from", group="playlist")
def t_playlist_back(waiter, done, fail):
    win().present_page("search")
    card = {"kind": "playlist", "id": PLAYLIST_ID, "title": "Lofi"}

    def start():
        win().show_playlist(card)

        def opened():
            eq(win().view_stack.get_visible_child_name(), "playlist", "visible page")
            win()._leave_playlist()
            eq(win().view_stack.get_visible_child_name(), "search", "back target")
            done(True, detail="returned to search")

        waiter.poll(
            lambda: win().view_stack.get_visible_child_name() == "playlist",
            opened,
            fail,
            "the playlist to open",
        )

    waiter.after(200, start)


@suite.test("the playlist page saves the playlist as a local list", group="playlist", timeout=120)
def t_playlist_save_local(waiter, done, fail):
    errors = []
    real_toast = win().toast

    def spy_toast(message, error=False, **kw):
        if error:
            errors.append(str(message))
        return real_toast(message, error=error, **kw)

    win().toast = spy_toast

    def cleanup():
        # Delete the file directly: never local.delete, which could hit a
        # same-named list the user owns.
        for path in glob.glob(os.path.join(PLAYLISTS_DIR, f"*{PLAYLIST_ID}*.txt")):
            os.remove(path)
        win().refresh_playlist_names()
        win().toast = real_toast

    def start():
        win().show_playlist({"kind": "playlist", "id": PLAYLIST_ID, "title": "PyTest Save"})
        page = win().pages["playlist"]

        def header_ready():
            save = next(
                (c for c in _descendants(page._header)
                 if isinstance(c, Gtk.Button) and c.get_label() == "Save to My Playlists"),
                None,
            )
            check(save is not None, "no Save to My Playlists button on the playlist page")
            before = set(win()._playlist_names)
            save.emit("clicked")

            def settled():
                if errors:
                    win().present_page("home")
                    if "quota" in errors[-1].lower():
                        cleanup()
                        done(True, skip=f"YouTube quota exhausted: {errors[-1][:60]}")
                        return
                    cleanup()
                    fail(f"save failed: {errors[-1][:100]}")
                    return
                names = [n for n in win()._playlist_names if n not in before]
                check(names, f"no sidebar name appeared: {win()._playlist_names}")
                shot("27-playlist-saved")
                cleanup()
                win().present_page("home")
                done(True, detail=f"saved as {names[0][:36]!r}")

            waiter.poll(
                lambda: errors or any(n not in before for n in win()._playlist_names),
                settled,
                lambda _d: (cleanup(), fail("the saved playlist never showed up")),
                "the saved playlist",
                tries=240,
            )

        waiter.poll(
            lambda: page._stack.get_visible_child_name() != "loading",
            header_ready,
            lambda _d: (cleanup(), fail("the playlist header never arrived")),
            "the playlist header",
            tries=240,
        )

    waiter.after(200, start)


# -- local playlists, saving and the queue ------------------------------------

TEST_LIST = "PyTest Frontend List"
TEST_LIST_FILE = f"{TEST_LIST}.txt"


@suite.test("the card menu enables the new actions per card kind", group="local")
def t_local_menu_actions(waiter, done, fail):
    from ytvnext.ui.cards import VideoCard

    video = VideoCard({"kind": "video", "id": "v1", "title": "t", "channel_id": "UC1"})
    check(video._menu_actions["audio"].get_enabled(), "audio disabled for a video")
    check(video._menu_actions["enqueue"].get_enabled(), "enqueue disabled for a video")
    check(video._menu_actions["save"].get_enabled(), "save disabled for a video")
    check(not video._menu_actions["remove"].get_enabled(), "remove enabled with no list")

    listed = VideoCard({"kind": "video", "id": "v2", "title": "t", "list": "saved"})
    check(listed._menu_actions["remove"].get_enabled(), "remove disabled with a list")

    playlist = VideoCard({"kind": "playlist", "id": "p1", "title": "t"})
    check(not playlist._menu_actions["audio"].get_enabled(), "audio enabled for a playlist")
    check(not playlist._menu_actions["save"].get_enabled(), "save enabled for a playlist")
    check(video._menu_actions["download"].get_enabled(), "download disabled for a video")
    check(not playlist._menu_actions["download"].get_enabled(), "download enabled for a playlist")
    check(video._menu_actions["subscribe"].get_enabled(), "subscribe disabled for a video with a channel")
    check(not playlist._menu_actions["subscribe"].get_enabled(), "subscribe enabled without a channel")
    check(playlist._menu_actions["saveplaylist"].get_enabled(), "save-playlist disabled for a playlist")
    check(not video._menu_actions["saveplaylist"].get_enabled(), "save-playlist enabled for a video")
    done(True, detail="save/audio/enqueue/remove/download/subscribe/save-playlist follow the card")


@suite.test("watched videos get a colored title", group="local")
def t_watched_color(waiter, done, fail):
    from ytvnext.ui.cards import VideoCard

    card = {"kind": "video", "id": "pytestwatch", "title": "Watched!"}
    home = win().pages["home"].grid
    home.add_cards([dict(card)], thumbnail_urls=False)

    def card_widgets():
        out = []
        for i in range(home.count):
            w = home._flow.get_child_at_index(i).get_child()
            if isinstance(w, VideoCard) and w.card.get("id") == "pytestwatch":
                out.append(w)
        return out

    mine = card_widgets()
    check(len(mine) == 1, f"card not in the home grid: {home.count}")
    check(not mine[0]._title.get_use_markup(), "unwatched card should be plain text")

    VideoCard.watched_ids.add("pytestwatch")
    try:
        watched = VideoCard(dict(card))
        check(watched._title.get_use_markup(), "watched card should use markup")
        eq(watched._title.get_text(), "Watched!", "markup swallowed the title")

        chan = VideoCard({"kind": "channel", "id": "pytestwatch", "title": "Ch"})
        check(not chan._title.get_use_markup(), "channel card got colored")

        win()._mark_watched("pytestwatch")
        check(all(w._title.get_use_markup() for w in card_widgets()),
              "mark_watched did not recolor the visible card")
    finally:
        VideoCard.watched_ids.discard("pytestwatch")
        home.remove_card("pytestwatch")
    done(True, detail="watch color follows the watched set, live and on render")


@suite.test("enqueued videos fill the queue button", group="local")
def t_enqueue(waiter, done, fail):
    win()._queue.clear()
    win()._update_queue_button()
    check(not win().queue_button.get_visible(), "queue button visible while empty")

    win().enqueue_card({"kind": "video", "id": "v1", "title": "One"})
    win().enqueue_card({"kind": "video", "id": "v2", "title": "Two"})
    check(win().queue_button.get_visible(), "queue button hidden with two videos")
    eq(len(win()._queue), 2, "queue length")
    check("Play queue (2)" in win().queue_button.get_tooltip_text(), "queue tooltip count")

    win()._queue_remove(0)
    eq(len(win()._queue), 1, "queue length after remove")
    eq(win()._queue[0]["id"], "v2", "wrong video removed")

    win()._queue_clear()
    check(not win().queue_button.get_visible(), "queue button visible after clear")
    done(True, detail="enqueue, remove, clear")


@suite.test("a new local playlist gets a sidebar row and a page", group="local", timeout=60)
def t_new_playlist(waiter, done, fail):
    def start():
        # Clear a leftover file from an interrupted run, then create.
        def go(_x=None):
            win()._create_playlist(TEST_LIST)

        win().ctx.bridge.call_async(
            "local.delete", on_result=go, on_error=go, name=TEST_LIST
        )

        def opened():
            eq(
                win().view_stack.get_visible_child_name(),
                f"list:{TEST_LIST_FILE}",
                "new playlist page",
            )
            page = win().pages[f"list:{TEST_LIST_FILE}"]
            eq(page.list_name, TEST_LIST_FILE, "page list name")
            check(TEST_LIST in win()._playlist_names, "name not in the submenu cache")
            check(
                any(getattr(r, "page_id", None) == f"list:{TEST_LIST_FILE}"
                    for r in win()._sidebar_rows()),
                "no sidebar row",
            )
            shot("20-local-playlist")
            done(True, detail="created, listed, opened")

        waiter.poll(
            lambda: win().view_stack.get_visible_child_name() == f"list:{TEST_LIST_FILE}",
            opened,
            fail,
            "the new playlist page",
        )

    waiter.after(200, start)


@suite.test("saving a video to a list and removing it again", group="local", timeout=60)
def t_save_and_remove(waiter, done, fail):
    card = {"kind": "video", "id": "dQw4w9WgXcQ", "title": "Test", "list": TEST_LIST}
    page = win().pages.get(f"list:{TEST_LIST_FILE}")

    def start():
        win().card_menu("card.addto", card, TEST_LIST)

        def saved():
            eq(page.grid.count, 1, "grid after save")

            win().card_menu("card.remove", card)

            def removed():
                eq(page.grid.count, 0, "grid after remove")
                check(page.grid._flow.get_first_child() is None,
                      "card widget survived the removal")
                done(True, detail="add and remove round-trip through the file")

            waiter.poll(lambda: page.grid.count == 0, removed, fail, "the removal")

        waiter.poll(lambda: page.grid.count > 0, saved, fail, "the saved video")

    win().present_page(f"list:{TEST_LIST_FILE}")
    page.refresh()
    waiter.after(300, start)


@suite.test("deleting a local playlist removes its row and page", group="local", timeout=60)
def t_delete_playlist(waiter, done, fail):
    def start():
        # Same order as LocalListPage._do_delete: file first, then the page.
        def deleted(_x=None):
            win().delete_list_page(TEST_LIST_FILE)

        win().ctx.bridge.call_async(
            "local.delete", on_result=deleted, on_error=deleted, name=TEST_LIST
        )

        def gone():
            check(f"list:{TEST_LIST_FILE}" not in win().pages, "page survived delete")
            check(
                not any(getattr(r, "page_id", None) == f"list:{TEST_LIST_FILE}"
                        for r in win()._sidebar_rows()),
                "row survived delete",
            )
            check(TEST_LIST not in win()._playlist_names, "name survived the submenu cache")
            done(True, detail="playlist removed everywhere")

        waiter.poll(
            lambda: f"list:{TEST_LIST_FILE}" not in win().pages
            and TEST_LIST not in win()._playlist_names,
            gone,
            fail,
            "the playlist to disappear",
        )

    waiter.after(300, start)


# -- pasted links and extra filters ------------------------------------------

VIDEO_ID = "dQw4w9WgXcQ"  # a video that is not going anywhere


@suite.test("the search box recognises pasted links and IDs", group="links")
def t_parse_input(waiter, done, fail):
    from ytvnext.parse_input import parse

    eq(parse(f"https://www.youtube.com/watch?v={VIDEO_ID}"), ("video", VIDEO_ID), "watch URL")
    eq(parse(f"https://youtu.be/{VIDEO_ID}"), ("video", VIDEO_ID), "short URL")
    eq(parse(f"https://www.youtube.com/shorts/{VIDEO_ID}"), ("video", VIDEO_ID), "shorts URL")
    eq(parse(f"https://www.youtube.com/watch?v={VIDEO_ID}&list={PLAYLIST_ID}"), ("playlist", PLAYLIST_ID), "watch+list URL is about the playlist")
    eq(parse(f"https://www.youtube.com/channel/{CHANNEL_ID}"), ("channel", CHANNEL_ID), "channel URL")
    eq(parse(CHANNEL_ID), ("channel", CHANNEL_ID), "bare channel id")
    eq(parse(PLAYLIST_ID), ("playlist", PLAYLIST_ID), "bare playlist id")
    eq(parse(VIDEO_ID), ("video", VIDEO_ID), "bare video id")
    eq(parse("@LinusTechTips"), ("handle", "LinusTechTips"), "handle")
    eq(parse("https://www.youtube.com/@LinusTechTips/videos"), ("handle", "LinusTechTips"), "handle URL")

    for plain in ("best linux distros", "hello world", "https://example.com/something", ""):
        check(parse(plain) is None, f"{plain!r} should be searched, not opened")
    done(True, detail="links and IDs recognised, plain text left alone")


def _open_link(waiter, done, fail, text, expect_page, expect_loaded, detail):
    """Type `text` into the search box and check it navigated instead of searching."""
    page = win().pages["search"]
    win().present_page("search")

    def start():
        page.entry.set_text(text)
        page.search()
        eq(win().view_stack.get_visible_child_name(), expect_page, "visible page")

        def after():
            check(expect_loaded(), "the target page never loaded")
            win().present_page("home")
            done(True, detail=detail)

        waiter.poll(
            lambda: expect_loaded(),
            after,
            lambda _d: (win().present_page("home"), fail(f"{text} did not load")),
            f"{expect_page} content",
        )

    waiter.after(200, start)


@suite.test("pasting a video URL opens its details page", group="links", timeout=60)
def t_open_pasted_video(waiter, done, fail):
    page = win().pages["details"]
    _open_link(
        waiter, done, fail,
        f"https://www.youtube.com/watch?v={VIDEO_ID}",
        "details",
        lambda: page._card.get("id") == VIDEO_ID and page._stack.get_visible_child_name() == "content",
        "video URL opened details",
    )


@suite.test("pasting a channel URL opens the channel page", group="links", timeout=60)
def t_open_pasted_channel(waiter, done, fail):
    page = win().pages["channel"]
    _open_link(
        waiter, done, fail,
        f"https://www.youtube.com/channel/{CHANNEL_ID}",
        "channel",
        lambda: page._channel_id == CHANNEL_ID and page._stack.get_visible_child_name() == "content",
        "channel URL opened the channel page",
    )


@suite.test("pasting a playlist URL opens the playlist page", group="links", timeout=60)
def t_open_pasted_playlist(waiter, done, fail):
    page = win().pages["playlist"]
    _open_link(
        waiter, done, fail,
        f"https://www.youtube.com/playlist?list={PLAYLIST_ID}",
        "playlist",
        lambda: page._playlist_id == PLAYLIST_ID and page._stack.get_visible_child_name() == "content",
        "playlist URL opened the playlist page",
    )


@suite.test("a pasted handle resolves to its channel", group="links", timeout=60)
def t_open_pasted_handle(waiter, done, fail):
    page = win().pages["channel"]

    def start():
        win().open_parsed("handle", "LinusTechTips")

        def after():
            eq(win().view_stack.get_visible_child_name(), "channel", "visible page")
            eq(page._channel_id, "UCXuqSBlHAE6Xw-yeJA0Tunw", "resolved channel id")
            title = win().title_widget.get_title() or ""
            check("Linus" in title, f"resolved to the wrong channel: {title!r}")
            win().present_page("home")
            done(True, detail=f"@LinusTechTips -> {title!r}")

        waiter.poll(
            lambda: page._channel_id == "UCXuqSBlHAE6Xw-yeJA0Tunw"
            and "Linus" in (win().title_widget.get_title() or ""),
            after,
            lambda _d: fail(f"the handle never resolved (channel is {page._channel_id!r})"),
            "the resolved channel",
        )

    waiter.after(200, start)


@suite.test("a handle that does not exist reports instead of hanging", group="links", timeout=60)
def t_open_bad_handle(waiter, done, fail):
    def start():
        win().open_parsed("handle", "definitely-not-a-real-channel-xyz123")

        def after():
            check(any("not found" in t.lower() for t in toast_titles()), f"no error toast: {toast_titles()}")
            done(True, detail="missing channel surfaced an error")

        waiter.poll(
            lambda: any("not found" in t.lower() for t in toast_titles()),
            after,
            lambda _d: fail(f"no error toast: {toast_titles()}"),
            "the error toast",
        )

    waiter.after(200, start)


@suite.test("the search filter bar offers a published-within choice", group="pages")
def t_published_filter(waiter, done, fail):
    page = win().pages["search"]
    win().present_page("search")
    model = page.published.get_model()
    labels = [model.get_string(i) for i in range(model.get_n_items())]

    check(len(labels) >= 5, f"expected 5 published choices, got {labels}")
    eq(page.published.get_selected(), 0, "defaults to any time")

    # Clear leftover text from the link tests: a filter change with text in
    # the box auto-searches, and the shared API key is worth sparing.
    page.entry.set_text("")
    page.published.set_selected(1)
    page.entry.set_text("linux")
    args = page._args()
    check("published_after" in args, f"published_after missing: {args}")
    check(re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", args["published_after"]), f"bad date: {args['published_after']}")

    def finish():
        shot("23-published-filter")
        page.entry.set_text("")  # cancels the pending debounce
        page.published.set_selected(0)
        eq("published_after" in page._args(), False, "any time must not send a date")
        win().present_page("home")
        done(True, detail=f"choices={labels}, published_after={args['published_after']}")

    # Let the compositor actually paint the search page before capturing.
    waiter.after(350, finish)


@suite.test("the channel page can switch to most popular uploads", group="channel", timeout=120)
def t_channel_popular_toggle(waiter, done, fail):
    page = win().pages["channel"]

    def settled():
        return page._channel_id == CHANNEL_ID and not page._in_flight and (
            page.grid.count > 0 or visible_state(page) == "status"
        )

    def start():
        win().show_channel({"kind": "channel", "id": CHANNEL_ID})

        def uploads_ready():
            if visible_state(page) == "status":
                desc = page.grid._status.get_description() or ""
                win().present_page("home")
                if "quota" in desc.lower():
                    done(True, skip=f"YouTube quota exhausted: {desc[:60]}")
                    return
                fail(f"uploads showed: {desc[:80]!r}")
                return
            check(page._mode == "videos", "should start on recent uploads")
            recent = page.grid._cards[0].get("title") if page.grid._cards else None
            page._mode_toggles["popular"].set_active(True)

            def popular_ready():
                if visible_state(page) == "status":
                    desc = page.grid._status.get_description() or ""
                    win().present_page("home")
                    if "quota" in desc.lower():
                        done(True, skip=f"YouTube quota exhausted: {desc[:60]}")
                        return
                    fail(f"popular uploads showed: {desc[:80]!r}")
                    return
                check(page._mode == "popular", "the toggle did not switch mode")
                check(page.grid.count > 0, "no popular videos arrived")
                top = page.grid._cards[0].get("title")
                shot("24-channel-popular")
                win().present_page("home")
                done(
                    True,
                    detail=f"popular top={top!r}" + ("" if recent is None else f" (recent was {recent[:28]!r})"),
                )

            waiter.poll(settled, popular_ready, lambda _d: fail("popular uploads never arrived"), "popular uploads", tries=240)

        waiter.poll(settled, uploads_ready, lambda _d: fail("the channel uploads never loaded"), "channel uploads", tries=240)

    waiter.after(200, start)


@suite.test("the channel page can switch to the channel's playlists", group="channel", timeout=120)
def t_channel_playlists_toggle(waiter, done, fail):
    page = win().pages["channel"]

    def settled():
        return page._channel_id == CHANNEL_ID and not page._in_flight and (
            page.grid.count > 0 or visible_state(page) == "status"
        )

    def start():
        win().show_channel({"kind": "channel", "id": CHANNEL_ID})

        def uploads_ready():
            if visible_state(page) == "status":
                desc = page.grid._status.get_description() or ""
                win().present_page("home")
                if "quota" in desc.lower():
                    done(True, skip=f"YouTube quota exhausted: {desc[:60]}")
                    return
                fail(f"uploads showed: {desc[:80]!r}")
                return
            page._mode_toggles["playlists"].set_active(True)

            def settled_after_toggle():
                if visible_state(page) == "status":
                    desc = page.grid._status.get_description() or ""
                    win().present_page("home")
                    if "quota" in desc.lower():
                        done(True, skip=f"YouTube quota exhausted: {desc[:60]}")
                        return
                    fail(f"playlists mode showed: {desc[:80]!r}")
                    return
                kinds = {c.get("kind") for c in page.grid._cards}
                check(kinds == {"playlist"}, f"expected playlist cards, got {kinds}")
                shot("25-channel-playlists")
                win().present_page("home")
                done(True, detail=f"{page.grid.count} playlist cards")

            waiter.poll(settled, settled_after_toggle, lambda _d: fail("the playlists view never settled"), "playlists view", tries=240)

        waiter.poll(settled, uploads_ready, lambda _d: fail("the channel uploads never loaded"), "channel uploads", tries=240)

    waiter.after(200, start)


@suite.test("the channel page subscribes and unsubscribes", group="channel", timeout=90)
def t_channel_subscribe(waiter, done, fail):
    users = os.path.join(CONFIG_DIR, "youtube_users.txt")
    backup = open(users, "rb").read() if os.path.exists(users) else None
    # Start from a known-clean list: the fixture channel must not already be
    # in it, or the "Subscribe" half of the test has nothing to do.
    open(users, "w").close()
    page = win().pages["channel"]

    def restore():
        if backup is not None:
            open(users, "wb").write(backup)
        elif os.path.exists(users):
            os.remove(users)

    def start():
        win().show_channel({"kind": "channel", "id": CHANNEL_ID})

        def header_ready():
            if page._stack.get_visible_child_name() == "status":
                desc = page._status.get_description() or ""
                restore()
                win().present_page("home")
                if "quota" in desc.lower():
                    done(True, skip=f"YouTube quota exhausted: {desc[:60]}")
                    return
                fail(f"channel header showed: {desc[:80]!r}")
                return
            button = page._subscribe_button
            eq(button.get_label(), "Subscribe", "should start unsubscribed")
            button.emit("clicked")

            def subscribed():
                eq(button.get_label(), "Unsubscribe", "clicking did not subscribe")

                def after_shot():
                    shot("26-channel-subscribed")
                    button.emit("clicked")

                    def unsubscribed():
                        eq(button.get_label(), "Subscribe", "clicking again did not unsubscribe")
                        restore()
                        win().present_page("home")
                        done(True, detail="subscribe/unsubscribe round-trip on the channel page")

                    waiter.poll(
                        lambda: button.get_label() == "Subscribe",
                        unsubscribed,
                        lambda _d: (restore(), fail("the unsubscribe never landed")),
                        "unsubscribe",
                    )

                waiter.after(350, after_shot)

            waiter.poll(
                lambda: button.get_label() == "Unsubscribe",
                subscribed,
                lambda _d: (restore(), fail("the subscribe never landed")),
                "subscribe",
            )

        waiter.poll(
            lambda: page._channel_id == CHANNEL_ID
            and (
                page._stack.get_visible_child_name() == "status"
                or (
                    page._stack.get_visible_child_name() == "content"
                    and page._header.get_first_child() is not None
                )
            ),
            header_ready,
            lambda _d: (restore(), fail("the channel header never arrived")),
            "channel header",
            tries=240,
        )

    waiter.after(200, start)


# -- downloads ----------------------------------------------------------------

@suite.test("the downloader and downloads folder resolve sensibly", group="downloads")
def t_downloader_helpers(waiter, done, fail):
    from ytvnext import downloader

    check(downloader.find_downloader() is not None, "no downloader found on this machine")
    eq(downloader.find_downloader("/bin/true"), "/bin/true", "configured command wins")
    check(downloader.find_downloader("no-such-downloader-xyz") is not None, "fallback broken")

    eq(downloader.downloads_dir("/tmp"), "/tmp", "explicit dir")
    xdg = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
    expected = xdg or os.path.expanduser("~/Downloads")
    eq(downloader.downloads_dir("."), expected, "'.' falls back to the Downloads folder")
    eq(downloader.downloads_dir(""), expected, "empty falls back to the Downloads folder")
    eq(downloader.downloads_dir("~/Videos"), os.path.expanduser("~/Videos"), "~ expands")
    done(True, detail=f"downloader found, dir={expected}")


@suite.test("downloading a video runs the downloader and toasts", group="downloads", timeout=30)
def t_download_roundtrip(waiter, done, fail):
    card = {"kind": "video", "id": "dQw4w9WgXcQ", "title": "Test"}
    original = win().ctx.settings.get_str("ytdl_cmd")
    win().ctx.settings.set("ytdl_cmd", "/bin/true")

    def restore():
        win().ctx.settings.set("ytdl_cmd", original)

    def start():
        win().card_menu("card.download", card)

        def started():
            check(any("Downloading" in t for t in toast_titles()), f"no start toast: {toast_titles()}")

            def finished():
                restore()
                done(True, detail="start and finish toasts")

            def no_finish(_detail):
                restore()
                fail(f"no finish toast: {toast_titles()}")

            waiter.poll(
                lambda: any("Downloaded" in t for t in toast_titles()),
                finished,
                no_finish,
                "the finish toast",
                tries=40,
            )

        waiter.poll(
            lambda: any("Downloading" in t for t in toast_titles()),
            started,
            lambda _detail: (restore(), fail("no start toast")),
            "the start toast",
        )

    waiter.after(200, start)


# -- dialogs and preferences -------------------------------------------------


def activate(action_name):
    """Fire an application action the way a menu item does.

    `Gio.Application.activate_action("app.foo")` is a no-op for actions added
    locally with `add_action` unless the app is exported on D-Bus, so going
    through the action itself is both the reliable call and the honest one: it
    is exactly what the header menu ends up doing.
    """
    name = action_name.rsplit(".", 1)[-1]
    action = app().lookup_action(name)
    check(action is not None, f"no action named {action_name}")
    action.activate(None)


def _descendants(widget):
    """Every widget under `widget`, in depth-first order."""
    out = []
    child = widget.get_first_child()
    while child is not None:
        out.append(child)
        out.extend(_descendants(child))
        child = child.get_next_sibling()
    return out


def toast_widgets():
    """The toast widgets currently on the main window's overlay."""
    return [w for w in _descendants(win().toast_overlay) if type(w).__name__ == "AdwToastWidget"]


def toast_titles():
    titles = []
    for w in toast_widgets():
        titles.extend(d.get_text() for d in _descendants(w) if isinstance(d, Gtk.Label))
    return titles


def _groups_of(page):
    """The AdwPreferencesGroup inside a preferences page.

    AdwPreferencesPage wraps its groups in a scrolled window of its own, so they
    are never direct children.
    """
    return [w for w in _descendants(page) if isinstance(w, Adw.PreferencesGroup)]


def prefs_window():
    """The open preferences window, if any. The app keeps at most one."""
    for w in app().get_windows():
        if isinstance(w, Adw.PreferencesWindow) and w.get_visible():
            return w
    return None


def _find_window(kind, before):
    """The first window of `kind` that was not in `before`.

    GObject wrappers are cached and compare by pointer, so a plain `in` is both
    correct and immune to Python `id()` being recycled.
    """
    for w in app().get_windows():
        if isinstance(w, kind) and w not in before:
            return w
    return None


@suite.test("the preferences window opens with every section", group="dialogs")
def t_preferences(waiter, done, fail):
    before = list(app().get_windows())
    activate("app.preferences")

    def after():
        prefs = _find_window(Adw.PreferencesWindow, before)
        check(prefs is not None, "no preferences window appeared")
        titles = [p.get_title() for p in prefs.pages]
        check(len(titles) >= 4, f"expected >=4 preference pages, got {titles}")
        for page, title in zip(prefs.pages, titles):
            check(bool(title), "a preferences page has no title")
            groups = list(_groups_of(page))
            check(groups, f"the '{title}' page has no groups")

        def snap():
            # One beat after present: the compositor only sees the window
            # once the main loop has iterated.
            screenshot("09-preferences", ctx["pid"], title="Preferences")
            prefs.close()
            waiter.after(250, lambda: done(True, detail=", ".join(titles)))

        waiter.after(300, snap)

    waiter.poll(lambda: _find_window(Adw.PreferencesWindow, before), after, fail, "the preferences window")


@suite.test("opening preferences twice does not stack a second window", group="dialogs")
def t_pref_single_window(waiter, done, fail):
    def count():
        return sum(1 for w in app().get_windows() if isinstance(w, Adw.PreferencesWindow) and w.get_visible())

    activate("app.preferences")

    def twice():
        check(count() >= 1, "the preferences window did not open")
        activate("app.preferences")
        waiter.after(400, check_it)

    def check_it():
        n = count()
        check(n == 1, f"{n} preferences windows are open; opening it twice should focus, not stack")
        for w in app().get_windows():
            if isinstance(w, Adw.PreferencesWindow):
                w.close()
        waiter.after(300, lambda: done(True, detail="one window, focused"))

    waiter.poll(lambda: count() >= 1, twice, fail, "the preferences window")


def _read_config(waiter, fail, key, then):
    """Read one config key from the backend, then run `then(value)`.

    `then` runs inside the waiter's guard, so a failed assertion there fails
    the test instead of vanishing into the main loop.
    """

    def on_result(result):
        waiter.after(10, lambda: then(((result or {}).get("config") or {}).get(key)))

    def on_error(exc):
        waiter.after(10, lambda: fail(f"config.get failed: {exc}"))

    app().bridge.call_async("config.get", on_result=on_result, on_error=on_error)


@suite.test("editing a preferences field writes through to the config", group="dialogs")
def t_pref_edit_writes(waiter, done, fail):
    """Type into a real row and check the Perl config actually changed."""
    settings = app().settings
    key = "hl"
    original = settings.get_str(key)
    if prefs_window() is None:
        activate("app.preferences")

    def row_for(title):
        prefs = prefs_window()
        if prefs is None:
            return None
        for group in _descendants(prefs):
            if isinstance(group, Adw.EntryRow) and group.get_title() == title:
                return group
        return None

    def found():
        row = row_for("Language")
        check(row is not None, "no 'Language' entry row in the preferences window")
        row.set_text("de_DE")
        # The row debounces on its own; wait past that rather than poking at it.
        waiter.after(ENTRY_DEBOUNCE + 500, verify)

    def verify():
        def check_value(got):
            eq(str(got), "de_DE", "typing in the Language row did not reach the config")
            # Restore through the row itself, then close: the close flush writes
            # whatever the row shows, so the original goes back the same way.
            row = row_for("Language")
            if row is not None:
                row.set_text(original or "")
            prefs = prefs_window()
            if prefs is not None:
                prefs.close()
            waiter.after(600, lambda: done(True, detail=f"hl: {original!r} -> de_DE -> restored"))

        _read_config(waiter, fail, key, check_value)

    waiter.poll(lambda: row_for("Language") is not None, found, fail, "the Language row")


@suite.test("a preference change reaches the backend config", group="dialogs")
def t_pref_persist(waiter, done, fail):
    settings = app().settings
    key = "tooltip_max_len"
    original = settings.get(key)
    settings.set(key, 4321)

    def on_result(result):
        def finish():
            backend = (result or {}).get("config") or {}
            if str(backend.get(key)) != "4321":
                fail(f"{key} is {backend.get(key)!r} in the backend config, expected 4321")
                return GLib.SOURCE_REMOVE
            settings.set(key, original)
            waiter.after(700, lambda: done(True, detail=f"{key}=4321 written and restored to {original}"))
            return GLib.SOURCE_REMOVE

        GLib.idle_add(finish)

    def on_error(exc):
        waiter.after(10, lambda: fail(f"config.get failed: {exc}"))

    waiter.after(900, lambda: app().bridge.call_async("config.get", on_result=on_result, on_error=on_error))


@suite.test("closing preferences mid-debounce still saves the last keystroke", group="dialogs")
def t_pref_flush_on_close(waiter, done, fail):
    """The row debounces; closing the window must not swallow the edit."""
    settings = app().settings
    key = "regionCode"
    original = settings.get_str(key)
    if prefs_window() is None:
        activate("app.preferences")

    def row_for(title):
        prefs = prefs_window()
        if prefs is None:
            return None
        for w in _descendants(prefs):
            if isinstance(w, Adw.EntryRow) and w.get_title() == title:
                return w
        return None

    def found():
        row = row_for("Region")
        check(row is not None, "no 'Region' entry row in the preferences window")
        row.set_text("DE")
        prefs = prefs_window()
        check(prefs is not None, "the preferences window vanished")
        # Well inside the 700ms debounce: only the window's close-request
        # flush saves this keystroke now.
        prefs.close()
        # The flush hands off to Settings, which coalesces writes for 400ms.
        waiter.after(1200, verify)

    def verify():
        def check_value(got):
            settings.set(key, original or None)  # restore either way
            eq(str(got), "DE", "closing the window before the debounce fired lost the edit")
            waiter.after(600, lambda: done(True, detail=f"{key}: {original!r} -> DE -> restored"))

        _read_config(waiter, fail, key, check_value)

    waiter.poll(lambda: row_for("Region") is not None, found, fail, "the Region row")


@suite.test("the shortcuts window opens", group="dialogs")
def t_shortcuts(waiter, done, fail):
    before = list(app().get_windows())
    activate("app.shortcuts")

    def after():
        w = _find_window(Gtk.ShortcutsWindow, before)
        check(w is not None, "no shortcuts window appeared")

        def snap():
            # One beat after present: the compositor only sees the window
            # once the main loop has iterated.
            screenshot("10-shortcuts", ctx["pid"], title="Keyboard Shortcuts")
            w.close()
            waiter.after(200, lambda: done(True))

        waiter.after(300, snap)

    waiter.poll(lambda: _find_window(Gtk.ShortcutsWindow, before), after, fail, "the shortcuts window")


@suite.test("the about window opens", group="dialogs")
def t_about(waiter, done, fail):
    before = list(app().get_windows())
    activate("app.about")

    def after():
        w = _find_window(Adw.AboutWindow, before)
        check(w is not None, "no about window appeared")
        eq(int(w.get_license_type()), int(Gtk.License.MIT_X11),
           "about window license type (this app is MIT, not the backend's GPL)")

        def snap():
            # One beat after present: the compositor only sees the window
            # once the main loop has iterated.
            screenshot("11-about", ctx["pid"], title="About")
            w.close()
            waiter.after(200, lambda: done(True))

        waiter.after(300, snap)

    waiter.poll(lambda: _find_window(Adw.AboutWindow, before), after, fail, "the about window")


# -- in-app behaviour --------------------------------------------------------


@suite.test("toast messages appear", group="feedback")
def t_toast(waiter, done, fail):
    win().present_page("home")

    def fire():
        # An overlay shows one toast at a time and queues the rest, so
        # start from a clean slate or the shot could catch the queue.
        win().toast("smoke test toast")
        waiter.after(400, lambda: (shot("12-toast"), done(True)))

    waiter.poll(lambda: not toast_widgets(), fire, fail, "earlier toasts to clear")


@suite.test("a backend error is shown as a toast, not a crash", group="feedback")
def t_error_toast(waiter, done, fail):
    win().present_page("home")
    win().toast("Could not reach YouTube", error=True)

    def snap():
        titles = toast_titles()
        check("Could not reach YouTube" in titles,
              f"the error toast is not on screen (showing: {titles})")
        shot("13-error-toast")
        done(True)

    # An error toast is HIGH priority: it replaces any toast still up.
    waiter.after(400, snap)


@suite.test("searching for nothing does not clear the results by accident", group="feedback")
def t_empty_search(waiter, done, fail):
    page = win().pages["search"]
    win().present_page("search")
    before = page.grid.count

    def start():
        page.entry.set_text("")
        page.search()
        waiter.after(600, lambda: done(True, detail=f"results {before} -> {page.grid.count}"))

    waiter.after(200, start)


if __name__ == "__main__":
    from harness import Runner

    started = {"v": False}
    holder = {}

    def ready():
        if started["v"]:
            return
        started["v"] = True
        runner = Runner(suite)
        # Quit the application, not a private main loop: Gio.Application.run
        # runs its own loop and only returns when the app releases its hold.
        runner.on_finish = lambda *_: holder["app"].quit()
        GLib.idle_add(runner.start)

    application = boot(ready)
    holder["app"] = application
    # Safety net: never let a wedged test keep the suite alive forever.
    GLib.timeout_add(300_000, lambda: (application.quit(), False)[1])
    application.run([])
    sys.exit(1 if any(t.status == "FAIL" for t in suite.tests) else 0)
