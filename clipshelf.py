#!/usr/bin/env python3
"""
clipshelf — a clipboard history manager for Linux (GNOME / X11), written from scratch.

Uses only what ships with a stock Ubuntu/Fedora GNOME desktop:
Python 3 standard library, GTK3 via PyGObject, and libX11/libXtst through ctypes.
Nothing to pip- or apt-install.

Usage:
    clipshelf install        install to ~/.local/bin, autostart at login, bind Super+V
    clipshelf show           open/close the picker (this is what Super+V runs)
    clipshelf add [TEXT]     save a pinned snippet (reads stdin if TEXT is "-" or omitted)
    clipshelf list           print the history
    clipshelf clear          clear unpinned history
    clipshelf daemon         run the background watcher (started automatically)
    clipshelf quit           stop the background watcher
    clipshelf uninstall      remove the shortcut, autostart and launcher
    clipshelf --version      print the version

Picker keys:
    type to search · ↑/↓ move · Enter paste · Shift+Enter copy only
    Alt+1..9 quick paste · Ctrl+P pin · Ctrl+E edit · Ctrl+N new snippet
    Del remove (when search is empty) · Tab switch filter · Esc close
"""

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import uuid

APP = "clipshelf"
__version__ = "1.0.0"
HOME = os.path.expanduser("~")
_override = os.environ.get("CLIPSHELF_HOME")  # handy for testing: keeps everything in one folder
DATA_DIR = _override or os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local/share"), APP)
CONF_DIR = _override or os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), APP)
RUN_DIR = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
HIST_FILE = os.path.join(DATA_DIR, "history.json")
IMG_DIR = os.path.join(DATA_DIR, "images")
CONF_FILE = os.path.join(CONF_DIR, "config.json")
LOG_FILE = os.path.join(DATA_DIR, "clipshelf.log")
_tag = f"{os.getuid()}" + (f"-{hashlib.sha1(_override.encode()).hexdigest()[:8]}" if _override else "")
SOCK_PATH = os.path.join(RUN_DIR, f"{APP}-{_tag}.sock")  # short path: AF_UNIX caps at 108 bytes
LOCK_PATH = os.path.join(RUN_DIR, f"{APP}-{_tag}.lock")

DEFAULTS = {
    "max_items": 200,          # unpinned entries to keep (pinned are never trimmed)
    "paste_on_select": True,   # Enter pastes into the app you were in, like Win+V
    "capture_images": True,
    "position": "pointer",     # "pointer" (open next to the mouse) or "center"
    "theme": "auto",           # "auto", "dark" or "light"
    "width": 440,
    "height": 560,
    "shortcut": "<Super>v",
}

MAX_TEXT = 5_000_000


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONF_FILE) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        save_config(cfg)
    except Exception as e:
        log("config error, using defaults:", e)
    return cfg


def save_config(cfg):
    os.makedirs(CONF_DIR, exist_ok=True)
    with open(CONF_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


def human_ago(ts):
    d = max(0, time.time() - ts)
    if d < 45:
        return "just now"
    if d < 3600:
        return f"{max(1, int(d // 60))}m ago"
    if d < 86400:
        return f"{int(d // 3600)}h ago"
    if d < 7 * 86400:
        return f"{int(d // 86400)}d ago"
    return time.strftime("%b %d", time.localtime(ts))


# ─────────────────────────────────────────────────────────────── storage ──

class Store:
    """History kept newest-first in a JSON file; images live as PNGs beside it."""

    def __init__(self, cfg, scheduler=None):
        self.cfg = cfg
        self.items = []
        self.on_change = None
        self._scheduler = scheduler  # fn(ms, callback) for debounced saves
        self._save_pending = False
        os.makedirs(IMG_DIR, exist_ok=True)
        os.chmod(DATA_DIR, 0o700)  # history can contain secrets
        self.load()

    def load(self):
        try:
            with open(HIST_FILE) as f:
                data = json.load(f)
            self.items = [i for i in data.get("items", []) if i.get("kind") in ("text", "image")]
        except FileNotFoundError:
            pass
        except Exception as e:
            log("history unreadable, starting fresh:", e)
            shutil.copy(HIST_FILE, HIST_FILE + ".broken")

    def save_now(self):
        self._save_pending = False
        tmp = HIST_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"version": 1, "items": self.items}, f, ensure_ascii=False)
        os.replace(tmp, HIST_FILE)
        return False

    def _changed(self):
        if self._scheduler:
            if not self._save_pending:
                self._save_pending = True
                self._scheduler(400, self.save_now)
        else:
            self.save_now()
        if self.on_change:
            self.on_change()

    # queries
    def get(self, item_id):
        return next((i for i in self.items if i["id"] == item_id), None)

    def ordered(self):
        return [i for i in self.items if i.get("pinned")] + [i for i in self.items if not i.get("pinned")]

    # mutations
    def add_text(self, text, pinned=False):
        if not text or not text.strip() or len(text) > MAX_TEXT:
            return None
        h = "t:" + hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()
        return self._insert({"kind": "text", "text": text}, h, pinned)

    def add_image_png(self, png, width, height):
        digest = hashlib.sha1(png).hexdigest()
        fname = digest + ".png"
        path = os.path.join(IMG_DIR, fname)
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.write(png)
        return self._insert({"kind": "image", "image": fname, "w": width, "h": height}, "i:" + digest, False)

    def _insert(self, fields, h, pinned):
        idx = next((n for n, i in enumerate(self.items) if i["hash"] == h), None)
        if idx is not None:
            item = self.items.pop(idx)
            item["pinned"] = item.get("pinned") or pinned
        else:
            item = {"id": uuid.uuid4().hex[:12], "hash": h, "pinned": pinned, **fields}
        item["time"] = time.time()
        self.items.insert(0, item)
        self._trim()
        self._changed()
        return item

    def touch(self, item_id):
        item = self.get(item_id)
        if item:
            self.items.remove(item)
            item["time"] = time.time()
            self.items.insert(0, item)
            self._changed()

    def toggle_pin(self, item_id):
        item = self.get(item_id)
        if item:
            item["pinned"] = not item.get("pinned")
            self._trim()
            self._changed()

    def update_text(self, item_id, text):
        item = self.get(item_id)
        if not item or item["kind"] != "text" or not text.strip():
            return item
        h = "t:" + hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()
        dupe = next((i for i in self.items if i["hash"] == h and i is not item), None)
        if dupe:  # editing into an existing entry merges the two
            item["pinned"] = item.get("pinned") or dupe.get("pinned")
            self.items.remove(dupe)
        item.update(text=text, hash=h)
        self._changed()
        return item

    def remove(self, item_id):
        self.items = [i for i in self.items if i["id"] != item_id]
        self._cleanup_images()
        self._changed()

    def clear(self, keep_pinned=True):
        self.items = [i for i in self.items if keep_pinned and i.get("pinned")]
        self._cleanup_images()
        self._changed()

    def _trim(self):
        limit = int(self.cfg.get("max_items", 200))
        unpinned = [i for i in self.items if not i.get("pinned")]
        if len(unpinned) > limit:
            drop = {i["id"] for i in unpinned[limit:]}
            self.items = [i for i in self.items if i["id"] not in drop]
            self._cleanup_images()

    def _cleanup_images(self):
        used = {i["image"] for i in self.items if i["kind"] == "image"}
        for f in os.listdir(IMG_DIR):
            if f.endswith(".png") and f not in used:
                try:
                    os.remove(os.path.join(IMG_DIR, f))
                except OSError:
                    pass


# ──────────────────────────────────────────────────── client <-> daemon ──

def client_send(req, timeout=2.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(SOCK_PATH)
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(1 << 16)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf) if buf else None
    finally:
        s.close()


def daemon_alive():
    try:
        return bool(client_send({"cmd": "ping"}, timeout=0.5))
    except OSError:
        return False


def spawn_daemon(show=False):
    os.makedirs(DATA_DIR, exist_ok=True)
    logf = open(LOG_FILE, "a")
    args = [sys.executable, os.path.abspath(__file__), "daemon"] + (["--show"] if show else [])
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                     start_new_session=True, close_fds=True)


def import_gi():
    """Import PyGObject. Inside a pipx/venv install, fall back to the system's copy."""
    try:
        import gi
        return gi
    except ImportError:
        pass
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    for path in ("/usr/lib/python3/dist-packages", f"/usr/lib/{ver}/site-packages",
                 f"/usr/lib64/{ver}/site-packages", f"/usr/local/lib/{ver}/dist-packages"):
        if os.path.isdir(os.path.join(path, "gi")) and path not in sys.path:
            sys.path.append(path)
    try:
        import gi
        return gi
    except ImportError:
        sys.exit("clipshelf needs GTK 3 for Python (PyGObject). Install it with your package manager:\n"
                 "  Debian/Ubuntu:  sudo apt install python3-gi gir1.2-gtk-3.0\n"
                 "  Fedora:         sudo dnf install python3-gobject gtk3\n"
                 "  Arch:           sudo pacman -S python-gobject gtk3")


ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#6d8bff"/><stop offset="1" stop-color="#b56cf0"/>
    </linearGradient>
  </defs>
  <rect x="8" y="8" width="112" height="112" rx="26" fill="url(#bg)"/>
  <rect x="33" y="27" width="62" height="79" rx="11" fill="#ffffff" fill-opacity="0.96"/>
  <rect x="48" y="19" width="32" height="16" rx="6" fill="#1e2242"/>
  <rect x="44" y="48" width="40" height="7" rx="3.5" fill="#6d8bff"/>
  <rect x="44" y="62" width="31" height="7" rx="3.5" fill="#a3acd9"/>
  <rect x="44" y="76" width="36" height="7" rx="3.5" fill="#a3acd9"/>
  <rect x="44" y="90" width="22" height="7" rx="3.5" fill="#cdd2ea"/>
</svg>
"""


# ════════════════════════════════════════════════════════════ daemon/UI ══

def run_daemon(show_now=False):
    os.makedirs(RUN_DIR, exist_ok=True)
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # another daemon is running or starting up; hand the request to it
        if show_now:
            for _ in range(20):
                try:
                    client_send({"cmd": "show"})
                    break
                except OSError:
                    time.sleep(0.1)
        return

    import ctypes
    import signal
    gi = import_gi()
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkX11", "3.0")
    from gi.repository import Gdk, GdkPixbuf, GdkX11, Gio, GLib, Gtk, Pango

    if not isinstance(Gdk.Display.get_default(), GdkX11.X11Display):
        log("warning: not an X11 session; history capture and auto-paste may be limited")

    # ───────────────────────────────────── raw Xlib (active window, paste) ──
    class XClassHint(ctypes.Structure):
        _fields_ = [("res_name", ctypes.c_void_p), ("res_class", ctypes.c_void_p)]

    class X11:
        TERMINALS = ("gnome-terminal", "kgx", "ptyxis", "tilix", "terminator", "kitty", "alacritty",
                     "wezterm", "konsole", "xfce4-terminal", "foot", "guake", "tilda", "terminology",
                     "lxterminal", "mate-terminal", "qterminal", "sakura", "blackbox", "xterm", "urxvt",
                     "rxvt", "st-256color", "ghostty", "contour", "termite", "tabby", "hyper", "warp")

        def __init__(self):
            self.dpy = None
            try:
                self.X = X = ctypes.CDLL("libX11.so.6")
                self.T = T = ctypes.CDLL("libXtst.so.6")
            except OSError as e:
                log("auto-paste disabled:", e)
                return
            vp, ul = ctypes.c_void_p, ctypes.c_ulong
            X.XOpenDisplay.restype, X.XOpenDisplay.argtypes = vp, [ctypes.c_char_p]
            X.XDefaultRootWindow.restype, X.XDefaultRootWindow.argtypes = ul, [vp]
            X.XInternAtom.restype, X.XInternAtom.argtypes = ul, [vp, ctypes.c_char_p, ctypes.c_int]
            X.XGetWindowProperty.argtypes = [vp, ul, ul, ctypes.c_long, ctypes.c_long, ctypes.c_int, ul,
                                             ctypes.POINTER(ul), ctypes.POINTER(ctypes.c_int),
                                             ctypes.POINTER(ul), ctypes.POINTER(ul), ctypes.POINTER(vp)]
            X.XGetClassHint.argtypes = [vp, ul, ctypes.POINTER(XClassHint)]
            X.XFree.argtypes = [vp]
            X.XStringToKeysym.restype, X.XStringToKeysym.argtypes = ul, [ctypes.c_char_p]
            X.XKeysymToKeycode.restype, X.XKeysymToKeycode.argtypes = ctypes.c_ubyte, [vp, ul]
            X.XQueryKeymap.argtypes = [vp, ctypes.c_char * 32]
            X.XFlush.argtypes = [vp]
            T.XTestFakeKeyEvent.argtypes = [vp, ctypes.c_uint, ctypes.c_int, ul]

            self.dpy = X.XOpenDisplay(None)
            if not self.dpy:
                return
            self.root = X.XDefaultRootWindow(self.dpy)
            self.net_active = X.XInternAtom(self.dpy, b"_NET_ACTIVE_WINDOW", False)

            # Swallow X errors on *our* connection (e.g. a window vanished), pass the rest to GDK.
            HANDLER = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
            X.XSetErrorHandler.restype, X.XSetErrorHandler.argtypes = ctypes.c_void_p, [HANDLER]
            self._prev = None

            def on_error(display, event):
                if display == self.dpy or not self._prev:
                    return 0
                return self._prev(display, event)

            self._handler = HANDLER(on_error)
            prev = X.XSetErrorHandler(self._handler)
            self._prev = HANDLER(prev) if prev else None

        def keycode(self, name):
            return self.X.XKeysymToKeycode(self.dpy, self.X.XStringToKeysym(name.encode()))

        def active_class(self):
            """WM_CLASS of the focused window, e.g. 'gnome-terminal-server.gnome-terminal-server'."""
            if not self.dpy:
                return ""
            X, ul = self.X, ctypes.c_ulong
            atype, fmt, n, after, prop = ul(), ctypes.c_int(), ul(), ul(), ctypes.c_void_p()
            st = X.XGetWindowProperty(self.dpy, self.root, self.net_active, 0, 1, False, 33,  # XA_WINDOW
                                      ctypes.byref(atype), ctypes.byref(fmt), ctypes.byref(n),
                                      ctypes.byref(after), ctypes.byref(prop))
            if st != 0 or not prop.value:
                return ""
            win = ctypes.cast(prop, ctypes.POINTER(ul))[0] if n.value else 0
            X.XFree(prop)
            if not win:
                return ""
            hint = XClassHint()
            if not X.XGetClassHint(self.dpy, win, ctypes.byref(hint)):
                return ""
            parts = []
            for p in (hint.res_name, hint.res_class):
                if p:
                    parts.append(ctypes.string_at(p).decode(errors="replace"))
                    X.XFree(p)
            return ".".join(parts).lower()

        def paste(self, target_class=""):
            if not self.dpy:
                return False
            # let go of modifiers the user may still be holding (Alt from Alt+1, Super from Super+V)
            km = (ctypes.c_char * 32)()
            self.X.XQueryKeymap(self.dpy, km)
            bits = km.raw
            for ks in ("Super_L", "Super_R", "Alt_L", "Alt_R", "Shift_L", "Shift_R",
                       "Control_R", "Meta_L", "ISO_Level3_Shift"):
                kc = self.keycode(ks)
                if kc and (bits[kc // 8] >> (kc % 8)) & 1:
                    self.T.XTestFakeKeyEvent(self.dpy, kc, False, 0)
            is_term = any(t in target_class for t in self.TERMINALS)
            names = ["Control_L"] + (["Shift_L"] if is_term else []) + ["v"]
            kcs = [self.keycode(k) for k in names]
            for kc in kcs:
                self.T.XTestFakeKeyEvent(self.dpy, kc, True, 0)
            for kc in reversed(kcs):
                self.T.XTestFakeKeyEvent(self.dpy, kc, False, 0)
            self.X.XFlush(self.dpy)
            return False

    # ──────────────────────────────────────────────────────────── theme ──
    PALETTES = {
        "dark": dict(bg="rgba(26,27,32,0.97)", fg="#ececf1", dim="#9394a1", card="rgba(255,255,255,0.045)",
                     hover="rgba(255,255,255,0.085)", sel="rgba(124,156,255,0.20)", accent="#8aa6ff",
                     on_accent="#0e1222", border="rgba(255,255,255,0.09)", input="rgba(255,255,255,0.06)",
                     danger="#ff7b7b"),
        "light": dict(bg="rgba(249,249,251,0.98)", fg="#1c1c22", dim="#6c6d78", card="rgba(0,0,0,0.035)",
                      hover="rgba(0,0,0,0.065)", sel="rgba(59,100,240,0.12)", accent="#3b64f0",
                      on_accent="#ffffff", border="rgba(0,0,0,0.10)", input="rgba(0,0,0,0.045)",
                      danger="#d4343a"),
    }
    CSS = """
    #clipshelf { background-color: transparent; }
    #cm-root { background-color: @cm_bg; border-radius: 14px; border: 1px solid @cm_border; }
    #cm-root.shadow { box-shadow: 0 10px 28px rgba(0,0,0,0.38); }
    #cm-root label { color: @cm_fg; }
    .cm-title { font-weight: 800; font-size: 15px; }
    .cm-meta, .cm-hint { color: @cm_dim; font-size: 11px; }
    .cm-hint { margin: 6px 16px 10px 16px; }
    .cm-header { color: @cm_dim; font-size: 10.5px; font-weight: 800; letter-spacing: 1px;
                 margin: 10px 20px 3px 20px; }
    #cm-search { margin: 4px 14px 8px 14px; border-radius: 10px; min-height: 34px; background-color: @cm_input;
                 background-image: none; color: @cm_fg; border: 1px solid @cm_border; box-shadow: none; }
    #cm-search:focus { border-color: @cm_accent; }
    #cm-search image { color: @cm_dim; }
    button.cm-tool, button.cm-chip, button.cm-action, button.cm-btn {
        background-image: none; box-shadow: none; text-shadow: none; -gtk-icon-shadow: none; }
    button.cm-tool { background-color: transparent; border: none; border-radius: 8px; padding: 4px;
                     min-width: 28px; min-height: 28px; color: @cm_dim; }
    button.cm-tool:hover { background-color: @cm_hover; color: @cm_fg; }
    button.cm-tool.armed { background-color: @cm_danger; color: @cm_bg; }
    button.cm-tool.armed label { color: @cm_bg; font-weight: 700; }
    button.cm-chip { border-radius: 999px; padding: 1px 12px; min-height: 24px; background-color: transparent;
                     border: 1px solid @cm_border; }
    button.cm-chip label { color: @cm_dim; font-size: 12px; }
    button.cm-chip:hover { background-color: @cm_hover; }
    button.cm-chip:checked { background-color: @cm_accent; border-color: @cm_accent; }
    button.cm-chip:checked label { color: @cm_on_accent; font-weight: 700; }
    list, list row { background-color: transparent; }
    row.cm-entry { background-color: @cm_card; border-radius: 10px; margin: 3px 12px; padding: 9px 8px 9px 12px;
                   border: 1px solid transparent; transition: background-color 120ms ease, border-color 120ms ease; }
    row.cm-entry:hover { background-color: @cm_hover; }
    row.cm-entry:selected { background-color: @cm_sel; border-color: @cm_accent; }
    row.cm-entry:selected label { color: @cm_fg; }
    row.cm-entry:selected .cm-meta { color: @cm_dim; }
    .cm-mono { font-family: monospace; }
    .cm-link { color: @cm_accent; }
    row.cm-entry:selected .cm-link { color: @cm_accent; }
    button.cm-action { background-color: transparent; border: none; border-radius: 7px; padding: 3px;
                       min-width: 24px; min-height: 24px; color: @cm_dim; opacity: 0.45; }
    row.cm-entry:hover button.cm-action, row.cm-entry:selected button.cm-action { opacity: 1; }
    button.cm-action:hover { background-color: @cm_hover; color: @cm_fg; }
    button.cm-action.on { opacity: 1; color: @cm_accent; }
    .cm-thumb { border-radius: 6px; }
    .cm-empty { color: @cm_dim; margin: 40px 24px; }
    .cm-badge { color: @cm_dim; font-size: 10px; font-weight: 700; }
    #cm-editor { margin: 4px 14px; border-radius: 10px; border: 1px solid @cm_border; background-color: @cm_input; }
    #cm-editor textview, #cm-editor textview text { background-color: transparent; color: @cm_fg; }
    #cm-editor textview { padding: 10px; font-family: monospace; }
    button.cm-btn { border-radius: 9px; padding: 5px 16px; border: 1px solid @cm_border; background-color: @cm_card; }
    button.cm-btn label { color: @cm_fg; }
    button.cm-btn:hover { background-color: @cm_hover; }
    button.cm-btn.primary { background-color: @cm_accent; border-color: @cm_accent; }
    button.cm-btn.primary label { color: @cm_on_accent; font-weight: 700; }
    scrollbar slider { min-width: 5px; border-radius: 99px; }
    """

    def pick_theme(cfg):
        if cfg.get("theme") in PALETTES:
            return cfg["theme"]
        src = Gio.SettingsSchemaSource.get_default()
        if src and src.lookup("org.gnome.desktop.interface", True):
            gs = Gio.Settings.new("org.gnome.desktop.interface")
            keys = gs.props.settings_schema.list_keys()
            if "color-scheme" in keys and gs.get_string("color-scheme") == "prefer-dark":
                return "dark"
            if "gtk-theme" in keys and gs.get_string("gtk-theme").lower().endswith("dark"):
                return "dark"
            if "color-scheme" in keys and gs.get_string("color-scheme") == "prefer-light":
                return "light"
        return "dark" if Gtk.Settings.get_default().props.gtk_application_prefer_dark_theme else "light"

    def apply_css(theme):
        pal = PALETTES[theme]
        defs = "".join(f"@define-color cm_{k} {v};\n" for k, v in pal.items())
        prov = Gtk.CssProvider()
        prov.load_from_data((defs + CSS).encode())
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), prov,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 10)

    COLOR_RE = re.compile(r"^\s*(#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})|rgba?\([\d\s.,%]+\))\s*$")
    URL_RE = re.compile(r"^\s*(https?|ftp)://\S+\s*$")

    def icon_button(icon, tooltip, css, cb):
        b = Gtk.Button.new_from_icon_name(icon, Gtk.IconSize.MENU)
        b.set_relief(Gtk.ReliefStyle.NONE)
        b.set_can_focus(False)
        b.set_tooltip_text(tooltip)
        b.get_style_context().add_class(css)
        b.set_valign(Gtk.Align.START)
        b.connect("clicked", lambda *_: cb())
        return b

    # ─────────────────────────────────────────────────────────── picker ──
    class Picker(Gtk.Window):
        FILTERS = ("all", "pinned", "text", "images")

        def __init__(self, daemon):
            super().__init__(title="Clipboard")
            self.d, self.store, self.cfg = daemon, daemon.store, daemon.cfg
            self.dirty = True
            self.query = ""
            self.filter_mode = "all"
            self.prev_class = ""
            self.editing = None
            self._had_focus = False
            self._clear_armed = 0
            self._thumbs = {}
            self._chip_guard = False

            self.set_name("clipshelf")
            self.set_decorated(False)
            self.set_resizable(False)
            self.set_keep_above(True)
            self.set_skip_taskbar_hint(True)
            self.set_skip_pager_hint(True)
            self.set_type_hint(Gdk.WindowTypeHint.DIALOG)
            self.set_size_request(int(self.cfg["width"]), int(self.cfg["height"]))
            screen = self.get_screen()
            composited = bool(screen.get_rgba_visual() and screen.is_composited())
            if composited:
                self.set_visual(screen.get_rgba_visual())
                self.set_app_paintable(True)

            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            root.set_name("cm-root")
            if composited:
                root.get_style_context().add_class("shadow")
                for side in ("top", "bottom", "start", "end"):
                    getattr(root, f"set_margin_{side}")(14)
            self.add(root)

            # header
            head = Gtk.Box(spacing=2, margin_top=10, margin_start=18, margin_end=10)
            title = Gtk.Label(label="Clipboard", xalign=0)
            title.get_style_context().add_class("cm-title")
            head.pack_start(title, True, True, 0)
            head.pack_start(icon_button("list-add-symbolic", "New snippet  (Ctrl+N)", "cm-tool",
                                        lambda: self.open_editor(None)), False, False, 0)
            self.clear_btn = Gtk.Button()
            self.clear_btn.set_can_focus(False)
            self.clear_btn.set_relief(Gtk.ReliefStyle.NONE)
            self.clear_btn.get_style_context().add_class("cm-tool")
            self.clear_btn.set_tooltip_text("Clear history (keeps pinned)")
            self.clear_btn.connect("clicked", lambda *_: self.on_clear())
            self._clear_icon()
            head.pack_start(self.clear_btn, False, False, 0)
            head.pack_start(icon_button("window-close-symbolic", "Close  (Esc)", "cm-tool",
                                        self.hide_picker), False, False, 0)
            root.pack_start(head, False, False, 4)

            # search
            self.search = Gtk.SearchEntry(placeholder_text="Search your clipboard…")
            self.search.set_name("cm-search")
            self.search.connect("search-changed", self.on_search)
            root.pack_start(self.search, False, False, 0)

            # filter chips
            chips = Gtk.Box(spacing=6, margin_start=14, margin_end=14, margin_bottom=6)
            self.chips = {}
            for key, label in zip(self.FILTERS, ("All", "Pinned", "Text", "Images")):
                b = Gtk.ToggleButton(label=label)
                b.set_can_focus(False)
                b.get_style_context().add_class("cm-chip")
                if key == "all":
                    b.set_active(True)
                b.connect("toggled", self.on_chip, key)
                chips.pack_start(b, False, False, 0)
                self.chips[key] = b
            root.pack_start(chips, False, False, 0)

            # stack: list / editor
            self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120)
            root.pack_start(self.stack, True, True, 0)

            self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
            self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
            self.listbox.set_can_focus(False)
            self.listbox.set_activate_on_single_click(True)
            self.listbox.set_filter_func(self._filter)
            self.listbox.set_header_func(self._header)
            self.listbox.connect("row-activated", lambda lb, row: self.choose(row.item))
            self.empty = Gtk.Label(label="Nothing here yet.\nCopy something and it shows up here.",
                                   justify=Gtk.Justification.CENTER)
            self.empty.get_style_context().add_class("cm-empty")
            self.empty.show()
            self.listbox.set_placeholder(self.empty)
            self.scroller.add(self.listbox)
            self.stack.add_named(self.scroller, "list")

            ed = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self.ed_title = Gtk.Label(xalign=0, margin_start=18)
            self.ed_title.get_style_context().add_class("cm-meta")
            ed.pack_start(self.ed_title, False, False, 0)
            frame = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
            frame.set_name("cm-editor")
            self.textview = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR)
            frame.add(self.textview)
            ed.pack_start(frame, True, True, 0)
            btns = Gtk.Box(spacing=8, margin_end=14, margin_bottom=4, halign=Gtk.Align.END)
            for label, cb, primary in (("Cancel", self.close_editor, False), ("Save", self.save_editor, True)):
                b = Gtk.Button(label=label)
                b.set_can_focus(False)
                b.get_style_context().add_class("cm-btn")
                if primary:
                    b.get_style_context().add_class("primary")
                b.connect("clicked", lambda _b, f=cb: f())
                btns.pack_start(b, False, False, 0)
            ed.pack_start(btns, False, False, 0)
            self.stack.add_named(ed, "editor")

            self.hint = Gtk.Label(xalign=0)
            self.hint.get_style_context().add_class("cm-hint")
            self.hint.set_ellipsize(Pango.EllipsizeMode.END)
            root.pack_start(self.hint, False, False, 0)
            self._set_hint()

            self.connect("key-press-event", self.on_key)
            self.connect("focus-in-event", self._on_focus_in)
            self.connect("focus-out-event", self._on_focus_out)
            self.connect("delete-event", lambda *_: self.hide_picker() or True)
            root.show_all()

        # ── show / hide
        def toggle(self, startup_id=None):
            if self.get_visible():
                self.hide_picker()
            else:
                self.show_picker(startup_id)

        def show_picker(self, startup_id=None):
            self.prev_class = self.d.x11.active_class()
            self.close_editor(rebuild=False)
            self.search.set_text("")
            self.query = ""
            self.chips["all"].set_active(True)
            if self.dirty:
                self.rebuild()
            else:
                self.refresh_meta()
                self.listbox.invalidate_filter()
                self.select_first()
            self._position()
            self._had_focus = False
            if startup_id:
                self.set_startup_id(startup_id)
            self.realize()
            self.show()
            ts = GdkX11.x11_get_server_time(self.get_window()) if isinstance(
                self.get_window(), GdkX11.X11Window) else Gtk.get_current_event_time()
            self.present_with_time(ts)
            self.get_window().focus(ts)
            self.search.grab_focus()
            self.scroller.get_vadjustment().set_value(0)

        def hide_picker(self):
            self._disarm_clear()
            self.hide()

        def _on_focus_in(self, *_):
            self._had_focus = True

        def _on_focus_out(self, *_):
            if self._had_focus:
                GLib.timeout_add(60, self._hide_if_unfocused)

        def _hide_if_unfocused(self):
            if self.get_visible() and not self.is_active():
                self.hide_picker()
            return False

        def _position(self):
            disp = Gdk.Display.get_default()
            w, h = int(self.cfg["width"]), int(self.cfg["height"])
            px = py = None
            if self.cfg.get("position") == "pointer":
                _, px, py = disp.get_default_seat().get_pointer().get_position()
                mon = disp.get_monitor_at_point(px, py)
            else:
                mon = disp.get_primary_monitor() or disp.get_monitor(0)
            wa = mon.get_workarea()
            if px is None:
                x, y = wa.x + (wa.width - w) // 2, wa.y + (wa.height - h) // 2
            else:
                x, y = px - w // 2, py + 8
                if y + h > wa.y + wa.height:
                    y = py - h - 8
            x = max(wa.x, min(x, wa.x + wa.width - w))
            y = max(wa.y, min(y, wa.y + wa.height - h))
            self.move(x, y)

        # ── list building
        def mark_dirty(self):
            self.dirty = True
            if self.get_visible() and self.stack.get_visible_child_name() == "list":
                sel = self.listbox.get_selected_row()
                self.rebuild(keep_id=sel.item["id"] if sel else None)

        def rebuild(self, keep_id=None):
            self.dirty = False
            for child in self.listbox.get_children():
                child.destroy()
            for item in self.store.ordered():
                self.listbox.add(self._make_row(item))
            self.listbox.show_all()
            self.listbox.invalidate_filter()
            self.listbox.invalidate_headers()
            if not (keep_id and self.select_id(keep_id)):
                self.select_first()

        def _thumb(self, fname):
            if fname not in self._thumbs:
                try:
                    pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(os.path.join(IMG_DIR, fname),
                                                                 int(self.cfg["width"]) - 120, 130, True)
                except GLib.Error:
                    pb = None
                self._thumbs[fname] = pb
            return self._thumbs[fname]

        def _make_row(self, item):
            row = Gtk.ListBoxRow()
            row.set_can_focus(False)
            row.item = item
            row.get_style_context().add_class("cm-entry")
            outer = Gtk.Box(spacing=8)
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5, hexpand=True)

            if item["kind"] == "text":
                text = item["text"]
                item["_lower"] = text.lower()
                top = Gtk.Box(spacing=8)
                if COLOR_RE.match(text):
                    rgba = Gdk.RGBA()
                    if rgba.parse(text.strip()):
                        sw = Gtk.DrawingArea()
                        sw.set_size_request(18, 18)
                        sw.set_valign(Gtk.Align.CENTER)

                        def draw(_w, cr, c=rgba):
                            cr.arc(9, 9, 8, 0, 6.2832)
                            cr.set_source_rgba(c.red, c.green, c.blue, c.alpha)
                            cr.fill_preserve()
                            cr.set_source_rgba(0.5, 0.5, 0.5, 0.5)
                            cr.set_line_width(1)
                            cr.stroke()

                        sw.connect("draw", draw)
                        top.pack_start(sw, False, False, 0)
                preview = text.strip("\n")[:800].expandtabs(4)
                lbl = Gtk.Label(label=preview, xalign=0, yalign=0)
                lbl.set_line_wrap(True)
                lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
                lbl.set_lines(4)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                lbl.set_max_width_chars(40)
                lbl.set_hexpand(True)
                is_url = bool(URL_RE.match(text))
                looks_code = "\n" in text.strip() and any(c in text for c in "{};=<>()")
                if is_url:
                    lbl.get_style_context().add_class("cm-link")
                elif looks_code:
                    lbl.get_style_context().add_class("cm-mono")
                top.pack_start(lbl, True, True, 0)
                body.pack_start(top, False, False, 0)
                lines = text.count("\n") + 1
                kind = "Link" if is_url else ("Color" if COLOR_RE.match(text) else "Text")
                size = f"{lines} lines" if lines > 1 else f"{len(text)} chars"
                row.meta_base = f"{kind}  ·  {size}"
            else:
                pb = self._thumb(item["image"])
                if pb:
                    img = Gtk.Image.new_from_pixbuf(pb)
                    img.set_halign(Gtk.Align.START)
                    img.get_style_context().add_class("cm-thumb")
                    body.pack_start(img, False, False, 0)
                else:
                    body.pack_start(Gtk.Label(label="(image file missing)", xalign=0), False, False, 0)
                row.meta_base = f"Image  ·  {item.get('w', '?')}×{item.get('h', '?')}"

            row.meta = Gtk.Label(xalign=0)
            row.meta.get_style_context().add_class("cm-meta")
            body.pack_start(row.meta, False, False, 0)
            outer.pack_start(body, True, True, 0)

            acts = Gtk.Box(spacing=0, valign=Gtk.Align.START)
            iid = item["id"]
            pin = icon_button("view-pin-symbolic", "Unpin  (Ctrl+P)" if item.get("pinned") else "Pin  (Ctrl+P)",
                              "cm-action", lambda: self.store.toggle_pin(iid))
            if item.get("pinned"):
                pin.get_style_context().add_class("on")
            acts.pack_start(pin, False, False, 0)
            if item["kind"] == "text":
                acts.pack_start(icon_button("document-edit-symbolic", "Edit  (Ctrl+E)", "cm-action",
                                            lambda: self.open_editor(self.store.get(iid))), False, False, 0)
            acts.pack_start(icon_button("user-trash-symbolic", "Remove  (Del)", "cm-action",
                                        lambda: self.remove_item(iid)), False, False, 0)
            outer.pack_start(acts, False, False, 0)
            row.add(outer)
            self._update_meta(row)
            return row

        def _update_meta(self, row):
            row.meta.set_text(f"{row.meta_base}  ·  {human_ago(row.item['time'])}")

        def refresh_meta(self):
            for row in self.listbox.get_children():
                self._update_meta(row)

        def _filter(self, row):
            it = row.item
            m = self.filter_mode
            if (m == "pinned" and not it.get("pinned")) or (m == "text" and it["kind"] != "text") \
                    or (m == "images" and it["kind"] != "image"):
                return False
            if not self.query:
                return True
            if it["kind"] == "image":
                return self.query in "image picture screenshot"
            return all(w in it.get("_lower", "") for w in self.query.split())

        def _header(self, row, before):
            want = None
            if row.item.get("pinned") and before is None:
                want = "PINNED"
            elif not row.item.get("pinned") and before is not None and before.item.get("pinned"):
                want = "RECENT"
            cur = row.get_header()
            if want is None:
                if cur:
                    row.set_header(None)
            elif not cur or cur.get_text() != want:
                lbl = Gtk.Label(label=want, xalign=0)
                lbl.get_style_context().add_class("cm-header")
                row.set_header(lbl)

        def visible_rows(self):
            return [r for r in self.listbox.get_children() if r.get_child_visible()]

        def select_first(self):
            rows = self.visible_rows()
            if rows:
                self.listbox.select_row(rows[0])
            else:
                self.listbox.unselect_all()

        def select_id(self, iid):
            for r in self.visible_rows():
                if r.item["id"] == iid:
                    self.listbox.select_row(r)
                    GLib.idle_add(self._scroll_to, r)
                    return True
            return False

        def move_sel(self, delta):
            rows = self.visible_rows()
            if not rows:
                return
            cur = self.listbox.get_selected_row()
            idx = rows.index(cur) if cur in rows else -1
            idx = max(0, min(len(rows) - 1, idx + delta))
            self.listbox.select_row(rows[idx])
            self._scroll_to(rows[idx])

        def _scroll_to(self, row):
            a = row.get_allocation()
            if a.height > 1:
                hdr = row.get_header()
                top = a.y - (hdr.get_allocated_height() if hdr else 0)
                self.scroller.get_vadjustment().clamp_page(top, a.y + a.height)
            return False

        # ── actions
        def choose(self, item, paste=True):
            if not item:
                return
            self.d.set_clipboard(item)
            self.store.touch(item["id"])
            target = self.prev_class
            self.hide_picker()
            if paste and self.cfg.get("paste_on_select", True):
                GLib.timeout_add(140, self.d.x11.paste, target)

        def remove_item(self, iid):
            rows = self.visible_rows()
            ids = [r.item["id"] for r in rows]
            idx = ids.index(iid) if iid in ids else 0
            self.store.remove(iid)
            rows = self.visible_rows()
            if rows:
                r = rows[min(idx, len(rows) - 1)]
                self.listbox.select_row(r)
                self._scroll_to(r)

        def selected_item(self):
            r = self.listbox.get_selected_row()
            return r.item if r and r.get_child_visible() else None

        def on_search(self, entry):
            self.query = entry.get_text().strip().lower()
            self.listbox.invalidate_filter()
            self.listbox.invalidate_headers()
            self.select_first()
            self.scroller.get_vadjustment().set_value(0)

        def on_chip(self, btn, key):
            if self._chip_guard:
                return
            self._chip_guard = True
            if btn.get_active():
                for k, b in self.chips.items():
                    b.set_active(k == key)
                self.filter_mode = key
                self.listbox.invalidate_filter()
                self.listbox.invalidate_headers()
                self.select_first()
            else:
                btn.set_active(True)  # one chip is always on
            self._chip_guard = False

        def cycle_filter(self, step):
            i = (self.FILTERS.index(self.filter_mode) + step) % len(self.FILTERS)
            self.chips[self.FILTERS[i]].set_active(True)

        def _clear_icon(self):
            child = self.clear_btn.get_child()
            if child:
                self.clear_btn.remove(child)
            if self._clear_armed:
                w = Gtk.Label(label="Clear all?")
            else:
                w = Gtk.Image.new_from_icon_name("edit-clear-all-symbolic", Gtk.IconSize.MENU)
            w.show()
            self.clear_btn.add(w)

        def on_clear(self):
            if self._clear_armed:
                self._disarm_clear()
                self.store.clear(keep_pinned=True)
                return
            self._clear_armed = GLib.timeout_add(3000, self._clear_timeout)
            self.clear_btn.get_style_context().add_class("armed")
            self._clear_icon()

        def _clear_timeout(self):
            self._clear_armed = 0
            self.clear_btn.get_style_context().remove_class("armed")
            self._clear_icon()
            return False

        def _disarm_clear(self):
            if self._clear_armed:
                GLib.source_remove(self._clear_armed)
                self._clear_timeout()

        # ── editor (new snippet / edit)
        def open_editor(self, item):
            if item is not None and item["kind"] != "text":
                return
            self.editing = item
            self.ed_title.set_text("EDIT ENTRY" if item else "NEW SNIPPET  ·  saved as pinned")
            self.textview.get_buffer().set_text(item["text"] if item else "")
            self.stack.set_visible_child_name("editor")
            self._set_hint()
            self.textview.grab_focus()

        def close_editor(self, rebuild=True):
            was_editor = self.stack.get_visible_child_name() == "editor"
            self.editing = None
            self.stack.set_visible_child_name("list")
            self._set_hint()
            if was_editor:
                if rebuild and self.dirty:
                    self.rebuild()
                self.search.grab_focus()

        def save_editor(self):
            buf = self.textview.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            item = None
            if text.strip():
                if self.editing:
                    item = self.store.update_text(self.editing["id"], text)
                else:
                    item = self.store.add_text(text, pinned=True)
            self.close_editor()
            if item:
                self.select_id(item["id"])

        def _set_hint(self):
            if self.stack.get_visible_child_name() == "editor":
                self.hint.set_text("Ctrl+Enter save  ·  Esc cancel")
            elif self.cfg.get("paste_on_select", True):
                self.hint.set_text("↵ paste  ·  ⇧↵ copy  ·  Ctrl+P pin  ·  Ctrl+N new  ·  Del remove")
            else:
                self.hint.set_text("↵ copy  ·  Ctrl+P pin  ·  Ctrl+E edit  ·  Ctrl+N new  ·  Del remove")

        # ── keyboard
        def on_key(self, _w, ev):
            k = ev.keyval
            ctrl = bool(ev.state & Gdk.ModifierType.CONTROL_MASK)
            shift = bool(ev.state & Gdk.ModifierType.SHIFT_MASK)
            alt = bool(ev.state & Gdk.ModifierType.MOD1_MASK)
            enter = k in (Gdk.KEY_Return, Gdk.KEY_KP_Enter)

            if self.stack.get_visible_child_name() == "editor":
                if k == Gdk.KEY_Escape:
                    self.close_editor()
                    return True
                if ctrl and (enter or k == Gdk.KEY_s):
                    self.save_editor()
                    return True
                return False

            if k == Gdk.KEY_Escape:
                if self.search.get_text():
                    self.search.set_text("")
                else:
                    self.hide_picker()
                return True
            if k in (Gdk.KEY_Down, Gdk.KEY_KP_Down) or (ctrl and k == Gdk.KEY_j):
                self.move_sel(1)
                return True
            if k in (Gdk.KEY_Up, Gdk.KEY_KP_Up) or (ctrl and k == Gdk.KEY_k):
                self.move_sel(-1)
                return True
            if k == Gdk.KEY_Page_Down:
                self.move_sel(5)
                return True
            if k == Gdk.KEY_Page_Up:
                self.move_sel(-5)
                return True
            if enter:
                self.choose(self.selected_item(), paste=not shift)
                return True
            if k == Gdk.KEY_Tab:
                self.cycle_filter(1)
                return True
            if k == Gdk.KEY_ISO_Left_Tab:
                self.cycle_filter(-1)
                return True
            if alt and Gdk.KEY_1 <= k <= Gdk.KEY_9:
                rows = self.visible_rows()
                n = k - Gdk.KEY_1
                if n < len(rows):
                    self.choose(rows[n].item)
                return True
            if ctrl and k in (Gdk.KEY_p, Gdk.KEY_P):
                it = self.selected_item()
                if it:
                    self.store.toggle_pin(it["id"])
                return True
            if ctrl and k in (Gdk.KEY_e, Gdk.KEY_E):
                it = self.selected_item()
                if it and it["kind"] == "text":
                    self.open_editor(it)
                return True
            if ctrl and k in (Gdk.KEY_n, Gdk.KEY_N):
                self.open_editor(None)
                return True
            if (k == Gdk.KEY_Delete and not self.search.get_text()) or (ctrl and k == Gdk.KEY_d):
                it = self.selected_item()
                if it:
                    self.remove_item(it["id"])
                return True
            return False

    # ─────────────────────────────────────────────────────────── daemon ──
    class Daemon:
        def __init__(self):
            self.cfg = load_config()
            self.store = Store(self.cfg, scheduler=lambda ms, f: GLib.timeout_add(ms, f))
            self.x11 = X11()
            self.suppress_until = 0.0
            apply_css(pick_theme(self.cfg))
            self.picker = Picker(self)
            self.store.on_change = self.picker.mark_dirty
            self.clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            self.clipboard.connect("owner-change", self.on_owner_change)
            self._listen()
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self.quit)
            GLib.idle_add(self._capture_initial)
            log(f"clipshelf running ({len(self.store.items)} items)")

        def _capture_initial(self):
            self.on_owner_change(self.clipboard, None)
            return False

        # clipboard capture
        def on_owner_change(self, cb, _ev):
            if time.monotonic() < self.suppress_until:
                return
            cb.request_targets(self._got_targets)

        def _got_targets(self, cb, atoms, *_):
            atoms = atoms or []
            names = {a.name() for a in atoms}
            if "x-kde-passwordManagerHint" in names:  # KeePassXC & friends mark secrets this way
                return
            if Gtk.targets_include_text(atoms):
                cb.request_text(self._got_text)
            elif self.cfg.get("capture_images", True) and Gtk.targets_include_image(atoms, False):
                cb.request_image(self._got_image)

        def _got_text(self, _cb, text, *_):
            if text:
                self.store.add_text(text)

        def _got_image(self, _cb, pixbuf, *_):
            if pixbuf is None:
                return
            ok, png = pixbuf.save_to_bufferv("png", [], [])
            if ok:
                self.store.add_image_png(bytes(png), pixbuf.get_width(), pixbuf.get_height())

        def set_clipboard(self, item):
            self.suppress_until = time.monotonic() + 0.5
            if item["kind"] == "text":
                self.clipboard.set_text(item["text"], -1)
            else:
                try:
                    self.clipboard.set_image(GdkPixbuf.Pixbuf.new_from_file(os.path.join(IMG_DIR, item["image"])))
                except GLib.Error as e:
                    log("could not load image:", e)

        # control socket
        def _listen(self):
            try:
                os.unlink(SOCK_PATH)
            except FileNotFoundError:
                pass
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.bind(SOCK_PATH)
            os.chmod(SOCK_PATH, 0o600)
            self.sock.listen(8)
            self.sock.setblocking(False)
            GLib.io_add_watch(self.sock.fileno(), GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN, self._on_conn)

        def _on_conn(self, *_):
            try:
                conn, _ = self.sock.accept()
            except BlockingIOError:
                return True
            conn.settimeout(1.0)
            try:
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = conn.recv(1 << 16)
                    if not chunk:
                        break
                    buf += chunk
                resp = self.handle(json.loads(buf or b"{}"))
            except Exception as e:
                import traceback
                traceback.print_exc()
                resp = {"ok": False, "error": str(e)}
            try:
                conn.sendall(json.dumps(resp).encode() + b"\n")
            except OSError:
                pass
            conn.close()
            return True

        def handle(self, req):
            cmd = req.get("cmd")
            if cmd == "ping":
                return {"ok": True}
            if cmd in ("show", "toggle"):
                self.picker.toggle(req.get("startup_id"))
                return {"ok": True}
            if cmd == "hide":
                self.picker.hide_picker()
                return {"ok": True}
            if cmd == "add":
                it = self.store.add_text(req.get("text", ""), pinned=req.get("pinned", True))
                return {"ok": bool(it)}
            if cmd == "list":
                return {"ok": True, "items": self.store.ordered()}
            if cmd == "clear":
                self.store.clear(keep_pinned=not req.get("all"))
                return {"ok": True}
            if cmd == "quit":
                GLib.idle_add(self.quit)
                return {"ok": True}
            return {"ok": False, "error": f"unknown command {cmd!r}"}

        def quit(self, *_):
            self.store.save_now()
            try:
                os.unlink(SOCK_PATH)
            except OSError:
                pass
            Gtk.main_quit()
            return False

    d = Daemon()
    if show_now:
        GLib.idle_add(lambda: d.picker.show_picker(os.environ.get("DESKTOP_STARTUP_ID")) and False)
    Gtk.main()


# ═══════════════════════════════════════════════════ install / uninstall ══

MK = "org.gnome.settings-daemon.plugins.media-keys"
MK_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/clipshelf/"
BIN = os.path.join(HOME, ".local/bin/clipshelf")
AUTOSTART = os.path.join(HOME, ".config/autostart/clipshelf.desktop")
LAUNCHER = os.path.join(HOME, ".local/share/applications/clipshelf.desktop")
ICON_FILE = os.path.join(HOME, ".local/share/icons/hicolor/scalable/apps/clipshelf.svg")


def _gio():
    gi = import_gi()
    gi.require_version("Gio", "2.0")
    from gi.repository import Gio
    src = Gio.SettingsSchemaSource.get_default()
    return Gio, src


def gnome_bind(command, shortcut):
    Gio, src = _gio()
    if not src or not src.lookup(MK, True):
        return False
    mk = Gio.Settings.new(MK)
    paths = list(mk.get_strv("custom-keybindings"))
    if MK_PATH not in paths:
        paths.append(MK_PATH)
        mk.set_strv("custom-keybindings", paths)
    kb = Gio.Settings.new_with_path(MK + ".custom-keybinding", MK_PATH)
    kb.set_string("name", "Clipboard history (clipshelf)")
    kb.set_string("command", command)
    kb.set_string("binding", shortcut)

    # GNOME uses Super+V for the notification list by default (Super+M also works); free it up.
    cfg = load_config()
    if src.lookup("org.gnome.shell.keybindings", True):
        sh = Gio.Settings.new("org.gnome.shell.keybindings")
        cur = list(sh.get_strv("toggle-message-tray"))
        clash = [b for b in cur if b.lower() == shortcut.lower()]
        if clash:
            cfg["_saved_message_tray"] = cur
            save_config(cfg)
            sh.set_strv("toggle-message-tray", [b for b in cur if b not in clash])
    Gio.Settings.sync()
    return True


def gnome_unbind():
    Gio, src = _gio()
    if not src or not src.lookup(MK, True):
        return
    mk = Gio.Settings.new(MK)
    paths = [p for p in mk.get_strv("custom-keybindings") if p != MK_PATH]
    mk.set_strv("custom-keybindings", paths)
    kb = Gio.Settings.new_with_path(MK + ".custom-keybinding", MK_PATH)
    for key in ("name", "command", "binding"):
        kb.reset(key)
    cfg = load_config()
    saved = cfg.pop("_saved_message_tray", None)
    if saved and src.lookup("org.gnome.shell.keybindings", True):
        Gio.Settings.new("org.gnome.shell.keybindings").set_strv("toggle-message-tray", saved)
        save_config(cfg)
    Gio.Settings.sync()


def launch_command():
    """The command that starts clipshelf from a shortcut or autostart, for each way it can be
    installed. Returns None for a standalone download, which gets copied into ~/.local/bin."""
    if os.environ.get("SNAP_NAME"):                       # snap
        return [f"/snap/bin/{os.environ['SNAP_NAME']}"]
    me = os.path.realpath(os.path.abspath(__file__))
    argv0 = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if argv0 and os.path.realpath(argv0) != me and os.access(argv0, os.X_OK):
        return [argv0]                                    # pip / pipx console script
    if me.startswith(("/usr/", "/opt/")):                 # .deb or other distro package
        return [me]
    return None


def install():
    cfg = load_config()
    os.makedirs(DATA_DIR, exist_ok=True)
    if daemon_alive():  # restart on upgrade
        client_send({"cmd": "quit"})
        time.sleep(0.4)

    cmd = launch_command()
    standalone = cmd is None
    if standalone:
        os.makedirs(os.path.dirname(BIN), exist_ok=True)
        me = os.path.abspath(__file__)
        if os.path.realpath(me) != os.path.realpath(BIN):
            shutil.copy2(me, BIN)
        os.chmod(BIN, 0o755)
        cmd = [BIN]
    exe = " ".join(shlex.quote(c) for c in cmd)

    os.makedirs(os.path.dirname(AUTOSTART), exist_ok=True)
    with open(AUTOSTART, "w") as f:
        f.write(f"[Desktop Entry]\nType=Application\nName=Clipshelf\nComment=Clipboard history watcher\n"
                f"Exec={exe} daemon\nIcon=clipshelf\nNoDisplay=true\nX-GNOME-Autostart-enabled=true\n")
    if standalone:  # distro packages, pipx and snap ship their own launcher or don't need one
        os.makedirs(os.path.dirname(ICON_FILE), exist_ok=True)
        with open(ICON_FILE, "w") as f:
            f.write(ICON_SVG)
        os.makedirs(os.path.dirname(LAUNCHER), exist_ok=True)
        with open(LAUNCHER, "w") as f:
            f.write(f"[Desktop Entry]\nType=Application\nName=Clipboard History\n"
                    f"Comment=Browse and paste past copies\nExec={exe} show\nIcon=clipshelf\n"
                    f"Terminal=false\nCategories=Utility;\nKeywords=clipboard;copy;paste;history;clipshelf;\n")

    shortcut = cfg.get("shortcut", "<Super>v")
    bound = gnome_bind(f"{exe} show", shortcut)
    script = BIN if standalone else os.path.abspath(__file__)
    subprocess.Popen([sys.executable, script, "daemon"], stdin=subprocess.DEVNULL,
                     stdout=open(LOG_FILE, "a"), stderr=subprocess.STDOUT, start_new_session=True)
    print(f"Installed {BIN}" if standalone else f"Set up clipshelf ({exe})")
    print("  • starts automatically at login")
    if bound:
        print(f"  • shortcut {shortcut} → clipboard history (notifications stay on Super+M)")
    else:
        print(f"  • could not set a GNOME shortcut; bind `{exe} show` to a key in your desktop's settings")
    if standalone and os.path.dirname(BIN) not in os.environ.get("PATH", "").split(":"):
        print(f"  • note: {os.path.dirname(BIN)} is not on your PATH (only matters for terminal use)")


def uninstall():
    if daemon_alive():
        client_send({"cmd": "quit"})
    gnome_unbind()
    for p in (AUTOSTART, LAUNCHER, ICON_FILE, BIN):
        if os.path.exists(p):
            os.remove(p)
    print(f"Uninstalled. History is still in {DATA_DIR} (delete it to forget everything).")
    if launch_command():
        print("To remove the program itself, use the tool you installed it with "
              "(apt remove / pipx uninstall / snap remove clipshelf).")


# ═════════════════════════════════════════════════════════════════ CLI ══

def main(argv):
    cmd = argv[1] if len(argv) > 1 else "show"
    rest = argv[2:]

    if cmd == "daemon":
        run_daemon(show_now="--show" in rest)
    elif cmd in ("show", "toggle"):
        try:
            r = client_send({"cmd": "toggle", "startup_id": os.environ.get("DESKTOP_STARTUP_ID")})
            if r and not r.get("ok"):
                sys.exit(f"clipshelf: {r.get('error')}")
        except OSError:
            spawn_daemon(show=True)
    elif cmd == "add":
        text = " ".join(rest) if rest and rest != ["-"] else sys.stdin.read()
        if not text.strip():
            sys.exit("nothing to add")
        try:
            r = client_send({"cmd": "add", "text": text, "pinned": True})
        except OSError:
            r = {"ok": bool(Store(load_config()).add_text(text, pinned=True))}
        print("Saved as pinned snippet." if r and r.get("ok") else "Not saved.")
    elif cmd == "list":
        try:
            items = client_send({"cmd": "list"})["items"]
        except OSError:
            items = Store(load_config()).ordered()
        for n, it in enumerate(items, 1):
            mark = "📌" if it.get("pinned") else "  "
            if it["kind"] == "text":
                one = " ".join(it["text"].split())
                desc = one[:90] + ("…" if len(one) > 90 else "")
            else:
                desc = f"[image {it.get('w')}×{it.get('h')}]"
            print(f"{n:>3} {mark} {desc}   ({human_ago(it['time'])})")
        if not items:
            print("History is empty.")
    elif cmd == "clear":
        everything = "--all" in rest
        try:
            client_send({"cmd": "clear", "all": everything})
        except OSError:
            Store(load_config()).clear(keep_pinned=not everything)
        print("Cleared." + ("" if everything else " (pinned kept; use --all to remove them too)"))
    elif cmd == "hide":
        try:
            client_send({"cmd": "hide"})
        except OSError:
            pass
    elif cmd == "quit":
        try:
            client_send({"cmd": "quit"})
            print("Stopped.")
        except OSError:
            print("Not running.")
    elif cmd == "install":
        install()
    elif cmd == "uninstall":
        uninstall()
    elif cmd == "icon":
        sys.stdout.write(ICON_SVG)
    elif cmd in ("-V", "--version", "version"):
        print(f"clipshelf {__version__}")
    elif cmd in ("-h", "--help", "help"):
        print(__doc__.strip())
    else:
        sys.exit(f"unknown command {cmd!r}; try `clipshelf help`")


def cli():
    """Entry point for the `clipshelf` command installed by pip/pipx."""
    main(sys.argv)


if __name__ == "__main__":
    main(sys.argv)
