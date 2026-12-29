"""Takes a still of every preset, for the shot buttons.

This moves the cameras, so it never runs while streaming or recording. If
either starts partway, it stops at once and leaves the cameras where they are.
"""
import os
import threading
import time


class Stop(Exception):
    """Ends the run; the message is shown to the operator."""


class Pictures:
    def __init__(self, folder, focus=1.5):
        self.folder, self.focus = folder, focus
        self.lock = threading.Lock()
        self.running = False
        self.cancelled = False
        self.halted = None    # why everything stopped, if it did
        self.progress = {}    # camera -> {"name", "done", "total", "now"}
        self.missed, self.result = [], ""

    def path(self, key):
        return self.folder / f"{key}.jpg"

    def version(self, key):
        """Changes when the picture does; None when there is none."""
        try:
            return self.path(key).stat().st_mtime_ns // 1_000_000
        except OSError:
            return None

    def view(self):
        return {"running": self.running, "missed": list(self.missed),
                "result": self.result,
                "progress": [dict(p) for p in list(self.progress.values())]}

    def start(self, plan, fixed, blocked, picture):
        """plan: [(camera, feed index, {preset: (key, label)})]
        fixed: [(key, label, feed index)]    blocked(): a reason to stop, or None
        picture(index): (sequence, jpeg) or None"""
        with self.lock:
            if self.running:
                return
            self.running, self.cancelled, self.halted = True, False, None
            self.missed, self.result = [], ""
            self.progress = {c.cfg["id"]: {"name": c.cfg["name"], "done": 0,
                                           "total": len(todo), "now": "Starting"}
                             for c, _, todo in plan}
        threading.Thread(target=self._run, daemon=True,
                         args=(plan, fixed, blocked, picture)).start()

    def cancel(self):
        self.cancelled = True

    def _run(self, plan, fixed, blocked, picture):
        def check():
            reason = self.halted or blocked()
            if reason:
                self.halted = reason
                raise Stop(reason)
            if self.cancelled:
                raise Stop("Cancelled")

        def wait(done, limit):
            end = time.monotonic() + limit
            while time.monotonic() < end:
                check()
                if done():
                    return True
                time.sleep(0.1)
            return False

        def save(key, index):
            old = (picture(index) or (0,))[0]
            if not wait(lambda: (picture(index) or (0,))[0] > old, 6):
                return False
            frame = picture(index)
            part = self.path(key).with_suffix(".part")
            for _ in range(10):
                try:
                    self.folder.mkdir(exist_ok=True)
                    part.write_bytes(frame[1])
                    os.replace(part, self.path(key))
                    return True
                except (OSError, TypeError):
                    time.sleep(0.1)  # Windows refuses while the page reads it
            return False

        def one_camera(camera, index, todo):
            state = self.progress[camera.cfg["id"]]
            home = camera.look()
            try:
                for preset, (key, label) in todo.items():
                    check()
                    state["now"] = label
                    try:
                        camera.recall(preset)
                        ok = wait(lambda: not camera.moving(), 25)
                    except OSError:
                        ok = False
                    if ok:
                        wait(lambda: False, self.focus)
                        ok = save(key, index)
                    if not ok:
                        self.missed.append(label)
                    state["done"] += 1
            except Stop:
                pass
            except Exception as e:  # never leave the panel stuck in this mode
                self.missed.append(f"{camera.cfg['name']} ({e})")
            state["now"] = "Stopped" if self.halted else "Going back"
            # Never move a camera once something is being streamed or recorded.
            if home and not self.halted:
                try:
                    reason = blocked()
                    if reason:
                        self.halted = reason
                        return
                    camera.go_to(home)
                    end = time.monotonic() + 25
                    while camera.moving() and time.monotonic() < end:
                        time.sleep(0.1)
                except OSError:
                    self.missed.append(f"{camera.cfg['name']} did not go back")
                state["now"] = "Done"

        try:
            workers = [threading.Thread(target=one_camera, args=p, daemon=True)
                       for p in plan]
            for t in workers:
                t.start()
            try:
                for key, label, index in fixed:
                    if not save(key, index):
                        self.missed.append(label)
            except Stop:
                pass
            for t in workers:
                t.join()
            self.result = (f"Stopped: {self.halted}" if self.halted
                           else "Cancelled" if self.cancelled
                           else "Some pictures were missed: " + ", ".join(self.missed)
                           if self.missed else "Pictures are ready")
        finally:
            self.running = False
