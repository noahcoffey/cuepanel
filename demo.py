"""Practice copy of the panel: pretend Wirecast, pretend cameras, simulated event photography.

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
from functools import lru_cache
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
        self.at = self.presets[5]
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


# All PTZ positions sample one scene. Framing uses center x, center y and
# width in the original 1672 x 941 image so presets are easy to tune by eye.
WIDTH, HEIGHT = 1672, 941
ZOOM_RANGE = 0.82


def frame_at(cx, cy, width):
    height = width * 9 / 16
    pan = (2 * cx - WIDTH) / (WIDTH - width)
    tilt = (HEIGHT - 2 * cy) / (HEIGHT - height)
    zoom = (1 - width / WIDTH) / ZOOM_RANGE
    return pan, tilt, zoom


WIDE = (0.0, 0.0, 0.0)
FIXED_VIEWS = [("stage", WIDE), ("stage", frame_at(637, 390, 608)),
               ("entrance", frame_at(836, 398, 1160))]
# Alternative cameras use slightly different framing of the same subjects.
PRESETS = {
    "left": {
        1: frame_at(222, 304, 392),    # Podium
        2: frame_at(322, 704, 638),    # Audience
        3: frame_at(731, 367, 930),    # Stage
        4: frame_at(802, 374, 328),    # Host
        5: frame_at(765, 436, 1510),   # Left
        6: frame_at(1364, 356, 616),   # Band
        7: frame_at(1003, 303, 468),   # Speaker
        8: frame_at(1242, 359, 323),   # Guitar
        9: frame_at(478, 370, 374),    # Guest
    },
    "right": {
        1: frame_at(1398, 346, 548),   # Band
        2: frame_at(481, 364, 325),    # Guest
        3: frame_at(1016, 274, 346),   # Speaker
        4: frame_at(736, 355, 1050),   # Stage
        5: frame_at(918, 436, 1500),   # Right
        6: frame_at(232, 318, 462),    # Podium
        7: frame_at(1352, 697, 634),   # Audience
        8: frame_at(1490, 361, 362),   # Keys and bass
        9: frame_at(799, 404, 448),    # Host
    },
}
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


@lru_cache(maxsize=2)
def scene(name):
    from PIL import Image
    with Image.open(Path(__file__).with_name("demo_assets") / f"{name}.png") as image:
        return image.convert("RGB")


def draw(name, pose):
    """Render a camera view. Manual moves and preset recalls share this path."""
    from PIL import Image
    pan, tilt, zoom = pose
    room = scene(name)
    width = room.width * (1 - ZOOM_RANGE * zoom)
    height = width * 9 / 16
    x = (room.width - width) * (1 + pan) / 2
    y = (room.height - height) * (1 - tilt) / 2
    box = (x, y, min(room.width, x + width), min(room.height, y + height))
    view = room.resize((640, 360), Image.Resampling.LANCZOS, box)
    out = io.BytesIO()
    view.save(out, "JPEG", quality=90)
    return out.getvalue()


class DemoPreviews(Previews):
    """Keep publishing fresh frames, reusing JPEGs while cameras are still."""

    def __init__(self, heads):
        super().__init__(FIXED + ["Left Camera", "Right Camera"], [])
        self.sources = [(name, lambda p=pose: p) for name, pose in FIXED_VIEWS]
        self.sources.extend(("stage", heads[side].position) for side in ("left", "right"))

    def run(self):
        sequence = 0
        last = {}
        while True:
            if time.monotonic() - self.last_seen < self.idle:
                for i, (name, position) in enumerate(self.sources):
                    pose = position()
                    if last.get(i) != pose:
                        picture = draw(name, pose)
                        last[i] = pose
                    else:
                        picture = self.frames[i][1]
                    sequence += 1
                    self.frames[i] = (sequence, picture, time.monotonic())
            time.sleep(0.5)


def build(options, stills=None):
    config = {**server.DEFAULTS, "pin": PIN, "port": PORT, "host": "127.0.0.1",
              "easy_shots": EASY, "branding": {"name": "CuePanel Demo"}}
    cameras = server.make_cameras(
        config, lambda c, **kw: DemoCamera(c, options.position, **kw), path=None)
    heads = {c.cfg["id"]: c.head for c in cameras}
    wirecast = server.WirecastWorker(
        lambda: DemoWirecast(options.go_takes, options.streaming, options.autolive))
    try:
        import PIL  # noqa: F401
        previews = DemoPreviews(heads)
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
