import os
from datetime import datetime

import numpy as np
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi.testclient import TestClient

from app import display, main, voice
from tests.test_api import NOW, app_env, book, room, time_now, user  # noqa: F401

ROOM = "V.1.03"


@pytest.fixture(autouse=True)
def clean():
    for state in (voice.last, voice.heard_at, voice.waiting, voice.off, display.sounds, display.selfies,
                  display.frames):
        state.clear()


def say(text):
    main.voice_command(ROOM, text)
    return voice.last.get(ROOM)


def shown():
    return TestClient(main.app).get(f"/api/display/{ROOM}").json()["voice"]


@pytest.mark.parametrize("text, cmd", [
    ("Okay Gleb, book the room at 3 p.m.", {"action": "book", "start": datetime(2026, 11, 27, 15, 0)}),
    ("OK, Glib. Book the room at 14:30.", {"action": "book", "start": datetime(2026, 11, 27, 14, 30)}),
    ("Okay Gleb book the room now", {"action": "book", "start": datetime(2026, 11, 27, 10, 0)}),
    ("Okay, Glebe, book a room at half past four", {"action": "book", "start": datetime(2026, 11, 27, 16, 30)}),
    ("Okay Gleb, book the room.", {"action": "book", "start": None}),
    ("Okay Gleb, play rain.", {"action": "sound", "kind": "rain"}),
    ("Okay Gleb, play some ocean sounds", {"action": "sound", "kind": "ocean"}),
    ("Okay Gleb, stop the sound.", {"action": "sound", "kind": "off"}),
    ("Okay Gleb, play a sound", {"action": "sound", "kind": None}),
    ("Okay Gleb, take a selfie!", {"action": "selfie"}),
    ("Okay Gleb, set a timer for ten minutes.", {"action": "break", "minutes": 10}),
    ("Okay Gleb, set a break for 15 minutes", {"action": "break", "minutes": 15}),
    ("we were talking and okay gleb play rain", {"action": "sound", "kind": "rain"}),   # talk before it is ignored
    ("Okay Gleb, set a timer for 25 minutes", {"action": "break", "minutes": 25}),
    ("Okay Gleb, set a timer for twenty five minutes", {"action": "break", "minutes": 25}),
    ("Okay Gleb, set a timer.", {"action": "break", "minutes": None}),
    ("Okay Gleb, stop the timer", {"action": "break_end"}),
    ("Okay Gleb, what's the weather?", {"action": "unknown"}),
    ("Let's book the room at 3 pm", None),          # no "Okay Gleb": not for us
    ("Okay, let's go", None),
])
def test_parse(text, cmd):
    assert voice.parse(text, NOW) == ([cmd] if cmd else [])


def test_several_commands_in_one_breath():
    said = "Okay Gleb, book the room at 19.30. Okay Gleb, take a break for 20 minutes. Hello Gleb, okay Gleb"
    assert voice.parse(said, NOW) == [{"action": "book", "start": datetime(2026, 11, 27, 19, 30)},
                                      {"action": "break", "minutes": 20}, {"action": "wake"}]


def test_command_after_a_pause(app_env, time_now):
    assert say("Okay Gleb.")["message"] == "Yes?"
    time_now["t"] = NOW.replace(second=5)
    r = say("Book the room at 3 pm")                                        # the pause ended the first recording
    assert r["ok"] and r["text"] == "Okay Gleb, book the room at 3 pm"
    assert say("Book the room at 4 pm")["id"] == r["id"]                    # only right after "Okay Gleb"


def test_book_by_voice(app_env):
    assert say("Okay Gleb, book the room.")["ok"] is False                   # the time is needed
    r = say("Okay Gleb, book the room at 3 pm")
    assert r["ok"] and r["message"] == f"Booked {ROOM}, 15:00-16:00, 1 person" and r["booking_id"]
    today = TestClient(main.app).get(f"/api/rooms/{ROOM}").json()["bookings_today"]
    assert [(b["start"][11:16], b["seats"]) for b in today] == [("15:00", 1)]
    assert say("Okay Gleb, book the room at 3 pm")["ok"] is False           # same account, same time
    assert say("Okay Gleb, book the room at 9 am")["message"] == "That time is in the past"
    assert say("Hello there")["id"] == 4                                    # no "Okay Gleb": ignored


def test_sound_only_while_booked(app_env):
    assert say("Okay Gleb, play rain")["message"] == "Sounds only play while the room is booked. Book it first"
    assert display.sound(ROOM)["kind"] == "off"
    assert book(user(1), room=ROOM, start="2026-11-27T10:00", seats=1).status_code == 201
    assert say("Okay Gleb, play rain")["ok"] and display.sound(ROOM)["kind"] == "rain"
    assert say("Okay Gleb, stop the sound")["ok"] and display.sound(ROOM)["kind"] == "off"


def test_selfie_and_timer_by_voice(app_env):
    assert say("Okay Gleb, take a selfie")["message"] == "The camera isn't live right now"
    display.camera_frame(ROOM, b"\xff\xd8jpeg")
    r = say("Okay Gleb, take a selfie")
    assert r["ok"] and r["selfie_url"].startswith("http://localhost:8000/api/selfies/") and r["qr_svg"]
    assert say("Okay Gleb, set a timer for 10 minutes")["message"] == "Nobody has booked this room right now"
    book(user(1), room=ROOM, start="2026-11-27T10:00", seats=1)
    assert say("Okay Gleb, set a timer for 3 minutes")["message"] == "A break is 5 to 30 minutes"
    r = say("Okay Gleb, set a timer for 10 minutes")
    assert r["ok"] and r["break_until"] == "2026-11-27T10:15:00" and room(TestClient(main.app), ROOM)["break_until"]
    assert say("Okay Gleb, stop the timer")["ok"] and room(TestClient(main.app), ROOM)["break_until"] is None


def test_display_shows_the_last_command(app_env, time_now):
    assert shown() == {"on": True, "listening": False, "last": None}
    say("Okay Gleb, play rain")
    assert shown()["last"]["text"] == "Okay Gleb, play rain" and shown()["last"]["ok"] is False
    time_now["t"] = NOW.replace(minute=7)
    assert shown()["last"] is None                                          # gone after a minute


def test_audio_chunks_become_one_utterance(monkeypatch):
    key = os.urandom(16)

    def seal(last, pcm):
        nonce = os.urandom(16)
        enc = Cipher(algorithms.AES(key), modes.CTR(nonce)).encryptor()
        return nonce + enc.update(bytes([last]) + pcm) + enc.finalize()

    monkeypatch.setattr(voice.Voice, "work", lambda self: None)            # no Whisper in tests
    listener = voice.Voice(key, lambda room_id, text: None, "small.en")
    tone = (np.sin(np.arange(voice.RATE) / 5) * 8000).astype("<i2").tobytes()   # 1 s
    listener.submit(ROOM, seal(0, tone[:16000]))
    assert listener.todo.empty() and voice.state(ROOM, NOW)["listening"] is True
    listener.submit(ROOM, b"\x00" * 10)                                     # cut off: skipped, no crash
    listener.submit(ROOM, seal(1, tone[16000:]))
    room_id, pcm = listener.todo.get_nowait()
    assert room_id == ROOM and len(pcm) == len(tone)


def test_velxio_gaps_are_cut_out():
    a = np.array([5, -3] + [0] * 20 + [7, 0, 0, 9] + [0] * 8, dtype="<i2")
    assert voice.without_gaps(a).tolist() == [5, -3, 7, 0, 0, 9]   # short zero runs are real audio


def test_speech_is_cut_out_like_on_the_board():
    rng = np.random.default_rng(1)
    hiss = [rng.normal(0, 40, voice.BLOCK).astype("<i2") for _ in range(60)]        # quiet room
    talk = [(np.sin(np.arange(voice.BLOCK) / 3) * 6000).astype("<i2") for _ in range(30)]   # ~1 s of "speech"
    speech = voice.Speech()
    got = [u for b in hiss + talk + hiss for u in [speech.feed(b)] if u is not None]
    assert len(got) == 1                                                             # one utterance, hiss ignored
    assert len(got[0]) == (voice.PRE_BLOCKS - 1 + 30 + voice.HANG_BLOCKS) * voice.BLOCK   # 0.5 s before (with the loud block)
    assert len(voice.resample(got[0], 48000)) == len(got[0]) // 3


def test_spoken_answers_never_trigger_gleb(app_env):
    # the display says every answer out loud and the laptop microphone hears it: no answer contains the wake words
    for text in ("Okay Gleb, book the room", "Okay Gleb, set a timer", "Okay Gleb, open Instagram", "Okay Gleb"):
        assert voice.parse(say(text)["message"], NOW) == []
    assert voice.parse("Okay Gleb, reserve the room at 7 pm", NOW)[0]["action"] == "book"


def test_board_reading_is_the_trigger(app_env):
    c = TestClient(main.app)
    assert shown()["listening"] is False
    assert c.post("/api/readings", json={"room_id": ROOM, "noise_db": 64, "display": True, "speech": True}).status_code == 200
    assert shown()["listening"] is True and voice.board_speech_at[ROOM] > 0


NOW_14 = datetime(2026, 11, 27, 14, 10)


@pytest.mark.parametrize("text, cmd", [
    ("okay gleb reserve this room for five o'clock", {"action": "book", "start": datetime(2026, 11, 27, 17, 0)}),
    ("okay gleb can you book the room right now", {"action": "book", "start": datetime(2026, 11, 27, 14, 0)}),
    ("okay gleb i want two reserve the room tomorrow ten m", {"action": "book", "start": datetime(2026, 11, 28, 10, 0)}),
    ("okay gleb book it in thirty minutes", {"action": "book", "start": datetime(2026, 11, 27, 15, 0)}),
    ("okay gleb get us the room at noon", {"action": "book", "start": datetime(2026, 11, 27, 12, 0)}),
    ("okay gleb grab this room this evening at seven", {"action": "book", "start": datetime(2026, 11, 27, 19, 0)}),
    ("okay gleb book the room at three p m", {"action": "book", "start": datetime(2026, 11, 27, 15, 0)}),
    ("okay gleb reserve the room for one hour at four", {"action": "book", "start": datetime(2026, 11, 27, 16, 0)}),
    ("okay gleb put on ocean sounds", {"action": "sound", "kind": "ocean"}),
    ("okay gleb start the forest", {"action": "sound", "kind": "forest"}),
    ("okay gleb some birds please", {"action": "sound", "kind": "forest"}),
    ("okay gleb turn off the sound", {"action": "sound", "kind": "off"}),
    ("okay gleb mute", {"action": "sound", "kind": "off"}),
    ("okay gleb louder please", {"action": "volume", "step": 20}),
    ("okay gleb turn it down", {"action": "volume", "step": -20}),
    ("okay gleb take a picture", {"action": "selfie"}),
    ("okay gleb snapshot", {"action": "selfie"}),
    ("okay gleb we take pause for ten minutes", {"action": "break", "minutes": 10}),
    ("okay gleb give us a break for half an hour", {"action": "break", "minutes": 30}),
    ("okay gleb we're back", {"action": "break_end"}),
    ("okay gleb the break is over", {"action": "break_end"}),
    ("okay gleb what can you do", {"action": "help"}),
    ("ok hey gleb play some rain", {"action": "sound", "kind": "rain"}),   # Vosk sometimes hears both
    ("i thank we shot book the room louder", None),                       # chat, no "Okay Gleb"
    ("okay softer break with", None),
])
def test_many_ways_to_say_it(text, cmd):
    assert voice.parse(text, NOW_14) == ([cmd] if cmd else [])


def test_volume_and_help(app_env):
    assert say("Okay Gleb, louder")["message"] == "No sound is playing"
    book(user(1), room=ROOM, start="2026-11-27T10:00", seats=1)
    say("Okay Gleb, play rain")
    assert say("Okay Gleb, louder")["message"] == "Louder: volume 70" and display.sound(ROOM)["volume"] == 70
    assert say("Okay Gleb, quieter")["ok"] and display.sound(ROOM) == {"kind": "rain", "volume": 50}
    assert voice.parse(say("Okay Gleb, what can you do")["message"], NOW) == []   # said out loud: no wake words


@pytest.mark.skipif(not voice.VOSK_DIR.exists(), reason="Vosk model not downloaded")
def test_vosk_hears_gleb_and_only_our_words(monkeypatch):
    monkeypatch.setenv("VOICE_ENGINE", "vosk")
    listener = voice.Voice.__new__(voice.Voice)
    listener.load()
    assert listener.vosk is not None and "gleb" in voice.VOCAB
    assert listener.transcribe(np.zeros(voice.RATE, "<i2").tobytes()) == ""                # silence: nothing


def test_second_wake_word_misheard_in_one_breath():
    # live: Vosk heard the second "okay" as "give"; both commands must still run
    assert voice.parse("okay gleb reserve room tomorrow at 10 am give gleb play some rain", NOW_14) == [
        {"action": "book", "start": datetime(2026, 11, 28, 10, 0)}, {"action": "sound", "kind": "rain"}]
    assert [c["action"] for c in voice.parse("okay gleb take picture us give gleb set a break for 10 minutes",
                                             NOW_14)] == ["selfie", "break"]



def test_clear_answers_for_the_shared_voice_account(app_env):
    # live: "book at 21:30" at 21:27, then "play rain" and "book at 9 pm" got confusing answers
    assert say("Okay Gleb, book the room at twenty want thirty")["message"] == f"Booked {ROOM}, 21:30-22:30, 1 person"
    assert say("Okay Gleb, play some rain")["message"] == f"{ROOM} is booked from 21:30: sounds can play from then"
    assert say("Okay Gleb, reserve the room at 9 pm")["message"] == f"{ROOM} is already booked from 21:30 to 22:30"
    book(user(1), room=ROOM, start="2026-11-27T10:00", seats=1)
    r = say("Okay Gleb, play some rain louder")
    assert r["ok"] and display.sound(ROOM) == {"kind": "rain", "volume": 70}


def test_vosk_turn_of_the_sound_means_off():
    assert voice.parse("okay gleb turn of the sound", NOW_14) == [{"action": "sound", "kind": "off"}]


def test_constant_chatter_becomes_background():
    # a room where people talk all the time: the chatter must not keep the recorder running for ever
    rng = np.random.default_rng(2)
    speech = voice.Speech()
    quiet = [rng.normal(0, 40, voice.BLOCK).astype("<i2") for _ in range(60)]
    chatter = [rng.normal(0, 600, voice.BLOCK).astype("<i2") for _ in range(1500)]   # ~48 s of steady talk
    cuts = [u for b in quiet + chatter for u in [speech.feed(b)] if u is not None]
    assert len(cuts) <= 3                         # it starts once, then the chatter is the background
    voice_close = [(np.sin(np.arange(voice.BLOCK) / 3) * 9000).astype("<i2") for _ in range(60)]
    got = [u for b in voice_close + chatter[:60] for u in [speech.feed(b)] if u is not None]
    assert len(got) == 1                          # a close voice still stands out and ends after it


def test_whisper_hearing_booked_still_books():
    for text in ("booked the room at 4 pm", "reserved this room for 4 pm"):
        assert voice.command(voice.words_of(text), datetime(2026, 11, 27, 10, 0))["action"] == "book"


def test_gleb_switched_off_on_the_display_ignores_okay_gleb(app_env):
    c = TestClient(main.app)
    url = f"/api/display/{ROOM}/voice"
    assert c.post(url, json={"on": False}).status_code == 403                       # only the display may switch
    r = c.post(url, json={"on": False}, headers={"X-Display-Token": display.TOKEN})
    assert r.status_code == 200 and r.json()["on"] is False
    assert say("Okay Gleb, play rain") is None and shown()["last"] is None           # ignored
    voice.board_speech(ROOM)
    assert shown()["listening"] is False                                             # no "Listening..." while off
    say("Okay Gleb")                                                                 # a lone wake word: ignored too
    c.post(url, json={"on": True}, headers={"X-Display-Token": display.TOKEN})
    assert say("Okay Gleb, play rain")["text"] == "Okay Gleb, play rain"             # back on: answers again
    assert shown()["on"] is True


def test_voice_booking_goes_to_whoever_has_the_room_now(app_env):
    s1 = user(1)
    assert book(s1, room=ROOM, start="2026-11-27T10:00", hours=1, mode="partial", seats=1).status_code == 201
    r = say("Okay Gleb, book the room at 3 pm")
    assert r["ok"] and r["message"] == f"Booked {ROOM}, 15:00-16:00, for Student 1"
    mine = s1.get("/api/bookings/mine").json()
    voice_booking = next(b for b in mine if b["id"] == r["booking_id"])          # in Student 1's My bookings
    assert voice_booking["start"][11:16] == "15:00"
    assert s1.delete(f"/api/bookings/{r['booking_id']}").status_code in (200, 204)   # and Student 1 can cancel it
    assert all(b["id"] != r["booking_id"] or b["status"] == "cancelled" for b in s1.get("/api/bookings/mine").json())


def test_gpu_without_cuda_libraries_falls_back_to_the_cpu(monkeypatch):
    """An NVIDIA card without the CUDA libraries loads Whisper fine and fails on the first run: catch that at start."""
    import ctranslate2
    import faster_whisper

    class Whisper:
        def __init__(self, name, device, compute_type):
            self.device = device

        def transcribe(self, audio, **options):
            def segments():
                if options.get("vad_filter"):   # the VAD finds no speech in noise: the model never runs
                    return
                if self.device == "cuda":
                    raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
                yield from ()
            return segments(), None

    monkeypatch.setattr(faster_whisper, "WhisperModel", Whisper)
    monkeypatch.setattr(ctranslate2, "get_cuda_device_count", lambda: 1)
    listener = voice.Voice.__new__(voice.Voice)
    listener.model_name = "small.en"
    listener.load_whisper()
    assert listener.device == "CPU" and listener.model.device == "cpu"
