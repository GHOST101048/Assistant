"""Native transparent GHOST orb widget.

A Win32 layered window (per-pixel alpha via UpdateLayeredWindow) drawn with numpy + Pillow.
No background at all: only the glowing ring is visible. Fixed to the bottom-right corner (right screen
edge, just above the taskbar); mouse clicks pass through it.
Runs its own message loop in a background thread; control it with show()/hide()/set_state()/level().
"""
import ctypes
import ctypes.wintypes as wt
import math
import threading
import time

import numpy as np
from PIL import Image, ImageDraw

# private DLL handles: setting argtypes on the shared ctypes.windll.user32 broke pywebview's
# SetWindowPos(..., None, None, ...) -> dragging the GHOST window raised ArgumentError
user32 = ctypes.WinDLL("user32")
gdi32 = ctypes.WinDLL("gdi32")
kernel32 = ctypes.WinDLL("kernel32")

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
user32.CreateWindowExW.restype = wt.HWND
user32.UpdateLayeredWindow.argtypes = [wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE), wt.HDC,
                                       ctypes.POINTER(wt.POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION), wt.DWORD]
user32.GetDC.restype = wt.HDC
gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE,
                                   wt.DWORD]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
kernel32.GetModuleHandleW.restype = wt.HMODULE
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
user32.SetWindowPos.restype = wt.BOOL
HWND_TOPMOST = wt.HWND(-1)
user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.LoadCursorW.restype = wt.HANDLE
user32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]

WS_POPUP = 0x80000000
WS_EX_LAYERED, WS_EX_TOPMOST, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80000, 0x8, 0x80, 0x8000000
WS_EX_TRANSPARENT = 0x20
SW_HIDE, SW_SHOWNOACTIVATE = 0, 4
ULW_ALPHA, AC_SRC_ALPHA = 2, 1

STATE_COLORS = {
    "standby": (0x2a, 0x9f, 0xb5), "listening": (0x00, 0xe5, 0xff), "processing": (0x9d, 0x7b, 0xff),
    "speaking": (0xff, 0xb5, 0x47), "asking": (0x7d, 0xff, 0xb2), "paused": (0x4a, 0x58, 0x66),
}
RINGS = [  # radius, width, segments, gap fraction, speed  (same look as the full window)
    (.90, .010, 48, .55, .05), (.80, .022, 6, .25, -.18), (.70, .008, 90, .5, .10), (.62, .030, 3, .45, .35)]


class Orb:
    def __init__(self, size=200, margin=0, fps=30):
        self.size, self.margin_l, self.fps = size, margin, fps
        self.visible = False
        self._want = None            # "show" / "hide" requested from other threads
        self._anim_req = None
        self.state = "listening"
        self.col = np.array(STATE_COLORS["listening"], dtype=np.float32)
        self.lvl = 0.0
        self.target = 0.0
        self.t0 = time.time()
        self.ready = threading.Event()
        self._anim = None            # (t0, dur, from, to, done_event): fly / grow / fade animation
        self.alpha = 255.0
        threading.Thread(target=self._thread, daemon=True, name="ghost-orb").start()
        self.ready.wait(5)

    def _setup_geometry(self):
        # this thread is always per-monitor DPI aware, so sizes are real pixels whatever the process mode is
        try:
            user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))     # PER_MONITOR_AWARE_V2
        except Exception:
            pass
        dpi = 96
        try:
            dpi = user32.GetDpiForSystem()
        except Exception:
            pass
        self.scale = dpi / 96
        self.n = n = int(self.size * self.scale)
        self.margin = int(self.margin_l * self.scale)
        yy, xx = np.mgrid[0:n, 0:n].astype(np.float32)
        c = (n - 1) / 2
        self.d = np.sqrt((xx - c) ** 2 + (yy - c) ** 2) / (n / 2)     # 0 at centre, 1 at edge
        work = self.work_area()
        # biggest size the orb can grow to during the open/close animation (DIB is allocated once)
        self.M = max(n, int(min(work[2] - work[0], work[3] - work[1]) * 0.8))
        self.m = n                   # size shown now (n = normal widget size)

    # ---- public API (thread-safe)
    def show(self):
        self._want = "show"

    def hide(self):
        self._want = "hide"

    def work_area(self):
        """(left, top, right, bottom) of the work area in physical pixels (from any thread)"""
        work = wt.RECT()
        old = None
        try:
            old = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))   # PER_MONITOR_AWARE_V2
        except Exception:
            pass
        try:
            user32.SystemParametersInfoW(0x30, 0, ctypes.byref(work), 0)    # SPI_GETWORKAREA
        finally:
            if old:
                user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))
        return work.left, work.top, work.right, work.bottom

    def corner_geometry(self):
        """centre x, centre y, size of the orb in its normal corner place"""
        x, y = self._corner()
        return x + self.n / 2, y + self.n / 2, self.n

    def animate(self, to, dur, start=None):
        """fly / grow / fade the orb: to = (centre x, centre y, size, alpha 0..255) in physical pixels.
        start = jump there first (default: where it is now). Shows the orb. Returns an Event set when done."""
        done = threading.Event()
        cx, cy, m, a = to
        to = (cx, cy, min(int(m), self.M), a)
        if start is not None:
            start = (start[0], start[1], min(int(start[2]), self.M), start[3])
        self._anim_req = (to, dur, start, done)
        self._want = "show"
        return done

    def reset(self):
        """back to the normal corner size, fully opaque (use while hidden)"""
        self._anim_req = ("reset", 0, None, None)

    def set_state(self, s):
        self.state = s if s in STATE_COLORS else "standby"

    def level(self, v):
        self.target = max(self.target, float(v))

    # ---- window thread
    def _proc(self, hwnd, msg, wp, lp):
        return user32.DefWindowProcW(hwnd, msg, wp, lp)

    def _corner(self):
        """bottom-right corner of the work area (right screen edge, just above the taskbar)"""
        _, _, right, bottom = self.work_area()
        return right - self.n - self.margin, bottom - self.n - self.margin

    def _thread(self):
        self._setup_geometry()
        hinst = kernel32.GetModuleHandleW(None)
        self._wndproc = WNDPROC(self._proc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinst
        wc.lpszClassName = "GhostOrbWidget"
        user32.RegisterClassExW(ctypes.byref(wc))
        x, y = self._corner()
        # WS_EX_TRANSPARENT: mouse clicks go straight through (fixed in the corner, cannot be dragged)
        self.hwnd = user32.CreateWindowExW(WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
                                           | WS_EX_TRANSPARENT,
                                           "GhostOrbWidget", "Voice Assistant", WS_POPUP, x, y, self.n, self.n,
                                           None, None, hinst, None)
        # offscreen 32-bit DIB that UpdateLayeredWindow copies from
        self.screen_dc = user32.GetDC(None)
        self.mem_dc = gdi32.CreateCompatibleDC(self.screen_dc)
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth, bmi.biHeight, bmi.biPlanes, bmi.biBitCount = self.M, -self.M, 1, 32   # top-down BGRA
        self.bits = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(self.mem_dc, ctypes.byref(bmi), 0, ctypes.byref(self.bits), None, 0)
        gdi32.SelectObject(self.mem_dc, hbmp)
        buf = (ctypes.c_ubyte * (self.M * self.M * 4)).from_address(self.bits.value)
        self.buf = np.ctypeslib.as_array(buf).reshape(self.M, self.M, 4)      # writes go straight to the DIB
        self.cx, self.cy, _ = self.corner_geometry()                          # current centre
        self.ready.set()

        msg = wt.MSG()
        frame = 1.0 / self.fps
        while True:
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            req, self._anim_req = self._anim_req, None
            if req is not None:
                to, dur, start, done = req
                if to == "reset":
                    if self._anim:
                        self._anim[4].set()
                    self._anim = None
                    self.cx, self.cy, self.m = self.corner_geometry()
                    self.alpha = 255.0
                else:
                    if self._anim:
                        self._anim[4].set()
                    if start is not None:
                        self.cx, self.cy, self.m, self.alpha = start
                    self._anim = (time.time(), max(dur, 0.01), (self.cx, self.cy, self.m, self.alpha), to, done)
            want, self._want = self._want, None
            if want == "show" and not self.visible:
                if self._anim is None:          # always snap back to the corner (taskbar may have moved)
                    self.cx, self.cy, self.m = self.corner_geometry()
                self._present()                                   # draw first, then show (no flash)
                user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
                user32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, 0x1 | 0x2 | 0x10)
                self.visible = True
            elif want == "hide" and self.visible:
                user32.ShowWindow(self.hwnd, SW_HIDE)
                self.visible = False
            if self._anim:
                t0, dur, a, b, done = self._anim
                k = min(1.0, (time.time() - t0) / dur)
                e = 1 - (1 - k) ** 3 if k < 1 else 1.0                     # ease-out cubic
                self.cx, self.cy, m, self.alpha = (a[i] + (b[i] - a[i]) * e for i in range(4))
                self.m = int(round(m))
                if k >= 1:
                    self._anim = None
                    done.set()
            if self.visible:
                self._present()
                time.sleep(frame if self._anim is None else 1 / 60)
            else:
                time.sleep(0.05)

    def _present(self):
        bgra = self._render()
        m = max(8, min(self.m, self.M))
        if m != self.n:                    # grown / shrunk during the animation: scale the frame
            bgra = np.asarray(Image.fromarray(bgra, "RGBA").resize((m, m), Image.BILINEAR))
        self.buf[:m, :m] = bgra
        size = wt.SIZE(m, m)
        src = wt.POINT(0, 0)
        pos = wt.POINT(int(round(self.cx - m / 2)), int(round(self.cy - m / 2)))
        blend = BLENDFUNCTION(0, 0, int(max(0, min(255, self.alpha))), AC_SRC_ALPHA)
        user32.UpdateLayeredWindow(self.hwnd, self.screen_dc, ctypes.byref(pos), ctypes.byref(size), self.mem_dc,
                                   ctypes.byref(src), 0, ctypes.byref(blend), ULW_ALPHA)

    # ---- drawing
    def _render(self):
        n, d = self.n, self.d
        t = time.time() - self.t0
        self.lvl += (self.target - self.lvl) * 0.25
        self.target *= 0.92
        amp = min(1.0, self.lvl * 9)
        self.col += (np.array(STATE_COLORS[self.state], dtype=np.float32) - self.col) * 0.15
        col = self.col / 255.0
        active = self.state not in ("standby", "paused")

        # glow + core (premultiplied RGBA, float)
        glow_a = (0.45 + 0.35 * amp) * np.exp(-(d / 0.22) ** 2) + \
                 (0.10 + 0.12 * amp) * np.exp(-(d / 0.45) ** 2) * np.clip(1 - d / 0.62, 0, 1)
        glow_a = np.clip(glow_a, 0, 1)
        out = np.empty((n, n, 4), np.float32)
        out[..., :3] = glow_a[..., None] * col
        out[..., 3] = glow_a
        cr = 0.17 + amp * 0.06 + math.sin(t * 2.2) * 0.008
        k = np.clip(d / cr, 0, 1)
        core_a = np.clip(1 - k, 0, 1) ** 0.7
        core_rgb = (1 - np.clip(k * 2.2, 0, 1))[..., None] * 1.0 + np.clip(k * 2.2, 0, 1)[..., None] * col
        core = np.concatenate([core_rgb * core_a[..., None], core_a[..., None]], axis=2)   # premultiplied
        out = core + out * (1 - core_a[..., None])                                          # core "over" glow

        # rings, waveform, ticks: drawn at 2x then downsampled for anti-aliasing
        S = n * 2
        R = S / 2
        img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        dr = ImageDraw.Draw(img)
        c8 = tuple(int(v) for v in self.col)
        ring_alpha = 220 if active else 120
        for r, w, segs, gap, sp in RINGS:
            sp *= 1.8 if active else 0.6
            step = 360 / segs
            rr = R * r
            bbox = (R - rr, R - rr, R + rr, R + rr)
            width = max(1, int(S * w))
            for i in range(segs):
                a = i * step + math.degrees(t * sp)
                dr.arc(bbox, a, a + step * (1 - gap), fill=c8 + (ring_alpha,), width=width)
        base = R * 0.42
        pts = []
        for i in range(121):
            a = i / 120 * 2 * math.pi
            wob = math.sin(a * 6 + t * 4) * .5 + math.sin(a * 11 - t * 6) * .3 + math.sin(a * 3 + t * 2) * .2
            rr = base + wob * R * (.015 + amp * .12) * (1 if active else .4)
            pts.append((R + math.cos(a) * rr, R + math.sin(a) * rr))
        dr.line(pts, fill=c8 + (245,), width=max(2, int(S * .008)))
        for i in range(60):
            a = i / 60 * 2 * math.pi
            ln = .045 if i % 5 == 0 else .02
            dr.line([(R + math.cos(a) * R * .965, R + math.sin(a) * R * .965),
                     (R + math.cos(a) * R * (.965 - ln), R + math.sin(a) * R * (.965 - ln))],
                    fill=c8 + (90,), width=max(1, int(S * .003)))
        lines = np.asarray(img.resize((n, n), Image.BOX), dtype=np.float32) / 255.0
        la = lines[..., 3:4]
        out = np.concatenate([lines[..., :3] * la, la], axis=2) + out * (1 - la)   # premultiplied "over"

        out = np.clip(out * 255.0, 0, 255).astype(np.uint8)
        return np.ascontiguousarray(out[..., [2, 1, 0, 3]])                       # RGBA -> BGRA (premultiplied)


if __name__ == "__main__":       # quick manual test: python orb.py
    o = Orb()
    o.show()
    for st in ["listening", "processing", "speaking", "asking"]:
        o.set_state(st)
        for i in range(60):
            o.level(0.02 + 0.04 * abs(math.sin(i / 4)))
            time.sleep(1 / 30)
    o.hide()
    time.sleep(0.3)
