import base64
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import display, main
from tests.test_api import NOW, app_env, book, reading, room, sensor_until, time_now, user  # noqa: F401

ROOM = "V.1.03"
TOKEN = {"X-Display-Token": display.TOKEN}


@pytest.fixture(autouse=True)
def clean_display():
    for state in (display.sounds, display.selfies, display.frames, display.board_seen, display.noise_before):
        state.clear()


def act(path, method="post", token=TOKEN, **body):
    return getattr(TestClient(main.app), method)(f"/api/display/{ROOM}/{path}", headers=token,
                                                 **({"json": body} if body else {}))


def test_display_state_and_booking_qr(app_env, monkeypatch):
    c = TestClient(main.app)
    state = c.get(f"/api/display/{ROOM}").json()
    assert state["booking_url"] == f"http://testserver/?room={ROOM}" and state["board_online"] is False
    assert state["sound"] == {"kind": "off", "volume": 50} and "rain" in state["sounds"] and state["emergency"] is None
    monkeypatch.setenv("PUBLIC_URL", "https://demo.trycloudflare.com/")
    assert c.get(f"/api/display/{ROOM}").json()["booking_url"] == f"https://demo.trycloudflare.com/?room={ROOM}"
    qr = c.get(f"/api/display/{ROOM}/qr")
    assert qr.headers["content-type"].startswith("image/svg+xml") and qr.text.startswith("<svg")
    assert 'xmlns="http://www.w3.org/2000/svg"' in qr.text                 # loads as an <img> too
    assert c.get("/api/display/X.9.99").status_code == 404


def test_actions_need_the_display_token(app_env):
    for path, body in [("sound", {"kind": "rain"}), ("break", {"minutes": 10}), ("selfie", {}),
                       ("emergency", {"confirm": True})]:
        assert act(path, token={}, **body).status_code == 403
        assert act(path, token={"X-Display-Token": "guess"}, **body).status_code == 403
    assert act("break", method="delete", token={}).status_code == 403
    assert act("emergency", method="delete", token={}).status_code == 403


def test_soundscape(app_env):
    assert act("sound", kind="rain", volume=30).json() == {"kind": "rain", "volume": 30}
    assert TestClient(main.app).get(f"/api/display/{ROOM}").json()["sound"]["kind"] == "rain"
    assert act("sound", kind="disco").status_code == 400
    assert act("sound", kind="ocean", volume=101).status_code == 400
    act("sound", kind="off")
    assert TestClient(main.app).get(f"/api/display/{ROOM}").json()["sound"]["kind"] == "off"


def test_own_soundscape_is_not_room_noise(app_env):
    c = TestClient(main.app)

    def board(db):
        assert c.post("/api/readings", json={"room_id": ROOM, "noise_db": db, "display": True}).status_code == 200
        return room(c, ROOM)["noise_db"]

    assert board(36) == 36
    act("sound", kind="rain", volume=80)
    assert board(72) == 36 and room(c, ROOM)["noise_class"] == "quiet"   # the mic hears the rain: ignored
    act("sound", kind="off")
    assert board(52) == 52                                             # real noise counts again
    reading(c, ROOM, noise_db=70)                                      # a reading without the display: unchanged
    assert room(c, ROOM)["noise_db"] == 70


def test_break_keeps_the_booking_while_the_room_is_empty(app_env, time_now):
    assert act("break", minutes=10).status_code == 409                  # nobody booked right now
    a = user(1)
    book(a, room=ROOM, start="2026-11-27T10:00", hours=2)
    assert act("break", minutes=3).status_code == 400 and act("break", minutes=31).status_code == 400
    assert act("break", minutes=20).json()["break_until"] == "2026-11-27T10:25:00"
    assert room(a, ROOM)["break_until"] == "2026-11-27T10:25:00"
    assert a.get("/api/bookings/mine").json()[0]["break_until"] == "2026-11-27T10:25:00"
    # empty for 20 minutes: without the break this booking would be released at 10:15
    sensor_until(a, time_now, ROOM, 0, datetime(2026, 11, 27, 10, 25))
    state = room(a, ROOM)
    assert state["status"] != "ghost" and len(state["bookings_today"]) == 1
    sensor_until(a, time_now, ROOM, 0, datetime(2026, 11, 27, 10, 26))
    assert room(a, ROOM)["break_until"] is None and room(a, ROOM)["status"] == "ghost"   # the timer starts again
    sensor_until(a, time_now, ROOM, 0, datetime(2026, 11, 27, 10, 35))
    assert a.get("/api/bookings/mine").json()[0]["status"] == "released"


def test_break_can_end_early(app_env, time_now):
    a = user(1)
    book(a, room=ROOM, start="2026-11-27T10:00", hours=2)
    act("break", minutes=30)
    time_now["t"] += timedelta(minutes=5)
    assert act("break", method="delete").json()["break_until"] is None
    assert room(a, ROOM)["break_until"] is None


def test_selfie_from_the_board_camera(app_env, time_now):
    assert act("selfie").status_code == 409                             # camera not live
    display.camera_frame(ROOM, b"\xff\xd8jpeg")
    r = act("selfie").json()
    assert r["url"].startswith("http://testserver/api/selfies/") and r["qr_svg"].startswith("<svg")
    assert r["expires_at"] == "2026-11-27T10:15:00"
    c = TestClient(main.app)
    path = r["url"].removeprefix("http://testserver")
    got = c.get(path)
    assert got.content == b"\xff\xd8jpeg" and got.headers["content-type"] == "image/jpeg"
    time_now["t"] += timedelta(minutes=10)
    assert c.get(path).status_code == 404                               # gone after 10 minutes
    assert c.get("/api/selfies/nope").status_code == 404


def test_selfie_from_the_display_webcam(app_env):
    photo = b"\xff\xd8webcam"
    r = act("selfie", image=base64.b64encode(photo).decode()).json()   # works without a live board camera
    got = TestClient(main.app).get(r["url"].removeprefix("http://testserver"))
    assert got.content == photo
    assert act("selfie", image="not base64!").status_code == 400
    assert act("selfie", image=base64.b64encode(b"GIF89a").decode()).status_code == 400


def test_emergency_calls_police(app_env):
    assert act("emergency").status_code == 400                          # "Are you sure?" not confirmed
    assert act("emergency", confirm=False).status_code == 400
    first = act("emergency", confirm=True).json()
    assert first["room_id"] == ROOM and first["resolved_at"] is None
    assert act("emergency", confirm=True).json()["id"] == first["id"]  # pressing again: same alarm
    c = TestClient(main.app)
    assert c.get(f"/api/display/{ROOM}").json()["emergency"]["id"] == first["id"]
    assert "emergency" not in room(c, ROOM)                              # display only, not the website
    assert act("emergency", method="delete").json() == {"room_id": ROOM, "emergency": None}
    assert c.get(f"/api/display/{ROOM}").json()["emergency"] is None
    assert act("emergency", confirm=True).json()["id"] != first["id"]  # a new SOS is a new alarm


def test_board_with_display_is_online(app_env):
    c = TestClient(main.app)
    reading(c, ROOM, noise_db=40)
    assert c.get(f"/api/display/{ROOM}").json()["board_online"] is False
    assert c.post("/api/readings", json={"room_id": ROOM, "noise_db": 40, "display": True}).status_code == 200
    assert c.get(f"/api/display/{ROOM}").json()["board_online"] is True


def test_display_link_for_other_devices(tmp_path, monkeypatch):
    monkeypatch.delenv("DISPLAY_TOKEN", raising=False)
    monkeypatch.setattr(display, "TOKEN_FILE", tmp_path / "display_token.txt")
    first = display.load_token()
    assert len(first) > 15 and display.load_token() == first                 # kept: a copied link keeps working
    monkeypatch.setenv("DISPLAY_TOKEN", "dev-display")
    assert display.load_token() == "dev-display"
    launcher = display.Launcher.__new__(display.Launcher)
    launcher.port = 8000
    monkeypatch.setattr(display, "TUNNEL_FILE", tmp_path / "tunnel_url.txt")
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    assert launcher.url("Z.1.04").startswith("http://localhost:8000/display.html?room=Z.1.04&token=")
    display.TUNNEL_FILE.write_text("https://demo.trycloudflare.com")
    assert launcher.url("Z.1.04").startswith("https://demo.trycloudflare.com/display.html?room=Z.1.04&token=")


def test_window_reopens_when_the_board_restarts(monkeypatch):
    clock_now = {"t": 1000.0}
    monkeypatch.setattr(display.time, "monotonic", lambda: clock_now["t"])
    for state in (display.board_seen, display.board_started):
        state.clear()
    launcher = display.Launcher.__new__(display.Launcher)
    launcher.browser, launcher.windows, launcher.opened = "chrome", {}, {}

    class Window:
        closed = False

        def poll(self):
            return 0 if self.closed else None

    display.heard("Z.1.04")
    assert launcher.wanted("Z.1.04")                                       # board started: open
    launcher.windows["Z.1.04"], launcher.opened["Z.1.04"] = Window(), clock_now["t"]
    clock_now["t"] += 1
    display.heard("Z.1.04")
    assert not launcher.wanted("Z.1.04")                                   # it runs
    launcher.windows["Z.1.04"].closed = True
    clock_now["t"] += 1
    display.heard("Z.1.04")
    assert not launcher.wanted("Z.1.04")                                   # closed by hand: stays closed
    clock_now["t"] += display.RESTART_GAP + 1                              # board restarted (window still listed)
    display.heard("Z.1.04")
    assert launcher.wanted("Z.1.04")                                       # opens again


def test_selfie_preview_from_the_board_camera(app_env):
    # in Velxio the laptop webcam is the board's camera, so the display shows (and photographs) the board's frames
    assert act("camera", method="get", token={}).status_code == 403
    assert act("camera", method="get").status_code == 409                 # camera not live
    display.camera_frame(ROOM, b"\xff\xd8frame")
    got = act("camera", method="get")
    assert got.status_code == 200 and got.content == b"\xff\xd8frame" and got.headers["content-type"] == "image/jpeg"
    assert got.headers["cache-control"] == "no-store"


def test_display_window_only_for_the_board_room(monkeypatch):
    for state in (display.board_seen, display.board_started):
        state.clear()
    launcher = display.Launcher.__new__(display.Launcher)
    launcher.browser, launcher.windows, launcher.opened = "chrome", {}, {}
    display.heard("V.1.03")                      # a reading with "display": true for another room
    assert not launcher.wanted("V.1.03")
    display.heard("Z.1.04")
    assert launcher.wanted("Z.1.04")
    for state in (display.board_seen, display.board_started):
        state.clear()


def test_display_browser_found_on_macos_and_linux(tmp_path, monkeypatch):
    for name in ("DISPLAY_BROWSER", "ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(display.shutil, "which", lambda name: "/usr/bin/google-chrome" if name == "google-chrome" else None)
    assert display.find_browser() == "/usr/bin/google-chrome"
    chrome = tmp_path / "Google Chrome"
    chrome.touch()
    monkeypatch.setattr(display.shutil, "which", lambda name: None)
    monkeypatch.setattr(display, "MAC_BROWSERS", (tmp_path / "Microsoft Edge", chrome))
    assert display.find_browser() == str(chrome)


def test_demo_pauses_the_server_count(app_env):
    from app import vision
    c = TestClient(main.app)
    url = f"/api/display/{ROOM}/server-count"
    assert c.post(url, json={"on": False}).status_code == 403                    # only the display
    assert c.post(url, json={"on": False}, headers=TOKEN).json() == {"on": False}
    assert ROOM in vision.paused
    assert c.post(url, json={"on": True}, headers=TOKEN).json() == {"on": True}
    assert ROOM not in vision.paused
