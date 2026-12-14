"""Thai text helpers and the word lists commands are recognised by (no Windows, no audio)."""
import re

from rapidfuzz import fuzz


# --- text helpers -----------------------------------------------------------
_MARKS = re.compile(r"[็-์]")          # Thai tone marks / thanthakhat
_PUNCT = re.compile(r"[\s\.,!?\"'“”‘’\-:;…()\[\]]")


def norm(s: str) -> str:
    s = _MARKS.sub("", s.lower())
    return _PUNCT.sub("", s)


def norm_with_map(s: str):
    """normalised string + index map back to original positions"""
    out, idx = [], []
    low = s.lower()
    for i, ch in enumerate(low):
        if _MARKS.match(ch) or _PUNCT.match(ch):
            continue
        out.append(ch)
        idx.append(i)
    return "".join(out), idx


def has(text_n: str, *kws) -> bool:
    """keyword search; a keyword starting with 'ปิด' must not be part of 'เปิด'"""
    for k in kws:
        k = norm(k)
        if k.startswith("ปิด"):
            if re.search(r"(?<!เ)" + re.escape(k), text_n):
                return True
        elif k in text_n:
            return True
    return False


POLITE = ["ให้หน่อย", "ให้น่าย", "ให้หน่าย", "ให้นาย", "ให้หนอย", "ให้ไหน", "ให้ใน", "ให้หน่อ", "แห่งหน่อย", "แห่งไหน", "ที่ไหน", "ให้ไหร่", "ไหร่",
          "ให้นะ", "ให้ด้วย", "ด้วย", "หน่อย", "ไหน", "ครับ", "คับ", "ค่ะ", "คะ", "นะ", "ที", "ให้", "โปรแกรม", "แอป", "แอพ", "เว็บไซต์", "เว็บ"]


LEADING = ["ให้", "โปรแกรม", "แอป", "แอพ", "เว็บไซต์", "เว็บ"]
POLITE_N = {norm(p) for p in POLITE}


def strip_polite(s: str) -> str:
    s = s.strip(" ,.!?")
    changed = True
    while changed and s:
        changed = False
        for p in POLITE:
            if s.endswith(p) and len(s) > len(p):
                s = s[: -len(p)].strip(" ,.!?"); changed = True
        for p in LEADING:
            if s.startswith(p) and len(s) > len(p):
                s = s[len(p):].strip(" ,.!?"); changed = True
    return s


TH_DIGITS = {"ศูนย์": 0, "หนึ่ง": 1, "เอ็ด": 1, "สอง": 2, "ยี่": 2, "สาม": 3, "สี่": 4, "ห้า": 5,
             "หก": 6, "เจ็ด": 7, "แปด": 8, "เก้า": 9}


def parse_number(s: str):
    m = re.search(r"\d+", s)
    if m:
        return int(m.group())
    if "ร้อย" in s:
        return 100
    total, cur = 0, 0
    i = 0
    found = False
    while i < len(s):
        hit = False
        for w, v in TH_DIGITS.items():
            if s.startswith(w, i):
                cur = v; i += len(w); hit = found = True; break
        if hit:
            continue
        if s.startswith("สิบ", i):
            total += (cur or 1) * 10; cur = 0; i += 3; found = True; continue
        i += 1
    return total + cur if found else None


# --- assistant --------------------------------------------------------------
THAI_DAYS = ["จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์"]
THAI_MONTHS = ["มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน", "กรกฎาคม",
               "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม"]
# words Whisper writes instead of "เปิด" at the start of a command
UNCLEAR_OPEN = ["แต่", "วิด", "วิท", "แบบ", "เปิ", "เปล", "เป็ด", "เบิด", "เพิด", "เปิ้ด", "เผิด", "เปิส", "เปิต", "เพิ่ด"]
CONFIRM_WORDS = ["ยืนยัน", "ยืนยั่น", "ยืนยั้น", "ได้เลย", "เอาเลย", "จัดไป", "ชัวร์", "ใช่", "ตกลง", "โอเค", "ok", "yes", "แน่ใจ"]
DENY_WORDS = ["ไม่", "ยกเลิก", "ไม่เอา", "ไม่ต้อง", "หยุด", "no", "cancel"]


# words Whisper keeps mishearing (from ghost.log) -> what was said
WORD_FIXES = [
    # "ปิด หน้าตาม", "ไปหน้าต่าน", "น่าต่าง", "นาต่าง", "นะ ต่าง", "นับต่าง", "แน่ตาม", "หน้าต่อ", "อ่าต่าง", "หน้าตาดนี้"
    (re.compile(r"(?:หน้า|น่า|นา|นะ|นับ|แน่|อ่า)\s*ต(?:่าง|าง|าม|่าน|าน|่าม|่อ(?!ไป)|าด)"), "หน้าต่าง"),
    (re.compile(r"^\s*ปลิด"), "เปิด"),                         # "ปลิดเพลงให้ไหน ได้ไหม" = เปิดเพลง
]


def fix_words(cmd):
    for rx, to in WORD_FIXES:
        cmd = rx.sub(to, cmd)
    return cmd


# --- not understood -> "หมายถึง X ใช่ไหมครับ" -------------------------------------------
# built-in commands a misheard phrase may be close to (said exactly like this, they work).
# Never a command that turns the computer off: those must be said clearly.
KNOWN_COMMANDS = [
    "รีสตาร์ท{name}", "สแกนเครื่อง", "ทำอะไรได้บ้าง", "อัปเดตรายชื่อโปรแกรม",
    "เปิดหน้าต่าง", "ปิดหน้าต่าง", "ซ่อนหน้าต่าง", "ย่อหน้าต่าง", "ขยายหน้าต่าง", "คืนขนาด",
    "ชิดซ้าย", "ชิดขวา", "ไปที่เดสก์ท็อป", "ย่อหน้าต่างทั้งหมด", "คืนหน้าต่างทั้งหมด",
    "โหมดเกม", "ปิดโหมดเกม", "โหมดเรียน", "ตอบสั้น", "ตอบเต็ม",
    "ล็อกเครื่อง", "ปิดจอ", "ปิดเสียง", "เปิดเสียง", "เสียงดังขึ้น", "เสียงเบาลง",
    "เพิ่มความสว่าง", "ลดความสว่าง", "เพลงถัดไป", "เพลงก่อนหน้า", "หยุดเพลง", "เล่นเพลง",
    "แคปหน้าจอ", "กี่โมงแล้ว", "วันนี้วันอะไร", "แบตเหลือเท่าไร", "ยกเลิกเตือน",
    "ปิดอันเมื่อกี้", "ตั้งค่าไวไฟ", "บลูทูธ",
]
_KNOWN_T = list(KNOWN_COMMANDS)          # templates; set_name() fills in the assistant's name
_KNOWN_N = []
# what a word can be taught to mean in "สอนคำใหม่": every guessable command + the power ones
# (taught by hand only, and they still ask "ยืนยัน" before doing anything)
_TEACH_T = ["ปิดเครื่อง", "รีสตาร์ทเครื่อง", "สลีปเครื่อง", "ออกจากระบบ", "ยกเลิกปิดเครื่อง", "ปิด{name}"]
TEACHABLE_COMMANDS = []


# --- the assistant's name: config "assistant_name" (on screen) + "assistant_spoken" (how it is said in Thai)
# Every command with the name in it ("รีสตาร์ทโกสต์", "ปิดโกสต์", "หน้าโกสต์") is built from these.
# The lists are changed in place: ghost.py imported them with `from textutil import *`.
NAME = {"display": "ASSISTANT", "spoken": "แอสซิสแทนต์"}
NAME_FORMS = []          # normalised ways the name may be written by Whisper, longest first


def set_name(display, spoken="", variants=()):
    """variants = other spellings Whisper used for the name (learned on the first-start page)"""
    display = (display or "").strip() or "ASSISTANT"
    spoken = (spoken or "").strip() or display
    NAME["display"], NAME["spoken"] = display, spoken
    forms = {norm(display), norm(spoken)} | {norm(v) for v in variants if len(norm(v)) >= 2}
    for f in (display, spoken):
        # a silent last letter is often left out: "โกสต์" -> "โกส"
        short = re.sub(r"[ก-ฮ][ิุ]?์$", "", f.strip())
        if short != f.strip() and len(norm(short)) >= 2:
            forms.add(norm(short))
    NAME_FORMS[:] = sorted((f for f in forms if f), key=len, reverse=True)
    KNOWN_COMMANDS[:] = [t.format(name=spoken) for t in _KNOWN_T]
    _KNOWN_N[:] = [(norm(k), k) for k in KNOWN_COMMANDS]
    TEACHABLE_COMMANDS[:] = KNOWN_COMMANDS + [t.format(name=spoken) for t in _TEACH_T]


def name_words(*templates):
    """name_words("ปิด{n}") -> ["ปิดโกสต์", "ปิดโกส", "ปิดghost"]: every way of writing the name"""
    return [t.format(n=f) for t in templates for f in NAME_FORMS]


def has_name(text_n):
    return any(f in text_n for f in NAME_FORMS)


def name_heard(text):
    """first-start test: was the name in what Whisper heard? -> (ok, the word to learn if not).
    "สวัสดีจาวิด" -> (False, "จาวิด"): the greeting is not part of the name"""
    n = norm(text)
    if has_name(n):
        return True, ""
    for g in sorted((g for g in _GREETINGS if g), key=len, reverse=True):
        if n.startswith(g) and len(n) > len(g):
            n = n[len(g):]
            break
    return False, (n if 2 <= len(n) <= 20 else "")


_GREETINGS = [norm(g) for g in ("สวัสดี", "หวัดดี", "ฮัลโหล", "เฮลโหล", "เฮลโล", "ฮาโหล", "hello", "hey", "เฮ้")] + [""]


def strip_name(text):
    """push-to-talk: people still start with the name ("สวัสดีโกสต์ เปิดโครม", "ฟ้าใส ปิดเสียง").
    The name (with or without a greeting) at the start is not part of the command."""
    stripped = False
    while True:
        n, idx = norm_with_map(text)
        cut = 0
        for g in _GREETINGS:
            for f in NAME_FORMS:
                if n.startswith(g + f):
                    cut = max(cut, len(g + f))
        if not cut:
            break
        stripped = True
        rest = text[idx[cut - 1] + 1:]
        text = re.sub(r"^(?:[ก-ฮ]?[ิุ]?[็-์])+", "", rest).strip(" ,.!")    # "สวัสดีโกสท์" -> leftover "ท์"
    if stripped:
        # after the name, Whisper often adds broken copies of it: "สวัสดีโกสต์ สวัส", "… สวัสต์ สวัสดีโกสต"
        whole = [g + f for g in _GREETINGS if g for f in NAME_FORMS]
        toks = text.split()
        while toks and len(norm(toks[0])) >= 3 and any(fuzz.partial_ratio(norm(toks[0]), w) >= 85 for w in whole):
            toks.pop(0)
        text = " ".join(toks)
    return text.strip()


set_name("ASSISTANT", "แอสซิสแทนต์")


def guess_command(cmd, min_score=72, margin=8):
    """'ดิสตาร์ทโกส' -> 'รีสตาร์ทโกสต์', 'ชิดสาย' -> 'ชิดซ้าย', 'สแกนเคื่อง' -> 'สแกนเครื่อง'.
    None when nothing is close enough, or two commands are about as close (then asking would be a guess)."""
    c = norm(strip_polite(cmd))
    if len(c) < 4:
        return None
    # "เปิด ไอที" must never become "ปิดจอ": open and close are told apart even when the rest is unclear
    opening, closing = c.startswith(norm("เปิด")), c.startswith(norm("ปิด"))
    cands = [(n, k) for n, k in _KNOWN_N
             if not (opening and n.startswith(norm("ปิด"))) and not (closing and n.startswith(norm("เปิด")))]
    scored = sorted(((fuzz.ratio(c, n), k) for n, k in cands), reverse=True)
    best, second = scored[0], scored[1]
    if best[0] < min_score or best[0] - second[0] < margin:
        return None
    return best[1]


# --- small talk: polite words are not commands, but "ไม่เข้าใจคำสั่ง" is a strange answer to them
_THANKS = ["ขอบคุณ", "ขอบใจ", "แต๊งกิ้ว", "แต้งกิ้ว", "thankyou", "thanks", "thank"]
_HELLO = ["สวัสดี", "หวัดดี", "hello"]


def small_talk(cmd):
    """the reply to a short 'ขอบคุณครับ' / 'สวัสดี', or None"""
    c = norm(strip_polite(cmd))
    if not c or len(c) > 14:
        return None
    if any(norm(w) in c for w in _THANKS):
        return "ยินดีครับ"
    if any(norm(w) in c for w in _HELLO):
        return "สวัสดีครับ มีอะไรให้ช่วยครับ"
    return None


# "เปิดโครมแล้วเปิดยูทูบ" -> two commands. Split only where a new command verb follows.
CHAIN_SPLIT = re.compile(r"\s*(?:แล้วก็|แล้วค่อย|แล้ว|จากนั้น|และ)\s*(?=(?:เปิด|ปิด|สลับ|ค้นหา|เสียง|ความสว่าง|ย่อ|ขยาย|"
                         r"ชิด|เล่น|หยุด|ข้าม|ไปที่|เข้า|ล็อก|ล็อค|จับเวลา|ตั้งเวลา|เตือน))")


def split_chain(cmd):
    parts = [p.strip() for p in CHAIN_SPLIT.split(cmd) if p and p.strip()]
    return parts or [cmd]


_NUM_WORDS = r"(?:ศูนย์|หนึ่ง|เอ็ด|สอง|ยี่|สาม|สี่|ห้า|หก|เจ็ด|แปด|เก้า|สิบ|ร้อย|ครึ่ง)+"
_DUR_UNITS = re.compile(r"(ชั่วโมง|ชม\.?|นาที|วินาที|วิ)")
_DUR_MULT = {"ชั่วโมง": 3600, "ชม": 3600, "ชม.": 3600, "นาที": 60, "วินาที": 1, "วิ": 1}


def parse_duration(cmd):
    """'จับเวลา 5 นาที' -> 300, 'เตือนอีกหนึ่งชั่วโมงสามสิบนาที' -> 5400, 'ครึ่งชั่วโมง' -> 1800"""
    total, last = 0.0, 0
    for m in _DUR_UNITS.finditer(cmd):
        pre = cmd[last:m.start()]
        n = parse_number(pre)
        if n is None and "ครึ่ง" in pre:
            n = 0.5
        if n:
            total += n * _DUR_MULT[m.group(1)]
            last = m.end()
    return int(total) or None


def fmt_duration(sec):
    h, rem = divmod(int(sec), 3600)
    m, s_ = divmod(rem, 60)
    out = []
    if h:
        out.append(f"{h} ชั่วโมง")
    if m:
        out.append(f"{m} นาที")
    if s_ and not h:
        out.append(f"{s_} วินาที")
    return " ".join(out) or "0 วินาที"


def confirm_answer(answer):
    """'yes' / 'no' / None (unclear). Whisper often mishears ยืนยัน as ยืนนั่น / ยินยัน,
    so it is matched loosely; ยกเลิก / ไม่ always win."""
    a = norm(answer)
    if not a:
        return None
    if has(a, *DENY_WORDS):
        return "no"
    if has(a, *CONFIRM_WORDS):
        return "yes"
    target = norm("ยืนยัน")
    if fuzz.partial_ratio(target, a) >= 80 and len(a) <= len(target) * 3:
        return "yes"
    if any(fuzz.ratio(target, norm(t)) >= 80 for t in answer.split()):
        return "yes"
    return None


# words for "the computer" (a target that is never a program)
COMPUTER_WORDS = ["เครื่อง", "คอม", "คอมพิวเตอร์", "โน้ตบุ๊ก", "โน๊ตบุ๊ค", "คอมพ์"]
POWER_WORDS = {
    "cancel": ["ยกเลิกปิดเครื่อง", "ยกเลิกรีสตาร์ท", "ยกเลิกรีสตาร์ต", "ยกเลิกการปิดเครื่อง", "ไม่ต้องปิดเครื่อง"],
    "restart": ["รีสตาร์ท", "รีสตาร์ต", "รีสตาท", "รีสตาด", "รีสตาร์", "รีสตาต", "รีบูต", "รีบูท",
                "เริ่มเครื่องใหม่", "เปิดเครื่องใหม่", "restart", "reboot"],
    "shutdown": ["ปิดเครื่อง", "ปิดคอม", "ปิดคอมพิวเตอร์", "ปิดโน้ตบุ๊ก", "ปิดโน๊ตบุ๊ค", "shutdown", "shut down",
                 "ชัตดาวน์", "ชัตดาว", "ชัดดาวน์", "ชัดดาว", "สัดดาว", "สัตดาว", "ชักดาว", "ชัตดาวท์", "ฉัตรดาว"],
    "logout": ["ออกจากระบบ", "ล็อกเอาท์", "ล็อคเอาท์", "sign out"],
    "sleep": ["พักเครื่อง", "สลีป", "สลีพ", "สลิป", "สลิพ", "ซลีป", "sleep", "คอมหลับ", "เครื่องหลับ",
              "ให้เครื่องนอน", "ไฮเบอร์เนต"],
}


GENERIC_TARGETS = {norm(w) for w in COMPUTER_WORDS + ["หน้าต่าง", "จอ", "หน้าจอ", "โปรแกรม", "แอป"]}


def is_computer_word(target):
    """'เครื่อง', 'คือง' (misheard), 'คอม ให้ใน' -> True"""
    t = norm(strip_polite(target or ""))
    if not t or len(t) > 12:
        return False
    return any(t == norm(w) for w in COMPUTER_WORDS) or fuzz.ratio(t, norm("เครื่อง")) >= 70


def power_kind(cmd):
    """which power command was said: cancel / restart / shutdown / logout / sleep / None.
    Also catches misheard 'ปิดเทื่อง', 'ปิด คืองให้หน่อย', 'ติดเครื่อง' (ปิด heard as ติด)."""
    c = norm(cmd)
    for kind, words in POWER_WORDS.items():      # dict order: cancel is checked first
        if has(c, *words):
            return kind
    m = re.match(r"^\s*(ปิด|ติด|บิด|พิด|close)\s*(.+)$", cmd, re.I)
    if m and not c.startswith(norm("เปิด")) and is_computer_word(m.group(2)):
        return "shutdown"
    return None
