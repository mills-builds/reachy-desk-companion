#!/usr/bin/env python3
"""eink_host.py: send content from the Mac to the Reachy e-ink companion board over USB serial.

Talks the epd_companion protocol (see ../epd_companion.ino). Renders layouts with Pillow to an
800x480 1-bit image, packs it as 48,000 bytes (row-major, MSB first, 1 = black) and uploads it
with a CRC32 so the board can confirm it got exactly what was sent. Every upload also writes a
PNG preview of the exact bitmap sent.

Usage (from this folder):
  .venv/bin/python eink_host.py ping
  .venv/bin/python eink_host.py today [--tasks tasks.json] [--title Today] [--date "Friday, December 18"]
  .venv/bin/python eink_host.py draw duck|house [--caption "..."]
  .venv/bin/python eink_host.py image picture.png [--dither]
  .venv/bin/python eink_host.py primitives          # board draws the duck itself from LINE/CIRCLE commands
  .venv/bin/python eink_host.py clear
  add --dry-run to render previews only, without touching the board
"""
import argparse, datetime, glob, json, os, sys, time, zlib
from PIL import Image, ImageDraw, ImageFont, ImageOps

W, H = 800, 480
FRAME_BYTES = W * H // 8
PORT = os.environ.get("EINK_PORT", "")


def detect_port(explicit=""):
    """Return explicit/EINK_PORT serial path, or auto-detect a USB CDC board port."""
    port = (explicit or os.environ.get("EINK_PORT") or PORT or "").strip()
    if port:
        return port
    for pattern in ("/dev/cu.usbmodem*", "/dev/ttyACM*", "/dev/ttyUSB*"):
        matches = sorted(glob.glob(pattern))
        if matches:
            return matches[0]
    raise RuntimeError(
        "No e-ink USB serial port configured or detected. "
        "Set EINK_PORT (e.g. /dev/cu.usbmodemXXXX or /dev/ttyACM0)."
    )
HERE = os.path.dirname(os.path.abspath(__file__))
PREVIEW_DIR = os.path.normpath(os.path.join(HERE, "..", "..", "previews"))
FONT_SEARCH_DIRS = [
    os.environ.get("REACHY_EINK_FONT_DIR", ""),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts"),
    "/opt/homebrew/share/fonts",
    "/usr/local/share/fonts",
    "/usr/share/fonts/truetype/dejavu",
    "/usr/share/fonts/truetype/liberation",
    "/usr/share/fonts/TTF",
    os.path.expanduser("~/Library/Fonts"),
]


def font(kind, size):
    candidates = {
        "bold": ["Inter-Bold.ttf", "InterVariable.ttf", "Inter.ttc", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"],
        "regular": ["Inter-Regular.ttf", "InterVariable.ttf", "Inter.ttc", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"],
        "italic": ["Inter-Italic.ttf", "InterVariable-Italic.ttf", "Inter.ttc", "DejaVuSans-Oblique.ttf", "LiberationSans-Italic.ttf"],
        "hand": ["Inter-Medium.ttf", "InterVariable.ttf", "Inter.ttc", "DejaVuSans-Oblique.ttf", "LiberationSans-Italic.ttf"],
    }.get(kind, ["Inter-Regular.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"])
    for d in FONT_SEARCH_DIRS:
        if not d:
            continue
        for name in candidates:
            fp = os.path.join(d, name)
            if os.path.exists(fp):
                return ImageFont.truetype(fp, size)
    return ImageFont.load_default()


# ---------------------------------------------------------------- rendering
def render_today(tasks, title="Today", date_str=None, footer="Reachy will check these off with you"):
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)
    if date_str is None:
        date_str = datetime.date.today().strftime("%A, %B %-d")
    # Header band
    d.rectangle([0, 0, W, 96], fill=0)
    d.text((40, 14), title, font=font("bold", 56), fill=255)
    fb = font("regular", 28)
    tw = d.textlength(date_str, font=fb)
    d.text((W - 40 - tw, 40), date_str, font=fb, fill=255)
    # Tasks
    n = max(1, len(tasks))
    top, bottom = 118, 432
    row_h = min(64, (bottom - top) // n)
    size = 36 if row_h >= 56 else 30
    ft = font("regular", size)
    y = top
    for t in tasks:
        done = isinstance(t, dict) and t.get("done")
        text = t["text"] if isinstance(t, dict) else str(t)
        box = 34
        by = y + (row_h - box) // 2 - 4
        d.rounded_rectangle([44, by, 44 + box, by + box], radius=6, outline=0, width=4)
        if done:
            d.line([52, by + 18, 60, by + 26], fill=0, width=5)
            d.line([60, by + 26, 72, by + 8], fill=0, width=5)
        while d.textlength(text, font=ft) > W - 110 - 40 and size > 18:
            size -= 2
            ft = font("regular", size)
        d.text((104, y + (row_h - size) // 2 - 8), text, font=ft, fill=0)
        if done:
            ty = y + row_h // 2 - 4
            d.line([104, ty, 104 + d.textlength(text, font=ft), ty], fill=0, width=3)
        y += row_h
    # Footer
    d.line([40, 444, W - 40, 444], fill=0, width=2)
    ff = font("regular", 20)
    left = f"{sum(1 for t in tasks if isinstance(t, dict) and t.get('done'))} of {len(tasks)} done"
    d.text((40, 452), left, font=ff, fill=0)
    fw = d.textlength(footer, font=ff)
    d.text((W - 40 - fw, 452), footer, font=ff, fill=0)
    return img


def _caption(d, caption):
    if caption:
        f = font("bold", 30)
        tw = d.textlength(caption, font=f)
        d.text(((W - tw) / 2, 432), caption, font=f, fill=0)


def render_duck(caption="Hi! I'm Reachy"):
    """A friendly line-art duck: round head, beak, eye, body, wing, tail, feet, water lines."""
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)
    lw = 6
    # body
    d.ellipse([230, 190, 600, 390], outline=0, width=lw)
    # tail
    d.polygon([(575, 250), (660, 205), (612, 290)], outline=0, width=lw)
    # head
    d.ellipse([150, 60, 330, 240], outline=0, width=lw)
    # beak
    d.polygon([(160, 135), (70, 160), (160, 185)], outline=0, width=lw)
    d.line([90, 162, 158, 162], fill=0, width=3)
    # eye
    d.ellipse([222, 112, 252, 142], fill=0)
    d.ellipse([238, 118, 246, 126], fill=255)
    # wing
    d.arc([320, 230, 520, 360], start=200, end=20, fill=0, width=lw)
    d.arc([350, 250, 500, 350], start=210, end=10, fill=0, width=4)
    # feet
    for fx in (350, 450):
        d.line([fx, 386, fx - 6, 410], fill=0, width=lw)
        d.polygon([(fx - 36, 420), (fx - 6, 408), (fx + 26, 420)], outline=0, width=4)
    # water
    for i, yy in enumerate((414, 424)):
        for x0 in range(60 + i * 40, 740, 120):
            d.arc([x0, yy - 8, x0 + 60, yy + 8], start=0, end=180, fill=0, width=3)
    # little bubbles / sun
    d.ellipse([640, 50, 730, 140], outline=0, width=lw)
    for a in range(0, 360, 45):
        import math
        cx, cy = 685, 95
        r1, r2 = 56, 74
        d.line([cx + r1 * math.cos(math.radians(a)), cy + r1 * math.sin(math.radians(a)),
                cx + r2 * math.cos(math.radians(a)), cy + r2 * math.sin(math.radians(a))], fill=0, width=4)
    _caption(d, caption)
    return img


def render_house(caption="A smiley and a house"):
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)
    lw = 6
    # house
    d.rectangle([110, 200, 400, 410], outline=0, width=lw)
    d.polygon([(85, 205), (255, 70), (425, 205)], outline=0, width=lw)
    d.rectangle([225, 300, 285, 410], outline=0, width=lw)
    d.ellipse([268, 352, 278, 362], fill=0)
    d.rectangle([140, 240, 200, 290], outline=0, width=lw)
    d.line([170, 240, 170, 290], fill=0, width=3)
    d.line([140, 265, 200, 265], fill=0, width=3)
    d.rectangle([320, 110, 360, 170], outline=0, width=lw)
    # ground
    d.line([40, 410, 760, 410], fill=0, width=4)
    # smiley
    d.ellipse([480, 120, 720, 360], outline=0, width=lw)
    d.ellipse([545, 190, 570, 222], fill=0)
    d.ellipse([630, 190, 655, 222], fill=0)
    d.arc([530, 200, 670, 320], start=20, end=160, fill=0, width=lw)
    _caption(d, caption)
    return img


def render_image(path, dither=False):
    src = Image.open(path).convert("L")
    src = ImageOps.contain(src, (W, H))
    img = Image.new("L", (W, H), 255)
    img.paste(src, ((W - src.width) // 2, (H - src.height) // 2))
    if dither:
        img = img.convert("1", dither=Image.Dither.FLOYDSTEINBERG).convert("L")
    else:
        img = img.point(lambda v: 255 if v >= 128 else 0)
    return img


def pack(img):
    """Pillow image -> 48,000 bytes, MSB first, 1 = black (panel + vendor image layout)."""
    bw = img.convert("L").point(lambda v: 255 if v >= 128 else 0).convert("1", dither=Image.Dither.NONE)
    # PIL '1' pack: 1 = white. Invert so 1 = black.
    raw = bw.tobytes()
    return bytes(b ^ 0xFF for b in raw), bw


def save_preview(data, name):
    os.makedirs(PREVIEW_DIR, exist_ok=True)
    img = Image.frombytes("1", (W, H), bytes(b ^ 0xFF for b in data)).convert("L")
    p = os.path.join(PREVIEW_DIR, name + ".png")
    img.save(p)
    return p


# ---------------------------------------------------------------- serial
class Board:
    def __init__(self, port="", log=None):
        import serial
        self.s = serial.Serial()
        self.s.port = detect_port(port)
        self.s.baudrate = 115200
        self.s.timeout = 0.5
        self.s.write_timeout = 5.0
        self.s.dtr = False
        self.s.rts = False
        self.s.open()  # opening resets the C6 over native USB
        self.log = log if log is not None else []
        self._wait_ready(8)

    def _readline(self, deadline):
        buf = b""
        while time.time() < deadline:
            c = self.s.read(1)
            if not c:
                continue
            if c == b"\n":
                return buf.decode(errors="replace").strip()
            buf += c
        return None

    def _wait_ready(self, timeout):
        end = time.time() + timeout
        while time.time() < end:
            ln = self._readline(end)
            if ln is None:
                break
            self.log.append("< " + ln)
            if ln.startswith("READY epd_companion"):
                return
        # Board may already have been running; check with PING.
        self.cmd("PING", timeout=3)

    def cmd(self, line, timeout=5, until=("OK", "ERR")):
        self.log.append("> " + line)
        self.s.write((line + "\n").encode())
        self.s.flush()
        end = time.time() + timeout
        while time.time() < end:
            ln = self._readline(end)
            if ln is None:
                break
            self.log.append("< " + ln)
            if ln.startswith(until):
                return ln
        raise RuntimeError(f"no reply to {line!r}")

    def frame(self, data, timeout=40):
        assert len(data) == FRAME_BYTES, len(data)
        crc = zlib.crc32(data) & 0xFFFFFFFF
        r = self.cmd(f"FRAME {crc:08x}", until=("OK READY", "ERR"))
        if not r.startswith("OK READY"):
            raise RuntimeError(r)
        t0 = time.time()
        # Pace the upload: bursting 48 KB overflows the C6 USB CDC receive path and bytes
        # get dropped (seen: timeout at 24665 bytes). 512-byte chunks with an 8 ms pause worked.
        for i in range(0, len(data), 512):
            self.s.write(data[i:i + 512])
            self.s.flush()
            time.sleep(0.008)
        self.log.append(f"> [{len(data)} bytes, crc {crc:08x}]")
        end = time.time() + timeout
        while time.time() < end:
            ln = self._readline(end)
            if ln is None:
                break
            self.log.append("< " + ln)
            if ln.startswith(("OK FRAME", "ERR")):
                self.log.append(f"# upload+refresh took {time.time() - t0:.1f}s")
                return ln, crc
        raise RuntimeError("no reply after frame upload")

    def close(self):
        self.s.close()


# ---------------------------------------------------------------- duck as board primitives
def duck_primitives():
    """Same duck, expressed as firmware drawing commands (uses the vendor GUI on the board)."""
    import math
    c = ["BEGIN"]
    def ell(cx, cy, rx, ry, n=48):
        pts = [(cx + rx * math.cos(2 * math.pi * i / n), cy + ry * math.sin(2 * math.pi * i / n)) for i in range(n + 1)]
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            c.append(f"LINE {int(x1)} {int(y1)} {int(x2)} {int(y2)} 3")
    ell(415, 290, 185, 100)
    ell(240, 150, 90, 90)
    c += ["CIRCLE 237 127 15 1 1", "LINE 160 135 70 160 3", "LINE 70 160 160 185 3",
          "LINE 575 250 660 205 3", "LINE 660 205 612 290 3", "LINE 575 250 612 290 3",
          "CIRCLE 685 95 45 0 3", "TEXT 270 436 24 Hi! I'm Reachy", "SHOW"]
    return c


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["ping", "today", "draw", "image", "primitives", "clear"])
    ap.add_argument("arg", nargs="?")
    ap.add_argument("--tasks")
    ap.add_argument("--title", default="Today")
    ap.add_argument("--date")
    ap.add_argument("--caption")
    ap.add_argument("--dither", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--port", default=PORT)
    a = ap.parse_args()

    data, name = None, None
    if a.action == "today":
        src_path = a.tasks
        if not src_path:
            for cand in (
                os.path.join(HERE, "tasks.json"),
                os.environ.get("EINK_STATE", os.path.join(HERE, "state", "screen_state.json")),
                os.path.join(HERE, "state.example", "screen_state.example.json"),
            ):
                if cand and os.path.exists(cand):
                    src_path = cand
                    break
        if not src_path:
            raise FileNotFoundError("No tasks file found; pass --tasks <file.json>")
        with open(src_path) as f:
            tasks = json.load(f)
        if isinstance(tasks, dict):
            if "today" in tasks and isinstance(tasks["today"], dict):
                tasks = tasks["today"]
            a.title = tasks.get("title", a.title)
            a.date = a.date or tasks.get("date")
            tasks = tasks.get("tasks", tasks.get("items", []))
        data, _ = pack(render_today(tasks, a.title, a.date))
        name = "today_list"
    elif a.action == "draw":
        kind = a.arg or "duck"
        img = render_duck(a.caption if a.caption is not None else "Hi! I'm Reachy") if kind == "duck" \
            else render_house(a.caption if a.caption is not None else "A smiley and a house")
        data, _ = pack(img)
        name = f"drawing_{kind}"
    elif a.action == "image":
        data, _ = pack(render_image(a.arg, a.dither))
        name = "image_" + os.path.splitext(os.path.basename(a.arg))[0]
    if data is not None:
        print("preview:", save_preview(data, name))
    if a.dry_run:
        return

    failed = False
    b = Board(a.port)
    try:
        if a.action == "ping":
            r = b.cmd("INFO")
            failed = not r.startswith("OK")
        elif a.action == "clear":
            r = b.cmd("CLEAR", timeout=30)
            failed = not r.startswith("OK")
        elif a.action == "primitives":
            for c in duck_primitives():
                r = b.cmd(c, timeout=30)
                if not r.startswith("OK"):
                    print("FAILED:", r)
                    failed = True
                    break
        else:
            r, crc = b.frame(data)
            if not r.startswith("OK FRAME") or f"crc={crc:08x}" not in r:
                print("FAILED:", r)
                failed = True
    finally:
        b.close()
        print("\n".join(b.log))
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
