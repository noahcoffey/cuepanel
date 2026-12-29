"""Starts the real server.py in a copy of this folder, with no Wirecast running.

For the Windows test on GitHub. Cameras are pointed at an address that does not
exist, so nothing real can be reached.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PORT = 8799


def main():
    here = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        for name in ("server.py", "cameras.py", "pictures.py", "previews.py", "index.html",
                     "logo.svg", "config.example.json"):
            shutil.copy(here / name, folder)
        # Like the config.json made by the first version of the panel.
        config = {"pin": "2468", "port": PORT, "layers": [3], "preview_ips": ["127.0.0.1"],
                  "cameras": [{"id": c, "name": c, "ip": "127.0.0.1", "port": 9}
                              for c in ("left", "right")]}
        (Path(folder) / "config.json").write_text(json.dumps(config), encoding="utf-8")
        panel = subprocess.Popen([sys.executable, "server.py"], cwd=folder)
        cookie = ""

        def call(path, body=None):
            nonlocal cookie
            request = urllib.request.Request(
                f"http://127.0.0.1:{PORT}{path}",
                data=None if body is None else json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "Cookie": cookie})
            try:
                with urllib.request.urlopen(request, timeout=10) as r:
                    cookie = (r.headers["Set-Cookie"] or cookie).split(";")[0]
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, json.loads(e.read())
        try:
            for _ in range(60):
                try:
                    call("/api/login", {"pin": config["pin"]})
                    break
                except OSError:
                    time.sleep(0.5)
            state = {}
            for _ in range(20):
                state = call("/api/state")[1]
                if state["error"] != "Connecting to Wirecast":
                    break
                time.sleep(0.5)
            print("Panel says:", state["error"])
            # GitHub's computer does not have Wirecast installed.
            assert state["error"].startswith("Cannot reach Wirecast"), state["error"]
            assert len(state["shots"]) == 13 and len(state["easy"]["shots"]) == 13
            for path, body in (("/api/shot", {"index": 0}), ("/api/easy", {"index": 0}),
                               ("/api/go", {"key": "x"}), ("/api/pictures/start", {}),
                               ("/api/ptz/preset", {"camera": "left", "number": 1})):
                code, reply = call(path, body)
                print(path, code, reply)
                assert code == 409, "should be refused without Wirecast"
            time.sleep(6)  # long enough for the video library to load or fail
            assert panel.poll() is None, "the panel stopped by itself"
            assert call("/api/state")[0] == 200
            print("OK")
        finally:
            panel.terminate()
            panel.wait(10)


if __name__ == "__main__":
    main()
