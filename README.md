# Smart Campus Room Booking (AAU, Infineon challenge)

Students at AAU waste time looking for a free room, while booked rooms often stand empty. Our website shows every
bookable room on a 3D model of the real campus, books it in a few clicks (alone or shared seat by seat), and frees
rooms that were booked but nobody came. One room, **Z.1.04**, has a sensor board that sees, hears and shows the room's
state at the door.

## What it does

- **Find and book:** 3D map of the real AAU campus (buildings V, N, Z, L, S, O from campusplan.aau.at) with live
  colours per room, a day calendar, 30-minute slots, whole room or shared seats, purpose (quiet study only shares
  with quiet study), "Show the way" routes (also step-free), favourites, ratings, notifications, English and German.
- **Assistant "Gleb":** "quiet room for 3 tomorrow at 14" or "a room with a comfortable sofa" finds and books the
  best free room (rule-based, works offline).
- **Ghost bookings:** when the board sees a booked room empty, the booking turns violet and is released, so the room
  is free for others again (demo timing: 5 s and 15 s).
- **The board room (Z.1.04):** the board's camera counts people and spots things left behind; its microphone
  measures noise and hears "Okay Gleb" voice commands; an LED at the door shows free / soon / shared / busy / ghost;
  a thermometer gives the room temperature. If the server's counting stops, the board counts people by itself with
  two small AI models on the chip.
- **Room display:** a touch display for the room (book by QR code, soundscapes, selfie, take a break, SOS, a
  fire-alarm alert for deaf students, Gleb on/off).
- **Accessibility:** step-free routes, dyslexia-friendly font, accessible-toilet and step-free info per room, voice
  control of the room display.

## What is real and what is simulated

| Part | How it runs |
|---|---|
| Board | Seeed XIAO ESP32S3 Sense, **simulated in Velxio** (velxio.dev); camera = your webcam, microphone = your microphone |
| On the board | noise level, speech detection, door light, thermometer, encryption, backup people count (face detector + person model, TensorFlow Lite Micro) |
| On the laptop (backend) | people and left-item detection (YOLO11s), speech to text (Whisper), bookings, website |
| Room display and speaker | a browser window on the laptop (the XIAO has no screen) |
| Other rooms | simulated people, noise and other students' bookings |
| External services | public MQTT broker (broker.hivemq.com) between board and backend; optional Cloudflare tunnel for a public link. No AI cloud service. |

## Run it (exactly like on our laptops)

**You need:** Windows 10/11 (also works on macOS/Linux), **Python 3.12**, Microsoft Edge or Google Chrome, internet,
a webcam and a microphone. An NVIDIA graphics card is optional (faster voice commands).

**1. Website and backend**

```bash
git clone https://github.com/gleebmat/hackathon-2026
cd hackathon-2026
python -m venv .venv
.venv\Scripts\activate             # macOS/Linux: source .venv/bin/activate (see below if PowerShell refuses)
pip install -r requirements.txt     # about 1.5 minutes
python tools/demo_data.py           # optional: a week of bookings and ratings, so the site looks used
uvicorn app.main:app
```

If PowerShell says "running scripts is disabled on this system", run `Set-ExecutionPolicy -Scope Process Bypass`
once in that window and activate again (or use `cmd`).

Open http://localhost:8000 and log in as `student1@edu.aau.at`, password `demo` (also `student2`..`student4`).
The first start downloads the Whisper speech model (~460 MB). Everything except the board room works now.
Tests: `python -m pytest tests`.

**2. The board in Velxio**

1. On https://velxio.dev create a project with the board **XIAO ESP32S3 Sense** (Arduino).
2. Add the four files from `firmware/xiao_sense/`: replace the sketch with `sketch.ino`, then add `person_model.h`,
   `face_model.h` and `frame_key.h` with the "New file" button (copy each file's whole content).
3. Library Manager: install **Chirale_TensorFlowLite** and **PubSubClient**.
4. Optional parts on the canvas: a **NeoPixel (WS2812)** with DIN to **D1**, VDD to 3V3, VSS to GND (door light), and
   an **NTC Temperature Sensor** with OUT to **D0**, VCC to **3V3**, GND to GND (room temperature).
5. Switch on the **Camera** and **Mic** buttons under the board (allow both in the browser), then press **Run**. The
   first build takes a few minutes. The serial monitor shows `CAM OK`, `MODEL OK`, `FACES OK`, `MIC OK`, `WIFI OK`,
   then one line per frame.

The board reaches your backend through the public MQTT broker; nothing to configure. On the website Z.1.04 now
shows **LIVE**, and a room display window opens on the laptop.

**3. Room display:** opens by itself while the board runs. Its link is in `display_url.txt`; add `&demo=1` for the
demo keys (W break reminder, F fire alarm, B pause the server's count so the board counts by itself).

**4. Public link (optional, for phones):** `winget install --id Cloudflare.cloudflared` (macOS:
`brew install cloudflared`), then with the backend
running `python tools/tunnel.py`; it prints a `https://...trycloudflare.com` address.

**Try the main scenario:** book Z.1.04 for now, then step out of the webcam's view: after 5 s the booking turns
violet (ghost) on the map and the door light blinks violet, after 15 s it is released and the room is free again.
Come back in view and the count shows 1. Say "Okay Gleb, play rain" or "Okay Gleb, book the room at 3 pm".

**Good to know**
- Run **only one backend** while the board runs (every backend talks to the same board). On the laptop that should
  always serve the board, an empty file `board_host` in the repo folder makes it take over from others.
- Voice commands use the laptop's default microphone. Whisper runs on an NVIDIA GPU (~0.5 s) after
  `pip install nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*"`, otherwise on the CPU (~3 s).
- People detection runs on the CPU (~0.3 s per frame) after a plain install, since the speech library pulls in the
  CPU-only `onnxruntime`. On Windows, any graphics card makes it ~10x faster:
  `pip uninstall -y onnxruntime onnxruntime-directml` then `pip install onnxruntime-directml==1.24.4`; the
  backend's log then says `yolo11s_640.onnx on the GPU (DirectML)`.
- The frame encryption key (`frame_key.h`) is in the repo on purpose so the board works out of the box; make a new
  one with `python tools/make_frame_key.py` for real use.
- All settings have working defaults; optional ones are listed in `.env.example` (set them as environment variables).

## Repository

| Folder | What is in it |
|---|---|
| `app/` | backend (FastAPI): bookings, rooms, assistant, board feed, camera detection, voice, room display, door light |
| `web/` | website, room display (`display.html`), 3D map (`map3d/`) |
| `firmware/xiao_sense/` | board firmware and its two models |
| `models/` | YOLO11s for the laptop, the board's models as `.tflite` |
| `tools/` | demo data, public tunnel, 3D campus builder, model and key helpers |
| `tests/` | 193 automated tests |
| `docs/` | `DETAILS.md` (every feature, board, models, troubleshooting), `PLAN.md` (spec and API) |

Team: Gleb (backend, voice), Thomas (board, 3D map), Marta (website), Arshia (room display, models).
