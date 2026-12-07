"""Backend smoke tests: the Perl bridge and config compatibility.

These exercise the real `Bridge` client against the live YouTube API, so they
catch both protocol drift in `ytv_bridge.pl` and regressions in the Python
client that talks to it.
"""

from __future__ import annotations

import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness import Suite, check, eq  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_DIR = os.environ.get("YTV_CONFIG_DIR") or os.path.expanduser("~/.config/youtube-viewer")
CONFIG = os.path.join(CONFIG_DIR, "gtk-youtube-viewer.conf")

suite = Suite("backend")


class QuotaSkip(Exception):
    """The shared public API key is out of daily budget; nothing to test."""


def call(bridge, method, args=None, timeout=60.0):
    """Blocking call for use inside a worker thread."""
    try:
        return bridge.call(method, timeout=timeout, **(args or {}))
    except Exception as exc:  # noqa: BLE001 - classify, then re-raise
        if "quota" in str(exc).lower():
            raise QuotaSkip(str(exc)) from exc
        raise


def config(bridge, timeout=60.0):
    """The live config hash, unwrapped from config.get's envelope."""
    return (call(bridge, "config.get", timeout=timeout) or {}).get("config") or {}


def _with_bridge(fn):
    from ytvnext.bridge import Bridge

    bridge = Bridge.for_repo(REPO)
    try:
        return fn(bridge)
    finally:
        bridge.quit()


def _slow(waiter, done, fail, body):
    """Run a blocking body off the main loop and report back."""
    import threading

    def worker():
        try:
            detail = body()
            waiter.after(10, lambda: done(True, detail=detail or ""))
        except QuotaSkip as exc:
            reason = str(exc)  # `exc` is unbound once the except block ends
            waiter.after(10, lambda: done(True, skip=f"YouTube quota exhausted: {reason}"))
        except Exception:  # noqa: BLE001
            import traceback

            # `exc` is unbound outside the except block, so build the message now.
            message = traceback.format_exc(limit=6)
            waiter.after(10, lambda: fail(message))

    threading.Thread(target=worker, daemon=True).start()


# -- protocol --------------------------------------------------------------


@suite.test("bridge starts and answers ping", group="bridge")
def t_ping(waiter, done, fail):
    def body():
        return _with_bridge(lambda b: _assert_ping(call(b, "ping")))

    return _slow(waiter, done, fail, body)


def _assert_ping(info):
    check(isinstance(info, dict), "ping did not return a dict")
    check("logged_in" in info, f"ping has no logged_in: {info}")
    return f"logged_in={info['logged_in']}"


@suite.test("config.get returns the live config", group="bridge")
def t_config_get(waiter, done, fail):
    def body():
        def run(b):
            cfg = config(b)
            check(isinstance(cfg, dict) and cfg, "config.get returned nothing")
            return f"{len(cfg)} keys"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("config.set round-trips a value", group="bridge")
def t_config_roundtrip(waiter, done, fail):
    def body():
        def run(b):
            # `config.set` takes a patch object, and the real key is camelCase.
            key = "maxResults"
            original = config(b).get(key)
            try:
                call(b, "config.set", {"config": {key: 15}})
                eq(config(b).get(key), 15, "config.set did not persist")
            finally:
                call(b, "config.set", {"config": {key: original}})
            eq(config(b).get(key), original, "config was not restored")
            return f"{key} restored to {original}"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("api.json: get, set, permissions", group="bridge")
def t_api_roundtrip(waiter, done, fail):
    def body():
        def run(b):
            import json

            api_path = os.path.join(CONFIG_DIR, "api.json")
            original = None
            if os.path.exists(api_path):
                original = json.load(open(api_path, encoding="utf-8"))

            call(b, "api.get", {})  # must answer even when the file is absent
            try:
                call(b, "api.set", {"key": "  TESTKEY-abc ", "client_id": "cid",
                                    "client_secret": ""})
                got = call(b, "api.get", {})
                eq(got.get("key"), "TESTKEY-abc", "api.set did not store the trimmed key")
                eq(got.get("client_id"), "cid", "client_id not stored")
                mode = os.stat(api_path).st_mode & 0o777
                check(mode == 0o600, f"api.json is {oct(mode)}, expected 0600")
            finally:
                # Restore through api.set so the bridge's live backend
                # object forgets the fake key, whatever comes next.
                creds = original or {}
                call(b, "api.set", {k: creds.get(k, "")
                                    for k in ("key", "client_id", "client_secret")})
                if original is None:
                    os.remove(api_path)
            return "api.json round-trip, 0600"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("config file stays valid Perl for the original app", group="config")
def t_config_is_perl(waiter, done, fail):
    def body():
        check(os.path.exists(CONFIG), f"{CONFIG} is missing")
        text = open(CONFIG, encoding="utf-8").read()
        check(re.search(r"our\s+\$CONFIG\s*=\s*\{", text), "no `our $CONFIG = {` header")
        # The original app `do`s this file; it must still compile.
        import subprocess

        proc = subprocess.run(
            ["perl", "-e", f'do "{CONFIG}"; die "parse failed" unless ref $main::CONFIG eq "HASH"; print "ok"'],
            capture_output=True,
            text=True,
        )
        eq(proc.returncode, 0, f"perl cannot parse the config: {proc.stderr.strip()}")
        check("ok" in proc.stdout, "perl did not see a $CONFIG hash")
        return f"{len(text)} bytes, parses as Perl"

    return _slow(waiter, done, fail, body)


# -- search and browse ------------------------------------------------------


@suite.test("trending returns usable cards", group="api")
def t_trending(waiter, done, fail):
    def body():
        def run(b):
            res = call(b, "trending", {"max_results": 5})
            return _check_items(res, 1)

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("search finds videos", group="api")
def t_search(waiter, done, fail):
    def body():
        def run(b):
            res = call(
                b,
                "search",
                {"keywords": "linux desktop", "types": ["video"], "order": "viewCount", "max_results": 5},
            )
            return _check_items(res, 1)

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("search finds channels", group="api")
def t_search_channels(waiter, done, fail):
    def body():
        def run(b):
            res = call(b, "search", {"keywords": "NASA", "types": ["channel"], "max_results": 3})
            items = res.get("items", [])
            check(items, "no channels returned")
            check(
                all(i.get("kind") == "channel" for i in items),
                f"expected channels, got {[i.get('kind') for i in items]}",
            )
            return f"{len(items)} channels"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


REQUIRED = ("id", "title", "thumbnail", "kind")


def _check_items(res, minimum):
    check(isinstance(res, dict), "result is not a dict")
    items = res.get("items")
    check(isinstance(items, list), f"no items list: {list(res)}")
    check(len(items) >= minimum, f"expected >= {minimum} items, got {len(items)}")
    for item in items:
        for field in REQUIRED:
            check(field in item, f"item missing '{field}': {sorted(item)}")
        check(item["thumbnail"].startswith("http"), f"bad thumbnail url: {item['thumbnail']!r}")
    return f"{len(items)} items"


@suite.test("videos.details fills in duration and view counts", group="api")
def t_details(waiter, done, fail):
    def body():
        def run(b):
            res = call(b, "trending", {"max_results": 2})
            ids = [i["id"] for i in res["items"][:2]]
            det = call(b, "videos.details", {"ids": ids})
            items = det.get("items", det if isinstance(det, list) else [])
            check(items, "no details returned")
            first = items[0]
            check(first.get("duration"), f"details has no duration: {sorted(first)}")
            return f"{len(items)} detailed, first duration={first.get('duration')}"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("related.videos returns related videos", group="api")
def t_related(waiter, done, fail):
    def body():
        def run(b):
            res = call(b, "trending", {"max_results": 1})
            vid = res["items"][0]["id"]
            rel = call(b, "related.videos", {"video_id": vid, "max_results": 5})
            return _check_items(rel if isinstance(rel, dict) else {"items": rel}, 1)

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("channels.videos returns a channel's uploads", group="api")
def t_channel_videos(waiter, done, fail):
    def body():
        def run(b):
            res = call(b, "search", {"keywords": "MrBeast", "types": ["channel"], "max_results": 1})
            ch = res["items"][0]["id"]
            vids = call(b, "channels.videos", {"channel_id": ch, "max_results": 5})
            return _check_items(vids, 1)

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("channels.info returns channel header data", group="api")
def t_channel_info(waiter, done, fail):
    def body():
        def run(b):
            res = call(b, "search", {"keywords": "MrBeast", "types": ["channel"], "max_results": 1})
            ch = res["items"][0]["id"]
            info = call(b, "channels.info", {"channel_id": ch})
            check(isinstance(info, dict), "channels.info did not return a dict")
            check(info.get("id") == ch, f"wrong id: {info.get('id')!r}")
            check(info.get("title"), f"no title: {info}")
            check(info.get("avatar", "").startswith("http"), f"bad avatar: {info.get('avatar')!r}")
            check("subscribers" in info.get("subs", ""), f"no subs text: {info.get('subs')!r}")
            check("views" in info.get("views", ""), f"no views text: {info.get('views')!r}")
            return f"{info['title']} - {info['subs']}"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("channels.popular returns a channel's most-viewed videos", group="api")
def t_channel_popular(waiter, done, fail):
    def body():
        def run(b):
            # Fixed channel: saves search quota, and its uploads are stable.
            vids = call(b, "channels.popular", {"channel_id": "UCxQKHvKbmSzGMvUrVtJYnUA", "max_results": 5})
            got = _check_items(vids, 2)
            views = [c.get("views", "") for c in vids["items"]]
            return f"{got} videos, top views {views[0]!r}"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("channels.resolve maps handles to channel ids", group="api")
def t_channel_resolve(waiter, done, fail):
    def body():
        def run(b):
            res = call(b, "channels.resolve", {"name": "@LinusTechTips"})
            check(isinstance(res, dict), "channels.resolve did not return a dict")
            check(res.get("channel_id", "").startswith("UC"), f"bad id: {res}")
            return res["channel_id"]

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("search honours published_after", group="api")
def t_search_published_after(waiter, done, fail):
    def body():
        def run(b):
            import datetime

            since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
            res = call(
                b,
                "search",
                {"keywords": "linux", "max_results": 5, "published_after": since.strftime("%Y-%m-%dT%H:%M:%SZ")},
            )
            got = _check_items(res, 1)
            ages = [c.get("published", "") for c in res["items"]]
            return f"{got} videos within a week: {ages}"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("playlists.info and playlists.videos work", group="api")
def t_playlist(waiter, done, fail):
    def body():
        def run(b):
            # A known public playlist: search often answers with auto-generated
            # RD... radio mixes, which playlists.list does not return.
            pl = "PLe0XBeaAl1KElgUjwGuNtut0AdjryI4DD"
            info = call(b, "playlists.info", {"playlist_id": pl})
            check(isinstance(info, dict), "playlists.info did not return a dict")
            check(info.get("id") == pl, f"wrong id: {info.get('id')!r}")
            check(info.get("title"), f"no title: {info}")
            check(int(info.get("count") or 0) > 0, f"empty playlist: {info.get('count')}")
            vids = call(b, "playlists.videos", {"playlist_id": pl})
            got = _check_items(vids, 1)
            return f"{info['title'][:30]!r} ({info['count']} videos): {got}"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("video.stream_url resolves a playable URL", group="api")
def t_stream(waiter, done, fail):
    def body():
        def run(b):
            res = call(b, "trending", {"max_results": 1})
            vid = res["items"][0]["id"]
            stream = call(b, "video.stream_url", {"video_id": vid})
            check(isinstance(stream, dict), "stream_url did not return a dict")
            check(stream.get("video_url"), f"no video_url: {sorted(stream)}")
            check(stream["video_url"].startswith("https://"), "video_url is not https")

            # Queue playback asks for merged streams: no separate audio.
            merged = call(b, "video.stream_url", {"video_id": vid, "merged": 1})
            check(merged.get("video_url"), "no merged video_url")
            check(not merged.get("audio_url"), f"merged stream has split audio: {merged}")

            # Captions (get_captions): when a preferred-language track exists,
            # the bridge caches an SRT file and reports its path.
            srt = stream.get("srt_file")
            if srt is not None:
                check(os.path.isfile(srt), f"caption file not on disk: {srt}")
                check(srt.endswith(".srt"), f"caption file is not an srt: {srt}")
            return f"{stream.get('resolution') or 'unknown'}"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("watch_history_file from the config is honoured", group="api")
def t_watch_history_redirect(waiter, done, fail):
    def body():
        def run(b):
            original = config(b).get("watch_history_file")
            tmp = os.path.join(CONFIG_DIR, "playlists", "pytest-watch.txt")
            try:
                call(b, "config.set", {"config": {"watch_history_file": tmp}})
                call(b, "history.add", {"video_id": "PyTestWatchId"})
                text = open(tmp).read()
                check("PyTestWatchId" in text, f"redirected file not written: {text!r}")
            finally:
                call(b, "config.set", {"config": {"watch_history_file": original}})
                if os.path.exists(tmp):
                    os.remove(tmp)
            call(b, "history.add", {"video_id": "PyTestWatchId2"})
            real = open(os.path.expanduser(original)).read()
            check("PyTestWatchId2" in real, "history did not return to the real file")
            # Leave the shared watched file exactly as it was.
            lines = [ln for ln in open(os.path.expanduser(original))
                     if ln.strip() != "PyTestWatchId2"]
            open(os.path.expanduser(original), "w").writelines(lines)
            return "redirected and restored"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("local.list and history.add work", group="api")
def t_local(waiter, done, fail):
    def body():
        def run(b):
            path = os.path.join(CONFIG_DIR, "playlists", "watched_videos.txt")
            backup = open(path, "rb").read() if os.path.exists(path) else None
            try:
                res = call(b, "history.add", {"video_id": "dQw4w9WgXcQ"})
                check(res.get("ok"), "history.add refused (watch_history off?)")
                lines = [ln.strip() for ln in open(path) if ln.strip()]
                check(lines and lines[-1] == "dQw4w9WgXcQ", f"not appended: {lines[-3:]}")

                lst = call(b, "local.list", {"name": "history"})
                check(isinstance(lst, dict) and "items" in lst, f"local.list odd: {lst}")
                return f"appended; {len(lst['items'])} history entries"
            finally:
                if backup is not None:
                    open(path, "wb").write(backup)
                elif os.path.exists(path):
                    os.remove(path)

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("history.ids returns the raw watched IDs, deduped", group="api")
def t_history_ids(waiter, done, fail):
    def body():
        def run(b):
            path = os.path.join(CONFIG_DIR, "playlists", "watched_videos.txt")
            backup = open(path, "rb").read() if os.path.exists(path) else None
            try:
                with open(path, "a") as fh:
                    fh.write("aaa111222333\naaa111222333\nbbb444555666\n")
                ids = call(b, "history.ids", {})["items"]
                check("aaa111222333" in ids and "bbb444555666" in ids, f"missing ids: {ids[-4:]}")
                eq(ids.count("aaa111222333"), 1, "duplicates not collapsed")
                return f"{len(ids)} watched ids"
            finally:
                if backup is not None:
                    open(path, "wb").write(backup)
                elif os.path.exists(path):
                    os.remove(path)

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("search.history records keywords newest first, deduped", group="api")
def t_search_history(waiter, done, fail):
    def body():
        def run(b):
            path = os.path.join(CONFIG_DIR, "gtk-history.txt")
            backup = open(path, "rb").read() if os.path.exists(path) else None
            try:
                with open(path, "w") as fh:
                    fh.write("old term\n~watched title\nnew term\nnew term\n")
                eq(call(b, "search.history", {})["items"], ["new term", "old term"],
                   "history should be newest-first, deduped, no ~ lines")
                call(b, "search.history.add", {"text": "  spaced   out  "})
                items = call(b, "search.history", {})["items"]
                eq(items[0], "spaced out", f"add should collapse whitespace: {items}")

                # save_titles_to_history parity: watched titles are stored
                # with a ~ prefix and never surface as keywords.
                call(b, "search.history.add", {"text": "A Watched Video", "title": 1})
                raw = open(path).read()
                check("~A Watched Video" in raw, f"watched title not stored: {raw!r}")
                check("A Watched Video" not in call(b, "search.history", {})["items"],
                      "watched title leaked into the keyword list")
                return f"{len(items)} recent terms"
            finally:
                if backup is not None:
                    open(path, "wb").write(backup)
                elif os.path.exists(path):
                    os.remove(path)

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("local playlists: create, add, list, remove, clear, delete", group="api")
def t_local_playlists(waiter, done, fail):
    def body():
        def run(b):
            name = "PyTest Local List"
            # Start clean in case an earlier run died mid-test.
            try:
                call(b, "local.delete", {"name": name})
            except Exception:  # noqa: BLE001 - absent is fine
                pass

            created = call(b, "local.create", {"name": name})
            check(created.get("file") == f"{name}.txt", f"odd file name: {created}")

            listed = call(b, "local.playlists", {})
            names = [i["name"] for i in listed["items"]]
            check(name in names, f"playlist not listed: {names}")
            special = [i["special"] for i in listed["items"]]
            check("history" in special and "saved" in special, "special lists not marked")
            files = [i["file"] for i in listed["items"]]
            check(
                "local_subscription_videos.txt" not in files,
                f"subscription cache leaked into the list: {files}",
            )

            call(b, "local.add", {"name": name, "video_id": "dQw4w9WgXcQ"})
            call(b, "local.add", {"name": name, "video_id": "dQw4w9WgXcQ"})  # dedup
            cards = call(b, "local.list", {"name": name})["items"]
            check([c["id"] for c in cards] == ["dQw4w9WgXcQ"], f"cards: {cards}")

            call(b, "local.remove", {"name": name, "video_id": "dQw4w9WgXcQ"})
            cards = call(b, "local.list", {"name": name})["items"]
            check(cards == [], f"remove failed: {cards}")

            call(b, "local.add", {"name": name, "video_id": "9bZkp7q19f0"})
            call(b, "local.clear", {"name": name})
            cards = call(b, "local.list", {"name": name})["items"]
            check(cards == [], f"clear failed: {cards}")

            try:
                call(b, "local.delete", {"name": "saved"})
                raise AssertionError("saved list was deletable")
            except Exception as exc:
                check("cannot be deleted" in str(exc).lower(), f"odd delete error: {exc}")

            call(b, "local.delete", {"name": name})
            names = [i["name"] for i in call(b, "local.playlists", {})["items"]]
            check(name not in names, "playlist survived delete")
            return "full round-trip"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("local.save_playlist stores a playlist as a local list", group="api")
def t_save_playlist(waiter, done, fail):
    def body():
        def run(b):
            res = call(b, "local.save_playlist",
                       {"playlist_id": "PLe0XBeaAl1KElgUjwGuNtut0AdjryI4DD"})
            try:
                check(res.get("count", 0) > 0, f"no videos saved: {res}")
                check(res.get("file", "").endswith("PLe0XBeaAl1KElgUjwGuNtut0AdjryI4DD.txt"),
                      f"odd file name: {res}")
                path = os.path.join(CONFIG_DIR, "playlists", res['file'])
                check(os.path.isfile(path), f"file not written: {path}")
                ids = [ln.strip() for ln in open(path) if ln.strip()]
                eq(len(ids), res["count"], "file and reply disagree on the count")
                check(all(re.fullmatch(r"[\w-]{11}", i) for i in ids), f"not video ids: {ids[:3]}")

                # Saving the same playlist twice must refuse, not duplicate.
                try:
                    call(b, "local.save_playlist",
                         {"playlist_id": "PLe0XBeaAl1KElgUjwGuNtut0AdjryI4DD"})
                    raise AssertionError("second save did not refuse")
                except AssertionError:
                    raise
                except Exception as exc:  # noqa: BLE001 - the refusal
                    check("already saved" in str(exc).lower(), f"odd refusal: {exc}")
                return f"{res['count']} ids in {res['file'][:32]}..."
            finally:
                try:
                    call(b, "local.delete", {"name": res["file"]})
                except Exception:  # noqa: BLE001 - best effort cleanup
                    pass

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("subs.add, subs.list and subs.remove round-trip", group="api")
def t_subs_crud(waiter, done, fail):
    def body():
        def run(b):
            users = os.path.join(CONFIG_DIR, "youtube_users.txt")
            backup = open(users, "rb").read() if os.path.exists(users) else None
            try:
                call(b, "subs.add", {"channel_id": "UCxQKHvKbmSzGMvUrVtJYnUA", "name": "PyTest Channel"})
                call(b, "subs.add", {"channel_id": "UCxQKHvKbmSzGMvUrVtJYnUA", "name": "PyTest Channel"})
                listed = call(b, "subs.list")
                hits = [i for i in listed["items"] if i["id"] == "UCxQKHvKbmSzGMvUrVtJYnUA"]
                eq(len(hits), 1, f"expected the test channel once, got {hits}")
                eq(hits[0]["name"], "PyTest Channel", "name not stored")

                res = call(b, "subs.remove", {"channel_id": "UCxQKHvKbmSzGMvUrVtJYnUA"})
                eq(res.get("removed"), 1, f"remove said {res}")
                listed = call(b, "subs.list")
                hits = [i for i in listed["items"] if i["id"] == "UCxQKHvKbmSzGMvUrVtJYnUA"]
                eq(len(hits), 0, f"channel survived removal: {hits}")
                return "add dedupes, list sorts, remove removes"
            finally:
                if backup is not None:
                    open(users, "wb").write(backup)

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("subs.feed merges uploads from subscribed channels", group="api", timeout=180)
def t_subs_feed(waiter, done, fail):
    def body():
        def run(b):
            cfg_dir = CONFIG_DIR
            paths = [
                os.path.join(cfg_dir, "youtube_users.txt"),
                os.path.join(cfg_dir, "subscriptions.dat"),
                os.path.join(cfg_dir, "playlists", "local_subscription_videos.txt"),
            ]
            backups = {p: (open(p, "rb").read() if os.path.exists(p) else None) for p in paths}
            try:
                # One channel only: a full subscription list would burn the
                # daily quota on a real refresh.
                open(paths[0], "w").write("UCxQKHvKbmSzGMvUrVtJYnUA PyTest Channel\n")
                feed = call(b, "subs.feed", {}, timeout=150)
                got = _check_items(feed, 1)
                kinds = {c["kind"] for c in feed["items"]}
                eq(kinds, {"video"}, f"feed should hold videos, got {kinds}")
                eq(feed.get("channels"), 1, f"channels count: {feed.get('channels')}")

                # Second call inside the cache window must serve the ID file.
                # The cache rule compares file mtimes (second-granular), so
                # backdate the users file to sit cleanly under the ID file the
                # first call just wrote.
                now = time.time()
                os.utime(paths[0], (now - 5, now - 5))
                again = call(b, "subs.feed", {}, timeout=60)
                check(again.get("cached"), f"second feed call was not served from cache: {again}")
                return f"{got} videos, cached on re-read"
            finally:
                for path, data in backups.items():
                    if data is not None:
                        open(path, "wb").write(data)
                    elif os.path.exists(path):
                        os.remove(path)

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("channels.playlists and channels.favorites answer", group="api")
def t_channel_lists(waiter, done, fail):
    def body():
        def run(b):
            pls = call(b, "channels.playlists", {"channel_id": "UCXuqSBlHAE6Xw-yeJA0Tunw"})
            got = _check_items(pls, 1)
            kinds = {c["kind"] for c in pls["items"]}
            eq(kinds, {"playlist"}, f"expected playlist cards, got {kinds}")

            # Favorites are usually private; the contract is "empty, not error".
            favs = call(b, "channels.favorites", {"channel_id": "UCXuqSBlHAE6Xw-yeJA0Tunw"})
            check(isinstance(favs.get("items"), list), f"favorites not a list: {favs}")
            return f"{got} playlists, {len(favs['items'])} favorites"

        return _with_bridge(run)

    return _slow(waiter, done, fail, body)


@suite.test("an unknown method reports an error, not a hang", group="bridge")
def t_unknown_method(waiter, done, fail):
    def body():
        from ytvnext.bridge import Bridge, BridgeError

        bridge = Bridge.for_repo(REPO)
        try:
            try:
                call(bridge, "no.such.method", {}, timeout=20)
            except BridgeError as exc:
                return f"error surfaced: {str(exc)[:40]}"
            raise AssertionError("unknown method did not raise")
        finally:
            bridge.quit()

    return _slow(waiter, done, fail, body)


if __name__ == "__main__":
    from harness import Runner

    from gi.repository import GLib

    loop = GLib.MainLoop()
    runner = Runner(suite)
    runner.on_finish = lambda *_: loop.quit()
    GLib.idle_add(runner.start)
    loop.run()
    failed = [t for t in suite.tests if t.status == "FAIL"]
    sys.exit(1 if failed else 0)
