#!/usr/bin/env python3
"""Local test server for the Agora browser check.

  GET /               -> agora-test.html
  GET /agora.json     -> runs `tools/wyze-curl.sh lake` (wakes the camera!) and returns
                         the fresh Agora params

Binds to 127.0.0.1 only: agora.json holds a live rtc_token and the decrypted
stream key. From another machine, use VS Code port forwarding or
`ssh -L 8765:127.0.0.1:8765 <this host>`, then open http://localhost:8765/.
"""
import http.server
import json
import os
import pathlib
import urllib.parse
import subprocess
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]          # repo root (agora.json is written there)
PORT = 8765


class Handler(http.server.BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, (HERE / "agora-test.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path.startswith("/agora.json"):
            t0 = time.time()
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            env = dict(os.environ)
            res = q.get("res", [""])[0]
            if res.isdigit():
                env["WYZE_RESOLUTION"] = res
            r = subprocess.run([str(ROOT / "tools" / "wyze-curl.sh"), "lake"], cwd=ROOT, env=env,
                               capture_output=True, text=True, timeout=60)
            print(r.stdout, r.stderr, sep="\n", flush=True)
            if r.returncode != 0:
                self._send(502, json.dumps({"error": r.stderr[-1500:]}).encode(), "application/json")
                return
            params = json.loads((ROOT / "agora.json").read_text())
            params["_lake_ms"] = int((time.time() - t0) * 1000)
            self._send(200, json.dumps(params).encode(), "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, fmt, *args):
        print("[http] " + fmt % args, flush=True)


if __name__ == "__main__":
    print(f"Serving on http://127.0.0.1:{PORT}/  (Ctrl+C to stop)")
    http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
