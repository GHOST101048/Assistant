"""Voice assistant core: paths, logging + crash reports, config.json / aliases.json, the window event hook.
Imported first by every other module (cheap: no numpy / Whisper here)."""
import asyncio
import ctypes
import datetime as dt
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import winsound
import webbrowser
from pathlib import Path

BASE = Path(__file__).resolve().parent
LOG_FILE = BASE / "assistant.log"
HEARTBEAT = BASE / ".heartbeat"      # touched while the engine loop is alive (watched by launcher.py)
RESTART_EXIT = 3                     # exit code for "รีสตาร์ท<name>": launcher.py restarts at once, no crash count
from logging.handlers import RotatingFileHandler
def _stdout_ok():
    """console log only when there is a real console (run_debug.bat). Under pythonw.exe started by
    launcher.py, stdout can be an invalid handle: every log line then raised 'OSError 22' in flush."""
    try:
        if sys.stdout is None:
            return False
        sys.stdout.flush()
        try:   # redirected stdout defaults to cp1252: Thai log lines raised UnicodeEncodeError
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
        return True
    except (OSError, ValueError):
        return False


_file_log = RotatingFileHandler(LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")  # <= ~8 MB
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[_file_log, logging.StreamHandler(sys.stdout)] if _stdout_ok() else [_file_log],
)
log = logging.getLogger("ghost")
logging.getLogger("faster_whisper").setLevel(logging.WARNING)   # no "Processing audio ..." line per decode


# --- crash reports: every unexpected error ends up in a file --------------------
def _log_uncaught(exc_type, exc, tb):
    if not issubclass(exc_type, KeyboardInterrupt):
        log.critical("uncaught exception", exc_info=(exc_type, exc, tb))


def _log_thread_crash(args):
    log.critical("thread %s crashed", args.thread.name if args.thread else "?",
                 exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


if not os.environ.get("GHOST_TEST"):
    import faulthandler
    sys.excepthook = _log_uncaught
    threading.excepthook = _log_thread_crash
    try:   # native crashes (CUDA, audio driver) that kill Python without a traceback: exit -1 in launcher.log
        _crash_file = open(BASE / "assistant.crash.log", "a", encoding="utf-8")
        _crash_file.write(f"\n--- {dt.datetime.now():%Y-%m-%d %H:%M:%S} start pid {os.getpid()}\n"); _crash_file.flush()
        faulthandler.enable(file=_crash_file, all_threads=True)
    except OSError:
        pass

CREATE_NO_WINDOW = 0x08000000

# --- UI event hook (set by ui.UI when the window is enabled) ----------------
_emit_fn = None


def emit(kind, **data):
    if _emit_fn:
        try:
            _emit_fn(kind, **data)
        except Exception:
            pass

# --- CUDA DLLs from pip nvidia packages -------------------------------------
def _add_cuda_dlls():
    import site
    for sp in site.getsitepackages():
        nv = Path(sp) / "nvidia"
        if nv.is_dir():
            for b in nv.glob("*/bin"):
                os.add_dll_directory(str(b))
                os.environ["PATH"] = str(b) + os.pathsep + os.environ.get("PATH", "")
_add_cuda_dlls()

def _load_cfg():
    for name in ("config.json", "config.lastgood.json", "config.json.bak"):
        try:
            return json.loads((BASE / name).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.error("cannot read %s (%r)", name, e)
    raise SystemExit("config.json is missing or broken")


CFG = _load_cfg()
ALIASES = {k: v for k, v in json.loads((BASE / "aliases.json").read_text(encoding="utf-8")).items()
           if not k.startswith("_")}
_cfg_lock = threading.Lock()


def save_config(changes=None, fn=None):
    """update config.json on disk (re-read first so other edits are kept)"""
    with _cfg_lock:
        p = BASE / "config.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        data.update(changes or {})
        if fn:
            fn(data)
        write_json_atomic(p, data)


def write_json_atomic(p, data):
    """write to a temp file then swap it in: config.json is never half-written; keeps a last-good copy"""
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        if p.exists():
            os.replace(p, p.with_suffix(".lastgood.json"))
    except OSError:
        pass
    os.replace(tmp, p)

SR = 16000
BLOCK = 512  # 32 ms = one Silero VAD frame
