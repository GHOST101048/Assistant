""""สแกนเครื่อง": every installed program, compared with the previous scan -> what was added / removed / updated.

The last scan is kept in programs.json (+ a short history of changes), so the comparison survives restarts.
Sources: scan_programs.ps1 (Programs & Features + Store apps) and games from list_apps.ps1 (Steam / Epic / E:\\Games)
that have no uninstall entry.
"""
import datetime as dt
import json
import re
import subprocess
import threading

from core import BASE, CREATE_NO_WINDOW, log, write_json_atomic

SNAPSHOT = BASE / "programs.json"
HISTORY_KEEP = 30
_lock = threading.Lock()

# runtimes, drivers, background services, codecs...: shown under "ระบบ" (hidden in the window by default)
_SYSTEM = re.compile(
    r"redistributable|runtime|driver|\bsdk\b|\.net|visual c\+\+|framework|service|component|webview|directx|physx|"
    r"extension|codec|add-?on|add-in|compatibility|hotplug|font|bootstrap|appruntime|platform|identityprovider|"
    r"gameinput|gamingservices|installer|enabling|winget|\bkb\d|helper|overlay", re.I)
# installed by a game store / in a games folder (Steam's uninstall entries are named "Steam App 123")
_GAME_DIR = re.compile(r"steamapps|epic games\\|\\games\\|riot games|hoyoplay\\games|gog galaxy\\games|ubisoft game", re.I)
_GUID = re.compile(r"^[0-9A-F]{8}-[0-9A-F]{4}-", re.I)


def _ps(script):
    out = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(BASE / script)],
                         capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=120)
    data = json.loads(out.stdout.decode("utf-8-sig") or "[]")
    return [data] if isinstance(data, dict) else data


def _key(name):
    """same program across scans / sources: case, punctuation and ™® ignored"""
    return re.sub(r"[^\w฀-๿]+", "", name.lower())


def _base(name):
    """name without version numbers / bitness: "Python 3.14.8" ~ "Python 3.14.9" (an update, not remove + add)"""
    n = re.sub(r"\((?:x64|x86|64-bit|32-bit|user)\)|\b(?:x64|x86)\b", "", name, flags=re.I)
    n = re.sub(r"(?i)\bv(?:ersion)?\s*\d[\w.-]*|\d+(?:\.\d+)+[\w-]*", "", n)
    return _key(n)


def _store_name(name):
    """Microsoft.WindowsCalculator -> Windows Calculator"""
    if "." not in name or " " in name:
        return name
    n = re.sub(r"^(?:Microsoft(?:Windows)?|[0-9A-F]{8})\.", "", name)
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", n).replace(".", " ")


def _date(s):
    s = (s or "").strip()
    m = re.match(r"^(\d{4})-?(\d{2})-?(\d{2})$", s)
    return f"{m[1]}-{m[2]}-{m[3]}" if m and 1 <= int(m[2]) <= 12 and 1 <= int(m[3]) <= 31 else ""


def collect(launchable=None):
    """all programs now: [{name, version, publisher, date, size_mb, kind: app|game|system, source}]"""
    items = {}
    games = {_key(a["name"]): a for a in (launchable or [])
             if a.get("source") in ("steam", "epic", "folder") or re.match(r"steam://|com\.epicgames", a.get("launch") or "")
             or _GAME_DIR.search(a.get("exe") or "")}
    for r in _ps("scan_programs.ps1"):
        name = (r.get("name") or "").strip()
        if r.get("source") == "store":
            name = _store_name(name)
        if not name:
            continue
        pub = (r.get("publisher") or "").strip()
        k = _key(name)
        if _GUID.match(pub):
            pub = ""
        if "launcher" in name.lower():
            kind = "app"                           # Epic Games Launcher lives in "Epic Games\\" too
        elif k in games or re.match(r"Steam App \d+$", r.get("key") or "") or _GAME_DIR.search(r.get("location") or ""):
            kind = "game"
        elif _SYSTEM.search(name) or (r.get("source") == "store" and re.match(r"Microsoft", pub)):
            kind = "system"
        else:
            kind = "app"
        it = {"name": name, "version": (r.get("version") or "").strip(), "publisher": pub, "date": _date(r.get("date")),
              "size_mb": round((r.get("size_kb") or 0) / 1024), "kind": kind, "source": r.get("source", "")}
        if k not in items or (it["version"] and not items[k]["version"]):
            items[k] = it
    for k, a in games.items():                      # Epic / folder games without an uninstall entry
        if k not in items:
            items[k] = {"name": a["name"], "version": "", "publisher": "", "date": "", "size_mb": 0,
                        "kind": "game", "source": a["source"]}
    return sorted(items.values(), key=lambda x: x["name"].lower())


def diff(old, new):
    """-> added, removed, updated ([{name, old, new}]) between two item lists"""
    o = {_key(x["name"]): x for x in old}
    n = {_key(x["name"]): x for x in new}
    added = [n[k] for k in n if k not in o]
    removed = [o[k] for k in o if k not in n]
    updated = [{"name": n[k]["name"], "old": o[k].get("version", ""), "new": n[k]["version"]}
               for k in n if k in o and o[k].get("version") and n[k]["version"] and o[k]["version"] != n[k]["version"]]
    # "Python 3.14.8" gone + "Python 3.14.9" new = one update
    by_base = {}
    for x in removed:
        by_base.setdefault(_base(x["name"]), []).append(x)
    for x in list(added):
        b = _base(x["name"])
        if b and by_base.get(b):
            gone = by_base[b].pop(0)
            removed.remove(gone); added.remove(x)
            same = gone.get("version", "") == x["version"]         # version kept in the name only
            updated.append({"name": x["name"], "old": gone["name"] if same or not gone.get("version") else gone["version"],
                            "new": x["name"] if same or not x["version"] else x["version"]})
    key = lambda x: x["name"].lower()
    return sorted(added, key=key), sorted(removed, key=key), sorted(updated, key=key)


def load():
    try:
        return json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def scan(launchable=None):
    """scan now, compare with the previous scan, save. Returns
    {time, prev_time, first, items, added, removed, updated, history}"""
    with _lock:
        items = collect(launchable)
        prev = load()
        now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        history = (prev or {}).get("history", [])
        if prev:
            added, removed, updated = diff(prev.get("items", []), items)
        else:
            added, removed, updated = [], [], []
        if added or removed or updated:
            history = ([{"time": now, "added": [x["name"] for x in added], "removed": [x["name"] for x in removed],
                         "updated": [x["name"] for x in updated]}] + history)[:HISTORY_KEEP]
        try:
            write_json_atomic(SNAPSHOT, {"time": now, "items": items, "history": history})
        except OSError as e:
            log.error("cannot save %s (%r)", SNAPSHOT.name, e)
        log.info("scan: %d programs, +%d -%d ~%d", len(items), len(added), len(removed), len(updated))
        return {"time": now, "prev_time": (prev or {}).get("time"), "first": prev is None, "items": items,
                "added": added, "removed": removed, "updated": updated, "history": history}


def last():
    """the saved scan without scanning again (window opened): no added / removed lists"""
    s = load()
    if not s:
        return None
    return {"time": s.get("time"), "prev_time": None, "first": False, "items": s.get("items", []),
            "added": [], "removed": [], "updated": [], "history": s.get("history", []), "saved": True}


def summary(r):
    """spoken answer"""
    n = len(r["items"])
    if r["first"]:
        return f"สแกนเสร็จแล้วครับ มีโปรแกรมทั้งหมด {n} รายการ บันทึกไว้เทียบครั้งหน้าครับ"
    parts = []
    if r["added"]:
        parts.append(f"เพิ่มมา {len(r['added'])}")
    if r["removed"]:
        parts.append(f"หายไป {len(r['removed'])}")
    if r["updated"]:
        parts.append(f"อัปเดต {len(r['updated'])}")
    if not parts:
        return f"สแกนเสร็จแล้วครับ มีโปรแกรม {n} รายการ ไม่มีอะไรเปลี่ยนจากครั้งก่อนครับ"
    return f"สแกนเสร็จแล้วครับ มีโปรแกรม {n} รายการ " + " ".join(parts) + " รายการครับ"


def chrome_profiles_found():
    """Chrome profiles on this PC (first-start page): [{"dir": "Default", "name": "Film"}, ...].
    Read from Chrome's "Local State"; [] when Chrome is not installed / never opened."""
    import os
    from pathlib import Path
    p = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data" / "Local State"
    try:
        cache = json.loads(p.read_text(encoding="utf-8")).get("profile", {}).get("info_cache", {})
    except (OSError, ValueError):
        return []
    out = [{"dir": d, "name": (i.get("name") or d).strip()} for d, i in cache.items() if isinstance(i, dict)]
    num = lambda d: int(re.sub(r"\D", "", d) or 0)          # "Profile 7" before "Profile 13"
    return sorted(out, key=lambda x: (x["dir"] != "Default", num(x["dir"])))
