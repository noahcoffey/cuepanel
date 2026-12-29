"""Tests with a fake Wirecast and fake camera; nothing real is touched."""
import http.server
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import previews
import server


def fake_capture(names, ips, conn):
    """One picture for camera 0, then silence, then a crash."""
    conn.send((0, b"jpeg"))
    time.sleep(1.2)


class PreviewTest(unittest.TestCase):
    def test_pictures_expire_restart_and_stop_when_idle(self):
        p = previews.Previews(["a", "b"], [], fake_capture,
                              stale=0.6, idle=2.0, retry=0.1)
        p.start()
        time.sleep(0.5)
        self.assertEqual(p.frames, {})  # nobody watching: nothing started

        def wait(check, limit=15):
            end = time.monotonic() + limit
            while time.monotonic() < end:
                if check(p.view()):
                    return True
                time.sleep(0.05)
        self.assertTrue(wait(lambda v: v[0]))
        self.assertEqual(p.jpeg(0), b"jpeg")
        self.assertIsNone(p.view()[1])
        self.assertTrue(wait(lambda v: v == [None, None]))  # stale is hidden
        self.assertIsNone(p.jpeg(0))
        self.assertTrue(wait(lambda v: v[0] and v[0] > 1))  # child restarted
        time.sleep(4)
        last = p.frames[0][0]
        time.sleep(2)
        self.assertEqual(p.frames[0][0], last)              # idle: stopped


class FakeWirecast:
    """Layer 3 has two fixed cameras and one that moves (shot 33)."""
    NAMES = [["Clear Layer", "Logo"], ["Clear Layer", "Title"],
             ["A", "B", "PTZ (Chan 1, 127.0.0.1)", "Slides"],
             ["Clear Layer", "Mic"], ["Clear Layer", "Back"]]

    def __init__(self):
        self.live = [12, 21, 31, 42, 52]
        self.preview = list(self.live)
        self.log, self.delay, self.all = [], 0, False
        self.streaming = self.recording = self.autolive = False
        self.visible = [True] * 5

    def catalog(self):
        time.sleep(self.delay)
        return [[{"id": n * 10 + i, "name": name} for i, name in enumerate(names, 1)]
                for n, names in enumerate(self.NAMES, 1)]

    def status(self):
        return {"layers": [{"live": l, "preview": p, "visible": v} for l, p, v
                           in zip(self.live, self.preview, self.visible)],
                "streaming": self.streaming, "recording": self.recording,
                "autolive": self.autolive}

    def select(self, layer, shot):
        self.log.append(("select", layer, shot))
        self.preview[layer - 1] = shot

    def go(self, layer):
        self.log.append(("go", layer))
        for i in range(5) if self.all else [layer - 1]:
            self.live[i] = self.preview[i]


class FakeCamera:
    """VISCA over TCP, plus the web request that recalls a preset."""

    def __init__(self):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.got, self.recalled, self.refuse = [], [], False
        self.pan, self.steps = 0, []   # positions still to be reported
        self.mute = False              # True: will not say where it is
        fake = self

        class Web(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if "ptzctrl" in self.path:  # ignore anything else on this computer
                    fake.recalled.append(self.path)
                self.send_response(500 if fake.refuse else 200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass
        self.web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Web)
        for target in (self.run, self.web.serve_forever):
            threading.Thread(target=target, daemon=True).start()

    def close(self):
        self.sock.close()
        self.web.shutdown()
        self.web.server_close()

    def answer(self, data):
        if data[1] != 9:
            self.got.append(data)
            return b"\x90\x41\xff"
        if self.mute:
            return b"\x90\x60\x02\xff"
        if data[2] == 4:
            return b"\x90\x50" + server.nibbles(0) + b"\xff"
        if self.steps:
            self.pan = self.steps.pop(0)
        return b"\x90\x50" + server.nibbles(self.pan) + server.nibbles(-5) + b"\xff"

    def run(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                try:
                    while data := c.recv(64):
                        if not data.startswith(b"\x81"):  # unrelated local HTTP probes
                            break
                        c.sendall(self.answer(data))
                except OSError:
                    pass


class FakePreviews:
    def __init__(self):
        self.n = 0

    def view(self):
        return [1, 1, 1]

    def frame(self, index):
        self.n += 1
        return self.n, b"picture %d" % index

    def jpeg(self, index):
        return b"live"


CONFIG = {
    "pin": "123456",
    "shots": [{"match": "A", "label": "Ay"}, {"match": "B", "label": "Bee"},
              {"match": "PTZ", "label": "Mover"}, {"match": "Z", "label": "Zed"}],
    "named_shots": [
        {"name": "Wide", "shot": "A", "clear": True},
        {"name": "Table", "shot": "B", "clear": False},
        {"name": "One", "shot": "PTZ", "camera": "c", "preset": 1, "clear": True},
        {"name": "Five", "shot": "PTZ", "camera": "c", "preset": 5, "clear": False},
        {"name": "Also Five", "shot": "PTZ", "camera": "c", "preset": 5, "clear": True},
        {"name": "Gone", "shot": "Z", "clear": True}],
    "scene": {"1": "Logo", "4": "Mic", "5": "Back"},
    "clear_layer": {"2": "Clear Layer"},
}
WIDE, TABLE, ONE, FIVE, ALSO_FIVE, GONE = range(6)


class Panel(unittest.TestCase):
    TRAVEL = 1.0

    def setUp(self):
        self.wc, self.cam = FakeWirecast(), FakeCamera()
        self.worker = server.WirecastWorker(lambda: self.wc, timeout=1.0)
        self.camera = server.Camera(
            {"id": "c", "name": "C", "ip": "127.0.0.1", "port": self.cam.port,
             "http_port": self.cam.web.server_port}, travel=self.TRAVEL)
        self.stills = tempfile.TemporaryDirectory()
        self.app = server.App(CONFIG, self.worker, [self.camera], FakePreviews(),
                              Path(self.stills.name))
        self.app.pictures.focus = 0.05
        self.worker.start()
        self.camera.start()
        self.http = server.Server(("127.0.0.1", 0), server.make_handler(self.app))
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.cookie = None

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.cam.close()
        self.stills.cleanup()

    def call(self, path, body=None, ctype="application/json"):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.http.server_port}{path}",
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": ctype, "Cookie": self.cookie or ""})
        try:
            with urllib.request.urlopen(req, timeout=9) as r:
                if r.headers["Set-Cookie"]:
                    self.cookie = r.headers["Set-Cookie"].split(";")[0]
                raw = r.read()
                return r.status, raw if r.headers["Content-Type"] == "image/jpeg" else json.loads(raw)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def login(self):
        self.assertEqual(self.call("/api/login", {"pin": "123456"})[0], 200)

    def until(self, check, limit=6):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            state = self.call("/api/state")[1]
            if check(state):
                return state
            time.sleep(0.05)
        self.fail(f"never happened; last state: {state}")

    def tap(self, index):
        return self.call("/api/shot", {"index": index})

    def go(self):
        key = self.call("/api/state")[1]["key"]
        return self.call("/api/go", {"key": key})

    def ready(self):
        return self.until(lambda s: s["ok"] and s["next"] and not s["wait"])

    def put_live(self, index):
        self.assertEqual(self.tap(index), (200, {"ok": True}))
        self.ready()
        self.assertEqual(self.go(), (200, {"ok": True}))

    def move(self, gesture=1, **kw):
        body = {"camera": "c", "client": "x", "gesture": gesture, "speed": 5,
                "pan": 1, "tilt": 0, "zoom": 0, **kw}
        return self.call("/api/ptz/move", body)

    def looks(self, state):
        return [s["look"] for s in state["shots"]]


class ConfigTest(unittest.TestCase):
    def test_private_settings_survive_pin_generation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text('{"branding":{"name":"Studio"},"port":9876}')
            with mock.patch.object(server, "CONFIG", path):
                first = server.load_config()
                self.assertRegex(first["pin"], r"^\d{6}$")
                self.assertEqual(first["port"], 9876)
                self.assertEqual(first["branding"]["name"], "Studio")
                self.assertEqual(first, server.load_config())

    def test_branding_only_exposes_public_fields(self):
        page, _, mime = server.panel_assets({
            "pin": "private-pin", "branding": {"name": "<Studio>", "subtitle": "Event"}})
        self.assertIn(b"&lt;Studio&gt;", page)
        self.assertNotIn(b"private-pin", page)
        self.assertEqual(mime, "image/svg+xml")
        with self.assertRaises(ValueError):
            server.panel_assets({"branding": {"accent": "bad color"}})


class PanelTest(Panel):
    def test_auth(self):
        self.assertEqual(self.call("/api/state")[0], 401)
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.http.server_port}/logo", timeout=5) as r:
            self.assertEqual(r.read(4), b"<svg")  # shown on the PIN page
        for path in ("go", "shot", "easy", "plain", "pictures/start", "ptz/preset"):
            self.assertEqual(self.call("/api/" + path, {})[0], 401)
        self.assertEqual(self.call("/api/preview/0")[0], 401)
        self.assertEqual(self.call("/api/still/0")[0], 401)
        self.assertEqual(self.call("/api/login", {"pin": "123456"}, "text/plain")[0], 415)
        for _ in range(5):
            self.assertEqual(self.call("/api/login", {"pin": "0"})[0], 409)
        self.assertIn("Too many", self.call("/api/login", {"pin": "123456"})[1]["error"])

    def test_named_shot_lines_up_every_layer(self):
        self.login()
        self.wc.live = self.wc.preview = [11, 22, 31, 41, 51]
        self.wc.preview = list(self.wc.live)
        self.assertEqual(self.tap(TABLE)[0], 200)
        self.assertEqual(self.wc.preview, [12, 22, 32, 42, 52])  # layer 2 kept
        self.assertEqual(self.wc.live, [11, 22, 31, 41, 51])     # nothing live yet
        state = self.ready()
        self.assertEqual((state["live"]["name"], state["next"]["name"]), ("Wide", "Table"))
        self.assertEqual(sorted(state["also"]), ["Back", "Logo", "Mic"])
        self.assertEqual(self.go()[0], 200)
        self.assertEqual(self.wc.live, [12, 22, 32, 42, 52])
        self.assertEqual(self.wc.preview, [12, 22, 31, 42, 52])
        self.assertEqual(self.ready()["next"]["name"], "Wide")
        self.assertEqual(self.go()[0], 200)
        self.assertEqual((self.wc.live[2], self.wc.preview[2]), (31, 32))

    def test_native_global_swap_is_not_taken_twice(self):
        self.login()
        self.wc.live[4] = self.wc.preview[4] = 51

        def swap(layer):
            self.wc.log.append(("go", layer))
            self.wc.live, self.wc.preview = self.wc.preview, self.wc.live

        self.wc.go = swap
        self.put_live(TABLE)
        self.assertEqual((self.wc.live[2], self.wc.preview[2]), (32, 31))
        self.assertEqual([x for x in self.wc.log if x[0] == "go"], [("go", 5)])

    def test_return_can_be_disabled(self):
        self.login()
        self.app.config = dict(self.app.config, queue_previous_camera=False)
        self.put_live(TABLE)
        self.assertEqual(self.wc.live, self.wc.preview)
        self.assertEqual(self.go()[0], 409)

    def test_autolive_never_auto_selects_previous(self):
        self.login()
        self.tap(TABLE)
        self.wc.autolive = True
        self.assertEqual(self.go()[0], 200)
        self.assertEqual(self.wc.live, self.wc.preview)

    def test_return_waits_for_fade(self):
        self.login()
        self.wc.go = lambda layer: None
        self.put_live(TABLE)
        self.assertEqual(self.wc.preview[2], 32)
        self.wc.live[2] = 32
        self.until(lambda s: s["next"] and s["next"]["name"] == "Wide")

    def test_return_keeps_external_preview(self):
        self.login()
        def take(layer):
            self.wc.live[2], self.wc.preview[2] = 32, 33
        self.wc.go = take
        self.put_live(TABLE)
        self.assertEqual(self.wc.preview[2], 33)

    def test_return_does_not_recall_a_preset(self):
        self.login()
        self.put_live(ONE)
        self.put_live(TABLE)
        self.assertEqual(self.ready()["next"]["name"], "One")
        self.assertEqual(self.go()[0], 200)
        self.assertEqual(len(self.cam.recalled), 1)

    def test_go_that_takes_every_layer_is_pressed_once(self):
        self.login()
        self.wc.all = True
        self.wc.live = [11, 22, 31, 41, 51]
        self.wc.preview = list(self.wc.live)
        self.tap(TABLE)
        self.assertEqual(self.go()[0], 200)
        self.assertEqual([x for x in self.wc.log if x[0] == "go"], [("go", 5)])

    def test_checks_and_activity(self):
        self.login()
        self.tap(TABLE)
        state = self.ready()
        checks = {r["label"]: r["ok"] for r in state["checks"]}
        self.assertTrue(checks["Wirecast"])
        self.assertFalse(checks["Preset pictures"])
        self.assertFalse(checks["Zed preview"])
        self.assertTrue(checks["Layer 4 · Mic"])
        self.assertEqual(state["activity"][0]["action"], "Select Table")
        self.assertEqual(self.call("/api/go", {"key":"old"})[0], 409)
        self.assertIn("changed", self.ready()["activity"][0]["error"])

    def test_go_rejects_new_preset_on_same_feed(self):
        self.login()
        self.tap(ONE)
        old = self.ready()["key"]
        layers = list(self.wc.preview)
        self.tap(ALSO_FIVE)
        new = self.ready()["key"]
        self.assertEqual(layers, self.wc.preview)
        self.assertNotEqual(old, new)
        self.assertEqual(self.call("/api/go", {"key": old})[0], 409)
        self.assertEqual(self.wc.live[2], 31)
        self.assertEqual(self.call("/api/go", {"key": new})[0], 200)

    def test_go_refuses_if_next_changed(self):
        self.login()
        self.tap(TABLE)
        key = self.call("/api/state")[1]["key"]
        self.wc.preview[2] = 34  # the Stream Deck picked something else
        code, reply = self.call("/api/go", {"key": key})
        self.assertEqual(code, 409)
        self.assertIn("changed", reply["error"])
        self.assertEqual(self.wc.live[2], 31)

    def test_missing_shots(self):
        self.login()
        self.assertEqual(self.tap(GONE)[0], 409)
        self.assertEqual(self.tap(99)[0], 409)
        self.assertEqual(self.wc.log, [])
        self.wc.NAMES = [["Clear Layer"], *self.wc.NAMES[1:]]  # no logo
        state = self.until(lambda s: s["notes"])
        self.assertIn("Logo", " ".join(state["notes"]))
        self.assertEqual(self.looks(state)[GONE], "missing")
        self.assertEqual(self.tap(TABLE)[0], 200)

    def test_says_which_plain_cameras_can_be_moved(self):
        self.login()
        state = self.until(lambda s: s["ok"])
        self.assertEqual([p["camera"] for p in state["plain"]
                          if p["label"] in ("Mover", "Zed")], ["c", None])

    def test_plain_camera_keeps_the_microphone_and_logo(self):
        self.login()
        self.wc.live = [11, 22, 31, 41, 51]  # the Stream Deck cleared these
        self.wc.preview = list(self.wc.live)
        self.assertEqual(self.call("/api/plain", {"index": 1})[0], 200)
        self.assertEqual(self.wc.preview, [12, 22, 32, 42, 52])

    def test_says_why_it_cannot_connect_and_keeps_trying(self):
        tries = []

        def factory():
            tries.append(1)
            if len(tries) == 1:
                raise RuntimeError("Invalid class string")
            return self.wc
        worker = server.WirecastWorker(factory, timeout=1.0)
        worker.start()
        time.sleep(0.3)
        self.assertIn("Is it installed?", worker.view()["error"])
        with self.assertRaisesRegex(server.UserError, "Invalid class string"):
            worker.submit("read")
        time.sleep(3.2)
        self.assertTrue(worker.submit("read")["layers"])

    def test_slow_command_is_cut_short(self):
        self.login()
        self.wc.live = [11, 22, 31, 41, 51]
        self.wc.preview = list(self.wc.live)
        self.tap(TABLE)
        real = self.wc.go

        def slow(layer):
            real(layer)
            time.sleep(1.2)
        self.wc.go = slow
        self.assertEqual(self.go()[0], 409)
        time.sleep(0.5)
        self.assertEqual([x for x in self.wc.log if x[0] == "go"], [("go", 5)])

    def test_no_stream_or_record_commands(self):
        self.login()
        for name in ("stream", "broadcast", "record", "save", "select"):
            self.assertEqual(self.call("/api/" + name, {})[0], 409)
        self.assertEqual(self.wc.log, [])

    def test_late_command_is_dropped(self):
        self.login()
        self.wc.delay = 2.5
        first = threading.Thread(target=self.tap, args=(WIDE,))
        first.start()
        time.sleep(0.3)
        self.assertEqual(self.call("/api/plain", {"index": 1})[0], 409)
        self.wc.delay = 0
        first.join()
        time.sleep(1)
        self.assertEqual(self.wc.log, [])

    def test_old_config_file_still_works(self):
        """Accept settings from earlier installations."""
        old = {"pin": "1", "layers": [3], "previews": True, "shots": [],
               "cameras": [{"id": "left", "name": "L", "ip": "192.0.2.1", "port": 5678}]}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text(json.dumps(old), encoding="utf-8-sig")
            with mock.patch.object(server, "CONFIG", path):
                config = server.load_config()
        self.assertEqual(len(config["named_shots"]), 13)
        server.App(config, self.worker, server.make_cameras(config, path=None))

    def test_positions_are_remembered_between_runs(self):
        config = {**server.DEFAULTS, "preset_seconds": 1}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "positions.json"
            first = server.make_cameras(config, path=path)[0]
            first.learned[4] = (100, -20, 300)
            first.on_learn()
            again = server.make_cameras(config, path=path)
            self.assertEqual(again[0].learned, {4: (100, -20, 300)})
            self.assertEqual(again[1].learned, {})
            path.write_text("damaged")
            self.assertEqual(server.make_cameras(config, path=path)[0].learned, {})


class HandControlTest(Panel):
    def test_live_requires_explicit_permission(self):
        self.login()
        self.wc.live[2] = 33
        self.assertEqual(self.move()[0], 409)
        self.assertEqual(self.move(allowLive="false")[0], 409)
        self.assertEqual(self.move(allowLive=True)[0], 200)
        self.wc.live[2] = 31
        self.assertEqual(self.move(allowLive=True)[0], 409)
        self.assertEqual(self.call("/api/ptz/stop",
                                   {"camera":"c", "client":"x", "gesture":1})[0], 200)

    def test_move_stop_and_late_heartbeat(self):
        self.login()
        self.assertEqual(self.move()[0], 200)
        time.sleep(0.2)
        self.assertEqual(self.cam.got[-1][6:8], b"\x02\x03")
        self.call("/api/ptz/stop", {"camera": "c", "client": "x", "gesture": 1})
        self.move()
        time.sleep(0.3)
        self.assertEqual(len(self.cam.got), 2)
        self.assertEqual(self.cam.got[-1][6:8], b"\x03\x03")

    def test_watchdog_stops_camera(self):
        self.login()
        self.move()
        time.sleep(1.3)
        self.assertEqual(self.cam.got[-1][6:8], b"\x03\x03")
        self.assertEqual(self.camera.applied, server.STILL)

    def test_zoom_and_preset(self):
        self.login()
        self.assertEqual(self.call("/api/ptz/preset", {"camera": "c", "number": 0})[0], 409)
        self.assertEqual(self.call("/api/ptz/preset", {"camera": "c", "number": 3})[0], 200)
        self.assertEqual(self.cam.recalled, ["/cgi-bin/ptzctrl.cgi?ptzcmd&poscall&3"])
        self.move(pan=0, zoom=-1)
        time.sleep(0.2)
        self.assertEqual(self.cam.got[-1], bytes([0x81, 1, 4, 7, 0x33, 0xFF]))


class ProtectionTest(Panel):
    def test_live_camera_is_never_sent_to_a_preset(self):
        self.login()
        self.put_live(ONE)
        before = len(self.cam.recalled)
        state = self.until(lambda s: s["live"] and s["live"]["name"] == "One")
        self.assertEqual(self.looks(state)[ONE:GONE], ["live", "locked", "locked"])
        code, reply = self.tap(FIVE)
        self.assertEqual(code, 409)
        self.assertIn("is live", reply["error"])
        self.assertEqual(self.call("/api/ptz/preset", {"camera": "c", "number": 5})[0], 409)
        self.assertEqual(len(self.cam.recalled), before)
        self.assertEqual(self.wc.preview[2], 31)  # previous camera stays queued

    def test_numbered_preset_moves_and_lines_up_the_camera(self):
        self.login()
        self.wc.live = [11, 22, 31, 41, 51]
        self.wc.preview = list(self.wc.live)
        self.assertEqual(self.call("/api/ptz/preset", {"camera": "c", "number": 7})[0], 200)
        self.assertEqual([p[-1] for p in self.cam.recalled], ["7"])
        self.assertEqual(self.wc.preview, [12, 22, 33, 42, 52])
        self.assertEqual(self.wc.live[2], 31)
        state = self.until(lambda s: s["next"])
        self.assertEqual((state["next"]["name"], state["wait"]),
                         ("Mover", "C is still moving"))
        self.ready()
        self.assertEqual(self.go()[0], 200)
        self.assertEqual(self.wc.live[2], 33)

    def test_numbered_preset_that_fails_lines_up_nothing(self):
        self.login()
        self.cam.refuse = True
        self.assertEqual(self.call("/api/ptz/preset", {"camera": "c", "number": 7})[0], 409)
        self.assertEqual(self.wc.log, [])

    def test_shot_with_the_same_view_is_allowed_while_live(self):
        """Two labels: same camera, same preset, so nothing would move."""
        self.login()
        self.put_live(FIVE)
        self.wc.live[1] = self.wc.preview[1] = 22  # a title is up
        before = len(self.cam.recalled)
        state = self.until(lambda s: s["live"] and s["live"]["name"] == "Five")
        self.assertEqual(self.looks(state)[ALSO_FIVE], "open")
        self.assertEqual(self.tap(ALSO_FIVE)[0], 200)
        state = self.until(lambda s: s["next"])
        self.assertEqual((state["next"]["name"], state["wait"]), ("Also Five", None))
        self.assertEqual(self.go()[0], 200)
        self.assertEqual(self.wc.live[1], 21)
        self.assertEqual(len(self.cam.recalled), before)

    def test_same_view_is_refused_once_the_live_camera_was_nudged(self):
        self.login()
        self.put_live(FIVE)
        self.cam.pan = 300
        self.until(lambda s: s["live"]["name"] == "Mover")
        self.assertEqual(self.tap(ALSO_FIVE)[0], 409)

    def test_live_on_any_visible_layer_counts(self):
        self.login()
        self.wc.NAMES = [*self.wc.NAMES[:1], ["Clear Layer", "PTZ (Chan 1, 127.0.0.1)"],
                         *self.wc.NAMES[2:]]
        self.wc.live[1] = self.wc.preview[1] = 22
        self.assertEqual(self.tap(ONE)[0], 409)
        self.wc.visible[1] = False
        time.sleep(server.UNLOCK_AFTER + 0.1)
        self.assertEqual(self.tap(ONE)[0], 200)

    def test_locked_until_well_after_it_leaves_live(self):
        self.login()
        self.put_live(ONE)
        self.put_live(TABLE)
        self.assertEqual(self.tap(FIVE)[0], 409)
        self.until(lambda s: self.looks(s)[FIVE] == "open")
        self.assertEqual(self.tap(FIVE)[0], 200)

    def test_locked_during_a_fade_to_it(self):
        """Wirecast may call a shot live only when the fade is over."""
        self.login()
        self.assertEqual(self.tap(ONE)[0], 200)
        self.ready()
        self.wc.go = lambda layer: self.wc.log.append(("go", layer))
        self.assertEqual(self.go()[0], 200)
        self.assertEqual(self.wc.live[2], 31)  # not reported live yet
        before = len(self.cam.recalled)
        self.assertEqual(self.tap(FIVE)[0], 409)
        self.assertEqual(len(self.cam.recalled), before)

    def test_state_is_checked_at_the_moment_of_the_tap(self):
        self.login()
        self.until(lambda s: self.looks(s)[ONE] == "open")
        self.wc.live[2] = 33  # the Stream Deck just took it live
        self.assertEqual(self.tap(ONE)[0], 409)
        self.assertEqual(self.cam.recalled, [])

    def test_unknown_wirecast_state_moves_nothing(self):
        self.login()

        def closed():
            raise server.UserError("Wirecast is not running")
        self.wc.status = closed
        self.assertEqual(self.tap(ONE)[0], 409)
        self.assertEqual(self.call("/api/ptz/preset", {"camera": "c", "number": 5})[0], 409)
        self.assertEqual(self.cam.recalled, [])

    def test_autolive_refuses_shots_that_move(self):
        self.login()
        self.wc.autolive = True
        self.assertEqual(self.tap(ONE)[0], 409)
        self.assertEqual((self.cam.recalled, self.wc.log), ([], []))
        self.assertEqual(self.tap(TABLE)[0], 200)

    def test_failed_move_does_not_line_up_the_shot(self):
        self.login()
        self.cam.refuse = True
        code, reply = self.tap(ONE)
        self.assertEqual(code, 409)
        self.assertIn("did not move", reply["error"])
        self.assertEqual(self.wc.log, [])
        time.sleep(self.TRAVEL + 1)
        self.assertEqual(self.camera.learned, {})


class SimpleViewTest(Panel):
    """Shots only: the panel picks a camera that is not live."""
    READER, SOLO, WALL, WIDE_SHOT = range(4)

    def setUp(self):
        super().setUp()
        self.second = server.Camera(
            {"id": "d", "name": "D", "ip": "192.0.2.9", "port": 1}, travel=self.TRAVEL)
        self.second._recall = lambda n: self.second_recalls.append(n)
        self.second._read_position = lambda: (0, 0, 0)
        self.second_recalls = []
        self.second.start()
        self.wc.NAMES = [*self.wc.NAMES[:2],
                         ["A", "B", "PTZ (Chan 1, 127.0.0.1)", "TWO (Chan 1, 192.0.2.9)"],
                         *self.wc.NAMES[3:]]
        both = {**CONFIG, "named_shots": CONFIG["named_shots"] + [
            {"name": "Two", "shot": "TWO", "camera": "d", "preset": 2, "clear": True}],
            "easy_shots": [
                {"name": "Presenter", "clear": True, "from": [
                    {"camera": "c", "preset": 1}, {"camera": "d", "preset": 6}]},
                {"name": "Solo", "clear": True, "from": [{"camera": "c", "preset": 3}]},
                {"name": "Wall", "clear": True, "from": [
                    {"camera": "d", "preset": 7}, {"camera": "gone", "preset": 7}]},
                {"name": "Wide", "clear": True, "from": [{"shot": "A"}]}]}
        self.app.__init__(both, self.worker, [self.camera, self.second],
                          FakePreviews(), Path(self.stills.name))
        self.login()

    def pick(self, index):
        return self.call("/api/easy", {"index": index})

    def easy(self, state):
        return [s["look"] for s in state["easy"]["shots"]]

    def easy_live(self, index):
        self.assertEqual(self.pick(index), (200, {"ok": True}))
        self.ready()
        self.assertEqual(self.go(), (200, {"ok": True}))

    def test_uses_the_camera_that_is_not_live(self):
        self.easy_live(self.SOLO)                       # camera c is live
        used = list(self.cam.recalled)
        self.until(lambda s: self.easy(s) == ["open", "live", "open", "next"])
        self.assertEqual(self.pick(self.READER)[0], 200)
        self.assertEqual(self.second_recalls, [6])
        self.assertEqual(self.cam.recalled, used)       # the live one never moved
        self.assertEqual(self.wc.preview[2], 34)
        state = self.ready()
        self.assertEqual((state["easy"]["live"]["name"], state["easy"]["next"]["name"]),
                         ("Solo", "Presenter"))

    def test_same_shot_works_from_the_other_side_too(self):
        self.easy_live(self.WALL)                       # camera d is live
        self.assertEqual(self.pick(self.READER)[0], 200)
        self.assertEqual(self.wc.preview[2], 33)
        self.assertEqual(self.second_recalls, [7])

    def test_disabled_when_only_the_live_camera_has_it(self):
        self.easy_live(self.READER)
        self.until(lambda s: self.easy(s) == ["live", "locked", "open", "next"])
        used = list(self.cam.recalled)
        code, reply = self.pick(self.SOLO)
        self.assertEqual(code, 409)
        self.assertNotIn("amera", reply["error"])
        self.assertEqual(self.cam.recalled, used)

    def test_other_camera_is_tried_if_one_does_not_answer(self):
        self.cam.refuse = True
        self.assertEqual(self.pick(self.READER)[0], 200)
        self.assertEqual((self.wc.preview[2], self.second_recalls), (34, [6]))

    def test_live_shot_can_be_tapped_to_change_your_mind(self):
        self.easy_live(self.READER)
        self.assertEqual(self.pick(self.WALL)[0], 200)
        used = list(self.cam.recalled)
        self.assertEqual(self.pick(self.READER)[0], 200)
        self.assertEqual(self.wc.preview, self.wc.live)
        self.assertEqual(self.cam.recalled, used)

    def test_every_default_shot_can_be_used(self):
        config = server.DEFAULTS
        named = {(s["shot"], s.get("preset")) for s in config["named_shots"]}
        app = server.App({**config, "pin": "1"}, self.worker,
                         server.make_cameras(config, path=None))
        for e in app.easy:
            self.assertTrue(e["from"])
            for o in e["from"]:
                self.assertIn((o["shot"], o.get("preset")), named)


class ArrivalTest(Panel):
    TRAVEL = 2.5

    def timed(self, index):
        self.until(lambda s: self.camera.position is not None or self.cam.mute)
        start = time.monotonic()
        self.assertEqual(self.tap(index)[0], 200)
        state = self.until(lambda s: s["next"])
        self.assertIn("still moving", state["wait"])
        self.assertEqual(self.go()[0], 409)
        self.assertNotEqual(self.wc.live[2], 33)
        self.ready()
        return time.monotonic() - start

    def test_gradual_movement_ends_soon_after_it_stops(self):
        self.login()
        self.cam.steps = [0] * 3 + [50, 100, 150, 200]
        self.assertLess(self.timed(ONE), 2.4)
        self.assertEqual(self.camera.learned[1][0], 200)

    def test_camera_that_reports_its_destination_gets_the_full_time(self):
        self.login()
        self.until(lambda s: self.camera.position is not None)
        self.cam.pan = 900  # one jump, long before it can really be there
        self.assertGreater(self.timed(ONE), 2.4)

    def test_camera_that_will_not_say_gets_the_full_time(self):
        self.login()
        self.cam.mute = True
        self.assertGreater(self.timed(ONE), 2.4)

    def test_moved_by_the_stream_deck(self):
        self.login()
        self.put_live(TABLE)
        self.call("/api/plain", {"index": 2})
        self.ready()
        self.cam.steps = list(range(100, 1000, 100))
        self.until(lambda s: s["wait"])
        self.camera.learned[1] = (900, -5, 0)
        self.assertEqual(self.ready()["next"]["name"], "One")  # recognised


class PicturesTest(Panel):
    TRAVEL = 0.5

    def done(self):
        return self.until(lambda s: not s["pictures"]["running"], 15)["pictures"]

    def test_takes_all_and_returns(self):
        self.login()
        self.cam.pan = 77
        self.until(lambda s: self.camera.position is not None)
        self.assertEqual(self.call("/api/pictures/start", {})[0], 200)
        self.assertEqual(self.tap(TABLE)[0], 409)  # everything else is paused
        self.assertEqual(self.move()[0], 409)
        self.assertEqual(self.done()["result"], "Pictures are ready")
        self.assertEqual([p[-1] for p in self.cam.recalled], ["1", "5"])
        self.assertEqual(self.cam.got[-2][6:14], server.nibbles(77) + server.nibbles(-5))
        self.assertEqual(self.call("/api/still/c-1"), (200, b"picture 2"))
        self.assertEqual(self.call("/api/still/fixed-A"), (200, b"picture 0"))
        self.assertEqual(self.call("/api/still/fixed-Z")[0], 404)
        self.assertEqual(self.call("/api/still/..%2f")[0], 404)
        state = self.call("/api/state")[1]
        self.assertTrue(all(s["picture"] for s in state["shots"][:5]))

    def test_refused_while_streaming_or_recording(self):
        self.login()
        for what in ("streaming", "recording"):
            setattr(self.wc, what, True)
            code, reply = self.call("/api/pictures/start", {})
            self.assertEqual(code, 409)
            self.assertIn(what, reply["error"])
            setattr(self.wc, what, False)
        self.assertEqual(self.cam.recalled, [])

    def test_stops_without_moving_back_if_streaming_starts(self):
        self.login()
        self.app.pictures.focus = 3
        self.call("/api/pictures/start", {})
        self.until(lambda s: self.cam.recalled)
        self.wc.streaming = True
        self.assertIn("streaming", self.done()["result"])
        self.assertEqual(len(self.cam.recalled), 1)
        self.assertEqual(self.cam.got, [])

    def test_picture_that_cannot_be_saved_is_only_missed(self):
        self.login()
        real = os.replace

        def stuck(a, b):
            if "c-1" in str(b):
                raise PermissionError("in use")
            real(a, b)
        with mock.patch("pictures.os.replace", stuck):
            self.call("/api/pictures/start", {})
            result = self.done()
        self.assertEqual(result["missed"], ["One"])
        self.assertEqual(self.call("/api/still/c-5")[0], 200)

    def test_cancel_moves_back(self):
        self.login()
        self.app.pictures.focus = 3
        self.call("/api/pictures/start", {})
        self.until(lambda s: self.cam.recalled)
        self.assertEqual(self.call("/api/pictures/cancel", {})[0], 200)
        self.assertEqual(self.done()["result"], "Cancelled")
        self.assertEqual(len(self.cam.got), 2)


if __name__ == "__main__":
    unittest.main()
