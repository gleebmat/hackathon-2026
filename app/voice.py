"""Voice commands for the room display: "Okay Gleb, ..." said in the room, heard by the board's microphone.

The board (firmware/xiao_sense/sketch.ino) cuts speech out of its microphone stream by loudness and sends it, encrypted
with the camera frame key (AES-128-CTR) because the broker is public, to aau-hack26/rooms/<room>/audio. Payload: 16-byte
counter block + ciphertext of [1 flag byte (1 = last chunk of the utterance)] + 16 kHz mono 16-bit PCM.

In Velxio the laptop's microphone records instead (its sound is far better). The board still listens: its readings say
"speech": true while someone talks (app/main.py -> board_speech), shown as "Listening..." on the display. With
VOICE_BOARD_GATE=1 (a real board) only recordings the board heard too go to recognition; in Velxio the board samples
too little sound for that (32 ms every ~1.2 s, mostly gaps) and dropped many commands.

Speech to text: Whisper small.en (faster-whisper; NVIDIA GPU ~0.5 s, CPU ~3 s): on the real voice in the room it got
every sentence right. VOICE_ENGINE=vosk uses Vosk small-en restricted to the words the commands are made of (VOCAB;
CPU ~0.15 s, can't say "selfie") for laptops without a GPU. Only what follows "Okay Gleb" counts; everything else is
dropped. Audio and text are never stored. Commands (many ways to say each, see command()):
  book / reserve the room at 3 pm, for five o'clock, tomorrow at 10, in 30 minutes, now
                                   -> this room, 1 hour, 1 person (booked by the "Voice booking" account)
  play / put on / start rain, ocean, forest, cafe, white / pink / brown noise; louder, quieter; turn off the sound
                                   -> soundscape, only while the room is booked (like the display)
  take a selfie / photo / picture  -> selfie from the board camera, QR code for the display
  set a break / pause / timer for 10 minutes; we're back / end the break
                                   -> take a break (5-30 min) while the room is booked
  what can you do / help           -> the list of commands
The display shows and says the outcome: GET /api/display/<room> -> "voice".
Settings: VOICE_ENGINE (vosk or whisper), VOICE_MODEL (whisper model, small.en), VOICE_MIC (laptop or board),
VOICE=0 turns it off.
"""

import difflib
import glob
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import urllib.request
import zipfile
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from app import booking, db, display
from app.booking import ApiError
from app.vision import decrypt

log = logging.getLogger(__name__)

RATE = 16000
BLOCK = 512                                      # 32 ms, as on the board
SPEECH_ABOVE = 9                                 # dB over the room's background = someone talks
PRE_BLOCKS, HANG_BLOCKS, MAX_BLOCKS = 31, 25, 220   # keep 1 s before (the start of "Okay"), end after 0.8 s quiet, max 7 s
END_AFTER = 2.0          # seconds without a chunk: the utterance is over even without the "last" flag
MAX_SECONDS = 12         # longer utterances are cut (the board stops at 8 s)
LISTENING_FOR = 1.5      # seconds after a chunk the display still shows "listening"
SHOW_FOR = timedelta(seconds=60)
BOOK_HOURS, BOOK_SEATS = 1.0, 1
VOICE_EMAIL = "voice@display.local"
HOTWORDS = "Okay Gleb"   # makes Whisper write "Gleb", not "Glib" (a full example prompt made it repeat it in silence)
NO_SPEECH = 0.6          # Whisper's own "this was no speech" probability above which a segment is dropped

WAKE = ("ok", "okay", "okey", "o.k", "hey", "hi")
NUMBERS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                      "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}
NUMBERS.update({"thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "a": 1, "an": 1})
SOUND_WORDS = {"rain": "rain", "rainy": "rain", "raining": "rain", "ring": "rain", "ocean": "ocean", "sea": "ocean",
               "waves": "ocean", "beach": "ocean", "forest": "forest", "birds": "forest", "nature": "forest", "woods": "forest",
               "jungle": "forest", "cafe": "cafe", "café": "cafe", "coffee": "cafe", "restaurant": "cafe",
               "chatter": "cafe", "white": "white", "pink": "pink", "brown": "brown"}
VOLUME_STEP = 20
OFF = r"\b(stop|off|mute|silence|no more)\b|\bturn of\b"   # Vosk hears "turn off" as "turn of"
HELP = ("You can say: book the room at 3 pm, play rain, louder, turn off the sound, take a photo, "
        "set a break for 10 minutes, or we're back")
# Every word the commands are made of. Vosk only picks among these (anything else becomes "[unk]"): fast, and a chat
# can't come out as a command. ("selfie" isn't in Vosk's small model: "self", "photo" and "picture" cover it.)
VOCAB = sorted(set("""
okay ok hey hi gleb please can could would will you i we us me let's want like need to the a an this it that room for
at in on of and from by with my our is are be am pm p m
book booking reserve reservation grab get now right away immediately today tomorrow tonight morning afternoon evening
noon o'clock half past quarter hour hours minute minutes
play put start turn switch up down off some sound sounds noise music louder quieter softer volume
stop mute silence quiet no more
take make photo picture pic snapshot photograph self shot
set timer break pause give short back we're i'm finish end cancel over done return
what help do how commands thanks thank
""".split()) | set(NUMBERS) | set(SOUND_WORDS) - {"café"})
VOSK_DIR = db.ROOT / "models" / "vosk-model-small-en-us-0.15"
VOSK_URL = "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip"   # 41 MB

WAIT_FOR_COMMAND = timedelta(seconds=8)
BOARD_SLACK = 1.0        # seconds: the board's reading may come a little before the laptop's recording starts
BOARD_WAIT = 3.0         # seconds a finished laptop recording waits for the board's (late) "speech" reading
last: dict[str, dict] = {}       # room -> the last command and what came of it
waiting: dict[str, datetime] = {}   # room -> when a lone "Okay Gleb" was heard (the command comes next)
board_speech_at: dict[str, float] = {}  # room -> time.monotonic() of the board's last "speech": true
heard_at: dict[str, float] = {}  # room -> time.monotonic() of the last audio chunk or board "speech"
off: set[str] = set()            # rooms whose display switched Gleb off: "Okay Gleb" is ignored there
lock = threading.Lock()


def set_on(room_id: str, on: bool) -> None:
    """The display's Gleb switch. Off: every "Okay Gleb" in this room is ignored until it is switched on again."""
    with lock:
        if on:
            off.discard(room_id)
        else:
            off.add(room_id)
            waiting.pop(room_id, None)   # a lone "Okay Gleb" heard just before doesn't carry over


def board_speech(room_id: str) -> None:
    """The board's microphone hears someone talking (its reading says "speech": true)."""
    with lock:
        board_speech_at[room_id] = heard_at[room_id] = time.monotonic()


# --- text -> command ---

def words_of(text: str) -> list[str]:
    text = text.lower().replace("[unk]", " ").replace("p.m.", "pm").replace("a.m.", "am").replace("o.k.", "ok")
    text = re.sub(r"\b([ap]) m\b", r"\1m", text)                       # Vosk: "three p m"
    text = re.sub(r"\b(\w+) m\b", r"\1 am", text)                       # Vosk drops the "a" of "ten a m"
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
            elif n >= 20 and nxt in ("want", "won"):   # Vosk: "twenty want thirty" = 21:30
                n += 1
                i += 1
            out.append(str(n))
        else:
            out.append(w)
        i += 1
    return out


def wake_parts(ws: list[str]) -> list[list[str]]:
    """The words after each "Okay Gleb" up to the next one; [] when it isn't said."""
    def gleb(w: str) -> bool:
        return difflib.SequenceMatcher(None, w, "gleb").ratio() >= 0.6

    starts = [i for i in range(len(ws) - 1) if ws[i] in WAKE and gleb(ws[i + 1])]
    if not starts:
        return []
    # Words before the first "Okay Gleb" are ignored: in a loud room the recording also holds other people's talk.
    # A later "Okay Gleb" in the same breath starts the next command, also when its "okay" was misheard ("give
    # gleb"): "Gleb" only ever comes up as the wake word. Each command starts after its "Gleb".
    glebs = [starts[0] + 1] + [i for i in range(starts[0] + 2, len(ws)) if gleb(ws[i])]
    ends = [g - (1 if g - 1 > prev else 0) for prev, g in zip(glebs, glebs[1:])] + [len(ws)]
    parts = [ws[g + 1:e] for g, e in zip(glebs, ends)]
    return [p for p in parts[:-1] if p] + parts[-1:]   # an empty one only at the end (a lone "Okay Gleb": "Yes?")


def next_slot(t: datetime) -> datetime:
    """The first full or half hour at or after t."""
    start = booking.slot_start(t)
    return start if start >= t else start + timedelta(minutes=30)


def parse_time(ws: list[str], now: datetime) -> datetime | None:
    """When a booking should start: "now", "in 30 minutes", "at 3 pm", "for five o'clock", "tomorrow at 10",
    "half past four", "at noon"."""
    s = " ".join(ws)
    day = now + timedelta(days=1) if "tomorrow" in ws else now
    m = re.search(r"\bin (half (?:1|an?) hour|\d{1,3} (?:minute|hour)s?)\b", s)
    if m:
        part = m.group(1)
        n = 30 if part.startswith("half") else int(part.split()[0]) * (60 if "hour" in part else 1)
        return next_slot(now + timedelta(minutes=n))
    if day is now and re.search(r"\b(now|right away|immediately)\b", s):
        return booking.slot_start(now)
    if re.search(r"\bnoon\b", s):
        return day.replace(hour=12, minute=0, second=0, microsecond=0)
    m = re.search(r"\bhalf past (\d{1,2})\b", s)
    if m:
        hour, minute, ampm = int(m.group(1)), 30, None
    else:
        m = (re.search(r"\b(\d{1,2})(?::(\d{2})| (\d{2}))?\s*(am|pm)\b", s)
             or re.search(r"\b(?:at|from|for) (\d{1,2})(?::(\d{2})| (\d{2})\b)?(?! (?:hour|minute))", s)
             or re.search(r"\b(\d{1,2})(?::(\d{2}))? o'?clock\b", s)
             or re.search(r"\b(?:tomorrow|today) (\d{1,2})(?::(\d{2})| (\d{2})\b)?(?! (?:hour|minute))", s)
             or re.search(r"\b(\d{1,2}):(\d{2})\b", s))
        if not m:
            return None
        g = m.groups()
        hour = int(g[0])
        minute = int(next((x for x in g[1:] if x and x.isdigit()), 0))
        ampm = next((x for x in g[1:] if x in ("am", "pm")), None)
        if ampm is None and re.search(r"\b(afternoon|evening|tonight)\b", s):
            ampm = "pm"
        elif ampm is None and "morning" in ws:
            ampm = "am"
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    elif ampm is None and 1 <= hour <= 7:   # "at 3" in a study room means the afternoon
        hour += 12
    if hour > 23 or minute > 59:
        return None
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


def minutes_in(ws: list[str]) -> int | None:
    s = " ".join(ws)
    if re.search(r"\bhalf (?:1|an?) hour\b", s):
        return 30
    m = re.search(r"\b(\d{1,3})\s*(?:minute|min)", s) or re.search(r"\bfor (\d{1,3})\b", s)
    return int(m.group(1)) if m else None


def parse(text: str, now: datetime) -> list[dict]:
    """One command per "Okay Gleb" in the sentence (people say several in one breath); none without it."""
    return [command(rest, now) for rest in wake_parts(words_of(text))]


def command(rest: list[str], now: datetime) -> dict:
    """{"action": ..., ...} for the words after one "Okay Gleb"; "wake" when nothing came after it (yet). Many ways to
    say the same thing work, e.g. "book / reserve / grab the room", "play / put on / start rain", "photo / picture"."""
    if not rest:
        return {"action": "wake"}
    s = " ".join(rest)

    def said(pattern: str) -> bool:
        return re.search(pattern, s) is not None

    kind = next((SOUND_WORDS[w] for w in rest if w in SOUND_WORDS), None)
    if said(r"\b(help|commands)\b|\bwhat (can|do) you do\b"):
        return {"action": "help"}
    if (said(r"\b(we're|i'm|we are|i am|we're all|everyone is) back\b")
            or said(r"\b(end|stop|cancel|finish|over|done)\b.*\b(break|pause|timer)\b")
            or said(r"\b(break|pause|timer)\b.*\b(over|done|ended|finished)\b")):
        return {"action": "break_end"}
    if said(r"\b(timer|break|pause)\b"):
        return {"action": "break", "minutes": minutes_in(rest)}
    if said(r"\b(selfie|self|photo|photograph|picture|pic|snapshot)\b"):
        return {"action": "selfie"}
    step = (VOLUME_STEP if said(r"\b(louder|volume up|turn (it |the sound |the music )?up|more volume)\b") else
            -VOLUME_STEP if said(r"\b(quieter|softer|volume down|turn (it |the sound |the music )?down|less volume)\b")
            else 0)
    if kind and not said(OFF):   # "play some rain louder": both
        return {"action": "sound", "kind": kind, **({"step": step} if step else {})}
    if step:
        return {"action": "volume", "step": step}
    if said(r"\b(book|booked|books|booking|reserve|reserved|reservation|grab)\b|\bget (me |us )?(the |this |a )?room\b"):
        return {"action": "book", "start": parse_time(rest, now)}
    if kind or said(r"\b(sound|sounds|music|noise|play|playing|put on|turn on|switch on)\b"):
        if said(OFF):
            return {"action": "sound", "kind": "off"}
        return {"action": "sound", "kind": kind}
    if said(r"\b(mute|silence)\b|\bbe quiet\b"):
        return {"action": "sound", "kind": "off"}
    return {"action": "unknown"}


# --- command -> action ---

def voice_user(conn) -> int:
    row = conn.execute("SELECT id FROM users WHERE email = ?", (VOICE_EMAIL,)).fetchone()
    if row:
        return row["id"]
    # "!" is no valid password hash, so nobody can log in as this user
    return conn.execute("INSERT INTO users (email, name, pw_hash) VALUES (?, 'Voice booking', '!')",
                        (VOICE_EMAIL,)).lastrowid


def room_booker(conn, room_id: str, now: datetime):
    """Whoever has a booking of this room running right now (they are in the room): voice bookings go on their
    account, so they see them in My bookings and can cancel them there. None: nobody's booking is running."""
    return conn.execute("SELECT u.id, u.name, u.email FROM bookings b JOIN users u ON u.id = b.user_id "
                        "WHERE b.room_id = ? AND b.status = 'active' AND b.start <= ? AND b.end > ? AND u.email != ? "
                        "ORDER BY b.start, b.id LIMIT 1",
                        (room_id, booking.fmt(now), booking.fmt(now), VOICE_EMAIL)).fetchone()


def run(conn, room_id: str, cmd: dict, now: datetime, base_url: str) -> tuple[bool, str, dict]:
    """Does the command; returns (ok, message for the display, extra fields)."""
    action = cmd["action"]
    if action == "book":
        if cmd["start"] is None:
            return False, "At what time? Say for example: book the room at 3 pm, or now", {}
        start = cmd["start"]
        end = start + timedelta(hours=BOOK_HOURS)
        booker = room_booker(conn, room_id, now)
        if booker is None:
            # nobody's booking runs here: the shared "Voice booking" account; an overlapping voice booking of this
            # room is simply "already booked" (not the account's own "you already have a booking")
            same = conn.execute("SELECT start, end FROM bookings WHERE user_id = ? AND room_id = ? "
                                "AND status = 'active' AND start < ? AND end > ?",
                                (voice_user(conn), room_id, booking.fmt(end), booking.fmt(start))).fetchone()
            if same:
                return False, f"{room_id} is already booked from {same['start'][11:16]} to {same['end'][11:16]}", {}
        req = {"room_id": room_id, "start": start, "hours": BOOK_HOURS, "mode": "partial",
               "seats": BOOK_SEATS, "purpose": "custom", "custom_purpose": "Booked by voice"}
        b = booking.create_booking(conn, booker["id"] if booker else voice_user(conn), req, now)
        who = f"for {booker['name'] or booker['email']}" if booker else "1 person"
        return True, f"Booked {room_id}, {start:%H:%M}-{end:%H:%M}, {who}", {"booking_id": b["id"]}
    if action == "sound":
        if cmd["kind"] is None:
            return False, "Which sound? Rain, ocean, forest, cafe, white, pink or brown noise", {}
        if cmd["kind"] != "off" and not booking.current_bookings(conn, room_id, now):
            soon = conn.execute("SELECT start FROM bookings WHERE room_id = ? AND status = 'active' AND start > ? "
                                "AND substr(start, 1, 10) = ? ORDER BY start", (room_id, booking.fmt(now),
                                                                                 now.date().isoformat())).fetchone()
            if soon:
                return False, f"{room_id} is booked from {soon['start'][11:16]}: sounds can play from then", {}
            return False, "Sounds only play while the room is booked. Book it first", {}
        volume = max(0, min(100, display.sound(room_id)["volume"] + cmd.get("step", 0)))
        display.set_sound(room_id, cmd["kind"], volume)
        return True, "Sound off" if cmd["kind"] == "off" else f"Playing {cmd['kind']}", {"sound": cmd["kind"]}
    if action == "volume":
        current = display.sound(room_id)
        if current["kind"] == "off":
            return False, "No sound is playing", {}
        volume = max(0, min(100, current["volume"] + cmd["step"]))
        display.set_sound(room_id, current["kind"], volume)
        return True, f"{'Louder' if cmd['step'] > 0 else 'Quieter'}: volume {volume}", {"sound": current["kind"]}
    if action == "help":
        return True, HELP, {}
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
    return False, "Sorry, I didn't get that. Ask me what I can do", {}


def handle(conn, room_id: str, text: str, now: datetime, base_url: str) -> dict | None:
    """One transcribed sentence: runs each "Okay Gleb, ..." in it and remembers the outcome for the display. A lone
    "Okay Gleb" (then a pause) makes the next sentence within WAIT_FOR_COMMAND the command. Nothing happens while the
    display has Gleb switched off."""
    with lock:
        if room_id in off:
            log.warning("VOICE %s: %r ignored (Gleb is switched off on the display)", room_id, text)
            return None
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
    # The display says the answer out loud and the microphone hears it too: harmless, because no answer contains
    # "Okay Gleb" and "yes" isn't one of Vosk's words (so Gleb's own "Yes?" never becomes the awaited command).
    return last.get(room_id) if rests else None


def state(room_id: str, now: datetime) -> dict:
    """For the display: whether Gleb is on, whether the board hears speech right now (only while on), and the last
    command (for 60 s)."""
    with lock:
        on = room_id not in off
        cmd = last.get(room_id)
        listening = on and time.monotonic() - heard_at.get(room_id, -1e9) < LISTENING_FOR
    if cmd and now - datetime.fromisoformat(cmd["at"]) > SHOW_FOR:
        cmd = None
    return {"on": on, "listening": listening, "last": cmd}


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
        if getattr(self, "vosk", None):
            recognizer = self.vosk.KaldiRecognizer(self.vosk_model, RATE, self.grammar)
            recognizer.AcceptWaveform(audio.astype("<i2").tobytes())
            return json.loads(recognizer.FinalResult())["text"].replace("[unk]", "").strip()
        # The VAD filter and the no-speech check stop Whisper from "hearing" words in silence or hiss.
        segments, _ = self.model.transcribe(audio.astype(np.float32) / 32768.0, language="en", beam_size=1,
                                            hotwords=HOTWORDS, condition_on_previous_text=False, vad_filter=True)
        return " ".join(s.text.strip() for s in segments if s.no_speech_prob < NO_SPEECH).strip()

    def load(self) -> None:
        """Whisper (default) or Vosk (VOICE_ENGINE=vosk; downloads its 41 MB model on the first start)."""
        self.vosk = None
        if os.environ.get("VOICE_ENGINE", "whisper") == "vosk":
            import vosk   # imported here so tests and the backend run without it
            vosk.SetLogLevel(-1)
            self.vosk = vosk
            self.vosk_model = vosk.Model(str(vosk_model()))
            self.grammar = json.dumps([" ".join(VOCAB), "[unk]"])
            self.model_name, self.device = f"Vosk {VOSK_DIR.name} ({len(VOCAB)} words)", "CPU"
            return
        self.load_whisper()

    def load_whisper(self) -> None:
        """On the NVIDIA GPU when there is one and the CUDA libraries are installed (~0.3 s per command), else on the
        CPU (~3 s)."""
        from faster_whisper import WhisperModel   # imported here so tests and the backend run without it
        import ctranslate2
        for libs in glob.glob(str(Path(sys.prefix) / "Lib" / "site-packages" / "nvidia" / "*" / "bin")):
            os.environ["PATH"] = libs + os.pathsep + os.environ["PATH"]   # pip's CUDA DLLs (Windows)
        if ctranslate2.get_cuda_device_count() > 0:
            try:
                self.model = WhisperModel(self.model_name, device="cuda", compute_type="float16")
                self.warm_up()   # the CUDA libraries load on first use: fail here, not later
                self.device = "GPU"
                return
            except Exception as exc:
                log.warning("Whisper on the GPU failed (%s), using the CPU", exc)
        self.model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
        self.warm_up()
        self.device = "CPU"

    def warm_up(self) -> None:
        """One run on a second of faint noise at start, so the first real command isn't slow (~8 s: the GPU's
        libraries and kernels load on first use) and a GPU without the CUDA libraries fails here, not on every
        command. Without the VAD filter: it would find no speech in the noise and the model would never run."""
        noise = np.random.default_rng(0).normal(0, 0.001, RATE).astype(np.float32)
        list(self.model.transcribe(noise, language="en", beam_size=1, vad_filter=False)[0])

    def work(self) -> None:
        try:
            t = time.monotonic()
            self.load()
            log.warning("Voice commands on: %s on the %s, loaded in %.1f s", self.model_name, self.device,
                        time.monotonic() - t)
        except Exception:
            log.exception("Voice commands off: the speech model could not be loaded")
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
                # VOICE_LOG=1 prints every sentence (for testing); otherwise only "Okay Gleb" commands are logged
                (log.warning if os.environ.get("VOICE_LOG") == "1" else log.info)(
                    "heard in %s (%.1f s audio, %.1f s to text): %r", room_id, len(pcm) / 2 / RATE,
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
        # the background also rises slowly while someone talks: in a room full of chatter that chatter becomes the
        # background (otherwise nothing ever ends and every recording runs to the maximum), a close voice stays above
        self.floor = self.floor * 0.995 + db * 0.005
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
                device = microphone(sounddevice)
                rate = int(device["default_samplerate"])
                block = rate * BLOCK // RATE
                with sounddevice.InputStream(device=device["index"], samplerate=rate, channels=1, dtype="int16",
                                             blocksize=block) as mic:
                    log.warning("Voice: the laptop microphone (%s) listens for %s", device["name"], room_id)
                    self.listener.laptop_room = room_id
                    gate = os.environ.get("VOICE_BOARD_GATE") == "1"
                    speech, started, pending = Speech(), 0.0, []
                    while display.online(room_id):
                        samples = mic.read(block)[0][:, 0]
                        talking = speech.parts is not None
                        utterance = speech.feed(samples)
                        if not talking and speech.parts is not None:   # speech starts (with 0.5 s before it)
                            started = time.monotonic() - PRE_BLOCKS * BLOCK / RATE
                        if utterance is not None:
                            pending.append((started, time.monotonic(), utterance))
                        # VOICE_BOARD_GATE=1 (a real board): only what the board heard too goes to recognition; its
                        # reading may come a few seconds late, so a recording waits for it a bit. In Velxio the board
                        # samples too little sound for that, so by default its "speech" only shows "Listening...".
                        with lock:
                            board_at = board_speech_at.get(room_id, -1e9)
                        for item in list(pending):
                            if not gate or board_at >= item[0] - BOARD_SLACK:
                                pending.remove(item)
                                self.listener.todo.put((room_id, resample(item[2], rate).tobytes()))
                            elif time.monotonic() - item[1] > BOARD_WAIT:
                                pending.remove(item)
            except Exception:
                log.exception("Voice: the laptop microphone failed")
                time.sleep(5)
            finally:
                self.listener.laptop_room = None


def microphone(sounddevice) -> dict:
    """VOICE_MIC_DEVICE (part of the name, e.g. "Brio" or "Realtek") picks the microphone, else the Windows default."""
    wanted = os.environ.get("VOICE_MIC_DEVICE", "").strip().lower()
    if wanted:
        for device in sounddevice.query_devices():
            if wanted in device["name"].lower() and device["max_input_channels"] > 0:
                return device
        log.warning("Voice: no microphone named like %r, using the default", wanted)
    return sounddevice.query_devices(kind="input")


def resample(samples: np.ndarray, rate: int) -> np.ndarray:
    if rate == RATE:
        return samples.astype("<i2")
    n = int(len(samples) * RATE / rate)
    return np.interp(np.linspace(0, len(samples) - 1, n), np.arange(len(samples)), samples).astype("<i2")


def vosk_model() -> Path:
    """The Vosk model folder; downloaded (41 MB from alphacephei.com) and unpacked on the first start."""
    if not VOSK_DIR.exists():
        log.warning("Voice: downloading the Vosk model (41 MB) from %s", VOSK_URL)
        archive = VOSK_DIR.parent / "vosk-download.zip"
        urllib.request.urlretrieve(VOSK_URL, archive)
        with zipfile.ZipFile(archive) as z:
            z.extractall(VOSK_DIR.parent)
        archive.unlink()
    return VOSK_DIR


def start(key: bytes | None, act: Callable[[str, str], None]) -> Voice | None:
    if os.environ.get("VOICE", "1") == "0" or key is None:
        log.warning("Voice commands off: %s", "VOICE=0" if key is not None else "no FRAME_KEY / frame_key.h")
        return None
    listener = Voice(key, act, os.environ.get("VOICE_MODEL", "small.en"))
    if os.environ.get("VOICE_MIC", "laptop") == "laptop":
        LaptopMic(listener)
    return listener
