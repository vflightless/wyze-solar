#!/usr/bin/env python3
"""Always-on snapshot + status service. NEVER wakes the camera.

  GET /snapshot.jpg   newest of: Wyze cloud thumbnail, or the last frame saved by the
                      bridge when a live session ended. Headers say which and how old.
  GET /status         JSON: snapshot sources/ages, wake budget, recent live sessions.

The Wyze device list is fetched at most every SNAPSHOT_CLOUD_TTL seconds (default 300),
so HomeKit refreshing tiles every ~10 s costs nothing on the camera and little on the
cloud. The thumbnail itself is only re-downloaded when Wyze's thumbnails_ts changes.
"""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from wyze_cloud import WyzeCloud
from wake_budget import WakeBudget

PORT = int(os.environ.get("SNAPSHOT_PORT", "8767"))
TTL = float(os.environ.get("SNAPSHOT_CLOUD_TTL", "300"))
SNAP_DIR = os.environ.get("SNAP_DIR", "/tmp/snap")
LAST_JPG = os.path.join(SNAP_DIR, "last.jpg")
SESSION_FILE = os.environ.get("WYZE_SESSION_FILE", "/data/wyze-session")


def log(msg):
    print(f"[snapshot] {msg}", flush=True)


class Snapshots:
    def __init__(self):
        self.lock = threading.Lock()
        self.cloud = None
        self.checked = 0.0
        self.thumb_ts = 0          # ms, from Wyze
        self.thumb = None          # bytes
        self.last_error = None
        self.cloud_calls = 0

    def _cloud(self):
        if self.cloud is None:
            self.cloud = WyzeCloud(SESSION_FILE, log=log)
        return self.cloud

    def refresh_cloud(self, force=False):
        with self.lock:
            if not force and time.time() - self.checked < TTL:
                return
            self.checked = time.time()
            try:
                cam = self._cloud().get_camera()
                self.cloud_calls += 1
                t = (cam.get("device_params") or {}).get("camera_thumbnails") or {}
                ts, url = int(t.get("thumbnails_ts") or 0), t.get("thumbnails_url")
                if url and ts != self.thumb_ts:
                    self.thumb = self._cloud().download(url)
                    self.thumb_ts = ts
                    log(f"new cloud thumbnail ({len(self.thumb)} bytes, taken {self._age(ts / 1000)} ago)")
                self.last_error = None
            except Exception as e:  # keep serving what we have
                self.last_error = str(e)
                log(f"cloud refresh failed: {e}")

    @staticmethod
    def _age(t):
        s = int(time.time() - t)
        return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"

    def best(self):
        self.refresh_cloud()
        last_t = os.path.getmtime(LAST_JPG) if os.path.exists(LAST_JPG) else 0
        cloud_t = self.thumb_ts / 1000 if self.thumb else 0
        if last_t > cloud_t:
            with open(LAST_JPG, "rb") as f:
                return f.read(), "last-session", last_t
        if self.thumb:
            return self.thumb, "wyze-cloud", cloud_t
        return None, None, 0

    def status(self):
        last_t = os.path.getmtime(LAST_JPG) if os.path.exists(LAST_JPG) else None
        return {
            "cloud_thumbnail_taken": self.thumb_ts / 1000 if self.thumb else None,
            "cloud_thumbnail_age": self._age(self.thumb_ts / 1000) if self.thumb else None,
            "cloud_checked_ago_s": int(time.time() - self.checked) if self.checked else None,
            "cloud_ttl_s": TTL, "cloud_calls_since_start": self.cloud_calls,
            "cloud_last_error": self.last_error,
            "last_session_frame_age": self._age(last_t) if last_t else None,
            **WakeBudget().status(),
        }


SNAPS = Snapshots()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/snapshot.jpg", "/snapshot"):
            img, src, t = SNAPS.best()
            if not img:
                self.send_response(503); self.end_headers(); return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Snapshot-Source", src)
            self.send_header("X-Snapshot-Age", str(int(time.time() - t)))
            self.end_headers()
            self.wfile.write(img)
        elif path == "/status":
            body = json.dumps(SNAPS.status(), indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        if self.path == "/refresh":   # force a cloud check now (still no camera wake)
            SNAPS.refresh_cloud(force=True)
            self.send_response(204)
        else:
            self.send_response(404)
        self.end_headers()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    os.makedirs(SNAP_DIR, exist_ok=True)
    log(f"serving http://127.0.0.1:{PORT}/snapshot.jpg  (cloud TTL {TTL:.0f}s)")
    SNAPS.refresh_cloud(force=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
