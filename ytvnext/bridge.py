"""Async client for the Perl backend bridge.

Every YouTube request is a blocking read on the Perl subprocess. Calls are
dispatched on worker threads and results are delivered back on the GTK main
thread via GLib.idle_add, so the UI never waits on the network.
"""

from __future__ import annotations

import itertools
import json
import os
import queue
import subprocess
import threading

from gi.repository import GLib

from . import log

DEFAULT_TIMEOUT = 120


class BridgeError(RuntimeError):
    """A backend failure, already reduced to something worth showing the user."""


def _deliver(callback, *args):
    """Run *callback* on the GTK main thread."""
    if callback is None:
        return

    def run():
        callback(*args)
        return GLib.SOURCE_REMOVE

    GLib.idle_add(run)


def find_repo(start: str) -> str:
    """Nearest ancestor of *start* that holds the bridge script.

    Works inside the old youtube-viewer checkout (code under next/) and in
    this standalone repo (bridge/ at the root).
    """
    d = os.path.abspath(start)
    while True:
        for rel in ("next/bridge/ytv_bridge.pl", "bridge/ytv_bridge.pl"):
            if os.path.exists(os.path.join(d, rel)):
                return d
        parent = os.path.dirname(d)
        if parent == d:
            return os.path.abspath(start)
        d = parent


class Bridge:
    """Talks to ``ytv_bridge.pl`` over a line-delimited JSON protocol."""

    def __init__(self, script: str, lib_dir: str | None = None, verbose: bool = False):
        cmd = ["perl", script]
        if lib_dir:
            cmd += ["--lib", lib_dir]
        if verbose:
            cmd += ["--verbose"]

        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._waiting: dict[int, queue.Queue] = {}
        self._dead = False

        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    # -- lifecycle ---------------------------------------------------------

    @classmethod
    def for_repo(cls, repo_dir: str, verbose: bool = False) -> "Bridge":
        # Works both inside the old youtube-viewer checkout (next/bridge/) and
        # as a standalone repo whose root holds bridge/ directly.
        script = next((os.path.join(repo_dir, rel)
                       for rel in ("next/bridge/ytv_bridge.pl", "bridge/ytv_bridge.pl")
                       if os.path.exists(os.path.join(repo_dir, rel))),
                      os.path.join(repo_dir, "next", "bridge", "ytv_bridge.pl"))
        lib_dir = os.path.join(repo_dir, "lib")
        override = os.environ.get("YTV_BRIDGE")
        if override:
            script = override
        return cls(script, lib_dir if os.path.isdir(lib_dir) else None, verbose)

    def quit(self):
        self._dead = True
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._proc.kill()

    @property
    def alive(self) -> bool:
        return self._proc.poll() is None

    # -- internals ---------------------------------------------------------

    def _pump_stdout(self):
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            with self._lock:
                waiter = self._waiting.pop(msg.get("id"), None)
            if waiter is not None:
                waiter.put(msg)

        # The subprocess is gone: fail everything still waiting.
        self._dead = True
        with self._lock:
            pending, self._waiting = self._waiting, {}
        for waiter in pending.values():
            waiter.put({"ok": False, "error": "the YouTube backend exited"})

    def _drain_stderr(self):
        # This thread must never die: if it stops reading, the pipe fills and the
        # Perl backend blocks forever, hanging every later request.
        try:
            for line in self._proc.stderr:
                line = line.rstrip()
                if line:
                    log.get("bridge").debug("%s", line)
        except Exception:  # noqa: BLE001 - keep the pipe draining no matter what
            pass

    def _request(self, method: str, args: dict, timeout: float):
        if self._dead or self._proc.poll() is not None:
            raise BridgeError("the YouTube backend is not running")

        request_id = next(self._ids)
        waiter: queue.Queue = queue.Queue(maxsize=1)

        with self._lock:
            self._waiting[request_id] = waiter

        payload = json.dumps({"id": request_id, "method": method, "args": args}) + "\n"
        try:
            with self._write_lock:
                self._proc.stdin.write(payload)
                self._proc.stdin.flush()
        except (OSError, ValueError) as exc:
            with self._lock:
                self._waiting.pop(request_id, None)
            raise BridgeError(f"could not reach the backend: {exc}") from exc

        try:
            msg = waiter.get(timeout=timeout)
        except queue.Empty:
            with self._lock:
                self._waiting.pop(request_id, None)
            raise BridgeError(f"{method} timed out")

        if not msg.get("ok"):
            raise BridgeError(_tidy_error(msg.get("error", "unknown error")))
        return msg.get("result")

    # -- public API --------------------------------------------------------

    def call(self, method: str, timeout: float = DEFAULT_TIMEOUT, **args):
        """Blocking call. Only ever use this from a worker thread."""
        return self._request(method, args, timeout)

    def call_async(self, method: str, on_result=None, on_error=None, timeout: float = DEFAULT_TIMEOUT, **args):
        """Call *method* off the main thread and deliver the outcome there."""

        def worker():
            try:
                result = self._request(method, args, timeout)
            except Exception as exc:  # noqa: BLE001 - surfaced to the UI
                _deliver(on_error, exc)
            else:
                _deliver(on_result, result)

        threading.Thread(target=worker, name=f"ytv-{method}", daemon=True).start()


def _tidy_error(text: str) -> str:
    """Perl errors arrive with a file/line suffix and a trailing newline."""
    text = str(text).strip()
    for suffix in (" at (eval ", " at /"):
        if suffix in text:
            text = text.split(suffix)[0]
    return text or "the backend reported an error"
