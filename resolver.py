"""Installed programs (list_apps.ps1) and the spoken-name -> program / website resolver."""
import json
import re
import subprocess

from rapidfuzz import fuzz, process

from core import BASE, CFG, CREATE_NO_WINDOW, log
from textutil import GENERIC_TARGETS, norm


# --- apps -------------------------------------------------------------------
def load_apps():
    out = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(BASE / "list_apps.ps1")],
        capture_output=True, creationflags=CREATE_NO_WINDOW)
    apps = json.loads(out.stdout.decode("utf-8-sig") or "[]")
    if isinstance(apps, dict):
        apps = [apps]
    log.info("Loaded %d apps", len(apps))
    return apps


class Resolver:
    """Map spoken name -> ('web', url) or ('app', app dict)."""

    def __init__(self, apps, websites, aliases):
        excluded = [e.lower() for e in CFG.get("excluded_apps", [])]
        apps = [a for a in apps if not any(e in a["name"].lower() for e in excluded)]
        self.apps = apps
        by_name = {a["name"].lower(): a for a in apps}
        self.keys = {}  # normalised key -> target
        for url, site in websites.items():
            for n in site["names"]:
                self.keys[norm(n)] = ("web", url)
        for a in apps:
            self.keys.setdefault(norm(a["name"]), ("app", a))
        self.thai = {}  # app name -> first Thai alias (what the voice says)
        missing = {}    # program not installed (any more) -> its aliases: kept for when it comes back
        for alias, app_name in aliases.items():
            if alias.startswith("_"):
                continue
            a = by_name.get(app_name.lower())
            if a:
                self.keys[norm(alias)] = ("app", a)
                if re.search(r"[฀-๿]", alias):
                    self.thai.setdefault(a["name"], alias)
            else:
                missing.setdefault(app_name, []).append(alias)
        if missing:
            # one line, not one warning per alias: the words stay in aliases.json and work again after a reinstall
            log.info("%d spoken names kept for programs not installed: %s",
                     sum(map(len, missing.values())), ", ".join(sorted(missing)))

    def spoken_name(self, app):
        return self.thai.get(app["name"], app["name"])

    def find(self, spoken, kind=None):
        cands = [spoken]
        rest = re.sub(r"^\s*(เกม|game|โปรแกรม|แอป|แอพ)\s*", "", spoken, flags=re.I)
        if rest != spoken:                       # "เกม มอนฮัน" -> "มอนฮัน"
            cands.append(rest)
        for s in list(cands):                    # "สติม ฮันไหร่" -> "สติม" (drop trailing noise words)
            toks = s.split()
            for n in range(len(toks) - 1, 0, -1):
                cands.append(" ".join(toks[:n]))
        for s in cands:
            hit = self._find(s, kind)
            if hit:
                return hit
        return None

    def find_whole(self, spoken):
        """the whole utterance is (almost) just a name, e.g. "สตีม" -> stricter than find()"""
        t = norm(spoken)
        if not t or t in GENERIC_TARGETS:
            return None
        if t in self.keys:
            return self.keys[t]
        # short everyday words sit close to short aliases: "ความ" vs Chrome's "ควม" = 86
        cut = 90 if len(t) <= 4 else 80
        best = process.extractOne(t, list(self.keys), scorer=fuzz.ratio, score_cutoff=cut)
        return self.keys[best[0]] if best else None

    def suggest(self, spoken, kind=None, n=3):
        """closest programs/sites to a word that was NOT understood (choices for the fix bubble),
        best first, one entry per target"""
        t = norm(spoken)
        if not t:
            return []
        keys = [k for k, v in self.keys.items() if kind is None or v[0] == kind]
        out, seen = [], set()
        for k, score, _ in process.extract(t, keys, scorer=fuzz.WRatio, limit=n * 6, score_cutoff=45):
            hit = self.keys[k]
            tid = (hit[0], hit[1] if hit[0] == "web" else hit[1]["name"])
            if tid not in seen:
                seen.add(tid)
                out.append(hit)
            if len(out) >= n:
                break
        return out

    def _find(self, spoken, kind=None):
        t = norm(spoken)
        if not t or t in GENERIC_TARGETS:     # "เครื่อง" is the computer, not "เครื่องพิมพ์"
            return None
        keys = {k: v for k, v in self.keys.items() if kind is None or v[0] == kind}
        if t in keys:
            return keys[t]
        # short words need a closer match: one wrong letter in "ตาน" is already 33 % ("ตาน" -> "หาน" was 67)
        # (4-5 letters keep the normal cutoff: "คอร์มา" -> โครม (67) and "ได้ตั้ง" -> ตั้งค่า (60) were right)
        cut = CFG.get("match_cutoff", 60)
        if len(t) <= 3:
            cut = max(cut, 85)
        best = process.extractOne(t, list(keys), scorer=fuzz.ratio, score_cutoff=cut)
        if not best and len(t) <= 3:
            return None
        if not best:  # spoken text has extra words, e.g. "ยูทูปแห่งไหน"
            # only keys shorter than what was said (key inside the sentence, not the reverse)
            long_keys = [k for k in keys if 4 <= len(k) <= len(t)]
            best = process.extractOne(t, long_keys, scorer=fuzz.partial_ratio, score_cutoff=80)
        if not best:
            best = process.extractOne(t, [k for k in keys if len(k) <= len(t) * 2],
                                      scorer=fuzz.WRatio, score_cutoff=80)
        if best:
            log.info("match '%s' -> '%s' (%.0f)", t, best[0], best[1])
            return keys[best[0]]
        return None
