"""GHOST - Thai offline voice assistant: the engine (listening, commands, answers).
Hold Ctrl+Space and say a command, e.g. "เปิดโครม".
Normally started through launcher.py (restarts Ghost if it crashes or hangs).

Modules: core (config, logging, events) · textutil (Thai words) · speech (VAD, TTS, chimes)
         resolver (programs / websites by name) · winctl (Windows control) · ui / orb (windows)
"""
import asyncio
import ctypes
import datetime as dt
import json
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

# model downloads over plain HTTP: the Xet backend writes the 1.6 GB file at the very end, so the
# window's progress bar would sit at 0 % (must be set before huggingface_hub is imported)
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

import core
from core import (BASE, LOG_FILE, HEARTBEAT, RESTART_EXIT, CREATE_NO_WINDOW, CFG, ALIASES, SR, BLOCK, log, emit,
                  save_config, write_json_atomic)

_ui = None          # ui.UI instance (window control by voice), None when running with --no-ui

# --- single instance --------------------------------------------------------
_mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\GHOST_VOICE_ASSISTANT")
if ctypes.windll.kernel32.GetLastError() == 183 and not os.environ.get("GHOST_TEST"):  # ERROR_ALREADY_EXISTS
    log.info("assistant is already running; exiting.")
    sys.exit(0)

import numpy as np
import sounddevice as sd
import psutil
from rapidfuzz import fuzz, process
from faster_whisper import WhisperModel

from textutil import *  # noqa: F401,F403  (norm, has, strip_polite, word lists, power_kind ...)
from textutil import _DUR_UNITS, _NUM_WORDS
from speech import SileroStream, Speaker, beep, earcon, short_mode, short_ack, ALWAYS_SPEAK  # noqa: F401
from resolver import Resolver, load_apps  # noqa: F401
import scanner
from winctl import *  # noqa: F401,F403  (launch_app, close_app, press, windows, hotkey, volume ...)
import ctypes.wintypes as wt  # noqa: E402

set_name(CFG.get("assistant_name", "ASSISTANT"), CFG.get("assistant_spoken", "แอสซิสแทนต์"), CFG.get("assistant_variants", []))


def models_dir():
    """Whisper models: env GHOST_MODELS_DIR (a test copy sharing another folder's 2 GB of models),
    config "models_dir", else the models folder next to this file (downloaded on first use)"""
    d = os.environ.get("GHOST_MODELS_DIR") or CFG.get("models_dir")
    return str(Path(d) if d else BASE / "models")


def gpu_available():
    """an NVIDIA card CTranslate2 can use. Without one, the big GPU model is never downloaded:
    the small CPU model is used straight away"""
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


MODEL_BYTES = {"large-v3-turbo": 1_622_000_000, "small": 486_000_000}   # for the download progress bar
DOWNLOAD = {"name": None}          # model being downloaded right now (first use on a new PC)


def model_cached(name):
    from faster_whisper.utils import download_model
    try:
        download_model(name, local_files_only=True, cache_dir=models_dir())
        return True
    except Exception:
        return False


def fetch_model(name, progress=lambda pct, got, total: None):
    """download a Whisper model into models_dir() (same files faster-whisper fetches), reporting bytes.
    (the file size on disk can not be watched: the big file is written all at once at the end)"""
    import huggingface_hub
    from tqdm import tqdm
    from faster_whisper.utils import _MODELS

    bars = []                          # byte counters the library opens

    class Progress(tqdm):
        def __init__(self, *a, **k):
            k["file"] = open(os.devnull, "w", encoding="utf-8")     # no console under pythonw
            super().__init__(*a, **k)
            if self.unit == "B":
                bars.append(self)

        def update(self, n=1):
            r = super().update(n)
            if self.unit == "B":
                # the library counts model.bin twice (its own bar + an overall one): follow the biggest
                got = max(b.n for b in bars)
                total = max(max(b.total or 0 for b in bars), MODEL_BYTES.get(name, 0), 1)
                progress(min(99, int(got * 100 / total)), got, total)
            return r

    return huggingface_hub.snapshot_download(
        _MODELS.get(name, name), cache_dir=models_dir(), tqdm_class=Progress,
        allow_patterns=["config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.*"])


class _Downloading:
    """window shows "กำลังดาวน์โหลดโมเดลฟังเสียง 35%" while a model downloads"""
    def __init__(self, name):
        self.name, self.last = name, 0.0

    def progress(self, pct, got, total):
        if time.time() - self.last >= 0.5 or pct >= 99:
            self.last = time.time()
            emit("download", name=self.name, on=True, pct=pct, mb=got // 1_000_000, total_mb=total // 1_000_000)

    def __enter__(self):
        DOWNLOAD["name"] = self.name
        log.info("downloading model %s (first use)", self.name)
        emit("download", name=self.name, on=True, pct=0, mb=0, total_mb=MODEL_BYTES.get(self.name, 0) // 1_000_000)
        return self

    def __exit__(self, et, ev, tb):
        DOWNLOAD["name"] = None
        emit("download", name=self.name, on=False, ok=et is None, error=str(ev or "")[:120])
        log.info("model %s download %s", self.name, "done" if et is None else f"failed: {ev!r}")
        return False


class Ghost:
    def __init__(self):
        self.speaker = Speaker(CFG["voice_name"])
        self.resolver = Resolver(load_apps(), CFG["websites"], ALIASES)
        self.model_lock = threading.Lock()
        self.load_lock = threading.Lock()     # one model (re)load / unload / game switch at a time
        self.game_mode = bool(CFG.get("game_mode", False))    # remembered across restarts
        # push-to-talk only: hold the hotkey, speak, release. The microphone is closed the rest of the time
        # (it opens by itself only for the answer to a question) and Whisper is dropped after
        # idle_unload_minutes -> almost nothing used while waiting.
        self.mic_wake = threading.Event()     # Ghost asked something: open the mic for the answer
        self.proc_lock = threading.RLock()    # one utterance processed at a time (PTT + mic loop)
        self.ptt_on = False
        self.model = None
        emit("game", on=self.game_mode)
        self.audio_q = queue.Queue()
        self.awaiting = None      # None | ("confirm", fn, label) | ("profile", url, label) | ("cmd?", ...)
        self.awaiting_until = 0
        self.session_on = False   # the window shows "listening" (key held / waiting for an answer)
        self.running = True
        self.speaker.resting = self.resting_state
        self.last_use = time.time()
        self.last_speech = time.time()      # last real utterance (keep-warm does not count)
        threading.Thread(target=self._idle_saver, daemon=True, name="idle-saver").start()
        self.hotkey = CFG.get("hotkey", "ctrl+space")
        if start_hotkey(self.hotkey, self.ptt_press):
            log.info("hotkey %s: hold to talk", self.hotkey)
        else:
            log.warning("hotkey %s could not be registered (used by another program?)", self.hotkey)
            self.speaker.say(f"ใช้ปุ่ม {self.hotkey_name()} ไม่ได้ครับ เปลี่ยนปุ่มได้ในหน้าตั้งค่า")
        emit("state", state=self.resting_state())
        threading.Thread(target=self._prefetch_model, daemon=True, name="prefetch").start()

    def _prefetch_model(self):
        """a new PC: download the model now (with a progress bar) instead of on the first command"""
        try:
            if model_cached(self.wanted_model()):
                return
            self.ensure_model()
            self.last_speech = time.time()
        except Exception as e:
            log.warning("model download failed: %r", e)

    def mic_wanted(self, grace=0.0):
        """open the microphone without a key press only when Ghost asked something
        ("เปิดหรือปิดสตีมครับ", "ยืนยันไหม") and waits for the answer"""
        return isinstance(self.awaiting, tuple) and time.time() < self.awaiting_until + grace

    def _wait_active(self):
        """microphone closed; keep telling launcher.py we are alive"""
        while self.running and not self.mic_wanted():
            try:
                HEARTBEAT.write_text(str(time.time()))
            except OSError:
                pass
            self.mic_wake.wait(5)
            self.mic_wake.clear()

    # ---- free memory while nobody is using Ghost
    def _idle_saver(self):
        """idle_trim_minutes without speech   -> trim RAM (Ghost + its window if hidden)
        idle_unload_minutes without speech -> also drop the Whisper model (VRAM + ~1 GB commit);
        it loads again the moment the mic hears speech (see utterances / ensure_model)"""
        trimmed = False
        while self.running:
            time.sleep(10)
            idle = time.time() - self.last_speech
            busy = self.session_on or isinstance(self.awaiting, tuple) or self.speaker.busy.is_set()
            trim_after = CFG.get("idle_trim_minutes", 3) * 60
            unload_after = CFG.get("idle_unload_minutes", 30) * 60
            if busy or idle < trim_after:
                trimmed = False
                continue
            if unload_after and idle >= unload_after and self.model is not None:
                self.unload_model(f"idle {idle // 60:.0f} min")
                trimmed = False                   # trim again right after the unload
            if trim_after and not trimmed:
                trim_memory(with_window=not (_ui and _ui.full_visible))
                trimmed = True

    def unload_model(self, why="idle"):
        import gc
        with self.load_lock, self.model_lock:
            if self.model is None:
                return
            self.model = None
            gc.collect()
        log.info("%s: Whisper unloaded to free memory", why)

    def ensure_model(self):
        """load Whisper again after an idle unload (called on speech start and before decoding)"""
        if self.model is not None:
            return
        if DOWNLOAD["name"] and time.time() - getattr(self, "_dl_said", 0) > 20:
            self._dl_said = time.time()
            self.speaker.say("กำลังดาวน์โหลดโมเดลฟังเสียงครั้งแรกอยู่ครับ รอสักครู่")
        self.last_speech = time.time()            # so the idle saver does not unload it right away
        with self.load_lock:
            if self.model is not None:            # another thread just loaded it
                return
            t = time.time()
            m = self._load_game_model() if self.game_mode else self._load_model()
            with self.model_lock:
                self.model = m
            log.info("Whisper reloaded after idle in %.1f s", time.time() - t)

    def resting_state(self):
        return "asking" if isinstance(self.awaiting, tuple) else "standby"

    def set_session(self, on):
        if on != self.session_on:
            self.session_on = on
            emit("session", active=on)
        emit("state", state=self.resting_state() if on else "standby")

    @staticmethod
    def _whisper(name, **kw):
        """load from the local models folder first (works offline, no network wait at start);
        download only if it is not there yet"""
        try:
            return WhisperModel(name, download_root=models_dir(), local_files_only=True, **kw)
        except Exception as e:
            if "cuda" in repr(e).lower() or "cublas" in repr(e).lower():
                raise
            log.info("model %s not cached (%r); downloading", name, e)
        with _Downloading(name) as d:
            fetch_model(name, d.progress)
        return WhisperModel(name, download_root=models_dir(), local_files_only=True, **kw)

    def wanted_model(self):
        """the model the next load will use (no NVIDIA card -> the small CPU one)"""
        if self.game_mode or (CFG.get("device") == "cuda" and not gpu_available()):
            return CFG.get("game_model", "small")
        return CFG["whisper_model"]

    def _load_model(self):
        if CFG.get("device") == "cuda" and not gpu_available():
            log.info("no NVIDIA GPU: using the small CPU model")
            return self._load_game_model()
        try:
            m = self._whisper(CFG["whisper_model"], device=CFG["device"], compute_type=CFG["compute_type"])
            m.transcribe(np.zeros(SR, dtype=np.float32), language="th")  # warm-up / verify CUDA
            log.info("Whisper %s on %s", CFG["whisper_model"], CFG["device"])
            return m
        except Exception as e:
            log.warning("GPU load failed (%s); falling back to CPU", e)
            return self._load_game_model()

    @staticmethod
    def _load_game_model():
        """small Whisper on the CPU: no VRAM used, so games get the whole GPU"""
        m = Ghost._whisper(CFG.get("game_model", "small"), device="cpu", compute_type="int8",
                           cpu_threads=CFG.get("game_cpu_threads", 4))
        log.info("Whisper %s on cpu (game mode)", CFG.get("game_model", "small"))
        return m

    def set_game_mode(self, on, announce=True):
        """switch Whisper between the GPU (normal) and a small CPU model (game mode)"""
        on = bool(on)
        if on == self.game_mode:
            if announce:
                self.speaker.say("โหมดเกมเปิดอยู่แล้วครับ" if on else "โหมดเกมปิดอยู่แล้วครับ")
            return
        if announce:
            self.speaker.say("กำลังเปิดโหมดเกมครับ" if on else "กำลังปิดโหมดเกมครับ")
        import gc
        with self.load_lock, self.model_lock:
            old, self.model = self.model, None
            del old
            gc.collect()                                  # frees the GPU memory of the big model
            try:
                self.model = self._load_game_model() if on else self._load_model()
                self.game_mode = on
            except Exception:
                log.exception("game mode switch failed")
                self.model = self._load_model() if on else self._load_game_model()
                self.speaker.say("สลับโหมดไม่สำเร็จครับ")
                return
        CFG["game_mode"] = on
        save_config({"game_mode": on})
        emit("game", on=on)
        if announce:
            self.speaker.say("เปิดโหมดเกมแล้วครับ ใช้ซีพียูแทนการ์ดจอครับ" if on
                             else "ปิดโหมดเกมแล้วครับ กลับมาใช้การ์ดจอตามปกติครับ")

    # ---- audio capture with simple energy VAD
    def _callback(self, indata, frames, t, status):
        # runs in real time on the audio thread: drop what the mic hears while Ghost is talking,
        # otherwise it queues up and gets transcribed after the reply (echo + delayed commands)
        if self.speaker.busy.is_set() or time.time() < self.speaker.quiet_until:
            self.audio_q.put(None)
            return
        self.audio_q.put(indata[:, 0].copy())

    def utterances(self):
        pre = []
        buf = []
        in_speech = False
        silence = 0.0
        voiced = 0.0
        noise = 0.005
        blk_s = BLOCK / SR
        last_hb = 0.0
        vad = None
        if CFG.get("vad", "silero") == "silero":
            try:
                vad = SileroStream()
                log.info("VAD: Silero")
            except Exception as e:
                log.warning("Silero VAD unavailable (%r); using loudness VAD", e)
        p_on, p_off = CFG.get("vad_on", 0.5), CFG.get("vad_off", 0.35)
        while self.running:
            if not self.mic_wanted():
                self._wait_active()                  # push-to-talk idle: microphone stays closed
                continue
            try:
                sd._terminate(); sd._initialize()        # fresh device list (headset plugged/unplugged)
                stream = sd.InputStream(samplerate=SR, channels=1, dtype="float32", blocksize=BLOCK,
                                        device=CFG.get("mic_device"), callback=self._callback)
                stream.start()
            except Exception as e:
                log.warning("microphone unavailable (%r); retrying in 3 s", e)
                try:
                    HEARTBEAT.write_text(str(time.time()))
                except OSError:
                    pass
                time.sleep(3)
                continue
            log.info("Listening... (%s)", sd.query_devices(kind="input")["name"])
            mic_id = default_mic_id() if CFG.get("mic_device") is None else None
            last_audio = time.time()
            pre.clear(); buf = []; in_speech = False
            if vad:
                vad.reset()
            try:
                while self.running:
                    try:
                        b = self.audio_q.get(timeout=1)
                    except queue.Empty:
                        b = False
                    now = time.time()
                    if now - last_hb > 5:                    # tell launcher.py we are alive
                        last_hb = now
                        try:
                            HEARTBEAT.write_text(str(now))
                        except OSError:
                            pass
                        # headset plugged in / Bluetooth connected: follow Windows' default microphone
                        if mic_id and not in_speech and default_mic_id() not in (None, mic_id):
                            log.info("default microphone changed; reopening")
                            break
                    if getattr(self, "mic_reopen", False) and not in_speech:
                        self.mic_reopen = False
                        log.info("microphone setting changed; reopening")
                        break
                    if not self.mic_wanted(grace=1.0):       # answer window over -> close the mic
                        if not in_speech:
                            log.info("microphone closed")
                            break
                    if b is False:                           # no blocks at all: the stream died
                        if now - last_audio > 5:
                            log.warning("microphone stopped sending audio; reopening")
                            break
                        continue
                    last_audio = now
                    if b is None:                            # Ghost was speaking -> reset the detector
                        pre.clear(); buf.clear(); in_speech = False
                        if vad:
                            vad.reset()
                        continue
                    rms = float(np.sqrt(np.mean(b * b)))
                    if self.session_on:
                        emit("level", value=round(rms, 4))
                    if vad:
                        p = vad(b)
                        start = p >= p_on and rms >= CFG.get("vad_min_rms", 0.003)   # ignore far-away murmur
                        quiet = p < p_off
                    else:
                        thr = max(CFG["min_threshold"], noise * 3.0)
                        if not in_speech:
                            noise = 0.97 * noise + 0.03 * rms if rms < thr else noise
                        start = rms > thr
                        quiet = rms < thr
                    if not in_speech:
                        pre.append(b); pre = pre[-16:]          # ~0.5 s pre-roll: keeps the first syllable
                        if start:
                            in_speech = True; buf = pre[:]; silence = 0.0; voiced = 0.0
                            if self.model is None and not self.load_lock.locked():
                                # model was unloaded while idle: load it while the user is still
                                # talking, so most of the load time is hidden behind the sentence
                                log.info("speech after idle: reloading Whisper")
                                threading.Thread(target=self.ensure_model, daemon=True).start()
                    else:
                        buf.append(b)
                        silence = silence + blk_s if quiet else 0.0
                        if not quiet:
                            voiced += blk_s
                        dur = len(buf) * blk_s
                        if silence >= CFG["silence_seconds"] or dur >= CFG["max_utterance_seconds"]:
                            in_speech = False
                            if voiced >= 0.25:                # real speech, not a click
                                if self.session_on:
                                    emit("state", state="processing")
                                yield np.concatenate(buf)
                                if self.session_on and not self.speaker.busy.is_set():
                                    emit("state", state=self.resting_state())
                            buf = []; pre = []
                            if vad:
                                vad.reset()
            finally:
                try:
                    stream.abort(); stream.close()
                except Exception:
                    pass
                while not self.audio_q.empty():
                    self.audio_q.get_nowait()

    def transcribe(self, audio):
        self.ensure_model()                               # unloaded after a long idle -> load now
        with self.model_lock:                             # the model may be swapped by game mode
            self.last_use = self.last_speech = time.time()
            if self.model is None:
                raise RuntimeError("Whisper model is not loaded")
            # without_timestamps + max_new_tokens: when Whisper starts looping ("ปิด ปิด ปิด ...")
            # it used to decode up to ~450 tokens = 3-4 s; a spoken command never needs more than ~40
            segs, _ = self.model.transcribe(audio, language=CFG["language"], beam_size=CFG.get("beam_size", 5),
                                            condition_on_previous_text=False, vad_filter=False,
                                            temperature=(0.0, 0.2, 0.4),   # fewer slow retries
                                            without_timestamps=True,
                                            max_new_tokens=CFG.get("max_new_tokens", 40),
                                            hotwords=self.hotwords())
            segs = list(segs)
        # Silero already decided this is speech, so only drop segments Whisper is really unsure of
        parts = []
        for sg in segs:
            if sg.no_speech_prob < 0.8 and sg.avg_logprob > -1.5:
                parts.append(sg.text)
            else:
                log.info("dropped low-confidence: %s (nsp=%.2f lp=%.2f)", sg.text, sg.no_speech_prob, sg.avg_logprob)
        text = "".join(parts)
        text = re.sub(r"[^\u0E00-\u0E7Fa-zA-Z0-9\s.,!?%-]", "", text).strip()   # drop Arabic/CJK hallucinations
        text, self.last_looped = self.cut_loop(text)
        text = self.collapse_repeats(text)
        # guard against Whisper echoing the hint list back on noise
        if CFG.get("hotwords") and fuzz.partial_ratio(norm(text), norm(CFG["hotwords"])) > 95 and len(norm(text)) > 25:
            log.info("dropped hint echo: %s", text)
            return ""
        return text

    @staticmethod
    def hotwords():
        """config "hotwords" + the assistant's name (people often start with it)"""
        h = (CFG.get("hotwords") or "").strip()
        return (h + " " + NAME["spoken"]).strip() or None

    LOOP_WORD = re.compile(r"(?<!\S)(\S+)(?:\s+\1(?!\S)){3,}")     # a word 4+ times: "โดย โดย โดย โดย"
    LOOP_GLUED = re.compile(r"(\D{2,12}?)\1{3,}")                   # a chunk glued 4+ times: "ฮันเตอร์ฮันเตอร์..."

    def cut_loop(self, text):
        """Whisper stuck in a loop = it was guessing from noise. Keep only what came before the loop
        Returns (text, looped)."""
        hits = [m for m in (self.LOOP_WORD.search(text), self.LOOP_GLUED.search(text)) if m]
        if not hits:
            return text, False
        m = min(hits, key=lambda m: m.start())
        before = text[:m.start()].strip()
        log.info("loop cut: %s -> %s", text[:80], before)
        return before, True

    @staticmethod
    def collapse_repeats(text):
        """Whisper loops on noise: 'พอแล้ว ไฟ ไฟ ไฟ ไฟ ...' -> 'พอแล้ว ไฟ'.
        Words repeated 3+ times in a row, or a chunk glued 4+ times ('ไฟไฟไฟไฟ'), become one."""
        before = text
        text = re.sub(r"(?<!\S)(\S+)(?:\s+\1(?!\S)){2,}", r"\1", text)
        text = re.sub(r"(\D{1,12}?)\1{3,}", r"\1", text)
        text = re.sub(r"\s{2,}", " ", text).strip()
        if text != before:
            log.info("collapsed repeats: %s -> %s", before[:80], text)
        return text

    # ---- main loop
    def is_echo(self, text):
        """the mic picked up Ghost's own reply from the speakers (2026-12-12: "ไม่พบโครว่ายนะ ทุกคนแล้วครับ")"""
        said, when = getattr(self.speaker, "last_text", ""), getattr(self.speaker, "last_end", 0.0)
        if not said or time.time() - when > CFG.get("echo_window_seconds", 4):
            return False
        t, sn = norm(text), norm(said)
        # an echo is a big part of the sentence; one word of it is the user answering
        # ("ยืนยัน" after "…พูดว่า ยืนยัน")
        if len(t) < 4 or len(t) < len(sn) * 0.5:
            return False
        return fuzz.partial_ratio(t, sn) >= 80 and len(t) <= len(sn) * 1.3

    def hotkey_name(self):
        return self.hotkey.replace("+", " ").title()

    def run(self):
        log.info("ready: hold %s to talk", self.hotkey)
        for audio in self.utterances():
            if not self.mic_wanted(grace=3.0):
                continue
            try:
                text = self.transcribe(audio)
            except Exception:
                log.exception("transcribe failed")
                continue
            if not text:
                continue
            self.process_text(text, looped=getattr(self, "last_looped", False))
            if not self.running:
                break

    # ---- push-to-talk: hold the hotkey while speaking
    def ptt_press(self):
        """hotkey went down (WM_HOTKEY). Records on its own thread until the main key is released."""
        if self.ptt_on:
            return
        self.ptt_on = True
        threading.Thread(target=self._ptt_record, daemon=True, name="ptt").start()

    def _ptt_record(self):
        try:
            audio, held = self._ptt_capture()
            if audio is None:
                return
            if held < 0.35 or len(audio) < SR * 0.3:
                log.info("push-to-talk: key tapped (%.2f s), nothing recorded", held)
                emit("reply", text=f"กด {self.hotkey_name()} ค้างไว้ระหว่างพูดครับ")
                return
            rms = float(np.sqrt(np.mean(audio * audio)))
            voiced = self.voiced_seconds(audio)
            if rms < CFG.get("vad_min_rms", 0.003) or voiced < 0.25:
                # no speech: Whisper would make up text from the hotwords
                log.info("push-to-talk: no speech (rms %.4f, voiced %.2f s)", rms, voiced)
                emit("reply", text="ไม่ได้ยินเสียงพูดครับ")
                return
            emit("state", state="processing")
            self.last_speech = time.time()
            text = self.transcribe(audio)
            if not text:
                emit("reply", text="ไม่ได้ยินชัดครับ ลองใหม่อีกครั้งครับ")
                return
            self.process_text(text, looped=getattr(self, "last_looped", False), ptt=True)
        except Exception:
            log.exception("push-to-talk failed")
        finally:
            self.ptt_on = False
            if not isinstance(self.awaiting, tuple):
                self.set_session(False)
            emit("state", state=self.resting_state())

    def voiced_seconds(self, audio):
        """how much of a recording is speech (Silero VAD); -1 check skipped = VAD unavailable"""
        try:
            if not hasattr(self, "_ptt_vad"):
                self._ptt_vad = SileroStream()
            vad = self._ptt_vad
            vad.reset()
            n = len(audio) // BLOCK
            on = CFG.get("vad_on", 0.5)
            return sum(1 for i in range(n) if vad(audio[i * BLOCK:(i + 1) * BLOCK]) >= on) * BLOCK / SR
        except Exception as e:
            log.warning("VAD check failed (%r); keeping the recording", e)
            return 99.0

    def _ptt_capture(self):
        """record while the hotkey's main key is held -> (audio, seconds held); audio None = no mic"""
        vk = parse_hotkey(self.hotkey)[1]
        u = ctypes.WinDLL("user32")
        chunks, t0 = [], time.time()
        threading.Thread(target=self._ptt_warm, daemon=True).start()   # load / wake the GPU meanwhile
        self.set_session(True)
        emit("state", state="listening")

        def cb(indata, frames, t, status):
            b = indata[:, 0].copy()
            chunks.append(b)
            emit("level", value=round(float(np.sqrt(np.mean(b * b))), 4))
        try:
            sd._terminate(); sd._initialize()                # current default mic (headset plugged in?)
            stream = sd.InputStream(samplerate=SR, channels=1, dtype="float32", blocksize=BLOCK,
                                    device=CFG.get("mic_device"), callback=cb)
            stream.start()
        except Exception as e:
            log.warning("push-to-talk: microphone unavailable (%r)", e)
            self.speaker.say("เปิดไมค์ไม่ได้ครับ ตรวจสอบไมโครโฟนด้วยครับ")
            return None, 0.0
        try:
            threading.Thread(target=lambda: winsound.PlaySound(earcon("listen"), winsound.SND_MEMORY),
                             daemon=True).start()
            limit = CFG.get("max_utterance_seconds", 12) + 3
            while u.GetAsyncKeyState(vk) & 0x8000 and time.time() - t0 < limit:
                time.sleep(0.02)
            time.sleep(0.15)                                 # the last syllable is often said while releasing
        finally:
            try:
                stream.stop(); stream.close()
            except Exception:
                pass
        held = time.time() - t0
        skip = int(0.12 * SR / BLOCK)                        # the start beep
        audio = np.concatenate(chunks[skip:]) if len(chunks) > skip else np.zeros(0, np.float32)
        return audio, held

    def _ptt_warm(self):
        """key down: make sure Whisper is loaded, and give a sleeping laptop GPU a tiny job so it is
        clocked up when the real audio arrives (first command after a pause took ~5 s otherwise)"""
        try:
            self.ensure_model()
            if self.model is not None and not self.game_mode and self.model_lock.acquire(blocking=False):
                try:
                    list(self.model.transcribe(np.zeros(SR // 2, np.float32), language="th", beam_size=1,
                                               without_timestamps=True)[0])
                finally:
                    self.model_lock.release()
        except Exception as e:
            log.warning("push-to-talk warm-up failed: %r", e)

    def process_text(self, text, looped=False, ptt=False):
        """one heard utterance -> answer / command. looped = Whisper was looping on noise:
        only clear commands run, nothing is asked back and nothing says 'ไม่เข้าใจ'.
        ptt = said while holding the talk key (or typed). Without it the text came from the mic opened
        for an answer: anything else is ignored."""
        with self.proc_lock:
            try:
                self._process_text(text, looped, ptt)
            finally:
                if isinstance(self.awaiting, tuple):
                    self.mic_wake.set()                    # Ghost asked something: open the mic for the answer

    def _process_text(self, text, looped=False, ptt=False):
        log.info("HEARD: %s%s%s", text, " (loop)" if looped else "", " (ptt)" if ptt else "")
        if getattr(self, "setup_listening", False) and ptt:   # first-start page: "say the name"
            ok, word = name_heard(text)
            log.info("setup: name test '%s' -> %s", text, "ok" if ok else f"not heard (learn '{word}')")
            emit("setup_heard", text=text, ok=ok, word=word)
            return
        if not ptt and self.is_echo(text):
            log.info("dropped echo of Ghost's own voice: %s", text)
            return
        now = time.time()
        if self.awaiting and now > self.awaiting_until:
            self.awaiting = None
        if isinstance(self.awaiting, tuple):
            kind, arg, label = self.awaiting
            self.awaiting = None
            # "สวัสดีโกสต์ ยืนยัน" -> "ยืนยัน", but a bare "โกสต์" stays: it can be a Chrome profile's name
            answer = strip_name(text) or text.strip()
            emit("heard", text=answer)
            if kind == "confirm":                      # waiting for yes/no
                self.answer_confirm(arg, label, answer)
            elif kind == "profile":                    # waiting for a Chrome profile name
                prof = self.match_profile(strip_polite(answer))
                if prof:
                    self.chrome(prof, arg, label)
                else:
                    self.speaker.say("ไม่พบโปรไฟล์นั้น ยกเลิกแล้วครับ")
            elif kind in ("open?", "openclose"):        # answer to "เปิด X ใช่ไหม" / "เปิดหรือปิด X"
                self.answer_ask(kind, arg, answer)
            elif kind == "cmd?":                       # answer to "หมายถึง X ใช่ไหมครับ"
                self.answer_guess(arg, label, answer)
            return
        if not ptt:
            log.info("ignored (nothing was asked): %s", text)
            return
        cmd = strip_name(text)                         # "สวัสดีโกสต์ เปิดโครม" -> "เปิดโครม"
        if not cmd:                                    # only the name
            emit("heard", text=text)
            if short_mode():
                emit("reply", text="ครับ มีอะไรให้ช่วยครับ?")
            else:
                self.speaker.say("ครับ", show="ครับ มีอะไรให้ช่วยครับ?")
            return
        self.awaiting = None
        emit("heard", text=cmd)
        try:
            ok = self.handle_chain(cmd, explicit=not looped, strict=looped)
            if ok is False:
                emit("ignored", text=cmd)          # shows in the LOG so the word can be taught
            elif not looped and not isinstance(self.awaiting, tuple):
                self.count_use(cmd)
            emit("state", state=self.resting_state())
        except Exception:
            log.exception("command failed")
            self.speaker.say("ขอโทษครับ ทำคำสั่งนี้ไม่สำเร็จ")

    CHROME_WORDS = ["กูเกิลโครม", "โครม", "โคม", "โครท", "google chrome", "chrome", "chome"]

    def open_chrome_profile(self, target):
        """'โครม ฟิล์ม' -> chrome.exe --profile-directory=Default"""
        t = target.strip()
        for w in self.CHROME_WORDS:
            if t.lower().startswith(w):
                rest = norm(t[len(w):])
                break
        else:
            return False
        rest = re.sub(r"^(ใน|ที่|โปรไฟล์|profile)+", "", rest)
        if not rest:
            return False
        prof = self.match_profile(rest)
        if not prof:
            return False
        self.chrome(prof, None, ("", "Chrome"))
        return True

    # ---- Chrome profiles
    def profile_keys(self):
        return {norm(a): prof for prof, names in CFG.get("chrome_profiles", {}).items() for a in names}

    def match_profile(self, spoken):
        # answers like "เปิดในฟิล์ม", "ในโครมฟิล์ม", "ใช้โปรไฟล์ฟิล์ม" -> keep only the profile name
        t = re.sub(r"^(" + "|".join(norm(w) for w in (
            "เปิด", "ใช้", "อยู่", "ใน", "ที่", "ด้วย", "เอา", "กูเกิล", "โครม", "โคม", "chrome", "chome",
            "โปรไฟล์", "profile", "อัน", "ของ")) + r")+", "", norm(spoken))
        if not t:
            return None
        keys = self.profile_keys()
        best = process.extractOne(t, list(keys), scorer=fuzz.ratio, score_cutoff=60)
        return keys[best[0]] if best else None

    def split_profile(self, text):
        """'ยูทูบ ใน ฟิล์ม' -> ('ยูทูบ', 'Default'); no profile -> (text, None)"""
        for alias, prof in sorted(((a, p) for p, ns in CFG.get("chrome_profiles", {}).items() for a in ns),
                                  key=lambda x: -len(x[0])):
            m = re.search(r"\s*(?:ใน|ที่|ด้วย|in)?\s*(?:โครม|โคม|chrome|chome)?\s*(?:โปรไฟล์|profile)?\s*"
                          + re.escape(alias) + r"\s*$",
                          text, re.I)
            if m and m.start() > 0:
                return text[:m.start()].strip(), prof
        return text, None

    @staticmethod
    def profile_label(prof):
        return CFG.get("chrome_profile_labels", {}).get(prof, prof)

    def chrome_exe(self):
        return next((a["exe"] for a in self.resolver.apps if a["name"] == "Google Chrome" and a.get("exe")),
                    r"C:\Program Files\Google\Chrome\Application\chrome.exe")

    def chrome(self, prof, url, label):
        """label = (Thai text for the voice, display text for the window)"""
        speak, show = label
        args = [self.chrome_exe(), f"--profile-directory={prof}"] + ([url] if url else [])
        subprocess.Popen(args, creationflags=CREATE_NO_WINDOW)      # open first, talk after
        log.info("chrome %s -> %s", prof, url)
        pname = CFG["chrome_profiles"][prof][0]
        plabel = self.profile_label(prof)
        if speak:
            self.speaker.say(f"{speak} ในโครม{pname} ให้แล้วครับ", show=f"{show} ใน Chrome {plabel} ให้แล้วครับ")
        else:
            self.speaker.say(f"เปิดโครม{pname} ให้แล้วครับ", show=f"เปิด Chrome {plabel} ให้แล้วครับ")

    def open_url(self, url, label, spoken_prof=None, site_url=None):
        """open url in the site's fixed profile, the spoken profile, or ask which one"""
        fixed = CFG["websites"].get(site_url or url, {}).get("profile")
        prof = fixed or spoken_prof
        profiles = CFG.get("chrome_profiles") or {}
        if prof and prof not in profiles:
            prof = None                                  # a profile from someone else's config
        if not prof and len(profiles) == 1:
            prof = next(iter(profiles))                  # only one profile: nothing to ask
        if prof:
            self.chrome(prof, url, label)
        elif not profiles:                               # a new PC: no Chrome profiles set up -> default browser
            webbrowser.open(url)
            log.info("browser -> %s", url)
            self.speaker.say(f"{label[0]}ให้แล้วครับ", show=f"{label[1]} ให้แล้วครับ")
        else:
            self.awaiting = ("profile", url, label)
            self.awaiting_until = time.time() + 12
            labels = " / ".join(self.profile_label(p) for p in CFG["chrome_profiles"])
            # short question for the voice; the profile names are shown in the window
            self.speaker.say(f"{label[0]}ในไหนครับ", show=f"{label[1]} ในไหนครับ? ({labels})")
            emit("state", state="asking")

    def open_hit(self, hit, prof=None):
        kind, obj = hit
        if kind == "web":
            site = CFG["websites"][obj]
            self.open_url(obj, (f"เปิด{site['names'][0]}", f"เปิด {site.get('label', site['names'][0])}"), prof)
        else:
            launch_app(obj)
            self.last_opened = obj                    # "ปิดอันเมื่อกี้"
            self.speaker.say(f"เปิด{self.resolver.spoken_name(obj)}ให้แล้วครับ", show=f"เปิด {obj['name']} ให้แล้วครับ")

    def close_hit(self, app):
        sp = self.resolver.spoken_name(app)
        if close_app(app):
            self.speaker.say(f"ปิด{sp}ให้แล้วครับ", show=f"ปิด {app['name']} ให้แล้วครับ")
        else:
            self.speaker.say(f"{sp}ไม่ได้เปิดอยู่ หรือปิดไม่ได้ครับ",
                             show=f"{app['name']} ไม่ได้เปิดอยู่ หรือปิดไม่ได้ครับ")

    def hit_name(self, hit):
        """(spoken Thai name, display name) of a resolver hit"""
        kind, obj = hit
        if kind == "web":
            site = CFG["websites"][obj]
            return site["names"][0], site.get("label", site["names"][0])
        return self.resolver.spoken_name(obj), obj["name"]

    def ask(self, kind, hit, heard=""):
        """unclear command but a known program/site was heard: ask instead of guessing
        kind "open?"     -> "เปิด OBS ใช่ไหมครับ"   (answer ใช่/ครับ/เปิด...)
        kind "openclose" -> "เปิดหรือปิดสตีมครับ"   (answer เปิด / ปิด)
        heard = the word that was matched to `hit`: learned when the answer is yes"""
        self.ask_heard = heard
        sp, show = self.hit_name(hit)
        self.awaiting = (kind, hit, sp)
        self.awaiting_until = time.time() + CFG["follow_up_seconds"] + 5
        if kind == "openclose":
            self.speaker.say(f"เปิดหรือปิด{sp}ครับ", show=f"เปิด หรือ ปิด {show} ครับ?")
        else:
            self.speaker.say(f"เปิด{sp}ใช่ไหมครับ", show=f"เปิด {show} ใช่ไหมครับ?")
        emit("state", state="asking")

    def answer_ask(self, kind, hit, answer):
        a = norm(answer)
        if self.is_new_command(answer, hit):
            # not an answer but a new command, e.g. "ปิดคอม" after "เปิดหรือปิดปริ้นเตอร์ครับ"
            log.info("answer is a new command: %s", answer)
            return self.handle(answer)
        no = has(a, "ไม่", "ยกเลิก", "no")
        if kind == "openclose":
            if not no and has(a, "เปิด", "open"):          # check เปิด first: it contains ปิด
                self.learn(hit)
                return self.open_hit(hit)
            if not no and (has(a, "ปิด", "close") or re.match(r"^(ติด|บิด|พิด)", a)):
                self.learn(hit)
                return self.close_hit(hit[1])
        elif not no and has(a, *CONFIRM_WORDS, "ครับ", "คับ", "เปิด", "เอา", "ได้", "ถูก"):
            self.learn(hit)
            return self.open_hit(hit)
        self.speaker.say("ยกเลิกแล้วครับ")

    # ---- most used commands (buttons in the window)
    USAGE_FILE = BASE / "usage.json"
    NO_FAVORITE = ("ปิดเครื่อง", "รีสตาร์ท", "สลีป", "ปิดผู้ช่วย", "ยืนยัน", "ยกเลิก", "ทำอะไรได้บ้าง",
                   "ขอบคุณ", "ขอบใจ", "สวัสดี", "หวัดดี")

    def count_use(self, cmd):
        """remember commands that worked; the window shows the most used ones as buttons"""
        key = strip_name(strip_polite(fix_words(cmd))).strip()
        if not (3 <= len(norm(key)) <= 40) or any(x in key for x in self.NO_FAVORITE) \
                or (has_name(norm(key)) and has(norm(key), "ปิด", "รีสตาร์ท")):
            return
        if not hasattr(self, "usage"):
            try:
                self.usage = json.loads(self.USAGE_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.usage = {}
        self.usage[key] = self.usage.get(key, 0) + 1
        try:
            write_json_atomic(self.USAGE_FILE, self.usage)
        except Exception as e:
            log.warning("could not save usage: %r", e)
        emit("favorites", items=self.favorites())

    def favorites(self, n=8):
        if not hasattr(self, "usage"):
            try:
                self.usage = json.loads(self.USAGE_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.usage = {}
        # one entry per normalised command ("เปิด สตีม" = "เปิดสตีม"): keep the most used spelling
        best = {}
        for k, v in self.usage.items():
            nk = norm(k)
            tot, top, topv = best.get(nk, (0, k, 0))
            best[nk] = (tot + v, k if v > topv else top, max(v, topv))
        ranked = sorted(best.values(), key=lambda x: -x[0])
        return [k for _, k, _ in ranked[:n]]

    def run_typed(self, text):
        """a command from a window button / typed: same path as a spoken one"""
        log.info("TYPED: %s", text)
        self.process_text(text, ptt=True)

    # ---- settings page (window)
    SETTINGS = {   # key: (type, needs restart)
        "reply_style": (str, False), "bubble_enabled": (bool, False),
        "assistant_name": (str, False), "assistant_spoken": (str, False),
        "mic_device": (object, False), "widget_size": (int, True), "hotkey": (str, True),
        "idle_unload_minutes": (int, False), "match_cutoff": (int, False),
    }

    def get_settings(self):
        out = {k: CFG.get(k) for k in self.SETTINGS}
        out["reply_style"] = CFG.get("reply_style", "short")
        out["assistant_name"], out["assistant_spoken"] = NAME["display"], CFG.get("assistant_spoken", "")
        out["bubble_enabled"] = CFG.get("bubble_enabled", True)
        out["mics"] = list_mics()
        out["taught"] = (sorted(ALIASES.items(), key=lambda kv: kv[1].lower())
                         + [(w, "⚙ คำสั่ง: " + c) for w, c in self.learned_list()])
        out["websites"] = [{"url": u, "label": w.get("label", ""), "names": w["names"], "profile": w.get("profile")}
                           for u, w in CFG["websites"].items()]
        out["profiles"] = {k: v for k, v in CFG.get("chrome_profiles", {}).items()}
        return out

    def set_setting(self, key, value):
        """returns a message for the window; 'restart' in it = needs a restart to apply"""
        if key not in self.SETTINGS:
            return "ตั้งค่านี้ไม่ได้"
        kind, restart = self.SETTINGS[key]
        try:
            if kind is int:
                value = int(value)
                lo, hi = {"widget_size": (48, 260), "idle_unload_minutes": (0, 240), "match_cutoff": (40, 95)}[key]
                if not lo <= value <= hi:
                    return f"ค่าต้องอยู่ระหว่าง {lo}–{hi}"
            elif kind is bool:
                value = bool(value)
            elif key == "hotkey":
                parse_hotkey(value)                    # raises on a bad key name
            elif key == "mic_device":
                value = None if value in (None, "", "default") else int(value)
        except (ValueError, TypeError) as e:
            return f"ค่าไม่ถูกต้อง ({e})"
        if key == "reply_style":
            self.set_reply_style("full" if value == "full" else "short"); return "บันทึกแล้ว"
        if key in ("assistant_name", "assistant_spoken"):
            return self.set_name(**{"display" if key == "assistant_name" else "spoken": value})
        CFG[key] = value
        save_config({key: value})
        log.info("setting %s = %r", key, value)
        if key == "mic_device":
            self.mic_reopen = True                    # an open answer window: switch now
        return f"บันทึกแล้ว — มีผลหลังรีสตาร์ท{NAME['spoken']}" if restart else "บันทึกแล้ว"

    def set_name(self, display=None, spoken=None):
        """the assistant's name: on screen (display) + how it is said (spoken, Thai). Commands with the
        name in them ("รีสตาร์ท…", "ปิด…", "หน้า…") follow at once; no restart needed"""
        display = (CFG.get("assistant_name", "ASSISTANT") if display is None else str(display)).strip()
        spoken = (CFG.get("assistant_spoken", "") if spoken is None else str(spoken)).strip()
        if not norm(display):
            return "ใส่ชื่อก่อนครับ"
        if len(norm(spoken or display)) < 2:
            return "ชื่อสั้นเกินไปครับ"
        changes = {"assistant_name": display, "assistant_spoken": spoken, "name_set": True}
        if (spoken or display) != NAME["spoken"]:
            changes["assistant_variants"] = []          # spellings learned for the old name
        CFG.update(changes)
        save_config(changes)
        set_name(display, spoken, CFG.get("assistant_variants", []))
        log.info("name: %s (spoken %s)", display, NAME["spoken"])
        emit("name", display=display, spoken=NAME["spoken"])
        return f"บันทึกแล้ว — เรียกว่า “{NAME['spoken']}”"

    # ---- first start (config "setup_done": false): scan -> name -> try the name -> mic + Chrome -> done
    def setup_needed(self):
        return CFG.get("setup_done", True) is False

    def setup_info(self):
        return {"name": NAME["display"], "spoken": CFG.get("assistant_spoken", ""), "hotkey": self.hotkey_name(),
                "name_set": bool(CFG.get("name_set")),
                "variants": CFG.get("assistant_variants", []), "mics": list_mics(), "mic": CFG.get("mic_device"),
                "chrome": scanner.chrome_profiles_found(), "profiles": CFG.get("chrome_profiles", {})}

    def setup_listen(self, on):
        """the name test: utterances go to the page (setup_heard) instead of being run"""
        self.setup_listening = bool(on)
        log.info("setup: name test %s", "on" if on else "off")

    def setup_add_variant(self, word):
        """'จาวิด' was heard for 'จาร์วิส': accept it as the name too"""
        word = (word or "").strip(" .,!?")
        if not (2 <= len(norm(word)) <= 20):
            return "คำนี้ใช้เป็นชื่อไม่ได้ครับ"
        variants = [v for v in CFG.get("assistant_variants", []) if norm(v) != norm(word)] + [word]
        CFG["assistant_variants"] = variants
        save_config({"assistant_variants": variants})
        set_name(NAME["display"], CFG.get("assistant_spoken", ""), variants)
        log.info("setup: name variant '%s'", word)
        return f"จำแล้ว: “{word}” = {NAME['spoken']}"

    def setup_open_chrome(self, prof):
        """"เปิดดู" next to Chrome1, Chrome2 ...: which one is it?"""
        subprocess.Popen([self.chrome_exe(), f"--profile-directory={prof}"], creationflags=CREATE_NO_WINDOW)
        log.info("setup: opened chrome %s", prof)

    def setup_add_chrome(self):
        """"+ เพิ่ม Chrome": a new, empty Chrome profile (Chrome creates the folder when it opens it)"""
        self._new_chrome = getattr(self, "_new_chrome", set())   # Chrome writes its list a bit later
        used = {c["dir"] for c in scanner.chrome_profiles_found()} | set(CFG.get("chrome_profiles", {})) | self._new_chrome
        n = 1
        while f"Profile {n}" in used:
            n += 1
        prof = f"Profile {n}"
        self._new_chrome.add(prof)
        self.setup_open_chrome(prof)
        return prof

    def setup_finish(self, chrome=None, mic=None):
        """chrome = {profile folder: {"names": "spoken names, comma separated", "label": "Chrome2"}}
        (or just the names); blank names = profile not used"""
        profiles, labels = {}, {}
        for d, v in (chrome or {}).items():
            names, label = (v.get("names", ""), v.get("label")) if isinstance(v, dict) else (v, None)
            ns = [n.strip() for n in re.split(r"[,、]", names or "") if n.strip()]
            if ns:
                profiles[d], labels[d] = ns, label or ns[0]
        changes = {"setup_done": True, "chrome_profiles": profiles, "chrome_profile_labels": labels,
                   "mic_device": None if mic in (None, "", "default") else int(mic)}
        # sites tied to a profile that is not there any more: ask / default browser instead
        for url, site in CFG["websites"].items():
            if site.get("profile") and site["profile"] not in profiles:
                site["profile"] = None
        changes["websites"] = CFG["websites"]
        CFG.update(changes)
        save_config(changes)
        self.mic_reopen = True
        self.setup_listening = False
        log.info("setup done: name %s, chrome %s, mic %s", NAME["display"], list(profiles), changes["mic_device"])
        self.speaker.say(f"สวัสดีครับ ผมชื่อ{NAME['spoken']} กด {self.hotkey_name()} ค้างไว้แล้วพูดคำสั่งได้เลยครับ")
        return "พร้อมใช้งานแล้ว"

    def add_website(self, url, label, names, profile=None):
        url = (url or "").strip()
        if not re.match(r"^https?://\S+\.\S+", url):
            return "ใส่ลิงก์ที่ขึ้นต้นด้วย https:// ครับ"
        names = [n.strip() for n in (names or "").replace("、", ",").split(",") if n.strip()]
        if not names:
            return "ใส่ชื่อที่จะพูดอย่างน้อย 1 ชื่อครับ"
        site = {"label": (label or names[0]).strip(), "profile": profile or None, "names": names}
        CFG["websites"][url] = site
        save_config(fn=lambda d: d["websites"].__setitem__(url, site))
        for n in names:
            self.resolver.keys[norm(n)] = ("web", url)
        log.info("website added %s %s", url, names)
        return f"เพิ่ม {site['label']} แล้ว"

    def remove_website(self, url):
        if url not in CFG["websites"]:
            return "ไม่พบเว็บไซต์นี้"
        site = CFG["websites"].pop(url)
        save_config(fn=lambda d: d["websites"].pop(url, None))
        for k in [k for k, v in self.resolver.keys.items() if v == ("web", url)]:
            self.resolver.keys.pop(k)
        return f"ลบ {site.get('label', url)} แล้ว"

    # ---- timers / reminders (in memory: gone after a restart)
    def set_timer(self, cmd):
        secs = parse_duration(cmd)
        if not secs:
            self.speaker.say("ตั้งเวลากี่นาทีครับ เช่น จับเวลา 5 นาที"); return
        m = re.search(r"ว่า\s*(.+)$", cmd)
        note = ""
        if m:     # "ว่าให้กินข้าว" / "ว่ากินข้าวอีกสิบนาที" -> "กินข้าว"
            note = _DUR_UNITS.split(m.group(1))[0]
            note = re.sub(r"\s*(?:อีก|ใน)?\s*(?:\d+|" + _NUM_WORDS + r")?\s*$", "", note)
            note = strip_polite(note)
        label = fmt_duration(secs)
        if not hasattr(self, "timers"):
            self.timers = []
        t = threading.Timer(secs, self._timer_done, args=(label, note))
        t.daemon = True
        t.start()
        self.timers.append((t, time.time() + secs, label, note))
        log.info("timer %s (%s)", label, note)
        emit("timer", seconds=secs, label=label, note=note)
        self.speaker.say(f"จะเตือนในอีก {label}ครับ" + (f" เรื่อง{note}" if note else ""),
                         show=f"⏱ เตือนในอีก {label}" + (f" — {note}" if note else ""))

    def _timer_done(self, label, note):
        self.timers = [x for x in getattr(self, "timers", []) if x[0].is_alive() and x[2:] != (label, note)]
        for _ in range(3):
            try:
                winsound.PlaySound(earcon("ok"), winsound.SND_MEMORY)
            except Exception:
                pass
            time.sleep(0.15)
        self.speaker.say(f"เตือนครับ {note}" if note else f"ครบเวลา {label}ครับ",
                         show=f"⏰ {note}" if note else f"⏰ ครบเวลา {label}")

    def cancel_timers(self):
        live = [x for x in getattr(self, "timers", []) if x[0].is_alive()]
        for x in live:
            x[0].cancel()
        self.timers = []
        return len(live)

    def timers_status(self):
        live = sorted((x for x in getattr(self, "timers", []) if x[0].is_alive()), key=lambda x: x[1])
        if not live:
            return "ไม่มีการเตือนที่ตั้งไว้ครับ"
        left = fmt_duration(max(1, live[0][1] - time.time()))
        more = f" และอีก {len(live) - 1} รายการ" if len(live) > 1 else ""
        return f"เหลืออีก {left}ครับ{more}"

    def set_reply_style(self, style):
        CFG["reply_style"] = style
        try:
            save_config({"reply_style": style})
        except Exception as e:
            log.warning("could not save reply_style: %r", e)
        emit("reply_style", short=style == "short")
        if style == "short":
            self.speaker.say("ตอบสั้นครับ คำสั่งที่เห็นผลบนจอจะได้ยินแค่เสียงติ๊ง")
        else:
            self.speaker.say("ตอบเต็มครับ ผมจะพูดตอบทุกคำสั่ง")
        return style == "short"

    # ---- learning from corrections
    def learnable(self, phrase, hit=None):
        """a misheard name worth remembering: short, not a known word already, not a generic word"""
        p = norm(phrase)
        if not (2 <= len(p) <= 20) or len(phrase.split()) > 3:
            return False
        if p in GENERIC_TARGETS or has(p, *CONFIRM_WORDS, *DENY_WORDS):
            return False
        return p not in self.resolver.keys

    def learn(self, hit):
        """'เปิดสตีมอ ใช่ไหม' -> 'ใช่': remember 'สตีมอ' = Steam, so next time no question is needed"""
        phrase = getattr(self, "ask_heard", "")
        self.ask_heard = ""
        if not phrase or not self.learnable(phrase, hit):
            return
        kind, obj = hit
        msg = self.teach(phrase, kind, obj if kind == "web" else obj["name"])
        log.info("auto-learned: %s", msg)
        emit("learned", phrase=phrase, label=self.hit_name(hit)[1])

    def offer_fix(self, heard, verb=None, kind=None):
        """a word was not understood -> the window/bubble shows the closest programs as buttons;
        one click teaches the word and (verb "open"/"close") runs the command"""
        phrase = self.suggest_phrase(heard)
        if not norm(phrase):
            return
        opts = []
        for h in self.resolver.suggest(phrase, kind=kind):
            k, obj = h
            opts.append({"kind": k, "key": obj if k == "web" else obj["name"], "label": self.hit_name(h)[1]})
        emit("fix", heard=heard, phrase=phrase, verb=verb, options=opts)

    def apply_fix(self, phrase, kind, key, verb=None):
        """a choice clicked in the fix bubble"""
        msg = self.teach(phrase, kind, key)
        if not msg.startswith("จำแล้ว"):
            return msg
        hit = self.resolver.keys.get(norm(phrase))
        if hit and verb == "open":
            self.open_hit(hit)
        elif hit and verb == "close" and hit[0] == "app":
            self.close_hit(hit[1])
        return msg

    # ---- misheard built-in commands: "ดิสตาร์ทโกส" -> "หมายถึง รีสตาร์ทโกสต์ ใช่ไหมครับ" -> "ใช่"
    # -> remembered in phrases.json, so next time "ดิสตาร์ทโกส" just works
    PHRASES_FILE = BASE / "phrases.json"
    YES_SHORT = {norm(w) for w in ("ครับ", "คับ", "ค่ะ", "ถูก", "ถูกต้อง", "เอา", "ได้", "ชาย", "ไช่")}

    @staticmethod
    def phrase_key(cmd):
        return norm(strip_polite(fix_words(cmd)))

    def learned_phrases(self):
        """phrase_key -> command. phrases.json keeps the words as they were said (for the settings list)"""
        if not hasattr(self, "cmd_fixes"):
            try:
                data = json.loads(self.PHRASES_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            self.cmd_fixes, self.cmd_said = {}, {}
            for said, command in data.items():
                if not said.startswith("_"):
                    self.cmd_fixes[self.phrase_key(said)] = command
                    self.cmd_said[self.phrase_key(said)] = said
        if not hasattr(self, "cmd_said"):
            self.cmd_said = {}
        return self.cmd_fixes

    def learned_list(self):
        """[(as said, command)] for the settings page"""
        fixes = self.learned_phrases()
        return sorted(((self.cmd_said.get(k, k), v) for k, v in fixes.items()), key=lambda kv: kv[1])

    def add_phrase(self, said, command):
        key = self.phrase_key(said)
        self.learned_phrases()[key] = command
        self.cmd_said[key] = said.strip()
        self.save_phrases()

    def save_phrases(self):
        data = {"_คำอธิบาย": "คำที่ได้ยินผิด : คำสั่งที่หมายถึง (เรียนรู้จากการตอบ 'ใช่' หรือสอนในหน้าสอนคำ / ลบได้ในหน้าตั้งค่า)"}
        data.update(self.learned_list())
        try:
            write_json_atomic(self.PHRASES_FILE, data)
        except Exception as e:
            log.warning("could not save phrases: %r", e)

    def guess(self, cmd):
        """not understood, but close to a built-in command -> ask "หมายถึง X ใช่ไหมครับ" (True when asked)"""
        phrase = guess_command(cmd)
        if not phrase:
            return False
        return self.ask_meant(phrase, cmd)

    def ask_meant(self, phrase, cmd):
        log.info("guess: '%s' -> '%s'", cmd, phrase)
        self.awaiting = ("cmd?", phrase, cmd)
        self.awaiting_until = time.time() + CFG["follow_up_seconds"] + 5
        self.speaker.say(f"หมายถึง {phrase} ใช่ไหมครับ", show=f"หมายถึง “{phrase}” ใช่ไหมครับ?")
        emit("state", state="asking")
        return True

    def answer_guess(self, phrase, heard, answer):
        """phrase = the command Ghost guessed, heard = what Whisper wrote the first time"""
        ans = confirm_answer(answer)
        a = norm(strip_polite(answer or ""))
        if ans is None and (a in self.YES_SHORT or a == norm(phrase) or guess_command(answer or "") == phrase):
            ans = "yes"                      # "ครับ", "ถูกต้อง", or the same (misheard) command again
        if ans == "yes":
            self.remember_phrase(heard, phrase)
            return self.handle(phrase)
        if ans == "no":
            self.speaker.say("ยกเลิกแล้วครับ"); return
        log.info("answer is a new command: %s", answer)
        return self.handle(answer)

    def remember_phrase(self, heard, phrase):
        key = self.phrase_key(heard)
        if not (3 <= len(key) <= 30) or key == norm(phrase):
            return
        self.add_phrase(heard, phrase)
        log.info("learned phrase '%s' -> '%s'", heard, phrase)
        emit("learned", phrase=heard, label=phrase)

    def forget(self, phrase):
        """undo a taught / learned word"""
        p = norm(phrase)
        fixes = self.learned_phrases()
        k = self.phrase_key(phrase)
        if k in fixes:
            fixes.pop(k)
            self.cmd_said.pop(k, None)
            self.save_phrases()
            log.info("forgot phrase '%s'", phrase)
            return f"ลืมคำว่า “{phrase}” แล้ว"
        hit = self.resolver.keys.get(p)
        if not hit:
            return "ไม่พบคำนี้"
        if hit[0] == "web":
            url = hit[1]
            names = CFG["websites"][url]["names"]
            if phrase not in names or len(names) < 2:
                return "คำนี้ลบไม่ได้ครับ"
            names.remove(phrase)
            save_config(fn=lambda d: d["websites"][url]["names"].remove(phrase)
                        if phrase in d["websites"][url]["names"] else None)
        else:
            if ALIASES.pop(phrase, None) is None:
                return "คำนี้ไม่ได้สอนไว้ครับ"
            ap = BASE / "aliases.json"
            data = json.loads(ap.read_text(encoding="utf-8"))
            if data.pop(phrase, None) is not None:
                write_json_atomic(ap, data)
            name = hit[1]["name"]
            if self.resolver.thai.get(name) == phrase:
                self.resolver.thai.pop(name)
                other = next((a for a, n in ALIASES.items() if n == name and re.search(r"[฀-๿]", a)), None)
                if other:
                    self.resolver.thai[name] = other
        if not (hit[0] == "app" and norm(hit[1]["name"]) == p):     # the program's own name stays
            self.resolver.keys.pop(p, None)
        log.info("forgot '%s'", phrase)
        return f"ลืมคำว่า “{phrase}” แล้ว"

    def is_new_command(self, answer, hit):
        """the reply to a question names something else (the computer, another program)"""
        if power_kind(answer):
            return True
        m = re.match(r"^\s*(เปิด|ปิด|ติด|บิด|พิด|open|close)\s*(.+)$", answer, re.I)
        if not m:
            return False
        target = strip_polite(m.group(2))
        if len(norm(target)) < 3:                  # "ปิดเลย", "เปิดครับ" = a real answer
            return False
        other = self.resolver.find(target)
        if not other:
            return False
        same = other[0] == hit[0] and (other[1] is hit[1] or other[1] == hit[1])
        return not same

    def scan_machine(self, speak=True):
        """"สแกนเครื่อง" / the scan button: list every installed program, compare with the last scan,
        show the result in the window. Runs in the background (a few seconds); one scan at a time."""
        if getattr(self, "_scanning", False):
            if speak:
                self.speaker.say("กำลังสแกนอยู่ครับ รอสักครู่")
            return
        self._scanning = True
        emit("scan_busy", on=True)
        if speak:
            self.speaker.say("กำลังสแกนเครื่องครับ")

        def work():
            try:
                apps = load_apps()
                self.resolver = Resolver(apps, CFG["websites"], ALIASES)   # new programs can be opened at once
                r = scanner.scan(apps)
                if _ui and speak:
                    self.ui_async(_ui.show_full)
                emit("scan", **r)
                if speak:
                    self.speaker.say(scanner.summary(r))
            except Exception:
                log.exception("scan failed")
                emit("scan_busy", on=False, error="สแกนไม่สำเร็จ ดูรายละเอียดใน Log")
                if speak:
                    self.speaker.say("สแกนไม่สำเร็จครับ")
            finally:
                self._scanning = False
        threading.Thread(target=work, daemon=True, name="scan").start()

    def power(self, what):
        """restart / shutdown with a 10 s countdown (cancel: "ยกเลิกปิดเครื่อง"); sleep after the reply is spoken"""
        if what == "restart":
            run("shutdown /r /t 10")
            self.speaker.say("จะรีสตาร์ทใน 10 วินาทีครับ พูดว่า ยกเลิกปิดเครื่อง เพื่อหยุด")
        elif what == "shutdown":
            run("shutdown /s /t 10")
            self.speaker.say("จะปิดเครื่องใน 10 วินาทีครับ พูดว่า ยกเลิกปิดเครื่อง เพื่อหยุด")
        elif what == "sleep":
            self.speaker.say("สลีปเครื่องแล้วครับ")
            time.sleep(0.8)
            # rundll32 SetSuspendState hibernates when hibernation is on; the real API call sleeps
            ctypes.WinDLL("powrprof").SetSuspendState(False, False, False)

    def confirm(self, label, fn, kind=None):
        self.awaiting = ("confirm", fn, label)
        self.awaiting_until = time.time() + CFG["follow_up_seconds"] + 3
        self.confirm_kind = kind          # saying the same command again also confirms
        self.confirm_retry = 0
        # short: Ghost does not listen while it talks, so a long question = a long wait
        self.speaker.say(f"{label}เลยไหมครับ พูดว่า ยืนยัน", show=f"{label}เลยไหมครับ? พูดว่า “ยืนยัน” หรือ “ยกเลิก”")

    def answer_confirm(self, fn, label, answer):
        ans = confirm_answer(answer)
        kind = getattr(self, "confirm_kind", None)
        if ans is None and kind and power_kind(answer) == kind:
            ans = "yes"                   # "ปิดเครื่องให้หน่อย" said twice = yes
        if ans == "yes":
            self.speaker.say(f"กำลัง{label}ครับ"); fn()
        elif ans is None and getattr(self, "confirm_retry", 0) == 0:
            # unclear (e.g. "ดินยัง"): ask once more instead of cancelling
            self.awaiting = ("confirm", fn, label)
            self.awaiting_until = time.time() + CFG["follow_up_seconds"] + 3
            self.confirm_retry = 1
            self.speaker.say("ไม่ได้ยินชัดครับ พูดว่า ยืนยัน หรือ ยกเลิก ครับ")
            emit("state", state="asking")
        else:
            self.speaker.say("ยกเลิกแล้วครับ")

    # ---- modes from config.json "modes" (e.g. study = Classroom + GitHub in Chrome RBRU)
    def run_mode(self, mode):
        prof = mode.get("profile")
        urls = mode.get("urls", [])
        if prof and urls:
            exe = next((a["exe"] for a in self.resolver.apps if a["name"] == "Google Chrome" and a.get("exe")),
                       r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            subprocess.Popen([exe, f"--profile-directory={prof}"] + urls, creationflags=CREATE_NO_WINDOW)
        for name in mode.get("apps", []):
            hit = self.resolver.find(name, kind="app")
            if hit:
                launch_app(hit[1])
        log.info("mode %s", mode.get("label"))
        self.speaker.say(mode.get("say", f"เปิด{mode['names'][0]}ให้แล้วครับ"),
                         show=mode.get("show", mode.get("label")))

    # ---- bring an open program to the front
    def switch_to(self, target):
        hit = self.resolver.find(target, kind="app") if target else None
        app = hit[1] if hit else None
        wins = find_app_windows(app, target)
        if not wins:
            if app:
                self.speaker.say(f"{self.resolver.spoken_name(app)}ไม่ได้เปิดอยู่ครับ",
                                 show=f"{app['name']} ไม่ได้เปิดอยู่ครับ")
            else:
                self.speaker.say(f"ไม่พบหน้าต่าง {target} ครับ")
            return
        focus_window(wins[0])
        name = (self.resolver.spoken_name(app), app["name"]) if app else (target, target)
        self.speaker.say(f"สลับไป{name[0]}แล้วครับ", show=f"สลับไป {name[1]} แล้วครับ")

    # ---- teach a new spoken word (from the LOG in the window)
    def suggest_phrase(self, heard):
        """'สวัสดีโกสต์ เปิด สติมอ ให้หน่อย' -> 'สติมอ' (the part that names the program)"""
        t = strip_name(heard)
        t = re.sub(r"^\s*(เปิด|ปิด|ติด|บิด|พิด|open|close|สลับไปที่|สลับไป|เปลี่ยนไป|ไปที่)\s*", "", t, flags=re.I)
        t, _prof = self.split_profile(strip_polite(t))
        return strip_polite(t).strip()

    def teach_targets(self):
        out = [{"kind": "cmd", "key": c, "label": f"⚙ คำสั่ง: {c}"} for c in TEACHABLE_COMMANDS]
        out += [{"kind": "web", "key": url, "label": f"🌐 {s.get('label', s['names'][0])}"}
                for url, s in CFG["websites"].items()]
        out += [{"kind": "app", "key": a["name"], "label": a["name"]}
                for a in sorted(self.resolver.apps, key=lambda a: a["name"].lower())]
        return out

    def teach(self, phrase, kind, key):
        phrase = (phrase or "").strip()
        if not norm(phrase):
            return "ยังไม่ได้ใส่คำครับ"
        if kind == "cmd":                      # "เปิด นะต่าง" = เปิดหน้าต่าง (a built-in command, not a program)
            if key not in TEACHABLE_COMMANDS:
                return "ไม่พบคำสั่งนี้"
            if self.phrase_key(phrase) == norm(key):
                return "คำนี้ใช้ได้อยู่แล้วครับ"
            self.add_phrase(phrase, key)
            log.info("taught '%s' -> command %s", phrase, key)
            return f"จำแล้ว: “{phrase}” = คำสั่ง {key}"
        if kind == "web":
            site = CFG["websites"].get(key)
            if not site:
                return "ไม่พบเว็บไซต์นี้"
            if phrase not in site["names"]:
                site["names"].append(phrase)
            save_config(fn=lambda d: d["websites"][key]["names"].append(phrase)
                        if phrase not in d["websites"][key]["names"] else None)
            self.resolver.keys[norm(phrase)] = ("web", key)
            label = site.get("label", key)
        else:
            app = next((a for a in self.resolver.apps if a["name"] == key), None)
            if not app:
                return "ไม่พบโปรแกรมนี้"
            ALIASES[phrase] = app["name"]
            p = BASE / "aliases.json"
            data = json.loads(p.read_text(encoding="utf-8"))
            data[phrase] = app["name"]
            write_json_atomic(p, data)
            self.resolver.keys[norm(phrase)] = ("app", app)
            if re.search(r"[฀-๿]", phrase):
                self.resolver.thai.setdefault(app["name"], phrase)
            label = app["name"]
        log.info("taught '%s' -> %s", phrase, label)
        return f"จำแล้ว: “{phrase}” = {label}"

    @staticmethod
    def ui_async(fn):
        """window open/close animation (~1 s) runs while Ghost answers, not before"""
        threading.Thread(target=fn, daemon=True).start()

    def handle_chain(self, cmd, explicit=True, strict=False):
        """'เปิดโครมแล้วเปิดยูทูบ' -> handle each part in turn; stops when Ghost has to ask something"""
        parts = split_chain(cmd) if not strict else [cmd]
        if len(parts) == 1:
            return self.handle(cmd, explicit=explicit, strict=strict)
        log.info("chain: %s", parts)
        results = []
        for part in parts:
            results.append(self.handle(part, explicit=explicit, strict=strict))
            if isinstance(self.awaiting, tuple):
                break
        return False if all(r is False for r in results) else None

    def handle(self, cmd, explicit=True, strict=False):
        """returns False when the command was not understood.
        strict: the text is unreliable (Whisper loop) -> never ask "เปิด X ใช่ไหม" from a guess"""
        cmd = fix_words(cmd)
        learned = self.learned_phrases().get(self.phrase_key(cmd))
        if learned:                              # "ดิสตาร์ทโกส" was confirmed to mean "รีสตาร์ทโกสต์"
            log.info("learned phrase: %s -> %s", cmd, learned)
            cmd = learned
        c = norm(cmd)
        say = self.speaker.say
        log.info("CMD: %s", cmd)

        # --- assistant itself
        me = NAME["spoken"]
        if has(c, "รีสตาร์ทผู้ช่วย", "เริ่มผู้ช่วยใหม่",
               *name_words("รีสตาร์ท{n}", "รีสตาร์ต{n}", "รีสตาท{n}", "รีสตาด{n}", "เริ่ม{n}ใหม่", "restart{n}")):
            say(f"กำลังเริ่ม{me}ใหม่ครับ"); self.running = False
            os._exit(RESTART_EXIT)               # launcher.py starts it again at once (not counted as a crash)
            return
        # "รีสตาร์ทจาวิด" (the name misheard) must not end up as "restart the computer": ask what was meant
        m = re.match(r"^\s*(?:รีสตาร์ท|รีสตาร์ต|รีสตาท|รีสตาด|รีสตาร์|รีสตาต|restart)\s*(.+)$", cmd, re.I)
        if m and not strict:
            rest = norm(strip_polite(m.group(1)))
            if len(rest) >= 2 and not is_computer_word(rest) \
                    and any(fuzz.ratio(rest, f) >= 70 for f in NAME_FORMS):
                return self.ask_meant(f"รีสตาร์ท{me}", cmd)
        if has(c, "ปิดผู้ช่วย", "หยุดทำงาน", "ออกจากโปรแกรม", *name_words("ปิด{n}")):
            say(f"ปิด{me}แล้วครับ ลาก่อนครับ"); self.running = False; os._exit(0)
        if has(c, "ทำอะไรได้บ้าง", "ทําอะไรได้บ้าง", "ช่วยอะไรได้บ้าง", "สั่งอะไรได้บ้าง", "มีคำสั่งอะไร", "คำสั่งทั้งหมด",
               "รายการคำสั่ง", "วิธีใช้"):
            if _ui:
                self.ui_async(_ui.show_full)
            emit("help")
            say("นี่คือคำสั่งที่ใช้ได้ครับ", show="คำสั่งที่ใช้ได้ แสดงอยู่บนหน้าจอครับ"); return
        # "ขอบคุณครับ" / "สวัสดี": a short polite answer instead of "ไม่เข้าใจคำสั่ง"
        reply = small_talk(cmd) if explicit else None
        if reply:
            say(reply); return

        # --- "สแกนเครื่อง": installed programs, what was added / removed since the last scan (window page)
        if (has(c, "สแกน", "แสกน", "สะแกน", "scan") and (has(c, "เครื่อง", "โปรแกรม", "คอม", "แอป", "แอพ")
                                                          or norm(strip_polite(cmd)) in ("สแกน", "แสกน", "สะแกน", "scan"))) \
                or has(c, "มีโปรแกรมอะไรบ้าง", "โปรแกรมอะไรเพิ่ม", "โปรแกรมอะไรหาย", "โปรแกรมที่ติดตั้ง"):
            return self.scan_machine()

        # --- timers / reminders: "จับเวลา 5 นาที", "เตือนอีก 10 นาทีว่าให้กินข้าว", "ยกเลิกเตือน"
        if has(c, "เหลือเวลา", "เหลืออีก", "เหลือกี่") and any(x[0].is_alive() for x in getattr(self, "timers", [])):
            say(self.timers_status()); return
        if has(c, "จับเวลา", "ตั้งเวลา", "เตือน", "นับถอยหลัง", "timer"):
            if has(c, "ยกเลิก", "ไม่ต้อง", "หยุด", "ลบ"):
                n = self.cancel_timers()
                say(f"ยกเลิกการเตือน {n} รายการครับ" if n else "ไม่มีการเตือนที่ตั้งไว้ครับ"); return
            if has(c, "เหลือ", "อีกกี่", "เท่าไร", "เท่าไหร่"):
                say(self.timers_status()); return
            return self.set_timer(cmd)

        # --- music: "เปิดเพลง" = play/pause, "เปิดเพลง ลาลาลา" = search it on YouTube
        m = re.match(r"^\s*(?:เปิด|เล่น)\s*เพลง\s*(.*)$", cmd)
        if m:
            q = m.group(1)
            for _ in range(2):          # "โดลา เอ ม่อน ใน ยูทูบ แห่งหน่อย ได้ไหม" -> "โดลา เอ ม่อน"
                q = strip_polite(q)
                q = re.sub(r"\s*(ได้ไหม|ได้มั้ย|ได้มั๊ย|หน่อย)\s*$", "", q)
                q = re.sub(r"\s*(?:ใน|บน|ที่|จาก)?\s*(?:ยูทูบ|ยูทูป|youtube)\s*$", "", q, flags=re.I)
            if norm(q) in POLITE_N or norm(q) in ("", "ต่อ", "ต่อเลย") or len(norm(q)) < 2:
                press("playpause"); say("เล่นเพลงแล้วครับ", show="▶ เล่น / หยุดเพลง"); return
            url = CFG["youtube_search_url"].format(q=urllib.parse.quote("เพลง " + q))
            self.open_url(url, (f"เปิดเพลง {q}", f"เปิดเพลง “{q}” ใน YouTube")); return

        # --- reply style: chime for visible actions / always speak
        if has(c, "ตอบสั้น", "พูดสั้น"):
            self.set_reply_style("short"); return
        if has(c, "ตอบเต็ม", "พูดเต็ม", "ตอบยาว", "พูดยาว", "พูดทุกครั้ง"):
            self.set_reply_style("full"); return

        # --- modes: game (small CPU model, the GPU stays free) / study (Classroom + GitHub in RBRU)
        # Whisper often hears "โหมดเกม" as มอด/มูด/มวด/มอน/มัน เกม (log 2026-12-13): accept those only right before เกม
        mode_word = (has(c, "โหมด", "โหม", "โมด", "โหมต", "โมต", "mode")
                     or bool(re.search(r"หมด(เกม|แกม|เรียน)", c))
                     or bool(re.search(r"(?:^|\s|เปิด|ปิด|เกิด|เตอรด|มอด)(?:มอด|มูด|มวด|มอน|มัน|มด)\s*(?:เกม|แกม)\s*$", c)))
        if mode_word and has(c, "เกม", "แกม", "game"):
            off = has(c, "ปิด", "ออกจาก", "ยกเลิก", "เลิก", "หยุด") or bool(re.match(r"^(ติด|บิด|พิด)", c))
            self.set_game_mode(not off); return
        if mode_word:
            for key, mode in CFG.get("modes", {}).items():
                if has(c, *mode["names"]):
                    self.run_mode(mode); return

        # --- whole-desktop window commands (before the GHOST window ones: "แสดงหน้าต่างทั้งหมด")
        if has(c, "ทั้งหมด", "ทุกหน้าต่าง", "ทุกอัน"):
            if has(c, "ย่อ", "ซ่อน", "เก็บ"):
                press("win", "m"); say("ย่อหน้าต่างทั้งหมดแล้วครับ"); return
            if has(c, "คืน", "แสดง", "เอากลับ", "กลับมา"):
                press("win", "shift", "m"); say("คืนหน้าต่างทั้งหมดแล้วครับ"); return

        # --- GHOST window (full HUD): hide / show; the engine and widget keep working
        ghost_words = ("หน้าจอหลัก", "หน้าฟูล", "หน้าฟู", "หน้าfull",
                       *name_words("หน้า{n}", "หน้าจอ{n}", "หน้าต่าง{n}"))
        if _ui and ((has(c, "ซ่อน", "ซ้อน") and has(c, "หน้าต่าง", *ghost_words))
                    or (has(c, "ย่อ", "เก็บ") and has(c, *ghost_words))):
            if not _ui.full_visible:
                say("หน้าต่างซ่อนอยู่แล้วครับ"); return
            self.ui_async(_ui.hide_full); say("ซ่อนหน้าต่างแล้วครับ"); return
        # "ปิดหน้าต่าง" while the GHOST window is open = hide it (Alt+F4 never reached it:
        # a window shown by voice does not get the keyboard focus)
        if _ui and _ui.full_visible and (has(c, "ปิดหน้าต่าง", "ปิดหน้าตา", "ปิดหน้าต่อ")
                                         or (has(c, "ปิด") and has(c, *ghost_words))):
            self.ui_async(_ui.hide_full); say("ปิดหน้าต่างแล้วครับ"); return
        if _ui and has(c, "แสดง", "เปิด", "โชว์", "เรียก") and has(c, "หน้าต่าง", *ghost_words):
            self.ui_async(_ui.show_full); say("แสดงหน้าต่างแล้วครับ"); return
        # just "หน้าต่าง" (log 12-13: push-to-talk, the verb lost) or "เป็น/เตอร์ด หน้าต่าง" (= เปิด)
        m = re.match(r"^\s*(" + "|".join(UNCLEAR_OPEN + ["เป็น", "เตอร์ด", "เตอด"]) + r")?\s*(.*)$", cmd)
        if _ui and norm(strip_polite(m.group(2))) in (norm("หน้าต่าง"), *name_words("หนาตาง{n}")):
            if m.group(1) or not _ui.full_visible:
                self.ui_async(_ui.show_full); say("แสดงหน้าต่างแล้วครับ"); return
            self.ui_async(_ui.hide_full); say("ซ่อนหน้าต่างแล้วครับ"); return

        # --- the window you are using: minimise / maximise / restore / snap
        if has(c, "ไปที่เดสก์ท็อป", "ไปหน้าเดสก์ท็อป", "ไปเดสก์ท็อป") or c in (norm("เดสก์ท็อป"), "desktop"):
            press("win", "d"); return
        if has(c, "ย่อหน้าต่าง", "ย่อหน้านี้", "ย่อจอ", "ย่อโปรแกรม"):
            ok = window_action("min"); say("ย่อหน้าต่างแล้วครับ" if ok else "ไม่พบหน้าต่างครับ"); return
        if has(c, "ขยายหน้าต่าง", "ขยายเต็มจอ", "ขยายจอ", "ขยายหน้านี้", "ขยายโปรแกรม"):
            ok = window_action("max"); say("ขยายหน้าต่างแล้วครับ" if ok else "ไม่พบหน้าต่างครับ"); return
        if has(c, "คืนขนาด", "ขนาดเดิม"):
            ok = window_action("restore"); say("คืนขนาดหน้าต่างแล้วครับ" if ok else "ไม่พบหน้าต่างครับ"); return
        if has(c, "ชิดซ้าย", "แบ่งจอซ้าย", "แบ่งซ้าย", "ไปทางซ้าย", "หน้าต่างซ้าย"):
            ok = window_action("left"); say("ชิดซ้ายแล้วครับ" if ok else "ไม่พบหน้าต่างครับ"); return
        if has(c, "ชิดขวา", "แบ่งจอขวา", "แบ่งขวา", "ไปทางขวา", "หน้าต่างขวา"):
            ok = window_action("right"); say("ชิดขวาแล้วครับ" if ok else "ไม่พบหน้าต่างครับ"); return
        m = re.match(r"^\s*(สลับไปที่|สลับไป|สลับหน้าต่างไป|สลับหน้าต่าง|สลับเป็น|เปลี่ยนไปที่|เปลี่ยนไป|ไปที่|ไปหน้า|switch to)\s*(.+)",
                     cmd, re.I)
        if m:
            target = strip_polite(m.group(2))
            if _ui and norm(target) in ("ตาง", "หนาตาง", *NAME_FORMS, *name_words("หนาตาง{n}", "หนา{n}")):
                # "ไปหน้าต่าง" (log 12-12 18:27: said three times) = bring up the GHOST window
                self.ui_async(_ui.show_full); say("แสดงหน้าต่างแล้วครับ"); return
            return self.switch_to(target)

        # --- search
        m = re.search(r"(ค้นหา|ค้นห|หาข้อมูล|เสิร์ช|search)\s*(.*)", cmd, re.I)
        if m:
            q, prof = self.split_profile(strip_polite(m.group(2)))
            q = strip_polite(q)
            yt = False
            for k in ["ในยูทูบ", "ใน ยูทูบ", "ยูทูบ", "ในยูทูป", "ยูทูป", "youtube"]:
                if k in q.lower():
                    q = strip_polite(re.sub(k, "", q, flags=re.I)); yt = True
            if has(c, "ยูทูบ", "ยูทูป", "youtube"):
                yt = True
            if not q:
                say("ค้นหาอะไรครับ พูดว่า ค้นหา ตามด้วยคำที่ต้องการครับ"); return
            url = CFG["youtube_search_url" if yt else "search_url"].format(q=urllib.parse.quote(q))
            where = ("ในยูทูบ", " ใน YouTube") if yt else ("", "")
            self.open_url(url, (f"ค้นหา {q}{where[0]}", f"ค้นหา “{q}”{where[1]}"), prof); return

        # --- dangerous system commands (need confirmation; 10 s countdown, "ยกเลิก" stops it)
        pk = power_kind(cmd)
        if pk == "cancel":
            run("shutdown /a"); say("ยกเลิกแล้วครับ"); return
        if pk == "restart":
            return self.confirm("รีสตาร์ทเครื่อง", lambda: self.power("restart"), pk)
        if pk == "shutdown":
            return self.confirm("ปิดเครื่อง", lambda: self.power("shutdown"), pk)
        if pk == "logout":
            return self.confirm("ออกจากระบบ", lambda: run("shutdown /l"), pk)
        if pk == "sleep":
            return self.confirm("สลีปเครื่อง", lambda: self.power("sleep"), pk)

        # --- simple system commands
        if has(c, "ล็อกเครื่อง", "ล็อคเครื่อง", "ล็อกจอ", "ล็อคจอ", "ล็อกหน้าจอ", "ล็อคหน้าจอ", "ล็อกคอม", "ล็อคคอม"):
            say("ล็อกเครื่องครับ"); user32.LockWorkStation(); return
        if has(c, "ปิดจอ", "ปิดหน้าจอ", "ดับจอ"):
            say("ปิดหน้าจอครับ"); time.sleep(0.5); screen_off(); return
        if has(c, "ปิดเสียง", "เงียบ", "mute"):
            volume_mute(True); return
        if has(c, "เปิดเสียง", "unmute"):
            volume_mute(False); say("เปิดเสียงแล้วครับ"); return
        opening = c.startswith(norm("เปิด"))
        if not opening and has(c, "เสียง", "volume", "วอลลุ่ม"):
            n = parse_number(cmd)
            if has(c, "เพิ่ม", "ดังขึ้น", "ดังอีก", "ขึ้น"):
                v = volume_set(volume_get() + (n or 10))
            elif has(c, "ลด", "เบาลง", "เบา", "ลง"):
                v = volume_set(volume_get() - (n or 10))
            elif n is not None:
                v = volume_set(n)
            else:
                say(f"ตอนนี้เสียงอยู่ที่ {volume_get()} เปอร์เซ็นต์ครับ"); return
            say(f"เสียง {v} เปอร์เซ็นต์ครับ"); return
        if not opening and has(c, "ความสว่าง", "แสงจอ", "brightness"):
            n = parse_number(cmd)
            cur = brightness_get() or 50
            if has(c, "เพิ่ม", "สว่างขึ้น", "ขึ้น"):
                v = brightness_set(cur + (n or 20))
            elif has(c, "ลด", "มืดลง", "ลง"):
                v = brightness_set(cur - (n or 20))
            elif n is not None:
                v = brightness_set(n)
            else:
                say(f"ความสว่างตอนนี้ {cur} เปอร์เซ็นต์ครับ"); return
            say(f"ความสว่าง {v} เปอร์เซ็นต์ครับ"); return
        # (English words like "play"/"desktop" appear in app names: only match whole short commands)
        if not opening and (has(c, "เพลงถัดไป", "เพลงต่อไป", "ข้ามเพลง") or c in ("next", "nextsong")):
            press("next"); return
        if not opening and (has(c, "เพลงก่อนหน้า", "ย้อนเพลง") or c == "previous"):
            press("prev"); return
        if not opening and (has(c, "หยุดเพลง", "เล่นเพลง", "พักเพลง", "เล่นต่อ") or c in ("pause", "play")):
            press("playpause"); return
        if not opening and has(c, "แคปหน้าจอ", "แคปจอ", "จับภาพหน้าจอ", "screenshot"):
            press("win", "shift", "s"); return
        if has(c, "ปิดอันเมื่อกี้", "ปิดตัวเมื่อกี้", "ปิดโปรแกรมเมื่อกี้", "ปิดที่เพิ่งเปิด", "ปิดอันที่เพิ่งเปิด",
               "ปิดตัวที่เพิ่งเปิด", "ปิดอันล่าสุด"):
            app = getattr(self, "last_opened", None)
            if not app:
                say("ยังไม่ได้เปิดโปรแกรมอะไรครับ"); return
            self.close_hit(app); return
        if has(c, "ปิดหน้าต่าง", "ปิดหน้าตา", "ปิดหน้าต่อ", "ปิดหน้านี้", "ปิดอันนี้", "ปิดตัวนี้", "ปิดโปรแกรมนี้",
               "ปิดแอปนี้", "ปิดแอพนี้"):
            h = active_window()                       # skips GHOST's own window
            if not h:
                say("ไม่พบหน้าต่างครับ"); return
            user32.PostMessageW(h, 0x0010, 0, 0)      # WM_CLOSE: works without keyboard focus
            say("ปิดหน้าต่างแล้วครับ"); return
        if has(c, "ตั้งค่าไวไฟ", "wifi", "ไวไฟ"):
            run("start ms-settings:network-wifi"); say("เปิดการตั้งค่าไวไฟครับ"); return
        if has(c, "บลูทูธ", "bluetooth"):
            run("start ms-settings:bluetooth"); say("เปิดการตั้งค่าบลูทูธครับ"); return
        if not opening and has(c, "แบตเตอรี่", "แบต", "battery"):
            b = psutil.sensors_battery()
            if b:
                say(f"แบตเตอรี่ {round(b.percent)} เปอร์เซ็นต์ {'กำลังชาร์จ' if b.power_plugged else 'ไม่ได้ชาร์จ'}ครับ")
            return
        if not opening and has(c, "กี่โมง", "เวลา", "what time"):
            t = dt.datetime.now(); say(f"ตอนนี้เวลา {t.hour} นาฬิกา {t.minute} นาทีครับ"); return
        if not opening and has(c, "วันที่", "วันอะไร", "วันนี้"):
            t = dt.datetime.now()
            say(f"วันนี้วัน{THAI_DAYS[t.weekday()]}ที่ {t.day} {THAI_MONTHS[t.month - 1]} {t.year + 543} ครับ"); return
        if has(c, "โหลดรายชื่อโปรแกรมใหม่", "รีเฟรชโปรแกรม", "อัปเดตรายชื่อโปรแกรม"):
            self.resolver = Resolver(load_apps(), CFG["websites"], ALIASES); say("อัปเดตรายชื่อโปรแกรมแล้วครับ"); return

        # --- open / close
        if c.startswith(norm("เปิด")) or c.startswith("open"):
            target = strip_polite(re.sub(r"^\s*(เปิด|open)", "", cmd, flags=re.I))
            if self.open_chrome_profile(target):
                return
            name, prof = self.split_profile(target)      # "ยูทูบ ใน ฟิล์ม"
            hit = self.resolver.find(strip_polite(name)) if prof else None
            if not hit or hit[0] != "web":
                hit, prof = self.resolver.find(target), None
            if not hit and name != target:
                hit = self.resolver.find(strip_polite(name))
            if not hit:
                if not strict and self.guess(cmd):
                    return
                say(f"ไม่พบโปรแกรม {target} ครับ"); self.offer_fix(target, "open"); return
            self.open_hit(hit, prof); return
        # Whisper hears both เปิด and ปิด as ติด/บิด/พิด (not real words like ติดตาม/ติดต่อ/ติดตั้ง):
        # don't guess -> ask "เปิดหรือปิด X ครับ"
        unclear = any(c.startswith(norm(v)) for v in ("ติด", "บิด", "พิด")) and not any(
            c.startswith(norm(w)) for w in ("ติดตาม", "ติดต่อ", "ติดตั้ง", "ติดใจ", "ติดอยู่", "ติดขัด", "บิดเบือน"))
        if unclear:
            target = strip_polite(re.sub(r"^\s*(ติด|บิด|พิด)", "", cmd, flags=re.I))
            hit = self.resolver.find(target) if target and not strict else None
            if hit:
                return self.ask("openclose" if hit[0] == "app" else "open?", hit, target)
            if not explicit:
                log.info("ignored (not a command): %s", cmd); return False
            say(f"ไม่พบโปรแกรม {target} ครับ"); self.offer_fix(target); return
        if c.startswith(norm("ปิด")) or c.startswith("close"):
            target = strip_polite(re.sub(r"^\s*(ปิด|close)", "", cmd, flags=re.I))
            hit = self.resolver.find(target, kind="app")
            if not hit:
                if not strict and self.guess(cmd):
                    return
                say(f"ไม่พบโปรแกรม {target} ครับ"); self.offer_fix(target, "close", kind="app"); return
            self.close_hit(hit[1]); return

        # "ไปคลาสรูมให้หน่อย ใน RBRU", "เข้ายูทูบ": open it (or bring it to the front if it is open)
        m = re.match(r"^\s*(?:ไปที่|ไป|เข้าไปที่|เข้าไป|เข้า)\s*(.+)$", cmd)
        if m and not strict:
            target = strip_polite(m.group(1))
            name, prof = self.split_profile(target)
            # strict match: "ไปความ" must not open some program that sounds a bit like "ความ"
            hit = self.resolver.find_whole(strip_polite(name)) if norm(name) else None
            if hit:
                if hit[0] == "app" and find_app_windows(hit[1], name):
                    return self.switch_to(name)
                return self.open_hit(hit, prof)

        # unclear verb ("แต่ ยูทูบ", "วิด โอบีเอส", "แบบ โอบีส") or just a name ("สตีม"):
        # a known program/site was heard -> ask "เปิด X ใช่ไหมครับ" instead of "ไม่เข้าใจ"
        m = re.match(r"^\s*(" + "|".join(UNCLEAR_OPEN) + r")\s*(.+)$", cmd)
        if m:
            target = strip_polite(m.group(2))
            hit = self.resolver.find(target) if target else None
        else:
            target = strip_polite(cmd)
            hit = self.resolver.find_whole(target) if target else None
        if hit and not strict:
            return self.ask("open?", hit, target)

        # in conversation mode, random chatter is ignored silently
        if explicit:
            if not strict and self.guess(cmd):
                return
            say("ไม่เข้าใจคำสั่งครับ")
            if not strict:
                self.offer_fix(cmd)
        else:
            log.info("ignored (not a command): %s", cmd)
        return False


if __name__ == "__main__":
    if CFG.get("ui", True) and "--no-ui" not in sys.argv:
        from ui import UI
        ui = UI(CFG)
        ui.save_config = save_config
        core._emit_fn = ui.emit
        _ui = ui

        def engine():
            try:
                g = Ghost()
                ui.ghost = g
                g.run()
            except Exception:
                log.exception("engine crashed")
                os._exit(1)

        # after an automatic restart by launcher.py, stay out of the way (no window pop-up mid-game)
        show = ("--restarted" not in sys.argv) and (CFG.get("ui_show_at_start", True) or "--show" in sys.argv)
        show = show or CFG.get("setup_done", True) is False      # first start: the setup page
        ui.run(engine, show_at_start=show)
    else:
        Ghost().run()
