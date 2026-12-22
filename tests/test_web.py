"""Local unit tests for the --web HTTP/SSE server, route progress, and GPS status."""

import http.client
import importlib.util
import json
from pathlib import Path
import queue
import re
import socket
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


web_ui = _load("web_ui", "esp-emu/web_ui.py")
runner = _load("emu_runner_web", "esp-emu/run.py")
gps_sim = _load("gps_sim_web", "esp-emu/gps_sim.py")


class WebServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.cmd_queue, self.calls = queue.Queue(), []
        self.ctl = runner.Controller(
            sd_path=self.state / "sd.img", has_board=True, emu_running=lambda: True,
            emu_control=lambda c: (self.calls.append(("emu", c)), "ok")[1],
            gps_control=lambda c: (self.calls.append(("gps", c)), "ok")[1],
            board_control=lambda c: (self.calls.append(("board", c)), "ok")[1],
            stop_server=lambda: self.calls.append(("server", "stop")),
            start_server=lambda tok, err: self.calls.append(("server", "start", tok, err)),
            power_cut=lambda: self.calls.append(("power_cut",)),
        )
        self.stop_worker = threading.Event()
        self.server = web_ui.WebServer(
            port=0, state_dir=self.state,
            enqueue_command=lambda req: self.cmd_queue.put(("web_command", req)),
            initial_state=self.ctl.snapshot(board="web-test", powered=True),
            initial_route={"name": "quick_trip.route", "elapsed_s": 0.0, "total_s": 48.0,
                           "distance_m": 0.0, "planned_m": 300.0, "state": "parked"},
            command_timeout=3.0,
        )
        self.port = self.server.start()
        self.addCleanup(lambda: (self.stop_worker.set(), self.server.close()))

        def worker():
            while not self.stop_worker.is_set():
                try:
                    kind, req = self.cmd_queue.get(timeout=0.05)
                except queue.Empty:
                    continue
                if kind == "web_command":
                    req.reply = self.ctl.execute(req.command)
                    self.server.update_state(self.ctl.snapshot(board="web-test", powered=True))
                    req.done.set()

        threading.Thread(target=worker, daemon=True).start()

    def request(self, method, path, body=None, headers=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = dict(headers or {})
            if host is not None:
                hdrs["Host"] = host
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, resp.headers, resp.read()
        finally:
            conn.close()

    def _check_sec(self, headers):
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertIn("default-src 'self'", headers.get("Content-Security-Policy", ""))
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")

    def test_routing_assets_oled_and_security_headers(self):
        for path, ctype in (("/", "text/html"), ("/style.css", "text/css"),
                            ("/app.js", "application/javascript"), ("/oled.png", "image/png")):
            status, headers, body = self.request("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn(ctype, headers.get("Content-Type", ""))
            self._check_sec(headers)
            if path == "/":
                m = re.search(r'name="emu-token" content="([^"]+)"', body.decode("utf-8"))
                self.assertEqual(m and m.group(1), self.server.token)
            if path == "/oled.png":
                self.assertTrue(body.startswith(b"\x89PNG"))
        self.assertEqual(self.request("GET", "/", host=f"localhost:{self.port}")[0], 200)
        for bad in ("/../state/web-01/run.json", "/%2e%2e/run.py", "/run.py", "/etc/passwd"):
            status, headers, _ = self.request("GET", bad)
            self.assertEqual(status, 404, bad)
            self._check_sec(headers)
        self.assertEqual(self.request("GET", "/command")[0], 405)
        self.assertEqual(self.request("DELETE", "/")[0], 405)
        self.assertEqual(self.request("POST", "/other")[0], 404)

    def test_host_token_origin_content_type_and_body_limits(self):
        json_tok = {"Content-Type": "application/json", web_ui.TOKEN_HEADER: self.server.token}
        for bad_host in (f"evil.example:{self.port}", "127.0.0.1:9999", "localhost"):
            self.assertEqual(self.request("GET", "/", host=bad_host)[0], 403)
            self.assertEqual(self.request("POST", "/command", b'{"command":"help"}', json_tok, bad_host)[0], 403)
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.sendall(b"GET / HTTP/1.0\r\n\r\n")
            self.assertIn(b"403", sock.recv(512))
        self.assertEqual(self.request("POST", "/command", b'{"command":"help"}', {"Content-Type": "application/json"})[0], 403)
        self.assertEqual(self.request("POST", "/command", b'{"command":"help"}',
                                      {"Content-Type": "application/json", web_ui.TOKEN_HEADER: "wrong"})[0], 403)
        self.assertEqual(self.request("POST", "/command", b'{"command":"help"}',
                                      {**json_tok, "Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.request("POST", "/command", b"command=help",
                                      {"Content-Type": "application/x-www-form-urlencoded"})[0], 403)
        self.assertEqual(self.request("POST", "/command", b"command=help",
                                      {"Content-Type": "application/x-www-form-urlencoded",
                                       web_ui.TOKEN_HEADER: self.server.token})[0], 415)
        big = json.dumps({"command": "a" * (web_ui.MAX_COMMAND_BODY + 50)}).encode("utf-8")
        self.assertEqual(self.request("POST", "/command", big, json_tok)[0], 413)
        for bad_body in (b"not-json", b"{}", b'{"command":""}', b'{"command":"sd out\\nquit"}'):
            self.assertEqual(self.request("POST", "/command", bad_body, json_tok)[0], 400)

    def test_post_command_reaches_queue_and_updates_controller(self):
        hdrs = {"Content-Type": "application/json; charset=utf-8", web_ui.TOKEN_HEADER: self.server.token,
                "Origin": f"http://localhost:{self.port}"}
        status, headers, body = self.request("POST", "/command", b'{"command":"sd out"}', hdrs, f"localhost:{self.port}")
        self.assertEqual((status, json.loads(body)), (200, {"ok": True, "reply": "ok sd out"}))
        self._check_sec(headers)
        self.assertFalse(self.ctl.sd_inserted)
        self.assertIn(("emu", "sd eject"), self.calls)
        self.assertEqual(json.loads(self.request("POST", "/command", b'{"command":"usb off"}', hdrs)[2]),
                         {"ok": True, "reply": "ok usb off"})
        self.assertFalse(self.ctl.usb_on)
        err = json.loads(self.request("POST", "/command", b'{"command":"bogus"}', hdrs)[2])
        self.assertFalse(err["ok"])
        self.assertTrue(err["reply"].startswith("error "))

    def test_sse_framing_snapshot_live_events_and_oled_refresh(self):
        self.assertEqual(web_ui.format_sse("log", {"a": 1}), b'event: log\ndata: {"a":1}\n\n')
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/events")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))

        def read_event():
            ev, data = "", ""
            while True:
                line = resp.fp.readline().decode("utf-8")
                if line in ("", "\n", "\r\n"):
                    return (ev, json.loads(data)) if ev else (None, None)
                if line.startswith("event: "):
                    ev = line[7:].strip()
                elif line.startswith("data: "):
                    data = line[6:].strip()

        name, snap = read_event()
        self.assertEqual((name, snap["state"]["board"], snap["route"]["name"]), ("snapshot", "web-test", "quick_trip.route"))
        self.server.push_log("2026-01-01T00:00:01.000+00:00", "serial", "hello")
        self.assertEqual(read_event(), ("log", {"ts": "2026-01-01T00:00:01.000+00:00", "stream": "serial", "line": "hello"}))
        (self.state / "oled.png").write_bytes(b"\x89PNG\r\n\x1a\nfakeframe")
        self.assertTrue(self.server.poll_oled())
        self.assertEqual(read_event(), ("oled", {"v": 1}))
        self.assertEqual(self.request("GET", "/oled.png?v=1")[2], b"\x89PNG\r\n\x1a\nfakeframe")
        self.server.update_route({"name": "quick_trip.route", "elapsed_s": 25.0, "total_s": 48.0,
                                  "distance_m": 100.0, "planned_m": 300.0, "state": "driving"})
        self.assertEqual(read_event()[1]["state"], "driving")
        self.server.notify_shutdown()
        self.assertEqual(read_event()[0], "shutdown")
        conn.close()


class DroppedRequestTests(unittest.TestCase):
    def test_dropped_browser_requests_skip_the_traceback_but_other_errors_print(self):
        server = web_ui._LoopbackHTTPServer.__new__(web_ui._LoopbackHTTPServer)
        base = "socketserver.BaseServer.handle_error"
        for error in (BrokenPipeError(32, "Broken pipe"), ConnectionResetError(104, "reset"),
                      ConnectionAbortedError(103, "aborted")):
            with self.subTest(error=type(error).__name__), patch(base) as printed:
                try:
                    raise error
                except OSError:
                    server.handle_error(None, ("127.0.0.1", 1))
                printed.assert_not_called()
        with patch(base) as printed:
            try:
                raise ValueError("real bug")
            except ValueError:
                server.handle_error(None, ("127.0.0.1", 1))
            printed.assert_called_once()


class RouteAndGpsStatusTests(unittest.TestCase):
    def test_route_schedule_tracks_parked_driving_and_planned_totals(self):
        quick = web_ui.RouteSchedule.from_file(ROOT / "routes/quick_trip.route")
        self.assertEqual((quick.progress(5_000)["state"], quick.progress(5_000)["distance_m"]), ("parked", 0.0))
        mid = quick.progress(25_000)
        self.assertEqual(mid["state"], "driving")
        self.assertTrue(0.0 < mid["distance_m"] < 300.0)
        end = quick.progress(90_000)
        self.assertEqual((end["state"], end["distance_m"], end["planned_m"]), ("parked", 300.0, 300.0))
        self.assertAlmostEqual(web_ui.RouteSchedule.from_file(ROOT / "routes/town_drive.route").total_dist_m, 7616.0, delta=2.0)

    def test_gps_sim_control_socket_status_query(self):
        model = Mock(handle=1)
        model.lib.gps_duration_ms.return_value, model.lib.gps_distance_m.return_value = 48000, 300.0
        model.sky_now.return_value = "worst"
        world = Mock(utc_ns=1_800_025_000_000_000, route_start_ns=1_800_000_000_000_000)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        self.addCleanup(listener.close)
        peers, replies = {}, []

        def client():
            with socket.create_connection(("127.0.0.1", listener.getsockname()[1]), timeout=2) as sock:
                sock.sendall(b"status\n")
                replies.append(sock.makefile().readline().strip())

        t = threading.Thread(target=client)
        t.start()
        for _ in range(40):
            gps_sim.service_control(listener, peers, model, world, timeout=0.05)
            if replies:
                break
        t.join(timeout=2)
        for peer in list(peers):
            peer.close()
        self.assertEqual(json.loads(replies[0][3:]), {
            "elapsed_ms": 25000, "duration_ms": 48000, "distance_m": 300.0,
            "world_utc": gps_sim.utc_text(world.utc_ns), "sky": "worst",
        })
        model.sky_now.assert_called_once_with(1_800_025_000)

    def test_session_close_unblocks_pending_web_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "logs").mkdir()
            session = runner.Session(state, "tok")
            req = web_ui.CommandRequest(command="help", done=threading.Event())
            session.events.put(("web_command", req))
            session.close()
            self.assertTrue(req.done.is_set())
            self.assertIn("shutting down", req.reply)


if __name__ == "__main__":
    unittest.main()
