"""Sound: Silero VAD stream, Windows TTS voice, beeps and the short-reply chimes."""
import asyncio
import threading
import time
import winsound

import numpy as np

from core import CFG, emit, log


class SileroStream:
    """Silero VAD (bundled with faster-whisper) run frame by frame: speech probability per 32 ms block.
    Ignores fans, clicks and room noise far better than a loudness threshold."""

    def __init__(self):
        from faster_whisper.vad import get_vad_model
        self.session = get_vad_model().session
        self.reset()

    def reset(self):
        self.h = np.zeros((1, 1, 128), np.float32)
        self.c = np.zeros((1, 1, 128), np.float32)
        self.ctx = np.zeros(64, np.float32)

    def __call__(self, block):
        x = np.concatenate([self.ctx, block])[None, :].astype(np.float32)
        out, self.h, self.c = self.session.run(None, {"input": x, "h": self.h, "c": self.c})
        self.ctx = block[-64:]
        return float(np.ravel(out)[0])

# --- speech output (Windows OneCore voice, offline) -------------------------
class Speaker:
    def __init__(self, voice_hint):
        from winrt.windows.media.speechsynthesis import SpeechSynthesizer
        self._SS = SpeechSynthesizer
        self.synth = SpeechSynthesizer()
        for v in SpeechSynthesizer.all_voices:
            if voice_hint.lower() in v.display_name.lower():
                self.synth.voice = v
                break
        log.info("TTS voice: %s", self.synth.voice.display_name)
        self.busy = threading.Event()
        self.quiet_until = 0.0      # mic input before this time is Ghost's own voice (+ room echo) -> dropped
        self._lock = threading.Lock()   # one sentence at a time (window buttons can speak too)

    async def _wav(self, text):
        from winrt.windows.storage.streams import DataReader
        stream = await self.synth.synthesize_text_to_stream_async(text)
        size = stream.size
        reader = DataReader(stream.get_input_stream_at(0))
        await reader.load_async(size)
        buf = bytearray(size)
        reader.read_bytes(buf)
        return bytes(buf)

    resting = staticmethod(lambda: "standby")   # state to return to after speaking (set by Ghost)

    def say(self, text, show=None):
        with self._lock:
            if short_ack(text):
                self._chime(text, show)
            else:
                self._say(text, show)

    def _chime(self, text, show=None):
        """short reply mode: the action is visible on screen -> a short sound instead of a sentence"""
        log.info("SAY (chime): %s", text)
        emit("reply", text=show or text)
        try:
            self.busy.set()
            winsound.PlaySound(earcon("cancel" if text.startswith("ยกเลิก") else "ok"), winsound.SND_MEMORY)
        except Exception as e:
            log.warning("chime failed: %r", e)
        finally:
            self.quiet_until = time.time() + 0.25
            self.busy.clear()
            emit("state", state=self.resting())

    def _say(self, text, show=None):
        """speak `text` (Thai, for the voice); `show` = nicer text for the window (English names etc.)"""
        log.info("SAY: %s", text)
        emit("reply", text=show or text)
        emit("state", state="speaking")
        try:
            data = asyncio.run(self._wav(text))
            self.busy.set()
            winsound.PlaySound(data, winsound.SND_MEMORY)
        except Exception as e:
            log.exception("TTS failed: %s", e)
        finally:
            self.quiet_until = time.time() + CFG.get("echo_tail_seconds", 0.6)   # speaker/room tail
            self.last_text, self.last_end = text, time.time()
            self.busy.clear()
            emit("state", state=self.resting())


def beep():
    winsound.Beep(1200, 120)


# --- short reply mode (config "reply_style": "short" | "full") ----------------
# "เปิดสตีมให้แล้วครับ" = the user sees it happen -> a chime is enough. Questions, errors, answers
# (time, battery...) and pause/resume are always spoken.
ALWAYS_SPEAK = set()        # replies that are always spoken, even in short mode (none at the moment)


def short_mode():
    return CFG.get("reply_style", "short") == "short"


def short_ack(text):
    t = text.strip()
    return (short_mode() and t.endswith("แล้วครับ") and not t.startswith("ไม่")
            and t not in ALWAYS_SPEAK)


_EARCONS = {}


def earcon(kind):
    """soft short sound as an in-memory WAV: ok = rising, cancel = falling, listen = one high note"""
    if kind not in _EARCONS:
        import io
        import wave
        notes = {"ok": (880, 1320), "cancel": (660, 440), "listen": (1046,)}[kind]
        sr, dur = 22050, 0.085
        t = np.arange(int(sr * dur)) / sr
        env = np.minimum(1, t / 0.008) * np.exp(-t * 28)           # click-free attack, quick decay
        tone = np.concatenate([np.sin(2 * np.pi * f * t) * env for f in notes])
        pcm = (tone * 0.28 * 32767).astype("<i2").tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr); w.writeframes(pcm)
        _EARCONS[kind] = buf.getvalue()
    return _EARCONS[kind]
