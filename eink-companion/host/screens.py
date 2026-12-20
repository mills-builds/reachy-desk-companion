#!/usr/bin/env python3
"""screens.py: host-side layout renderers for the Reachy e-ink companion (800x480, 1-bit).

Every renderer returns a Pillow "L" image (white background, black ink). eink_host.pack() turns it
into the 48,000-byte panel frame. Nothing here talks to the panel.
"""
import datetime, math, os, textwrap
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps, ImageFilter

W, H = 800, 480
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


def _find_font(candidates):
    for d in FONT_SEARCH_DIRS:
        if not d:
            continue
        for name in candidates:
            p = os.path.join(d, name)
            if os.path.exists(p):
                return p
    return None


def font(kind, size):
    candidates = {
        "bold": ["Inter-Bold.ttf", "InterVariable.ttf", "Inter.ttc", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"],
        "regular": ["Inter-Regular.ttf", "InterVariable.ttf", "Inter.ttc", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"],
        "italic": ["Inter-Italic.ttf", "InterVariable-Italic.ttf", "Inter.ttc", "DejaVuSans-Oblique.ttf", "LiberationSans-Italic.ttf"],
        "hand": ["Inter-Medium.ttf", "InterVariable.ttf", "Inter.ttc", "DejaVuSans-Oblique.ttf", "LiberationSans-Italic.ttf"],
    }[kind]
    p = _find_font(candidates)
    if p:
        return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def canvas():
    img = Image.new("L", (W, H), 255)
    return img, ImageDraw.Draw(img)


def header(d, title, right="", h=84):
    d.rectangle([0, 0, W, h], fill=0)
    size = 50
    f = font("bold", size)
    while d.textlength(title, font=f) > (W - 80 - (d.textlength(right, font=font("regular", 26)) + 30 if right else 0)) and size > 26:
        size -= 2
        f = font("bold", size)
    d.text((36, (h - size) // 2 - 8), title, font=f, fill=255)
    if right:
        fr = font("regular", 26)
        d.text((W - 36 - d.textlength(right, font=fr), (h - 26) // 2 - 2), right, font=fr, fill=255)


def footer(d, left="", right="", y=446):
    d.line([36, y - 6, W - 36, y - 6], fill=0, width=2)
    f = font("regular", 19)
    if left:
        d.text((36, y), left, font=f, fill=0)
    if right:
        d.text((W - 36 - d.textlength(right, font=f), y), right, font=f, fill=0)


def wrap(d, text, f, width):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=f) <= width:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def checkbox(d, x, y, size=32, done=False, w=4):
    d.rounded_rectangle([x, y, x + size, y + size], radius=6, outline=0, width=w)
    if done:
        d.line([x + 7, y + size * 0.55, x + size * 0.42, y + size - 8], fill=0, width=5)
        d.line([x + size * 0.42, y + size - 8, x + size - 6, y + 7], fill=0, width=5)


def _items(items):
    out = []
    for t in items:
        if isinstance(t, dict):
            out.append((str(t.get("text", "")), bool(t.get("done"))))
        else:
            out.append((str(t), False))
    return out


def checklist(d, items, top, bottom, x_box=44, numbered=False, max_row=64, size=36):
    items = _items(items)
    avail_h = max(32, bottom - top)
    min_row = 32
    max_visible = max(1, avail_h // min_row)
    overflow = 0
    if len(items) > max_visible:
        overflow = len(items) - max(1, max_visible - 1)
        items = items[: max(1, max_visible - 1)]
    n = max(1, len(items) + (1 if overflow else 0))
    row_h = max(min_row, min(max_row, avail_h // n))
    size = max(14, min(size, row_h - 16))
    y = top
    for i, (text, done) in enumerate(items):
        ft = font("regular", size)
        if numbered:
            fn = font("bold", size)
            d.text((x_box, y + (row_h - size) // 2 - 6), f"{i + 1}.", font=fn, fill=0)
            tx = x_box + 52
        else:
            box = max(14, min(34, row_h - 14))
            checkbox(d, x_box, y + (row_h - box) // 2 - 4, box, done)
            tx = x_box + 60
        avail = W - tx - 36
        s = size
        while d.textlength(text, font=ft) > avail and s > 16:
            s -= 2
            ft = font("regular", s)
        if d.textlength(text, font=ft) > avail:  # still too long: wrap to two lines
            ls = wrap(d, text, ft, avail)[:2]
            for j, ln in enumerate(ls):
                d.text((tx, y + j * (s + 4) - 2), ln, font=ft, fill=0)
        else:
            ty = y + (row_h - s) // 2 - 8
            d.text((tx, ty), text, font=ft, fill=0)
            if done:
                my = ty + s * 0.62
                d.line([tx, my, tx + d.textlength(text, font=ft), my], fill=0, width=3)
        y += row_h
    if overflow:
        fo = font("italic", max(14, min(22, size)))
        d.text((x_box + 60, y + 2), f"+ {overflow} more...", font=fo, fill=0)
        y += row_h
    return y


# ------------------------------------------------------------------ 1. today list
def today_list(tasks, title="Today", date_str=None, footer_right="Say \"check off\" when one is done"):
    img, d = canvas()
    if date_str is None:
        date_str = datetime.date.today().strftime("%A, %B %-d")
    header(d, title, date_str, h=96)
    checklist(d, tasks, 118, 432)
    items = _items(tasks)
    footer(d, f"{sum(1 for _, dn in items if dn)} of {len(items)} done", footer_right)
    return img


# ------------------------------------------------------------------ 2. drawings
def _caption(d, caption):
    if caption:
        f = font("bold", 30)
        d.text(((W - d.textlength(caption, font=f)) / 2, 432), caption, font=f, fill=0)


def duck_strokes():
    """The duck as an ordered list of strokes; each stroke is a dict drawn by _stroke()."""
    S = []
    S.append({"ellipse": [230, 190, 600, 390], "w": 6})                       # body
    S.append({"poly": [(575, 250), (660, 205), (612, 290)], "w": 6})          # tail
    S.append({"ellipse": [150, 60, 330, 240], "w": 6})                        # head
    S.append({"poly": [(160, 135), (70, 160), (160, 185)], "w": 6})           # beak
    S.append({"line": [90, 162, 158, 162], "w": 3})
    S.append({"ellipse": [222, 112, 252, 142], "fill": True})                 # eye
    S.append({"ellipse": [238, 118, 246, 126], "fill": True, "white": True})
    S.append({"arc": [320, 230, 520, 360, 200, 380], "w": 6})                 # wing
    S.append({"arc": [350, 250, 500, 350, 210, 370], "w": 4})
    for fx in (350, 450):                                                     # feet
        S.append({"line": [fx, 386, fx - 6, 410], "w": 6})
        S.append({"poly": [(fx - 36, 420), (fx - 6, 408), (fx + 26, 420)], "w": 4})
    for i, yy in enumerate((414, 424)):                                       # water
        for x0 in range(60 + i * 40, 740, 120):
            S.append({"arc": [x0, yy - 8, x0 + 60, yy + 8, 0, 180], "w": 3})
    S.append({"ellipse": [640, 50, 730, 140], "w": 6})                        # sun
    for a in range(0, 360, 45):
        cx, cy = 685, 95
        S.append({"line": [cx + 56 * math.cos(math.radians(a)), cy + 56 * math.sin(math.radians(a)),
                           cx + 74 * math.cos(math.radians(a)), cy + 74 * math.sin(math.radians(a))], "w": 4})
    return S


def _stroke(d, s):
    col = 255 if s.get("white") else 0
    w = s.get("w", 5)
    if "ellipse" in s:
        if s.get("fill"):
            d.ellipse(s["ellipse"], fill=col)
        else:
            d.ellipse(s["ellipse"], outline=col, width=w)
    elif "poly" in s:
        pts = list(s["poly"]) + [s["poly"][0]]
        d.line(pts, fill=col, width=w, joint="curve")
    elif "line" in s:
        d.line(s["line"], fill=col, width=w)
    elif "arc" in s:
        x1, y1, x2, y2, a, b = s["arc"]
        d.arc([x1, y1, x2, y2], start=a, end=b, fill=col, width=w)


def drawing_duck(caption="Hi! I'm Reachy", strokes=None):
    img, d = canvas()
    S = duck_strokes()
    for s in S[: len(S) if strokes is None else strokes]:
        _stroke(d, s)
    if strokes is None or strokes >= len(S):
        _caption(d, caption)
    return img


def drawing_house(caption="A smiley and a house"):
    img, d = canvas()
    lw = 6
    d.rectangle([110, 200, 400, 410], outline=0, width=lw)
    d.line([(85, 205), (255, 70), (425, 205), (85, 205)], fill=0, width=lw, joint="curve")
    d.rectangle([225, 300, 285, 410], outline=0, width=lw)
    d.ellipse([268, 352, 278, 362], fill=0)
    d.rectangle([140, 240, 200, 290], outline=0, width=lw)
    d.line([170, 240, 170, 290], fill=0, width=3)
    d.line([140, 265, 200, 265], fill=0, width=3)
    d.rectangle([320, 110, 360, 170], outline=0, width=lw)
    d.line([40, 410, 760, 410], fill=0, width=4)
    d.ellipse([480, 120, 720, 360], outline=0, width=lw)
    d.ellipse([545, 190, 570, 222], fill=0)
    d.ellipse([630, 190, 655, 222], fill=0)
    d.arc([530, 200, 670, 320], start=20, end=160, fill=0, width=lw)
    _caption(d, caption)
    return img


def drawing_text_card(subject):
    """Fallback when we have no line art for the requested subject."""
    img, d = canvas()
    d.rounded_rectangle([30, 30, W - 30, H - 30], radius=24, outline=0, width=5)
    f = font("hand", 64)
    lines = wrap(d, subject, f, W - 140)
    y = 150
    for ln in lines[:3]:
        d.text(((W - d.textlength(ln, font=f)) / 2, y), ln, font=f, fill=0)
        y += 80
    fs = font("regular", 22)
    msg = "I don't have a drawing for that yet"
    d.text(((W - d.textlength(msg, font=fs)) / 2, 400), msg, font=fs, fill=0)
    return img


# ------------------------------------------------------------------ 3. build step
def build_step(step, total, guide_title="Workbench steps"):
    """One build step. The body text shrinks (24 -> 15 px) until the whole step fits, so long steps
    are not cut off; only if even 15 px cannot fit is the text trimmed."""
    img, d = canvas()
    seq = step.get("seq")
    header(d, f"Step {seq} of {total}" if seq else "Notes", guide_title, h=80)
    y0 = 98
    fc = font("regular", 20)
    chap = f"Chapter {step['chapter']}: {step['chapter_title']}"
    tsize = 36
    ft = font("bold", tsize)
    while d.textlength(step["title"], font=ft) > W - 72 and tsize > 26:
        tsize -= 2
        ft = font("bold", tsize)
    tlines = wrap(d, step["title"], ft, W - 72)[:2]
    say = step.get("say") or ""
    bottom = 432
    chosen = None
    for size in (24, 22, 21, 20, 19, 18, 17, 16, 15):
        fs = font("regular", size)
        lines = wrap(d, say, fs, W - 72)
        lh = size + 7
        top = y0 + 32 + len(tlines) * (tsize + 8) + 6
        if top + len(lines) * lh <= bottom:
            chosen = (fs, lines, lh, top)
            break
    if chosen is None:
        fs = font("regular", 15)
        lh = 22
        top = y0 + 32 + len(tlines) * (tsize + 8) + 6
        lines = wrap(d, say, fs, W - 72)
        n = max(1, (bottom - top) // lh)
        lines = lines[:n]
        lines[-1] = lines[-1].rstrip(".,") + " ..."
        chosen = (fs, lines, lh, top)
    fs, lines, lh, _ = chosen
    y = y0
    d.text((36, y), chap, font=fc, fill=0)
    y += 32
    for ln in tlines:
        d.text((36, y), ln, font=ft, fill=0)
        y += tsize + 8
    y += 6
    for ln in lines:
        d.text((36, y), ln, font=fs, fill=0)
        y += lh
    parts = step.get("parts") or []
    right = 'Say "next step"'
    left = ""
    if parts:
        f19 = font("regular", 19)
        avail = W - 72 - d.textlength(right, font=f19) - 30
        left = "Parts: "
        for j, p in enumerate(parts):
            cand = left + (", " if j else "") + p
            if d.textlength(cand, font=f19) > avail:
                left = (left.rstrip(", ") + ", ...") if j else ""
                break
            left = cand
    footer(d, left, right)
    return img


# ------------------------------------------------------------------ 4. shopping list
def shopping_list(items, title="Shopping list", store="Hardware Store"):
    img, d = canvas()
    header(d, title, store)
    checklist(d, items, 104, 436, max_row=52, size=32)
    items_ = _items(items)
    footer(d, f"{sum(1 for _, dn in items_ if not dn)} to get", "Stays up until cleared")
    return img


# ------------------------------------------------------------------ 5. message board
def message_board(notes, title="Message board"):
    img, d = canvas()
    header(d, title, f"{len(notes)} note" + ("" if len(notes) == 1 else "s"))
    y = 104
    for n in notes[:3]:
        text = n["text"] if isinstance(n, dict) else str(n)
        who = n.get("from", "") if isinstance(n, dict) else ""
        when = n.get("when", "") if isinstance(n, dict) else ""
        fh = font("hand", 40)
        lines = wrap(d, text, fh, W - 150)[:2]
        box_h = 22 + len(lines) * 48 + 30
        d.rounded_rectangle([36, y, W - 36, y + box_h], radius=14, outline=0, width=3)
        d.ellipse([62, y + 16, 78, y + 32], fill=0)  # pin
        yy = y + 12
        for ln in lines:
            d.text((100, yy), ln, font=fh, fill=0)
            yy += 48
        meta = "  ".join(x for x in [f"- {who}" if who else "", when] if x)
        fm = font("italic", 20)
        d.text((W - 56 - d.textlength(meta, font=fm), yy), meta, font=fm, fill=0)
        y += box_h + 10
        if y > 380:
            break
    footer(d, "Leave a note: \"use your screen to post a note\"", "Stays until cleared")
    return img


# ------------------------------------------------------------------ 6. timers / reminders
def timers(timers_, reminders=None, now=None):
    img, d = canvas()
    now = now or datetime.datetime.now()
    header(d, "Timers", now.strftime("%-I:%M %p"))
    y = 104
    if timers_:
        t = timers_[0]
        big = font("bold", 120)
        txt = t["remaining"]
        d.text(((W - d.textlength(txt, font=big)) / 2, y - 10), txt, font=big, fill=0)
        fl = font("regular", 32)
        lab = t.get("label", "Timer") + (f"  (ends {t['ends']})" if t.get("ends") else "")
        d.text(((W - d.textlength(lab, font=fl)) / 2, y + 140), lab, font=fl, fill=0)
        y += 186
        if len(timers_) > 1:
            fs = font("regular", 24)
            others = "   |   ".join(f"{o.get('label', 'Timer')}: {o['remaining']}" for o in timers_[1:3])
            d.text(((W - d.textlength(others, font=fs)) / 2, y), others, font=fs, fill=0)
            y += 34
    else:
        d.text((36, y), "No timers running", font=font("regular", 34), fill=0)
        y += 60
    if reminders:
        d.line([36, y, W - 36, y], fill=0, width=2)
        y += 12
        fr = font("regular", 28)
        for r in reminders[:3]:
            text = r["text"] if isinstance(r, dict) else str(r)
            at = r.get("at", "") if isinstance(r, dict) else ""
            d.ellipse([44, y + 10, 60, y + 26], outline=0, width=3)
            d.text((76, y), (f"{at}   " if at else "") + text, font=fr, fill=0)
            y += 40
    footer(d, "Static e-ink snapshot — updates on timer start, cancel, or finish")
    return img


# ------------------------------------------------------------------ 7. day at a glance
def day_glance(date_str, weather, events, tasks):
    img, d = canvas()
    header(d, date_str, "", h=80)
    # left column: weather
    d.line([330, 100, 330, 440], fill=0, width=2)
    fb = font("bold", 84)
    d.text((36, 104), weather["temp"], font=fb, fill=0)
    d.text((36, 206), weather["cond"], font=font("regular", 30), fill=0)
    fm = font("regular", 24)
    d.text((36, 252), f"High {weather['high']}   Low {weather['low']}", font=fm, fill=0)
    d.text((36, 286), f"Rain {weather['rain']}", font=fm, fill=0)
    # simple sun / cloud icon
    cx, cy = 250, 140
    if "cloud" in weather["cond"].lower() or "rain" in weather["cond"].lower():
        d.ellipse([cx - 50, cy - 10, cx + 10, cy + 40], outline=0, width=4)
        d.ellipse([cx - 20, cy - 35, cx + 40, cy + 25], outline=0, width=4)
        d.line([cx - 45, cy + 40, cx + 40, cy + 40], fill=0, width=4)
    else:
        d.ellipse([cx - 26, cy - 26, cx + 26, cy + 26], outline=0, width=4)
        for a in range(0, 360, 45):
            d.line([cx + 34 * math.cos(math.radians(a)), cy + 34 * math.sin(math.radians(a)),
                    cx + 48 * math.cos(math.radians(a)), cy + 48 * math.sin(math.radians(a))], fill=0, width=4)
    # right column
    x = 356
    fh = font("bold", 28)
    d.text((x, 98), "Calendar", font=fh, fill=0)
    y = 138
    fe = font("regular", 24)
    if events:
        for e in events[:4]:
            d.text((x, y), f"{e['time']}  {e['title']}"[:40], font=fe, fill=0)
            y += 34
    else:
        d.text((x, y), weather.get("cal_note", "No calendar connected"), font=font("italic", 24), fill=0)
        y += 34
    y += 10
    d.line([x, y, W - 36, y], fill=0, width=2)
    y += 12
    d.text((x, y), "Today's list", font=fh, fill=0)
    y += 42
    for text, done in _items(tasks)[:5]:
        checkbox(d, x, y + 2, 24, done, w=3)
        size = 24
        ft = font("regular", size)
        t = text
        while d.textlength(t, font=ft) > W - 36 - (x + 36) and size > 18:
            size -= 1
            ft = font("regular", size)
        while d.textlength(t, font=ft) > W - 36 - (x + 36) and len(t) > 4:
            t = t[:-2]
        if t != text:
            t = t.rstrip() + "..."
        d.text((x + 36, y), t, font=ft, fill=0)
        y += 36
    return img


# ------------------------------------------------------------------ 9. flashcards
def flashcard(card, answer=False, index=None, total=None):
    img, d = canvas()
    right = f"{index} of {total}" if index and total else ""
    header(d, "Flashcards", right, h=72)
    # picture
    art = card.get("art")
    cx, cy = W // 2, 215
    if art == "duck":
        d.ellipse([cx - 150, cy - 30, cx + 130, cy + 110], outline=0, width=6)
        d.polygon([(cx + 110, cy), (cx + 180, cy - 30), (cx + 140, cy + 20)], outline=0, width=6)
        d.ellipse([cx - 210, cy - 120, cx - 80, cy + 10], outline=0, width=6)
        d.polygon([(cx - 205, cy - 65), (cx - 270, cy - 50), (cx - 205, cy - 35)], outline=0, width=6)
        d.ellipse([cx - 160, cy - 85, cx - 140, cy - 65], fill=0)
        d.arc([cx - 90, cy - 10, cx + 60, cy + 80], start=200, end=380, fill=0, width=5)
    elif art == "house":
        d.rectangle([cx - 120, cy - 20, cx + 120, cy + 110], outline=0, width=6)
        d.polygon([(cx - 145, cy - 15), (cx, cy - 120), (cx + 145, cy - 15)], outline=0, width=6)
        d.rectangle([cx - 25, cy + 30, cx + 25, cy + 110], outline=0, width=6)
        d.rectangle([cx - 95, cy + 10, cx - 45, cy + 55], outline=0, width=5)
        d.rectangle([cx + 45, cy + 10, cx + 95, cy + 55], outline=0, width=5)
    elif art == "letter":
        pass
    if card.get("big"):
        f = font("bold", 230)
        d.text(((W - d.textlength(card["big"], font=f)) / 2, 100), card["big"], font=f, fill=0)
    fw = font("bold", 64)
    word = card["answer"] if answer else card.get("prompt", "")
    if word:
        d.text(((W - d.textlength(word, font=fw)) / 2, 350), word, font=fw, fill=0)
    footer(d, "Answer shown" if answer else "What is it?  Say the answer", "\"next card\"")
    return img


# ------------------------------------------------------------------ 10. picture story
def story_scene(scene, n, total, title):
    img = drawing_for(scene["art"])
    d = ImageDraw.Draw(img)
    d.rectangle([0, 396, W, H], fill=255)
    d.line([0, 396, W, 396], fill=0, width=3)
    f = font("regular", 26)
    lines = wrap(d, scene["text"], f, W - 60)[:2]
    y = 406
    for ln in lines:
        d.text((30, y), ln, font=f, fill=0)
        y += 34
    fs = font("bold", 18)
    tag = f"{title}   {n}/{total}"
    d.rectangle([0, 0, d.textlength(tag, font=fs) + 28, 32], fill=255)
    d.text((14, 5), tag, font=fs, fill=0)
    return img


def drawing_for(name):
    name = (name or "").lower()
    if "duck" in name:
        return drawing_duck(caption="")
    if "house" in name or "smiley" in name:
        return drawing_house(caption="")
    if "boat" in name:
        return drawing_boat()
    # Any other subject: generated line art (cached per subject). Added Dec 18, 2026.
    try:
        import drawing_gen
        img = drawing_gen.generate(name)
    except Exception:  # noqa: BLE001
        img = None
    if img is not None:
        return img
    return drawing_text_card(name)


def drawing_boat():
    img, d = canvas()
    lw = 6
    d.polygon([(220, 280), (580, 280), (520, 360), (280, 360)], outline=0, width=lw)
    d.line([400, 280, 400, 90], fill=0, width=lw)
    d.polygon([(410, 100), (530, 260), (410, 260)], outline=0, width=lw)
    d.polygon([(390, 120), (290, 260), (390, 260)], outline=0, width=lw)
    for i, yy in enumerate((372, 384)):
        for x0 in range(60 + i * 40, 740, 120):
            d.arc([x0, yy - 8, x0 + 60, yy + 8], start=0, end=180, fill=0, width=3)
    d.ellipse([80, 50, 160, 130], outline=0, width=lw)
    return img


# ------------------------------------------------------------------ 11. portrait
def steps_card(title, steps, subtitle="Steps"):
    """Non-destructive numbered procedure view (used by show_steps / think_hard)."""
    img, d = canvas()
    header(d, title or "Steps", subtitle, h=88)
    clean_steps = [str(s).strip() for s in (steps or []) if str(s).strip()]
    if clean_steps:
        checklist(d, clean_steps, 108, 434, numbered=True, max_row=56, size=28)
    else:
        d.text((44, 150), "No steps provided.", font=font("regular", 30), fill=0)
    footer(d, f"{len(clean_steps)} step{'s' if len(clean_steps) != 1 else ''}", "Reachy guide")
    return img


def portrait_fallback(caption="Reachy, in e-ink"):
    """Built-in vector Reachy self-portrait when no portrait_src.png asset is present."""
    img, d = canvas()
    cx, cy = W // 2, 225
    # antennas
    d.line([cx - 55, cy - 85, cx - 95, cy - 165], fill=0, width=7)
    d.line([cx + 55, cy - 85, cx + 95, cy - 165], fill=0, width=7)
    d.ellipse([cx - 108, cy - 178, cx - 82, cy - 152], fill=0)
    d.ellipse([cx + 82, cy - 178, cx + 108, cy - 152], fill=0)
    # head
    d.rounded_rectangle([cx - 135, cy - 95, cx + 135, cy + 55], radius=45, outline=0, width=7)
    # eyes
    d.ellipse([cx - 88, cy - 58, cx - 18, cy + 12], outline=0, width=6)
    d.ellipse([cx + 18, cy - 58, cx + 88, cy + 12], outline=0, width=6)
    d.ellipse([cx - 63, cy - 33, cx - 43, cy - 13], fill=0)
    d.ellipse([cx + 43, cy - 33, cx + 63, cy - 13], fill=0)
    # neck + body
    d.rectangle([cx - 28, cy + 55, cx + 28, cy + 92], outline=0, width=6)
    d.rounded_rectangle([cx - 90, cy + 92, cx + 90, cy + 185], radius=36, outline=0, width=7)
    _caption(d, caption)
    return img


def portrait(path, caption="Reachy, in e-ink", mode="dither"):
    src = Image.open(path).convert("L")
    # crop to the 800:480 aspect around the subject, then fit
    target = W / (H - 44)
    sw, sh = src.size
    if sw / sh < target:  # tall photo: crop vertically around the upper-middle
        nh = int(sw / target)
        top = int((sh - nh) * 0.30)
        src = src.crop((0, top, sw, top + nh))
    else:
        nw = int(sh * target)
        left = (sw - nw) // 2
        src = src.crop((left, 0, left + nw, sh))
    src = src.resize((W, H - 44), Image.LANCZOS)
    # Mild shadow/midtone lift for backlit live camera portraits without washing out highlights or blacks
    src = ImageOps.autocontrast(src, cutoff=(1, 3))
    gamma_lut = [min(255, max(0, int(round(((i / 255.0) ** 0.84) * 255.0)))) for i in range(256)]
    src = src.point(gamma_lut)
    src = ImageEnhance.Contrast(src).enhance(1.08)
    if mode == "dither":
        bw = src.convert("1", dither=Image.Dither.FLOYDSTEINBERG).convert("L")
    elif mode == "sketch":
        edges = src.filter(ImageFilter.FIND_EDGES).point(lambda v: 0 if v > 28 else 255)
        bw = edges
    else:
        bw = src.point(lambda v: 255 if v >= 128 else 0)
    img = Image.new("L", (W, H), 255)
    img.paste(bw, (0, 0))
    d = ImageDraw.Draw(img)
    d.line([0, H - 42, W, H - 42], fill=0, width=2)
    f = font("bold", 24)
    d.text(((W - d.textlength(caption, font=f)) / 2, H - 36), caption, font=f, fill=0)
    return img


# ------------------------------------------------------------------ 12. idle
def idle_clock(now=None, quote=None, doodle=True):
    img, d = canvas()
    now = now or datetime.datetime.now()
    ft = font("bold", 170)
    t = now.strftime("%-I:%M")
    d.text(((W - d.textlength(t, font=ft)) / 2, 40 if quote else 70), t, font=ft, fill=0)
    fd = font("regular", 36)
    ds = now.strftime("%A, %B %-d")
    d.text(((W - d.textlength(ds, font=fd)) / 2, 240 if quote else 280), ds, font=fd, fill=0)
    if quote:
        fq = font("italic", 28)
        y = 320
        for ln in wrap(d, quote, fq, W - 160)[:2]:
            d.text(((W - d.textlength(ln, font=fq)) / 2, y), ln, font=fq, fill=0)
            y += 38
    if doodle:  # small duck doodle in the corner
        small = drawing_duck(caption="").resize((160, 96), Image.LANCZOS).point(lambda v: 255 if v > 150 else 0)
        img.paste(small, (W - 180, H - 104))
    return img


def clear_screen(message=None):
    img, d = canvas()
    if message:
        f = font("regular", 28)
        d.text(((W - d.textlength(message, font=f)) / 2, H - 60), message, font=f, fill=0)
    return img
