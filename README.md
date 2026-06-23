# Scan3D — camera to 3D

A web app that turns photos of a physical object (captured from several angles)
into a 3D model, previewable in the browser and downloadable as GLB/OBJ/STL.

## How it works (hosted / static)

The front-end (`index.html` + `js/*`) is a **static site** — it can be hosted on
GitHub Pages with no backend. Generation runs **in the browser**, calling a free
Hugging Face Space (`tencent/Hunyuan3D-2mv`) directly via `@gradio/client`. So
anyone can open the URL, capture an object, and download a model with zero setup.

**Optional — import into your own Blender.** Each user who wants the generated
model dropped into their own Blender runs a tiny local helper:

```bash
python3 blender-relay.py        # needs nothing but Python 3
```

with Blender open and the MCP addon's socket server on `127.0.0.1:9876`. The page
then POSTs the GLB to `http://127.0.0.1:9777/import`. This works from an HTTPS
page because `localhost` is a trustworthy origin and the relay sets the CORS +
Private Network Access headers. Best supported in Chrome/Edge.

## Legacy local server (`bridge.py`)

`bridge.py` is the original all-in-one local server (serves the files over HTTPS,
proxies Rodin/HF, relays to Blender). It's no longer required now that generation
is in-browser, but it's kept for fully-local/offline use and the `DEMO=1` mode.
The notes below describe it.

## Why HTTPS?

`getUserMedia()` (the phone camera) only works in a secure context.
`http://localhost` counts as secure, but a phone hitting the laptop's LAN IP
does not — so the bridge serves HTTPS with a self-signed cert and binds to
`0.0.0.0` so the phone can reach it.

## Run it

1. **Start Blender** and enable the MCP addon:
   - Turn on the addon's socket server (it listens on `127.0.0.1:9876`).
   - Enable **Use Hyper3D Rodin** and set the API key to `vibecoding`
     (the free trial key).

2. **Start the bridge.** Use the bundled venv (it has `requests`,
   `cryptography`, and `gradio_client` for the free Hugging Face engine):
   ```bash
   .venv/bin/python bridge.py            # set up once: python3 -m venv .venv
                                         # && .venv/bin/pip install requests cryptography gradio_client pillow
   ```
   `cryptography` is only needed for in-process cert generation; if it's
   missing the bridge falls back to `openssl`, and if that's missing too it
   serves plain HTTP on localhost (phone camera will not work over the LAN).

   **Pick an engine** (the photo→3D step) via `ENGINE`:
   ```bash
   # Free, no key — Hugging Face Space (Hunyuan3D-2). Flaky but free.
   ENGINE=hf PORT=8799 .venv/bin/python bridge.py

   # Paid Rodin — needs a funded key:
   ENGINE=rodin RODIN_API_KEY=<key> PORT=8799 .venv/bin/python bridge.py

   # Offline demo — no cloud, always returns a bundled sample model:
   DEMO=1 PORT=8799 .venv/bin/python bridge.py
   ```

3. **Open the printed URL.**
   - Desktop: `https://localhost:8765`
   - Phone (same Wi-Fi): `https://<lan-ip>:8765` — accept the self-signed
     certificate warning once.

## HTTP contract

| Method | Route                         | Body / Query                                  | Returns |
|--------|-------------------------------|-----------------------------------------------|---------|
| GET    | `/`                           | —                                             | `index.html` |
| GET    | `/js/<file>`, other assets    | —                                             | static file (correct MIME, path-traversal guarded) |
| POST   | `/api/generate`               | multipart: image file(s) + optional `prompt`, `bbox_condition` | `{"uuid","subscription_key"}` or `{"error"}` |
| POST   | `/api/status`                 | JSON `{"subscription_key"}`                    | `{"done":bool,"failed":bool,"statuses":[...]}` |
| GET    | `/api/result?uuid=<uuid>`     | —                                             | GLB bytes, `Content-Type: model/gltf-binary` (disk-cached) |
| POST   | `/api/blender-import`         | JSON `{"uuid","name"}`                         | Blender's JSON reply or `{"error"}` |
| GET    | `/view?id=<uuid>`             | —                                             | standalone Three.js viewer (QR-share target) |

### Notes for the front-end

- `/api/generate` expects `multipart/form-data` with one or more file parts
  (any field name; filenames are reassigned to `0000.jpg`, `0001.jpg`, …) plus
  optional text fields `prompt` and `bbox_condition` (a JSON string).
- Poll `/api/status` until `done` is `true` (or `failed` is `true`). `statuses`
  is the raw per-job status list for display.
- `/api/result` streams the GLB and caches it at `.cache/<uuid>.glb`, so
  `/view` and re-fetches are cheap. Error cases return JSON, not bytes.
- `/api/blender-import` returns whatever the addon sends back —
  `{"status":"success","result":{...}}` on success, or `{"error":"..."}` if
  Blender is not running (the bridge never crashes on a refused connection).
- `/view?id=<uuid>` is a self-contained page (Three.js via CDN importmap) that
  loads `/api/result?uuid=<id>` with orbit, zoom, auto-rotate, and lighting —
  point a QR code at it for other devices on the LAN.

## Environment variables

| Var             | Default               | Purpose |
|-----------------|-----------------------|---------|
| `PORT`          | `8765`                | Listen port. |
| `ENGINE`        | `rodin`               | `rodin` (paid), `hf` (free Hugging Face), or set `DEMO=1`. |
| `RODIN_API_KEY` | `vibecoding`          | Hyper3D/Rodin API key (sent as `Authorization: Bearer`). |
| `DEMO`          | unset                 | `1` = offline demo mode (bundled `assets/demo.glb`). |
| `HF_MULTIVIEW`  | `1`                   | `1` = feed the captured angles (front/right/back/left) to the multi-view model; `0` = single photo. |
| `HF_SPACE`      | `tencent/Hunyuan3D-2mv` (mv) / `tencent/Hunyuan3D-2` (single) | Hugging Face Space id for `ENGINE=hf`. Default follows `HF_MULTIVIEW`. |
| `HF_API`        | `/generation_all`     | Space endpoint. `/generation_all` = textured (slower); `/shape_generation` = white mesh (faster). |
| `HF_TOKEN`      | unset                 | Optional HF token — fewer queue rejections than anonymous. |
| `HF_STEPS`      | `20`                  | Inference steps. |
| `HF_OCTREE`     | `128`                 | Octree resolution (detail vs. speed). |

For `ENGINE=hf`, generation runs in a background thread (connection retried 3×
since free Spaces are flaky); `/api/status` reports `running`/`done`/`failed`
and the GLB is cached at `.cache/hf-<id>.glb`. Demo and HF jobs are imported
into Blender by importing the cached GLB directly (the Rodin re-download path
only works for real Rodin uuids).

## Generated files

- `.cert/cert.pem`, `.cert/key.pem` — self-signed TLS cert (auto-generated, SAN
  covers `localhost`, `scanner.local`, `127.0.0.1`, and the detected LAN IP).
- `.cache/<uuid>.glb` — downloaded models.
