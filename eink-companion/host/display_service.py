#!/usr/bin/env python3
"""display_service.py: LAN display service on the Mac for the Reachy e-ink companion.

Reachy's "screen" tool calls this over the home network; this service renders the requested
screen (screen_voice.py + screens.py) and drives the e-paper board on USB serial.

  POST /screen   JSON: {"utterance": "Reachy, use your screen and show step 4"}
                 or structured tool args: {"action": "draw", "subject": "duck", "user_words": "..."}
                 optional "send": false to render only.
                 -> {"ok", "say", "action", "sent", "board_reply", "preview", ...}
  POST /morning  show the saved Today list (used by the 6:30 AM launchd job)
  GET  /status   service, board and state summary
  GET  /preview  PNG of the last screen sent
  GET  /frame/meta  for the Wi-Fi board: {"crc","bytes":48000,"version","updated"} of the current frame
  GET  /frame[?crc=xxxxxxxx]  48000 raw bytes (row-major, MSB first, 1 = black); 409 if crc is stale

Bound to the Mac's LAN address plus localhost. Clients must be on the home network
(private / link-local / loopback addresses). Requests are handled one at a time because the
serial port is shared.
"""
import datetime, ipaddress, json, os, socket, sys, threading, time, traceback, zlib
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import eink_host  # noqa: E402
import screen_voice as sv  # noqa: E402

PORT = int(os.environ.get("EINK_SERVICE_PORT", "8770"))
LOG_DIR = os.path.normpath(os.path.join(HERE, "..", "logs"))
LOG_PATH = os.path.join(LOG_DIR, "display_service.log")
LAST_PATH = os.path.join(HERE, "state", "last_screen.json")
FRAME_PATH = os.path.join(HERE, "state", "current_frame.bin")
FRAME_META_PATH = os.path.join(HERE, "state", "current_frame.json")
FRAME_BYTES = 48000
MAX_BODY = 10 * 1024 * 1024
LOCK = threading.Lock()
LAST_STORY_DONE = 0.0
LAST_PORTRAIT_DONE = 0.0
LAST_PORTRAIT_KEY = None
LAST_PORTRAIT_RES = None

ACTIONS = ["show_list", "set_list", "add", "check", "remove", "clear_list", "draw", "note",
           "show_notes", "clear_notes", "timer", "cancel_timer", "sync_timers", "cancel_timers",
           "remind", "show_timers", "day", "show_steps",
           "flash", "flash_next", "flash_answer", "story", "story_next", "portrait", "idle", "clear",
           "morning", "save_tomorrow"]


def _parse_bool(val, default=True):
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("false", "0", "no", "off", ""):
            return False
        if low in ("true", "1", "yes", "on"):
            return True
    raise ValueError(f"invalid boolean value: {val!r}")


def log(msg):
    os.makedirs(LOG_DIR, exist_ok=True)
    line = f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    with open(LOG_PATH, "a") as f:
        f.write(line + "\n")
    print(line, flush=True)


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def allowed(addr):
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _norm_items(items):
    return sv.dedup_items(items)


def _remember(result, label):
    try:
        prev_preview = None
        if os.path.exists(LAST_PATH):
            try:
                with open(LAST_PATH) as pf:
                    prev_preview = json.load(pf).get("preview")
            except (OSError, ValueError):
                prev_preview = None
        os.makedirs(os.path.dirname(LAST_PATH), exist_ok=True)
        with open(LAST_PATH, "w") as f:
            json.dump({"at": datetime.datetime.now().isoformat(timespec="seconds"), "label": label,
                       "preview": result.get("preview") or prev_preview, "sent": result.get("sent"),
                       "board_reply": result.get("board_reply")}, f, indent=2)
    except OSError:
        pass


def _read_meta():
    try:
        return json.load(open(FRAME_META_PATH))
    except (OSError, ValueError):
        return None


def publish_frame(data, source):
    """Make a 48,000-byte frame the one the Wi-Fi board will pick up. Version goes up only on change."""
    if len(data) != FRAME_BYTES:
        return None
    crc = "%08x" % (zlib.crc32(data) & 0xFFFFFFFF)
    meta = _read_meta() or {}
    if meta.get("crc") == crc and os.path.exists(FRAME_PATH):
        return meta
    version = int(meta.get("version", 0)) + 1
    tmp = FRAME_PATH + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, FRAME_PATH)
    meta = {"crc": crc, "bytes": FRAME_BYTES, "version": version, "source": source,
            "updated": datetime.datetime.now().isoformat(timespec="seconds")}
    with open(FRAME_META_PATH + ".tmp", "w") as f:
        json.dump(meta, f, indent=2)
    os.replace(FRAME_META_PATH + ".tmp", FRAME_META_PATH)
    log(f"published frame crc={crc} version={version} source={source}")
    return meta


def publish_preview(path, source):
    """Publish the packed form of a preview PNG (previews are exact copies of the sent frame)."""
    try:
        from PIL import Image
        data, _ = eink_host.pack(Image.open(path))
        return publish_frame(data, source)
    except Exception:  # noqa: BLE001
        log("publish failed: " + traceback.format_exc())
        return None


def seed_frame():
    """At startup, if nothing is published yet, publish the last screen that was sent."""
    if _read_meta() and os.path.exists(FRAME_PATH):
        return
    try:
        last = json.load(open(LAST_PATH))
        if last.get("preview") and last.get("sent"):
            publish_preview(last["preview"], "seed:" + os.path.basename(last["preview"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass


def _portrait_key(req):
    if req.get("image_b64"):
        return None
    return (bool(req.get("self_portrait")), req.get("caption") or "", req.get("mode") or "dither", req.get("path") or "")


def process(req, client, queued_at=None):
    """Run one screen request. Returns a JSON-able dict."""
    global LAST_STORY_DONE, LAST_PORTRAIT_DONE, LAST_PORTRAIT_KEY, LAST_PORTRAIT_RES
    try:
        send = _parse_bool(req.get("send", True), default=True)
    except ValueError as e:
        return {"ok": False, "status_code": 400, "error": str(e)}
    st = sv.load_state()
    tool_args, text = None, None
    if req.get("action"):
        tool_args = {k: v for k, v in req.items() if k not in ("send", "utterance", "user_words")}
    elif req.get("utterance") or req.get("user_words"):
        text = req.get("utterance") or req.get("user_words")
        # A spoken "tomorrow" list is saved for the morning only when write intent is present.
        low = text.lower()
        if ("tomorrow" in low and "list" in low
                and (":" in text or any(w in low for w in ("save ", "set ", "add ", "put ", "list is ", "list are ", "for tomorrow")))
                and not low.strip().startswith(("what", "show", "read"))):
            tool_args = {"action": "save_tomorrow", "text": text}
    else:
        return {"ok": False, "status_code": 400, "error": "send 'utterance' or 'action'"}

    act = (tool_args or {}).get("action")
    # tomorrow list: parse items from the utterance after "list" / ":"
    if act == "save_tomorrow":
        items = tool_args.get("items")
        if not items:
            t = tool_args.get("text", "")
            tail = t.split(":", 1)[1] if ":" in t else t.lower().split("list", 1)[-1]
            tail = tail.replace(" is ", " ").replace(" are ", " ")
            import re
            items = [x.strip(" .") for x in re.split(r",|;|\band\b|\bthen\b", tail) if x.strip(" .")]
        st["tomorrow"] = {"items": _norm_items(items), "saved_at": datetime.datetime.now().isoformat(timespec="seconds")}
        if send:
            sv.save_state(st)
        res = {"ok": True, "action": {"action": "save_tomorrow"}, "sent": False,
               "say": f"Saved {len(st['tomorrow']['items'])} things for tomorrow morning.",
               "tomorrow": st["tomorrow"]["items"]}
        log(f"{client} save_tomorrow items={len(st['tomorrow']['items'])}")
        return res

    if act == "morning":
        tom = st.get("tomorrow") or {}
        if tom.get("items"):
            st["today"]["tasks"] = _norm_items(tom["items"])
            st["tomorrow"] = {"items": []}
        st["today"]["date"] = datetime.date.today().strftime("%A, %B %-d")
        if send:
            sv.save_state(st)
        tool_args = {"action": "show_list", "list": "today"}
        text = None

    if tool_args is not None and tool_args.get("action") == "set_list" and isinstance(tool_args.get("items"), str):
        tool_args["items"] = [x.strip() for x in tool_args["items"].split(",") if x.strip()]

    # Unknown structured action with the spoken words: fall back to parsing the words.
    if tool_args is not None and tool_args.get("action") not in ACTIONS:
        words = req.get("user_words") or req.get("utterance")
        if words:
            tool_args, text = None, words
        else:
            return {"ok": False, "status_code": 400, "error": f"unknown action {tool_args.get('action')!r}", "actions": ACTIONS}

    # Coalesce piled-up story_next requests that queued while a previous story refresh was in flight.
    coalesced = False
    eff_act = (tool_args or {}).get("action")
    if eff_act is None and text:
        _, parsed_preview = sv.parse_utterance(text, showing=st.get("showing"))
        eff_act = parsed_preview.get("action")
    if send and eff_act == "story_next" and queued_at is not None and queued_at < LAST_STORY_DONE:
        coalesced = True
        cur_scene = int(st.get("story", {}).get("index", 0)) + 1
        tool_args = {"action": "story", "scene": cur_scene}
        text = None
    # Coalesce duplicate portrait requests that queued while an earlier matching portrait refresh was in flight.
    pkey = _portrait_key(tool_args or {}) if eff_act == "portrait" else None
    if (send and eff_act == "portrait" and pkey is not None and pkey == LAST_PORTRAIT_KEY
            and queued_at is not None and queued_at < LAST_PORTRAIT_DONE and LAST_PORTRAIT_RES):
        res = dict(LAST_PORTRAIT_RES)
        res["skipped_refresh"] = True
        res["coalesced"] = True
        log(f'{client} action={{"action": "portrait"}} sent={res.get("sent")} skipped=True coalesced=True board=COALESCED_INFLIGHT')
        return res

    last_err = None
    for attempt in range(3):
        try:
            r = sv.handle(text, tool_args, send=send, state=st if act == "morning" and not send else None)
            last_err = None
            break
        except ValueError as e:
            return {"ok": False, "status_code": 400, "error": str(e)}
        except Exception as e:  # noqa: BLE001  (serial port busy/unplugged, board ERR CRC, etc.)
            last_err = f"{type(e).__name__}: {e}"
            log(f"{client} attempt {attempt + 1} failed: {last_err}")
            if attempt < 2:
                time.sleep(2.5)
    if last_err:
        # USB serial failed (e.g. board unplugged and running on Wi-Fi). Render without sending and
        # publish the frame so the Wi-Fi board can fetch it on its next poll.
        try:
            r2 = sv.handle(text, tool_args, send=False)
        except Exception:  # noqa: BLE001
            r2 = None
        if send and r2 and r2.get("preview"):
            meta = publish_preview(r2["preview"], "render_without_usb")
            if meta:
                res = {"ok": True, "action": r2["action"],
                       "say": "I made that screen, but it did not show up. The board did not confirm it.",
                       "sent": False,
                       "published_for_wifi": True, "frame_crc": meta["crc"], "frame_version": meta["version"],
                       "usb_error": last_err, "preview": r2["preview"]}
                if r2.get("story"):
                    res["story"] = r2["story"]
                log(f"{client} USB failed, published for Wi-Fi crc={meta['crc']}")
                _remember(res, json.dumps(r2["action"]))
                return res
        return {"ok": False, "error": last_err, "say": "I couldn't reach the screen just now."}
    board_lines = [l for l in r.get("log", []) if l.startswith("< OK") or l.startswith("< ERR")]
    res = {"ok": True, "action": r["action"], "say": r["say"], "sent": r["sent"],
           "board_reply": r.get("board_reply"), "board_log": board_lines, "preview": r.get("preview")}
    if r.get("story"):
        res["story"] = r["story"]
    if r.get("skipped_refresh"):
        res["skipped_refresh"] = True
    if coalesced:
        res["coalesced"] = True
    if r["action"].get("action") == "unknown":
        res["say"] = "What should I put on the screen?"
    elif send and r.get("preview") and not r.get("sent"):
        res["say"] = "I made that screen, but it did not show up. The board did not confirm it."
    if send and r.get("preview"):
        meta = publish_preview(r["preview"], "usb" if r["sent"] else "rendered")
        if meta:
            res["frame_crc"] = meta["crc"]
            res["frame_version"] = meta["version"]
    elif r.get("frame_crc"):
        res["frame_crc"] = r["frame_crc"]
    if send and r["action"].get("action") in ("story", "story_next") and not coalesced:
        LAST_STORY_DONE = time.monotonic()
    if send and r["action"].get("action") == "portrait" and r.get("sent"):
        LAST_PORTRAIT_DONE = time.monotonic()
        LAST_PORTRAIT_KEY = pkey
        LAST_PORTRAIT_RES = dict(res)
    log(f"{client} action={json.dumps(r['action'])} sent={r['sent']} skipped={bool(r.get('skipped_refresh'))} coalesced={coalesced} board={r.get('board_reply')}")
    _remember(res, json.dumps(r["action"]))
    return res


class H(BaseHTTPRequestHandler):
    server_version = "ReachyEinkDisplay/1"

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _guard(self):
        if not allowed(self.client_address[0]):
            self._json(403, {"ok": False, "error": "LAN clients only"})
            return False
        return True

    def do_GET(self):  # noqa: N802
        if not self._guard():
            return
        if self.path == "/health":
            self._json(200, {"ok": True, "service": "reachy-eink-display"})
            return
        if self.path == "/status":
            st = sv.load_state()
            try:
                last = json.load(open(LAST_PATH))
            except (OSError, ValueError):
                last = None
            self._json(200, {"ok": True, "service": "reachy-eink-display", "port": PORT,
                             "board_port": eink_host.PORT, "board_present": os.path.exists(eink_host.PORT),
                             "showing": st.get("showing"), "today": st["today"],
                             "tomorrow": st.get("tomorrow"), "last_screen": last, "frame": _read_meta()})
        elif self.path == "/preview":
            try:
                with open(LAST_PATH) as pf:
                    p = json.load(pf)["preview"]
                with open(p, "rb") as imgf:
                    data = imgf.read()
            except (OSError, ValueError, KeyError, TypeError):
                self._json(404, {"ok": False, "error": "no preview yet"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif urlparse(self.path).path == "/frame/meta":
            meta = _read_meta()
            if not meta:
                self._json(404, {"ok": False, "error": "no frame published yet"})
                return
            self._json(200, meta)
        elif urlparse(self.path).path == "/frame":
            meta = _read_meta()
            try:
                data = open(FRAME_PATH, "rb").read()
            except OSError:
                data = b""
            if not meta or len(data) != FRAME_BYTES:
                self._json(404, {"ok": False, "error": "no frame published yet"})
                return
            actual = "%08x" % (zlib.crc32(data) & 0xFFFFFFFF)
            qs = parse_qs(urlparse(self.path).query)
            want = (qs.get("crc") or [None])[0]
            if want and want.lower() != actual:
                self._json(409, {"ok": False, "error": "crc changed", "crc": actual, "version": meta.get("version")})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Frame-Crc", actual)
            self.end_headers()
            self.wfile.write(data)
        else:
            self._json(404, {"ok": False, "error": "GET /status, /preview, /frame/meta or /frame"})

    def do_POST(self):  # noqa: N802
        if not self._guard():
            return
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            self._json(400, {"ok": False, "error": "invalid Content-Length"})
            return
        if n < 0:
            self._json(400, {"ok": False, "error": "invalid Content-Length"})
            return
        if n > MAX_BODY:
            self._json(413, {"ok": False, "error": f"body exceeds {MAX_BODY} bytes"})
            return
        raw = self.rfile.read(n) if n else b"{}"
        try:
            req = json.loads(raw or b"{}")
            assert isinstance(req, dict)
        except (ValueError, AssertionError):
            self._json(400, {"ok": False, "error": "body must be a JSON object"})
            return
        client = self.client_address[0]
        if self.path == "/morning":
            req = {"action": "morning", "send": req.get("send", True)}
        elif self.path != "/screen":
            self._json(404, {"ok": False, "error": "POST /screen or /morning"})
            return
        queued_at = time.monotonic()
        with LOCK:
            try:
                res = process(req, client, queued_at=queued_at)
            except Exception as e:  # noqa: BLE001
                log("error: " + traceback.format_exc())
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        code = 200 if res.get("ok") else int(res.pop("status_code", 500))
        self._json(code, res)

    def log_message(self, fmt, *args):
        pass


def _idle_minute_stale():
    """True when the home clock is showing and its drawn minute is not the current minute."""
    try:
        st = sv.load_state()
    except Exception:  # noqa: BLE001
        return False
    if st.get("showing") != "idle":
        return False
    meta = _read_meta() or {}
    updated = str(meta.get("updated") or "")
    now_minute = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M")
    return updated[:16] != now_minute


def clock_keeper():
    """While the home clock is up, redraw it when the minute changes.

    The panel only has a full refresh in the current firmware, so each update
    flashes for about 6 seconds. Other screens are left alone.
    Minute redraws are paused (2026-12-18) so the idle clock does not flash black
    every minute. Set EINK_CLOCK_MINUTE_REFRESH=1 to turn them back on.
    """
    if os.environ.get("EINK_CLOCK_MINUTE_REFRESH") != "1":
        return
    while True:
        time.sleep(2)
        try:
            if not _idle_minute_stale():
                continue
            if not LOCK.acquire(blocking=False):
                continue
            try:
                if not _idle_minute_stale():
                    continue
                res = process({"action": "idle"}, "clock")
                log(f"clock keeper refreshed idle sent={res.get('sent')} crc={res.get('frame_crc')}")
            finally:
                LOCK.release()
        except Exception:  # noqa: BLE001
            log("clock keeper error: " + traceback.format_exc())
            time.sleep(10)


def main():
    ip = lan_ip()
    servers = []
    for host in dict.fromkeys([ip, "127.0.0.1"]):
        try:
            servers.append(ThreadingHTTPServer((host, PORT), H))
        except OSError as e:
            log(f"cannot bind {host}:{PORT}: {e}")
    if not servers:
        sys.exit(1)
    seed_frame()
    threading.Thread(target=clock_keeper, daemon=True, name="clock-keeper").start()
    log(f"display service listening on {', '.join(s.server_address[0] for s in servers)} port {PORT}")
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
