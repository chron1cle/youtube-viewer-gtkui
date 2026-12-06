"""A tiny async test harness.

There is no pytest on this box, and GTK tests need a live main loop, so the
suite is driven by GLib instead: every test is a coroutine-ish function that
calls `done()` when it finishes, and the runner enforces a timeout per test.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import traceback

from gi.repository import GLib

SHOT_DIR = os.environ.get("YTV_SHOT_DIR", "/tmp/opencode/shots")


class Failure(Exception):
    """A failed assertion."""


def check(condition, message):
    if not condition:
        raise Failure(message)
    return True


def eq(actual, expected, message=""):
    if actual != expected:
        raise Failure(f"{message}: expected {expected!r}, got {actual!r}")
    return True


def close(actual, expected, tolerance, message=""):
    if abs(actual - expected) > tolerance:
        raise Failure(f"{message}: expected {expected}±{tolerance}, got {actual}")
    return True


class Waiter:
    """`await`-like helper for tests: schedule a callback after a delay.

    Callbacks are guarded: an exception raised inside a GLib timeout would
    otherwise be swallowed by the main loop and the test would hang until the
    watchdog fired, hiding the actual traceback.
    """

    def __init__(self, log, on_error=None):
        self._log = log
        self._on_error = on_error

    def _guard(self, fn):
        def run():
            # One-shot, whatever the callback returns. A lambda like
            # `(shot(...), done(True))` hands back a tuple, and returning that
            # to GLib reads as SOURCE_CONTINUE: the timer rescheduled itself
            # forever and the suite never finished.
            try:
                fn()
            except Exception:  # noqa: BLE001 - report instead of hanging
                if self._on_error:
                    self._on_error(traceback.format_exc())
                else:
                    raise
            return GLib.SOURCE_REMOVE

        return run

    def after(self, ms, fn):
        GLib.timeout_add(max(1, int(ms)), self._guard(fn))

    def sleep(self, seconds, fn):
        self.after(int(seconds * 1000), fn)

    def poll(self, predicate, on_ok, on_fail, what, tries=120, step_ms=250, _n=0):
        """Wait for `predicate()` to become true, then call `on_ok()`."""

        def tick():
            if predicate():
                on_ok()
                return GLib.SOURCE_REMOVE
            if _n >= tries:
                on_fail(f"timed out after {tries * step_ms / 1000:.0f}s waiting for {what}")
                return GLib.SOURCE_REMOVE
            self.after(step_ms, tick)

        tick()


class Test:
    def __init__(self, name, fn, timeout=45.0, group="general"):
        self.name = name
        self.fn = fn
        self.timeout = timeout
        self.group = group
        self.status = "skip"
        self.detail = ""
        self.seconds = 0.0


class Suite:
    def __init__(self, title):
        self.title = title
        self.tests: list[Test] = []
        self.started = 0.0

    def add(self, name, fn, timeout=45.0, group="general"):
        # YTV_ONLY="substring" runs a subset while debugging; a `group:` prefix
        # matches the group instead of the name, and entries are comma-separated.
        only = os.environ.get("YTV_ONLY", "")
        if only:
            wanted = False
            for needle in (n.strip() for n in only.split(",") if n.strip()):
                want_group = needle.startswith("group:")
                needle = needle[6:] if want_group else needle
                if needle in (group if want_group else name):
                    wanted = True
                    break
            if not wanted:
                return self
        self.tests.append(Test(name, fn, timeout, group))
        return self

    def test(self, name, timeout=45.0, group="general"):
        def deco(fn):
            self.add(name, fn, timeout, group)
            return fn

        return deco


GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"


class Runner:
    """Runs a Suite's tests one at a time on the GLib main loop."""

    def __init__(self, suite: Suite, setup=None, teardown=None):
        self.suite = suite
        self.setup = setup
        self.teardown = teardown
        self.index = -1
        self.current: Test | None = None
        self.finished = False
        self._deadline = 0.0
        self._settled = True
        self.on_finish = None

    def start(self):
        self.suite.started = time.time()
        print(f"\n{DIM}{self.suite.title}{RESET}")
        self._advance()

    def _advance(self):
        self.index += 1
        if self.index >= len(self.suite.tests):
            self._finish()
            return
        test = self.suite.tests[self.index]
        self.current = test
        self._settled = False
        test.settled = False
        self._deadline = time.time() + test.timeout
        test.started_at = time.time()

        def done(*args, **kwargs):
            # Guard on the test's own flag, not the runner's: a callback that
            # fires late from a test that already timed out must not be
            # recorded against whichever test happens to be running now.
            if test.settled:
                return
            test.settled = True
            self._settled = True
            ok = True
            detail = kwargs.get("detail", "")
            if args:
                ok = bool(args[0])
            if kwargs.get("skip"):
                self._record(test, None, kwargs["skip"])
                return
            self._record(test, ok, detail)

        def fail(detail):
            if test.settled:
                return
            test.settled = True
            self._settled = True
            self._record(test, False, detail)

        # Any exception raised from a scheduled callback lands here instead of
        # disappearing into the main loop.
        waiter = Waiter(self, on_error=fail)

        try:
            if self.setup is not None:
                self.setup(test)
            self.suite.tests[self.index].fn(waiter, done, fail)
        except Exception:  # noqa: BLE001
            fail(traceback.format_exc(limit=6))

        # watchdog
        GLib.timeout_add(int(test.timeout * 1000) + 200, lambda: self._watchdog(test))

    def _watchdog(self, test):
        if test is self.current and not self._settled:
            self._settled = True
            self._record(test, False, f"timed out after {test.timeout}s")
        return GLib.SOURCE_REMOVE

    def _record(self, test, ok, detail):
        test.seconds = time.time() - getattr(test, "started_at", time.time())
        if ok is None:
            test.status = "skip"
            mark = f"{YELLOW}SKIP{RESET}"
        else:
            test.status = "pass" if ok else "FAIL"
            mark = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        test.detail = detail
        line = f"  {mark}  {test.name} {DIM}({test.seconds:.1f}s){RESET}"
        if ok is None and detail:
            line += f" {DIM}- {str(detail).strip().splitlines()[0][:70]}{RESET}"
        print(line, flush=True)
        if detail and ok is False:
            for ln in str(detail).strip().splitlines():
                print(f"        {RED}{ln}{RESET}")
        GLib.idle_add(self._advance)

    def _finish(self):
        self.finished = True
        passed = sum(1 for t in self.suite.tests if t.status == "pass")
        skipped = sum(1 for t in self.suite.tests if t.status == "skip")
        total = len(self.suite.tests)
        secs = time.time() - self.suite.started
        colour = GREEN if passed + skipped == total else RED
        extra = f" ({skipped} skipped)" if skipped else ""
        print(f"\n  {colour}{passed}/{total} passed{extra}{RESET} in {secs:.1f}s", flush=True)
        if self.teardown:
            self.teardown()
        if self.on_finish:
            self.on_finish(passed, total)


def focus_window(pid: int, title: str | None = None):
    """Raise a window so grim captures it rather than whatever is on top.

    Note: a window presented from inside a main-loop callback is only handed
    to the compositor on the *next* loop iteration. Callers that shoot a
    freshly presented window must wait a beat first (waiter.after), because
    pumping the loop from here would re-enter the test runner.
    """
    target = f'title:"^{title}$"' if title else f'"pid:{pid}"'
    subprocess.run(
        ["hyprctl", "dispatch", f"focuswindow({target})"],
        capture_output=True,
        check=False,
    )
    GLib.usleep(700_000)


def window_geometry(pid: int, title: str | None = None):
    import json

    out = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True).stdout
    candidates = [
        c
        for c in json.loads(out)
        if (c.get("title") == title if title else c.get("pid") == pid)
    ]
    # A dialog shares its pid with the main window: take the one on top.
    client = next((c for c in candidates if c.get("focused")), None) or (
        candidates[0] if candidates else None
    )
    if client is None:
        return None
    (x, y) = client["at"]
    (w, h) = client["size"]
    return x, y, w, h


def screenshot(name: str, pid: int | None = None, title: str | None = None) -> str | None:
    """Capture one window (or the full screen) into SHOT_DIR.

    Pass `title` for dialogs: they share the app's pid, and pid alone matches
    whichever window hyprctl lists first - usually the main one behind them.
    """
    os.makedirs(SHOT_DIR, exist_ok=True)
    path = os.path.join(SHOT_DIR, f"{name}.png")
    if pid or title:
        focus_window(pid or 0, title)
        geo = window_geometry(pid or 0, title)
        if geo:
            x, y, w, h = geo
            subprocess.run(["grim", "-g", f"{x},{y} {w}x{h}", path], capture_output=True, check=False)
        else:
            return None
    else:
        subprocess.run(["grim", path], capture_output=True, check=False)
    return path if os.path.exists(path) else None
