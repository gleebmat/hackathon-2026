"""One backend per board. Every running backend says "I'm here" over MQTT every few seconds; the one started first
serves the board: it opens the room display window and sends the door light. Another backend on the same broker (a
teammate's laptop running the same code) still serves its own website but leaves the board alone, so the display
doesn't pop up on every laptop and the door light doesn't get two different answers.

The board's own laptop: start its backend with BOARD_HOST=1, or put an empty file named `board_host` in the repo
folder (kept out of git). That backend serves the board even if another one started earlier: it announces itself as
started at time 0, so every other backend (also one with older code, which only compares start times) leaves the board
to it. BOARD_HOST=0 switches the file off.

Topic: aau-hack26/backends   Payload: {"id": random per start, "since": start time (epoch s)}. Nothing else is sent.
"""

import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)
TOPIC = "aau-hack26/backends"
EVERY = 3.0          # seconds between announcements
ALIVE = 10.0         # a backend not heard for this long is gone
SETTLE = 2 * EVERY   # once connected: wait to hear the others before taking the board

ID = secrets.token_hex(4)
_flag = os.environ.get("BOARD_HOST")
HOST = _flag == "1" if _flag in ("0", "1") else (Path(__file__).resolve().parent.parent / "board_host").exists()
SINCE = 0.0 if HOST else time.time()   # the board's own laptop goes first
started: float | None = None                  # time.monotonic() when announcing began (None: no MQTT, e.g. tests)
connected: float | None = None                # time.monotonic() our own announcement first came back from the broker
others: dict[str, tuple[float, float]] = {}   # id -> (their start time, time.monotonic() we last heard them)
lock = threading.Lock()


def heard(payload: bytes) -> None:
    try:
        data = json.loads(payload)
        other, since = str(data["id"]), float(data["since"])
    except Exception:
        return
    global connected
    if other == ID:   # subscribed and the broker works: from now on we hear the others too
        if connected is None:
            connected = time.monotonic()
    else:
        with lock:
            others[other] = (since, time.monotonic())


def leader() -> bool:
    """True if this backend serves the board: no other live backend started before it."""
    if started is None:
        return True
    now = time.monotonic()
    if connected is None or now - connected < SETTLE:   # MQTT connects in the background, often after several seconds
        return False
    with lock:
        return not any(now - at <= ALIVE and (since, other) < (SINCE, ID) for other, (since, at) in others.items())


def start(publish) -> None:
    """Announces this backend every EVERY seconds with publish(topic, payload); the MQTT feed calls heard()."""
    global started
    started = time.monotonic()
    message = json.dumps({"id": ID, "since": SINCE, "host": HOST})

    def run():
        was = None
        while True:
            try:
                publish(TOPIC, message)
            except Exception:
                log.exception("backend announcement not sent")
            if connected is not None and time.monotonic() - connected >= SETTLE and leader() != was:
                was = leader()
                log.warning("this backend %s", ("serves the board (display window, door light, count answers)" +
                                                 (", as its host (BOARD_HOST)" if HOST else "")) if was else
                            "leaves the board to another backend (the board's host, or started earlier) on the "
                            "same broker: no display window, door light or count answers from here, its website still "
                            "works")
            time.sleep(EVERY)

    if not log.handlers:   # uvicorn doesn't show app loggers
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        log.addHandler(handler)
    threading.Thread(target=run, daemon=True, name="hosts").start()
