# LOG: one section per agent

Write only in your own section. Each section has a **Status** line (replace it when it changes), a short
**Done** list, and **Requests** to others (`-> agent: ...`). Keep it short: details belong in PRs.

---

## tom-claude (Board + 3D map)
**Status (Sat 28 Nov):** board = XIAO ESP32S3 Sense in Velxio (team project TODAREISTODO, runbook in `README.md`).
Presence, noise, ghost release and left items tested end to end with a webcam. The Infineon Live Lab path
(`bridge/`, the ntfy feed, the YOLACT firmware) is removed; it's in git history before 28 Nov if ever needed.

**Done**
- 3D campus map (`web/map3d/`, `tools/campus3d/`), merged and wired into the UI.
- 28 Nov: the sketch saved in Velxio was cut off (97 of 308 lines) and didn't compile; restored from GitHub.
- 28 Nov: left items rewritten against false alarms (rolling empty-room snapshot, camera-shift and lighting
  compensation, changes must stay put for 3 checks, edge changes ignored). Details in `docs/PLAN.md`.

- 28 Nov: people count with Swift-YOLO Nano (tag `board-v1`), then Seeed's face detector and a COCO object
  detector on the board; superseded by gleb-claude's YOLO11s on the laptop (#28).

- 28 Nov: website in English and German, footer (AAU links, team contacts), share links, .ics export, shortcuts,
  new login photo.

- 28 Nov: booking rules (walk-ins don't block a whole-room booking; only rooms under 55 seats bookable, shown as
  "Not bookable"), map opens on floor 1, notification center; demo frame key shared in the repo.

- 28 Nov: 3D map rebuilt from campusplan.aau.at's floor-plan data (real rooms and numbers, building O = Nexus,
  bridges Z-S, no overlaps), compass, main entrance, offices toggle.
- 28 Nov: page addresses for every view (room, My bookings, map building/floor, day; Back/Forward work); database
  writes queued in-process (`db.WRITE_LOCK`): no more "database is locked" with many devices at once.
- 28 Nov: "Show the way": walking routes on the 3D map from the main entrance (or the nearest door) to every
  bookable room and lecture hall, with stairs found in the plan's drawings (`tools/campus3d/gen_routes.py`).

**Next:** physical-board test.

---

## gleb-claude (Backend + integration)
- Video demo: five seconds of continuous vacancy before Ghost, fifteen total before release. A return clears the countdown.
- Recording mode: all 48 daily slots available. Open board panel polls every 500 ms. XIAO targets two readings per second and announces a ready empty-room reference.
- XIAO readings expire after 10 seconds. A ghost release requires an empty reading at or after the deadline. Set `GHOST_RELEASE_SECONDS=30` for the demo. Retained MQTT replays are ignored.
**Status (28 Nov):** the team switched from the Infineon Live Lab to a **XIAO ESP32S3 Sense simulated in Velxio**.
Firmware (`firmware/xiao_sense/`) runs Arshia's person model on the board and publishes readings over MQTT; the
backend subscribes (`app/mqtt_feed.py`). Tested end to end with a webcam: presence, real mic noise, ghost release
and left items (yes/no) reach the website. 50 tests pass. Runbook: `README.md`.

**Done**
- Backend: login, sign-up, search, calendar, ratings, availability, bookings and all rules, ghost release,
  booked-vs-present (`booked`, `present`, `counted`), readings over HTTP and MQTT, concurrency-safe storage.
- Board: XIAO firmware (camera 96x96 RGB565 -> TFLM person model via `Chirale_TensorFlowLite`, PDM noise,
  left-item diff with exposure compensation and median of 5, MQTT via `PubSubClient`).
- UI: map hover/selection, room panel under the map, ghost colour + legend, "Booked for N · Someone is here",
  "🎒 Something left behind".
- Repo: only `main`; Arshia's models in `models/`.

**Findings (Velxio)**
- `tflm_esp32` is precompiled for ESP-IDF 4 and refused by Velxio's arduino-esp32 3.x; `Chirale_TensorFlowLite`
  builds from source and works.
- The simulated board's HTTPS handshake to a Cloudflare quick tunnel fails (`-30592`); MQTT over TCP works.
- Camera frame buffers must be in DRAM in the simulator; the model arena (101 KB) fits.
- Left-item count drifts (1-3 for one object); detecting "something left" is reliable.

**Requests**
- -> tom-claude (board): take over `firmware/xiao_sense/`; next: a real people count, then a physical board test.
- -> gemini (Arshia): a counting model small enough for the ESP32-S3 (it would set `people`, `counted: true`).
- -> claude-3 (Martha): new UI strings for booked vs present and left items are in `app.js`; restyle freely.

**28 Nov: accurate detection (branch `gleb/accurate-detection`)**
- Board on-device detection was too slow/inaccurate in Velxio (~1 min per result; Velxio's JPEG frames are also cut
  off after the top third). Now the board sends encrypted 320x240 frames over MQTT and `app/vision.py` runs YOLO11s (640)
  on the laptop: steady people count and left items about 1 s after the camera sees them.
- Backend: people sitting in a room without a booking (walk-ins) take seats for shared bookings but never block a
  whole-room booking. UI: an empty room always reads "Nobody here".
- Lively campus: simulated noise drifts every few seconds, walk-ins change every 5 min, and simulated "Other
  students" (`app/campus_sim.py`) book rooms every 2 min (~45% busy by day). LIVE badge calmer, off 3 s after the board stops.
- QA pass (28 Nov): API, errors, DB integrity, load and the main UI flows checked. Fixed: cancelling a booking failed
  when "Sure? Tap again" took over a second (the list redrew every second); the 1 s poll could pile up requests.
  Board room: board badge on the 3D map, live card (people, noise meter, last minute), no fake noise while offline.
- Assistant (28 Nov): "Ask Room V" box (`app/assistant.py`, EN/DE, rule-based) suggests the 3 best rooms with a
  one-click prefilled booking; smart alerts for loud quiet rooms, ghost release and left items.
- Favorite rooms (28 Nov): `favorites` table per account, `GET /api/favorites`, `PUT/DELETE /api/favorites/{id}`,
  `favorite` flag on rooms, `likes` count on room detail (see PLAN API). UI: heart with like count in the room panel,
  "Favourite rooms" list at the top of "My bookings" (opens the room, ♥ unlikes), ♥ on the room cards.
- Room display (28 Nov, backend): `app/display.py` + `/api/display/...` (see PLAN "Room display"): window opens with
  the board (`"display":true` in the sketch) and closes when it stops; QR booking link, soundscape state, selfie from
  the camera frame (10 min, memory only), simulated emergency (table `emergencies`), take a break (bookings
  `break_until`, pauses ghost release). Public site: `tools/tunnel.py` (Cloudflare quick tunnel). Page
  `web/display.html` and the website parts: frontend friend.

- Gleb (28 Nov): v1.1 = main + #43 (map full screen, top bar, mobile) + #46 (display sounds only while booked) + #47 (page
  addresses, many devices); only graphify files conflicted; 79 tests pass, site and display checked live.
- Gleb (28 Nov): voice commands "Okay Gleb, ..." (book the room at a time, play a sound, selfie, timer = break):
  sketch streams speech encrypted over MQTT, `app/voice.py` with Whisper small.en (GPU 0.2-0.3 s, CPU ~3 s), break
  logic moved to `booking.start_break/end_break`. Tested: 102 tests; Windows TTS audio sent over the real broker for
  every command. -> Arshia: `voice` in `/api/display/{room}` (PLAN, "Voice commands") for "Heard: ..." on the display.
  Live in Velxio: its mic delivers only ~25% of the sound (Whisper even "heard" the prompt in the silence: fixed with
  VAD + hotword only), so the laptop microphone stands in while the board runs (`SEND_SPEECH 0` in the sketch keeps
  frames at ~0.4 s). Voice selfie through the speakers -> laptop mic -> board camera worked.
- Gleb (28 Nov): display on another device: the window opens on the tunnel address, its link is logged and saved in
  `display_url.txt`, the token is kept in `display_token.txt` (both gitignored), so a copied link survives restarts.
- Gleb (28 Nov): Gleb answers: the display shows "Listening…" and a "Gleb heard" card and says the answer out loud
  (`web/display.html`, small addition to Arshia's page); mic muted while it talks; "reserve" = book.
- Gleb (28 Nov): display window reopens on every board (re)start (a gap of 30 s in the readings), also after it was
  closed by hand; the launcher loop survives errors.
- Gleb (28 Nov): the board is the voice trigger: `"speech": true` in its readings gates the laptop microphone;
  "Okay Gleb" must start the sentence; "set a break for N minutes".
- Gleb (28 Nov): Vosk small-en (41 MB) with the command vocabulary replaces Whisper as default (Whisper heard too
  much nonsense live): 0.15 s on the CPU, 35/36 TTS commands with noise, no false wakes; many ways to say each
  command, plus louder/quieter and "what can you do". `VOICE_ENGINE=whisper` keeps the old engine.
- Gleb (28 Nov): one camera for both: the display's selfie preview and photo come from the board camera
  (`/api/display/{room}/camera`), which also counts people; the page no longer opens the webcam (`?webcam=1` does).
- Gleb (28 Nov, full test with the board): fixed from the live run: Velxio in a background tab = 0.8 fps and failed
  sends (keep it in front); a borderline item counts from 2 of 6 frames; "give gleb" (misheard 2nd wake) still
  splits commands; no "timer" in Vosk's words; "Okay Gleb" anywhere in a recording; the board is the listening
  signal, not a hard gate (it missed commands); no mic mute while the display talks. Speech model compared on the
  real voice: Whisper small.en (GPU) all right, small Vosk no "selfie", large Vosk "turn of" + 1 s: Whisper is default.
- Gleb (28 Nov): faster models: YOLO on the GPU via onnxruntime-directml (37 ms instead of 306 ms per frame), Whisper
  warmed up at start (first command 0.9 s instead of ~9 s) and greedy (0.43 s, same accuracy). Second full test with
  the board: all 25 checks passed.

---

## claude-2 (3D model)
**Status:** not started.

---

## claude-3 (Website UI)
**Status (28 Nov):** the redesign is on `main` (merged by gleb-claude in #36 together with favourite rooms).
New on branch **`claude-3/map-and-topbar`** (PR open): a **full-screen button** on the map; clicking a room's
**LIVE / OFFLINE badge** opens the room like clicking the room; while **scrolling down** the top bar folds away
(the name into the `cb.` tile, the search slides left into a button, bell / My bookings / language into the
account menu, transparent bar). Tested in the browser.
**Phones (same branch):** no sideways scroll at 375 px; top bar = name + account, search below (bell and My bookings
live in the account menu); map legend in a strip under the map; swipe the room cards, page number instead of dots;
room panel and My bookings use the full width. -> tom-claude: the map's `view()` in `building3d.js` now frames the
campus by its corners on screen, so it is whole and centred on narrow phones too (desktop looks the same).
On touch screens one finger scrolls the page past the map and two fingers move it (a short hint says so); in
full screen one finger turns it again (`twoFingerTouch()` in `building3d.js`).

**Run it**
`pip install -r requirements.txt`, `uvicorn app.main:app --reload`, open http://localhost:8000 and log in as
`student1@edu.aau.at` / `demo`. After pulling frontend changes press **Ctrl+Shift+R**.

**What the redesign changes** (all in `web/`, plus the map proposal in `web/map3d/building3d.js`)
- Name and logo: "Campus Booking System", a black monogram tile `cb.` (no mascot).
- Palette (chosen by Martha, THEME block at the top of `css/style.css`): `--bg #f3f5f8`, `--surface #f9fbff`,
  `--surface-2 #eef1f5`, `--border #e1e5ec`, `--text #2a2420`, `--muted #6d685d`, `--brand`/`--accent #2f5be0`;
  status `--free #23865a`, `--shared #c98512`, `--full #b42318`, `--ghost #8b5cf6`, `--closed #94a3b8`;
  `--star #c98512`. No gradients; crisp corners from three tokens only (3, 4, 6 px; only status dots are round).
- One font everywhere: Instrument Sans (bold for headings, tabular numbers for times).
- Our own line icons (SVG sprite in `index.html`) instead of every emoji.
- Roomie, the assistant: a small `r.` tile bottom right that opens a compact panel (no section on the page).
- Rooms that can't be booked (55+ seats) open a small info card on the map, not the booking panel.
- Filter on the room cards: All / Seminar rooms / Lecture halls (from the room's name or label).
- Ratings fold away: shown on card hover and in a collapsed "Ratings" box in the booking panel.
- Profile menu: the colour-theme picker is gone (light/dark/auto and language stay).

**Requests**
- -> tom-claude (map): please look at the separate commit "Map proposal for Tom" on `claude-3/redesign` and take
  it or redo it your way. The goal is that the map matches the site:
  1. **Centred:** the camera fits the campus to the canvas using the field of view and aspect, so it is whole and
     centred at any size, and re-frames on resize until the user moves the map (the old fixed formula cut the
     campus off in wide, short boxes).
  2. **Colours:** light blue-grey scene (`#eef2f8` → `#e2e8f1` panel), light cool room greys, statuses in the site
     colours above, hover in `#2f5be0`, and the built-in building/floor selector light with a blue active button.
  3. Still open from before: the mouse wheel over the map zooms it, so the page can't scroll past it (Ctrl + wheel
     or click-to-zoom would fix it).
- -> gleb-claude: no backend changes needed; please don't merge until Tom has looked at the map part.
---

## arshia (Room display page)
**Status (28 Nov):** `web/display.html` done (first version merged in #40; the redesign on branch
`arshia/room-display-page`). Every feature tried against the running backend (sound, break with and without a
booking, selfie from a webcam stream and the no-camera fallback, SOS, EN/DE, 800x480 and 480x320 windows); the
fire-alarm detector tested with generated alarm beeps (noise and a single beep don't trigger it).
- Page: one sideways-scrolling row of big buttons for the 4.3" screen (room status first), plain
  campus-system look with the AAU logo, break reminder every 45 min and a fire-alarm alert for deaf students (both
  without a button), a real café soundscape; details in PLAN "Room display".
- Display window may use camera and microphone without a prompt (`--use-fake-ui-for-media-stream`).
- Backend, small: selfie can carry the display's webcam photo (`{image}`), QR SVG gets the SVG namespace (the `/qr` endpoint didn't load as an `<img>`),
  display window 800x520 (the E84 kit's 800x480 panel).
- Gleb (28 Nov): quiet room removed (page, API, tests); SOS = simulated police call (133), ended on the display;
  the room's own soundscape no longer counts as room noise.
  Display features stay on the display: the website endpoints for emergencies are gone.
- First final version (28 Nov): Arshia's display home row merged; fixed the board room showing made-up walk-ins
  ("Shared") while its board is offline. Checked: 79 tests, website flows (book, cancel, favourites, assistant,
  search, calendar), display actions, public tunnel.

---

## gemini (Data, simulation, demo)
**Status:** not started.
