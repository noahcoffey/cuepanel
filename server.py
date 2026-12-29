"""Web control panel for Wirecast and PTZOptics cameras.

Safety rules this file keeps:
  * attaches only to a Wirecast that is already running; never launches it
  * never saves the document, and has no stream or record commands
  * holds no Wirecast references between calls, so Wirecast can close normally
  * a command that could not run in time is dropped, never run late
  * a moving camera stops by itself if the browser goes quiet
  * a camera that is live is never sent to a preset; only a held arrow moves it
"""
import base64
import html
import hmac
import json
import os
import queue
import re
import secrets
import threading
import time
from collections import deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cameras import Camera, STILL, move_commands, near, nibbles, signed
from pictures import Pictures
from previews import Previews

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.json"
POSITIONS = ROOT / "positions.json"
MAX_LAYERS = 5
CAMERA_LAYER = 3
GO_ORDER = (5, 4, 3, 2, 1)  # background first, logo last
UNLOCK_AFTER = 3.0          # seconds a camera stays locked after leaving live
DEFAULTS = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))


class UserError(Exception):
    """A problem worth showing to the operator."""


# ---------------------------------------------------------------- Wirecast

class WirecastCom:
    """Thin late-bound COM client. Use from one thread only."""

    def __init__(self):
        import pythoncom
        import pywintypes
        self.com = pythoncom
        self.com_error = pywintypes.com_error
        self.clsid = pywintypes.IID("Wirecast.Application")
        pythoncom.CoInitialize()

    def _get(self, obj, name, *args):
        flags = self.com.DISPATCH_METHOD | self.com.DISPATCH_PROPERTYGET
        return obj.Invoke(obj.GetIDsOfNames(0, name), 0, flags, True, *args)

    def _put(self, obj, name, value):
        obj.Invoke(obj.GetIDsOfNames(0, name), 0,
                   self.com.DISPATCH_PROPERTYPUT, False, value)

    def _document(self):
        try:
            unk = self.com.GetActiveObject(self.clsid)
        except self.com_error:
            raise UserError("Wirecast is not running")
        app = unk.QueryInterface(self.com.IID_IDispatch)
        doc = self._get(app, "DocumentByIndex", 1)
        if doc is None:
            raise UserError("No Wirecast document is open")
        return doc

    def catalog(self):
        doc = self._document()
        layers = []
        for i in range(1, MAX_LAYERS + 1):
            layer = self._get(doc, "LayerByIndex", i)
            shots = []
            for n in range(1, self._get(layer, "ShotCount") + 1):
                sid = self._get(layer, "ShotIDByIndex", n)
                shot = self._get(doc, "ShotByShotID", sid)
                shots.append({"id": sid, "name": self._get(shot, "Name")})
            layers.append(shots)
        return layers

    def status(self):
        doc = self._document()
        layers = []
        for i in range(1, MAX_LAYERS + 1):
            layer = self._get(doc, "LayerByIndex", i)
            layers.append({
                "live": self._get(layer, "LiveShotID"),
                "preview": self._get(layer, "PreviewShotID"),
                "visible": bool(self._get(layer, "Visible")),
            })
        return {
            "layers": layers,
            "streaming": bool(self._get(doc, "IsBroadcasting")),
            "recording": bool(self._get(doc, "IsArchivingToDisk")),
            "autolive": bool(self._get(doc, "AutoLive")),
        }

    def select(self, layer_index, shot_id):
        layer = self._get(self._document(), "LayerByIndex", layer_index)
        self._put(layer, "ActiveShotID", shot_id)

    def go(self, layer_index):
        self._get(self._get(self._document(), "LayerByIndex", layer_index), "Go")


def find_shot(catalog, layer, name):
    """ID of a shot, allowing for the "(source)" Wirecast adds to its name."""
    return next((s["id"] for s in catalog[layer - 1] if s["name"] == name
                 or s["name"].startswith(name + " (")), None)


def pending(layers):
    return [i for i, l in enumerate(layers, 1) if l["live"] != l["preview"]]


def layers_key(layers):
    """Names exactly what is live and what is next, so GO LIVE can check it."""
    return ",".join(f"{l['live']}>{l['preview']}" for l in layers)


class WirecastWorker(threading.Thread):
    """Owns the COM connection. Polls only while a page is open."""

    def __init__(self, backend_factory=WirecastCom, timeout=4.0, on_status=None):
        super().__init__(daemon=True)
        self.factory = backend_factory
        self.timeout = timeout
        self.on_status = on_status or (lambda snapshot: None)
        self.jobs = queue.Queue()
        self.last_seen = float("-inf")
        self.return_camera = None  # outgoing ID, incoming ID and deadline during a fade
        self.snapshot = None
        self.error = "Connecting to Wirecast"
        self.updated = 0.0
        self.deadline = 0.0           # of the job being done now

    def view(self):
        self.last_seen = time.monotonic()
        snap = self.snapshot
        age = time.monotonic() - self.updated
        if snap is None or self.error or age > 5:
            return {"ok": False, "error": self.error or "Wirecast is not responding"}
        return {"ok": True, **snap}

    def submit(self, action, *args):
        job = {"action": action, "args": args, "done": threading.Event(),
               "error": None, "result": None,
               "deadline": time.monotonic() + self.timeout}
        self.jobs.put(job)
        if not job["done"].wait(self.timeout + 0.5):
            raise UserError("Wirecast did not answer in time; check its window")
        if job["error"]:
            raise UserError(job["error"])
        return job["result"]

    def connect(self):
        """Keep trying, and say why it fails, instead of ending the thread."""
        while True:
            try:
                return self.factory()
            except Exception as e:
                self.error = f"Cannot reach Wirecast. Is it installed? ({e})"
            end = time.monotonic() + 3
            while time.monotonic() < end:
                try:
                    job = self.jobs.get(timeout=0.2)
                except queue.Empty:
                    continue
                job["error"] = self.error
                job["done"].set()

    def look(self, backend, catalog=None):
        snap = {**backend.status(), "catalog": catalog or backend.catalog()}
        self.on_status(snap)
        return snap

    def run(self):
        backend = self.connect()
        catalog, catalog_at, next_poll = None, 0.0, 0.0
        while True:
            try:
                job = self.jobs.get(timeout=0.2)
            except queue.Empty:
                job = None
            if job:
                if time.monotonic() > job["deadline"]:
                    job["error"] = "Wirecast was busy, so the command was dropped"
                else:
                    self.deadline = job["deadline"]
                    try:
                        job["result"] = getattr(self, "_do_" + job["action"])(
                            backend, *job["args"])
                        self.snapshot, self.error = job["result"], None
                        self.updated = time.monotonic()
                    except UserError as e:
                        job["error"] = str(e)
                    except Exception as e:
                        job["error"] = f"Wirecast error: {e}"
                next_poll = 0.0
            now = time.monotonic()
            if now >= next_poll and now - self.last_seen < 5:
                try:
                    if catalog is None or now - catalog_at > 5:
                        catalog, catalog_at = backend.catalog(), now
                    snap = self.look(backend, catalog)
                    self.snapshot, self.error = self.queue_previous(backend, snap), None
                except UserError as e:
                    self.return_camera = None
                    catalog, self.error = None, str(e)
                except Exception as e:
                    self.return_camera = None
                    catalog, self.error = None, f"Wirecast error: {e}"
                self.updated = time.monotonic()
                next_poll = self.updated + 0.7
            if job:
                job["done"].set()

    def in_time(self):
        """Call before each change: a slow command must not finish late."""
        if time.monotonic() > self.deadline:
            raise UserError("Wirecast was too slow, so the command was cut short. "
                            "Check the picture before pressing again.")

    def _do_read(self, backend):
        return self.look(backend)

    def _do_arrange(self, backend, wanted):
        """Set the preview of each layer in {layer: shot id}."""
        self.return_camera = None  # an explicit choice supersedes a pending return
        layers = backend.status()["layers"]
        for i in GO_ORDER:
            if i in wanted and layers[i - 1]["preview"] != wanted[i]:
                self.in_time()
                backend.select(i, wanted[i])
        return self.look(backend)

    def queue_previous(self, backend, snap):
        """Only touch preview once the requested camera is actually on air."""
        if self.return_camera is None:
            return snap
        old, new, deadline = self.return_camera
        self.return_camera = None
        layer = snap["layers"][CAMERA_LAYER - 1]
        if snap["autolive"] or time.monotonic() >= deadline or layer["preview"] != new:
            return snap  # Includes a native preview swap or an external selection.
        if layer["live"] == old:
            self.return_camera = (old, new, deadline)
            return snap
        if layer["live"] != new:
            return snap
        # Check again immediately before selecting. AutoLive would switch back on air.
        current = backend.status()
        camera = current["layers"][CAMERA_LAYER - 1]
        if (not current["autolive"] and camera["live"] == camera["preview"] == new
                and time.monotonic() < deadline):
            backend.select(CAMERA_LAYER, old)
            return self.look(backend, snap["catalog"])
        return snap

    def _do_go(self, backend, expected, queue_previous=True):
        self.return_camera = None
        before = self.look(backend)
        layers = before["layers"]
        if not pending(layers):
            raise UserError("Nothing is waiting to go live")
        if layers_key(layers) != expected:
            raise UserError("The next shot changed, so nothing went live. "
                            "Check the picture and press again.")
        camera = layers[CAMERA_LAYER - 1]
        old, new = camera["live"], camera["preview"]
        # One Go may take every layer or only its own, so look before each.
        for i in GO_ORDER:
            original = layers[i - 1]
            if original["live"] == original["preview"]:
                continue
            layer = backend.status()["layers"][i - 1]
            # A native swap can leave a different shot waiting after a global Go.
            if layer["live"] == original["preview"]:
                continue
            if layer != original:
                raise UserError("Wirecast changed during the take. Check Live and Next.")
            self.in_time()
            backend.go(i)
        after = self.look(backend)
        if queue_previous and old != new and not before["autolive"]:
            self.return_camera = (old, new, self.deadline)
        return self.queue_previous(backend, after)


# --------------------------------------------------------------------- Web

class App:
    def __init__(self, config, wirecast, cameras, previews=None, stills=None):
        self.pin = str(config["pin"])
        self.config = config
        self.shots = config["named_shots"]
        self.plain = config["shots"]
        self.camera_shots = {s["camera"]: s["shot"] for s in self.shots
                             if s.get("camera")}
        known = {c.cfg["id"] for c in cameras}
        self.easy = [{"name": e["name"], "from": [
            {"shot": self.camera_shots.get(o.get("camera"), o.get("shot")),
             "clear": e.get("clear"), "name": e["name"], **o} for o in e["from"]
            if o.get("shot") or o.get("camera") in known & set(self.camera_shots)]}
            for e in config.get("easy_shots", [])]
        self.scene = {int(k): v for k, v in config["scene"].items()}
        self.clear = {int(k): v for k, v in config["clear_layer"].items()}
        self.wirecast = wirecast
        self.previews = previews
        self.cameras = {c.cfg["id"]: c for c in cameras}
        self.pictures = Pictures(stills or ROOT / "stills")
        self.on_air = {}              # camera -> when it was last seen live
        self.chosen = {"live": None, "next": None}  # for shots that look alike
        wirecast.on_status = self.note_on_air
        self.sessions = {}
        self.activity = deque(maxlen=80)
        self.lock = threading.Lock()
        self.busy = threading.Lock()  # one switching command at a time
        self.failures, self.locked_until = 0, 0.0

    def login(self, pin):
        with self.lock:
            if time.monotonic() < self.locked_until:
                raise UserError("Too many wrong PINs. Wait a minute.")
            if not hmac.compare_digest(pin.encode(), self.pin.encode()):
                self.failures += 1
                if self.failures >= 5:
                    self.failures = 0
                    self.locked_until = time.monotonic() + 60
                raise UserError("Wrong PIN")
            self.failures = 0
            token = secrets.token_urlsafe(32)
            self.sessions[token] = len(self.sessions) + 1
            return token

    # What is on air

    def camera_of(self, shot_name):
        """The moving camera that a Wirecast shot shows, if any."""
        for cid, cam in self.cameras.items():
            name = self.camera_shots.get(cid)
            if f"{cam.cfg['ip']})" in shot_name or name and (
                    shot_name == name or shot_name.startswith(name + " (")):
                return cid
        return None

    def live_cameras(self, snap):
        out = set()
        for layer, catalog in zip(snap["layers"], snap["catalog"]):
            name = next((s["name"] for s in catalog if s["id"] == layer["live"]), "")
            if layer["visible"] and self.camera_of(name):
                out.add(self.camera_of(name))
        return out

    def note_on_air(self, snap):
        for cid in self.live_cameras(snap):
            self.on_air[cid] = time.monotonic()

    def locked(self, cid):
        """Live now, or so recently that a transition may still show it."""
        return time.monotonic() - self.on_air.get(cid, float("-inf")) < UNLOCK_AFTER

    def describe(self, snap, which, easy=False):
        """Name what is live or next, from Wirecast and the camera's position."""
        shots = ([(i, o) for i, e in enumerate(self.easy) for o in e["from"]]
                 if easy else list(enumerate(self.shots)))
        shot = snap["layers"][CAMERA_LAYER - 1]["preview" if which == "next" else "live"]
        catalog = snap["catalog"]
        full = next((s["name"] for s in catalog[CAMERA_LAYER - 1]
                     if s["id"] == shot), "Unknown")
        cid = self.camera_of(full)
        fits = [i for i, s in shots
                if find_shot(catalog, CAMERA_LAYER, s["shot"]) == shot
                and (not s.get("camera")
                     or self.cameras[s["camera"]].is_at(s["preset"]))]
        feed = next((i for i, p in enumerate(self.plain)
                     if find_shot(catalog, CAMERA_LAYER, p["match"]) == shot), None)
        label = self.plain[feed]["label"] if feed is not None else full
        view, chosen = self.chosen[which] or (None, None)
        best = chosen if view == easy and chosen in fits else (fits or [None])[0]
        return {"index": best, "camera": cid, "feed": feed, "source": label,
                "name": label if best is None
                else (self.easy if easy else self.shots)[best]["name"]}

    def review_key(self, snap):
        cid = self.describe(snap, "next")["camera"]
        revision = self.cameras[cid].revision if cid else 0
        return f"{layers_key(snap['layers'])}/{revision}"

    def why_wait(self, snap):
        """A reason GO LIVE must wait, or None."""
        cid = self.describe(snap, "next")["camera"]
        if cid and cid not in self.live_cameras(snap) and self.cameras[cid].moving():
            return f"{self.cameras[cid].cfg['name']} is still moving"
        return None

    def options(self, snap, easy):
        """Ways to get a shot now without moving a live camera, best first."""
        out = []
        for order, o in enumerate(easy["from"]):
            cid = o.get("camera")
            cam = self.cameras.get(cid)
            there = not cam or cam.is_at(o["preset"])
            if find_shot(snap["catalog"], CAMERA_LAYER, o["shot"]) is None or (
                    not there and (self.locked(cid) or snap["autolive"])):
                continue
            on_air = there and cid in self.live_cameras(snap)
            out.append(((not on_air, bool(cam and cam.error), not there, order), o))
        return [o for _, o in sorted(out, key=lambda pair: pair[0])]

    def easy_state(self, snap, waiting):
        """The simple view: the same facts, without mentioning cameras."""
        out = {"live": None, "next": None, "shots": [], "notes": []}
        if snap["ok"]:
            out["live"] = self.describe(snap, "live", True)
            out["next"] = self.describe(snap, "next", True) if waiting else None
            if snap["autolive"]:
                out["notes"].append("AutoLive is on in Wirecast, so a tap goes live at "
                                    "once. Please ask for help before changing shots.")
        for i, e in enumerate(self.easy):
            ways = self.options(snap, e) if snap["ok"] else []
            if not snap["ok"]:
                look = "off"
            elif out["live"]["index"] == i:
                look = "live"
            elif out["next"] and out["next"]["index"] == i:
                look = "next"
            elif ways:
                look = "open"
            else:
                look = "locked"
            # Show the view this tap would give, or else any picture there is.
            keys = [self.still_key(o) for o in [*ways, *e["from"]]]
            out["shots"].append({"name": e["name"], "look": look, "picture": next(
                (p for p in map(self.picture, keys) if p), None)})
        return out

    def picture(self, key):
        version = self.pictures.version(key)
        return version and f"{key}?{version}"

    # What the page shows

    def state(self):
        snap = self.wirecast.view()
        for c in self.cameras.values():
            c.watch()
        out = {"ok": snap["ok"], "error": snap.get("error"), "notes": [],
               "previews": self.previews.view() if self.previews else None,
               "pictures": self.pictures.view(), "live": None, "next": None,
               "streaming": snap.get("streaming"), "recording": snap.get("recording"),
               "key": None, "wait": None, "also": []}
        live_cams, live, nxt, waiting = set(), None, None, []
        if snap["ok"]:
            catalog, layers = snap["catalog"], snap["layers"]
            live_cams, waiting = self.live_cameras(snap), pending(layers)
            live = out["live"] = self.describe(snap, "live")
            if waiting:
                nxt = out["next"] = self.describe(snap, "next")
                out["key"], out["wait"] = self.review_key(snap), self.why_wait(snap)
                for i in waiting:
                    if i != CAMERA_LAYER:
                        out["also"].append(next(
                            (s["name"] for s in catalog[i - 1]
                             if s["id"] == layers[i - 1]["preview"]), f"layer {i}"))
            if snap["autolive"]:
                out["notes"].append("AutoLive is on in Wirecast: a tap goes live at "
                                    "once, and shots that move a camera are refused.")
            missing = [f"{name} (layer {i})"
                       for i, name in {**self.scene, **self.clear}.items()
                       if find_shot(catalog, i, name) is None]
            if missing:
                out["notes"].append("Not found in Wirecast, so left unchanged: "
                                    + ", ".join(missing))
        out["shots"] = []
        for i, s in enumerate(self.shots):
            cam = self.cameras.get(s.get("camera"))
            there = not cam or cam.is_at(s["preset"])
            if not snap["ok"]:
                look = "off"
            elif find_shot(snap["catalog"], CAMERA_LAYER, s["shot"]) is None:
                look = "missing"
            elif live["index"] == i:
                look = "live"
            elif nxt and nxt["index"] == i:
                look = "next"
            elif not there and (self.locked(s["camera"]) or snap["autolive"]):
                look = "locked"
            else:
                look = "open"
            out["shots"].append({"name": s["name"], "group": s.get("camera", "fixed"),
                                 "look": look,
                                 "feed": next((j for j, p in enumerate(self.plain)
                                               if p["match"] == s["shot"]), None),
                                 "picture": self.picture(self.still_key(s))})
        out["easy"] = self.easy_state(snap, waiting)
        out["plain"] = [{"label": p["label"], "camera": self.camera_of(p["match"]),
                         "look":
                         "off" if not snap["ok"] else "missing" if find_shot(
                             snap["catalog"], CAMERA_LAYER, p["match"]) is None
                         else "live" if live["feed"] == i
                         else "next" if nxt and nxt["feed"] == i else "open"}
                        for i, p in enumerate(self.plain)]
        out["cameras"] = []
        for cid, c in self.cameras.items():
            on_air, moving = cid in live_cams, c.moving()
            message = ("Wirecast's state is unknown" if not snap["ok"]
                       else "On air, so it is locked in place" if on_air
                       else "Just left live. Unlocks in a moment." if self.locked(cid)
                       else "Moving. Not on air." if moving
                       else "Not on air. Safe to move.")
            out["cameras"].append({
                "id": cid, "name": c.cfg["name"], "error": c.error, "live": on_air,
                "locked": not snap["ok"] or self.locked(cid), "message": message})
        out["checks"] = self.checks(snap, out)
        with self.lock:
            out["activity"] = list(self.activity)
        return out

    def checks(self, snap, state):
        rows = []

        def check(label, ok, detail):
            rows.append({"label": label, "ok": bool(ok), "detail": detail})

        check("Wirecast", snap["ok"], "Connected" if snap["ok"] else snap["error"])
        if snap["ok"]:
            check("AutoLive", not snap["autolive"], "On" if snap["autolive"] else "Off")
            for layer, name in {**self.scene, **self.clear}.items():
                found = find_shot(snap["catalog"], layer, name) is not None
                check(f"Layer {layer} · {name}", found, "Found" if found else "Missing")
            missing = [p["label"] for p in self.plain
                       if find_shot(snap["catalog"], CAMERA_LAYER, p["match"]) is None]
            check("Camera shots", not missing, ", ".join(missing) or "All found")
        feeds = state["previews"] or []
        for i, p in enumerate(self.plain):
            current = i < len(feeds) and feeds[i] is not None
            check(p["label"] + " preview", current, "Current" if current else
                  "Unavailable" if self.previews else "Disabled")
        for cam in self.cameras.values():
            recent = time.monotonic() - cam.seen_at < 5
            check(cam.cfg["name"] + " PTZ", recent and not cam.error,
                  cam.error or ("Position received" if recent else "No recent position"))
        keys = {self.still_key(s) for s in self.shots}
        keys.update(self.still_key(o) for e in self.easy for o in e["from"])
        cutoff = (time.time() - 86400) * 1000
        fresh = sum((self.pictures.version(k) or 0) >= cutoff for k in keys)
        check("Preset pictures", fresh == len(keys), f"{fresh}/{len(keys)} under 24 hours old")
        return rows

    @staticmethod
    def still_key(shot):
        """File name of a shot's picture. Shots with the same view share one."""
        if shot.get("camera"):
            return f"{shot['camera']}-{int(shot['preset'])}"
        return "fixed-" + "".join(c if c.isalnum() else "-" for c in shot["shot"])

    # What the page can ask for

    def choose_easy(self, index):
        ways = self.options(self.wirecast.submit("read"), self.easy[index])
        for o in ways:  # if one camera does not answer, try the next
            try:
                return self.choose(o, (True, index))
            except UserError as e:
                print(f"{o['name']}: {e}", flush=True)
        raise UserError("That shot did not work. Please pick another one." if ways else
                        "That shot is not available right now. Please pick another one.")

    def choose(self, shot, chosen):
        """Line up a shot. chosen: (is it from the simple view, its number)"""
        snap = self.wirecast.submit("read")
        target = find_shot(snap["catalog"], CAMERA_LAYER, shot["shot"])
        if target is None:
            raise UserError(f"Wirecast has no shot called {shot['shot']}")
        cam = self.cameras.get(shot.get("camera"))
        if cam:
            there = cam.is_at(shot["preset"])
            if not there:
                self.refuse_if_live(shot["camera"])
            if snap["autolive"] and (not there or cam.moving()):
                raise UserError("AutoLive is on, so the camera would move on air. "
                                "Turn AutoLive off in Wirecast first.")
            if not self.locked(shot["camera"]) and not snap["autolive"]:
                self.send_to_preset(cam, shot["preset"])
        wanted = self.with_scene(snap, target, shot.get("clear"))
        self.chosen["next"] = chosen
        if not pending(self.wirecast.submit("arrange", wanted)["layers"]):
            self.chosen["live"] = chosen

    def with_scene(self, snap, target, clear=False):
        """A camera shot plus logo, microphone and background, by layer."""
        wanted = {CAMERA_LAYER: target}
        for layer, name in {**self.scene, **(self.clear if clear else {})}.items():
            found = find_shot(snap["catalog"], layer, name)
            if found is not None:
                wanted[layer] = found
        return wanted

    def refuse_if_live(self, cid):
        if self.locked(cid):
            raise UserError(f"{self.cameras[cid].cfg['name']} is live, and that would "
                            "move it. Go to another camera first.")

    @staticmethod
    def send_to_preset(cam, number):
        try:
            cam.recall(number)
        except OSError as e:
            raise UserError(f"{cam.cfg['name']} did not move: {e}")

    def choose_plain(self, index):
        """Line up a camera as it is, without moving it."""
        snap = self.wirecast.submit("read")
        target = find_shot(snap["catalog"], CAMERA_LAYER, self.plain[index]["match"])
        if target is None:
            raise UserError("That camera is not in Wirecast")
        cid = self.camera_of(self.plain[index]["match"])
        if snap["autolive"] and cid and self.cameras[cid].moving():
            raise UserError("AutoLive is on and that camera is moving. Wait a moment.")
        self.chosen["next"] = None
        self.wirecast.submit("arrange", self.with_scene(snap, target))

    def go(self, expected):
        snap = self.wirecast.submit("read")
        if expected != self.review_key(snap):
            raise UserError("The next shot changed. Check the picture and press again.")
        wait = self.why_wait(snap)
        if wait:
            raise UserError("The next shot is still moving into place, so nothing "
                            "went live. Wait a moment and press again.")
        coming = self.describe(snap, "next")["camera"]
        # Lock it now: Wirecast may not call it live until a fade has finished.
        if coming:
            self.on_air[coming] = time.monotonic()
        try:
            previous = self.describe(snap, "live")
            known = previous["feed"] is not None or previous["index"] is not None
            swap = known and self.config.get("queue_previous_camera", True)
            self.wirecast.submit("go", layers_key(snap["layers"]), swap)
        finally:
            if coming:
                self.on_air[coming] = time.monotonic()
        self.chosen["live"], self.chosen["next"] = self.chosen["next"], self.chosen["live"]

    def preset(self, cid, number):
        """Send a camera to a numbered preset and line it up as the next shot."""
        shot = self.camera_shots.get(cid) or next(
            (p["match"] for p in self.plain if self.camera_of(p["match"]) == cid), None)
        if shot is None:
            raise UserError("That camera is not in Wirecast")
        self.choose({"shot": shot, "camera": cid, "preset": number}, None)

    def recording_or_streaming(self, snap):
        if not snap.get("ok", True):
            return "Wirecast's state is unknown"
        return ("streaming is on" if snap["streaming"]
                else "recording is on" if snap["recording"] else None)

    def take_pictures(self):
        snap = self.wirecast.submit("read")
        reason = self.recording_or_streaming(snap)
        if reason:
            raise UserError(f"Not now: {reason}. Do this before the service.")
        if not self.previews:
            raise UserError("Previews are turned off, so there are no pictures to save")
        self.wirecast.view()
        feed = {p["match"]: i for i, p in enumerate(self.plain)
                if find_shot(snap["catalog"], CAMERA_LAYER, p["match"]) is not None}
        plan, fixed = [], {}
        shots = self.shots + [o for e in self.easy for o in e["from"]]
        for cid, cam in self.cameras.items():
            mine = [s for s in shots if s.get("camera") == cid]
            todo = {}
            for s in mine:
                todo.setdefault(s["preset"], (self.still_key(s), s["name"]))
            if todo and mine[0]["shot"] in feed:
                plan.append((cam, feed[mine[0]["shot"]], todo))
        for s in shots:
            if not s.get("camera") and s["shot"] in feed:
                fixed.setdefault(self.still_key(s), (s["name"], feed[s["shot"]]))

        def picture(index):
            self.previews.view()  # keeps the pictures coming
            return self.previews.frame(index)
        self.pictures.start(
            plan, [(key, *rest) for key, rest in fixed.items()], lambda: self.recording_or_streaming(self.wirecast.view()),
            picture)

    def command(self, path, body, session=0):
        actions = {"/api/shot": self.shots, "/api/easy": self.easy, "/api/plain": self.plain}
        if path in actions:
            items = actions[path]
            item = items[self.index(body, items)]
            label = "Select " + (item.get("name") or item["label"])
        elif path.startswith("/api/ptz/"):
            name = self.camera(body).cfg["name"]
            label = name + " " + path.rsplit("/", 1)[1]
            if path.endswith("/preset"):
                label += f" {int(body['number'])}"
        else:
            label = {"/api/go": "Go live", "/api/pictures/start": "Start pictures",
                     "/api/pictures/cancel": "Cancel pictures"}.get(path, "Unknown command")
        try:
            self._command(path, body)
        except UserError as error:
            self.record(session, label, str(error))
            raise
        self.record(session, label, "")

    def record(self, session, label, error):
        with self.lock:
            entry = {"session": session, "action": label, "error": error}
            if label.endswith(" move") and self.activity and all(
                    self.activity[0][k] == v for k, v in entry.items()):
                return
            self.activity.appendleft(dict(entry, time=time.strftime("%H:%M:%S")))

    def _command(self, path, body):
        if path == "/api/pictures/cancel":
            return self.pictures.cancel()
        if path == "/api/ptz/stop":
            return self.camera(body).stop(str(body["client"])[:40], int(body["gesture"]))
        if self.pictures.running:
            raise UserError("Preset pictures are being taken. Cancel that first.")
        if not self.busy.acquire(timeout=3):
            raise UserError("Still busy with the last command; try again")
        try:
            if self.pictures.running:
                raise UserError("Preset pictures are being taken. Cancel that first.")
            if path == "/api/ptz/move":
                vector = tuple(int(body[k]) for k in ("pan", "tilt", "zoom"))
                if any(v not in (-1, 0, 1) for v in vector):
                    raise UserError("Bad direction")
                cam = self.camera(body)
                snap = self.wirecast.submit("read")
                cid = cam.cfg["id"]
                if cid in self.live_cameras(snap):
                    if body.get("allowLive") is not True:
                        raise UserError("Enable live movement in camera controls first.")
                elif self.locked(cid):
                    raise UserError("Wait for the transition to finish.")
                return cam.move(
                    str(body["client"])[:40], int(body["gesture"]), vector,
                    max(1, min(10, int(body["speed"]))))
            if path == "/api/shot":
                index = self.index(body, self.shots)
                self.choose(self.shots[index], (False, index))
            elif path == "/api/easy":
                self.choose_easy(self.index(body, self.easy))
            elif path == "/api/plain":
                self.choose_plain(self.index(body, self.plain))
            elif path == "/api/go":
                self.go(str(body["key"]))
            elif path == "/api/ptz/preset":
                number = int(body["number"])
                if not 1 <= number <= 9:
                    raise UserError("Preset must be 1 to 9")
                self.preset(self.camera(body).cfg["id"], number)
            elif path == "/api/pictures/start":
                self.take_pictures()
            else:
                raise UserError("Unknown command")
        finally:
            self.busy.release()

    def camera(self, body):
        cam = self.cameras.get(body["camera"])
        if not cam:
            raise UserError("Unknown camera")
        return cam

    @staticmethod
    def index(body, items):
        n = int(body["index"])
        if not 0 <= n < len(items):
            raise UserError("Unknown shot")
        return n


def panel_assets(config):
    """Render only the public branding. Never send the local config to clients."""
    brand = {**DEFAULTS["branding"], **config.get("branding", {})}
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", brand["accent"]):
        raise ValueError("branding.accent must be a six-digit hex color, e.g. #245ca8")
    template = (ROOT / "index.html").read_text(encoding="utf-8")
    page = re.sub(r"{{(name|subtitle|accent)}}", lambda m: html.escape(brand[m[1]]), template)
    if brand["logo_png"]:
        logo = base64.b64decode(brand["logo_png"], validate=True)
        if not logo.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("branding.logo_png must contain a base64 PNG")
        return page.encode(), logo, "image/png"
    return page.encode(), (ROOT / "logo.svg").read_bytes(), "image/svg+xml"


def make_handler(app):
    page, logo, mime = panel_assets(app.config)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, *args):
            pass

        def reply(self, code, data, ctype="application/json", cookie=None):
            raw = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            if cookie:
                self.send_header(
                    "Set-Cookie",
                    f"wcpanel={cookie}; HttpOnly; SameSite=Strict; Path=/")
            try:
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True  # browser abandoned a request

        def authed(self):
            c = SimpleCookie(self.headers.get("Cookie", "")).get("wcpanel")
            return bool(c) and c.value in app.sessions

        def do_GET(self):
            if self.path == "/":
                self.reply(200, page, "text/html; charset=utf-8")
            elif self.path == "/logo":
                self.reply(200, logo, mime)
            elif self.path.startswith("/api/preview/"):
                n = self.path.removeprefix("/api/preview/").split("?")[0]
                if not self.authed():
                    return self.reply(401, {"error": "PIN needed"})
                known = app.previews and n.isdecimal() and len(n) < 4
                picture = app.previews.jpeg(int(n)) if known else None
                if picture:
                    self.reply(200, picture, "image/jpeg")
                else:
                    self.reply(404, {"error": "No picture"})
            elif self.path.startswith("/api/still/"):
                key = self.path.removeprefix("/api/still/").split("?")[0]
                if not self.authed():
                    return self.reply(401, {"error": "PIN needed"})
                try:
                    if not re.fullmatch(r"[\w-]{1,80}", key):
                        raise LookupError(key)
                    raw = app.pictures.path(key).read_bytes()
                    self.reply(200, raw, "image/jpeg")
                except (OSError, LookupError):
                    self.reply(404, {"error": "No picture"})
            elif self.path != "/api/state":
                self.reply(404, {"error": "Not found"})
            elif not self.authed():
                self.reply(401, {"error": "PIN needed"})
            else:
                self.reply(200, app.state())

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                size = -1
            if not 0 <= size <= 4096:
                self.close_connection = True
                return self.reply(400, {"error": "Bad request"})
            raw = self.rfile.read(size)
            # A JSON content type cannot be sent cross-site without permission.
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "JSON only"})
            try:
                body = json.loads(raw)
                if self.path == "/api/login":
                    token = app.login(str(body["pin"]))
                    return self.reply(200, {"ok": True}, cookie=token)
                if not self.authed():
                    return self.reply(401, {"error": "PIN needed"})
                token = SimpleCookie(self.headers["Cookie"])["wcpanel"].value
                app.command(self.path, body, app.sessions[token])
                self.reply(200, {"ok": True})
            except UserError as e:
                self.reply(409, {"error": str(e)})
            except (KeyError, TypeError, ValueError):
                self.reply(400, {"error": "Bad request"})
    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # on Windows it would allow two copies


def load_config():
    local = json.loads(CONFIG.read_text(encoding="utf-8-sig")) if CONFIG.exists() else {}
    config = {**DEFAULTS, **local}
    if "pin" not in config:
        config["pin"] = f"{secrets.randbelow(10**6):06d}"
        part = CONFIG.with_suffix(".part")
        part.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        os.replace(part, CONFIG)
    if not str(config["pin"]).strip() or config["pin"] is None:
        raise ValueError("Set a nonempty PIN in config.json or remove the pin field")
    return config

def make_cameras(config, camera=Camera, path=POSITIONS):
    """Cameras that remember, between runs, where each preset points."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        saved = {}
    cameras, lock = [], threading.Lock()

    def save():
        if not path:
            return
        with lock:
            data = {c.cfg["ip"]: {str(k): v for k, v in dict(c.learned).items()}
                    for c in cameras}
            try:
                part = path.with_suffix(".part")
                part.write_text(json.dumps(data, indent=1), encoding="utf-8")
                os.replace(part, path)
            except OSError as e:
                print(f"Could not save preset positions: {e}", flush=True)
    for c in config["cameras"]:
        try:
            learned = {int(k): tuple(int(x) for x in v)
                       for k, v in saved.get(c["ip"], {}).items() if len(v) == 3}
        except (AttributeError, TypeError, ValueError):
            learned = {}
        cameras.append(camera(c, travel=float(config["preset_seconds"]),
                              learned=learned, on_learn=save))
    return cameras


def main():
    config = load_config()
    wirecast = WirecastWorker()
    cameras = make_cameras(config)
    previews = Previews([s.get("ndi", "") for s in config["shots"]],
                        config["preview_ips"]) if config["previews"] else None
    server = Server((config["host"], config["port"]),
                    make_handler(App(config, wirecast, cameras, previews)))
    for t in [wirecast, *cameras, *([previews] if previews else [])]:
        t.start()
    print(f"Control panel: http://localhost:{config['port']}", flush=True)
    print("The PIN is in config.json. Close this window to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
