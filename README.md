# RelayVSR Autopilot

![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

Chunked, OOM-safe, resolution-targeted video upscaling built on ComfyUI's **native RelayVSR nodes** — driven from a browser UI, a desktop GUI or the CLI. Batch folders, resume after crash, automatic x2/x4 model choice, per-chunk verification and cleanup.

## Why
<p align="center">
  <img src="docs/screenshot.png" alt="RelayVSR Autopilot web launcher" width="100%">
</p>

<p align="center"><sub>Web launcher: native Browse dialog, live pipeline, chunk grid, ETA and a colored log — no tkinter required.</sub></p>
A native RelayVSR graph keeps the whole clip in RAM as float32 frames — roughly **100 MB per 4K frame**. Long videos simply die with OOM or freeze the machine.

Autopilot splits the source into 2–30 s chunks, upscales each one through the ComfyUI API, verifies the resolution of every returned file, concatenates with ffmpeg and cleans up the temp files. Peak memory is bounded by the chunk length, not by the video length.

## Features

- **Web launcher** (recommended): local page with a real OS **Browse** dialog, a built-in file explorer, live pipeline visualization, chunk grid, ETA, colored log, STOP button and remembered settings. No tkinter needed.
- **Desktop GUI** (tkinter) with the same core pipeline and an in-window log.
- **ComfyUI node** with two buttons: launch the GUI or open the web launcher.
- Single file **or a folder queue**, processed sequentially.
- Auto model choice: x2 when `src × 2 ≥ target`, otherwise x4, then a lanczos finish to exact HD / 2K / 4K / custom `WxH`.
- `detail` control (0…1) to tame over-sharpening on clean or AI-generated sources.
- **Resume** after any crash, per-chunk retries, resolution self-check of every downloaded result.
- Cleanup: workdir to the Recycle Bin **or** permanent delete, duplicate chunk files removed.
- No third-party Python packages required (stdlib only; `send2trash` is used if present).

## Requirements

- **ComfyUI** recent enough to include the native RelayVSR nodes (`RelayVSRConditioning`, `VSRDecode`).
- **ffmpeg** and **ffprobe** on `PATH` (or unpacked into `tools/ffmpeg/bin/`).
- Python 3.10+ — the one bundled with ComfyUI portable works fine.
- Windows is the primary target for the launchers (`.bat`, Recycle Bin, native dialogs). The CLI engine itself is platform-independent.

## Install

1. **ComfyUI Manager → Install via Git URL**, or:
   ```bash
   cd ComfyUI/custom_nodes
   git clone https://github.com/Lepraz/comfyui-relayvsr-autopilot.git
   ```
   Restart ComfyUI.

2. **Weights** — run `tools/download_models.bat` (resumable), or download manually from [Comfy-Org/RelayVSR](https://huggingface.co/Comfy-Org/RelayVSR):
   ```
   ComfyUI/models/
   ├── diffusion_models/
   │   ├── relayvsr_x2_lightx2v_int8_convrot.safetensors
   │   └── relayvsr_x4_int8_convrot.safetensors
   └── vae/
       ├── relayvsr_flash_vae_x2_fp32.safetensors
       └── relayvsr_flash_vae_x4_fp32.safetensors
   ```
   Restart ComfyUI afterwards.

3. **ffmpeg / ffprobe** — put `ffmpeg.exe` and `ffprobe.exe` in a folder (e.g. `C:\ffmpeg\bin`) and add that folder to `PATH`. Verify with `ffmpeg -version` and `ffprobe -version`.

4. Open the checklist workflow from `workflows/` (English and Russian variants are included) by dragging it onto the ComfyUI canvas and follow the steps. The two muted loader nodes are model checkers, they are not part of the processing graph.
   *Optional:* the big decorative labels use `PixaromaLabel` from **ComfyUI-Pixaroma**. Without that pack those nodes show as missing — they can be deleted safely.

## Run

Start the ComfyUI server first, then pick one of the three ways.

### Web launcher (recommended)

Double-click **`tools/START_WEB.bat`** → the page opens at `http://127.0.0.1:8765/`.

- **Browse…** opens the native Windows dialog; the icon next to it opens a built-in file browser (drives, breadcrumbs, search, quick access).
- Set target / chunk length / detail, press **START PROCESSING**.
- **STOP** terminates the engine; progress is saved, press START again to resume.
- Stop the server with `Ctrl+C` in its console window.
- Custom port: set `RELAYVSR_WEB_PORT` before launching.
- The header shows the running **BUILD** number and health chips (engine, ffmpeg, ffprobe, ComfyUI, native dialog, free disk space).

### Desktop GUI

Double-click **`tools/START.bat`**. It looks for a Python that actually has a working tkinter.

Portable ComfyUI ships `python_embeded` **without tkinter**. One-time fix: install the *same* Python version that ComfyUI uses (see the `Using Python` line at the top of the ComfyUI console), then run **`tools/install_tkinter_embedded.bat`** — it copies the tkinter package and the tcl/tk runtime into `python_embeded` and verifies the result. The web launcher works without any of this.

### From the ComfyUI canvas

Add the **RelayVSR Autopilot Launcher** node (category `RelayVSR`) and use its two buttons.

### CLI

```bash
python tools/relayvsr_auto.py "input.mp4" --target 4k --chunk-sec 5 --detail 0.5 --retries 2
```

Useful flags: `--mode fit|stretch|crop`, `--upscale-method lanczos|bicubic|area`, `--crf`, `--seed`, `--fast-split`, `--keep-chunks`, `--server`, `--comfy-input-dir`, `--comfy-output-dir`, `--workdir`, `--output`.

## Where the results go

`<Results dir>/<name>_<TARGET>_relayvsr.mp4`

The results dir is resolved in this order: explicit **Results dir** setting → `<ComfyUI output dir>/relayvsr_result` → `<ComfyUI root>/output/relayvsr_result` → `tools/jobs`. The web UI shows the resolved path and has an **Open results** button.

## Settings

| Setting | Meaning |
| --- | --- |
| **Target resolution** | HD / 2K / 4K or custom `WxH`. |
| **Chunk length** | The key memory knob. Shorter = lower peak RAM. |
| **Detail** | `VSRDecode` detail. 0 = soft, 1 = maximum (can over-sharpen). |
| **Frame mode** | `fit` keeps aspect, `stretch` forces exact size, `crop` center-crops. |
| **Re-encode CRF** | x264 constant quality for the **fallback** concat re-encode. Lower = better quality, bigger file. Ignored when concat succeeds with `-c copy`. |
| **Fast split** | `-c copy` splitting: very fast and lossless, but cuts snap to existing keyframes, so chunks can be longer than requested. Off = exact cuts via re-encode. |
| **Retries per chunk** | Retries of the whole upload → queue → wait → download → verify cycle. 1 = 2 attempts total. Does not fix systematic errors. |
| **Cleanup method** | Recycle Bin (silent), Delete permanently (frees disk space), or Keep everything. |

### Memory: the real limit is RAM, not VRAM

One 4K frame inside ComfyUI ≈ 100 MB (float32):

| target | chunk-sec | peak RAM | verdict |
| --- | --- | --- | --- |
| 4K | 15 | ~90–110 GB | ❌ freeze |
| 4K | 8 | ~50–60 GB | ⚠️ |
| 4K | 5 | ~30–35 GB | ✅ |
| 4K | 4 | ~25 GB | ✅ safe |
| 2K | 10 | ~15–20 GB | ✅ |
| HD | 15 | ~8–10 GB | ✅ |

### Recommended presets

| Source | target | chunk-sec | detail |
| --- | --- | --- | --- |
| Real noisy footage | 4k | 8–10 | 0.8–1.0 |
| AI-generated / clean | 4k / 2k | 5 | 0.25–0.5 |
| Animation | 2k / 4k | 5–8 | 0.3–0.6 |
| Low RAM | any | 4 | any |

## Resume and stop

Progress is stored in `<workdir>/state.json`. After a crash, an OOM or a manual STOP, just start again with the **same parameters** — finished chunks are skipped.

If you change target / chunk length / detail for the same file, the engine refuses to continue with a mixed plan: delete `<Results dir>/<name>_relayvsr` and start over.

## Troubleshooting

- **`ffmpeg`/`ffprobe` not found** — add the `bin` folder to `PATH` and reopen the console.
- **Node not found (`RelayVSRConditioning`, `VSRDecode`)** — update ComfyUI.
- **GUI button reports success but no window appears** — check `tools/gui_launch.log`; usually tkinter is missing in `python_embeded`. Use the web launcher instead.
- **Port 8765 is busy** — the launcher replaces its own older instance automatically and picks the next free port if the port belongs to another application.
- **Old web UI still showing** — the header displays the build number; restart `START_WEB.bat` and hard-refresh the page (`Ctrl+F5`).
- **Repeated OOM on the same chunk** — lower the chunk length instead of raising retries.

## Notes

- Cleanup removes `chunk_*.mp4` from the ComfyUI `input/` and `output/relayvsr_auto` folders. Do not run other chunk-based jobs in parallel while it is enabled.
- The Recycle Bin does **not** free disk space — for long queues choose *Delete permanently*.
- The engine's console messages are currently in Russian; the launchers, the node and the docs are in English.

## Repository layout

```
comfyui-relayvsr-autopilot/
├── __init__.py                  # node + /relayvsr/* server routes
├── web/js/relayvsr_button.js    # launch buttons inside the node
├── workflows/                   # checklist workflows (EN / RU)
└── tools/
    ├── relayvsr_auto.py             # pipeline engine (CLI)
    ├── relayvsr_launcher_web.py     # browser launcher
    ├── relayvsr_launcher.py         # tkinter launcher
    ├── START_WEB.bat / START.bat
    ├── install_tkinter_embedded.bat
    └── download_models.bat
```

## Credits

RelayVSR by **Comfy-Org** (the x2 pair retrained by **LightX2V**); native ComfyUI support since PR #17511. This repository is an independent automation wrapper and is not affiliated with the model authors. Model weights keep their original licenses.

## License

MIT — see `LICENSE.txt`.