"""Campus room booking API. Run: uvicorn app.main:app --reload"""

import base64
import binascii
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from app import (assistant, auth, booking, campus_sim, clock, db, display, hosts, mqtt_feed, room_info, room_light,
                 vision, voice)
from app.booking import ApiError

WEB_DIR = db.ROOT / "web"
SESSION_DAYS = 7


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init()
    mqtt_client = None
    if os.environ.get("MQTT_FEED", "1") != "0":
        detector = vision.start(vision_reading)
        listener = voice.start(vision.frame_key(), voice_command)
        mqtt_client = mqtt_feed.start(mqtt_reading, detector.submit if detector else None,
                                      listener.submit if listener else None, hosts.heard)
        hosts.start(mqtt_client.publish)

        def door_light(topic: str, word: str) -> None:
            if hosts.leader():   # only the backend that serves the board (app/hosts.py)
                mqtt_client.publish(topic, word, retain=True)
        room_light.start(door_light)
    display.start(int(os.environ.get("PORT", "8000")))
    yield
    if mqtt_client:
        mqtt_client.loop_stop()
        mqtt_client.disconnect()


app = FastAPI(title="Campus room booking", lifespan=lifespan)


@app.exception_handler(ApiError)
async def api_error(_request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse({"error": exc.message}, status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    first = exc.errors()[0]
    field = ".".join(str(p) for p in first["loc"] if p not in ("body", "query", "path"))
    return JSONResponse({"error": f"{field}: {first['msg']}" if field else first["msg"]}, status_code=400)


def get_conn():
    """One write-locked transaction per request, committed before the response is sent.

    BEGIN IMMEDIATE serialises writers, so two people can't book the last seat at the same moment; db.WRITE_LOCK
    queues them in this process, so many devices at once wait their turn instead of timing out.
    """
    conn = db.connect()
    db.WRITE_LOCK.acquire()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            booking.release_ghosts(conn, clock.now())
            campus_sim.tick(conn, clock.now())
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        db.WRITE_LOCK.release()
        conn.close()


Conn = Annotated[sqlite3.Connection, Depends(get_conn, scope="function")]


def session_user(conn: sqlite3.Connection, request: Request) -> dict | None:
    token = request.cookies.get(auth.COOKIE)
    if not token:
        return None
    cutoff = (clock.now() - timedelta(days=SESSION_DAYS)).isoformat()
    row = conn.execute("SELECT u.id, u.email, u.name FROM sessions s JOIN users u ON u.id = s.user_id "
                       "WHERE s.token = ? AND s.created_at >= ?", (token, cutoff)).fetchone()
    return dict(row) if row else None


def current_user(request: Request, conn: Conn) -> dict:
    user = session_user(conn, request)
    if user is None:
        raise ApiError(401, "Not logged in")
    return user


User = Annotated[dict, Depends(current_user)]


def start_session(conn: sqlite3.Connection, response: Response, user: dict) -> dict:
    token = auth.new_token()
    conn.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
                 (token, user["id"], clock.now().isoformat()))
    response.set_cookie(auth.COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax")
    return {"email": user["email"], "name": user["name"]}


# --- accounts ---

class Credentials(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=128)


class Registration(Credentials):
    name: str | None = Field(None, max_length=60)


@app.post("/api/register", status_code=201)
def register(body: Registration, response: Response, conn: Conn):
    email = body.email.strip().lower()
    if not auth.valid_email(email):
        raise ApiError(400, f"Use your student email ({auth.EMAIL_DOMAIN})")
    if len(body.password) < auth.MIN_PASSWORD:
        raise ApiError(400, f"Password needs at least {auth.MIN_PASSWORD} characters")
    if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        raise ApiError(409, "An account with this email already exists")
    name = (body.name or "").strip() or email.split("@")[0]
    cur = conn.execute("INSERT INTO users (email, name, pw_hash) VALUES (?, ?, ?)",
                       (email, name, auth.hash_password(body.password)))
    return start_session(conn, response, {"id": cur.lastrowid, "email": email, "name": name})


@app.post("/api/login")
def login(body: Credentials, response: Response, conn: Conn):
    row = conn.execute("SELECT * FROM users WHERE email = ?", (body.email.strip().lower(),)).fetchone()
    if not row or not auth.check_password(body.password, row["pw_hash"]):
        raise ApiError(401, "Wrong email or password")
    return start_session(conn, response, dict(row))


@app.post("/api/logout")
def logout(request: Request, response: Response, conn: Conn):
    conn.execute("DELETE FROM sessions WHERE token = ?", (request.cookies.get(auth.COOKIE),))
    response.delete_cookie(auth.COOKIE)
    return {"ok": True}


@app.get("/api/me")
def me(user: User):
    return {"email": user["email"], "name": user["name"]}


# --- rooms ---

@app.get("/api/rooms")
def rooms(request: Request, conn: Conn, q: str | None = Query(None, max_length=50)):
    now = clock.now()
    found = booking.search(conn, q) if q and q.strip() else booking.listed_rooms(conn)
    user = session_user(conn, request)
    favorites = booking.favorite_ids(conn, user and user["id"])
    return [{**booking.room_state(conn, r, now), "favorite": r["id"] in favorites} for r in found]


@app.get("/api/search")
def search(conn: Conn, q: str = Query("", max_length=50), limit: int = Query(8, ge=1, le=50)):
    now = clock.now()
    return [{key: state[key] for key in ("id", "label", "name", "floor", "status", "seats_free")}
            for state in (booking.room_state(conn, r, now) for r in booking.search(conn, q)[:limit])]


@app.get("/api/rooms/{room_id}")
def room_detail(room_id: str, request: Request, conn: Conn):
    now = clock.now()
    room = booking.get_room(conn, room_id)
    user = session_user(conn, request)
    today = conn.execute("SELECT * FROM bookings WHERE room_id = ? AND status = 'active' AND substr(start, 1, 10) = ? "
                         "ORDER BY start", (room_id, now.date().isoformat())).fetchall()
    return {**booking.room_state(conn, room, now),
            "bookings_today": [booking.booking_out(conn, b, now, user and user["id"]) for b in today],
            "my_rating": booking.my_rating(conn, user["id"], room_id) if user else None,
            "favorite": room_id in booking.favorite_ids(conn, user and user["id"]),
            "likes": booking.likes(conn, room_id),
            "furniture": assistant.furniture_list(room_id),
            "about": room_info.about(conn, room_id),
            "backup_count": backup_count(room_id),
            "can_rate": bool(user) and booking.can_rate(conn, user["id"], room_id, now),
            "light": room_light.light(conn, room_id, now) if room_id == booking.BOARD_ROOM else None}


@app.get("/api/rooms/{room_id}/availability")
def room_availability(room_id: str, conn: Conn, day: date | None = Query(None, alias="date")):
    now = clock.now()
    room = booking.get_room(conn, room_id)
    day = day or now.date()
    return {"room_id": room_id, "date": day.isoformat(), "open": f"{booking.OPEN:%H:%M}",
            "close": "24:00", "slots": booking.availability(conn, room, day, now)}


@app.get("/api/calendar")
def calendar(conn: Conn, day: date | None = Query(None, alias="date")):
    now = clock.now()
    return booking.calendar(conn, day or now.date(), now)


class RatingRequest(BaseModel):
    stars: int = Field(ge=1, le=5)


@app.post("/api/rooms/{room_id}/rating")
def rate_room(room_id: str, body: RatingRequest, user: User, conn: Conn):
    return booking.rate_room(conn, user["id"], room_id, body.stars, clock.now())


# --- favorite rooms (per account) ---

@app.get("/api/favorites")
def my_favorites(user: User, conn: Conn):
    """The rooms this account liked, newest like first, with their live state."""
    now = clock.now()
    rows = conn.execute("SELECT r.*, f.created_at AS liked_at FROM favorites f JOIN rooms r ON r.id = f.room_id "
                        "WHERE f.user_id = ? AND r.listed = 1 ORDER BY f.created_at DESC, r.id",
                        (user["id"],)).fetchall()
    return [{**booking.room_state(conn, r, now), "favorite": True, "liked_at": r["liked_at"]} for r in rows]


@app.put("/api/favorites/{room_id}")
def add_favorite(room_id: str, user: User, conn: Conn):
    return booking.set_favorite(conn, user["id"], room_id, True, clock.now())


@app.delete("/api/favorites/{room_id}")
def remove_favorite(room_id: str, user: User, conn: Conn):
    return booking.set_favorite(conn, user["id"], room_id, False, clock.now())


# --- bookings ---

Mode = Literal["full", "partial"]
Purpose = Literal[tuple(booking.PURPOSE_CLASS)]


class BookingRequest(BaseModel):
    room_id: str = Field(max_length=20)
    start: datetime
    hours: float = Field(ge=0.5, le=booking.MAX_HOURS_PER_DAY, multiple_of=0.5, allow_inf_nan=False)
    mode: Mode
    seats: int = Field(ge=1, le=1000)
    purpose: Purpose
    custom_purpose: str | None = Field(None, max_length=80)


@app.post("/api/bookings", status_code=201)
def create_booking(body: BookingRequest, user: User, conn: Conn):
    now = clock.now()
    req = {**body.model_dump(), "start": clock.to_local(body.start)}
    try:
        return booking.create_booking(conn, user["id"], req, now)
    except ApiError as exc:
        if exc.status != 409:
            raise
        alternatives = booking.suggest(conn, req["start"], body.hours, body.mode, body.seats, body.purpose,
                                       now, exclude=body.room_id)
        return JSONResponse({"error": exc.message, "suggestions": [r["id"] for r in alternatives[:3]]},
                            status_code=409)


@app.get("/api/bookings/mine")
def my_bookings(user: User, conn: Conn):
    now = clock.now()
    rows = conn.execute("SELECT * FROM bookings WHERE user_id = ? ORDER BY start DESC, id DESC",
                        (user["id"],)).fetchall()
    return [booking.booking_out(conn, b, now, user["id"]) for b in rows]


@app.delete("/api/bookings/{booking_id}")
def cancel_booking(booking_id: int, user: User, conn: Conn):
    row = conn.execute("SELECT * FROM bookings WHERE id = ? AND user_id = ? AND status = 'active'",
                       (booking_id, user["id"])).fetchone()
    if row is None:
        raise ApiError(404, "No active booking with that id")
    if booking.parse(row["end"]) <= clock.now():
        raise ApiError(400, "This booking is already over")
    conn.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (booking_id,))
    return {"ok": True}


@app.get("/api/assistant")
def ask_assistant(conn: Conn, q: str = Query(min_length=1, max_length=300)):
    """A booking request in plain English or German -> what was understood and the best rooms for it."""
    return assistant.answer(conn, q, clock.now())


@app.get("/api/suggest")
def suggest(conn: Conn, mode: Mode, hours: float = Query(ge=0.5, le=booking.MAX_HOURS_PER_DAY, allow_inf_nan=False),
            seats: int = Query(ge=1, le=1000), purpose: Purpose = "group_study", start: datetime | None = None):
    now = clock.now()
    start = clock.to_local(start) if start else booking.slot_start(now)
    booking.validate_times(start, hours, now)
    return booking.suggest(conn, start, hours, mode, seats, purpose, now)


# --- room display: the board room's pretend touch screen and speaker (app/display.py) ---

DisplayToken = Annotated[str | None, Header(alias="X-Display-Token")]


def display_room(conn: sqlite3.Connection, room_id: str, token: str | None) -> sqlite3.Row:
    """Only the display window (its URL carries the token) may act for the room."""
    if not secrets.compare_digest(token or "", display.TOKEN):
        raise ApiError(403, "Bad display token")
    return booking.get_room(conn, room_id)


def open_emergency(conn: sqlite3.Connection, room_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM emergencies WHERE room_id = ? AND resolved_at IS NULL ORDER BY id DESC",
                        (room_id,)).fetchone()


def emergency_out(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "room_id": row["room_id"], "created_at": row["created_at"],
            "resolved_at": row["resolved_at"]}


def booking_link(request: Request, room_id: str) -> str:
    return f"{display.public_url(str(request.base_url))}/?room={room_id}"


@app.get("/api/display/{room_id}")
def display_state(room_id: str, request: Request, conn: Conn):
    """Everything the display shows; it polls this every second or two."""
    now = clock.now()
    state = booking.room_state(conn, booking.get_room(conn, room_id), now)
    emergency = open_emergency(conn, room_id)
    return {"room_id": room_id, "label": state["label"], "name": state["name"], "status": state["status"],
            "people": state["people"], "noise_db": state["noise_db"], "board_online": display.online(room_id),
            "bookings_now": state["bookings_now"], "break_until": state["break_until"],
            "sound": display.sound(room_id), "sounds": list(display.SOUNDS),
            "emergency": emergency_out(emergency) if emergency else None,
            "booking_url": booking_link(request, room_id), "voice": voice.state(room_id, now),
            "light": room_light.light(conn, room_id, now)}


@app.get("/api/display/{room_id}/qr")
def display_booking_qr(room_id: str, request: Request, conn: Conn):
    """QR code (SVG) that opens this room's booking page on a phone."""
    booking.get_room(conn, room_id)
    return Response(display.qr_svg(booking_link(request, room_id)), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-cache"})


class SoundRequest(BaseModel):
    kind: Literal[display.SOUNDS]
    volume: int = Field(50, ge=0, le=100)


@app.post("/api/display/{room_id}/sound")
def display_sound(room_id: str, body: SoundRequest, conn: Conn, token: DisplayToken = None):
    display_room(conn, room_id, token)
    return display.set_sound(room_id, body.kind, body.volume)


class BreakRequest(BaseModel):
    minutes: int = Field(ge=5, le=30)


@app.post("/api/display/{room_id}/break")
def display_break(room_id: str, body: BreakRequest, conn: Conn, token: DisplayToken = None):
    """Everyone in the room steps out for a few minutes: the booking isn't released as a ghost meanwhile."""
    display_room(conn, room_id, token)
    return {"room_id": room_id, "break_until": booking.start_break(conn, room_id, body.minutes, clock.now())}


@app.delete("/api/display/{room_id}/break")
def display_break_end(room_id: str, conn: Conn, token: DisplayToken = None):
    display_room(conn, room_id, token)
    booking.end_break(conn, room_id, clock.now())
    return {"room_id": room_id, "break_until": None}


@app.get("/api/display/{room_id}/camera")
def display_camera(room_id: str, conn: Conn, token: DisplayToken = None):
    """The board camera's newest frame for the display's selfie preview (the same camera counts people)."""
    display_room(conn, room_id, token)
    jpeg = display.live_frame(room_id)
    if jpeg is None:
        raise ApiError(409, "The camera isn't live right now")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


class SelfieRequest(BaseModel):
    image: str | None = Field(None, max_length=3_000_000)   # base64 JPEG from the display's webcam


@app.post("/api/display/{room_id}/selfie")
def display_selfie(room_id: str, request: Request, conn: Conn, body: SelfieRequest | None = None,
                   token: DisplayToken = None):
    """A selfie with a QR code to download it, gone after 10 minutes: the photo the display took with its webcam,
    or else the board camera's newest frame."""
    display_room(conn, room_id, token)
    photo = None
    if body and body.image:
        try:
            photo = base64.b64decode(body.image, validate=True)
        except binascii.Error:
            raise ApiError(400, "The photo isn't valid base64")
        if not photo.startswith(b"\xff\xd8"):
            raise ApiError(400, "The photo must be a JPEG")
    taken = display.take_selfie(room_id, clock.now(), photo)
    if taken is None:
        raise ApiError(409, "The camera isn't live right now")
    url = f"{display.public_url(str(request.base_url))}/api/selfies/{taken[0]}"
    return {"url": url, "qr_svg": display.qr_svg(url), "expires_at": taken[1].isoformat(timespec="seconds")}


@app.get("/api/selfies/{token}")
def get_selfie(token: str):
    jpeg = display.selfie(token, clock.now())
    if jpeg is None:
        raise ApiError(404, "This selfie has expired")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


class EmergencyRequest(BaseModel):
    confirm: Literal[True]   # the display asked "Are you sure?" first


@app.post("/api/display/{room_id}/emergency")
def display_emergency(room_id: str, body: EmergencyRequest, conn: Conn, token: DisplayToken = None):
    """SOS button (after "Are you sure?"). Simulated police call: recorded and logged, nobody is really called."""
    display_room(conn, room_id, token)
    row = open_emergency(conn, room_id)
    if row is None:
        cur = conn.execute("INSERT INTO emergencies (room_id, created_at) VALUES (?, ?)",
                           (room_id, clock.now().isoformat(timespec="seconds")))
        row = conn.execute("SELECT * FROM emergencies WHERE id = ?", (cur.lastrowid,)).fetchone()
        display.log.warning("EMERGENCY in %s: police (133) called (simulated)", room_id)
    return emergency_out(row)


@app.delete("/api/display/{room_id}/emergency")
def display_emergency_end(room_id: str, conn: Conn, token: DisplayToken = None):
    """"End emergency" on the display: closes the open SOS."""
    display_room(conn, room_id, token)
    conn.execute("UPDATE emergencies SET resolved_at = ? WHERE room_id = ? AND resolved_at IS NULL",
                 (clock.now().isoformat(timespec="seconds"), room_id))
    display.log.warning("EMERGENCY in %s ended on the display", room_id)
    return {"room_id": room_id, "emergency": None}


# --- sensors ---

class Reading(BaseModel):
    """From the board (over MQTT, app/mqtt_feed.py) or a simulator. Extra fields (person_score, ...) are ignored."""
    room_id: str = Field(max_length=20)
    noise_db: float | None = Field(None, ge=0, le=150, allow_inf_nan=False)
    people: int | None = Field(None, ge=0, le=1000)
    presence: bool | None = None
    left_items: int | None = Field(None, ge=0, le=100)   # items left behind, counted on the board
    temp_c: float | None = Field(None, ge=-40, le=125, allow_inf_nan=False)   # the board's room thermometer (NTC)
    display: bool | None = None   # the board "has" the room display and speaker (app/display.py)
    backup: bool | None = None    # the board counted by itself (emergency backup: the backend's camera count stopped)
    speech: bool | None = None    # the board's microphone hears someone talking (voice trigger, app/voice.py)


VISION_FRESH = timedelta(seconds=5)
vision_at: dict[str, datetime] = {}   # when the camera detector (app/vision.py) last counted each room
BACKUP_FRESH = timedelta(seconds=10)
backup_at: dict[str, datetime] = {}   # when the board's own backup count was last used for each room


def backup_count(room_id: str) -> bool:
    """The room's people count comes from the board's emergency backup right now (shown on the website)."""
    seen = backup_at.get(room_id)
    return seen is not None and clock.now() - seen < BACKUP_FRESH


def save_reading(conn: sqlite3.Connection, body: Reading) -> None:
    if body.display:
        display.heard(body.room_id)
        if body.speech:
            voice.board_speech(body.room_id)
        if body.noise_db is not None:   # without the room display's own soundscape
            body = body.model_copy(update={"noise_db": display.room_noise(body.room_id, body.noise_db)})
    people = body.people if body.people is not None else (None if body.presence is None else int(body.presence))
    left_items = body.left_items
    seen = vision_at.get(body.room_id)
    if seen and clock.now() - seen < VISION_FRESH:   # the camera detector counts this room: only noise and temperature
        people = left_items = None
        if body.noise_db is None and body.temp_c is None:
            return
    elif body.backup and people is not None:
        backup_at[body.room_id] = clock.now()
    booking.record_reading(conn, body.room_id, body.noise_db, people, clock.now(), left_items,
                           counted=body.people is not None, temp_c=body.temp_c)


@app.post("/api/readings")
def post_reading(body: Reading, conn: Conn, x_token: str | None = Header(None)):
    expected = os.environ.get("READINGS_TOKEN")
    if expected and x_token != expected:
        raise ApiError(403, "Bad sensor token")
    save_reading(conn, body)
    return {"ok": True}


def in_transaction(work) -> bool:
    """Runs work(conn) in its own write transaction (for the MQTT and vision threads). False if it was rejected."""
    conn = db.connect()
    db.WRITE_LOCK.acquire()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            work(conn)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return True
    except ApiError:
        return False
    finally:
        db.WRITE_LOCK.release()
        conn.close()


def mqtt_reading(payload: dict) -> bool:
    """A reading that arrived over MQTT (app/mqtt_feed.py): same validation and storage as POST /api/readings.
    Returns False when it was rejected (bad fields, unknown room)."""
    try:
        body = Reading(**payload)
    except ValidationError:
        return False
    return in_transaction(lambda conn: save_reading(conn, body))


def voice_command(room_id: str, text: str) -> None:
    """A sentence the board's microphone heard (app/voice.py): runs it when it starts with "Okay Gleb"."""
    base = display.public_url(f"http://localhost:{os.environ.get('PORT', '8000')}")
    in_transaction(lambda conn: voice.handle(conn, room_id, text, clock.now(), base))


def vision_reading(room_id: str, people: int, left_items: int) -> bool:
    """A head count and left items from the camera detector (app/vision.py); it overrules the board's own count.
    The board hears about every count; when they stop, it counts by itself (backup, see app/mqtt_feed.py)."""
    now = clock.now()
    vision_at[room_id] = now
    backup_at.pop(room_id, None)
    mqtt_feed.publish_count(room_id, people)
    return in_transaction(lambda conn: booking.record_reading(conn, room_id, None, people, now, left_items))


class NoCacheStatic(StaticFiles):
    """Browsers revalidate every file, so nobody runs stale JS after a pull (unchanged files still get a 304)."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


if WEB_DIR.is_dir():
    app.mount("/", NoCacheStatic(directory=WEB_DIR, html=True), name="web")
