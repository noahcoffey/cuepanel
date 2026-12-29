"""Low-bandwidth NDI camera previews.

Video runs in a child process, so a fault in the video library cannot stop the
switching controls. The child exists only while somebody has the page open.
"""
import io
import json
import multiprocessing
import os
import signal
import threading
import time
from pathlib import Path


def capture(names, ips, conn):
    """Child process: send (index, jpeg) about once a second per camera."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # Ask the cameras directly by address. Discovery by broadcast would need a
    # firewall change. This setting applies to this process only.
    folder = Path(__file__).resolve().parent / "ndi"
    folder.mkdir(exist_ok=True)
    (folder / "ndi-config.v1.json").write_text(
        json.dumps({"ndi": {"networks": {"ips": ",".join(ips)}}}), encoding="utf-8")
    os.environ["NDI_CONFIG_DIR"] = str(folder)

    import numpy as np
    from cyndilib.finder import Finder
    from cyndilib.receiver import Receiver, ReceiveFrameType
    from cyndilib.video_frame import VideoRecvFrame
    from cyndilib.wrapper import RecvBandwidth, RecvColorFormat
    from PIL import Image

    video = ReceiveFrameType.recv_video
    finder = Finder()
    finder.open()
    feeds, next_look, next_alive = {}, 0.0, 0.0
    while True:
        now = time.monotonic()
        if now >= next_alive:
            conn.send(None)  # raises, ending this process, if the panel is gone
            next_alive = now + 1
        if len(feeds) < len(names) and now >= next_look:
            next_look = now + 2
            found = {s.name: s for s in finder.iter_sources()}
            for i, name in enumerate(names):
                if i not in feeds and name in found:
                    receiver = Receiver(color_format=RecvColorFormat.RGBX_RGBA,
                                        bandwidth=RecvBandwidth.lowest,
                                        recv_name="Control panel preview")
                    frame = VideoRecvFrame()
                    receiver.set_video_frame(frame)
                    receiver.set_source(found[name])
                    feeds[i] = {"rx": receiver, "frame": frame, "next": 0.0}
        for i, feed in feeds.items():
            frame, latest = feed["frame"], None
            for _ in range(10):  # drain, so the picture is never a backlog
                if feed["rx"].receive(video, 5) != video:
                    break
                latest = np.empty(frame.get_buffer_size(), np.uint8)
                frame.fill_p_data(latest)
            now = time.monotonic()
            if latest is None or now < feed["next"]:
                continue
            feed["next"] = now + 0.9
            w, h, stride = frame.xres, frame.yres, frame.get_line_stride()
            pixels = latest[:stride * h].reshape(h, stride)[:, :w * 4]
            image = Image.fromarray(pixels.reshape(h, w, 4)[:, :, :3].copy())
            image.thumbnail((640, 640))
            out = io.BytesIO()
            image.save(out, "JPEG", quality=70)
            conn.send((i, out.getvalue()))
        if not feeds:
            time.sleep(0.1)


class Previews(threading.Thread):
    def __init__(self, names, ips, target=capture, stale=5.0, idle=10.0, retry=5.0):
        super().__init__(daemon=True)
        self.names, self.ips, self.target = names, ips, target
        self.stale, self.idle, self.retry = stale, idle, retry
        self.frames = {}  # index -> (sequence, jpeg, time received)
        self.last_seen = float("-inf")

    def view(self):
        """Newest picture number per camera, or None when there is no current one."""
        self.last_seen = now = time.monotonic()
        out = []
        for i in range(len(self.names)):
            f = self.frames.get(i)
            out.append(f[0] if f and now - f[2] < self.stale else None)
        return out

    def frame(self, index):
        """(sequence, jpeg) of a current picture, or None."""
        f = self.frames.get(index)
        return f[:2] if f and time.monotonic() - f[2] < self.stale else None

    def jpeg(self, index):
        f = self.frame(index)
        return f[1] if f else None

    def run(self):
        context = multiprocessing.get_context("spawn")
        sequence = 0
        while True:
            if time.monotonic() - self.last_seen > self.idle:
                time.sleep(0.2)
                continue
            ours, theirs = context.Pipe(duplex=False)
            child = context.Process(target=self.target, daemon=True,
                                    args=(self.names, self.ips, theirs))
            child.start()
            theirs.close()
            heard = time.monotonic()
            wanted = True
            try:
                while True:
                    now = time.monotonic()
                    wanted = now - self.last_seen <= self.idle
                    if not wanted or now - heard > 20:  # nobody watching, or hung
                        break
                    if ours.poll(0.2):
                        message = ours.recv()
                        heard = time.monotonic()
                        if message:
                            sequence += 1
                            self.frames[message[0]] = (sequence, message[1], heard)
            except (EOFError, OSError):
                pass
            child.terminate()
            child.join(2)
            ours.close()
            if wanted:
                time.sleep(self.retry)
