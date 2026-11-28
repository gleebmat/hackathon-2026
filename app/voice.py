"""Voice commands for the room display: "Okay Gleb, ..." said in the room, heard by the board's microphone.

The board (firmware/xiao_sense/sketch.ino) cuts speech out of its microphone stream by loudness and sends it, encrypted
with the camera frame key (AES-128-CTR) because the broker is public, to aau-hack26/rooms/<room>/audio. Payload: 16-byte
counter block + ciphertext of [1 flag byte (1 = last chunk of the utterance)] + 16 kHz mono 16-bit PCM.

Here each utterance becomes text with Whisper small.en (faster-whisper, CPU, int8: ~1 s per command). Only sentences
that start with "Okay Gleb" count; everything else is dropped. Audio and text are never stored. Commands, the same as
the display's buttons:
  book the room at 3 pm / now      -> this room, 1 hour, 1 person (booked by the "Voice booking" account)
  play rain / stop the sound       -> soundscape, only while the room is booked (like the display)
  take a selfie                    -> selfie from the board camera, QR code for the display
  set a timer for 10 minutes       -> take a break (5-30 min); "stop the timer" ends it
The display shows the outcome: GET /api/display/<room> -> "voice".
Settings: VOICE_MODEL (default small.en), VOICE=0 turns it off.
"""

import difflib
import glob
import logging
import os
import queue
import re
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from app import booking, display
from app.booking import ApiError
from app.vision import decrypt

log = logging.getLogger(__name__)

RATE = 16000
END_AFTER = 2.0          # seconds without a chunk: the utterance is over even without the "last" flag
MAX_SECONDS = 12         # longer utterances are cut (the board stops at 8 s)
LISTENING_FOR = 1.5      # seconds after a chunk the display still shows "listening"
SHOW_FOR = timedelta(seconds=60)
BOOK_HOURS, BOOK_SEATS = 1.0, 1
VOICE_EMAIL = "voice@display.local"
HOTWORDS = "Okay Gleb"   # makes Whisper write "Gleb", not "Glib" (a full example prompt made it repeat it in silence)
NO_SPEECH = 0.6          # Whisper's own "this was no speech" probability above which a segment is dropped

WAKE = ("ok", "okay", "okey", "o.k")
NUMBERS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                      "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}
NUMBERS.update({"thirty": 30, "forty": 40, "fifty": 50, "a": 1, "an": 1})
SOUND_WORDS = {"rain": "rain", "ocean": "ocean", "sea": "ocean", "waves": "ocean", "forest": "forest",
               "birds": "forest", "cafe": "cafe", "café": "cafe", "coffee": "cafe", "white": "white",
               "pink": "pink", "brown": "brown"}

last: dict[str, dict] = {}       # room -> the last command and what came of it
heard_at: dict[str, float] = {}  # room -> time.monotonic() of the last audio chunk
lock = threading.Lock()


# --- text -> command ---

def words_of(text: str) -> list[str]:
    text = text.lower().replace("p.m.", "pm").replace("a.m.", "am").replace("o.k.", "ok")
    text = re.sub(r"(\d)\s*(am|pm)\b", r"\1 \2", text)
    text = re.sub(r"[^\w:'é ]+", " ", text)
    return merge_numbers([w.strip("'") for w in text.split()])


def merge_numbers(ws: list[str]) -> list[str]:
    """Number words to digits: "twenty five" -> "25", "three" -> "3" ("a"/"an" only before minutes/hours)."""
    out: list[str] = []
    i = 0
    while i < len(ws):
        w = ws[i]
        nxt = ws[i + 1] if i + 1 < len(ws) else ""
        if w in ("a", "an") and nxt not in ("minute", "hour"):
            out.append(w)
        elif w in NUMBERS:
            n = NUMBERS[w]
            if n >= 20 and nxt in NUMBERS and 0 < NUMBERS[nxt] < 10 and nxt not in ("a", "an"):
                n += NUMBERS[nxt]
                i += 1
            out.append(str(n))
        else:
            out.append(w)
        i += 1
    return out


def wake_rest(ws: list[str]) -> list[str] | None:
    """The words after "Okay Gleb", or None when the sentence doesn't start with it."""
    for i in range(min(3, len(ws) - 1)):
        if ws[i] in WAKE and difflib.SequenceMatcher(None, ws[i + 1], "gleb").ratio() >= 0.6:
            return ws[i + 2:]
    return None


def parse_time(ws: list[str], now: datetime) -> datetime | None:
    s = " ".join(ws)
    if re.search(r"\b(now|right away|immediately)\b", s):
        return booking.slot_start(now)
    m = re.search(r"\bhalf past (\d{1,2})\b", s)
    if m:
        hour, minute, ampm = int(m.group(1)), 30, None
    else:
        m = (re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", s)
             or re.search(r"\b(?:at|from)\s+(\d{1,2})(?::(\d{2})|\s+(?:o'?clock|oclock)|\s+(\d{2})\b)?", s)
             or re.search(r"\b(\d{1,2}):(\d{2})\b", s))
        if not m:
            return None
        g = m.groups()
        hour = int(g[0])
        minute = int(next((x for x in g[1:] if x and x.isdigit()), 0))
        ampm = next((x for x in g[1:] if x in ("am", "pm")), None)
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    elif ampm is None and 1 <= hour <= 7:   # "at 3" in a study room means the afternoon
        hour += 12
    if hour > 23 or minute > 59:
        return None
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def minutes_in(ws: list[str]) -> int | None:
    s = " ".join(ws)
    if re.search(r"\bhalf an? hour\b", s):
        return 30
    m = re.search(r"\b(\d{1,3})\s*(?:minute|min)", s) or re.search(r"\bfor (\d{1,3})\b", s)
    return int(m.group(1)) if m else None


def parse(text: str, now: datetime) -> dict | None:
    """None: not meant for us (no "Okay Gleb"). Otherwise {"action": ..., ...}."""
    rest = wake_rest(words_of(text))
    if rest is None:
        return None
    s = " ".join(rest)
    if re.search(r"\b(timer|break)\b", s):
        if re.search(r"\b(stop|cancel|end|off)\b", s):
            return {"action": "timer_stop"}
        return {"action": "timer", "minutes": minutes_in(rest)}
    if re.search(r"\b(selfie|photo|picture)\b", s):
        return {"action": "selfie"}
    if re.search(r"\bbook", s):
        return {"action": "book", "start": parse_time(rest, now)}
    if re.search(r"\b(sound|music|noise|play|playing)\b", s) or any(w in SOUND_WORDS for w in rest):
        if re.search(r"\b(stop|off|silence|quiet)\b", s):
            return {"action": "sound", "kind": "off"}
        kind = next((SOUND_WORDS[w] for w in rest if w in SOUND_WORDS), None)
        return {"action": "sound", "kind": kind}
    return {"action": "unknown"}


# --- command -> action ---

def voice_user(conn) -> int:
    row = conn.execute("SELECT id FROM users WHERE email = ?", (VOICE_EMAIL,)).fetchone()
    if row:
        return row["id"]
    # "!" is no valid password hash, so nobody can log in as this user
    return conn.execute("INSERT INTO users (email, name, pw_hash) VALUES (?, 'Voice booking', '!')",
                        (VOICE_EMAIL,)).lastrowid


def run(conn, room_id: str, cmd: dict, now: datetime, base_url: str) -> tuple[bool, str, dict]:
    """Does the command; returns (ok, message for the display, extra fields)."""
    action = cmd["action"]
    if action == "book":
        if cmd["start"] is None:
            return False, "Say a time: \"Okay Gleb, book the room at 3 pm\" (or \"now\")", {}
        req = {"room_id": room_id, "start": cmd["start"], "hours": BOOK_HOURS, "mode": "partial",
               "seats": BOOK_SEATS, "purpose": "custom", "custom_purpose": "Booked by voice"}
        b = booking.create_booking(conn, voice_user(conn), req, now)
        start = cmd["start"]
        return True, f"Booked {room_id}, {start:%H:%M}-{start + timedelta(hours=BOOK_HOURS):%H:%M}, 1 person", \
            {"booking_id": b["id"]}
    if action == "sound":
        if cmd["kind"] is None:
            return False, "Which sound? Rain, ocean, forest, cafe, white, pink or brown noise", {}
        if cmd["kind"] != "off" and not booking.current_bookings(conn, room_id, now):
            return False, "Sounds only play while the room is booked", {}
        volume = display.sound(room_id)["volume"]
        display.set_sound(room_id, cmd["kind"], volume)
        return True, "Sound off" if cmd["kind"] == "off" else f"Playing {cmd['kind']}", {"sound": cmd["kind"]}
    if action == "selfie":
        taken = display.take_selfie(room_id, now)
        if taken is None:
            return False, "The camera isn't live right now", {}
        url = f"{base_url}/api/selfies/{taken[0]}"
        return True, "Selfie taken: scan the code", {"selfie_url": url, "qr_svg": display.qr_svg(url),
                                                     "expires_at": taken[1].isoformat(timespec="seconds")}
    if action == "timer":
        minutes = cmd["minutes"]
        if minutes is None:
            return False, "For how long? \"Okay Gleb, set a timer for 10 minutes\"", {}
        if not 5 <= minutes <= 30:
            return False, "A timer is 5 to 30 minutes", {}
        until = booking.start_break(conn, room_id, minutes, now)
        return True, f"Timer: break for {minutes} minutes", {"break_until": until}
    if action == "timer_stop":
        booking.end_break(conn, room_id, now)
        return True, "Timer stopped", {"break_until": None}
    return False, "Sorry, I can book the room, play a sound, take a selfie or set a timer", {}


def handle(conn, room_id: str, text: str, now: datetime, base_url: str) -> dict | None:
    """One transcribed sentence: runs it if it starts with "Okay Gleb" and remembers the outcome for the display."""
    cmd = parse(text, now)
    if cmd is None:
        return None
    try:
        ok, message, extra = run(conn, room_id, cmd, now, base_url)
    except ApiError as exc:
        ok, message, extra = False, exc.message, {}
    with lock:
        n = last.get(room_id, {}).get("id", 0) + 1
        last[room_id] = {"id": n, "at": now.isoformat(timespec="seconds"), "text": text.strip(),
                         "action": cmd["action"], "ok": ok, "message": message, **extra}
    log.warning("VOICE %s: %r -> %s", room_id, text.strip(), message)
    return last[room_id]


def state(room_id: str, now: datetime) -> dict:
    """For the display: whether the board is sending speech right now, and the last command (for 60 s)."""
    with lock:
        cmd = last.get(room_id)
        listening = time.monotonic() - heard_at.get(room_id, -1e9) < LISTENING_FOR
    if cmd and now - datetime.fromisoformat(cmd["at"]) > SHOW_FOR:
        cmd = None
    return {"listening": listening, "last": cmd}


# --- audio from the board ---

def without_gaps(samples: np.ndarray) -> np.ndarray:
    """Drops runs of 8+ exact zeros: in Velxio the microphone has holes where no audio came in (a real microphone
    never gives that many zeros in a row), and Whisper understands the speech better without them."""
    zero = np.concatenate([[0], (samples == 0).astype(np.int8), [0]])
    edges = np.diff(zero)
    keep = np.ones(len(samples), bool)
    for start, end in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)):
        if end - start >= 8:
            keep[start:end] = False
    return samples[keep]


class Voice:
    """Puts the board's audio chunks together per room and transcribes each utterance in a background thread."""

    def __init__(self, key: bytes, act: Callable[[str, str], None], model: str):
        self.key, self.act, self.model_name = key, act, model
        self.parts: dict[str, list[bytes]] = {}
        self.last_chunk: dict[str, float] = {}
        self.todo: queue.Queue = queue.Queue()
        self.model = None
        threading.Thread(target=self.work, daemon=True, name="voice").start()

    def submit(self, room_id: str, payload: bytes) -> None:
        try:
            plain = decrypt(self.key, payload)
        except Exception:
            log.warning("audio from %s could not be read (wrong key?)", room_id)
            return
        if not plain:
            return
        with lock:
            heard_at[room_id] = time.monotonic()
            self.last_chunk[room_id] = time.monotonic()
            self.parts.setdefault(room_id, []).append(plain[1: 1 + (len(plain) - 1) // 2 * 2])   # whole samples
            done = plain[0] & 1
        if done:
            self.finish(room_id)

    def finish(self, room_id: str) -> None:
        with lock:
            pcm = b"".join(self.parts.pop(room_id, []))
            self.last_chunk.pop(room_id, None)
        if len(pcm) >= RATE // 2:   # at least ~0.25 s
            self.todo.put((room_id, pcm[: MAX_SECONDS * RATE * 2]))

    def transcribe(self, pcm: bytes) -> str:
        audio = without_gaps(np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2"))
        if len(audio) < RATE // 4:
            return ""
        # The VAD filter and the no-speech check stop Whisper from "hearing" words in silence or hiss.
        segments, _ = self.model.transcribe(audio.astype(np.float32) / 32768.0, language="en", beam_size=5,
                                            hotwords=HOTWORDS, condition_on_previous_text=False, vad_filter=True)
        return " ".join(s.text.strip() for s in segments if s.no_speech_prob < NO_SPEECH).strip()

    def load(self) -> None:
        """On the NVIDIA GPU when there is one and the CUDA libraries are installed (~0.3 s per command), else on the
        CPU (~3 s)."""
        from faster_whisper import WhisperModel   # imported here so tests and the backend run without it
        import ctranslate2
        for libs in glob.glob(str(Path(sys.prefix) / "Lib" / "site-packages" / "nvidia" / "*" / "bin")):
            os.environ["PATH"] = libs + os.pathsep + os.environ["PATH"]   # pip's CUDA DLLs (Windows)
        if ctranslate2.get_cuda_device_count() > 0:
            try:
                self.model = WhisperModel(self.model_name, device="cuda", compute_type="float16")
                self.transcribe(b"\0" * RATE)   # the CUDA libraries load on first use: fail here, not later
                self.device = "GPU"
                return
            except Exception as exc:
                log.warning("Whisper on the GPU failed (%s), using the CPU", exc)
        self.model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
        self.device = "CPU"

    def work(self) -> None:
        try:
            t = time.monotonic()
            self.load()
            log.info("Voice commands on: Whisper %s on the %s, loaded in %.1f s", self.model_name, self.device,
                     time.monotonic() - t)
        except Exception:
            log.exception("Voice commands off: Whisper %s could not be loaded", self.model_name)
            return
        while True:
            try:
                room_id, pcm = self.todo.get(timeout=0.5)
            except queue.Empty:
                with lock:
                    stale = [r for r, t in self.last_chunk.items() if time.monotonic() - t > END_AFTER]
                for room_id in stale:
                    self.finish(room_id)
                continue
            try:
                t = time.monotonic()
                text = self.transcribe(pcm)
                log.info("heard in %s (%.1f s audio, %.1f s to text): %r", room_id, len(pcm) / 2 / RATE,
                         time.monotonic() - t, text)
                if text:
                    self.act(room_id, text)
            except Exception:   # one bad utterance must never stop the listener
                log.exception("voice command in %s failed", room_id)


def start(key: bytes | None, act: Callable[[str, str], None]) -> Voice | None:
    if os.environ.get("VOICE", "1") == "0" or key is None:
        log.warning("Voice commands off: %s", "VOICE=0" if key is not None else "no FRAME_KEY / frame_key.h")
        return None
    return Voice(key, act, os.environ.get("VOICE_MODEL", "small.en"))
