"""drawing_gen.py: hand-drawn ink sketches of any subject for the Reachy e-ink panel (updated Dec 18, 2026).

"draw X" for a subject without built-in art asks an image model for a loose, personal fountain-pen
ink sketch, then converts it to 1-bit 800x480 e-ink art while preserving fine strokes and hatching.
Results are cached per subject in state/drawing_cache/, so asking for the same subject again is instant.

Generation order:
  1. Google Gemini image model directly, if GEMINI_API_KEY is in the environment
     or in ~/.config/reachy-eink/gemini.env (the paid Gemini key; read at call time, never logged).
  2. The same Gemini image model through OpenRouter, if OPENROUTER_API_KEY is in the environment
     or in ~/.config/reachy-eink/openrouter.env (read at call time, never logged or printed).
Keys are used by name only and never written anywhere.
"""
import base64, io, json, os, re, time, urllib.request, urllib.error
from PIL import Image, ImageFilter, ImageOps

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(HERE, "state", "drawing_cache")
LOG_PATH = os.path.normpath(os.path.join(HERE, "..", "..", "logs", "drawing_gen.log"))
W, H = 800, 480
GEMINI_MODEL = "gemini-3.1-flash-lite-image"
OPENROUTER_MODEL = "google/gemini-3.1-flash-lite-image"
TIMEOUT_S = 35


def _log(msg):
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def normalize(subject):
    s = (subject or "").lower().strip()
    s = re.sub(r"[.!?]+$", "", s).strip()
    s = re.sub(r"^(?:a|an|the|some)\s+", "", s)
    s = re.sub(r"\s+(?:please|for me|on the screen|on your screen)$", "", s).strip()
    return s or "picture"


def _slug(s):
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")[:80] or "picture"


def _prompt(subject):
    return (
        f"An original, loose hand-drawn fountain pen ink sketch of a {subject} on pure white sketchbook paper, "
        f"in the expressive personal style of a classic storybook illustrator (like Quentin Blake or E.H. Shepard). "
        f"Quick, lively, uneven black ink strokes with natural pen pressure variation, occasional double-sketched "
        f"construction lines and tiny overshot corners, loose diagonal cross-hatching for subtle shading and texture, "
        f"and a charming, slightly quirky pose full of personality. Pure white unlined paper background, black ink "
        f"only, no color, no gray wash, no solid filled black blocks, no clip art, no smooth vector outlines, "
        f"no coloring-book style, no text, no letters, no border, no frame, no signature. The whole {subject} is "
        f"comfortably centered in a wide landscape composition with generous white space around it."
    )


def _openrouter_key():
    k = os.environ.get("OPENROUTER_API_KEY")
    if k:
        return k
    p = os.path.expanduser("~/.config/reachy-eink/openrouter.env")
    try:
        for ln in open(p):
            ln = ln.strip()
            if ln.startswith("export "):
                ln = ln[7:].strip()
            if ln.startswith("OPENROUTER_API_KEY="):
                return ln.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def _post(url, body, headers):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return json.load(r)


def _gemini_key():
    k = os.environ.get("GEMINI_API_KEY")
    if k:
        return k
    p = os.path.expanduser("~/.config/reachy-eink/gemini.env")
    try:
        for ln in open(p):
            ln = ln.strip()
            if ln.startswith("export "):
                ln = ln[7:].strip()
            if ln.startswith("GEMINI_API_KEY="):
                return ln.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def _gen_gemini(subject):
    key = _gemini_key()
    if not key:
        return None
    body = {"contents": [{"parts": [{"text": _prompt(subject)}]}],
            "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": "16:9"}}}
    r = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent", body,
              {"x-goog-api-key": key})
    for c in r.get("candidates", []):
        for p in c.get("content", {}).get("parts", []):
            if "inlineData" in p:
                return base64.b64decode(p["inlineData"]["data"])
    return None


def _gen_openrouter(subject):
    key = _openrouter_key()
    if not key:
        return None
    body = {"model": OPENROUTER_MODEL, "messages": [{"role": "user", "content": _prompt(subject)}],
            "modalities": ["image", "text"], "image_config": {"aspect_ratio": "16:9"}}
    r = _post("https://openrouter.ai/api/v1/chat/completions", body, {"Authorization": "Bearer " + key})
    imgs = (r.get("choices") or [{}])[0].get("message", {}).get("images") or []
    if not imgs:
        return None
    url = imgs[0]["image_url"]["url"]
    return base64.b64decode(url.split(",", 1)[1])


def to_lineart(src, margin=24):
    """Generated sketch -> 800x480 1-bit ('L' with only 0/255) preserving hand-drawn pen strokes and hatching."""
    g = src.convert("L")
    # Lift near-white paper tone (85th percentile) to pure white so background stays spotless.
    hist = g.histogram()
    total = sum(hist)
    acc = 0
    bg = 255
    for v in range(256):
        acc += hist[v]
        if acc >= total * 0.85:
            bg = v
            break
    if 160 < bg < 255:
        g = g.point(lambda v: min(255, int(v * 255 / bg)))

    # Compute content bounding box on a speck-filtered mask so a stray 1px dot does not skew centering.
    mask = g.point(lambda v: 0 if v < 215 else 255).filter(ImageFilter.MaxFilter(3))
    bbox = ImageOps.invert(mask).getbbox()
    if not bbox:
        bbox = ImageOps.invert(g.point(lambda v: 0 if v < 215 else 255)).getbbox()
    if bbox:
        pad = 14
        x0 = max(0, bbox[0] - pad)
        y0 = max(0, bbox[1] - pad)
        x1 = min(g.width, bbox[2] + pad)
        y1 = min(g.height, bbox[3] + pad)
        g = g.crop((x0, y0, x1, y1))

    # Resize in grayscale first so fine strokes and cross-hatching do not get bloated by MinFilter.
    tw, th = W - 2 * margin, H - 2 * margin
    s = min(tw / g.width, th / g.height)
    nw, nh = max(1, int(g.width * s)), max(1, int(g.height * s))
    small = g.resize((nw, nh), Image.LANCZOS)
    out = Image.new("L", (W, H), 255)
    out.paste(small, ((W - nw) // 2, (H - nh) // 2))

    # Mild sharpen + paper-clean tone curve, then Floyd-Steinberg dither to pure 0/255 for 1-bit e-ink.
    out = out.filter(ImageFilter.UnsharpMask(radius=1.0, percent=130, threshold=4))

    def _curve(v):
        if v >= 228:
            return 255
        if v <= 90:
            return 0
        t = (v - 90) / (228 - 90)
        return int(255 * (t ** 1.35))

    out = out.point(_curve)
    return out.convert("1", dither=Image.Dither.FLOYDSTEINBERG).convert("L")


def _looks_like_drawing(img):
    """Reject blank or mostly-black results."""
    hist = img.histogram()
    black = hist[0] / float(W * H)
    return 0.003 < black < 0.45


def generate(subject):
    """Return an 800x480 1-bit sketch image for subject, or None if generation failed."""
    subj = normalize(subject)
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache = os.path.join(CACHE_DIR, _slug(subj) + ".png")
    if os.path.exists(cache):
        try:
            return Image.open(cache).convert("L")
        except OSError:
            pass
    for name, fn in (("gemini", _gen_gemini), ("openrouter", _gen_openrouter)):
        t0 = time.time()
        try:
            raw = fn(subj)
            if not raw:
                continue
            img = to_lineart(Image.open(io.BytesIO(raw)))
            if not _looks_like_drawing(img):
                _log(f"{name} '{subj}': result did not look like a sketch")
                continue
            img.save(cache)
            _log(f"{name} '{subj}': ok in {time.time() - t0:.1f}s, cached {os.path.basename(cache)}")
            return img
        except urllib.error.HTTPError as e:
            _log(f"{name} '{subj}': HTTP {e.code}")
        except Exception as e:  # noqa: BLE001
            _log(f"{name} '{subj}': {type(e).__name__}: {e}")
    _log(f"'{subj}': generation failed")
    return None
