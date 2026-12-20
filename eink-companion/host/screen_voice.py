#!/usr/bin/env python3
"""screen_voice.py: turn a spoken request into e-ink screen actions.

This is the host-side command layer a Reachy "screen" tool would call. Input is the transcript
(what the owner said) and/or structured arguments from the tool call. It updates saved screen state
(lists, notes, timers), renders the right layout with screens.py, and optionally sends it to the
panel through eink_host.Board.

  .venv/bin/python screen_voice.py "Reachy, use your screen and show my list for today"
  .venv/bin/python screen_voice.py --tool '{"action":"draw","subject":"duck"}' --send
  .venv/bin/python screen_voice.py --demo          # run a scripted voice session, previews only

Without --send nothing is sent to the panel; a PNG preview is always written.
"""
import argparse, base64, datetime, io, json, os, re, shutil, subprocess, sys, tempfile, time, zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import eink_host  # noqa: E402
import screens  # noqa: E402

STATE_PATH = os.environ.get("EINK_STATE", os.path.join(HERE, "state", "screen_state.json"))
FRAME_META_PATH = os.path.join(HERE, "state", "current_frame.json")
DATA = os.path.join(HERE, "data")
MIN_REFRESH_GAP_S = 8  # panel full refresh takes ~6.4 s; coalesce faster updates

DEFAULT_STATE = {
    "today": {"title": "Today", "date": None, "tasks": []},
    "shopping": {"title": "Shopping list", "store": "Parts", "items": []},
    "notes": [],
    "timers": [],
    "reminders": [],
    "flash": {"index": 0, "answer": False},
    "story": {"index": 0},
    "showing": None,
    "last_refresh": 0,
    "last_sent_crc": None,
}

FLASHCARDS = [
    {"art": "duck", "prompt": "", "answer": "Duck"},
    {"big": "A", "prompt": "", "answer": "A is for Apple"},
    {"big": "B", "prompt": "", "answer": "B is for Bot"},
    {"art": "house", "prompt": "", "answer": "House"},
]
STORY = {
    "title": "The Little Duck Who Built a Robot",
    "scenes": [
        {"art": "duck", "text": "One morning a little duck found a box of robot parts by the pond."},
        {"art": "house", "text": "He carried them home and spread them out on the kitchen floor."},
        {"art": "boat", "text": "The first robot he built was a tiny boat that sailed by itself."},
        {"art": "duck", "text": "\"I made that!\" said the duck, and he started planning the next one."},
    ],
}


class BoardTransferError(RuntimeError):
    """Raised when the e-ink board rejects or fails to confirm a frame."""


def _normalize_state(st):
    if not isinstance(st, dict):
        st = {}
    for k, v in DEFAULT_STATE.items():
        if k not in st or (isinstance(v, dict) and not isinstance(st[k], dict)) or (isinstance(v, list) and not isinstance(st[k], list)):
            st[k] = json.loads(json.dumps(v))
    today = st["today"]
    if "tasks" not in today:
        today["tasks"] = today.pop("items", []) if isinstance(today.get("items"), list) else []
    if not isinstance(today.get("tasks"), list):
        today["tasks"] = []
    today.setdefault("title", "Today")
    today.setdefault("date", None)
    shop = st["shopping"]
    if not isinstance(shop.get("items"), list):
        shop["items"] = []
    shop.setdefault("title", "Shopping list")
    shop.setdefault("store", "Parts")
    st["flash"].setdefault("index", 0)
    st["flash"].setdefault("answer", False)
    st["story"].setdefault("index", 0)
    return st


def load_state():
    st = {}
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH) as f:
                st = json.load(f)
        except ValueError:
            try:
                backup = f"{STATE_PATH}.corrupt.{int(time.time())}"
                shutil.copy2(STATE_PATH, backup)
            except OSError:
                pass
            st = {}
        except OSError:
            st = {}
    return _normalize_state(st)


def save_state(st):
    parent = os.path.dirname(os.path.abspath(STATE_PATH))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".screen_state.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(st, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _cap_first(s):
    s = " ".join(str(s or "").strip().split())
    return (s[0].upper() + s[1:]) if s else ""


def _norm_key(s):
    return " ".join(str(s or "").strip().lower().split())


def _parse_time(s):
    """Parse common time strings like '5:30', '5:30 pm', '5pm', '17:30'.
    Returns (formatted_str, canonical_key) where canonical_key is (hour12, minute, ampm_or_None)
    or ('raw', lowered_str).
    """
    raw = " ".join(str(s or "").strip().rstrip(".!?").split())
    if not raw:
        return "", ("empty", "")
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?$", raw, re.I)
    if m:
        h = int(m.group(1))
        mi = int(m.group(2) or 0)
        ap_raw = (m.group(3) or "").replace(".", "").upper()
        ap = ap_raw if ap_raw in ("AM", "PM") else None
        if ap is None and 13 <= h <= 23:
            h -= 12
            ap = "PM"
        elif ap is None and h == 0:
            h = 12
            ap = "AM"
        if 1 <= h <= 12 and 0 <= mi <= 59:
            fmt = f"{h}:{mi:02d} {ap}" if ap else f"{h}:{mi:02d}"
            return fmt, (h, mi, ap)
    return raw, ("raw", raw.lower())


def norm_time(s):
    return _parse_time(s)[0]


def _times_match(at1, at2):
    _, k1 = _parse_time(at1)
    _, k2 = _parse_time(at2)
    if k1[0] == "empty" or k2[0] == "empty":
        return True
    if len(k1) == 3 and len(k2) == 3:
        return k1[0] == k2[0] and k1[1] == k2[1] and (k1[2] is None or k2[2] is None or k1[2] == k2[2])
    return k1 == k2


def _pick_better_time(at1, at2):
    f1, k1 = _parse_time(at1)
    f2, k2 = _parse_time(at2)
    if not f1:
        return f2
    if not f2:
        return f1
    if len(k1) == 3 and len(k2) == 3:
        if k1[2] is None and k2[2] is not None:
            return f2
        return f1
    return f1


def dedup_items(items):
    """Deduplicate list items case-insensitively while preserving order."""
    out, seen = [], set()
    for x in items or []:
        if isinstance(x, dict):
            txt = " ".join(str(x.get("text", "")).strip().split())
            done = bool(x.get("done"))
        else:
            txt = " ".join(str(x).strip().split())
            done = False
        k = txt.lower()
        if not k or k in seen:
            continue
        seen.add(k)
        out.append({"text": txt, "done": done})
    return out


# ------------------------------------------------------------------ spoken phrase -> action
SCREEN_WORDS = r"(screen|display|e-?ink|eink)"
TRIGGER = re.compile(r"\b(use|on|using)\s+(your|the|my)\s+" + SCREEN_WORDS + r"\b|\b" + SCREEN_WORDS + r"\b", re.I)

NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
       "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "a": 1, "an": 1}


def _num(s):
    s = s.strip().lower()
    return int(s) if s.isdigit() else NUM.get(s)


def parse_utterance(text, showing=None):
    """Return (screen_directed, {action, ...}). screen_directed is True if the phrase names the screen."""
    t = " ".join(text.strip().split())
    low = t.lower().rstrip(".!?")
    directed = bool(TRIGGER.search(low))
    # Drop only the "use your screen" lead-in; keep bare "screen" so "clear the screen" still parses.
    body = re.sub(r"\b(use|using)\s+(your|the|my)\s+" + SCREEN_WORDS + r"\b|\bon\s+(your|the)\s+" + SCREEN_WORDS + r"\b", " ", low)
    body = re.sub(r"^\s*(hey |ok )?reachy[, ]*", "", body)
    body = re.sub(r"\b(please|can you|could you|for me)\b", " ", body)
    body = " ".join(body.split())

    def m(p):
        return re.search(p, body)

    # clear
    if m(r"\bclear (the |your )?(screen|display)\b") or body in ("clear", "clear it"):
        return directed, {"action": "clear"}
    if m(r"\b(clear|erase|delete|empty) (the |my )?(shopping|parts)( list)?\b"):
        return directed, {"action": "clear_list", "list": "shopping"}
    if m(r"\b(clear|erase|delete|empty) (the |my )?(today'?s |task |to-?do )?list\b"):
        return directed, {"action": "clear_list", "list": "today"}
    if m(r"\b(clear|erase|remove|delete) (the |all )?(notes|messages|message board|board)\b"):
        return directed, {"action": "clear_notes"}
    # timers / reminders
    if m(r"\b(cancel|stop|clear|delete|remove) (?:all |the |my )?timers?\b"):
        return directed, {"action": "cancel_timers"}
    if "timer" in body:
        mm = (
            m(r"\b(?:set |start |put |add |create )?(?:a |an )?(\d+(?:\.\d+)?|[a-z]+)[\s-]*(hours?|hrs?|minutes?|mins?|seconds?|secs?)\s+(?:([a-z]+)\s+)?timer\b")
            or m(r"\b(?:set |start |put |add |create )?(?:a |an )?timer\s+(?:for\s+)?(\d+(?:\.\d+)?|[a-z]+)[\s-]*(hours?|hrs?|minutes?|mins?|seconds?|secs?)?")
        )
        if mm:
            raw_n = mm.group(1)
            try:
                n = float(raw_n)
            except ValueError:
                n = _num(raw_n)
            if n and n > 0:
                unit = (mm.group(2) or "minutes").lower()
                mins = n * 60 if unit.startswith(("hour", "hr")) else (n / 60 if unit.startswith("sec") else n)
                lab_str = None
                if mm.lastindex and mm.lastindex >= 3 and mm.group(3):
                    cand = mm.group(3).strip()
                    if cand not in ("a", "an", "the", "my", "for", "on", "your"):
                        lab_str = cand.title()
                if not lab_str:
                    lab = m(r"\bfor (?:the |my )?([a-z ]+?) timer\b")
                    if lab and lab.group(1).strip() not in ("a", "an", "the", "my"):
                        lab_str = lab.group(1).strip().title()
                return directed, {"action": "timer", "minutes": mins, "label": lab_str or "Timer"}
    mm = m(r"\bremind me (?:to |about )?(.+?)(?: at (.+))?$")
    if mm:
        return directed, {"action": "remind", "text": mm.group(1), "at": mm.group(2) or ""}
    # notes
    mm = m(r"\b(?:leave|post|put|write|add) (?:a |the )?(?:note|message)(?: for (\w+))?(?: that| saying|:)? (.+)$")
    if mm:
        return directed, {"action": "note", "text": mm.group(2), "to": mm.group(1) or ""}
    if m(r"\b(message board|message board|notes|messages)\b"):
        return directed, {"action": "show_notes"}
    # story page/scene jumps and story-mode continuation (story page/scene jumps)
    mm = m(r"\b(?:go to |show |jump to |read |skip to )?(?:story )?(?:scene|page)\s+(\d+|[a-z]+)\b")
    if mm and _num(mm.group(1)):
        return directed, {"action": "story", "scene": _num(mm.group(1))}
    if m(r"\bnext (scene|page)\b"):
        return directed, {"action": "story_next"}
    if showing == "story" and m(r"\b(keep going|continue|go on|keep reading|read on|turn the page|next)\b") and not m(r"\b(card|step)\b"):
        return directed, {"action": "story_next"}
    if m(r"\b(story|picture story)\b"):
        return directed, {"action": "story_next" if "next" in body else "story"}
    # print status
    # day at a glance
    if m(r"\b(day at a glance|my day|glance|overview of (the|my) day)\b"):
        return directed, {"action": "day"}
    # flashcards
    if m(r"\b(flash ?cards?|flashcard)\b"):
        if m(r"\b(next|another)\b"):
            return directed, {"action": "flash_next"}
        if m(r"\b(answer|flip|turn (it|the card) over|show the answer)\b"):
            return directed, {"action": "flash_answer"}
        return directed, {"action": "flash"}
    if m(r"\b(show|what'?s|what is) the answer\b"):
        return directed, {"action": "flash_answer"}
    if m(r"\bnext card\b"):
        return directed, {"action": "flash_next"}
    # portrait
    if m(r"\b(self[- ]?portrait|(?:portrait|picture|photo) of (?:you|yourself|reachy))\b"):
        return directed, {"action": "portrait", "self_portrait": True}
    if m(r"\b(portrait|picture of me|photo)\b"):
        return directed, {"action": "portrait"}
    # idle
    if m(r"\b(clock|idle|quote|doodle)\b"):
        return directed, {"action": "idle"}
    # drawings
    mm = m(r"\b(?:draw|sketch|paint)(?: me| us)? (?:a |an |the )?(.+)$")
    if mm:
        return directed, {"action": "draw", "subject": mm.group(1)}
    mm = m(r"\b(?:image|picture|drawing|illustration|sketch|artwork|scene) of (?:a |an |the )?(.+)$")
    if mm:
        return directed, {"action": "draw", "subject": mm.group(1)}
    # list edits
    mm = m(r"\b(?:check off|cross off|mark|tick off|finish(?:ed)?|done with|i did|i finished) (.+?)(?: as done| done| off)?$")
    if mm and not m(r"\bshopping|parts\b"):
        return directed, {"action": "check", "item": mm.group(1), "list": "today"}
    mm = m(r"\b(?:got|bought|picked up) (?:the )?(.+)$")
    if mm:
        return directed, {"action": "check", "item": mm.group(1), "list": "shopping"}
    mm = m(r"\b(?:add|put) (.+?) (?:to|on) (?:the |my )?(shopping|parts)(?: list)?$")
    if mm:
        return directed, {"action": "add", "item": mm.group(1), "list": "shopping"}
    mm = m(r"\b(?:add|put) (.+?) (?:to|on) (?:the |my )?(?:today'?s |task |to-?do )?list$")
    if mm:
        return directed, {"action": "add", "item": mm.group(1), "list": "today"}
    mm = m(r"\b(?:remove|delete|take) (.+?) (?:from|off) (?:the |my )?(shopping |today'?s |task )?list$")
    if mm:
        return directed, {"action": "remove", "item": mm.group(1),
                          "list": "shopping" if (mm.group(2) or "").startswith(("shopping",)) else "today"}
    if m(r"\b(shopping|parts)( list)?\b"):
        return directed, {"action": "show_list", "list": "shopping"}
    if m(r"\b(list|tasks|to-?dos?|plan for today)\b"):
        return directed, {"action": "show_list", "list": "today"}
    if m(r"\bshow (?:me )?(?:the )?timers?\b"):
        return directed, {"action": "show_timers"}
    return directed, {"action": "unknown", "text": text}


# ------------------------------------------------------------------ helpers
def _match_item(items, phrase):
    phrase = re.sub(r"\b(the|my|item|task|number)\b", " ", str(phrase or "").lower()).strip()
    if not phrase:
        return None
    n = _num(phrase)
    if n and 1 <= n <= len(items):
        return n - 1
    texts = [(it["text"] if isinstance(it, dict) else str(it)).lower() for it in items]
    for i, txt in enumerate(texts):
        if txt == phrase:
            return i
    substr_hits = [i for i, txt in enumerate(texts) if phrase in txt]
    if len(substr_hits) == 1:
        return substr_hits[0]
    if len(substr_hits) > 1:
        return None
    pw = set(re.findall(r"[a-z0-9']+", phrase))
    scored = []
    for i, txt in enumerate(texts):
        s = len(pw & set(re.findall(r"[a-z0-9']+", txt)))
        if s > 0:
            scored.append((s, i))
    if not scored:
        return None
    scored.sort(reverse=True)
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][1]


def _list(st, which):
    return st["shopping"]["items"] if which == "shopping" else st["today"]["tasks"]



def weather_data():
    """Open-Meteo forecast using REACHY_EINK_LAT / REACHY_EINK_LON env vars (public, no key)."""
    import urllib.request
    lat = os.environ.get("REACHY_EINK_LAT", "").strip()
    lon = os.environ.get("REACHY_EINK_LON", "").strip()
    if not lat or not lon:
        return {"temp": "--", "cond": "Set REACHY_EINK_LAT/LON", "high": "--", "low": "--", "rain": "--"}
    tz = os.environ.get("REACHY_EINK_TZ", "UTC").strip() or "UTC"
    unit = os.environ.get("REACHY_EINK_TEMP_UNIT", "fahrenheit").strip() or "fahrenheit"
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current=temperature_2m,weather_code"
           f"&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max&temperature_unit={unit}"
           f"&timezone={tz}&forecast_days=1")
    codes = {0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Cloudy", 45: "Fog", 48: "Fog", 51: "Drizzle",
             53: "Drizzle", 55: "Drizzle", 61: "Rain", 63: "Rain", 65: "Heavy rain", 71: "Snow", 80: "Showers",
             95: "Thunderstorm"}
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            d = json.load(r)
        return {"temp": f"{d['current']['temperature_2m']:.0f}°", "cond": codes.get(d["current"]["weather_code"], ""),
                "high": f"{d['daily']['temperature_2m_max'][0]:.0f}°", "low": f"{d['daily']['temperature_2m_min'][0]:.0f}°",
                "rain": f"{d['daily']['precipitation_probability_max'][0]}%", "source": "Open-Meteo"}
    except Exception:  # noqa: BLE001
        return {"temp": "--", "cond": "Weather unavailable", "high": "--", "low": "--", "rain": "--"}



def _prune_timers(st, keep_recent_s=60):
    now = datetime.datetime.now()
    kept = []
    for t in st.get("timers", []):
        try:
            ends = datetime.datetime.fromisoformat(t["ends"])
        except Exception:
            continue
        if (ends - now).total_seconds() >= -keep_recent_s:
            kept.append(t)
    kept.sort(key=lambda t: t["ends"])
    st["timers"] = kept
    return kept


def _fmt_remaining(ends_iso):
    ends = datetime.datetime.fromisoformat(ends_iso)
    secs = int((ends - datetime.datetime.now()).total_seconds())
    if secs <= 0:
        return "Done!", ends.strftime("%-I:%M %p")
    return f"{secs // 60}:{secs % 60:02d}", ends.strftime("%-I:%M %p")


def _current_showing_crc(st):
    crc = st.get("last_sent_crc")
    if crc:
        return crc
    try:
        meta = json.load(open(FRAME_META_PATH))
        if meta.get("crc") and meta.get("source") == "usb":
            return meta["crc"]
    except (OSError, ValueError):
        pass
    return None


# ------------------------------------------------------------------ action -> screen
def render_action(st, a, ctx=None):
    """Apply action a to state st. Returns (image or None, preview name, spoken reply)."""
    ctx = ctx if ctx is not None else {}
    act = a.get("action")
    if act == "show_list":
        if a.get("list") == "shopping":
            st["showing"] = "shopping"
            return screens.shopping_list(st["shopping"]["items"], st["shopping"]["title"], st["shopping"]["store"]), \
                "04_shopping_list", "Here's the shopping list."
        st["showing"] = "today"
        date = st["today"].get("date")
        return screens.today_list(st["today"]["tasks"], st["today"]["title"], date), "01_today_list", "Here's your list for today."
    if act == "set_list":
        which = a.get("list", "today")
        items = dedup_items(a.get("items", []))
        if which == "shopping":
            st["shopping"]["items"] = items
        else:
            st["today"]["tasks"] = items
            if a.get("date"):
                st["today"]["date"] = a["date"]
        return render_action(st, {"action": "show_list", "list": which}, ctx=ctx)
    if act in ("add", "check", "remove"):
        which = a.get("list", "today")
        items = _list(st, which)
        raw_item = a.get("item")
        if not isinstance(raw_item, str) or not raw_item.strip():
            raise ValueError(f"action {act!r} requires a non-empty 'item'")
        if act == "add":
            new_text = _cap_first(raw_item)
            new_key = _norm_key(new_text)
            existing = next((it for it in items if _norm_key(it["text"] if isinstance(it, dict) else it) == new_key), None)
            if existing is not None:
                if isinstance(existing, dict) and existing.get("done"):
                    existing["done"] = False
                    reply = f"Put {existing['text']} back on the list."
                else:
                    ex_text = existing["text"] if isinstance(existing, dict) else str(existing)
                    reply = f"{ex_text} is already on the list."
            else:
                items.append({"text": new_text, "done": False})
                reply = f"Added {new_text}."
        else:
            i = _match_item(items, raw_item)
            if i is None:
                return None, "", f"I couldn't find {raw_item} on the list."
            if act == "check":
                it = items[i]
                if not isinstance(it, dict):
                    it = items[i] = {"text": it, "done": False}
                it["done"] = True
                reply = f"Checked off {it['text']}."
            else:
                gone = items.pop(i)
                reply = f"Removed {gone['text'] if isinstance(gone, dict) else gone}."
        img, name, _ = render_action(st, {"action": "show_list", "list": which}, ctx=ctx)
        return img, name, reply
    if act == "clear_list":
        which = a.get("list", "today")
        if which == "shopping":
            st["shopping"]["items"] = []
        else:
            st["today"]["tasks"] = []
        img, name, _ = render_action(st, {"action": "show_list", "list": which}, ctx=ctx)
        return img, name, "List cleared."
    if act == "draw":
        subj = a.get("subject", "duck")
        st["showing"] = "drawing"
        img = screens.drawing_for(subj)
        if img is None:
            img = screens.drawing_text_card(subj)
        spoken = re.sub(r"^(a|an|the)\s+", "", str(subj).strip(), flags=re.I).strip() or str(subj).strip()
        article = "an" if spoken[:1].lower() in "aeiou" else "a"
        return img, "02_drawing_" + re.sub(r"[^a-z0-9]+", "_", subj.lower()).strip("_"), f"Here's {article} {spoken}."

    if act == "note":
        raw_text = a.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise ValueError("action 'note' requires a non-empty 'text'")
        st["notes"].append({"text": _cap_first(raw_text), "from": a.get("from", "the owner"),
                            "when": datetime.datetime.now().strftime("%a %-I:%M %p")})
        st["showing"] = "notes"
        return screens.message_board(st["notes"]), "05_message_board", "Note posted."
    if act == "show_notes":
        st["showing"] = "notes"
        return screens.message_board(st["notes"]), "05_message_board", "Here's the message board."
    if act == "clear_notes":
        st["notes"] = []
        return screens.message_board(st["notes"]), "05_message_board", "Board cleared."
    if act == "timer":
        _prune_timers(st, keep_recent_s=0)
        ends_at_raw = a.get("ends_at")
        if ends_at_raw is not None:
            if isinstance(ends_at_raw, (int, float)):
                ends = datetime.datetime.fromtimestamp(float(ends_at_raw))
            else:
                ends = datetime.datetime.fromisoformat(str(ends_at_raw))
            mins = max(0.0, (ends - datetime.datetime.now()).total_seconds() / 60.0)
        else:
            try:
                mins = float(a.get("minutes", 5))
            except (TypeError, ValueError) as exc:
                raise ValueError("action 'timer' requires numeric 'minutes'") from exc
            if mins <= 0 or mins > 1440:
                raise ValueError("timer 'minutes' must be between 0 and 1440")
            ends = datetime.datetime.now() + datetime.timedelta(minutes=mins)
        label = (a.get("label") or "Timer").strip()
        if label.lower() == "timer":
            label = "Timer"
        tid = a.get("timer_id")
        if tid:
            st["timers"] = [t for t in st["timers"] if t.get("timer_id") != tid]
        entry = {"label": label, "ends": ends.isoformat(timespec="seconds")}
        if tid:
            entry["timer_id"] = str(tid)
        st["timers"].append(entry)
        st["timers"].sort(key=lambda t: t["ends"])
        return render_action(st, {"action": "show_timers"}, ctx=ctx)[0:2] + (f"Timer set for {mins:g} minutes.",)
    if act == "cancel_timer":
        tid = a.get("timer_id")
        lbl = (a.get("label") or "").strip().lower()
        st["timers"] = [
            t for t in st["timers"]
            if not ((tid and t.get("timer_id") == str(tid)) or (lbl and lbl in str(t.get("label", "")).lower()))
        ]
        return render_action(st, {"action": "show_timers"}, ctx=ctx)[0:2] + ("Timer cancelled.",)
    if act == "sync_timers":
        incoming = a.get("timers") or []
        synced = []
        for item in incoming:
            if not isinstance(item, dict):
                continue
            ends_raw = item.get("ends_at") or item.get("ends")
            if ends_raw is None:
                continue
            if isinstance(ends_raw, (int, float)):
                ends_iso = datetime.datetime.fromtimestamp(float(ends_raw)).isoformat(timespec="seconds")
            else:
                ends_iso = datetime.datetime.fromisoformat(str(ends_raw)).isoformat(timespec="seconds")
            rec = {"label": (item.get("label") or "Timer").strip() or "Timer", "ends": ends_iso}
            if item.get("timer_id"):
                rec["timer_id"] = str(item["timer_id"])
            synced.append(rec)
        synced.sort(key=lambda t: t["ends"])
        st["timers"] = synced
        return render_action(st, {"action": "show_timers"}, ctx=ctx)[0:2] + ("Timers updated.",)
    if act == "cancel_timers":
        st["timers"] = []
        return render_action(st, {"action": "show_timers"}, ctx=ctx)[0:2] + ("Timers cancelled.",)
    if act == "remind":
        raw_rem = a.get("text")
        if not isinstance(raw_rem, str) or not raw_rem.strip():
            raise ValueError("action 'remind' requires a non-empty 'text'")
        rem_text = _cap_first(raw_rem)
        rem_key = _norm_key(rem_text)
        rem_at = norm_time(a.get("at", ""))
        existing = next(
            (r for r in st["reminders"] if _norm_key(r.get("text")) == rem_key and _times_match(r.get("at", ""), rem_at)),
            None,
        )
        if existing is not None:
            better = _pick_better_time(existing.get("at", ""), rem_at)
            changed = better != existing.get("at", "")
            existing["at"] = better
            reply = "Reminder updated." if changed else "That reminder is already saved."
        else:
            st["reminders"].append({"text": rem_text, "at": rem_at})
            reply = "Reminder saved."
        return render_action(st, {"action": "show_timers"}, ctx=ctx)[0:2] + (reply,)
    if act == "show_timers":
        _prune_timers(st, keep_recent_s=60)
        now_dt = datetime.datetime.now()
        ordered = sorted(
            st["timers"],
            key=lambda t: (datetime.datetime.fromisoformat(t["ends"]) <= now_dt, t["ends"]),
        )
        ts = []
        for t in ordered:
            rem, ends = _fmt_remaining(t["ends"])
            ts.append({"label": t["label"], "remaining": rem, "ends": ends})
        st["showing"] = "timers"
        return screens.timers(ts, st["reminders"]), "06_timers_reminders", "Here are your timers."
    if act == "day":
        w = ctx.get("weather") or weather_data()
        st["showing"] = "day"
        return screens.day_glance(datetime.date.today().strftime("%A, %B %-d"), w, ctx.get("events", []),
                                  st["today"]["tasks"]), "07_day_at_a_glance", "Here's your day."

    if act in ("flash", "flash_next", "flash_answer"):
        fl = st.setdefault("flash", {"index": 0, "answer": False})
        total = len(FLASHCARDS)
        idx = int(fl.get("index", 0)) % total
        if act == "flash_next":
            idx = (idx + 1) % total
            ans = False
        elif act == "flash_answer":
            ans = True
        else:
            ans = False
        fl["index"] = idx
        fl["answer"] = ans
        st["showing"] = "flash"
        card = FLASHCARDS[idx]
        reply = card["answer"] if ans else "What is this?"
        return screens.flashcard(card, answer=ans, index=idx + 1, total=total), f"09_flashcard_{idx + 1}_{'ans' if ans else 'q'}", reply
    if act in ("story", "story_next"):
        scenes = STORY["scenes"]
        total = len(scenes)
        cur = int(st.setdefault("story", {"index": 0}).get("index", 0))
        if act == "story_next":
            idx = min(total - 1, cur + 1)
        elif a.get("scene") is not None:
            try:
                req_scene = int(a["scene"])
            except (TypeError, ValueError) as exc:
                raise ValueError("story 'scene' must be an integer") from exc
            idx = max(0, min(total - 1, req_scene - 1))
        else:
            idx = 0
        st["story"]["index"] = idx
        st["showing"] = "story"
        sc = scenes[idx]
        ctx["story_meta"] = {
            "scene": idx + 1,
            "total": total,
            "text": sc["text"],
            "has_next": idx + 1 < total,
            "is_last": idx + 1 >= total,
        }
        return screens.story_scene(sc, idx + 1, total, STORY["title"]), f"10_story_{idx + 1}", sc["text"]
    if act == "show_steps":
        steps = a.get("steps")
        if isinstance(steps, str):
            steps = [x.strip() for x in steps.split("\n") if x.strip()]
        if not isinstance(steps, list) or not steps:
            raise ValueError("action 'show_steps' requires a non-empty list of 'steps'")
        title = a.get("title") or "Steps"
        st["showing"] = "steps"
        return screens.steps_card(title, steps), "08_steps", f"Here are the steps for {title}."
    if act == "portrait":
        st["showing"] = "portrait"
        b64 = a.get("image_b64")
        if b64:
            try:
                raw = base64.b64decode(b64)
            except Exception as exc:
                raise ValueError("invalid base64 image data") from exc
            try:
                os.makedirs(os.path.join(HERE, "state"), exist_ok=True)
                with open(os.path.join(HERE, "state", "last_portrait.jpg"), "wb") as f:
                    f.write(raw)
            except OSError:
                pass
            caption = a.get("caption") or "Live portrait"
            return screens.portrait(io.BytesIO(raw), caption=caption, mode=a.get("mode", "dither")), \
                "11_portrait_live", "Here's your portrait."
        src = a.get("path") or os.environ.get("EINK_PORTRAIT_PATH") or os.path.join(DATA, "portrait_src.png")
        caption = a.get("caption") or "Reachy, in e-ink"
        if src and os.path.exists(src):
            return screens.portrait(src, caption=caption, mode=a.get("mode", "dither")), "11_portrait", "Here's a portrait."
        return screens.portrait_fallback(caption=caption), "11_portrait", "Here's a portrait."
    if act == "idle":
        st["showing"] = "idle"
        return screens.idle_clock(quote=a.get("quote", "\"The best way to predict the future is to build it.\"")), \
            "12_idle_clock", ""
    if act == "clear":
        st["showing"] = "clear"
        return screens.clear_screen(), "00_clear", "Screen cleared."
    return None, "", "I didn't catch what to put on the screen."


def _safe_action(a):
    out = dict(a)
    if "image_b64" in out and isinstance(out["image_b64"], str):
        out["image_b64"] = f"<{len(out['image_b64'])} b64 chars>"
    return out


def handle(text=None, tool_args=None, send=False, preview_name=None, board=None, persist=None, state=None):
    st = state if state is not None else load_state()
    should_persist = bool(send) if persist is None else bool(persist)
    directed = True
    if tool_args:
        a = dict(tool_args)
    else:
        directed, a = parse_utterance(text or "", showing=st.get("showing"))
    ctx = {}
    img, name, reply = render_action(st, a, ctx=ctx)
    result = {"action": _safe_action(a), "screen_directed": directed, "say": reply, "sent": False}
    if ctx.get("story_meta"):
        result["story"] = ctx["story_meta"]
    if img is not None:
        data, _ = eink_host.pack(img)
        crc_hex = "%08x" % (zlib.crc32(data) & 0xFFFFFFFF)
        result["frame_crc"] = crc_hex
        result["preview"] = eink_host.save_preview(data, preview_name or name)
        if send:
            current_crc = _current_showing_crc(st)
            if not a.get("force") and current_crc and current_crc == crc_hex:
                result["sent"] = True
                result["skipped_refresh"] = True
                result["board_reply"] = f"SKIPPED IDENTICAL crc={crc_hex}"
                result["log"] = []
            else:
                b = board or eink_host.Board()
                try:
                    r, crc = b.frame(data)
                    result["board_reply"] = r
                    result["sent"] = r.startswith("OK FRAME") and f"crc={crc:08x}" in r
                    result["log"] = list(b.log)
                finally:
                    if board is None:
                        b.close()
                if not result["sent"]:
                    raise BoardTransferError(f"board rejected frame: {r}")
                st["last_sent_crc"] = crc_hex
                st["last_refresh"] = time.time()
    if should_persist:
        save_state(st)
    return result


DEMO = [
    "Reachy, use your screen and show my list for today",
    "Reachy, use your screen and check off test the wake word",
    "Reachy, use your screen and draw a duck",
        "Reachy, use your screen and show the shopping list",
    "Reachy, use your screen and leave a note: Order M3 standoffs before Friday",
    "Reachy, use your screen and set a timer for 25 minutes",
    "Reachy, use your screen and show my day at a glance",
    "Reachy, use your screen and show a flashcard",
    "Reachy, use your screen, show the answer",
    "Reachy, use your screen, tell me a picture story",
    "Reachy, use your screen and show a portrait",
    "Reachy, use your screen and show the clock",
    "Reachy, use your screen and clear the screen",
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("text", nargs="?")
    ap.add_argument("--tool", help="JSON tool-call arguments, e.g. '{\"action\":\"draw\",\"subject\":\"duck\"}'")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--preview")
    a = ap.parse_args()
    if a.demo:
        demo_st = _normalize_state({})
        for u in DEMO:
            r = handle(u, send=False, persist=False, state=demo_st)
            print(json.dumps({"heard": u, **{k: r[k] for k in ("action", "screen_directed", "say", "preview") if k in r}}))
        return
    r = handle(a.text, json.loads(a.tool) if a.tool else None, send=a.send, preview_name=a.preview)
    print(json.dumps(r, indent=2))


if __name__ == "__main__":
    main()
