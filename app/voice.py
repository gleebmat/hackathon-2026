"""Voice commands for the room display: "Okay Gleb, ..." said in the room, heard by the board's microphone.

The board (firmware/xiao_sense/sketch.ino) cuts speech out of its microphone stream by loudness and sends it, encrypted
with the camera frame key (AES-128-CTR) because the broker is public, to aau-hack26/rooms/<room>/audio. Payload: 16-byte
counter block + ciphertext of [1 flag byte (1 = last chunk of the utterance)] + 16 kHz mono 16-bit PCM.

In Velxio the laptop's microphone records instead (its sound is far better), but only speech the board noticed too:
the board sends "speech": true in its readings while someone talks (app/main.py -> board_speech), and a recording
from the laptop counts only if the board heard speech meanwhile. So the board is the trigger, the laptop the ear.

Here each utterance becomes text with Whisper small.en (faster-whisper: NVIDIA GPU ~0.3 s per command, CPU ~3 s). Only sentences
that start with "Okay Gleb" count; everything else is dropped. Audio and text are never stored. Commands, the same as
the display's buttons:
  book the room at 3 pm / now      -> this room, 1 hour, 1 person (booked by the "Voice booking" account)
  play rain / stop the sound       -> soundscape, only while the room is booked (like the display)
  take a selfie                    -> selfie from the board camera, QR code for the display
  set a break for 10 minutes       -> take a break (5-30 min; "timer" works too); "end the break" ends it
The display shows the outcome: GET /api/display/<room> -> "voice".
Settings: VOICE_MODEL (default small.en), VOICE_MIC (laptop or board), VOICE=0 turns it off.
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
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from app import booking, display
from app.booking import ApiError
from app.vision import decrypt

log = logging.getLogger(__name__)

RATE = 16000
BLOCK = 512                                      # 32 ms, as on the board
SPEECH_ABOVE = 12                                # dB over the room's background = someone talks
PRE_BLOCKS, HANG_BLOCKS, MAX_BLOCKS = 16, 25, 375   # keep 0.5 s before, end after 0.8 s quiet, max 12 s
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

WAIT_FOR_COMMAND = timedelta(seconds=8)
last: dict[str, dict] = {}       # room -> the last command and what came of it
waiting: dict[str, datetime] = {}   # room -> when a lone "Okay Gleb" was heard (the command comes next)
muted_until: dict[str, float] = {}  # room -> time.monotonic() until which the display is still saying an answer
board_speech_at: dict[str, float] = {}  # room -> time.monotonic() of the board's last "speech": true
BOARD_SLACK = 1.0        # seconds: the board's reading may come a little before the laptop's recording starts
BOARD_WAIT = 3.0         # seconds a finished laptop recording waits for the board's (late) "speech" reading


def board_speech(room_id: str) -> None:
    """The board's microphone hears someone talking (its reading says "speech": true)."""
    with lock:
        board_speech_at[room_id] = heard_at[room_id] = time.monotonic()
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


def wake_parts(ws: list[str]) -> list[list[str]]:
    """The words after each "Okay Gleb" up to the next one; [] unless the sentence starts with it (one filler word
    like "um" before it is fine)."""
    starts = [i for i in range(len(ws) - 1)
              if ws[i] in WAKE and difflib.SequenceMatcher(None, ws[i + 1], "gleb").ratio() >= 0.6]
    if not starts or starts[0] > 1:
        return []
    return [ws[a + 2:b] for a, b in zip(starts, starts[1:] + [len(ws)])]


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


def parse(text: str, now: datetime) -> list[dict]:
    """One command per "Okay Gleb" in the sentence (people say several in one breath); none without it."""
    return [command(rest, now) for rest in wake_parts(words_of(text))]


def command(rest: list[str], now: datetime) -> dict:
    """{"action": ..., ...} for the words after one "Okay Gleb"; "wake" when nothing came after it (yet)."""
    if not rest:
        return {"action": "wake"}
    s = " ".join(rest)
    if re.search(r"\b(timer|break)\b", s):
        if re.search(r"\b(stop|cancel|end|off)\b", s):
            return {"action": "break_end"}
        return {"action": "break", "minutes": minutes_in(rest)}
    if re.search(r"\b(selfie|photo|picture)\b", s):
        return {"action": "selfie"}
    if re.search(r"\b(book|reserv)", s):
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
            return False, "At what time? Say for example: book the room at 3 pm, or now", {}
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
    if action == "break":
        minutes = cmd["minutes"]
        if minutes is None:
            return False, "For how long? Say for example: set a break for 10 minutes", {}
        if not 5 <= minutes <= 30:
            return False, "A break is 5 to 30 minutes", {}
        until = booking.start_break(conn, room_id, minutes, now)
        return True, f"Break for {minutes} minutes", {"break_until": until}
    if action == "break_end":
        booking.end_break(conn, room_id, now)
        return True, "Break ended", {"break_until": None}
    return False, "Sorry, I can book the room, play a sound, take a selfie or set a break", {}


def handle(conn, room_id: str, text: str, now: datetime, base_url: str) -> dict | None:
    """One transcribed sentence: runs each "Okay Gleb, ..." in it and remembers the outcome for the display. A lone
    "Okay Gleb" (then a pause) makes the next sentence within WAIT_FOR_COMMAND the command."""
    words = words_of(text)
    rests = wake_parts(words)
    if not rests and room_id in waiting and now - waiting[room_id] <= WAIT_FOR_COMMAND:
        rests = [words]
    waiting.pop(room_id, None)
    for rest in rests:
        cmd = command(rest, now)
        if cmd["action"] == "wake":
            waiting[room_id] = now
            ok, message, extra = True, "Yes?", {}
        else:
            try:
                ok, message, extra = run(conn, room_id, cmd, now, base_url)
            except ApiError as exc:
                ok, message, extra = False, exc.message, {}
        said = "Okay Gleb, " + " ".join(rest) if rest else "Okay Gleb"
        with lock:
            n = last.get(room_id, {}).get("id", 0) + 1
            last[room_id] = {"id": n, "at": now.isoformat(timespec="seconds"), "text": said,
                             "action": cmd["action"], "ok": ok, "message": message, **extra}
        log.warning("VOICE %s: %r -> %s", room_id, said, message)
        with lock:   # the display says the answer out loud: the laptop microphone doesn't listen meanwhile
            muted_until[room_id] = max(muted_until.get(room_id, 0.0), time.monotonic()) + speaking_time(message)
    return last.get(room_id) if rests else None


def speaking_time(message: str) -> float:
    """Seconds until the display has said the answer: up to one poll (1.5 s) plus ~14 characters per second."""
    return 2.0 + len(message) / 14


def state(room_id: str, now: datetime) -> dict:
    """For the display: whether the board hears speech right now, and the last command (for 60 s)."""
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
        self.laptop_room: str | None = None
        threading.Thread(target=self.work, daemon=True, name="voice").start()

    def submit(self, room_id: str, payload: bytes) -> None:
        if self.laptop_room == room_id:   # the laptop microphone stands in for this board's (LaptopMic)
            return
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


class Speech:
    """Cuts speech out of a stream of 32 ms blocks the way the board does: clearly louder than the room's background
    (which it follows slowly), from 0.5 s before until 0.8 s of quiet, at most 8 s."""

    def __init__(self):
        self.floor = 40.0
        self.before: deque = deque(maxlen=PRE_BLOCKS)
        self.parts: list[np.ndarray] | None = None
        self.quiet = 0

    def reset(self) -> None:
        """Forgets the speech so far (keeps the background level)."""
        self.parts = None
        self.before.clear()

    def feed(self, block: np.ndarray) -> np.ndarray | None:
        """One block of int16 samples; returns the whole utterance when one has just ended."""
        rms = np.sqrt(np.mean(block.astype(np.float64) ** 2)) if len(block) else 0.0
        db = min(95.0, max(30.0, 90 + 20 * np.log10(rms / 32768 + 1e-9)))
        if self.parts is None:
            self.floor = self.floor * 0.98 + db * 0.02
            self.before.append(block)
            if db > self.floor + SPEECH_ABOVE:
                self.parts, self.quiet = list(self.before), 0
            return None
        self.parts.append(block)
        self.quiet = 0 if db > self.floor + SPEECH_ABOVE - 4 else self.quiet + 1
        if self.quiet < HANG_BLOCKS and len(self.parts) < MAX_BLOCKS:
            return None
        speech, self.parts = np.concatenate(self.parts), None
        self.before.clear()
        return speech


class LaptopMic:
    """Velxio's simulated microphone loses ~75% of the sound, too much to understand speech. So while a display board
    is online, the laptop's own microphone stands in for the board's (as the display window stands in for its
    display); the board's audio is ignored meanwhile. VOICE_MIC=board turns this off (a real board)."""

    def __init__(self, listener: Voice):
        self.listener = listener
        threading.Thread(target=self.run, daemon=True, name="laptop-mic").start()

    def run(self) -> None:
        import sounddevice   # imported here so tests and computers without it run without it
        while True:
            room_id = next((r for r in list(display.board_seen) if display.online(r)), None)
            if room_id is None:
                time.sleep(1)
                continue
            try:
                rate = int(sounddevice.query_devices(kind="input")["default_samplerate"])
                block = rate * BLOCK // RATE
                with sounddevice.InputStream(samplerate=rate, channels=1, dtype="int16", blocksize=block) as mic:
                    log.warning("Voice: the laptop microphone listens for %s (stands in for the board's)", room_id)
                    self.listener.laptop_room = room_id
                    speech, started, pending = Speech(), 0.0, []
                    while display.online(room_id):
                        samples = mic.read(block)[0][:, 0]
                        with lock:
                            muted = time.monotonic() < muted_until.get(room_id, 0.0)
                        if muted:   # the display is talking: that's Gleb, not a person
                            speech.reset()
                            continue
                        talking = speech.parts is not None
                        utterance = speech.feed(samples)
                        if not talking and speech.parts is not None:   # speech starts (with 0.5 s before it)
                            started = time.monotonic() - PRE_BLOCKS * BLOCK / RATE
                        if utterance is not None:
                            pending.append((started, time.monotonic(), utterance))
                        # the board is the trigger: nothing it didn't hear goes to Whisper. Its reading can come a
                        # few seconds late (Velxio runs slower than real time), so a recording waits for it a bit.
                        with lock:
                            board_at = board_speech_at.get(room_id, -1e9)
                        for item in list(pending):
                            if board_at >= item[0] - BOARD_SLACK:
                                pending.remove(item)
                                self.listener.todo.put((room_id, resample(item[2], rate).tobytes()))
                            elif time.monotonic() - item[1] > BOARD_WAIT:
                                pending.remove(item)
            except Exception:
                log.exception("Voice: the laptop microphone failed")
                time.sleep(5)
            finally:
                self.listener.laptop_room = None


def resample(samples: np.ndarray, rate: int) -> np.ndarray:
    if rate == RATE:
        return samples.astype("<i2")
    n = int(len(samples) * RATE / rate)
    return np.interp(np.linspace(0, len(samples) - 1, n), np.arange(len(samples)), samples).astype("<i2")


def start(key: bytes | None, act: Callable[[str, str], None]) -> Voice | None:
    if os.environ.get("VOICE", "1") == "0" or key is None:
        log.warning("Voice commands off: %s", "VOICE=0" if key is not None else "no FRAME_KEY / frame_key.h")
        return None
    listener = Voice(key, act, os.environ.get("VOICE_MODEL", "small.en"))
    if os.environ.get("VOICE_MIC", "laptop") == "laptop":
        LaptopMic(listener)
    return listener
