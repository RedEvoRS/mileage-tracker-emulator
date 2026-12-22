"""Local-only HTTP/SSE control page server and route progress helper for run.py."""

from collections import deque
from dataclasses import dataclass
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import queue
import secrets
import sys
import threading
import urllib.parse

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import sh1106

ACCEL_MPS2, BRAKE_MPS2, MPH_TO_MPS, MILES_TO_M = 2.0, 2.5, 0.44704, 1609.344
TOKEN_HEADER = "X-Emu-Token"
MAX_COMMAND_BODY, MAX_DRAIN_BODY = 1024, 8192
MAX_RECENT_LOGS, MAX_REPLIES, SSE_QUEUE_SIZE = 400, 12, 256
COMMAND_TIMEOUT, KEEPALIVE_SECONDS = 30.0, 15.0
CSP_HEADER = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
SEC_HEADERS = (
    ("X-Frame-Options", "DENY"), ("Content-Security-Policy", CSP_HEADER),
    ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
)
BLANK_OLED_PNG = sh1106.png(bytes(sh1106.SH1106.WIDTH * sh1106.SH1106.HEIGHT))
ASSET_DIR = Path(__file__).resolve().parent / "web"


@dataclass
class CommandRequest:
    """Web command forwarded onto the runner's main event queue."""

    command: str
    done: threading.Event
    reply: str = ""


def _parse_distance(raw):
    tok = raw.lower()
    for suffix, scale in (("mi", MILES_TO_M), ("km", 1000.0), ("m", 1.0)):
        if tok.endswith(suffix):
            return float(tok[:-len(suffix)]) * scale
    return float(tok)


def _parse_speed_mps(raw):
    tok = raw.lower()
    return float(tok[:-3] if tok.endswith("mph") else tok) * MPH_TO_MPS


class RouteSchedule:
    """Distance/driving progress along a .route file (matches world/gps_receiver.cpp)."""

    def __init__(self, name, legs, total_ms, total_dist_m):
        self.name, self.legs, self.total_ms, self.total_dist_m = name, legs, total_ms, total_dist_m

    @classmethod
    def from_file(cls, path):
        path = Path(path)
        return cls.parse(path.name, path.read_text(encoding="utf-8"))

    @classmethod
    def parse(cls, name, text):
        raw, cur_hdg = [], 0.0
        for line in text.splitlines():
            toks = line.split("#", 1)[0].split()
            if not toks or toks[0].lower() in ("origin", "sky"):  # `sky` lines take no time and no distance
                continue
            cmd = toks[0].lower()
            if cmd == "park" and len(toks) == 2:
                raw.append(("park", cur_hdg, cur_hdg, 0.0, 0.0, float(toks[1])))
            elif cmd == "drive" and len(toks) == 4:
                cur_hdg = float(toks[1]) % 360.0
                raw.append(("drive", cur_hdg, cur_hdg, _parse_distance(toks[2]), _parse_speed_mps(toks[3]), 0.0))
            elif cmd == "turn" and len(toks) == 4:
                delta, rtok = float(toks[1]), toks[2].lower()
                radius = float(rtok[:-1] if rtok.endswith("m") else rtok)
                end_hdg = (cur_hdg + delta) % 360.0
                raw.append(("turn", cur_hdg, end_hdg, abs(delta) * math.pi / 180.0 * radius, _parse_speed_mps(toks[3]), 0.0))
                cur_hdg = end_hdg
        n, vj = len(raw), [0.0] * (len(raw) + 1)
        for i in range(1, n):
            if raw[i - 1][0] != "park" and raw[i][0] != "park":
                v = min(raw[i - 1][4], raw[i][4])
                jump = abs((((raw[i][1] - raw[i - 1][2]) % 360.0 + 180.0) % 360.0) - 180.0)
                vj[i] = 0.0 if jump > 135.0 else (min(v, 4.5) if jump > 45.0 else v)
        for i in range(n):
            if raw[i][0] != "park":
                vj[i + 1] = min(vj[i + 1], math.sqrt(vj[i] ** 2 + 2.0 * ACCEL_MPS2 * raw[i][3]))
        for i in range(n - 1, -1, -1):
            if raw[i][0] != "park":
                vj[i] = min(vj[i], math.sqrt(vj[i + 1] ** 2 + 2.0 * BRAKE_MPS2 * raw[i][3]))
        legs, cum_sec, cum_dist = [], 0.0, 0.0
        for i, (kind, _sh, _eh, dist, vc, park_sec) in enumerate(raw):
            start_ms = round(cum_sec * 1000.0)
            if kind == "park":
                dur = park_sec
                legs.append((kind, start_ms, cum_dist, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
            else:
                v0, v1 = vj[i], vj[i + 1]
                d_acc = (vc * vc - v0 * v0) / (2.0 * ACCEL_MPS2) if vc > v0 else 0.0
                d_dec = (vc * vc - v1 * v1) / (2.0 * BRAKE_MPS2) if vc > v1 else 0.0
                if d_acc + d_dec <= dist:
                    vp, d_cr = vc, dist - d_acc - d_dec
                    t_acc, t_cr, t_dec = (vc - v0) / ACCEL_MPS2, d_cr / vc, (vc - v1) / BRAKE_MPS2
                else:
                    vp2 = (2.0 * ACCEL_MPS2 * BRAKE_MPS2 * dist + BRAKE_MPS2 * v0 * v0 + ACCEL_MPS2 * v1 * v1) / (ACCEL_MPS2 + BRAKE_MPS2)
                    vp, d_cr, t_cr = max(math.sqrt(max(0.0, vp2)), v0, v1), 0.0, 0.0
                    t_acc, d_acc, t_dec = (vp - v0) / ACCEL_MPS2, (vp * vp - v0 * v0) / (2.0 * ACCEL_MPS2), (vp - v1) / BRAKE_MPS2
                dur = t_acc + t_cr + t_dec
                legs.append((kind, start_ms, cum_dist, dist, v0, vp, t_acc, t_cr, t_dec, d_acc, d_cr))
                cum_dist += dist
            cum_sec += dur
        return cls(name, legs, round(cum_sec * 1000.0), cum_dist)

    def progress(self, elapsed_ms, *, duration_ms=None, distance_m=None, powered=True):
        elapsed_ms = max(0, int(elapsed_ms))
        total_ms = self.total_ms if duration_ms is None else max(0, int(duration_ms))
        planned_m = self.total_dist_m if distance_m is None else max(0.0, float(distance_m))
        if not self.legs or elapsed_ms <= 0:
            dist, driving = 0.0, False
        elif elapsed_ms >= self.total_ms:
            dist, driving = planned_m, False
        else:
            leg = self.legs[0]
            for item in self.legs:
                if item[1] <= elapsed_ms:
                    leg = item
                else:
                    break
            kind, start_ms, start_dist, leg_dist, v0, vp, t_acc, t_cr, t_dec, d_acc, d_cr = leg
            if kind == "park" or leg_dist <= 0.0:
                dist, driving = start_dist, False
            else:
                t = min((elapsed_ms - start_ms) / 1000.0, t_acc + t_cr + t_dec)
                if t <= t_acc:
                    s = v0 * t + 0.5 * ACCEL_MPS2 * t * t
                elif t <= t_acc + t_cr:
                    s = d_acc + vp * (t - t_acc)
                else:
                    u = t - t_acc - t_cr
                    s = d_acc + d_cr + vp * u - 0.5 * BRAKE_MPS2 * u * u
                dist, driving = min(planned_m, start_dist + max(0.0, min(s, leg_dist))), True
        return {"name": self.name, "elapsed_s": round(elapsed_ms / 1000.0, 1),
                "total_s": round(total_ms / 1000.0, 1), "distance_m": round(dist, 1),
                "planned_m": round(planned_m, 1), "state": "driving" if (driving and powered) else "parked"}


def world_elapsed_ms(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return max(0, (int(data["utc_ns"]) - int(data["route_start_ns"])) // 1_000_000)
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def format_sse(event, payload):
    return f"event: {event}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode("utf-8")


def allowed_hosts(port):
    return {f"127.0.0.1:{port}", f"localhost:{port}"} | ({"127.0.0.1", "localhost"} if port == 80 else set())


class _LoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # A browser drops in-flight requests all the time (a newer OLED frame
        # replaces the old one, a reload, a closed tab). Those are not errors
        # worth a traceback in the run log (#27); anything else still prints.
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class WebServer:
    """Stdlib loopback HTTP + SSE control server for run.py --web."""

    def __init__(self, *, port=0, state_dir, enqueue_command, initial_state=None,
                 initial_route=None, asset_dir=None, command_timeout=COMMAND_TIMEOUT):
        self._requested_port = self.port = int(port)
        self.state_dir, self._enqueue_command, self._command_timeout = Path(state_dir), enqueue_command, float(command_timeout)
        self.token = secrets.token_urlsafe(32)
        assets = Path(asset_dir) if asset_dir else ASSET_DIR
        index_html = (assets / "index.html").read_text(encoding="utf-8")
        if "__EMU_TOKEN__" not in index_html:
            raise RuntimeError("web/index.html is missing the __EMU_TOKEN__ placeholder")
        self._assets = {
            "/": (index_html.replace("__EMU_TOKEN__", self.token).encode("utf-8"), "text/html; charset=utf-8"),
            "/style.css": ((assets / "style.css").read_bytes(), "text/css; charset=utf-8"),
            "/app.js": ((assets / "app.js").read_bytes(), "application/javascript; charset=utf-8"),
        }
        self._lock = threading.Lock()
        self._state, self._route = dict(initial_state or {}), dict(initial_route or {})
        self._logs, self._replies = deque(maxlen=MAX_RECENT_LOGS), deque(maxlen=MAX_REPLIES)
        self._subscribers, self._oled_bytes, self.oled_version = set(), None, 0
        self._closing, self._httpd, self._thread = False, None, None

    @property
    def url(self):
        return f"http://localhost:{self.port}/"

    def start(self):
        web = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            _body_read = False

            def log_message(self, format, *args):
                return

            def _drain_small_body(self):
                if self.command != "POST" or self._body_read:
                    return
                self._body_read = True
                try:
                    n = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    return
                if 0 < n <= MAX_DRAIN_BODY:
                    self.rfile.read(n)

            def _send(self, code, body, ctype, head_only=False):
                self._drain_small_body()
                self.close_connection = True
                self.send_response(code)
                for k, v in SEC_HEADERS:
                    self.send_header(k, v)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if not head_only and body:
                    self.wfile.write(body)

            def _json(self, code, payload):
                self._send(code, json.dumps(payload, separators=(",", ":")).encode("utf-8"), "application/json; charset=utf-8")

            def _err(self, code, msg):
                self._json(code, {"ok": False, "reply": f"error {msg}"})

            def _check_host(self):
                if (self.headers.get("Host") or "").strip().lower() in allowed_hosts(web.port):
                    return True
                self._send(403, b"forbidden host\n", "text/plain; charset=utf-8")
                return False

            def _serve_get(self, head_only):
                if not self._check_host():
                    return
                path = urllib.parse.urlsplit(self.path).path
                if path in web._assets:
                    self._send(200, *web._assets[path], head_only)
                elif path == "/oled.png":
                    self._send(200, web.read_oled(), "image/png", head_only)
                elif path == "/events" and not head_only:
                    self._serve_sse()
                elif path == "/command":
                    self._send(405, b"method not allowed\n", "text/plain; charset=utf-8", head_only)
                else:
                    self._send(404, b"not found\n", "text/plain; charset=utf-8", head_only)

            def _serve_sse(self):
                sub, snapshot = web._subscribe()
                if sub is None:
                    return self._send(503, b"shutting down\n", "text/plain; charset=utf-8")
                self.close_connection = True
                try:
                    self.send_response(200)
                    for k, v in SEC_HEADERS:
                        self.send_header(k, v)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(format_sse("snapshot", snapshot))
                    self.wfile.flush()
                    while True:
                        try:
                            chunk = sub.get(timeout=KEEPALIVE_SECONDS)
                        except queue.Empty:
                            chunk = b": keepalive\n\n"
                        if chunk is None:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except OSError:
                    pass
                finally:
                    web._unsubscribe(sub)

            def do_GET(self):
                self._serve_get(False)

            def do_HEAD(self):
                self._serve_get(True)

            def do_POST(self):
                if not self._check_host():
                    return
                if urllib.parse.urlsplit(self.path).path != "/command":
                    return self._send(404, b"not found\n", "text/plain; charset=utf-8")
                origin = self.headers.get("Origin")
                if origin is not None and origin.strip().lower() not in {f"http://{h}" for h in allowed_hosts(web.port)}:
                    return self._err(403, "forbidden origin")
                if not hmac.compare_digest(self.headers.get(TOKEN_HEADER) or "", web.token):
                    return self._err(403, "invalid token")
                if (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
                    return self._err(415, "Content-Type must be application/json")
                raw_len = self.headers.get("Content-Length")
                if self.headers.get("Transfer-Encoding") or raw_len is None:
                    return self._err(411, "Content-Length required")
                try:
                    length = int(raw_len)
                except ValueError:
                    length = -1
                if length < 0:
                    return self._err(400, "invalid Content-Length")
                if length > MAX_COMMAND_BODY:
                    return self._err(413, "request body too large")
                self._body_read = True
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    return self._err(400, "invalid JSON")
                cmd = payload.get("command").strip() if isinstance(payload, dict) and isinstance(payload.get("command"), str) else ""
                if not cmd or any(ch in cmd for ch in ("\r", "\n", "\x00")):
                    return self._err(400, "invalid command")
                if web._closing:
                    return self._err(503, "runner shutting down")
                req = CommandRequest(command=cmd, done=threading.Event())
                web._enqueue_command(req)
                if not req.done.wait(timeout=web._command_timeout):
                    return self._err(504, "command timed out")
                self._json(200, {"ok": req.reply.startswith("ok"), "reply": req.reply})

            def _reject(self):
                if self._check_host():
                    self._send(405, b"method not allowed\n", "text/plain; charset=utf-8")

            do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _reject

        self._httpd = _LoopbackHTTPServer(("127.0.0.1", self._requested_port), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.2},
                                        name="web-ui", daemon=True)
        self._thread.start()
        return self.port

    def _subscribe(self):
        with self._lock:
            if self._closing:
                return None, None
            sub = queue.Queue(maxsize=SSE_QUEUE_SIZE)
            self._subscribers.add(sub)
            return sub, {"state": dict(self._state), "route": dict(self._route),
                         "oled_version": self.oled_version, "replies": list(self._replies), "logs": list(self._logs)}

    def _unsubscribe(self, sub):
        with self._lock:
            self._subscribers.discard(sub)

    @staticmethod
    def _put(sub, item):
        if sub.full():
            try:
                sub.get_nowait()
            except queue.Empty:
                pass
        try:
            sub.put_nowait(item)
        except queue.Full:
            pass

    def _broadcast_locked(self, chunk):
        for sub in list(self._subscribers):
            self._put(sub, chunk)

    def push_log(self, ts, stream, line):
        entry = {"ts": ts, "stream": stream, "line": line}
        with self._lock:
            self._logs.append(entry)
            if stream == "control":
                self._replies.append({"ts": ts, "reply": line, "ok": line.startswith("ok")})
            if not self._closing:
                self._broadcast_locked(format_sse("log", entry))

    def _set_channel(self, attr, event, data):
        snapshot = dict(data)
        with self._lock:
            if snapshot != getattr(self, attr):
                setattr(self, attr, snapshot)
                if not self._closing:
                    self._broadcast_locked(format_sse(event, snapshot))

    def update_state(self, state):
        self._set_channel("_state", "state", state)

    def update_route(self, route):
        self._set_channel("_route", "route", route)

    def _load_oled_file(self):
        path = self.state_dir / "oled.png"
        try:
            data = path.read_bytes() if (path.is_file() and not path.is_symlink()) else b""
        except OSError:
            return None
        return data if data.startswith(b"\x89PNG") else None

    def read_oled(self):
        data = self._load_oled_file()
        if data is not None:
            return data
        with self._lock:
            return self._oled_bytes or BLANK_OLED_PNG

    def poll_oled(self):
        data = self._load_oled_file()
        if data is None:
            return False
        with self._lock:
            if data == self._oled_bytes:
                return False
            self._oled_bytes = data
            self.oled_version += 1
            if not self._closing:
                self._broadcast_locked(format_sse("oled", {"v": self.oled_version}))
            return True

    def notify_shutdown(self):
        with self._lock:
            if self._closing:
                return
            self._closing = True
            msg = format_sse("shutdown", {"reason": "stopped"})
            for sub in list(self._subscribers):
                self._put(sub, msg)
                self._put(sub, None)

    def close(self):
        self.notify_shutdown()
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
