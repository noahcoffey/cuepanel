"""Practice copy of the panel: pretend Wirecast, pretend cameras, drawn pictures.

    python3 demo.py          then open http://localhost:8791 (PIN 0000)

Nothing here reaches real equipment, reads or writes config.json, or is started
by start.bat. It runs the real server.py and index.html.

Simulate different switching and camera reporting behaviors:
    --go-takes all|one         does one Go take every layer, or only its own?
    --position true|target     while moving, does a camera report where it is,
                               or already report where it is going?
Also: --streaming and --autolive start with those turned on.
"""
import argparse
import io
import tempfile
import threading
import time
from pathlib import Path

import server
from previews import Previews

PORT, PIN = 8791, "0000"
FIXED = ["Camera 1", "Camera 2", "Camera 3"]
LAYERS = [
    ["Clear Layer", "Logo"],
    ["Clear Layer", "Lower Third"],
    ["Clear Layer", *FIXED, "Camera L (Chan 1, 192.0.2.14)",
     "Camera R (Chan 1, 192.0.2.15)"],
    ["Clear Layer", "Microphone"],
    ["Clear Layer", "Background"],
]


class DemoWirecast:
    """Same methods as server.WirecastCom, held in memory."""

    def __init__(self, go_takes="one", streaming=False, autolive=False):
        self.go_takes, self.streaming, self.autolive = go_takes, streaming, autolive
        self.shots = [[{"id": 100 * n + i, "name": name}
                       for i, name in enumerate(names, 1)]
                      for n, names in enumerate(LAYERS, 1)]
        self.live = [s[1]["id"] for s in self.shots]
        self.live[1] = self.shots[1][0]["id"]
        self.preview = list(self.live)

    def catalog(self):
        return [[dict(s) for s in layer] for layer in self.shots]

    def status(self):
        return {"layers": [{"live": l, "preview": p, "visible": True}
                           for l, p in zip(self.live, self.preview)],
                "streaming": self.streaming, "recording": False,
                "autolive": self.autolive}

    def select(self, layer, shot):
        self.preview[layer - 1] = shot
        if self.autolive:
            self.go(layer)

    def go(self, layer):
        if self.go_takes == "all":
            self.live = list(self.preview)
        else:
            self.live[layer - 1] = self.preview[layer - 1]


class DemoHead:
    """A pan/tilt/zoom head that takes time to move and answers VISCA."""

    LIMITS = ((-1.0, 1.0), (-1.0, 1.0), (0.0, 1.0))
    PRESET_SPEED = 0.45  # units a second, so a preset takes up to a few seconds
    PRESETS = {1: (-0.6, -0.1, 0.7), 2: (-0.2, 0.0, 0.6), 3: (0.3, 0.1, 0.8),
               4: (0.1, -0.4, 0.5), 5: (0.0, 0.0, 0.0), 6: (0.8, 0.2, 0.3),
               7: (-0.9, 0.3, 0.2), 8: (0.5, -0.5, 0.9), 9: (-0.4, 0.5, 0.4),
               10: (0.9, -0.2, 0.6)}
    PAN, TILT, ZOOM = 2448, 1296, 16384  # VISCA units at full travel

    def __init__(self, position="true", clock=time.monotonic, presets=None):
        self.report, self.clock = position, clock
        self.presets = presets or self.PRESETS
        self.lock = threading.Lock()
        self.at = self.PRESETS[5]
        self.speed, self.target, self.then = (0.0, 0.0, 0.0), None, clock()

    def _advance(self):
        now = self.clock()
        dt, self.then = now - self.then, now
        if self.target:
            step = self.PRESET_SPEED * dt
            self.at = tuple(t if abs(t - a) <= step else a + step * (1 if t > a else -1)
                            for a, t in zip(self.at, self.target))
            if self.at == self.target:
                self.target = None
        else:
            self.at = tuple(max(lo, min(hi, a + v * dt)) for a, v, (lo, hi)
                            in zip(self.at, self.speed, self.LIMITS))

    def position(self):
        with self.lock:
            self._advance()
            return self.at

    def recall(self, number):
        if number not in self.presets:
            raise OSError("no such preset")
        with self.lock:
            self._advance()
            self.speed, self.target = (0.0, 0.0, 0.0), self.presets[number]

    def visca(self, p):
        """Carry out one packet and return the camera's reply."""
        with self.lock:
            self._advance()
            if p[1:4] == b"\x01\x06\x01":
                way = {1: -1, 2: 1, 3: 0}
                self.speed = (way[p[6]] * p[4] / 48, -way[p[7]] * p[5] / 40,
                              self.speed[2])
                self.target = None
            elif p[1:4] == b"\x01\x04\x07":
                zoom = {0: 0, 2: 1, 3: -1}[p[4] >> 4] * (1 + (p[4] & 15)) / 16
                self.speed = (*self.speed[:2], zoom)
                self.target = None
            elif p[1:4] in (b"\x01\x06\x02", b"\x01\x04\x47"):
                pan, tilt, zoom = self.target or self.at
                if p[2] == 6:
                    pan = server.signed(p[6:10]) / self.PAN
                    tilt = server.signed(p[10:14]) / self.TILT
                else:
                    zoom = server.signed(p[4:8]) / self.ZOOM
                self.speed, self.target = (0.0, 0.0, 0.0), (pan, tilt, zoom)
            elif p[1:4] in (b"\x09\x06\x12", b"\x09\x04\x47"):
                pan, tilt, zoom = (self.target if self.target and
                                   self.report == "target" else self.at)
                if p[2] == 6:
                    return (b"\x90\x50" + server.nibbles(round(pan * self.PAN))
                            + server.nibbles(round(tilt * self.TILT)) + b"\xff")
                return b"\x90\x50" + server.nibbles(min(32767, round(zoom * self.ZOOM))) + b"\xff"
            else:
                return b"\x90\x60\x02\xff"
            return b"\x90\x41\xff"


# Made-up views. Most shots are saved on both cameras, while Host is only on the left and Guest only on the right.
VIEWS = {"podium": (-0.6, -0.1, 0.7), "audience": (0.0, -0.5, 0.5),
         "stage": (-0.2, 0.0, 0.35), "host": (0.0, 0.1, 0.8), "wide": (0.0, 0.0, 0.0),
         "band": (0.8, -0.1, 0.7), "guest": (-0.7, 0.0, 0.5),
         "speaker": (0.45, 0.05, 0.8)}
PRESETS = {side: {n: VIEWS[v] for n, v in enumerate(names, 1)} for side, names in {
    "left": ["podium", "audience", "stage", "host", "wide", "band", "speaker",
             "wide", "wide"],
    "right": ["band", "guest", "speaker", "stage", "wide", "podium", "audience",
              "wide", "wide"]}.items()}
EASY = [("Entrance", "Camera 3"), ("Band", 6, 1), ("Podium", 1, 6), ("Guest", 0, 2),
        ("Host", 4, 0), ("Speaker", 7, 3), ("Desk", "Camera 2"), ("Stage", 3, 4),
        ("Audience", 2, 7), ("Wide", 5, 5)]
EASY = [{"name": name, "clear": True, "from": [{"shot": where[0]}]
         if isinstance(where[0], str) else
         [{"camera": c, "preset": n} for c, n in zip(("left", "right"), where) if n]}
        for name, *where in EASY]


class DemoCamera(server.Camera):
    """The real camera thread, with the network connections replaced."""

    def __init__(self, cfg, position="true", **kw):
        super().__init__(cfg, **kw)
        self.head = DemoHead(position, presets=PRESETS.get(cfg["id"]))

    def _recall(self, number):
        self.head.recall(number)

    def _ask(self, packets):
        return [self.head.visca(p)[2:-1] for p in packets]

    def _send(self, packets):
        for p in packets:
            if self.head.visca(p)[1] & 0xF0 == 0x60:
                raise OSError("camera rejected the command")


def draw(label, pose, color):
    """A simple drawn room, seen from wherever this camera is pointing."""
    from PIL import Image, ImageDraw
    pan, tilt, zoom = pose
    room = Image.new("RGB", (960, 540), "#8b7761")
    d = ImageDraw.Draw(room)
    d.rectangle((0, 330, 960, 540), fill="#5b4636")
    for x in (90, 440, 800):
        d.rectangle((x, 90, x + 75, 235), fill="#a9c4cf")
    d.rectangle((225, 318, 735, 362), fill="#a08a70")
    d.rectangle((405, 256, 555, 318), fill="#efe9dc")
    for x, y, robe in ((290, 240, "#39465c"), (480, 215, "#f4f1ea"),
                       (665, 240, "#f4f1ea"), (780, 290, "#6b2f3a")):
        d.ellipse((x - 12, y - 12, x + 12, y + 12), fill="#c99b7a")
        d.polygon([(x - 13, y + 14), (x + 13, y + 14), (x + 20, y + 78),
                   (x - 20, y + 78)], fill=robe)
    for y in (420, 485):
        d.rectangle((0, y, 380, y + 32), fill="#3d2c21")
        d.rectangle((580, y, 960, y + 32), fill="#3d2c21")
    w = 960 * (1 - 0.72 * zoom)
    h = w * 9 / 16
    x = (960 - w) * (pan + 1) / 2
    y = (540 - h) * (1 - tilt) / 2
    view = room.resize((640, 360), box=(x, y, x + w, y + h))
    d = ImageDraw.Draw(view)
    d.rectangle((0, 328, 640, 360), fill=color)
    d.text((12, 337), f"DEMO  {label}", fill="white")
    out = io.BytesIO()
    view.save(out, "JPEG", quality=75)
    return out.getvalue()


class DemoPreviews(Previews):
    """Draws pictures in this process. Without Pillow there are none."""

    def __init__(self, sources):
        super().__init__([s[0] for s in sources], [])
        self.sources = sources  # (label, function giving the pose, color)

    def run(self):
        sequence = 0
        while True:
            if time.monotonic() - self.last_seen < self.idle:
                for i, (label, pose, color) in enumerate(self.sources):
                    sequence += 1
                    picture = draw(label, pose(), color)
                    self.frames[i] = (sequence, picture, time.monotonic())
            time.sleep(0.5)


def build(options, stills=None):
    config = {**server.DEFAULTS, "pin": PIN, "port": PORT, "host": "127.0.0.1",
              "easy_shots": EASY}
    cameras = server.make_cameras(
        config, lambda c, **kw: DemoCamera(c, options.position, **kw), path=None)
    heads = {c.cfg["id"]: c.head for c in cameras}
    wirecast = server.WirecastWorker(
        lambda: DemoWirecast(options.go_takes, options.streaming, options.autolive))
    try:
        import PIL  # noqa: F401
        still = [(0.0, 0.0, 0.0), (0.0, 0.1, 0.8), (0.0, -0.5, 0.5)]
        previews = DemoPreviews(
            [(name, lambda p=pose: p, "#4a4a52") for name, pose in zip(FIXED, still)]
            + [("Left Camera", heads["left"].position, "#365a86"),
               ("Right Camera", heads["right"].position, "#7a4b1f")])
    except ImportError:
        print("Pillow is not installed, so there will be no pictures.")
        previews = None
    app = server.App(config, wirecast, cameras, previews,
                     stills or Path(tempfile.mkdtemp(prefix="cuepanel-demo-")))
    return app, [wirecast, *cameras, *([previews] if previews else [])]


def main():
    ap = argparse.ArgumentParser(description="Practice panel; no real equipment.")
    ap.add_argument("--go-takes", choices=["all", "one"], default="one")
    ap.add_argument("--position", choices=["true", "target"], default="true")
    ap.add_argument("--streaming", action="store_true")
    ap.add_argument("--autolive", action="store_true")
    app, threads = build(ap.parse_args())
    web = server.Server(("127.0.0.1", PORT), server.make_handler(app))
    for t in threads:
        t.start()
    print(f"DEMO panel, no real equipment: http://localhost:{PORT}  PIN {PIN}",
          flush=True)
    try:
        web.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
