"""Windows control: start / close programs, windows, hotkey, volume, brightness, microphones, memory."""
import ctypes
import os
import subprocess
import threading
import time
from pathlib import Path

import psutil
import sounddevice as sd
from rapidfuzz import fuzz

from core import BASE, CFG, CREATE_NO_WINDOW, log
from textutil import norm


def launch_app(app):
    appid = app.get("appid")
    if app.get("launch"):            # desktop shortcut, steam://, epic://, game exe
        os.startfile(app["launch"])
    elif appid:
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{appid}"], creationflags=CREATE_NO_WINDOW)
    elif app.get("exe"):
        os.startfile(app["exe"])


def close_app(app):
    exe = app.get("exe")
    names = set()
    if exe and exe.lower().endswith(".exe"):
        names.add(Path(exe).name.lower())
    killed = 0
    for p in psutil.process_iter(["name", "exe"]):
        try:
            n = (p.info["name"] or "").lower()
            if p.pid in (os.getpid(), os.getppid()):
                continue
            if n in names or (exe and p.info["exe"] and p.info["exe"].lower() == exe.lower()):
                p.terminate(); killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    # launchers (HoYoPlay launcher.exe -> HYP.exe, Aniimo Launcher.exe -> game\*.exe) spawn the real
    # program from the same install folder: close everything running from that folder
    if exe and exe.lower().endswith(".exe"):
        root = Path(exe).parent
        if root.name.lower() in ("bin", "binaries", "win64", "x64", "application"):
            root = root.parent
        rs = str(root).lower()
        generic = len(root.parts) < 3 or root.name.lower() in (
            "windows", "system32", "syswow64", "program files", "program files (x86)", "programs", "local", "appdata")
        if not generic:
            me = {os.getpid(), os.getppid()}          # never kill Ghost itself (venv python -> base python)
            for p in psutil.process_iter(["exe"]):
                try:
                    pe = (p.info["exe"] or "").lower()
                    if pe.startswith(rs + "\\") and p.pid not in me:
                        p.terminate(); killed += 1
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
    if not killed or app.get("source") in ("desktop", "folder"):  # launchers spawn the real game
        target = norm(app["name"])
        for p in psutil.process_iter(["name"]):
            try:
                n = norm((p.info["name"] or "").replace(".exe", ""))
                if p.pid in (os.getpid(), os.getppid()):
                    continue
                if n and len(n) > 3 and (n in target or fuzz.ratio(n, target) > 80):
                    p.terminate(); killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    return killed


# --- idle memory trimming ---------------------------------------------------
_k32 = ctypes.WinDLL("kernel32")    # private handles (argtypes must not leak into pywebview)
_psapi = ctypes.WinDLL("psapi")
_k32.OpenProcess.restype = ctypes.c_void_p
_k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
_k32.CloseHandle.argtypes = [ctypes.c_void_p]
_psapi.EmptyWorkingSet.argtypes = [ctypes.c_void_p]


def trim_memory(with_window=True):
    """EmptyWorkingSet on Ghost (and its WebView2 window processes): idle pages go to the standby
    list / page file, so other programs can use that RAM. Windows brings a page back when it is
    touched again, so nothing breaks; the first command afterwards is only slightly slower."""
    pids = [os.getpid()]
    if with_window:
        try:
            pids += [c.pid for c in psutil.Process().children(recursive=True)]
        except psutil.Error:
            pass
    freed = 0
    for pid in pids:
        try:
            p = psutil.Process(pid)
            before = p.memory_info().rss
            h = _k32.OpenProcess(0x0400 | 0x0100, False, pid)   # QUERY_INFORMATION | SET_QUOTA
            if not h:
                continue
            _psapi.EmptyWorkingSet(h)
            _k32.CloseHandle(h)
            freed += before - p.memory_info().rss
        except (psutil.Error, OSError):
            pass
    log.info("idle: trimmed %d MB of RAM", freed // 2**20)


# --- system controls --------------------------------------------------------
user32 = ctypes.WinDLL("user32")   # private handle: our argtypes must not leak into pywebview
VK = {"vol_mute": 0xAD, "vol_down": 0xAE, "vol_up": 0xAF, "next": 0xB0, "prev": 0xB1,
      "playpause": 0xB3, "win": 0x5B, "d": 0x44, "alt": 0x12, "f4": 0x73, "shift": 0x10, "s": 0x53,
      "m": 0x4D, "left": 0x25, "right": 0x27}


def press(*keys):
    for k in keys:
        user32.keybd_event(VK[k], 0, 0, 0)
    for k in reversed(keys):
        user32.keybd_event(VK[k], 0, 2, 0)


# --- windows (switch to / minimise / maximise / snap) -----------------------
import ctypes.wintypes as wt
_WNDENUM = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsIconic.argtypes = [wt.HWND]
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
user32.GetWindow.restype = wt.HWND
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetAncestor.restype = wt.HWND
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_dwm = ctypes.windll.dwmapi


def _win_pid(hwnd):
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _win_title(hwnd):
    n = user32.GetWindowTextLengthW(hwnd)
    b = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, b, n + 1)
    return b.value


def _is_app_window(hwnd):
    """a normal window you would see in Alt+Tab (not Ghost's own, not tool windows, not hidden UWP shells)"""
    if not user32.IsWindowVisible(hwnd) or not _win_title(hwnd):
        return False
    if user32.GetAncestor(hwnd, 3) != hwnd:                       # GA_ROOTOWNER: skip owned popups
        return False
    if user32.GetWindowLongW(hwnd, -20) & 0x80:                   # WS_EX_TOOLWINDOW
        return False
    cloaked = ctypes.c_int(0)
    _dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)  # DWMWA_CLOAKED (other desktops / UWP)
    if cloaked.value:
        return False
    return _win_pid(hwnd) != os.getpid()


def app_windows():
    """top-level app windows, front to back"""
    out = []
    cb = _WNDENUM(lambda h, _: (out.append(h) if _is_app_window(h) else None, True)[1])
    user32.EnumWindows(cb, 0)
    return out


def active_window():
    """the window the user is working in (skips Ghost's own window)"""
    h = user32.GetForegroundWindow()
    if h and _is_app_window(h):
        return h
    wins = app_windows()
    return wins[0] if wins else None


# --- global hotkey (Ctrl+Space by default): turn the whole system on / pause it ----------
_HK_MODS = {"alt": 0x1, "ctrl": 0x2, "control": 0x2, "shift": 0x4, "win": 0x8}
_HK_KEYS = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "pause": 0x13, "insert": 0x2D, "home": 0x24,
            "end": 0x23, "pageup": 0x21, "pagedown": 0x22}


def parse_hotkey(spec):
    """'ctrl+space' -> (modifiers | MOD_NOREPEAT, virtual-key)"""
    mods, vk = 0x4000, None                     # MOD_NOREPEAT: holding the keys fires once
    for part in spec.lower().replace(" ", "").split("+"):
        if part in _HK_MODS:
            mods |= _HK_MODS[part]
        elif part in _HK_KEYS:
            vk = _HK_KEYS[part]
        elif len(part) == 1 and part.isalnum():
            vk = ord(part.upper())
        elif part[:1] == "f" and part[1:].isdigit() and 1 <= int(part[1:]) <= 24:
            vk = 0x6F + int(part[1:])
        else:
            raise ValueError(f"unknown key {part!r} in hotkey {spec!r}")
    if vk is None:
        raise ValueError(f"hotkey {spec!r} has no main key")
    return mods, vk


def start_hotkey(spec, on_press):
    """register a system-wide hotkey on its own thread (RegisterHotKey needs a message loop there).
    Returns True if it was registered, False if another program already owns that key combo."""
    result, ready = [False], threading.Event()

    def loop():
        u = ctypes.WinDLL("user32")             # private handle (argtypes stay local)
        u.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
        u.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
        try:
            mods, vk = parse_hotkey(spec)
            result[0] = bool(u.RegisterHotKey(None, 1, mods, vk))
        except Exception as e:
            log.warning("bad hotkey setting: %r", e)
        ready.set()
        if not result[0]:
            return
        msg = wt.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:            # WM_HOTKEY
                try:
                    on_press()
                except Exception:
                    log.exception("hotkey handler failed")

    threading.Thread(target=loop, daemon=True, name="hotkey").start()
    ready.wait(5)
    return result[0]


def focus_window(hwnd):
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)                                # SW_RESTORE
    user32.keybd_event(VK["alt"], 0, 0, 0)                       # lets a background process take the focus
    user32.keybd_event(VK["alt"], 0, 2, 0)
    user32.SetForegroundWindow(hwnd)


def window_action(what):
    h = active_window()
    if not h:
        return False
    if what == "min":
        user32.ShowWindow(h, 6)                                   # SW_MINIMIZE
    elif what == "max":
        user32.ShowWindow(h, 3)                                   # SW_MAXIMIZE
    elif what == "restore":
        user32.ShowWindow(h, 9)
    elif what in ("left", "right"):
        focus_window(h)
        time.sleep(0.15)
        press("win", what)
    return True


def find_app_windows(app, spoken=""):
    """windows that belong to an app: same exe, same install folder, process name or window title"""
    exe = (app.get("exe") or "").lower() if app else ""
    root = ""
    if exe.endswith(".exe"):
        r = Path(exe).parent
        if r.name in ("bin", "binaries", "win64", "x64", "application"):
            r = r.parent
        if len(r.parts) >= 3 and r.name not in ("windows", "system32", "program files", "program files (x86)"):
            root = str(r).lower() + "\\"
    target = norm(app["name"]) if app else ""
    words = [w for w in {target, norm(spoken)} if len(w) >= 3]
    hits = []
    for h in app_windows():
        try:
            p = psutil.Process(_win_pid(h))
            pexe, pname = (p.exe() or "").lower(), norm(p.name().replace(".exe", ""))
        except (psutil.Error, OSError):
            pexe, pname = "", ""
        title = norm(_win_title(h))
        if (exe and pexe == exe) or (root and pexe.startswith(root)) \
                or (pname and len(pname) > 3 and target and (pname in target or fuzz.ratio(pname, target) > 80)) \
                or any(w in title or fuzz.partial_ratio(w, title) >= 90 for w in words):
            hits.append(h)
    return hits


def _endpoint():
    import comtypes
    comtypes.CoInitialize()
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    spk = AudioUtilities.GetSpeakers()
    if hasattr(spk, "EndpointVolume"):
        return spk.EndpointVolume
    from comtypes import CLSCTX_ALL
    from ctypes import POINTER, cast
    iface = spk.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(iface, POINTER(IAudioEndpointVolume))


def list_mics():
    """input devices for the settings page: [{"id": index, "name": ...}]. MME devices: the same API
    the default stream uses, and it resamples to 16 kHz (WASAPI would need the device's own rate)"""
    try:
        sd._terminate(); sd._initialize()
        apis = sd.query_hostapis()
        want = next((i for i, a in enumerate(apis) if a["name"] == "MME"), None)
        out, seen = [], set()
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0 and (want is None or d["hostapi"] == want) and d["name"] not in seen \
                    and "Sound Mapper" not in d["name"]:                  # = Windows default (own option)
                seen.add(d["name"]); out.append({"id": i, "name": d["name"]})
        return out
    except Exception as e:
        log.warning("cannot list microphones: %r", e)
        return []


def default_mic_id():
    """Windows' current default recording device (changes when a headset is plugged in); None if unknown"""
    try:
        import comtypes
        comtypes.CoInitialize()
        from pycaw.pycaw import AudioUtilities
        return AudioUtilities.GetMicrophone().GetId()
    except Exception:
        return None


def volume_get():
    return round(_endpoint().GetMasterVolumeLevelScalar() * 100)


def volume_set(pct):
    pct = max(0, min(100, pct))
    ep = _endpoint()
    ep.SetMute(0, None)
    ep.SetMasterVolumeLevelScalar(pct / 100, None)
    return pct


def volume_mute(on):
    _endpoint().SetMute(1 if on else 0, None)


def ps(cmd):
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True,
                       creationflags=CREATE_NO_WINDOW, text=True)
    return r.stdout.strip()


def brightness_get():
    v = ps("(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness).CurrentBrightness")
    return int(v.split()[0]) if v else None


def brightness_set(pct):
    pct = max(0, min(100, pct))
    ps(f"(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods)"
       f" | Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{{Timeout=1;Brightness={pct}}}")
    return pct


def screen_off():
    user32.SendMessageW(0xFFFF, 0x0112, 0xF170, 2)  # HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, off


def run(cmd):
    subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW, shell=isinstance(cmd, str))
