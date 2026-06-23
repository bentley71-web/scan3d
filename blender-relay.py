#!/usr/bin/env python3
"""Tiny local helper that lets the (possibly hosted) scanner page import a
generated GLB into THIS machine's Blender.

Run it alongside Blender (with the MCP addon's socket server on 127.0.0.1:9876).
The hosted page POSTs the GLB to http://127.0.0.1:9777/import and this relays an
import command to Blender. Browsers allow an HTTPS page to reach http://localhost
(localhost is a "potentially trustworthy" origin); Chrome's Private Network
Access also requires the CORS + Access-Control-Allow-Private-Network headers set
below, which is why this works from a GitHub Pages site.

    python3 blender-relay.py
"""

import json
import os
import socket
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("RELAY_PORT", "9777"))
BLENDER = ("127.0.0.1", 9876)


def blender_send(command):
    try:
        sock = socket.create_connection(BLENDER, timeout=5)
    except OSError as exc:
        return {"error": f"連不到 Blender (127.0.0.1:9876)，請確認 Blender 與 MCP addon 已開啟：{exc}"}
    try:
        sock.sendall(json.dumps(command).encode("utf-8"))
        sock.settimeout(60)
        buf = b""
        while True:
            chunk = sock.recv(8192)
            if not chunk:
                break
            buf += chunk
            try:
                return json.loads(buf.decode("utf-8"))
            except json.JSONDecodeError:
                continue
        return {"error": "Blender 沒有回應"}
    finally:
        sock.close()


def extract_glb(body, ctype):
    if "multipart/form-data" not in ctype or "boundary=" not in ctype:
        return body if body[:4] == b"glTF" else None
    boundary = ("--" + ctype.split("boundary=")[1]).encode("utf-8")
    for part in body.split(boundary):
        i = part.find(b"\r\n\r\n")
        if i == -1:
            continue
        data = part[i + 4:]
        if data.endswith(b"\r\n"):
            data = data[:-2]
        if data[:4] == b"glTF":
            return data
    return None


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def _json(self, obj, status=200):
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        # Simple health check so users can confirm the relay is up.
        if self.path.split("?")[0] in ("/", "/health"):
            return self._json({"ok": True, "relay": "blender", "blender_port": 9876})
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path.split("?")[0] != "/import":
            return self._json({"error": "not found"}, 404)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        glb = extract_glb(body, self.headers.get("Content-Type", ""))
        if not glb:
            return self._json({"error": "沒有收到 GLB 檔"}, 400)
        path = os.path.join(tempfile.gettempdir(), "scanner_import.glb")
        with open(path, "wb") as fh:
            fh.write(glb)
        code = "import bpy\nbpy.ops.import_scene.gltf(filepath=r'%s')\n" % path.replace("\\", "/")
        result = blender_send({"type": "execute_code", "params": {"code": code}})
        self._json(result, 200 if "error" not in result else 502)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print(f"Blender relay 執行中 → http://127.0.0.1:{PORT}  (轉接到 Blender 127.0.0.1:9876)")
    print("讓掃描網頁的「匯入 Blender」可以把模型送進這台電腦的 Blender。")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
