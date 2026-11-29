#!/usr/bin/env python3
"""Debug tool: wake the camera, join its Agora channel, and write the raw (still
encoded) video to a file. Prints timing (wake -> join -> first frame), data-stream
messages, and per-second frame stats. Runs inside the bridge image:

  docker run --rm --env-file .env -v "$PWD/wyze-session:/data/wyze-session" \
    -v "$PWD/out:/out" --entrypoint python wyze-solar -u /app/capture.py \
    --seconds 20 --out /out/solar.h265
"""
import argparse
import base64
import os
import sys
import threading
import time

from agora_session import CODECS, CamControl, ConnObserver, buffer_bytes, log
from wyze_cloud import WyzeCloud

from agora.rtc.agora_base import (
    AgoraServiceConfig, ChannelProfileType, ClientRoleType, EncryptionConfig,
    RTCConnConfig, RtcConnectionPublishConfig, VideoStreamType, VideoSubscriptionOptions,
)
from agora.rtc.agora_service import AgoraService
from agora.rtc.video_encoded_frame_observer import IVideoEncodedFrameObserver


class FrameWriter(IVideoEncodedFrameObserver):
    def __init__(self, path):
        self.f = open(path, "wb")
        self.lock = threading.Lock()
        self.frames = self.keyframes = self.bytes = self.window = 0
        self.first = self.info = None

    def on_encoded_video_frame(self, uid, image_buffer, length, info):
        data = buffer_bytes(image_buffer, length)
        with self.lock:
            if self.first is None:
                self.first = time.monotonic()
                log(f"FIRST ENCODED FRAME uid={uid} codec={CODECS.get(int(info.codec_type), info.codec_type)} "
                    f"{info.width}x{info.height} type={info.frame_type} start={data[:4].hex()}")
            self.f.write(data)
            self.frames += 1
            self.window += 1
            self.bytes += length
            if int(info.frame_type) == 3:  # VIDEO_FRAME_TYPE_KEY_FRAME
                self.keyframes += 1
            self.info = info
        return 1

    def tick(self):
        with self.lock:
            i, n, self.window = self.info, self.window, 0
        if i is not None:
            log(f"  {n:>3} fps  {i.width}x{i.height}  total {self.frames} frames / "
                f"{self.keyframes} key / {self.bytes // 1024} KiB")

    def close(self):
        self.f.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--seconds", type=int, default=20)
    ap.add_argument("--out", default="/out/solar.h265")
    ap.add_argument("--session", default="/data/wyze-session")
    ap.add_argument("--resolution", choices=["2k", "360p", "auto", "none"], default="2k",
                    help="camera::resolution to request after the camera joins (default 2k)")
    args = ap.parse_args()

    log("wyze: get-streams -> wakeup -> create-connection")
    p = WyzeCloud(args.session, log=log).lake()
    cam_uid = str(p.get("device_uid", 1))
    log(f"wyze: ok channel={p['channel']} uid={p['uid']} cam_uid={cam_uid} enc={p.get('encryption_mode')}")

    os.makedirs("/tmp/agora-log", exist_ok=True)
    profile = ChannelProfileType.CHANNEL_PROFILE_COMMUNICATION
    svc = AgoraService()
    svc.initialize(AgoraServiceConfig(appid=p["app_id"], enable_video=1, enable_audio_processor=0,
                                      channel_profile=profile, log_path="/tmp/agora-log/agorasdk.log"))
    conn = svc.create_rtc_connection(
        RTCConnConfig(auto_subscribe_audio=0, auto_subscribe_video=0,
                      client_role_type=ClientRoleType.CLIENT_ROLE_BROADCASTER, channel_profile=profile),
        RtcConnectionPublishConfig(is_publish_audio=False, is_publish_video=False))
    obs = ConnObserver(cam_uid)
    conn.register_observer(obs)
    conn.enable_encryption(1, EncryptionConfig(
        encryption_mode=int(p["encryption_mode"]), encryption_key=p["encryption_key"],
        encryption_kdf_salt=bytearray(base64.b64decode(p["encryption_salt"]))))

    writer = FrameWriter(args.out)
    conn.register_video_encoded_frame_observer(writer)
    ctl = CamControl()
    ctl.conn = conn
    conn.register_local_user_observer(ctl)

    conn.connect(p["rtc_token"], p["channel"], str(p["uid"]))
    if not obs.connected.wait(15):
        log("timed out waiting to connect"); sys.exit(2)
    if not obs.cam_joined.wait(20):
        log("camera never joined the channel"); sys.exit(3)
    conn.get_local_user().subscribe_video(
        cam_uid, VideoSubscriptionOptions(type=VideoStreamType.VIDEO_STREAM_HIGH, encodedFrameOnly=True))
    if args.resolution != "none":
        ack = ctl.set_property({"camera::resolution": args.resolution})
        log(f"resolution {args.resolution}: " + (f"ack result={ack.get('result')}" if ack else "NO ACK"))

    end = time.monotonic() + args.seconds
    while time.monotonic() < end:
        time.sleep(1)
        writer.tick()

    log("leaving")
    conn.disconnect()
    writer.close()
    conn.release()
    svc.release()
    log(f"done: {writer.frames} frames ({writer.keyframes} key), {writer.bytes // 1024} KiB -> {args.out}")
    sys.exit(0 if writer.frames else 4)


if __name__ == "__main__":
    main()
