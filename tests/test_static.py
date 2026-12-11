"""Static checks that catch breakage without needing a window.

The installed GIR typelibs are older than the libraries they describe, so a
`Gtk.SomeThing` that reads fine can raise AttributeError at runtime. These tests
resolve every GI attribute and icon name mentioned in the source, and cross-check
the Python/Perl protocol, so that class of bug fails here instead of in the UI.
"""

from __future__ import annotations

import ast
import os
import re
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness import Suite, check  # noqa: E402

NEXT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(NEXT)
SRC = os.path.join(NEXT, "ytvnext")
BRIDGE = os.path.join(NEXT, "bridge", "ytv_bridge.pl")

MODULES = {
    "Adw": Adw,
    "Gdk": Gdk,
    "Gio": Gio,
    "GLib": GLib,
    "GObject": GObject,
    "Gtk": Gtk,
    "Pango": Pango,
}

# Keys that work without any code of our own: a GtkButton activates on space.
IMPLICIT = {"space"}

suite = Suite("static")


def strip_strings(text: str) -> str:
    """Blank out string literals so scans only see real code.

    Without this, a docstring that merely mentions `GLib.thing` is reported as a
    missing attribute, and quoted icon names would be picked up by code scans.
    """
    import io
    import tokenize

    lines = text.splitlines()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type != tokenize.STRING:
                continue
            (start_row, start_col), (end_row, end_col) = tok.start, tok.end
            if start_row == end_row:
                line = lines[start_row - 1]
                lines[start_row - 1] = line[:start_col] + '""' + line[end_col:]
            else:
                lines[start_row - 1] = lines[start_row - 1][:start_col] + '""'
                for row in range(start_row, end_row - 1):
                    lines[row] = ""
                lines[end_row - 1] = '""' + lines[end_row - 1][end_col:]
    except (tokenize.TokenError, IndentationError):
        return text
    return "\n".join(lines)


def python_sources():
    for root, _dirs, files in os.walk(SRC):
        if "__pycache__" in root:
            continue
        for name in sorted(files):
            if name.endswith(".py"):
                path = os.path.join(root, name)
                yield path, open(path, encoding="utf-8").read()


# -- GI attributes -----------------------------------------------------------


@suite.test("every Gtk/Adw/Gio attribute used in the source exists", group="gi")
def t_gi_attributes(waiter, done, fail):
    pattern = re.compile(r"\b(" + "|".join(MODULES) + r")\.([A-Za-z_][A-Za-z0-9_]*)")
    missing = []
    checked = 0

    for path, raw in python_sources():
        for lineno, line in enumerate(strip_strings(raw).splitlines(), start=1):
            if line.lstrip().startswith("#"):
                continue
            for module, attr in pattern.findall(line):
                checked += 1
                obj = MODULES[module]
                if not hasattr(obj, attr):
                    missing.append(f"{os.path.relpath(path, NEXT)}:{lineno} {module}.{attr}")

    check(not missing, f"{len(missing)} unknown GI attribute(s):\n      " + "\n      ".join(sorted(set(missing))))
    done(True, detail=f"{checked} references resolve")


# -- widget methods ----------------------------------------------------------


_SIGNALS_READY = set()


def _ensure_signals(cls):
    """True if `cls`' signals can be looked up.

    GI registers a widget class's signals when the type is first used, so a
    class nobody has instantiated yet reports none of them. One throwaway
    instance forces the registration; classes that cannot be built without
    arguments are left unchecked rather than reported wrongly.
    """
    if cls in _SIGNALS_READY:
        return True
    try:
        cls()
    except Exception:  # noqa: BLE001 - abstract or property-requiring class
        return False
    _SIGNALS_READY.add(cls)
    return True


class _WidgetMethodScope(ast.NodeVisitor):
    """Tracks `name = Gtk.SomeWidget(...)` and checks later `name.method`.

    The GI attribute test only sees `Module.attr`, so a call on a variable
    (`row.set_placeholder_text(...)`) slips straight through it and explodes at
    runtime instead. This closes that gap for the shapes that matter: a local
    variable or a `self.attribute` assigned a widget constructor in the same
    function, or anywhere in the same class.
    """

    def __init__(self, where, problems, shallow=False):
        self.where = where
        self.problems = problems
        self.shallow = shallow
        self.types = {}

    # -- scope bookkeeping ---------------------------------------------------

    def _class_of(self, node):
        if not isinstance(node, ast.Call):
            return None
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in MODULES
        ):
            cls = getattr(MODULES[func.value.id], func.attr, None)
            if isinstance(cls, type):
                return cls
        return None

    def _bind(self, target, cls):
        name = _dotted(target)
        if name is None:
            return
        if cls is None:
            self.types.pop(name, None)  # unknown now: stop guessing
        else:
            self.types[name] = cls

    def visit_Assign(self, node):
        cls = self._class_of(node.value)
        for target in node.targets:
            self._bind(target, cls)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        self._bind(node.target, self._class_of(node.value))
        self.generic_visit(node)

    def visit_Attribute(self, node):
        base = _dotted(node.value)
        cls = self.types.get(base) if base else None
        if cls is not None and not hasattr(cls, node.attr):
            self.problems.append(
                f"{self.where}:{node.lineno} {base} is a {cls.__name__}, "
                f"which has no '{node.attr}'"
            )
        self.generic_visit(node)

    def visit_Call(self, node):
        # `widget.connect("signal", ...)`: a wrong signal name is a silent
        # runtime crash (PyGObject raises TypeError at the connect call), so
        # check the name against the widget's registered signals.
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "connect"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            base = _dotted(func.value)
            cls = self.types.get(base) if base else None
            if cls is not None and _ensure_signals(cls):
                name = node.args[0].value
                # "notify::selected" and friends carry a detail after "::".
                signal = name.split("::", 1)[0]
                if not GObject.signal_lookup(signal, cls.__gtype__):
                    self.problems.append(
                        f"{self.where}:{node.lineno} {base} is a {cls.__name__}, "
                        f"which has no '{name}' signal"
                    )
        self.generic_visit(node)

    # A module-level pass only looks at module-level code: letting it wander into
    # functions would bind one function's `row` against another's uses.
    def visit_FunctionDef(self, node):
        if not self.shallow:
            self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        if not self.shallow:
            self.generic_visit(node)


def _dotted(node):
    """'self.row' for a chain of names and attributes, otherwise None."""
    parts = []
    while True:
        if isinstance(node, ast.Name):
            parts.append(node.id)
            return ".".join(reversed(parts))
        if isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        else:
            return None


def _scopes_for(tree):
    """(node, shallow) pairs: the module body, then each class, then each function.

    A class is one scope so `self.row = Gtk...` in `__init__` is known in every
    other method; functions nested in a class are covered by that class already.
    """
    scopes = [(tree, True)]
    inside_class = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            scopes.append((node, False))
            for inner in ast.walk(node):
                if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    inside_class.add(id(inner))

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and id(node) not in inside_class:
            scopes.append((node, False))

    return scopes


@suite.test("every widget method called in the source exists", group="gi")
def t_widget_methods(waiter, done, fail):
    """Also checks `widget.connect("signal")` names against the typelib."""
    problems = []
    checked = 0

    for path, text in python_sources():
        where = os.path.relpath(path, NEXT)
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:  # pragma: no cover - the import test catches this
            problems.append(f"{where}: {exc}")
            continue

        for node, shallow in _scopes_for(tree):
            visitor = _WidgetMethodScope(where, problems, shallow=shallow)
            visitor.visit(node)
            checked += len(visitor.types)

    check(
        not problems,
        f"{len(problems)} call(s) on widget methods that do not exist:\n      "
        + "\n      ".join(sorted(set(problems))),
    )
    done(True, detail=f"{checked} widget-typed bindings checked")


# -- icons -------------------------------------------------------------------

ICON_RE = re.compile(r"""["']([a-z0-9][a-z0-9]*(?:-[a-z0-9]+)*-symbolic)["']""")


@suite.test("every icon name in the source is in the theme", group="icons")
def t_icons_exist(waiter, done, fail):
    from gi.repository import Gdk

    theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
    names = set()
    for _path, text in python_sources():
        names.update(ICON_RE.findall(text))

    missing = sorted(n for n in names if not theme.has_icon(n))
    check(not missing, f"icons missing from the theme: {missing}")
    check(len(names) >= 10, f"only found {len(names)} icon names - the scan is probably broken")
    done(True, detail=f"{len(names)} icon names all present")


# -- stylesheet ---------------------------------------------------------------


@suite.test("the stylesheet parses without warnings", group="css")
def t_css(waiter, done, fail):
    path = os.path.join(SRC, "data", "style.css")
    text = open(path, encoding="utf-8").read()

    problems = []

    def handler(domain, severity, message, data):
        problems.append(f"[{severity}] {message.strip()}")

    ident = GLib.log_set_handler("Gtk-Css", GLib.LogLevelFlags.LEVEL_MASK, handler, None)
    try:
        provider = Gtk.CssProvider()
        provider.load_from_string(text)
    finally:
        GLib.log_remove_handler("Gtk-Css", ident)

    real = [p for p in problems if "no property named" in p or "does not exist" in p or "syntax" in p.lower()]
    check(not real, f"CSS problems: {real}")
    done(True, detail=f"{len(text.splitlines())} lines, {len(problems)} note(s)")


@suite.test("every CSS class the code adds is defined or a stock one", group="css")
def t_css_classes(waiter, done, fail):
    css = open(os.path.join(SRC, "data", "style.css"), encoding="utf-8").read()
    defined = set(re.findall(r"\.([a-z][a-z0-9-]*)", css))

    used = set()
    for _path, text in python_sources():
        used.update(re.findall(r'add_css_class\(["\']([^"\']+)["\']\)', text))

    # Stock libadwaita/GTK classes we lean on but do not define ourselves.
    stock = {
        "flat",
        "suggested-action",
        "destructive-action",
        "dim-label",
        "caption",
        "heading",
        "title-2",
        "title-3",
        "title-4",
        "body",
        "icon-button",
        "circular",
        "linked",
        "card",
        "boxed-list",
        "toolbar-view",
        "osd",
        "pill",
        "accent",
        "success",
        "warning",
        "error",
        "dim",
        "search",
        "navigable",
        "background",
        "view",
        "sidebar",
        "flat-button",
        "navigation-sidebar",
        "title-5",
    }
    unknown = sorted(n for n in used if not n.startswith("ytv-") and n not in defined and n not in stock)
    check(not unknown, f"css classes used but never defined: {unknown}")
    done(True, detail=f"{len(used)} classes used, {len(defined)} defined in style.css")


# -- protocol ----------------------------------------------------------------


@suite.test("every bridge method Python calls exists in the Perl bridge", group="protocol")
def t_protocol(waiter, done, fail):
    perl = open(BRIDGE, encoding="utf-8").read()
    provided = set(re.findall(r"^\s+'?([a-z][a-z0-9.]*)'? => sub", perl, re.MULTILINE))
    check(provided, "no dispatch table found in the bridge")

    called = set()
    for _path, text in python_sources():
        called.update(re.findall(r'call_async\(\s*["\']([a-z][a-z0-9.]*)["\']', text))
        called.update(re.findall(r'\.call\(\s*["\']([a-z][a-z0-9.]*)["\']', text))

    missing = sorted(called - provided)
    check(not missing, f"Python calls methods the bridge does not implement: {missing}")
    unused = sorted(provided - called)
    done(True, detail=f"{len(called)} called, all implemented; {len(unused)} bridge-only")


@suite.test("the bridge compiles", group="protocol")
def t_bridge_compiles(waiter, done, fail):
    import subprocess

    cmd = ["perl", "-c", BRIDGE]
    perl_lib = os.path.join(REPO, "lib")  # set when vendoring youtube-viewer's lib/
    if os.path.isdir(perl_lib):
        cmd = ["perl", "-I", perl_lib, "-c", BRIDGE]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    check(proc.returncode == 0, f"perl -c failed: {proc.stderr.strip()}")
    done(True, detail=proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "ok")


@suite.test("the package imports with no side effects", group="python")
def t_imports(waiter, done, fail):
    import importlib
    import pkgutil

    import ytvnext

    mods = [m.name for m in pkgutil.walk_packages(ytvnext.__path__, "ytvnext.")]
    for name in mods:
        importlib.import_module(name)
    done(True, detail=f"{len(mods) + 1} modules import cleanly")


@suite.test("no leftover debug hooks or TODO markers", group="python")
def t_hygiene(waiter, done, fail):
    offenders = []
    for path, text in python_sources():
        for lineno, line in enumerate(text.splitlines(), start=1):
            if re.search(r"\b(TODO|FIXME|XXX|breakpoint\(\)|print\()", line) and "print_usage" not in line:
                offenders.append(f"{os.path.relpath(path, NEXT)}:{lineno}: {line.strip()[:70]}")
    check(not offenders, "debug leftovers:\n      " + "\n      ".join(offenders))
    done(True, detail="clean")


@suite.test("every accelerator in the shortcuts window parses and is bound", group="shortcuts")
def t_accelerators(waiter, done, fail):
    """The shortcuts window is a promise; check the app actually keeps it."""
    from ytvnext.ui.shortcuts import ALL_ACCELERATORS

    # `accelerator_parse` returns (ok, key, mods).
    unparsed = [keys for keys in ALL_ACCELERATORS if not Gtk.accelerator_parse(keys)[0]]
    check(not unparsed, f"accelerators that do not parse: {unparsed}")

    app_text = open(os.path.join(SRC, "app.py"), encoding="utf-8").read()
    window_text = open(os.path.join(SRC, "ui", "window.py"), encoding="utf-8").read()
    cards_text = open(os.path.join(SRC, "ui", "cards.py"), encoding="utf-8").read()

    # Chords handled by a Gio action must be registered with an accelerator.
    registered = re.findall(r'set_accels_for_action\([^,]+,\s*\[([^\]]+)\]', app_text)
    bound = {a.strip().strip('"\'') for group in registered for a in group.split(",")}

    # Chords handled by a key controller must name their keysym somewhere, or be
    # one of the page jumps the window table declares.
    from ytvnext.ui.window import PAGE_SHORTCUTS

    keysyms = window_text + cards_text
    unbound = []
    for keys in ALL_ACCELERATORS:
        if keys in bound or keys in IMPLICIT or keys in PAGE_SHORTCUTS:
            continue
        token = keys.rsplit(">", 1)[-1]
        if f"KEY_{token}" not in keysyms:
            unbound.append(keys)
    check(not unbound, f"shown in the shortcuts window but not bound anywhere: {unbound}")

    # ...and the page jumps must agree in both directions with the window table.
    advertised = {k for k in ALL_ACCELERATORS if k.startswith("<alt>")}
    missing = sorted(set(PAGE_SHORTCUTS) - advertised)
    extra = sorted(advertised - set(PAGE_SHORTCUTS))
    check(not missing and not extra, f"page shortcuts drift: not shown {missing}, not bound {extra}")
    done(True, detail=f"{len(ALL_ACCELERATORS)} chords, {len(bound)} app-level accels registered")


@suite.test("browser import: cookie conversion", group="import")
def t_import_cookies(waiter, done, fail):
    from ytvnext import import_subs

    cookies = [
        {"domain": ".youtube.com", "name": "SAPISID", "value": "x", "secure": True, "expires": 123},
        {"domain": "www.youtube.com", "name": "SID", "value": "y", "secure": True, "expires": -1},
        {"domain": ".google.com", "name": "COMPASS", "value": "z", "secure": True, "expires": 5},
        {"domain": ".mail.google.com", "name": "SESSIONINFO", "value": "w", "expires": 5},
    ]
    lines = [ln for ln in import_subs.cookies_to_netscape(cookies).splitlines()
             if ln and not ln.startswith("#")]
    check(len(lines) == 2, f"only the youtube cookies may survive, got {len(lines)}")
    check(all(ln.split("\t")[0].startswith(".") for ln in lines),
          "Netscape domains must start with a dot (yt-dlp's parser)")
    check(all(len(ln.split("\t")) == 7 for ln in lines), "not Netscape-shaped")
    session = [ln for ln in lines if ln.split("\t")[5] == "SID"][0]
    check(session.split("\t")[4] == "0", "a session cookie must carry expiry 0, not -1")
    done(True, detail="2 of 4 cookies kept, dotted domains, session expiry fixed")


@suite.test("browser import: merging channels", group="import")
def t_import_merge(waiter, done, fail):
    import tempfile

    from ytvnext import import_subs

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "youtube_users.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("UCxQKHvKbmSzGMvUrVtJnUA Existing Channel\n# a comment\n")
        added, total = import_subs.merge_channels(
            [("UCxQKHvKbmSzGMvUrVtJnUA", "Existing Channel"),
             ("UC9PBzalIcEQCsiIkq36PyUA", "Digital Foundry")], path)
        check(added == 1 and total == 2, f"added={added} total={total}")
        text = open(path, encoding="utf-8").read()
        check("Digital Foundry" in text, "new channel missing")
        check("# a comment" in text, "merge destroyed a comment line")
        added2, total2 = import_subs.merge_channels(
            [("UC9PBzalIcEQCsiIkq36PyUA", "Digital Foundry")], path)
        check(added2 == 0 and total2 == 2, "re-importing must be a no-op")
    done(True, detail="dedupes by channel id, keeps comments")


@suite.test("browser import: devtools discovery", group="import")
def t_import_devtools(waiter, done, fail):
    import tempfile

    from ytvnext import import_subs

    with tempfile.TemporaryDirectory() as d:
        port_file = os.path.join(d, "chromium", "DevToolsActivePort")
        os.makedirs(os.path.dirname(port_file))
        with open(port_file, "w", encoding="ascii") as fh:
            fh.write("41235\n/devtools/browser/abc-123\n")
        found = import_subs.find_devtools([port_file])
        check(found == (41235, "/devtools/browser/abc-123"), f"got {found}")
        with open(port_file, "w", encoding="ascii") as fh:
            fh.write("junk\n")
        check(import_subs.find_devtools([port_file]) is None,
              "a junk port file must be ignored, not crash")
        check(import_subs.find_devtools([os.path.join(d, "nope")]) is None,
              "missing port file must return None")
    done(True, detail="reads port + websocket path, ignores junk")


@suite.test("browser import: the subscriptions page offers it", group="import")
def t_import_ui(waiter, done, fail):
    text = open(os.path.join(SRC, "ui", "pages.py"), encoding="utf-8").read()
    check("Import from Browser" in text, "no Import from Browser button")
    check("import_from_browser" in text, "the button is not wired to import_subs")
    done(True)


@suite.test("subscriptions refresh bypasses the feed cache", group="import")
def t_subs_force_refresh(waiter, done, fail):
    pages = open(os.path.join(SRC, "ui", "pages.py"), encoding="utf-8").read()
    bridge = open(BRIDGE, encoding="utf-8").read()
    check("_force_next" in pages and '"force"' in pages.replace("'", '"'),
          "subscription refresh does not ask the bridge to bypass its cache")
    check("$args->{force}" in bridge, "the bridge feed cache cannot be forced")
    check("_dispatch_results" in pages,
          "a refresh during an in-flight fetch is not generation-guarded")
    done(True, detail="imported channels show without restarting the app")


@suite.test("the embedded player sizes its framebuffer by the scale factor", group="player")
def t_embed_scale(waiter, done, fail):
    text = open(os.path.join(SRC, "mpv_embed.py"), encoding="utf-8").read()
    check("get_scale_factor()" in text,
          "mpv is told the logical size, so on a 2x display the video "
          "would only fill a quarter of the viewer")
    done(True)


@suite.test("stream URLs resolve with one yt-dlp run, not two", group="player")
def t_stream_url_fast(waiter, done, fail):
    bridge = open(BRIDGE, encoding="utf-8").read()
    check("sub streaming_urls_fast" in bridge, "no fast stream resolution in the bridge")
    check("'--all-formats'" not in bridge,
          "the slow --all-formats yt-dlp invocation is back (17s x2 per play)")
    check("get_streaming_urls($video_id)" in bridge,
          "the upstream fallback path is gone -- odd videos would have no fallback")
    done(True, detail="one plain yt-dlp run (~6s) replaces the double --all-formats spawn")


@suite.test("hide Shorts is wired from preference to grid", group="browse")
def t_hide_shorts(waiter, done, fail):
    settings = open(os.path.join(SRC, "settings.py"), encoding="utf-8").read()
    prefs = open(os.path.join(SRC, "ui", "preferences.py"), encoding="utf-8").read()
    results = open(os.path.join(SRC, "ui", "results.py"), encoding="utf-8").read()
    pages = open(os.path.join(SRC, "ui", "pages.py"), encoding="utf-8").read()
    check('"hide_shorts"' in settings, "no hide_shorts default")
    check('"hide_shorts"' in prefs, "no preference switch for hiding Shorts")
    check("filter_shorts" in results, "the grid cannot filter Shorts")
    check(pages.count("grid.filter_shorts = True") >= 2,
          "search and subscriptions grids do not opt in to the Shorts filter")
    done(True)


if __name__ == "__main__":
    from harness import Runner

    loop = GLib.MainLoop()
    runner = Runner(suite)
    runner.on_finish = lambda *_: loop.quit()
    GLib.idle_add(runner.start)
    loop.run()
    sys.exit(1 if any(t.status == "FAIL" for t in suite.tests) else 0)
