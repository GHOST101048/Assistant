"""Voice assistant launcher / watchdog.

Starts assistant.py and keeps it running:
- Ghost crashes (exit code != 0)          -> start it again after 3 s
- Ghost hangs (no heartbeat for 90 s)     -> kill it (with its window processes) and start again
- Ghost closed on purpose (exit code 0: "ปิด<name>", the ✕ button, tray "ปิด <name>") -> stop
Too many crashes in a row (5 within 5 minutes) -> give up, so a broken setup does not loop forever.

Run with pythonw.exe (no console, used by the Startup shortcut) or python.exe (run_debug.bat).
"""
import ctypes
import logging
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import psutil

BASE = Path(__file__).resolve().parent
import os
GHOST = Path(os.environ.get("GHOST_SCRIPT", BASE / "assistant.py"))     # override only for tests
HEARTBEAT = BASE / ".heartbeat"
HANG_SECONDS = int(os.environ.get("GHOST_HANG_SECONDS", 90))   # engine loop silent this long -> hung
STARTUP_GRACE = 240         # first start: model loading / first-time downloads
MAX_CRASHES, CRASH_WINDOW = 5, 300
RESTART_EXIT = 3            # assistant.py "รีสตาร์ท<name>": start again at once, not a crash
STDERR_LOG = BASE / "assistant.stderr.log"   # Python errors that never reach assistant.log (import errors, hard crashes)


def assistant_name():
    """the name the user gave the assistant (config.json "assistant_name"), for the message box"""
    try:
        import json
        return json.loads((BASE / "config.json").read_text(encoding="utf-8")).get("assistant_name") or "ผู้ช่วย"
    except Exception:
        return "ผู้ช่วย"

_h = RotatingFileHandler(BASE / "launcher.log", maxBytes=512 * 1024, backupCount=1, encoding="utf-8")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=[_h, logging.StreamHandler(sys.stdout)] if sys.stdout else [_h])
log = logging.getLogger("launcher")

_mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\GHOST_VOICE_LAUNCHER")
if ctypes.windll.kernel32.GetLastError() == 183:
    log.info("launcher already running; exiting")
    sys.exit(0)


def kill_tree(pid):
    try:
        p = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    procs = p.children(recursive=True) + [p]
    for q in procs:
        try:
            q.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(procs, timeout=10)


def heartbeat_age():
    try:
        return time.time() - float(HEARTBEAT.read_text())
    except (OSError, ValueError):
        return None


def main():
    crashes = []
    restarted = False
    extra = [a for a in sys.argv[1:]]
    while True:
        try:
            HEARTBEAT.unlink()
        except OSError:
            pass
        args = [sys.executable, str(GHOST)] + extra + (["--restarted"] if restarted else [])
        started = time.time()
        try:                                                   # keep the error file small
            if STDERR_LOG.exists() and STDERR_LOG.stat().st_size > 512 * 1024:
                STDERR_LOG.replace(STDERR_LOG.with_suffix(".log.1"))
        except OSError:
            pass
        err = open(STDERR_LOG, "a", encoding="utf-8")
        err.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} start\n"); err.flush()
        console = sys.stdout is not None and sys.stdout.isatty()          # run_debug.bat: keep the console
        proc = subprocess.Popen(args, cwd=str(BASE), stderr=err, stdin=subprocess.DEVNULL,
                                stdout=None if console else subprocess.DEVNULL)
        log.info("started ghost pid %s %s", proc.pid, "(restart)" if restarted else "")
        hung = False
        last_tick = time.time()
        while proc.poll() is None:
            time.sleep(5)
            now = time.time()
            if now - last_tick > 30:                           # PC was asleep: give Ghost time to wake up
                log.info("resumed after %d s (sleep/hibernate); waiting for ghost", now - last_tick)
                HEARTBEAT.write_text(str(now)) if HEARTBEAT.exists() else None
            last_tick = now
            age = heartbeat_age()
            if age is None:                                    # still loading
                if time.time() - started > STARTUP_GRACE:
                    hung = True
            elif age > HANG_SECONDS:
                hung = True
            if hung:
                log.warning("ghost not responding (heartbeat %s s) -> restarting",
                            "missing" if age is None else round(age))
                kill_tree(proc.pid)
                break
        code = proc.poll()
        err.close()
        if not hung and code == 0:
            log.info("ghost closed normally; launcher stops")
            return
        kill_tree(proc.pid)                                    # leftovers (WebView2 helpers)
        if not hung and code == RESTART_EXIT:
            log.info("restart requested by ghost")
            restarted = True
            time.sleep(1)
            continue
        now = time.time()
        crashes = [t for t in crashes if now - t < CRASH_WINDOW] + [now]
        log.warning("ghost stopped (exit %s, hung=%s); crash %d/%d", code, hung, len(crashes), MAX_CRASHES)
        if len(crashes) >= MAX_CRASHES:
            log.error("too many crashes; giving up (see assistant.log)")
            name = assistant_name()
            ctypes.windll.user32.MessageBoxW(None, f"{name} หยุดทำงานหลายครั้งติดกัน จึงหยุดเปิดใหม่อัตโนมัติ\n"
                                             f"ดูรายละเอียดใน {BASE / 'assistant.log'}", name, 0x30)
            return
        restarted = True
        time.sleep(3)


if __name__ == "__main__":
    main()
