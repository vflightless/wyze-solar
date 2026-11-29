#!/usr/bin/env python3
"""On-demand Agora -> RTSP bridge for the Wyze Solar Cam Pan (ME_WCO3).

Started by MediaMTX `runOnDemand` when the first RTSP reader arrives; stopped with
SIGINT when the last reader leaves. Per session:

  1. Wyze cloud: get-streams -> wakeup -> create-connection (wakes the camera)
  2. Join the Agora channel (aes-128-gcm2), subscribe to the camera's encoded H.265
  3. Ask for camera::resolution (default 2k) over the data stream, wait for the ack
  4. Start at the first keyframe at the wanted size; pipe H.265 into ffmpeg, which
     transcodes to H.264 (VAAPI) and publishes to rtsp://127.0.0.1:$RTSP_PORT/$MTX_PATH
  5. While running, a control API on 127.0.0.1:8766 does PTZ / scan / resolution

Exits (so MediaMTX restarts it if readers remain) on: camera leaving, no frames for
--stall seconds, ffmpeg dying, or --max-session (Agora token lasts 1 h).
"""
import argparse
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agora_session import CODECS, CamControl, ConnObserver, buffer_bytes, log  # also loads the Agora SDK
from wake_budget import WakeBudget
from wyze_cloud import WyzeCloud

SNAP_DIR = os.environ.get("SNAP_DIR", "/tmp/snap")


def save_snapshot(key_au, max_width):
    """Decode one H.265 keyframe (CPU, single frame) to SNAP_DIR/last.jpg atomically."""
    if not key_au:
        return False
    os.makedirs(SNAP_DIR, exist_ok=True)
    src, tmp, dst = (os.path.join(SNAP_DIR, n) for n in ("last.h265", "last.tmp.jpg", "last.jpg"))
    with open(src, "wb") as f:
        f.write(key_au)
    r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "hevc", "-i", src,
                        "-frames:v", "1", "-vf", f"scale=w='min({max_width},iw)':h=-2",
                        "-q:v", "3", "-y", tmp], capture_output=True, timeout=20)
    if r.returncode == 0:
        os.replace(tmp, dst)
        return True
    log(f"snapshot decode failed: {r.stderr[-200:]!r}")
    return False

from agora.rtc.agora_base import (
    AgoraServiceConfig, ChannelProfileType, ClientRoleType, EncryptionConfig,
    RTCConnConfig, RtcConnectionPublishConfig, VideoStreamType, VideoSubscriptionOptions,
)
from agora.rtc.agora_service import AgoraService
from agora.rtc.video_encoded_frame_observer import IVideoEncodedFrameObserver

RES_WIDTH = {"2k": 2304, "360p": 640}
STOP = threading.Event()


def hevc_has_keyframe(data):
    """True if the Annex-B H.265 access unit contains VPS/SPS/PPS or an IRAP slice."""
    i, n = 0, len(data)
    while True:
        i = data.find(b"\x00\x00\x01", i)
        if i < 0 or i + 3 >= n:
            return False
        nal_type = (data[i + 3] >> 1) & 0x3F
        if nal_type in (16, 17, 18, 19, 20, 21, 32, 33, 34):
            return True
        i += 3


def ffmpeg_cmd(args, url):
    common_in = ["-use_wallclock_as_timestamps", "1", "-f", "hevc", "-i", "pipe:0"]
    out = ["-an", "-f", "rtsp", "-rtsp_transport", "tcp", url]
    scale = f"scale=w='min({args.max_width},iw)':h=-2"
    if args.hw == "copy":
        return ["ffmpeg", "-hide_banner", "-loglevel", "warning", *common_in, "-c:v", "copy", *out]
    if args.hw == "sw":
        return ["ffmpeg", "-hide_banner", "-loglevel", "warning", *common_in,
                "-vf", scale, "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
                "-crf", str(args.qp), "-g", str(args.gop), "-bf", "0", "-pix_fmt", "yuv420p", *out]
    # vaapi: HW HEVC decode -> CPU scale -> HW H.264 low-power encode (CQP only without HuC)
    return ["ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-init_hw_device", f"vaapi=va:{args.vaapi_device}", "-filter_hw_device", "va",
            "-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi",
            *common_in,
            "-vf", f"hwdownload,format=nv12,{scale},format=nv12,hwupload",
            "-c:v", "h264_vaapi", "-low_power", "1", "-rc_mode", "CQP", "-qp", str(args.qp),
            "-g", str(args.gop), "-bf", "0", *out]


class FrameSink(IVideoEncodedFrameObserver):
    """Gates on the first good keyframe, then feeds ffmpeg from a queue (never blocks the SDK thread)."""

    def __init__(self, args, url):
        self.args, self.url = args, url
        self.want_w = RES_WIDTH.get(args.resolution)
        self.gate_deadline = time.monotonic() + args.gate_timeout
        self.q = queue.Queue(maxsize=300)
        self.proc = None
        self.started = threading.Event()
        self.last_frame = time.monotonic()
        self.frames = self.dropped = 0
        self.w = self.h = 0
        self.window = 0
        self.last_key = None   # most recent keyframe access unit (for the end-of-session snapshot)

    def on_encoded_video_frame(self, uid, image_buffer, length, info):
        data = buffer_bytes(image_buffer, length)
        self.last_frame = time.monotonic()
        self.w, self.h = info.width, info.height
        self.window += 1
        key = int(info.frame_type) == 3 or hevc_has_keyframe(data)
        if key:
            self.last_key = data
        if not self.started.is_set():
            sized = self.want_w is None or info.width >= self.want_w
            if not key or not (sized or time.monotonic() > self.gate_deadline):
                return 1
            codec = CODECS.get(int(info.codec_type), info.codec_type)
            log(f"starting output at keyframe {info.width}x{info.height} {codec}"
                + ("" if sized else " (gave up waiting for requested size)"))
            self.start_ffmpeg()
        try:
            self.q.put_nowait(data)
            self.frames += 1
        except queue.Full:
            self.dropped += 1
        return 1

    def start_ffmpeg(self):
        cmd = ffmpeg_cmd(self.args, self.url)
        log("ffmpeg: " + " ".join(cmd))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        threading.Thread(target=self._writer, daemon=True).start()
        self.started.set()

    def _writer(self):
        try:
            while not STOP.is_set():
                try:
                    data = self.q.get(timeout=1)
                except queue.Empty:
                    continue
                self.proc.stdin.write(data)
        except (BrokenPipeError, ValueError):
            log("ffmpeg stdin closed")
            STOP.set()

    def tick(self):
        n, self.window = self.window, 0
        return n

    def close(self):
        if self.proc:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class Bridge:
    def __init__(self, args):
        self.args = args
        self.ctl = CamControl()
        self.sink = None
        self.resolution = args.resolution

    # ---- control API (only alive while streaming) ---------------------------
    def serve_control(self):
        bridge = self

        class H(BaseHTTPRequestHandler):
            def _reply(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/status":
                    s = bridge.sink
                    return self._reply(200, {"resolution": bridge.resolution, "width": s.w, "height": s.h,
                                             "frames": s.frames, "dropped": s.dropped,
                                             "streaming": s.started.is_set()})
                self._reply(404, {"error": "not found"})

            def do_POST(self):
                parts = self.path.strip("/").split("/")
                if parts[0] == "ptz" and len(parts) == 2 and parts[1] in ("left", "right", "up", "down"):
                    ack = bridge.ctl.request({"cmd": "run_action", "action": "camera-position::move-position",
                                              "params": {"direction": parts[1], "step": 1}})
                elif parts == ["scan"]:
                    ack = bridge.ctl.set_property({"camera-pnt::360scan": True})
                elif parts[0] == "resolution" and len(parts) == 2 and parts[1] in ("2k", "360p", "auto"):
                    ack = bridge.ctl.set_property({"camera::resolution": parts[1]})
                    if ack:
                        bridge.resolution = parts[1]
                else:
                    return self._reply(404, {"error": "use /ptz/{left,right,up,down}, /scan, /resolution/{2k,360p,auto}"})
                self._reply(200 if ack and ack.get("result") == 1 else 504, {"ack": ack})

            def log_message(self, fmt, *a):
                log("[control] " + fmt % a)

        try:
            srv = ThreadingHTTPServer(("127.0.0.1", self.args.control_port), H)
        except OSError as e:
            log(f"control API disabled: {e}")
            return None
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log(f"control API on http://127.0.0.1:{self.args.control_port}")
        return srv

    # ---- session ------------------------------------------------------------
    def run(self):
        a = self.args
        url = a.publish or f"rtsp://127.0.0.1:{os.environ.get('RTSP_PORT', '8554')}/{os.environ.get('MTX_PATH', 'solar')}"
        t_start = time.monotonic()

        budget = WakeBudget()
        why = budget.check()
        if why:
            log(f"REFUSING to wake camera: {why}")
            budget.record("refused", reason=why)
            time.sleep(5)   # don't let MediaMTX spin
            return 3
        budget.record("start")
        self.end_reason = "unknown"
        try:
            return self._session(a, url, t_start)
        finally:
            dur = time.monotonic() - t_start
            budget.record("end", duration=round(dur, 1), reason=self.end_reason,
                          resolution=f"{self.sink.w}x{self.sink.h}" if self.sink else None,
                          frames=self.sink.frames if self.sink else 0)
            log(f"session ended after {dur:.0f}s ({self.end_reason})")

    def _session(self, a, url, t_start):
        p = WyzeCloud(a.session, log=log).lake()
        cam_uid = str(p.get("device_uid", 1))
        log(f"wyze: ok channel={p['channel']} uid={p['uid']} cam_uid={cam_uid}")

        svc = AgoraService()
        svc.initialize(AgoraServiceConfig(
            appid=p["app_id"], enable_video=1, enable_audio_processor=0,
            channel_profile=ChannelProfileType.CHANNEL_PROFILE_COMMUNICATION,
            log_path="/tmp/agora-log/agorasdk.log"))
        conn = svc.create_rtc_connection(
            RTCConnConfig(auto_subscribe_audio=0, auto_subscribe_video=0,
                          client_role_type=ClientRoleType.CLIENT_ROLE_BROADCASTER,
                          channel_profile=ChannelProfileType.CHANNEL_PROFILE_COMMUNICATION),
            RtcConnectionPublishConfig(is_publish_audio=False, is_publish_video=False))

        obs = ConnObserver(cam_uid)
        orig_left = obs.on_user_left

        def on_left(c, user_id, reason):
            orig_left(c, user_id, reason)
            if str(user_id) == cam_uid:
                log("camera left the channel - ending session")
                self.end_reason = f"camera left (reason {reason})"
                STOP.set()
        obs.on_user_left = on_left
        conn.register_observer(obs)

        import base64
        conn.enable_encryption(1, EncryptionConfig(
            encryption_mode=int(p["encryption_mode"]), encryption_key=p["encryption_key"],
            encryption_kdf_salt=bytearray(base64.b64decode(p["encryption_salt"]))))

        self.sink = FrameSink(a, url)
        conn.register_video_encoded_frame_observer(self.sink)
        self.ctl.conn = conn
        conn.register_local_user_observer(self.ctl)

        srv = None
        code = 0
        try:
            conn.connect(p["rtc_token"], p["channel"], str(p["uid"]))
            if not obs.connected.wait(15):
                raise RuntimeError("timed out connecting to Agora")
            if not obs.cam_joined.wait(20):
                raise RuntimeError("camera never joined the channel")
            conn.get_local_user().subscribe_video(
                cam_uid, VideoSubscriptionOptions(type=VideoStreamType.VIDEO_STREAM_HIGH, encodedFrameOnly=True))
            if a.resolution != "none":
                ack = self.ctl.set_property({"camera::resolution": a.resolution})
                log(f"resolution {a.resolution}: " + (f"ack result={ack.get('result')}" if ack else "NO ACK"))
                self.sink.gate_deadline = time.monotonic() + a.gate_timeout
            srv = self.serve_control()

            last_snap = time.monotonic()
            self.end_reason = "viewer left"
            while not STOP.is_set():
                STOP.wait(5)
                n = self.sink.tick()
                log(f"  {n / 5:.1f} fps in  {self.sink.w}x{self.sink.h}  sent={self.sink.frames} dropped={self.sink.dropped}")
                if time.monotonic() - last_snap > 60:   # keep the snapshot fresh during long views
                    save_snapshot(self.sink.last_key, a.max_width)
                    last_snap = time.monotonic()
                if time.monotonic() - self.sink.last_frame > a.stall:
                    self.end_reason = f"no frames for {a.stall:.0f}s"; code = 1; break
                if self.sink.proc and self.sink.proc.poll() is not None:
                    self.end_reason = f"ffmpeg exited ({self.sink.proc.returncode})"; code = 1; break
                if time.monotonic() - t_start > a.max_session:
                    self.end_reason = f"max session {a.max_session:.0f}s reached"; break
        except Exception as e:
            log(f"ERROR: {e}"); code = 2
            self.end_reason = f"error: {e}"
        finally:
            STOP.set()
            if srv:
                srv.shutdown()
            if self.sink and save_snapshot(self.sink.last_key, a.max_width):
                log("saved last frame as snapshot")
            log("leaving channel")
            for fn in (conn.disconnect, self.sink.close, conn.release, svc.release):
                try:
                    fn()
                except Exception as e:
                    log(f"cleanup {getattr(fn, '__name__', fn)}: {e}")
        return code


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default="/data/wyze-session")
    ap.add_argument("--publish", help="RTSP URL to publish to (default: from MediaMTX env)")
    ap.add_argument("--resolution", choices=["2k", "360p", "auto", "none"], default=os.environ.get("BRIDGE_RESOLUTION", "2k"))
    ap.add_argument("--hw", choices=["vaapi", "sw", "copy"], default=os.environ.get("BRIDGE_HW", "vaapi"))
    ap.add_argument("--vaapi-device", default="/dev/dri/renderD128")
    ap.add_argument("--max-width", type=int, default=1920, help="downscale wider video (HomeKit max is 1080p)")
    ap.add_argument("--qp", type=int, default=int(os.environ.get("BRIDGE_QP", "26")))
    ap.add_argument("--gop", type=int, default=40)
    ap.add_argument("--gate-timeout", type=float, default=6.0, help="seconds to wait for a keyframe at the requested size")
    ap.add_argument("--stall", type=float, default=10.0)
    ap.add_argument("--max-session", type=float, default=float(os.environ.get("BRIDGE_MAX_SESSION", "600")),
                    help="hard cap on one live session in seconds (default 600 = 10 min)")
    ap.add_argument("--control-port", type=int, default=8766)
    args = ap.parse_args()

    os.makedirs("/tmp/agora-log", exist_ok=True)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: (log("stop signal received"), STOP.set()))
    sys.exit(Bridge(args).run())


if __name__ == "__main__":
    main()
