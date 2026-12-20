/*
 * epd_companion: USB-serial companion firmware for the Waveshare 7.5" 800x480 BW panel
 * on the ESP32-C6 e-paper driver board (SEENGREAT-style, pins BUSY 2, DC 3, MOSI 4, SCK 5, RST 6, CS 7).
 *
 * Built on the vendor SEENGREAT demo driver (epd_7inch5_bw.*, epd_gui.*, fonts), unchanged.
 * Changes vs. the vendor demo: the demo's looping test sequence is replaced by a command
 * listener; the panel is only refreshed when a command asks for it, and is put into deep
 * sleep after every refresh.
 *
 * Protocol (USB CDC serial, 115200). One command per line, '\n' terminated:
 *   PING                      -> OK PONG epd_companion 1
 *   INFO                      -> OK INFO fw=... w=800 h=480 frame=48000 free_heap=... refreshes=N
 *   BEGIN                     -> OK BEGIN          clear the canvas to white (no refresh)
 *   TEXT x y font text...     -> OK TEXT           font = 8|12|16|20|24, text is the rest of the line
 *   LINE x1 y1 x2 y2 w        -> OK LINE           w = stroke width 1..8
 *   RECT x1 y1 x2 y2 fill w   -> OK RECT           fill 0/1
 *   CIRCLE cx cy r fill w     -> OK CIRCLE
 *   SHOW                      -> OK SHOW ms=.. black=.. crc=.. refreshes=N   (refresh canvas, deep sleep)
 *   CLEAR                     -> OK CLEAR ms=..    (white canvas, refresh, deep sleep)
 *   FRAME <crc32hex>          -> OK READY FRAME, then exactly 48000 raw bytes
 *                                (row-major, MSB first, 1 = black, same layout as the vendor images)
 *                             -> OK FRAME ...      after refresh + deep sleep, or ERR CRC ...
 * Lines starting with '#' are ignored. Unknown commands get ERR UNKNOWN.
 * Coordinates are pixels as seen on the screen: (0,0) top-left, x right, y down.
 */
#include <Arduino.h>
#include <SPI.h>
#include "epd_7inch5_bw.h"
#include "epd_gui.h"
#include "fonts.h"

static const char *FW_NAME = "epd_companion";
static const int FW_VERSION = 1;
static const size_t FRAME_BYTES = 48000;  // 800 * 480 / 8

// The vendor GUI library mirrors X when drawing (Image_Init sets MIRROR_HORIZONTAL), but the
// vendor sample images are stored unmirrored and read normally. So primitives are drawn in a
// scratch canvas and flipped into the panel buffer, which keeps one coordinate system for
// primitives and uploaded frames.
static unsigned char scratch[FRAME_BYTES];
static unsigned char frame[FRAME_BYTES];

static uint32_t refreshes = 0;
static char line[512];
static size_t lineLen = 0;
static bool lineOverflow = false;

static uint32_t crc32_buf(const unsigned char *d, size_t n) {
  uint32_t c = 0xFFFFFFFFu;
  for (size_t i = 0; i < n; i++) {
    c ^= d[i];
    for (int k = 0; k < 8; k++) c = (c >> 1) ^ (0xEDB88320u & (uint32_t)(-(int32_t)(c & 1)));
  }
  return ~c;
}

static uint32_t count_black(const unsigned char *d) {
  uint32_t n = 0;
  for (size_t i = 0; i < FRAME_BYTES; i++) n += __builtin_popcount(d[i]);
  return n;
}

// scratch (GUI space, mirrored) -> frame (panel space)
static void commit_scratch() {
  for (int y = 0; y < EPD_HEIGHT; y++) {
    const unsigned char *src = scratch + y * 100;
    unsigned char *dst = frame + y * 100;
    for (int xb = 0; xb < 100; xb++) {
      unsigned char v = src[99 - xb];
      unsigned char r = 0;
      for (int b = 0; b < 8; b++) if (v & (1 << b)) r |= 0x80 >> b;
      dst[xb] = r;
    }
  }
}

static void canvas_white() {
  Gui_Clear(WHITE);
}

static uint32_t refresh_frame() {
  uint32_t t0 = millis();
  EPD_Init();  // re-init is required for every full refresh (and wakes the panel from deep sleep)
  EPD_WhiteScreen_ALL(frame);
  EPD_DeepSleep();
  refreshes++;
  return millis() - t0;
}

static FONT *pick_font(int size) {
  switch (size) {
    case 8: return &Font8;
    case 12: return &Font12;
    case 16: return &Font16;
    case 20: return &Font20;
    case 24: return &Font24;
  }
  return nullptr;
}

static int clampi(int v, int lo, int hi) { return v < lo ? lo : (v > hi ? hi : v); }

// Receive a 48000-byte frame, check CRC, display it.
static void receive_frame(uint32_t wantCrc) {
  Serial.println("OK READY FRAME");
  Serial.flush();
  size_t got = 0;
  uint32_t last = millis();
  while (got < FRAME_BYTES) {
    int avail = Serial.available();
    if (avail > 0) {
      int n = Serial.readBytes(frame + got, min((size_t)avail, FRAME_BYTES - got));
      got += n;
      last = millis();
    } else {
      if (millis() - last > 10000) {
        Serial.printf("ERR FRAME TIMEOUT got=%u\n", (unsigned)got);
        return;
      }
      delay(1);
    }
  }
  uint32_t c = crc32_buf(frame, FRAME_BYTES);
  if (c != wantCrc) {
    Serial.printf("ERR CRC got=%08lx want=%08lx\n", (unsigned long)c, (unsigned long)wantCrc);
    return;
  }
  uint32_t ms = refresh_frame();
  Serial.printf("OK FRAME bytes=%u crc=%08lx black=%lu ms=%lu refreshes=%lu sleeping=1\n",
                (unsigned)FRAME_BYTES, (unsigned long)c, (unsigned long)count_black(frame),
                (unsigned long)ms, (unsigned long)refreshes);
}

static void handle_line(char *s) {
  while (*s == ' ') s++;
  size_t L = strlen(s);
  while (L && (s[L - 1] == '\r' || s[L - 1] == ' ')) s[--L] = 0;
  if (L == 0 || s[0] == '#') return;

  char cmd[16] = {0};
  int n = 0;
  sscanf(s, "%15s%n", cmd, &n);
  char *rest = s + n;
  for (char *p = cmd; *p; p++) *p = toupper(*p);

  if (!strcmp(cmd, "PING")) {
    Serial.printf("OK PONG %s %d\n", FW_NAME, FW_VERSION);
  } else if (!strcmp(cmd, "INFO")) {
    Serial.printf("OK INFO fw=%s/%d w=%d h=%d frame=%u free_heap=%lu refreshes=%lu\n", FW_NAME, FW_VERSION,
                  EPD_WIDTH, EPD_HEIGHT, (unsigned)FRAME_BYTES, (unsigned long)ESP.getFreeHeap(),
                  (unsigned long)refreshes);
  } else if (!strcmp(cmd, "BEGIN")) {
    canvas_white();
    Serial.println("OK BEGIN");
  } else if (!strcmp(cmd, "TEXT")) {
    int x, y, f, k = 0;
    if (sscanf(rest, "%d %d %d%n", &x, &y, &f, &k) < 3) { Serial.println("ERR TEXT usage: TEXT x y font text"); return; }
    FONT *font = pick_font(f);
    if (!font) { Serial.println("ERR TEXT font must be 8, 12, 16, 20 or 24"); return; }
    const char *t = rest + k;
    if (*t == ' ') t++;
    Gui_Draw_Str(clampi(x, 0, 799), clampi(y, 0, 479), t, font, WHITE, BLACK);
    Serial.printf("OK TEXT x=%d y=%d font=%d len=%u\n", x, y, f, (unsigned)strlen(t));
  } else if (!strcmp(cmd, "LINE")) {
    int x1, y1, x2, y2, w = 1;
    if (sscanf(rest, "%d %d %d %d %d", &x1, &y1, &x2, &y2, &w) < 4) { Serial.println("ERR LINE usage"); return; }
    w = clampi(w, 1, 8);
    Gui_Draw_Line(clampi(x1, 0, 799), clampi(y1, 0, 479), clampi(x2, 0, 799), clampi(y2, 0, 479), BLACK,
                  (DOT_PIXEL)w, SOLID);
    Serial.println("OK LINE");
  } else if (!strcmp(cmd, "RECT")) {
    int x1, y1, x2, y2, fill = 0, w = 1;
    if (sscanf(rest, "%d %d %d %d %d %d", &x1, &y1, &x2, &y2, &fill, &w) < 4) { Serial.println("ERR RECT usage"); return; }
    Gui_Draw_Rectangle(clampi(x1, 0, 799), clampi(y1, 0, 479), clampi(x2, 0, 799), clampi(y2, 0, 479), BLACK,
                       fill ? FULL : EMPTY, (DOT_PIXEL)clampi(w, 1, 8));
    Serial.println("OK RECT");
  } else if (!strcmp(cmd, "CIRCLE")) {
    int cx, cy, r, fill = 0, w = 1;
    if (sscanf(rest, "%d %d %d %d %d", &cx, &cy, &r, &fill, &w) < 3) { Serial.println("ERR CIRCLE usage"); return; }
    Gui_Draw_Circle(clampi(cx, 0, 799), clampi(cy, 0, 479), clampi(r, 1, 480), BLACK, fill ? FULL : EMPTY,
                    (DOT_PIXEL)clampi(w, 1, 8));
    Serial.println("OK CIRCLE");
  } else if (!strcmp(cmd, "SHOW")) {
    commit_scratch();
    uint32_t ms = refresh_frame();
    Serial.printf("OK SHOW ms=%lu black=%lu crc=%08lx refreshes=%lu sleeping=1\n", (unsigned long)ms,
                  (unsigned long)count_black(frame), (unsigned long)crc32_buf(frame, FRAME_BYTES),
                  (unsigned long)refreshes);
  } else if (!strcmp(cmd, "CLEAR")) {
    canvas_white();
    memset(frame, 0x00, FRAME_BYTES);
    uint32_t ms = refresh_frame();
    Serial.printf("OK CLEAR ms=%lu refreshes=%lu sleeping=1\n", (unsigned long)ms, (unsigned long)refreshes);
  } else if (!strcmp(cmd, "DUMP")) {  // debug: send back the panel buffer (no refresh)
    Serial.printf("OK DUMP %u %08lx\n", (unsigned)FRAME_BYTES, (unsigned long)crc32_buf(frame, FRAME_BYTES));
    Serial.flush();
    for (size_t i = 0; i < FRAME_BYTES; i += 512) {
      Serial.write(frame + i, min((size_t)512, FRAME_BYTES - i));
      Serial.flush();
      delay(8);
    }
    Serial.println(); Serial.println("OK DUMP END");
  } else if (!strcmp(cmd, "FRAME")) {
    unsigned long crc = 0;
    if (sscanf(rest, "%lx", &crc) != 1) { Serial.println("ERR FRAME usage: FRAME <crc32hex>"); return; }
    receive_frame((uint32_t)crc);
  } else {
    Serial.printf("ERR UNKNOWN %s\n", cmd);
  }
}

void setup() {
  Serial.setRxBufferSize(16384);
  Serial.begin(115200);
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 3000) delay(10);
  Epd_Config_Init();  // pin modes + SPI only; does not power or refresh the panel
  Image_Init(scratch, EPD_WIDTH, EPD_HEIGHT, ROTATE_0, WHITE);
  Gui_Clear(WHITE);
  memset(frame, 0x00, FRAME_BYTES);
  Serial.printf("READY %s %d\n", FW_NAME, FW_VERSION);
}

void loop() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n') {
      if (lineOverflow) {
        Serial.println("ERR LINE TOO LONG");
        lineOverflow = false;
      } else {
        line[lineLen] = 0;
        handle_line(line);
      }
      lineLen = 0;
    } else if (lineLen < sizeof(line) - 1) {
      line[lineLen++] = c;
    } else {
      lineOverflow = true;
    }
  }
  delay(1);
}
