"""PTZ camera control, movement tracking and VISCA encoding."""
import socket
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPException

# ----------------------------------------------------------------- Cameras

STILL = (0, 0, 0)


def move_commands(old, new, speed):
    """VISCA packets to change from one (pan, tilt, zoom) direction to another."""
    out = []
    if old is None or old[:2] != new[:2]:
        pan = {-1: 1, 0: 3, 1: 2}[new[0]]     # left / stop / right
        tilt = {1: 1, 0: 3, -1: 2}[new[1]]    # up / stop / down
        ps = max(1, min(24, round(speed * 2.4)))
        ts = max(1, min(20, speed * 2))
        out.append(bytes([0x81, 1, 6, 1, ps, ts, pan, tilt, 0xFF]))
    if old is None or old[2] != new[2]:
        zs = max(0, min(7, round((speed - 1) * 7 / 9)))
        z = {0: 0, 1: 0x20 + zs, -1: 0x30 + zs}[new[2]]
        out.append(bytes([0x81, 1, 4, 7, z, 0xFF]))
    return out


def signed(nibbles):
    value = 0
    for n in nibbles:
        value = value << 4 | n & 15
    return value - 0x10000 if value & 0x8000 else value


def nibbles(value):
    return bytes((value & 0xFFFF) >> s & 15 for s in (12, 8, 4, 0))


def near(a, b, pan_tilt=8, zoom=40):
    return (a is not None and b is not None
            and abs(a[0] - b[0]) <= pan_tilt and abs(a[1] - b[1]) <= pan_tilt
            and abs(a[2] - b[2]) <= zoom)


class Camera(threading.Thread):
    """Moves one camera, and keeps track of where it is.

    Positions are (pan, tilt, zoom) as the camera reports them. Each time a
    preset is reached its position is remembered, so the panel can tell which
    shot a camera is on even when something else moved it there.
    """
    HOLD = 0.8  # seconds a move continues without a heartbeat

    def __init__(self, cfg, travel=6.0, learned=None, on_learn=None):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.travel = travel
        self.cond = threading.Condition()
        self.desired, self.speed = STILL, 5
        self.applied = STILL          # None means unknown: a stop is owed
        self.deadline = 0.0
        self.revision = 0             # changes invalidate a previously reviewed shot
        self.job = None               # a preset or position to go to
        self.ended = {}               # client -> newest gesture already released
        self.error = None
        self.learned = dict(learned or {})   # preset -> position
        self.on_learn = on_learn or (lambda: None)
        self.position, self.seen_at = None, float("-inf")
        self.changed_at = float("-inf")
        self.trip = None              # the journey now under way
        self.at = None                # (preset, position) last reached
        self.last_seen = float("-inf")
        self.next_poll = 0.0

    # Hand control: hold an arrow to move, release to stop

    def move(self, client, gesture, vector, speed):
        with self.cond:
            if gesture <= self.ended.get(client, -1):
                return                # late heartbeat after release
            if self.desired != vector:
                self.revision += 1
            self.desired, self.speed = vector, speed
            self.deadline = time.monotonic() + self.HOLD
            self._drop_job()
            self.trip = self.at = None
            self.cond.notify()

    def stop(self, client, gesture):
        with self.cond:
            self.ended[client] = max(gesture, self.ended.get(client, -1))
            self.desired = STILL
            self.cond.notify()

    # Going somewhere. These return once the camera has accepted, and raise
    # OSError if it has not. Callers must check first that it is not live.

    def recall(self, number):
        self._go(number, None)

    def go_to(self, position):
        self._go(None, position)

    def _go(self, number, position):
        job = {"preset": number, "position": position, "error": None,
               "until": time.monotonic() + 1.0, "done": threading.Event()}
        with self.cond:
            self._drop_job()
            self.desired = STILL
            self.revision += 1
            self.job = job
            self.cond.notify()
        if not job["done"].wait(6):
            with self.cond:
                if self.job is job:
                    self.job = None
            raise OSError("camera did not answer")
        if job["error"]:
            raise OSError(job["error"])

    def _drop_job(self):
        if self.job:
            self.job["error"] = "replaced by a newer command"
            self.job["done"].set()
            self.job = None

    # Where it is

    def watch(self):
        """Keep the position up to date for the next few seconds."""
        self.last_seen = time.monotonic()

    def moving(self):
        self.watch()
        with self.cond:
            return bool(self.job or self.trip or self.desired != STILL
                        or self.applied != STILL
                        or time.monotonic() - self.changed_at < 0.6)

    def is_at(self, preset):
        """True if going to this preset would not move the camera."""
        with self.cond:
            if self.job:
                return self.job["preset"] == preset
            if self.trip:
                return self.trip["preset"] == preset
            fresh = time.monotonic() - self.seen_at < 3
            if self.at and self.at[0] == preset and (
                    self.at[1] is None or fresh and near(self.at[1], self.position)):
                return True
            return fresh and near(self.learned.get(preset), self.position)

    def look(self):
        """Position right now, or None if the camera will not say."""
        self.watch()
        end = time.monotonic() + 2
        while time.monotonic() < end:
            if time.monotonic() - self.seen_at < 1:
                return self.position
            time.sleep(0.05)
        return None

    def _observe(self, position):
        now = time.monotonic()
        with self.cond:
            if self.position is None or not near(self.position, position, 2, 4):
                if self.position is not None:
                    self.revision += 1
                    self.changed_at = now
                    if self.trip:
                        self.trip["steps"] += 1
                self.position = position
            self.seen_at = now

    def _arrive(self):
        """End the journey once the camera has clearly stopped.

        Some cameras report where they are going instead of where they are. So
        believe the position only if it changed gradually, or did not need to
        change; otherwise allow the longest travel time.
        """
        with self.cond:
            trip, now = self.trip, time.monotonic()
            if not trip:
                return
            gone = now - trip["start"]
            quiet = now - max(self.changed_at, trip["start"])
            known = self.seen_at > trip["start"]
            if not (known and trip["steps"] >= 3 and quiet >= 0.6
                    or known and trip["steps"] == 0 and trip["there"] and quiet >= 1
                    or gone >= self.travel and (not known or quiet >= 0.6)):
                return
            self.trip = None
            if trip["preset"] is None:
                return
            position = self.position if known else None
            self.at = (trip["preset"], position)
            if position is None or near(self.learned.get(trip["preset"]), position, 0, 0):
                return
            self.learned[trip["preset"]] = position
        self.on_learn()

    # Talking to the camera

    def _send(self, packets):
        with socket.create_connection((self.cfg["ip"], self.cfg["port"]), 1.0) as s:
            s.settimeout(1.0)
            for p in packets:
                s.sendall(p)
                reply = s.recv(64)
                if len(reply) < 2:
                    raise OSError("camera closed the connection")
                if reply[1] & 0xF0 == 0x60:
                    raise OSError("camera rejected the command")

    def _ask(self, packets):
        """Send VISCA inquiries; return the data bytes of each answer."""
        out = []
        with socket.create_connection((self.cfg["ip"], self.cfg["port"]), 0.5) as s:
            s.settimeout(0.5)
            for p in packets:
                s.sendall(p)
                data = b""
                while not data.endswith(b"\xff"):
                    more = s.recv(64)
                    if not more or len(data) > 64:
                        raise OSError("camera closed the connection")
                    data += more
                if data[1] != 0x50:
                    raise OSError("camera would not give its position")
                out.append(data[2:data.index(b"\xff")])
        return out

    def _read_position(self):
        where, zoom = self._ask([bytes([0x81, 9, 6, 0x12, 0xFF]),
                                 bytes([0x81, 9, 4, 0x47, 0xFF])])
        if len(where) != 8 or len(zoom) != 4:
            raise OSError("camera gave an unreadable position")
        return signed(where[:4]), signed(where[4:]), signed(zoom)

    def _recall(self, number):
        """The same request the Stream Deck makes, so numbers mean the same."""
        url = (f"http://{self.cfg['ip']}:{self.cfg.get('http_port', 80)}"
               f"/cgi-bin/ptzctrl.cgi?ptzcmd&poscall&{number}")
        # Straight to the camera, whatever proxy this computer uses.
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with direct.open(url, timeout=2):
                pass
        except urllib.error.HTTPError as error:
            error.close()
            raise

    def _travel(self, job):
        before = self.position if time.monotonic() - self.seen_at < 1 else None
        goal = job["position"] or self.learned.get(job["preset"])
        with self.cond:
            self.at = None
            self.trip = {"preset": job["preset"], "start": time.monotonic(),
                         "steps": 0, "there": near(before, goal)}
        try:
            if job["position"]:
                pan, tilt, zoom = job["position"]
                self._send([bytes([0x81, 1, 6, 2, 18, 16]) + nibbles(pan)
                            + nibbles(tilt) + b"\xff",
                            bytes([0x81, 1, 4, 0x47]) + nibbles(zoom) + b"\xff"])
            else:
                self._recall(job["preset"])
        except (OSError, HTTPException, ValueError) as e:
            # It may have heard us, so assume for now that it is moving, but
            # do not take where it ends up for the preset.
            with self.cond:
                if self.trip:
                    self.trip["preset"] = None
            raise OSError(str(e) or type(e).__name__) from e

    def _look_if_due(self):
        now = time.monotonic()
        if now < self.next_poll or now - self.last_seen > 5:
            return
        try:
            self._observe(self._read_position())
            busy = self.trip or now - self.changed_at < 2
            self.next_poll = now + (0.15 if busy else 0.5)
        except (OSError, IndexError):
            self.next_poll = time.monotonic() + 2

    def run(self):
        while True:
            with self.cond:
                self.cond.wait_for(
                    lambda: self.desired != self.applied or self.job, 0.1)
                now = time.monotonic()
                if self.desired != STILL and now > self.deadline:
                    self.desired = STILL
                want, speed, old = self.desired, self.speed, self.applied
                job = self.job if want == STILL else None
            if want == old and not job:
                if want == STILL:     # never delay a held arrow or its release
                    self._look_if_due()
                    self._arrive()
                continue
            try:
                if want != old:
                    self._send(move_commands(old, want, speed))
                    self.applied = want
                    if want == STILL:
                        self.changed_at = time.monotonic()
                if job:
                    if time.monotonic() > job["until"]:
                        raise OSError("camera was busy; try again")
                    self._travel(job)
                self.error = None
            except OSError as e:
                self.error = f"{self.cfg['name']}: {e}"
                if job:
                    job["error"] = str(e)
                if want != old:
                    with self.cond:
                        if self.desired == want:
                            self.desired = STILL
                    # Something may have moved, so keep trying to send a stop.
                    self.applied = None
                    time.sleep(0.3)
            finally:
                if job:
                    with self.cond:
                        if self.job is job:
                            self.job = None
                    job["done"].set()
