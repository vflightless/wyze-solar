"""Shared Agora pieces for the Solar Cam Pan: logging, connection observer, and the
JSON control protocol spoken over the Agora data stream (see PROTOCOL.md).

Importing this module loads the Agora server SDK (agora-python-server-sdk). Note the
SDK's __init__ disables TLS certificate checks process-wide; wyze_cloud.py uses its own
verified SSL context for that reason.
"""
import ctypes
import json
import random
import threading
import time

T0 = time.monotonic()


def log(msg):
    print(f"+{int((time.monotonic() - T0) * 1000):>6}ms {msg}", flush=True)


from agora.rtc.local_user_observer import IRTCLocalUserObserver  # noqa: E402
from agora.rtc.rtc_connection_observer import IRTCConnectionObserver  # noqa: E402

CODECS = {1: "VP8", 2: "H264", 3: "H265", 5: "VP9", 12: "AV1"}


def buffer_bytes(buf, length):
    """SDK callbacks hand us either a bytes-like object or a raw pointer."""
    if isinstance(buf, (bytes, bytearray, memoryview)):
        return bytes(buf[:length])
    return ctypes.string_at(buf, length)


class ConnObserver(IRTCConnectionObserver):
    """Logs connection events and signals when we're connected / the camera has joined."""

    def __init__(self, cam_uid):
        self.cam_uid = str(cam_uid)
        self.connected = threading.Event()
        self.cam_joined = threading.Event()

    def on_connected(self, conn, info, reason):
        log(f"connected (reason {reason})")
        self.connected.set()

    def on_disconnected(self, conn, info, reason):
        log(f"disconnected (reason {reason})")

    def on_connection_failure(self, conn, info, reason):
        log(f"CONNECTION FAILURE reason={reason}")

    def on_user_joined(self, conn, user_id):
        log(f"remote user joined uid={user_id}")
        if str(user_id) == self.cam_uid:
            self.cam_joined.set()

    def on_user_left(self, conn, user_id, reason):
        log(f"remote user left uid={user_id} reason={reason}")

    def on_encryption_error(self, conn, error_type):
        log(f"ENCRYPTION ERROR type={error_type} (key/salt/mode mismatch?)")

    def on_error(self, conn, code, msg):
        log(f"error {code}: {msg}")

    def on_token_privilege_will_expire(self, conn, token):
        log("token will expire soon")


class CamControl(IRTCLocalUserObserver):
    """JSON control protocol over the Agora data stream.

    Requests carry a random `tid`; the camera (uid 1) broadcasts `<cmd>_ack` with the
    same tid and `result: 1`. The SDK's data stream is unreliable/unordered, so
    request() resends with a fresh tid until it sees the ack.
    """

    def __init__(self):
        self.conn = None
        self.acks = {}
        self.cv = threading.Condition()

    def on_stream_message(self, local_user, user_id, stream_id, data, length):
        text = buffer_bytes(data, length).decode("utf-8", "replace")
        log(f"DATA uid={user_id}: {text}")
        try:
            msg = json.loads(text)
        except ValueError:
            return
        if str(msg.get("cmd", "")).endswith("_ack"):
            with self.cv:
                self.acks[msg.get("tid")] = msg
                self.cv.notify_all()

    def request(self, msg, retries=4, timeout=1.5):
        """Send with a fresh tid; resend until the camera acks. Returns the ack or None."""
        for attempt in range(1, retries + 1):
            tid = random.randint(10000, 99999)
            body = json.dumps({**msg, "tid": tid, "ts": int(time.time() * 1000)}, separators=(",", ":"))
            rc = self.conn.send_stream_message(body)
            log(f"SENT (try {attempt}, rc={rc}): {body}")
            with self.cv:
                if self.cv.wait_for(lambda: tid in self.acks, timeout):
                    return self.acks.pop(tid)
        return None

    def set_property(self, props):
        return self.request({"cmd": "set_property", "props": props})
