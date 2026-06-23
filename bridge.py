#!/usr/bin/env python3
"""Local HTTPS bridge for the camera-to-3D scanner web app.

Three jobs:
  1. Serve the front-end static files (index.html, /js/*).
  2. Proxy the Hyper3D/Rodin cloud API so the API key stays server-side and
     the browser never hits CORS.
  3. Relay an import command to a running Blender instance over its raw TCP
     socket (the blender_mcp_addon listens on 127.0.0.1:9876).

HTTPS is not optional: getUserMedia() only works in a secure context. The
laptop itself can use http://localhost, but a phone hitting the laptop's LAN
IP is treated as insecure by the browser and the camera is blocked. A
self-signed cert over 0.0.0.0 is the simplest fix that lets the phone in.
"""

import json
import os
import shutil
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(ROOT, ".cache")
CERT_DIR = os.path.join(ROOT, ".cert")
CERT_FILE = os.path.join(CERT_DIR, "cert.pem")
KEY_FILE = os.path.join(CERT_DIR, "key.pem")

PORT = int(os.environ.get("PORT", "8765"))
RODIN_API_KEY = os.environ.get("RODIN_API_KEY", "vibecoding")

# DEMO mode: skip Rodin entirely and serve a bundled sample model, so the whole
# capture -> generate -> preview -> import -> gallery flow works without API
# credits. Enable with DEMO=1.
DEMO_MODE = os.environ.get("DEMO", "").lower() not in ("", "0", "false", "no")
DEMO_GLB = os.path.join(ROOT, "assets", "demo.glb")
DEMO_DELAY_S = 4  # fake "generating" time so the progress UI is visible
_demo_jobs = {}   # subscription_key -> created epoch seconds

# Engine selection. "rodin" = paid Hyper3D/Rodin cloud (needs RODIN_API_KEY).
# "hf" = a free Hugging Face image-to-3D Space, called via gradio_client. Free
# Spaces are flaky (queues, cold starts, dropped connections), so the worker
# retries the connection and runs in a background thread.
ENGINE = os.environ.get("ENGINE", "rodin").lower()
# Multi-view uses the dedicated mv model (Hunyuan3D-2mv) and feeds the captured
# angles as front/back/left/right. Single-view uses one photo on the base model.
HF_MULTIVIEW = os.environ.get("HF_MULTIVIEW", "1").lower() not in ("0", "false", "no", "")
_default_space = "tencent/Hunyuan3D-2mv" if HF_MULTIVIEW else "tencent/Hunyuan3D-2"
HF_SPACE = os.environ.get("HF_SPACE", _default_space)
HF_API = os.environ.get("HF_API", "/generation_all")  # textured; or /shape_generation
HF_TOKEN = os.environ.get("HF_TOKEN") or None
HF_STEPS = int(os.environ.get("HF_STEPS", "30"))
HF_OCTREE = int(os.environ.get("HF_OCTREE", "256"))

os.makedirs(CACHE_DIR, exist_ok=True)

_jobs = {}                  # job_id -> {"status","glb","error"}
_jobs_lock = threading.Lock()


def _downscale_jpeg(data, dest, max_dim=1024, quality=85):
    """Shrink an uploaded photo before sending it to the Space. Full-res photos
    make the upload time out on flaky free Spaces, and the models downscale
    internally anyway. Falls back to the raw bytes if PIL isn't available."""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        im.thumbnail((max_dim, max_dim))
        im.save(dest, "JPEG", quality=quality)
    except Exception:
        with open(dest, "wb") as fh:
            fh.write(data)


def _extract_glb_path(result):
    """Pull the GLB filepath out of a gradio_client result (Model3D/File outputs
    come back as a dict with 'value' or a plain path string). Prefer the last
    .glb so /generation_all returns the textured mesh, not the white one."""
    items = result if isinstance(result, (list, tuple)) else [result]
    found = None
    for it in items:
        val = it.get("value") if isinstance(it, dict) else it
        if isinstance(val, str) and val.lower().endswith(".glb"):
            found = val
    return found


def _hf_worker(job_id, image_paths, prompt):
    """Background generation against a Hugging Face Space."""
    try:
        from gradio_client import Client, handle_file

        client = None
        last_err = None
        for _ in range(3):  # free Spaces frequently drop the first connection
            try:
                client = Client(HF_SPACE, hf_token=HF_TOKEN, verbose=False)
                break
            except Exception as exc:
                last_err = exc
                time.sleep(3)
        if client is None:
            raise RuntimeError(f"無法連線 Hugging Face Space（{HF_SPACE}）：{last_err}")

        base = dict(
            caption=prompt or "",
            steps=HF_STEPS,
            guidance_scale=5.0,
            seed=1234,
            octree_resolution=HF_OCTREE,
            check_box_rembg=True,
            num_chunks=8000,
            randomize_seed=True,
        )
        if HF_MULTIVIEW:
            # Capture order from capture.js is front, right, back, left, top.
            # Map the first four to the model's view slots; top is unused.
            input_args = {
                "image": None,
                "mv_image_front": handle_file(image_paths[0]) if len(image_paths) > 0 else None,
                "mv_image_right": handle_file(image_paths[1]) if len(image_paths) > 1 else None,
                "mv_image_back": handle_file(image_paths[2]) if len(image_paths) > 2 else None,
                "mv_image_left": handle_file(image_paths[3]) if len(image_paths) > 3 else None,
            }
        else:
            input_args = {
                "image": handle_file(image_paths[0]),
                "mv_image_front": None, "mv_image_back": None,
                "mv_image_left": None, "mv_image_right": None,
            }

        # Try the configured endpoint; the textured path (/generation_all) runs a
        # fragile PyMeshLab texture step on the free Space that often throws, so
        # fall back to shape-only — a white model beats no model.
        attempts = [HF_API]
        if "/shape_generation" not in attempts:
            attempts.append("/shape_generation")
        result, gen_err = None, None
        for api in attempts:
            for _try in range(2):  # transient upload/connection timeouts
                try:
                    result = client.predict(**input_args, **base, api_name=api)
                    if _extract_glb_path(result):
                        break
                    gen_err = RuntimeError(f"Space 沒有回傳 GLB：{result}")
                    result = None
                except Exception as exc:
                    gen_err = exc
                    result = None
                    time.sleep(2)
            if result is not None:
                break
        if result is None:
            raise RuntimeError(f"生成失敗：{gen_err}")

        glb_src = _extract_glb_path(result)
        if not glb_src or not os.path.exists(glb_src):
            raise RuntimeError(f"Space 沒有回傳 GLB：{result}")
        dest = os.path.join(CACHE_DIR, f"{job_id}.glb")
        shutil.copyfile(glb_src, dest)
        with _jobs_lock:
            _jobs[job_id] = {"status": "done", "glb": dest, "error": None}
    except Exception as exc:
        with _jobs_lock:
            _jobs[job_id] = {"status": "failed", "glb": None, "error": str(exc)}

RODIN_BASE = "https://hyperhuman.deemos.com/api/v2"
BLENDER_HOST = "127.0.0.1"
BLENDER_PORT = 9876

DONE_STATUSES = {"done", "succeeded"}
FAIL_STATUSES = {"failed", "error"}

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".glb": "model/gltf-binary",
    ".wasm": "application/wasm",
}


# --------------------------------------------------------------------------- #
# Rodin API helpers
# --------------------------------------------------------------------------- #
def _auth():
    return {"Authorization": f"Bearer {RODIN_API_KEY}"}


def rodin_create(images, prompt=None, bbox_condition=None):
    """images: list of (filename, bytes). Returns {uuid, subscription_key}."""
    files = []
    for i, (_name, data) in enumerate(images):
        files.append(("images", (f"{i:04d}.jpg", data, "image/jpeg")))
    files.append(("tier", (None, "Sketch")))
    files.append(("mesh_mode", (None, "Raw")))
    files.append(("texture_mode", (None, "high")))
    if prompt:
        files.append(("prompt", (None, prompt)))
    if bbox_condition:
        # bbox_condition arrives already as a JSON string from the form.
        files.append(("bbox_condition", (None, bbox_condition)))

    resp = requests.post(f"{RODIN_BASE}/rodin", headers=_auth(), files=files)
    data = resp.json()
    if "error" in data:
        return {"error": str(data["error"])}

    uuid = data.get("uuid")
    jobs = data.get("jobs") or {}
    # The real response nests the subscription key under jobs; be lenient about
    # whether jobs is a list of dicts or a dict carrying the key directly.
    sub_key = None
    if isinstance(jobs, list) and jobs:
        sub_key = jobs[0].get("subscription_key")
    elif isinstance(jobs, dict):
        sub_key = jobs.get("subscription_key")
    if sub_key is None:
        sub_key = data.get("subscription_key")

    if not uuid or not sub_key:
        return {"error": f"Unexpected Rodin response: {data}"}
    return {"uuid": uuid, "subscription_key": sub_key}


def rodin_status(subscription_key):
    """Returns {done, failed, statuses}."""
    resp = requests.post(
        f"{RODIN_BASE}/status",
        headers=_auth(),
        json={"subscription_key": subscription_key},
    )
    data = resp.json()
    if "error" in data:
        return {"error": str(data["error"])}

    statuses = [j.get("status") for j in data.get("jobs", [])]
    norm = [str(s).lower() for s in statuses if s is not None]
    failed = any(s in FAIL_STATUSES for s in norm)
    done = bool(norm) and all(s in DONE_STATUSES for s in norm)
    return {"done": done, "failed": failed, "statuses": statuses}


def rodin_download_glb(task_uuid):
    """Fetch (and disk-cache) the GLB bytes for a finished task."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache_path = os.path.join(CACHE_DIR, f"{task_uuid}.glb")
    if os.path.exists(cache_path):
        with open(cache_path, "rb") as fh:
            return fh.read()

    resp = requests.post(
        f"{RODIN_BASE}/download",
        headers=_auth(),
        json={"task_uuid": task_uuid},
    )
    data = resp.json()
    if "error" in data:
        raise RuntimeError(str(data["error"]))

    glb_url = None
    for item in data.get("list", []):
        if str(item.get("name", "")).endswith(".glb"):
            glb_url = item["url"]
            break
    if not glb_url:
        raise RuntimeError("No .glb in download list (job may not be finished).")

    glb = requests.get(glb_url, stream=True)
    glb.raise_for_status()
    body = glb.content
    with open(cache_path, "wb") as fh:
        fh.write(body)
    return body


# --------------------------------------------------------------------------- #
# Blender socket relay
# --------------------------------------------------------------------------- #
def blender_send(command):
    """Send one JSON command to the Blender addon and read the JSON reply.

    The addon reads bytes until json.loads succeeds, executes on Blender's main
    thread, then writes back a single JSON object. We mirror that: send the
    encoded command, then accumulate the reply until it parses.
    """
    try:
        sock = socket.create_connection((BLENDER_HOST, BLENDER_PORT), timeout=5)
    except (ConnectionRefusedError, OSError):
        return {
            "error": (
                f"Blender not reachable at {BLENDER_HOST}:{BLENDER_PORT}. "
                "Start Blender and enable the MCP addon server."
            )
        }

    try:
        sock.settimeout(60)
        sock.sendall(json.dumps(command).encode("utf-8"))
        buffer = b""
        while True:
            chunk = sock.recv(8192)
            if not chunk:
                break
            buffer += chunk
            try:
                return json.loads(buffer.decode("utf-8"))
            except json.JSONDecodeError:
                continue
        return {"error": "Blender closed the connection without a full reply."}
    except socket.timeout:
        return {"error": "Timed out waiting for Blender to respond."}
    except Exception as exc:
        return {"error": f"Blender relay failed: {exc}"}
    finally:
        sock.close()


# --------------------------------------------------------------------------- #
# Multipart parsing (stdlib, no cgi dependency)
# --------------------------------------------------------------------------- #
def parse_multipart(body, content_type):
    """Return (files, fields). files: list of (filename, bytes)."""
    _, _, boundary = content_type.partition("boundary=")
    boundary = boundary.strip().strip('"')
    if not boundary:
        return [], {}
    delim = b"--" + boundary.encode("latin-1")

    files = []
    fields = {}
    for part in body.split(delim):
        if not part or part in (b"--\r\n", b"--", b"\r\n"):
            continue
        part = part.strip(b"\r\n")
        if not part:
            continue
        head, _, content = part.partition(b"\r\n\r\n")
        if not _:
            continue
        headers = head.decode("latin-1", "replace")
        disp_line = ""
        for line in headers.split("\r\n"):
            if line.lower().startswith("content-disposition"):
                disp_line = line
                break
        name = _disp_param(disp_line, "name")
        filename = _disp_param(disp_line, "filename")
        if filename:
            files.append((filename, content))
        elif name:
            fields[name] = content.decode("utf-8", "replace")
    return files, fields


def _disp_param(disposition, key):
    token = f'{key}="'
    idx = disposition.find(token)
    if idx == -1:
        return None
    start = idx + len(token)
    end = disposition.find('"', start)
    return disposition[start:end]


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "ScannerBridge/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- response helpers --------------------------------------------------- #
    def _send_json(self, obj, status=200):
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_bytes(self, data, content_type, status=200, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if filename:
            self.send_header(
                "Content-Disposition", f'inline; filename="{filename}"'
            )
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length else b""

    # -- routing ------------------------------------------------------------ #
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            return self._serve_file(os.path.join(ROOT, "index.html"))
        if path == "/api/result":
            return self._handle_result(query)
        if path == "/view":
            return self._handle_view(query)
        # Any other path is a static asset rooted at the scanner folder.
        return self._serve_static(path)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/generate":
            return self._handle_generate()
        if path == "/api/status":
            return self._handle_status()
        if path == "/api/blender-import":
            return self._handle_blender_import()
        return self._send_json({"error": "Not found"}, status=404)

    # -- static ------------------------------------------------------------- #
    def _serve_static(self, path):
        rel = path.lstrip("/")
        target = os.path.normpath(os.path.join(ROOT, rel))
        # Path-traversal guard: the resolved path must stay inside ROOT.
        if not target.startswith(ROOT + os.sep):
            return self._send_json({"error": "Forbidden"}, status=403)
        return self._serve_file(target)

    def _serve_file(self, target):
        if not os.path.isfile(target):
            return self._send_json({"error": "Not found"}, status=404)
        ext = os.path.splitext(target)[1].lower()
        ctype = MIME_TYPES.get(ext, "application/octet-stream")
        with open(target, "rb") as fh:
            self._send_bytes(fh.read(), ctype)

    # -- API: generate ------------------------------------------------------ #
    def _handle_generate(self):
        if DEMO_MODE:
            job = f"demo-{int(time.time() * 1000)}"
            _demo_jobs[job] = time.time()
            return self._send_json({"uuid": job, "subscription_key": job})
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._send_json(
                {"error": "Expected multipart/form-data"}, status=400
            )
        body = self._read_body()
        files, fields = parse_multipart(body, ctype)
        if not files:
            return self._send_json({"error": "No image files uploaded"}, status=400)
        if ENGINE == "hf":
            job_id = f"hf-{int(time.time() * 1000)}"
            img_dir = os.path.join(CACHE_DIR, job_id + "_in")
            os.makedirs(img_dir, exist_ok=True)
            paths = []
            for i, (_name, data) in enumerate(files):
                p = os.path.join(img_dir, f"{i:04d}.jpg")
                _downscale_jpeg(data, p)
                paths.append(p)
            with _jobs_lock:
                _jobs[job_id] = {"status": "running", "glb": None, "error": None}
            threading.Thread(
                target=_hf_worker,
                args=(job_id, paths, fields.get("prompt") or ""),
                daemon=True,
            ).start()
            return self._send_json({"uuid": job_id, "subscription_key": job_id})
        try:
            result = rodin_create(
                files,
                prompt=fields.get("prompt") or None,
                bbox_condition=fields.get("bbox_condition") or None,
            )
        except Exception as exc:
            return self._send_json({"error": str(exc)}, status=502)
        status = 200 if "error" not in result else 502
        return self._send_json(result, status=status)

    # -- API: status -------------------------------------------------------- #
    def _handle_status(self):
        try:
            payload = json.loads(self._read_body() or b"{}")
        except json.JSONDecodeError:
            return self._send_json({"error": "Invalid JSON"}, status=400)
        sub_key = payload.get("subscription_key")
        if not sub_key:
            return self._send_json(
                {"error": "Missing subscription_key"}, status=400
            )
        if str(sub_key).startswith("demo-"):
            started = _demo_jobs.get(sub_key)
            done = started is None or (time.time() - started) > DEMO_DELAY_S
            return self._send_json({
                "done": done,
                "failed": False,
                "statuses": ["Done"] if done else ["Generating"],
            })
        if str(sub_key).startswith("hf-"):
            with _jobs_lock:
                job = _jobs.get(sub_key)
            if not job:
                return self._send_json(
                    {"done": False, "failed": True, "statuses": [],
                     "error": "找不到生成任務"}
                )
            return self._send_json({
                "done": job["status"] == "done",
                "failed": job["status"] == "failed",
                "statuses": [job["status"]],
                "error": job.get("error"),
            })
        try:
            result = rodin_status(sub_key)
        except Exception as exc:
            return self._send_json({"error": str(exc)}, status=502)
        status = 200 if "error" not in result else 502
        return self._send_json(result, status=status)

    # -- API: result -------------------------------------------------------- #
    def _handle_result(self, query):
        uuid = (query.get("uuid") or [None])[0]
        if not uuid:
            return self._send_json({"error": "Missing uuid"}, status=400)
        if str(uuid).startswith("demo-"):
            with open(DEMO_GLB, "rb") as fh:
                return self._send_bytes(
                    fh.read(), "model/gltf-binary", filename="demo.glb"
                )
        if str(uuid).startswith("hf-"):
            path = os.path.join(CACHE_DIR, f"{uuid}.glb")
            if not os.path.exists(path):
                return self._send_json({"error": "GLB 尚未就緒"}, status=404)
            with open(path, "rb") as fh:
                return self._send_bytes(
                    fh.read(), "model/gltf-binary", filename=f"{uuid}.glb"
                )
        try:
            glb = rodin_download_glb(uuid)
        except Exception as exc:
            return self._send_json({"error": str(exc)}, status=502)
        return self._send_bytes(
            glb, "model/gltf-binary", filename=f"{uuid}.glb"
        )

    # -- API: blender-import ------------------------------------------------ #
    def _handle_blender_import(self):
        try:
            payload = json.loads(self._read_body() or b"{}")
        except json.JSONDecodeError:
            return self._send_json({"error": "Invalid JSON"}, status=400)
        uuid = payload.get("uuid")
        name = payload.get("name") or "ScannedAsset"
        if not uuid:
            return self._send_json({"error": "Missing uuid"}, status=400)
        # Local-file jobs (demo + HF) have a GLB on disk already. The addon's
        # import_generated_asset re-downloads from Rodin, which only works for a
        # real Rodin uuid — so import the local file directly via execute_code.
        local_glb = None
        if str(uuid).startswith("demo-"):
            local_glb = DEMO_GLB
        elif str(uuid).startswith("hf-"):
            local_glb = os.path.join(CACHE_DIR, f"{uuid}.glb")
        if local_glb is not None:
            if not os.path.exists(local_glb):
                return self._send_json({"error": "GLB 不存在"}, status=404)
            path = local_glb.replace("\\", "/")
            code = "import bpy\nbpy.ops.import_scene.gltf(filepath=r'%s')\n" % path
            result = blender_send(
                {"type": "execute_code", "params": {"code": code}}
            )
            status = 200 if "error" not in result else 502
            return self._send_json(result, status=status)
        result = blender_send(
            {
                "type": "import_generated_asset",
                "params": {"task_uuid": uuid, "name": name},
            }
        )
        status = 200 if "error" not in result else 502
        return self._send_json(result, status=status)

    # -- /view standalone viewer ------------------------------------------- #
    def _handle_view(self, query):
        uuid = (query.get("id") or [None])[0]
        if not uuid:
            return self._send_json({"error": "Missing id"}, status=400)
        html = VIEWER_HTML.replace("__MODEL_ID__", uuid)
        self._send_bytes(html.encode("utf-8"), "text/html; charset=utf-8")


VIEWER_HTML = """<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>掃描模型</title>
<style>
  html, body { margin: 0; height: 100%; background: #1a1a1f; overflow: hidden; }
  #status {
    position: fixed; top: 12px; left: 12px; z-index: 10;
    font: 14px/1.4 system-ui, sans-serif; color: #ddd;
    background: rgba(0,0,0,.45); padding: 6px 10px; border-radius: 6px;
  }
  canvas { display: block; }
</style>
<script type="importmap">
{
  "imports": {
    "three": "https://unpkg.com/three@0.161.0/build/three.module.js",
    "three/addons/": "https://unpkg.com/three@0.161.0/examples/jsm/"
  }
}
</script>
</head>
<body>
<div id="status">載入模型中…</div>
<script type="module">
import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

const statusEl = document.getElementById('status');
const scene = new THREE.Scene();
scene.background = new THREE.Color(0x1a1a1f);

const camera = new THREE.PerspectiveCamera(50, innerWidth / innerHeight, 0.01, 1000);
camera.position.set(0, 0.6, 2.2);

const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
renderer.setSize(innerWidth, innerHeight);
document.body.appendChild(renderer.domElement);

const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true;
controls.autoRotate = true;
controls.autoRotateSpeed = 1.2;

scene.add(new THREE.AmbientLight(0xffffff, 0.6));
const key = new THREE.DirectionalLight(0xffffff, 1.1);
key.position.set(3, 5, 2);
scene.add(key);
const fill = new THREE.DirectionalLight(0xffffff, 0.5);
fill.position.set(-3, 1, -2);
scene.add(fill);

new GLTFLoader().load('/api/result?uuid=__MODEL_ID__', (gltf) => {
  const model = gltf.scene;
  const box = new THREE.Box3().setFromObject(model);
  const size = box.getSize(new THREE.Vector3()).length();
  const center = box.getCenter(new THREE.Vector3());
  model.position.sub(center);
  const scale = 1.6 / (size || 1);
  model.scale.setScalar(scale);
  scene.add(model);
  controls.target.set(0, 0, 0);
  statusEl.style.display = 'none';
}, undefined, (err) => {
  statusEl.textContent = '載入模型失敗。';
  console.error(err);
});

addEventListener('resize', () => {
  camera.aspect = innerWidth / innerHeight;
  camera.updateProjectionMatrix();
  renderer.setSize(innerWidth, innerHeight);
});

(function animate() {
  requestAnimationFrame(animate);
  controls.update();
  renderer.render(scene, camera);
})();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# TLS cert generation
# --------------------------------------------------------------------------- #
def lan_ip():
    """Best-effort LAN IP. The UDP socket sends nothing; it just lets the OS
    pick the outbound interface so getsockname() reveals the local address."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        sock.close()


def ensure_cert(ip):
    """Make sure cert.pem/key.pem exist. Returns True on success."""
    if os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE):
        return True
    os.makedirs(CERT_DIR, exist_ok=True)

    if _cert_with_cryptography(ip):
        return True
    if _cert_with_openssl(ip):
        return True

    print(
        "\n[bridge] Could not generate a TLS certificate.\n"
        "         Install the 'cryptography' package (pip install cryptography)\n"
        "         or make sure 'openssl' is on PATH, then restart.\n"
        "         Falling back to HTTP on localhost only (phone camera will\n"
        "         NOT work over the LAN without HTTPS).\n"
    )
    return False


def _cert_with_cryptography(ip):
    try:
        import datetime
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
    except ImportError:
        return False

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "scanner.local")])
    alt_names = [
        x509.DNSName("scanner.local"),
        x509.DNSName("localhost"),
        x509.IPAddress(__import__("ipaddress").ip_address("127.0.0.1")),
    ]
    try:
        alt_names.append(
            x509.IPAddress(__import__("ipaddress").ip_address(ip))
        )
    except ValueError:
        pass

    now = datetime.datetime.utcnow()
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
        .sign(key, hashes.SHA256())
    )

    with open(KEY_FILE, "wb") as fh:
        fh.write(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
    with open(CERT_FILE, "wb") as fh:
        fh.write(cert.public_bytes(serialization.Encoding.PEM))
    print("[bridge] Generated self-signed cert via cryptography.")
    return True


def _cert_with_openssl(ip):
    import shutil
    import subprocess

    if not shutil.which("openssl"):
        return False
    ext = (
        f"subjectAltName=DNS:scanner.local,DNS:localhost,"
        f"IP:127.0.0.1,IP:{ip}"
    )
    cmd = [
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", KEY_FILE, "-out", CERT_FILE, "-days", "825",
        "-subj", "/CN=scanner.local", "-addext", ext,
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
        print("[bridge] Generated self-signed cert via openssl.")
        return True
    except (subprocess.CalledProcessError, OSError):
        return False


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def main():
    os.makedirs(CACHE_DIR, exist_ok=True)
    ip = lan_ip()
    use_https = ensure_cert(ip)

    bind_host = "0.0.0.0" if use_https else "127.0.0.1"
    httpd = ThreadingHTTPServer((bind_host, PORT), Handler)

    scheme = "http"
    if use_https:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=CERT_FILE, keyfile=KEY_FILE)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        scheme = "https"

    desktop = f"{scheme}://localhost:{PORT}"
    phone = f"{scheme}://{ip}:{PORT}"
    print("\n" + "=" * 58)
    print("  掃描橋接伺服器執行中")
    print("-" * 58)
    print(f"  電腦 : {desktop}")
    if use_https:
        print(f"  手機 : {phone}")
        print("  手機需先接受一次自簽憑證警告。")
    else:
        print("  HTTP 備援模式 — 手機相機在區域網路下將無法使用。")
    if DEMO_MODE:
        print("  模式 : 示範（不呼叫雲端，使用內建範例模型）")
    elif ENGINE == "hf":
        print(f"  模式 : Hugging Face 免費生成（{'多視角' if HF_MULTIVIEW else '單張'}）")
        print(f"  Space: {HF_SPACE}  endpoint: {HF_API}")
        print(f"  Token: {'已設定' if HF_TOKEN else '未設定（匿名，較容易排隊/失敗）'}")
    else:
        print(f"  模式 : Rodin  金鑰: {RODIN_API_KEY}")
    print(f"  Blender 轉接: {BLENDER_HOST}:{BLENDER_PORT}")
    print("=" * 58 + "\n")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[bridge] 正在關閉。")
        httpd.shutdown()


if __name__ == "__main__":
    main()
