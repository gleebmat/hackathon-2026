// Smart campus room sensor - Seeed XIAO ESP32S3 Sense (runs in the Velxio simulator and on the real board).
//
// Camera: raw RGB565 frames (the simulator's own JPEG output is cut off after the top third), encoded to JPEG here.
// With frame_key.h in the project (tools/make_frame_key.py), every JPEG frame (~5-10 KB) goes
// encrypted (AES-128-CTR) over MQTT to aau-hack26/rooms/<room>/frame, a few per second. The backend
// (app/vision.py) runs YOLO11n on it: people count and left items, on the website about a second later.
// The backend answers every frame it counted on aau-hack26/rooms/<room>/count. When those answers stop for 8 s
// (backend down, no key, detector broken) or there is no frame_key.h at all, the board counts by itself (backup):
// Arshia's 96x96 person model (person_model.h) says whether someone is there (~1 s per frame in Velxio), and a
// very simple count compares an 80x60 grey picture with the empty room and counts the big changed areas.
// The noise level is always measured here on the board; the backend only stores it.
// Noise: PDM microphone level (approximate: silence ~30 dB, full scale ~90 dB), every loop, as JSON on
// aau-hack26/rooms/<room>/readings: {"room_id":"Z.1.04","noise_db":47.0} (+ "backup":true, "presence",
// "person_score","people" while the board counts by itself).
// Voice commands ("Okay Gleb, play rain"): the microphone is read all the time in its own task; when it gets clearly
// louder than the room's background, that speech (from 0.5 s before, until 0.8 s of quiet, at most 8 s) goes
// encrypted like the frames to aau-hack26/rooms/<room>/audio, 16 kHz 16-bit, in 0.5 s pieces. The backend
// (app/voice.py) turns it into text with Whisper and runs the command. Only with frame_key.h and SEND_SPEECH 1:
// in Velxio the simulated microphone loses ~75% of the sound and the extra task slows the board down (frames ~3 s
// instead of ~0.5 s), so there SEND_SPEECH is 0 and the laptop's microphone stands in (app/voice.py, LaptopMic).
// In Velxio: Camera button = your webcam, Mic button = your microphone (off = test pattern / 440 Hz tone).
// Display + speaker: the XIAO has none, so HAS_DISPLAY adds "display":true to every reading and the backend opens a
// small window on the laptop that acts as the room's touch display and speaker while this board runs (app/display.py).
// Door light: an RGB LED (WS2812 / NeoPixel, data in on D1 = GPIO2) shows the room's state to people in the corridor.
// The backend works it out from the bookings (app/room_light.py) and publishes one word to
// aau-hack26/rooms/<room>/light every few seconds; the board picks the colour and blinks it. The XIAO's own orange LED
// (GPIO21) is on while the room is taken. No word for 15 s (backend down) = dim white "offline".
// Room temperature: an NTC thermometer module (Velxio "NTC Temperature Sensor": 10 kOhm at 25 C, beta 3950, 10 kOhm
// pull-up; VCC to 3V3, GND to GND, OUT to D0 = GPIO1) adds "temp_c" to every reading. In Velxio an unwired pin reads
// 0, so nothing is sent without one; on a real board without the module set HAS_TEMP 0 (a loose pin reads noise).
// Libraries: Chirale_TensorFlowLite, PubSubClient. Files: sketch.ino + person_model.h (+ frame_key.h).
#include <WiFi.h>
#include <PubSubClient.h>
#include <ESP_I2S.h>
#include <math.h>
#include "esp_camera.h"
#include "img_converters.h"
#include "mbedtls/aes.h"
#include <Chirale_TensorFlowLite.h>
#include "tensorflow/lite/micro/micro_interpreter.h"
#include "tensorflow/lite/micro/micro_mutable_op_resolver.h"
#include "tensorflow/lite/schema/schema_generated.h"
#include "person_model.h"
#define HAS_DISPLAY 1   // 0: no display window for this room
#define SEND_SPEECH 0   // 1 on a real board: stream speech for voice commands (0: Velxio, see above)
#define HAS_TEMP 1      // 0: no NTC thermometer on D0
#if __has_include("frame_key.h")
#include "frame_key.h"
#define SEND_FRAMES 1
#else
#define SEND_FRAMES 0
#endif

const char* ROOM_ID = "Z.1.04";
const char* MQTT_HOST = "broker.hivemq.com";   // public broker: frames are encrypted, readings are not secret
const int MQTT_PORT = 1883;
const uint32_t FRAME_EVERY_MS = 250;         // at most ~4 frames per second
const float ARRIVAL_SCORE = 0.70;            // backup model: one frame this sure = present
const float VOTE_SCORE = 0.60;               // ... or 2 of the last 3 frames at least this sure
const int LIGHT_PIN = 2;                     // D1: WS2812 data in
const int USER_LED = 21;                     // the XIAO's orange LED, on when LOW
const uint32_t LIGHT_STALE_MS = 15000;       // no word from the backend for this long = offline
const int TEMP_PIN = 1;                      // D0: NTC module OUT (analog)
const uint32_t SERVER_SILENT_MS = 8000;      // no count from the backend for this long: the board counts by itself

// Seeed's camera pin map for the Sense board (same as Velxio's camera example)
#define XCLK_GPIO_NUM 10
#define SIOD_GPIO_NUM 40
#define SIOC_GPIO_NUM 39
#define Y9_GPIO_NUM 48
#define Y8_GPIO_NUM 11
#define Y7_GPIO_NUM 12
#define Y6_GPIO_NUM 14
#define Y5_GPIO_NUM 16
#define Y4_GPIO_NUM 18
#define Y3_GPIO_NUM 17
#define Y2_GPIO_NUM 15
#define VSYNC_GPIO_NUM 38
#define HREF_GPIO_NUM 47
#define PCLK_GPIO_NUM 13

int FW = 0, FH = 0;                          // camera frame size, the biggest that fits (see startCamera)
const int IMG = 96;                          // fallback model input

I2SClass mic;
bool camOk = false, micOk = false, modelOk = false;
uint8_t* rgb = nullptr;                      // frame as 3 bytes per pixel (BGR) for the fallback model (PSRAM)
uint8_t* sealed = nullptr;                   // encrypted frame: 16-byte counter block + JPEG (PSRAM)
const size_t SEALED_MAX = 64 * 1024;

const int ARENA_SIZE = 160 * 1024;
uint8_t* arena = nullptr;
tflite::MicroInterpreter* interpreter = nullptr;
bool votes[3] = {false, false, false};
int voteIdx = 0;

// Backup head count: an 80x60 grey picture compared with the empty room (all in PSRAM, ~24 KB).
const int GW = 80, GH = 60, GN = GW * GH;
const int DIFF = 28;                         // grey levels (0-255) a pixel must differ from the empty room
const int MIN_BLOB = 72;                     // pixels (1.5% of the picture) for a changed area to count as a person
const int MAX_PEOPLE = 8;
uint8_t *grey = nullptr, *emptyRoom = nullptr, *changed = nullptr;
uint16_t* todo = nullptr;                    // pixel stack for the area search (each pixel at most once)
bool emptyKnown = false;                     // seen the room empty at least once (needed for a count)

bool startCamera() {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer = LEDC_TIMER_0;
  c.pin_d0 = Y2_GPIO_NUM; c.pin_d1 = Y3_GPIO_NUM; c.pin_d2 = Y4_GPIO_NUM; c.pin_d3 = Y5_GPIO_NUM;
  c.pin_d4 = Y6_GPIO_NUM; c.pin_d5 = Y7_GPIO_NUM; c.pin_d6 = Y8_GPIO_NUM; c.pin_d7 = Y9_GPIO_NUM;
  c.pin_xclk = XCLK_GPIO_NUM; c.pin_pclk = PCLK_GPIO_NUM; c.pin_vsync = VSYNC_GPIO_NUM; c.pin_href = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM; c.pin_sccb_scl = SIOC_GPIO_NUM; c.pin_pwdn = -1; c.pin_reset = -1;
  c.xclk_freq_hz = 20000000;
  c.pixel_format = PIXFORMAT_RGB565;
  c.fb_count = 1;
  c.fb_location = CAMERA_FB_IN_DRAM;      // the simulator can't put frame buffers in PSRAM yet
  c.grab_mode = CAMERA_GRAB_LATEST;
  rgb = (uint8_t*)heap_caps_malloc(320 * 240 * 3, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  if (!rgb || !sealed) return false;
  // the raw frame must fit in internal RAM: take the biggest size that does
  const framesize_t sizes[] = {FRAMESIZE_QVGA, FRAMESIZE_HQVGA, FRAMESIZE_QQVGA};
  const int widths[] = {320, 240, 160}, heights[] = {240, 176, 120};
  for (int i = 0; i < 3; i++) {
    c.frame_size = sizes[i];
    if (esp_camera_init(&c) == ESP_OK) {
      FW = widths[i];
      FH = heights[i];
      return true;
    }
    esp_camera_deinit();
  }
  return false;
}

bool startModel() {
  const tflite::Model* model = tflite::GetModel(g_person_model);
  arena = (uint8_t*)heap_caps_malloc(ARENA_SIZE, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  if (!arena) return false;
  static tflite::MicroMutableOpResolver<6> ops;
  ops.AddAveragePool2D();
  ops.AddConv2D();
  ops.AddDepthwiseConv2D();
  ops.AddFullyConnected();
  ops.AddReshape();
  ops.AddSoftmax();
  static tflite::MicroInterpreter interp(model, ops, arena, ARENA_SIZE);
  if (interp.AllocateTensors() != kTfLiteOk) return false;
  interpreter = &interp;
  return true;
}

// Fallback model score for a frame: centre 240x240 square averaged down to 96x96 (int8 RGB, pixel - 128).
float personScore(camera_fb_t* fb) {
  if (!fmt2rgb888(fb->buf, fb->len, fb->format, rgb)) return -1;
  int8_t* in = interpreter->input(0)->data.int8;
  const int left = (FW - FH) / 2;
  for (int y = 0; y < IMG; y++) {
    const int y0 = y * FH / IMG, y1 = (y + 1) * FH / IMG;
    for (int x = 0; x < IMG; x++) {
      const int x0 = left + x * FH / IMG, x1 = left + (x + 1) * FH / IMG;
      int s[3] = {0, 0, 0}, n = 0;
      for (int yy = y0; yy < y1; yy++)
        for (int xx = x0; xx < x1; xx++, n++) {
          const uint8_t* p = rgb + 3 * (yy * FW + xx);   // decoder writes blue, green, red
          s[0] += p[2]; s[1] += p[1]; s[2] += p[0];
        }
      for (int c = 0; c < 3; c++) in[3 * (y * IMG + x) + c] = (int8_t)(s[c] / n - 128);
    }
  }
  if (interpreter->Invoke() != kTfLiteOk) return -1;
  TfLiteTensor* out = interpreter->output(0);
  return (out->data.int8[1] - out->params.zero_point) * out->params.scale;   // index 1 = person
}

// --- backup head count (begin) ---
// Grey 80x60 picture of a BGR frame (w x h): every cell is the average of its block of pixels.
void toGrey(const uint8_t* bgr, int w, int h, uint8_t* out) {
  for (int y = 0; y < GH; y++) {
    const int y0 = y * h / GH, y1 = (y + 1) * h / GH;
    for (int x = 0; x < GW; x++) {
      const int x0 = x * w / GW, x1 = (x + 1) * w / GW;
      uint32_t sum = 0, n = 0;
      for (int yy = y0; yy < y1; yy++)
        for (int xx = x0; xx < x1; xx++, n++) {
          const uint8_t* p = bgr + 3 * (yy * w + xx);
          sum += (29u * p[0] + 150u * p[1] + 77u * p[2]) >> 8;   // blue, green, red weights (add up to 256)
        }
      out[y * GW + x] = n ? (uint8_t)(sum / n) : 0;
    }
  }
}

// Number of person-sized changed areas between the picture and the empty room. The whole picture's brightness
// change is taken out first (the camera's exposure), every changed pixel is grown by one pixel so the parts of one
// person join up, and areas smaller than MIN_BLOB are ignored.
int countAreas(const uint8_t* now, const uint8_t* empty, uint8_t* mark, uint16_t* stack) {
  int32_t shift = 0;
  for (int i = 0; i < GN; i++) shift += (int32_t)now[i] - empty[i];
  shift /= GN;
  for (int i = 0; i < GN; i++) {
    const int32_t d = (int32_t)now[i] - empty[i] - shift;
    mark[i] = (d > DIFF || d < -DIFF) ? 1 : 0;
  }
  for (int y = 0; y < GH; y++)                       // grow: neighbours of a changed pixel become 2
    for (int x = 0; x < GW; x++) {
      if (mark[y * GW + x] != 1) continue;
      for (int dy = -1; dy <= 1; dy++)
        for (int dx = -1; dx <= 1; dx++) {
          const int yy = y + dy, xx = x + dx;
          if (yy >= 0 && yy < GH && xx >= 0 && xx < GW && mark[yy * GW + xx] == 0) mark[yy * GW + xx] = 2;
        }
    }
  int people = 0;
  for (int i = 0; i < GN; i++) {                     // connected areas (4 neighbours), each pixel visited once
    if (!mark[i]) continue;
    int top = 0, area = 0;
    stack[top++] = (uint16_t)i;
    mark[i] = 0;
    while (top > 0) {
      const int p = stack[--top], x = p % GW, y = p / GW;
      area++;
      if (x > 0 && mark[p - 1]) { mark[p - 1] = 0; stack[top++] = (uint16_t)(p - 1); }
      if (x < GW - 1 && mark[p + 1]) { mark[p + 1] = 0; stack[top++] = (uint16_t)(p + 1); }
      if (y > 0 && mark[p - GW]) { mark[p - GW] = 0; stack[top++] = (uint16_t)(p - GW); }
      if (y < GH - 1 && mark[p + GW]) { mark[p + GW] = 0; stack[top++] = (uint16_t)(p + GW); }
    }
    if (area >= MIN_BLOB) people++;
  }
  return people < MAX_PEOPLE ? people : MAX_PEOPLE;
}
// --- backup head count (end) ---

// The board counts by itself (emergency backup only: less accurate than the backend's YOLO): presence from the
// person model; while someone is there and the empty room is known, a head count from the changed areas (at least 1).
// Adds presence/person_score/people and "backup":true to the reading, so the website can say it is a backup count.
void boardCount(camera_fb_t* fb, String& json) {
  const float score = personScore(fb);              // also leaves the frame in rgb
  if (score < 0) return;
  votes[voteIdx++ % 3] = score >= VOTE_SCORE;
  const int sure = votes[0] + votes[1] + votes[2];
  const bool present = score >= ARRIVAL_SCORE || sure >= 2;
  json += ",\"backup\":true,\"person_score\":" + String(score, 2) + ",\"presence\":" + (present ? "true" : "false");
  if (!grey || !emptyRoom || !changed || !todo) return;
  toGrey(rgb, FW, FH, grey);
  if (!present && sure == 0) {                       // empty in the last 3 frames: remember what empty looks like
    if (!emptyKnown) memcpy(emptyRoom, grey, GN);
    else for (int i = 0; i < GN; i++) emptyRoom[i] = (uint8_t)((3 * emptyRoom[i] + grey[i] + 2) / 4);
    emptyKnown = true;
  }
  if (present && emptyKnown) {
    const int n = countAreas(grey, emptyRoom, changed, todo);
    json += ",\"people\":" + String(n > 0 ? n : 1);
  }
}

// --- microphone: read all the time in its own task (noise level + speech for voice commands) ---
const int RATE = 16000, BLOCK = 512;                             // 32 ms blocks
const uint32_t RING = RATE * 4;                                  // the last 4 s of audio (PSRAM)
const float SPEECH_ABOVE = 12;                                   // dB over the room's background = someone talks
const int PRE_BLOCKS = 16, HANG_BLOCKS = 25, MAX_BLOCKS = 250;   // keep 0.5 s before, end after 0.8 s quiet, max 8 s
const uint32_t CHUNK = 8000;                                     // samples per MQTT message (0.5 s, 16 KB)
int16_t* ring = nullptr;
uint8_t* audioOut = nullptr;                                     // flag byte + one chunk of PCM (little-endian)
volatile uint32_t written = 0;                                   // samples so far (ring position = written % RING)
volatile uint32_t utterFrom = 0, utterTo = 0;                    // the speech to send; utterTo = 0 while it goes on
volatile bool utterance = false;                                 // speech waits to be (fully) sent
volatile float levelDb = -1, floorDb = 40;                       // last block's level, the room's background level

// Approximate sound level of one block (silence ~30 dB, full scale ~90 dB); -1 = no samples from the mic.
float blockDb(const int16_t* s, int n) {
  double sum = 0;
  int used = 0;
  for (int i = 0; i < n; i++) {
    if (s[i] == 0 || s[i] == -1) continue;
    sum += (double)s[i] * s[i];
    used++;
  }
  if (used == 0) return -1;
  return constrain(90.0 + 20.0 * log10(sqrt(sum / used) / 32768.0 + 1e-9), 30.0, 95.0);
}

// Voice trigger: someone talks (clearly louder than the room's background, which this follows slowly). The reading
// then says "speech":true and the backend listens for "Okay Gleb" (in Velxio with the laptop's microphone).
bool speechNow(float db) {
  static float background = 40;
  if (db < 0) return false;
  const bool loud = db > background + SPEECH_ABOVE;
  // follows the room also while it is loud (slower), so a steady sound (a fan, Velxio's test tone) stops counting as
  // speech after a few seconds instead of keeping "Listening..." on the display for good
  background = loud ? background * 0.95 + db * 0.05 : background * 0.9 + db * 0.1;
  return loud;
}

// Without the mic task: one block read right here (SEND_SPEECH 0).
float quickDb() {
  static int16_t block[BLOCK];
  const int got = mic.readBytes((char*)block, sizeof block) / 2;
  return got > 0 ? blockDb(block, got) : -1;
}

void micTask(void*) {
  static int16_t block[BLOCK];
  bool talking = false;
  int quiet = 0, blocks = 0;
  for (;;) {
    const int got = mic.readBytes((char*)block, sizeof block) / 2;
    if (got <= 0) {
      delay(10);
      continue;
    }
    for (int i = 0; i < got; i++) ring[(written + i) % RING] = block[i];
    written += got;
    const float db = blockDb(block, got);
    levelDb = db;
    if (db < 0) continue;
    if (!talking) {
      floorDb = floorDb * 0.98 + db * 0.02;   // follows the room slowly (also the display's own soundscape)
      if (db > floorDb + SPEECH_ABOVE && !utterance) {
        talking = true;
        quiet = blocks = 0;
        const uint32_t pre = PRE_BLOCKS * BLOCK + got;
        utterFrom = written > pre ? written - pre : 0;
        utterTo = 0;
        utterance = true;
      }
    } else {
      blocks++;
      quiet = db > floorDb + SPEECH_ABOVE - 4 ? 0 : quiet + 1;
      if (quiet >= HANG_BLOCKS || blocks >= MAX_BLOCKS) {
        talking = false;
        utterTo = written;
      }
    }
  }
}

// Room temperature in C from the NTC module, or NAN when none is wired (the pin reads empty or full scale).
// OUT = 3.3 V * R_ntc / (R_ntc + 10k); the beta formula turns R_ntc into a temperature. Velxio's ADC is linear
// (raw = mV * 4095 / 3300); a real board's ADC is less so (about +-1 C here; analogReadMilliVolts() is more exact).
float roomTempC() {
  uint32_t sum = 0;
  for (int i = 0; i < 8; i++) sum += analogRead(TEMP_PIN);
  const float raw = sum / 8.0;
  if (raw < 40 || raw > 4055) return NAN;
  const float ratio = raw / 4095.0;
  const float r = 10000.0 * ratio / (1.0 - ratio);
  const float t = 1.0 / (1.0 / 298.15 + log(r / 10000.0) / 3950.0) - 273.15;
  return t < -40 ? -40 : t > 125 ? 125 : t;   // the backend takes -40..125 C
}

WiFiClient net;
PubSubClient mqtt(net);
String readingsTopic, frameTopic, audioTopic, lightTopic, countTopic;
volatile uint32_t serverCountAt = 0;               // millis() of the backend's last count (0 = none yet)

bool serverCounts() {
  return SEND_FRAMES && serverCountAt != 0 && millis() - serverCountAt < SERVER_SILENT_MS;
}

// --- door light: the backend says the state, the board shows it ---
char lightWord[12] = "";                     // free, soon, shared, busy, ghost, break, sos, closed
uint32_t lightAt = 0;                        // millis() of the last word (0 = none yet)

// Two subscriptions: the backend counted one of our frames (count), and the door light's state (light).
void onMessage(char* topic, byte* payload, unsigned int len) {
  if (countTopic == topic) {
    serverCountAt = millis();
    if (serverCountAt == 0) serverCountAt = 1;
    return;
  }
  if (lightTopic != topic) return;
  const unsigned int n = min(len, (unsigned int)sizeof lightWord - 1);
  char word[sizeof lightWord];
  memcpy(word, payload, n);
  word[n] = 0;
  if (strcmp(word, lightWord)) Serial.printf("light: %s\n", word);
  strcpy(lightWord, word);
  lightAt = millis() | 1;
}

// Colour and blink of the current state; called often (every ~20 ms while waiting), writes the LED only on a change.
void showLight() {
  static uint32_t shown = 0xFFFFFFFF;
  uint32_t rgb = 0x101010;                   // offline: dim white
  int blinkMs = 0;
  bool taken = false;
  if (lightAt && millis() - lightAt < LIGHT_STALE_MS) {
    const String w = lightWord;
    if (w == "free") rgb = 0x00C000;
    else if (w == "soon") { rgb = 0x00C000; blinkMs = 500; }
    else if (w == "shared") { rgb = 0xC08000; taken = true; }
    else if (w == "busy") { rgb = 0xC00000; taken = true; }
    else if (w == "ghost") { rgb = 0x7000C0; blinkMs = 500; taken = true; }
    else if (w == "break") { rgb = 0x0030C0; taken = true; }
    else if (w == "sos") { rgb = 0xFF0000; blinkMs = 150; taken = true; }
    else rgb = 0;                            // closed (or a word this sketch doesn't know): off
  }
  if (blinkMs && (millis() / blinkMs) % 2) rgb = 0;
  digitalWrite(USER_LED, taken ? LOW : HIGH);
  if (rgb == shown) return;
  shown = rgb;
  rgbLedWrite(LIGHT_PIN, (rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF);
}

bool mqttReady() {
  if (WiFi.status() != WL_CONNECTED) return false;
  if (mqtt.connected()) return true;
  String id = String("xiao-") + String((uint32_t)ESP.getEfuseMac(), HEX);
  if (mqtt.connect(id.c_str())) {
    mqtt.subscribe(lightTopic.c_str());      // retained: the current state arrives right away
    if (SEND_FRAMES) mqtt.subscribe(countTopic.c_str());
    return true;
  }
  Serial.printf("MQTT connect failed (%d)\n", mqtt.state());
  return false;
}

#if SEND_FRAMES
// Encrypts data (AES-128-CTR, fresh random counter block in front) and streams it to the topic.
bool publishSealed(const String& topic, const uint8_t* data, size_t len) {
  if (!sealed || len + 16 > SEALED_MAX || !mqttReady()) return false;
  // Counter mode by hand, one 16-byte block at a time: the AES unit's bulk (DMA) mode can't read PSRAM in Velxio.
  uint8_t counter[16], stream[16];
  esp_fill_random(counter, 16);
  memcpy(sealed, counter, 16);
  mbedtls_aes_context aes;
  mbedtls_aes_init(&aes);
  mbedtls_aes_setkey_enc(&aes, FRAME_KEY, 128);
  for (size_t i = 0; i < len; i += 16) {
    mbedtls_aes_crypt_ecb(&aes, MBEDTLS_AES_ENCRYPT, counter, stream);
    for (size_t k = 0; k < 16 && i + k < len; k++) sealed[16 + i + k] = data[i + k] ^ stream[k];
    for (int b = 15; b >= 0 && ++counter[b] == 0; b--) {}   // 128-bit big-endian counter + 1
  }
  mbedtls_aes_free(&aes);
  const size_t n = len + 16;
  return mqtt.beginPublish(topic.c_str(), n, false) && mqtt.write(sealed, n) == n && mqtt.endPublish();
}

// Encodes the frame as JPEG and sends it encrypted to the frame topic.
bool sendFrame(camera_fb_t* fb, size_t& jpgLen) {
  uint8_t* jpg = nullptr;
  jpgLen = 0;
  if (!mqttReady() || !frame2jpg(fb, 80, &jpg, &jpgLen)) return false;
  const bool ok = publishSealed(frameTopic, jpg, jpgLen);
  free(jpg);
  return ok;
}

uint32_t sentTo = 0;
bool streaming = false;

// Sends what is new of the current speech; its last message has flag 1 (also when nothing is left but the flag).
void sendSpeech() {
  if (!utterance || !audioOut || !mqttReady()) return;
  if (!streaming) {
    streaming = true;
    sentTo = utterFrom;
    Serial.println("speech: sending");
  }
  const uint32_t to = utterTo;   // 0 = still talking
  const uint32_t end = to ? to : written;
  if (end - sentTo > RING - BLOCK) sentTo = end - (RING - BLOCK);   // fell behind: the oldest audio is gone
  do {
    const uint32_t n = min(end - sentTo, CHUNK);
    if (n == 0 && !to) return;
    const bool last = to && sentTo + n >= to;
    audioOut[0] = last ? 1 : 0;
    for (uint32_t i = 0; i < n; i++) {
      const int16_t v = ring[(sentTo + i) % RING];
      audioOut[1 + 2 * i] = v & 0xff;
      audioOut[2 + 2 * i] = (v >> 8) & 0xff;
    }
    publishSealed(audioTopic, audioOut, 1 + 2 * n);
    sentTo += n;
    if (last) {
      streaming = false;
      utterance = false;
      Serial.println("speech: done");
      return;
    }
  } while (sentTo < end);
}
#else
void sendSpeech() {}
#endif

void setup() {
  Serial.begin(115200);
  delay(300);
  pinMode(USER_LED, OUTPUT);
  showLight();                               // dim white until the backend sends the room's state
  sealed = (uint8_t*)heap_caps_malloc(SEALED_MAX, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  camOk = startCamera();
  if (camOk) Serial.printf("CAM OK (%dx%d)\n", FW, FH);
  else Serial.println("CAM FAILED");
  modelOk = startModel();                            // the board's own count: backup, or the only one without a key
  grey = (uint8_t*)heap_caps_malloc(GN, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  emptyRoom = (uint8_t*)heap_caps_malloc(GN, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  changed = (uint8_t*)heap_caps_malloc(GN, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  todo = (uint16_t*)heap_caps_malloc(GN * sizeof(uint16_t), MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  Serial.println(modelOk ? "MODEL OK (the board's own count)" : "MODEL FAILED");
  if (SEND_FRAMES) Serial.println("FRAMES ON: the backend counts people and items; the board counts if it goes quiet");
  mic.setPinsPdmRx(42, 41);
  micOk = mic.begin(I2S_MODE_PDM_RX, RATE, I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO);
  ring = (int16_t*)heap_caps_malloc(RING * 2, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  audioOut = (uint8_t*)heap_caps_malloc(1 + 2 * CHUNK, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  if (SEND_SPEECH) micOk = micOk && ring && audioOut && xTaskCreatePinnedToCore(micTask, "mic", 4096, nullptr, 2,
                                                                                nullptr, 0) == pdPASS;
  Serial.println(micOk ? "MIC OK" : "MIC FAILED");
  WiFi.mode(WIFI_STA);
  WiFi.begin("Velxio-GUEST");   // Velxio's built-in open network; use your own SSID on the real board
  for (int i = 0; i < 40 && WiFi.status() != WL_CONNECTED; i++) delay(250);
  Serial.println(WiFi.status() == WL_CONNECTED ? "WIFI OK" : "WIFI FAILED");
  readingsTopic = String("aau-hack26/rooms/") + ROOM_ID + "/readings";
  frameTopic = String("aau-hack26/rooms/") + ROOM_ID + "/frame";
  audioTopic = String("aau-hack26/rooms/") + ROOM_ID + "/audio";
  lightTopic = String("aau-hack26/rooms/") + ROOM_ID + "/light";
  countTopic = String("aau-hack26/rooms/") + ROOM_ID + "/count";
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(onMessage);
  mqttReady();
}

// Reads every waiting MQTT message: PubSubClient takes one per loop() call, and a frame takes longer than
// FRAME_EVERY_MS, so with one call per frame the board fell behind the backend's count answers and the door light,
// and switched to its backup count although the backend was counting.
void pollMqtt() {
  for (int i = 0; i < 10 && net.available(); i++) mqtt.loop();
  mqtt.loop();   // keep-alive, also when nothing waits
}

uint32_t lastFrame = 0, sent = 0, failed = 0;
bool countedByServer = false;                        // for the serial message when the counter changes

void loop() {
  while (millis() - lastFrame < FRAME_EVERY_MS) {   // speech goes out as soon as it is there
    sendSpeech();
    pollMqtt();
    showLight();
    delay(20);
  }
  lastFrame = millis();
  String json = String("{\"room_id\":\"") + ROOM_ID + "\"";
  const float db = !micOk ? -1 : SEND_SPEECH ? levelDb : quickDb();
  if (db >= 0) json += ",\"noise_db\":" + String(db, 1);
  const float tempC = HAS_TEMP ? roomTempC() : NAN;
  if (!isnan(tempC)) json += ",\"temp_c\":" + String(tempC, 1);
  if (HAS_DISPLAY) json += ",\"display\":true";
  if (SEND_SPEECH ? (bool)utterance : speechNow(db)) json += ",\"speech\":true";

  const bool server = serverCounts();
  if (SEND_FRAMES && server != countedByServer) {
    countedByServer = server;
    Serial.println(server ? "COUNT: the backend counts (YOLO)"
                          : "COUNT: no count from the backend for 8 s, the board counts by itself");
  }
  camera_fb_t* fb = camOk && !utterance ? esp_camera_fb_get() : nullptr;   // no frames while speech is sent
  if (fb) {
#if SEND_FRAMES
    const uint32_t t0 = millis();
    size_t jpgLen;
    const bool ok = sendFrame(fb, jpgLen);              // always: the backend takes over again when it is back
    ok ? sent++ : failed++;
    Serial.printf("frame %u bytes -> %s (%lums, %lu sent, %lu failed)\n", (unsigned)jpgLen, ok ? "sent" : "FAILED",
                  (unsigned long)(millis() - t0), (unsigned long)sent, (unsigned long)failed);
#endif
    if (!server && modelOk) boardCount(fb, json);
    esp_camera_fb_return(fb);
  } else if (camOk && !utterance) {
    Serial.println("no camera frame (is the Camera button on?)");
  }
  json += "}";
  if (mqttReady()) mqtt.publish(readingsTopic.c_str(), json.c_str());
  Serial.println(json);
  pollMqtt();
  showLight();
}
