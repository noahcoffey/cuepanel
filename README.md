# CuePanel

[![Windows tests](https://github.com/noahcoffey/cuepanel/actions/workflows/windows.yml/badge.svg)](https://github.com/noahcoffey/cuepanel/actions/workflows/windows.yml)

**Pick a shot. Check the picture. Go live.**

CuePanel is a browser-based switcher for volunteer video teams. An operator can tap **Podium** without knowing which camera covers the speaker, which preset frames it, or which Wirecast layers carry the microphone and logo.

When two cameras cover the same shot, the panel can use the one that's off air. If getting the shot would require moving the live camera, the preset stays locked.

![CuePanel Simple View with Band live, Podium queued next, and ten named shot buttons](docs/simple-view.png)

## Try it without equipment

The simulator runs the panel with a pretend Wirecast document, two moving cameras and three fixed cameras. It leaves your real cameras and local configuration alone. Python 3.12 or 3.14 is a good starting point. Pillow supplies the simulated pictures.

From the project directory, run these commands in a Python environment of your choice.

```sh
python -m pip install Pillow
python demo.py
```

Open [localhost:8791/#simple](http://localhost:8791/#simple) and enter the **demo PIN `0000`**. On macOS or Linux, use `python3` if needed.

1. Choose **Band** and watch **Next** while the camera moves.
2. When the framing looks right, press **Go live**. The picture moves to **Live**.
3. Choose **Podium**. The demo has a second angle available, so the audience can stay on Band while the next shot lines up.
4. Switch to **Full** to see which camera the panel picked and which presets are locked.
5. Select **Take preset pictures** to populate the shot buttons. The demo uses two bundled AI-generated images of a fictional event. Both moving cameras pan and zoom over the same stage, so each preset returns to the same framing. The entrance camera faces the audience. The demo saves pictures in a temporary directory for this session.

**Go live** takes the prepared shot to program. Streaming and recording are controlled separately in Wirecast.

## Two views for the same show

| [Simple](http://localhost:8765/#simple) | [Full](http://localhost:8765/#full) |
| --- | --- |
| Choose by shot name and reference picture. | See presets grouped by camera and monitor individual feeds. |
| Let the panel choose between configured angles. | Select a camera as framed, recall numbered presets, or hold an arrow to adjust framing. |
| Check Next and Live side by side. | Inspect other pending layers and recent operator activity. |

After **Go live** switches cameras, the previous camera appears in **Next**. Press **Go live** again to cut back, or pick another shot. This uses the camera’s current framing and leaves the other layers alone. The panel skips the automatic return under AutoLive or if a different preview was selected during the transition.

Both views share one Wirecast preview. The panel checks for changes to the layer selections and tracked camera movement when you press **Go live**. If it refuses a take, check **Next** again.

> **Before rehearsal:** Turn off AutoLive in Wirecast for the two-step workflow above. With AutoLive enabled, selecting a shot can put it on air immediately.

## Connect to Wirecast

The equipment version runs on the **Windows computer running Wirecast**. It attaches to the first open document through COM. The current layout uses five layers, with cameras on layer 3. Camera control targets PTZOptics-style HTTP preset recall and VISCA over TCP. NDI previews are optional.

### 1. Install and configure

In PowerShell, from the project directory, create a virtual environment and generate the local configuration before starting the server.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -c "import server; server.load_config()"
```

Open `config.json` and note the generated six-digit PIN. **Replace the example names and documentation-only addresses before connecting equipment. See [config.example.json](config.example.json) for a complete example.** Existing settings are preserved. Restart the panel after editing.

| Setting | What to match |
| --- | --- |
| `branding` | Panel name, subtitle, hex accent color and optional base64 PNG logo. These are visible on the login page. |
| `shots` | Layer 3 shot names, button labels and exact NDI source names. |
| `cameras` | Stable camera IDs, addresses and VISCA TCP ports. Use `http_port` for a nonstandard preset endpoint. |
| `named_shots` | Each Full view button's Wirecast shot and optional camera ID and preset number. |
| `easy_shots` | Each Simple view button and the angles that can supply it. |
| `scene` and `clear_layer` | The logo, audio, background and optional overlay clearing shots in your document. |
| `preview_ips` and `previews` | NDI discovery addresses. Set `previews` to `false` to run without pictures. |
| `queue_previous_camera` | Defaults to `true`. Set to `false` to leave the preview as Wirecast sets it after a take. |
| `preset_seconds` | Allow enough time for the longest move when the camera cannot reliably report its progress. |

For example, this **one entry** in `easy_shots` gives the operator two ways to frame a podium.

```json
{
  "name": "Podium",
  "clear": true,
  "from": [
    { "camera": "left", "preset": 1 },
    { "camera": "right", "preset": 6 }
  ]
}
```

Save both presets on the cameras first. Each camera ID needs a corresponding Wirecast shot in `named_shots`. With `clear` enabled, selecting Podium also queues the shots configured in `clear_layer`.

### 2. Start the panel

Open the intended document in Wirecast, then double-click **start.bat**. Open [localhost:8765](http://localhost:8765) and enter your local PIN. Use the default loopback address for local operation. The built-in server uses HTTP. Keep it off the public internet.

### 3. Rehearse before going on air

- Open **Pre-service checks**. Verify the camera feeds, PTZ responses and layer names. Check actual audio levels on Wirecast's meters.
- In **Full**, choose **Take preset pictures** to refresh the button images. This moves cameras, including cameras currently on program. Run it only when that output can safely move. The panel blocks capture while Wirecast is streaming or recording.
- Take each angle in rehearsal. Check the camera locks during fades and confirm the logo, overlays and audio follow each shot.
- Compare the low-rate NDI previews with Wirecast's program monitor. The panel shows camera feeds, so use Wirecast to verify the final composite.

## When something looks wrong

| Symptom | What to check |
| --- | --- |
| A shot is locked | Cut to another camera and let the transition finish. Manual on-air adjustments require **Enable live movement** in Full view. |
| Preview lost | Check the source name and NDI connectivity. A saved button picture only shows reference framing. |
| A different shot is waiting | Check the shared preview and **Full → Activity**. The panel keeps up to 80 recent actions in memory until restart. |
| Wirecast is unavailable | Confirm Wirecast is running with the intended document open on the same Windows machine. |

## Development

Run the simulated tests from the project directory. The Windows startup check expects Wirecast to be unavailable.

```sh
python -m unittest -v test_server test_demo
python check_start.py
```

Use `python demo.py --help` to explore AutoLive, streaming, transition behavior and camera position reporting.

[server.py](server.py) coordinates Wirecast and serves [the panel](index.html). [cameras.py](cameras.py) handles PTZ control, [previews.py](previews.py) isolates NDI capture in a child process, and [pictures.py](pictures.py) captures reference stills.

Keep `config.json`, `positions.json`, `stills/` and `ndi/` local. When reporting a problem, include the steps to reproduce it in the demo and remove any PINs, camera addresses and identifying images.

## Branding and license

Change `branding.name`, `branding.subtitle` and `branding.accent` in `config.json` to match your production. Leave `branding.logo_png` empty for the CuePanel icon, or paste the result of this PowerShell command into that field.

```powershell
[Convert]::ToBase64String([IO.File]::ReadAllBytes((Resolve-Path .\logo.png).Path))
```

If you supply a configuration without a `pin` field, CuePanel generates and saves a new PIN on first launch. Keep the entire configuration private.

CuePanel is an independent project distributed under the [MIT License](LICENSE).
