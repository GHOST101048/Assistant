"""Window layer: full HUD window + transparent orb widget + tray icon.
The assistant's name on screen comes from config "assistant_name" (textutil.NAME).

- Full window: shown at start, stays until hidden/closed with its "—" or "✕" button, Alt+F4 or the
  voice command "ซ่อนหน้าต่าง"; brought back with "แสดงหน้าต่าง" or the tray icon.
  Closing the window never stops the assistant: quit only from the tray menu "ปิด <name>".
- Widget (orb): turned on/off with the "วิดเจ็ต" button in the full window (remembered in config.json);
  hiding/closing the full window turns it on automatically.
  When on, it appears only while the assistant is being used (talk key held / waiting for an answer).
"""
import collections
import ctypes
import ctypes.wintypes as wt
import json
import math
import queue
import logging
import os
import threading
import time

from textutil import NAME, strip_name, strip_polite


def shown_name(cfg):
    """the name on screen; "" on a new PC until a name was chosen on the first-start page"""
    if cfg.get("setup_done", True) is False and not cfg.get("name_set"):
        return ""
    return NAME["display"]
from pathlib import Path

import psutil
import webview

BASE = Path(__file__).resolve().parent
log = logging.getLogger("ghost")
HTML = BASE / "ui" / "index.html"
CONFIG = BASE / "config.json"

# private DLL handles (see orb.py: argtypes on the shared windll broke pywebview)
_user32 = ctypes.WinDLL("user32")
_gdi32 = ctypes.WinDLL("gdi32")
_user32.SetWindowRgn.argtypes = [wt.HWND, wt.HANDLE, wt.BOOL]
_gdi32.CreateEllipticRgn.restype = wt.HANDLE
_user32.GetWindowDpiAwarenessContext.restype = ctypes.c_void_p
_user32.GetWindowDpiAwarenessContext.argtypes = [wt.HWND]
_user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
_user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
_user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
_user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
_user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
_user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
_user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_long]
BUBBLE_HTML = BASE / "ui" / "bubble.html"
BUBBLE_W, BUBBLE_H = 380, 160               # logical px: caption card next to the orb widget
BUBBLE_EVENTS = ("state", "heard", "reply", "fix", "learned", "session")
OPEN_FLY, OPEN_REVEAL = 0.45, 0.5          # seconds: orb flies to the centre, then the window opens as a circle
CLOSE_SHRINK, CLOSE_FLY = 0.35, 0.4


class Api:
    """methods callable from JavaScript as window.pywebview.api.<name>()"""

    def __init__(self, ui):
        self._ui = ui

    def toggle_widget(self):
        return self._ui.set_widget(not self._ui.widget_on)

    def get_widget(self):
        return self._ui.widget_on

    def hide(self):
        self._ui.hide_full()

    # game mode (button in the window)
    def get_game(self):
        g = self._ui.ghost
        return bool(g and g.game_mode)

    def toggle_game(self):
        g = self._ui.ghost
        if not g:
            return False
        threading.Thread(target=g.set_game_mode, args=(not g.game_mode,), daemon=True).start()
        return "switching"

    # teach a new word from the LOG
    def teach_info(self, heard):
        g = self._ui.ghost
        if not g:
            return None
        whole = strip_polite(strip_name(heard))   # a command is taught with its verb: "เปิด นะต่าง", not "นะต่าง"
        return {"phrase": g.suggest_phrase(heard), "whole": whole, "targets": g.teach_targets()}

    def teach(self, phrase, kind, key):
        g = self._ui.ghost
        return g.teach(phrase, kind, key) if g else "ยังโหลดไม่เสร็จ รอสักครู่"

    # one-click fixes (window LOG card / bubble next to the orb)
    def fix(self, phrase, kind, key, verb=None):
        g = self._ui.ghost
        return g.apply_fix(phrase, kind, key, verb) if g else "ยังโหลดไม่เสร็จ รอสักครู่"

    def forget(self, phrase):
        g = self._ui.ghost
        return g.forget(phrase) if g else "ยังโหลดไม่เสร็จ รอสักครู่"

    def open_teach(self, heard):
        """"อื่นๆ…" in the bubble: the full program list needs the big window"""
        threading.Thread(target=self._ui.show_full, daemon=True).start()
        self._ui._push("teach", heard=heard)

    def bubble_hide(self):
        self._ui.bubble_hide()

    # most used commands (buttons) / typed commands
    def get_favorites(self):
        g = self._ui.ghost
        return g.favorites() if g else []

    def run_command(self, text):
        g = self._ui.ghost
        if not g or not (text or "").strip():
            return False
        threading.Thread(target=g.run_typed, args=(text.strip(),), daemon=True).start()
        return True

    # live log page
    def log_history(self):
        """lines logged since the start (newest last); older lines are in assistant.log"""
        return list(self._ui.log_tap.lines)

    def log_watch(self, on):
        self._ui.log_tap.watching = bool(on)
        return True

    def open_log_file(self):
        os.startfile(str(BASE / "assistant.log"))      # opens in the default text editor
        return True

    # "สแกนเครื่อง" page
    def scan_last(self):
        """the saved scan (shown at once while a new scan runs)"""
        import scanner
        return scanner.last()

    def scan_start(self):
        g = self._ui.ghost
        if not g:
            return False
        g.scan_machine(speak=False)
        return True

    # settings page
    def get_settings(self):
        g = self._ui.ghost
        return g.get_settings() if g else None

    def set_setting(self, key, value):
        g = self._ui.ghost
        return g.set_setting(key, value) if g else "ยังโหลดไม่เสร็จ รอสักครู่"

    def add_website(self, url, label, names, profile):
        g = self._ui.ghost
        return g.add_website(url, label, names, profile) if g else "ยังโหลดไม่เสร็จ รอสักครู่"

    def remove_website(self, url):
        g = self._ui.ghost
        return g.remove_website(url) if g else "ยังโหลดไม่เสร็จ รอสักครู่"

    def restart_ghost(self):
        g = self._ui.ghost
        if g:
            threading.Thread(target=g.run_typed, args=("รีสตาร์ทผู้ช่วย",), daemon=True).start()

    # first-start page (config "setup_done": false)
    def setup_needed(self):
        g = self._ui.ghost
        return None if not g else g.setup_needed()          # None = not loaded yet: ask again

    def setup_info(self):
        g = self._ui.ghost
        return g.setup_info() if g else None

    def setup_scan(self):
        g = self._ui.ghost
        if g:
            g.scan_machine(speak=False)
        return bool(g)

    def setup_name(self, display, spoken):
        g = self._ui.ghost
        if not g:
            return "ยังโหลดไม่เสร็จ"
        return g.set_name(display=display, spoken=spoken)

    def setup_listen(self, on):
        g = self._ui.ghost
        if g:
            g.setup_listen(on)

    def setup_add_variant(self, word):
        g = self._ui.ghost
        return g.setup_add_variant(word) if g else "ยังโหลดไม่เสร็จ"

    def setup_open_chrome(self, prof):
        g = self._ui.ghost
        if g:
            g.setup_open_chrome(prof)

    def setup_add_chrome(self):
        g = self._ui.ghost
        return g.setup_add_chrome() if g else None

    def setup_finish(self, chrome, mic):
        g = self._ui.ghost
        return g.setup_finish(chrome, mic) if g else "ยังโหลดไม่เสร็จ"

    def get_name(self):
        """the assistant's name for the page: top-left title, tooltips, help"""
        return {"display": shown_name(self._ui.cfg), "spoken": NAME["spoken"], "pending": not shown_name(self._ui.cfg)}

    # reply style: chime for visible actions / always speak
    def get_short(self):
        return self._ui.cfg.get("reply_style", "short") == "short"

    def toggle_short(self):
        g = self._ui.ghost
        if not g:
            return self.get_short()
        style = "full" if self.get_short() else "short"
        threading.Thread(target=g.set_reply_style, args=(style,), daemon=True).start()
        return style == "short"

    def quit(self):
        self._ui.quit()


class LogTap(logging.Handler):
    """live log page: keeps the newest lines in memory and sends each new one to the full window,
    only while the log page is open there (no cost the rest of the time)"""
    KEEP = 1500

    def __init__(self, ui):
        super().__init__(logging.INFO)
        self.ui = ui
        self.lines = collections.deque(maxlen=self.KEEP)
        self.watching = False

    def emit(self, record):
        try:
            msg = record.getMessage()
            if record.exc_info:
                msg += "\n" + logging.Formatter().formatException(record.exc_info)
            line = {"t": time.strftime("%H:%M:%S", time.localtime(record.created)),
                    "d": time.strftime("%Y-%m-%d", time.localtime(record.created)),
                    "lvl": record.levelname, "src": record.name, "msg": msg}
            self.lines.append(line)
            if self.watching and self.ui.full_visible:
                self.ui._push("logline", **line)
        except Exception:
            pass                                   # a log handler must never raise


class UI:
    def __init__(self, cfg):
        self.cfg = cfg
        self.widget_on = bool(cfg.get("widget_enabled", False))
        self.full_visible = False
        self.session_active = False
        self.on_quit = None
        self.ghost = None          # the engine (set by assistant.py once loaded)
        self.save_config = lambda changes: None     # set by assistant.py
        self.api = Api(self)
        self.full = webview.create_window(
            shown_name(cfg) or "Voice Assistant", url=HTML.as_uri() + "#full", js_api=self.api, width=1000, height=640,
            min_size=(760, 520), frameless=True, easy_drag=False, hidden=True, background_color="#04090f",
            resizable=False)
        # widget = only the glowing ring with a truly transparent background (native layered window;
        # WebView2 cannot do reliable transparency on Windows -> it showed a white box)
        self.full.events.closing += self._on_closing
        # full window is locked: always maximized (taskbar stays usable), cannot be moved or resized
        self.full.events.restored += self._keep_full
        self.full.events.moved += self._keep_full
        self.full.events.resized += self._keep_full
        # caption bubble next to the orb: what was heard + reply + one-click fixes. Never takes the focus
        # (a game or a text box keeps the keyboard); shown/placed natively by _bubble_show()
        self.bubble = webview.create_window(
            (shown_name(cfg) or "Voice Assistant") + " bubble", url=BUBBLE_HTML.as_uri(), js_api=self.api, width=BUBBLE_W, height=BUBBLE_H,
            frameless=True, on_top=True, focus=False, hidden=True, resizable=False, background_color="#071520")
        self.bubble_visible = False
        self._bubble_styled = False
        self._bout = queue.Queue(maxsize=100)
        threading.Thread(target=self._sender, args=(self.bubble, self._bout, {}), daemon=True,
                         name="ui-bubble").start()
        from orb import Orb
        self.widget = Orb(size=cfg.get("widget_size", 200))
        self._hide_timer = None
        self._last_level = 0
        self._anim_lock = threading.Lock()
        self._out = queue.Queue(maxsize=300)
        self._latest = {}
        threading.Thread(target=self._sender, args=(self.full, self._out, self._latest), daemon=True,
                         name="ui-sender").start()
        self.log_tap = LogTap(self)
        logging.getLogger().addHandler(self.log_tap)   # root: ghost + library warnings/errors

    # ---- full window
    def show_full(self):
        """open the full window: orb flies from its corner to the centre and grows, then the window
        opens out of it as a growing circle while the orb fades away"""
        with self._anim_lock:
            if self.full_visible:
                self._show_now()
                return
            self.full_visible = True           # from now on the widget stays hidden
            self.bubble_hide()
            if self._hide_timer:
                self._hide_timer.cancel()
                self._hide_timer = None
            try:
                self._animate_open()
            except Exception:
                log.exception("open animation failed")
                self._set_region(None)
                self._show_now()
                self.widget.hide()
                self.widget.reset()

    def _show_now(self):
        self.full.show()
        self._fit_work_area()
        try:
            self.full.maximize()         # full window always fills the screen
        except Exception:
            pass

    def _hwnd(self):
        try:
            return int(self.full.native.Handle.ToInt64())
        except Exception:
            return None

    def _target(self):
        """centre (physical px) and size the orb grows to: the size of the orb in the full window"""
        l, t, r, b = self.widget.work_area()
        size = min(420 * self.widget.scale, (r - l) * 0.45, (b - t) * 0.6)
        return (l + r) / 2, (t + b) / 2, size

    def _set_region(self, circle):
        """clip the full window to a circle (cx, cy, radius in physical screen px); None = whole window"""
        hwnd = self._hwnd()
        if not hwnd:
            return
        if circle is None:
            _user32.SetWindowRgn(hwnd, None, True)
            return
        # work in the window's own DPI mode, so the numbers match its coordinates
        old = _user32.SetThreadDpiAwarenessContext(_user32.GetWindowDpiAwarenessContext(hwnd))
        try:
            rc = wt.RECT()
            _user32.GetWindowRect(hwnd, ctypes.byref(rc))
            work = self.widget.work_area()                       # physical
            k = (rc.right - rc.left) / max(1, work[2] - work[0])
            cx, cy, rad = circle
            x = (cx - work[0]) * k
            y = (cy - work[1]) * k
            rr = rad * k
            rgn = _gdi32.CreateEllipticRgn(int(x - rr), int(y - rr), int(x + rr), int(y + rr))
            _user32.SetWindowRgn(hwnd, rgn, True)                # the window owns the region now
        finally:
            _user32.SetThreadDpiAwarenessContext(old)

    def _animate_open(self):
        cx, cy, size = self._target()
        start = None if self.widget.visible else (*self.widget.corner_geometry(), 0)
        self.widget.animate((cx, cy, size, 255), OPEN_FLY, start=start).wait(OPEN_FLY + 1)
        # window appears as a circle behind the orb, then the circle grows to the whole screen
        l, t, r, b = self.widget.work_area()
        far = math.hypot(r - l, b - t) / 2 + 4
        self._set_region((cx, cy, 0))      # empty region: nothing of the window shows yet
        self._show_now()                   # maximize first, so the circle lines up with the screen
        self._push("intro")
        self.widget.animate((cx, cy, size * 1.15, 0), OPEN_REVEAL)
        t0 = time.time()
        while True:
            k = min(1.0, (time.time() - t0) / OPEN_REVEAL)
            e = k * k * (3 - 2 * k)                                  # smoothstep
            self._set_region((cx, cy, size * 0.42 + (far - size * 0.42) * e))
            if k >= 1:
                break
            time.sleep(1 / 60)
        self._set_region(None)
        self.widget.hide()
        self.widget.reset()

    def _animate_close(self):
        cx, cy, size = self._target()
        l, t, r, b = self.widget.work_area()
        far = math.hypot(r - l, b - t) / 2 + 4
        self.widget.animate((cx, cy, size, 255), CLOSE_SHRINK, start=(cx, cy, size * 1.15, 0))
        t0 = time.time()
        while True:
            k = min(1.0, (time.time() - t0) / CLOSE_SHRINK)
            e = k * k * (3 - 2 * k)
            self._set_region((cx, cy, far + (size * 0.42 - far) * e))
            if k >= 1:
                break
            time.sleep(1 / 60)
        self.full.hide()
        self._set_region(None)
        stay = self.widget_on and self.session_active
        x, y, n = self.widget.corner_geometry()
        self.widget.animate((x, y, n, 255 if stay else 0), CLOSE_FLY).wait(CLOSE_FLY + 1)
        if not stay:
            self.widget.hide()
            self.widget.reset()

    def _fit_work_area(self):
        """a frameless window would cover the taskbar when maximized: limit it to the work area"""
        try:
            from System.Windows.Forms import Screen
            form = self.full.native
            form.MaximizedBounds = Screen.FromControl(form).WorkingArea
        except Exception:
            pass

    def _keep_full(self, *args):
        """moved / resized / restored from maximized -> maximize again (minimize is still allowed)"""
        if not self.full_visible:
            return
        try:
            state = str(self.full.native.WindowState)
        except Exception:
            return
        if state == "Normal":
            self._fit_work_area()
            try:
                self.full.maximize()
            except Exception:
                pass

    def hide_full(self):
        with self._anim_lock:
            if not self.full_visible:
                return
            if not self.widget_on:             # window gone -> the widget takes over
                self.set_widget(True)
            try:
                self._animate_close()
            except Exception:
                log.exception("close animation failed")
                self.full.hide()
                self._set_region(None)
            finally:
                self.full_visible = False

    def _on_closing(self):
        """✕ / Alt+F4 on the full window: only hide it, Ghost keeps running"""
        threading.Thread(target=self.hide_full, daemon=True).start()
        return False                       # False = cancel the close

    # ---- widget
    def set_widget(self, on):
        self.widget_on = bool(on)
        if self.widget_on and self.session_active and not self.full_visible:
            self.widget.show()
        if not self.widget_on:
            self.widget.hide()
        self.cfg["widget_enabled"] = self.widget_on        # remember the choice
        try:
            self.save_config({"widget_enabled": self.widget_on})   # ghost.save_config: lock + atomic write
        except Exception as e:
            log.warning("could not save widget setting: %r", e)
        self._push("widget", on=self.widget_on)
        self._update_tray()
        return self.widget_on

    def _widget_session(self, active):
        if self._hide_timer:
            self._hide_timer.cancel()
            self._hide_timer = None
        if not self.widget_on or self.full_visible:
            return
        if active:
            self.widget.show()
        else:
            self._hide_timer = threading.Timer(2.5, self.widget.hide)
            self._hide_timer.start()

    def quit(self):
        if self.on_quit:
            self.on_quit()
        os._exit(0)

    # ---- events from the engine
    def _push(self, kind, **data):
        """queue an event for the window; never blocks the caller. evaluate_js waits for the UI thread,
        and when the window was busy (Alt+F4 / hiding) the engine thread hung there -> watchdog restart"""
        payload = json.dumps({"type": kind, **data}, ensure_ascii=False)
        if kind in ("level", "stats"):                 # frequent: only the newest matters
            self._latest[kind] = payload
            payload = None
        try:
            self._out.put_nowait(payload)
        except queue.Full:
            pass                                        # window stuck: drop, the engine keeps going

    def _sender(self, win, q, latest):
        while True:
            payload = q.get()
            batch = [payload] + [q.get_nowait() for _ in range(q.qsize())]
            js = [f"ghost.on({p})" for p in batch if p]
            js += [f"ghost.on({latest.pop(k)})" for k in list(latest)]
            if not js:
                continue
            try:
                win.evaluate_js("if (window.ghost) {" + ";".join(js) + "}")
            except Exception:
                pass

    # ---- caption bubble (only while the full window is hidden)
    def _bubble_event(self, kind, data):
        if kind not in BUBBLE_EVENTS:
            return
        try:
            self._bout.put_nowait(json.dumps({"type": kind, **data}, ensure_ascii=False))
        except queue.Full:
            pass
        if kind in ("heard", "reply", "fix", "learned") and not self.full_visible \
                and self.cfg.get("bubble_enabled", True):
            self._bubble_show()

    def _bubble_hwnd(self):
        try:
            return int(self.bubble.native.Handle.ToInt64())
        except Exception:
            return None

    OFFSCREEN = (-20000, -20000)

    def _bubble_prepare(self, hwnd):
        """once: make it a never-activated tool window (no taskbar button / Alt+Tab) and show it
        off-screen. It then stays 'shown' for good and is hidden by moving it away: WebView2 paints
        nothing in a window that was shown with a raw ShowWindow (it still thinks it is hidden),
        and pywebview's show() activates the window (would steal the focus from a game)."""
        ex = _user32.GetWindowLongW(hwnd, -20)
        _user32.SetWindowLongW(hwnd, -20, (ex | 0x80 | 0x08000000) & ~0x40000)
        try:                                              # Windows 11 rounded corners + shadow
            pref = ctypes.c_int(2)
            ctypes.WinDLL("dwmapi").DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), 4)
        except Exception:
            pass
        _user32.SetWindowPos(hwnd, wt.HWND(-1), *self.OFFSCREEN, 0, 0, 0x0001 | 0x0010)
        from System import Action
        form = self.bubble.native
        form.Invoke(Action(form.Show))                    # WinForms Show (sets WebView2 visible), no Activate
        _user32.SetWindowPos(hwnd, wt.HWND(-1), *self.OFFSCREEN, 0, 0, 0x0001 | 0x0010)
        self._bubble_styled = True

    def _bubble_show(self):
        if self.bubble_visible:
            return
        hwnd = self._bubble_hwnd()
        if not hwnd:
            return
        old = _user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))     # physical px, per monitor
        try:
            if not self._bubble_styled:
                self._bubble_prepare(hwnd)
            s = self.widget.scale
            w, h = int(BUBBLE_W * s), int(BUBBLE_H * s)
            l, t, r, b = self.widget.work_area()
            n = self.widget.n if self.widget_on else 0
            x = r - w - (int(n * 0.82) if n else int(16 * s))    # left of the orb's glowing ring
            y = b - h - int(16 * s)
            # HWND_TOPMOST, SWP_NOACTIVATE | SWP_SHOWWINDOW: the user's window keeps the focus
            _user32.SetWindowPos(hwnd, wt.HWND(-1), x, y, w, h, 0x0010 | 0x0040)
            self.bubble_visible = True
        except Exception:
            log.exception("bubble show failed")
        finally:
            _user32.SetThreadDpiAwarenessContext(old)

    def bubble_hide(self):
        if not self.bubble_visible:
            return
        self.bubble_visible = False
        hwnd = self._bubble_hwnd()
        if hwnd:                                    # moved away, not hidden (see _bubble_prepare)
            _user32.SetWindowPos(hwnd, None, *self.OFFSCREEN, 0, 0, 0x0001 | 0x0004 | 0x0010)

    def emit(self, kind, **data):
        if kind == "level":                    # throttle mic level updates (~20/s)
            now = time.time()
            if now - self._last_level < 0.05:
                return
            self._last_level = now
        if kind == "state":
            self.widget.set_state(data.get("state", "standby"))
        elif kind == "level":
            self.widget.level(data.get("value", 0))
        elif kind == "session":
            self.session_active = bool(data.get("active"))
            if not self.session_active:
                self.widget.set_state("standby")
            self._widget_session(self.session_active)
            # talking never brings the hidden full window back: use "แสดงหน้าต่าง" or the tray icon
        elif kind == "name":
            for w in (self.full, self.bubble):
                try:
                    w.set_title(data["display"] + (" bubble" if w is self.bubble else ""))
                except Exception:
                    pass
            if getattr(self, "tray", None):
                self.tray.title = data["display"] + " voice assistant"
        if kind in ("game", "reply_style", "name"):
            self._update_tray()
        self._bubble_event(kind, data)
        if kind != "stats" or self.full_visible:
            self._push(kind, **data)

    def _stats_loop(self):
        psutil.cpu_percent(None)
        while True:
            time.sleep(1.0)
            if not self.full_visible:
                continue
            b = psutil.sensors_battery()
            self.emit("stats", cpu=psutil.cpu_percent(None), ram=psutil.virtual_memory().percent,
                      bat=round(b.percent) if b else None, plug=bool(b and b.power_plugged))

    # ---- tray icon
    def _update_tray(self):
        try:
            self.tray.update_menu()
        except Exception:
            pass

    def _tray(self):
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception:
            return
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 60, 60), outline=(0, 229, 255, 255), width=5)
        d.ellipse((22, 22, 42, 42), fill=(0, 229, 255, 255))
        menu = pystray.Menu(
            pystray.MenuItem("แสดงหน้าต่าง", lambda: self.show_full(), default=True),
            pystray.MenuItem("วิดเจ็ต", lambda: self.set_widget(not self.widget_on),
                             checked=lambda item: self.widget_on),
            pystray.MenuItem("โหมดเกม", lambda: self.api.toggle_game(),
                             checked=lambda item: bool(self.ghost and self.ghost.game_mode)),
            pystray.MenuItem("ตอบสั้น (เสียงติ๊ง)", lambda: self.api.toggle_short(),
                             checked=lambda item: self.api.get_short()),
            pystray.MenuItem("ซ่อนหน้าต่าง", lambda: self.hide_full()),
            pystray.MenuItem(lambda item: "ปิด " + (shown_name(self.cfg) or "ผู้ช่วย"), lambda: self.quit()))
        self.tray = pystray.Icon("ghost-voice", img, (shown_name(self.cfg) or "Voice") + " assistant", menu)
        self.tray.run_detached()

    def run(self, engine_main, show_at_start=True):
        """blocks: runs the GUI loop; engine_main runs in a worker thread"""
        def start():
            self._tray()
            threading.Thread(target=self._stats_loop, daemon=True).start()
            if show_at_start:
                self.show_full()
            engine_main()
        webview.start(start, private_mode=False, storage_path=str(BASE / ".webview"))
