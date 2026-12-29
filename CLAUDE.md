# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

CuePanel is a browser-based switcher for volunteer video teams. It drives Wirecast over COM and PTZOptics-style cameras over HTTP and VISCA. The backend is plain Python (`http.server`, no web framework) and the front end is a single `index.html`. There is no build step or configured linter. `README.md` has equipment setup, the config table and troubleshooting.

## Commands

On macOS or Linux, use `python3` if `python` is missing.

```sh
python -m unittest -v test_server test_demo              # full suite, about 100 s
python -m unittest test_server.PanelTest.test_auth       # one test
python check_start.py                                    # real server.py with no Wirecast (port 8799)
python demo.py                                           # simulator: http://localhost:8791, PIN 0000
```

- Test classes use ephemeral ports and temporary directories, so they can run in parallel. This takes about 35 s in a POSIX shell. The `Ran N` counts must add up to the full suite's count:

  ```sh
  for c in $(sed -nE 's/^class ([A-Za-z]+Test)\(.*/test_server.\1/p' test_server.py) test_demo; do (python -m unittest "$c" 2>&1 | sed "s/^/$c: /") & done; wait
  ```

- `did not move: HTTP Error 500` in the test output is expected; a test makes the fake camera refuse.
- `check_start.py` expects Wirecast to be unreachable. CI runs it and the suite on Windows with Python 3.12 and 3.14.
- The real server needs Windows with Wirecast running, so use `demo.py` to try changes elsewhere. It needs only Pillow (without it there are no pictures). `--go-takes all|one`, `--position true|target`, `--streaming` and `--autolive` simulate equipment differences that the switching logic must handle.
- `index.html` is read once at startup. Restart the server or demo after editing it.

## Safety rules

This software runs live shows. The docstring at the top of `server.py` lists rules that must hold; many are covered by tests:

- Attach only to a running Wirecast. Never launch it, save the document, or add stream or record commands.
- Hold no COM references between calls.
- Drop a command that missed its deadline; never run it late. `WirecastWorker.in_time()` goes before each change.
- Never send a live camera to a preset. Only a held arrow may move it, and only with `allowLive`. A camera stays locked for `UNLOCK_AFTER` seconds after leaving live, because a fade may still show it.
- A moving camera stops by itself when browser heartbeats stop (`Camera.HOLD`).
- Preset pictures move cameras, so they are refused while streaming or recording, and stop without moving back if either starts.
- With AutoLive on, a selection goes on air at once, so shots that would move a camera are refused.
- Treat an unknown Wirecast state as unsafe.

At the web layer, POSTs must be JSON (this blocks cross-site requests), and only `branding` from the config is rendered into the page. Raise `UserError` for problems the operator should see; it becomes a 409 with that message.

## Architecture

**Threads.** `WirecastWorker` is the only thread that touches COM; everything else calls `submit("read" | "arrange" | "go")`, which queues a job with a deadline. Each `Camera` is a thread that does all of that camera's network I/O. `Previews` runs NDI capture in a spawned child process so a video library crash cannot stop switching. `App.busy` allows one switching command at a time; stopping a camera and cancelling pictures bypass it. Wirecast, camera position and preview polling run only while a page is asking for `/api/state`.

**Selecting and taking a shot.** `App.choose` re-reads Wirecast, checks locks, recalls the preset if needed, then sets the preview on every relevant layer: the camera on layer 3 (`CAMERA_LAYER`), plus `scene` and optionally `clear_layer`. The state sent to the page includes a `key` made of every layer's live and preview IDs plus the next camera's movement `revision`. Go live sends that key back, and the server refuses if anything changed since the operator saw it. One Wirecast Go may take a single layer or all of them, so `_do_go` checks each layer before pressing. Afterwards `return_camera` / `queue_previous` puts the outgoing camera in preview once the fade has finished.

**Knowing where a camera is.** Cameras may report their actual position or already report their destination. `Camera._arrive` believes a position only after gradual movement, or if the camera was already there, and otherwise waits the full `preset_seconds`. Learned preset positions are saved in `positions.json`. `is_at(preset)` is how the panel decides whether a shot needs movement, and so whether it is locked.

**Two views, one state.** Full view uses `named_shots`; Simple view uses `easy_shots`, where each button lists alternative angles and `App.options` ranks those usable without moving a live camera. Both come from the same `/api/state` response, polled every 0.7 s. The server decides each button's `look`; the page only paints it.

**Substituting equipment.** The demo and tests run the real `App`, `WirecastWorker` and `Camera` with replaced edges. `WirecastCom`, `demo.DemoWirecast` and `test_server.FakeWirecast` must keep the same `catalog` / `status` / `select` / `go` methods, so change all three together. `DemoCamera` overrides `_recall`, `_ask` and `_send`; `FakeCamera` in the tests is a real local VISCA and HTTP server.

## Configuration

`config.example.json` is live code: it is loaded as `DEFAULTS` and supplies any top-level key missing from `config.json`. The merge is shallow (only `branding` is also merged by field). The demo uses it too, replacing `easy_shots`, and `check_start.py` asserts 13 shots in each view, so update that when changing the example shots. Older `config.json` files must keep working, so give new settings a default there.

`config.json` (contains the PIN), `positions.json`, `stills/` and `ndi/` are local and git-ignored. Example addresses must stay in the documentation-only `192.0.2.x` range.
