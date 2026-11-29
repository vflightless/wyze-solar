"""Wyze cloud calls for the Agora ("lake") flow - Python port of wyze-curl.sh.

Reads credentials from env (WYZE_CAM_MAC, WYZE_CAM_MODEL, optional WYZE_RESOLUTION)
and tokens from the wyze-session file written by `wyze-curl.sh login`. Refreshes the
access token automatically and writes it back to that file (in place, so a
single-file bind mount keeps working).
"""
import gzip
import hashlib
import hmac
import json
import os
import random
import ssl
import time
import urllib.error
import urllib.request

from wyze_crypto import user_id, xxtea_decrypt_b64

WEB_APP_ID = "strv_e7f78e9e7738dc50"
WEB_APP_INFO = "wyze_web_2.3.1"
WEB_SIGNING_SECRET = "gbJojEBViLklgwyyDikx5ztSvKBXI5oU"
APP = {
    "app_name": "com.hualai.WyzeCam", "app_ver": "com.hualai.WyzeCam___2.50.0",
    "app_version": "2.50.0", "phone_system_type": 1,
    "sc": "9f275790cab94a72bd206c8876429f3c", "sv": "9d74946e652647e9b6c9d59326aef104",
}
V4 = "https://app.wyzecam.com/app/v4"
ACCESS_TOKEN_ERRORS = {"2001", "2002"}  # expired / invalid access token

# agora.rtc's __init__ disables certificate checks process-wide; always verify ours.
_TLS = ssl.create_default_context()


class WyzeError(RuntimeError):
    pass


def _ms():
    return int(time.time() * 1000)


class WyzeCloud:
    def __init__(self, session_file, log=print):
        self.session_file = session_file
        self.log = log
        self.mac = os.environ["WYZE_CAM_MAC"]
        self.model = os.environ.get("WYZE_CAM_MODEL", "ME_WCO3")
        self.resolution = int(os.environ.get("WYZE_RESOLUTION", "2"))
        self._load()

    # ---- session file (same KEY=value format as wyze-curl.sh) ---------------
    def _load(self):
        s = {}
        if not os.path.exists(self.session_file):
            open(self.session_file, "a").close()
        with open(self.session_file) as f:
            for line in f:
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    s[k] = v
        self.phone_id = s.get("PHONE_ID", "")
        self.access_token = s.get("ACCESS_TOKEN", "")
        self.refresh_token = s.get("REFRESH_TOKEN", "")
        if not self.access_token:
            self.login()

    def _save(self):
        with open(self.session_file, "w") as f:  # in place: keeps bind mount + perms
            f.write(f"PHONE_ID={self.phone_id}\nACCESS_TOKEN={self.access_token}\n"
                    f"REFRESH_TOKEN={self.refresh_token}\n")

    # ---- HTTP ---------------------------------------------------------------
    def _post(self, url, body, headers):
        req = urllib.request.Request(url, data=body.encode(), method="POST", headers={
            "Content-Type": "application/json", "Accept-Encoding": "gzip",
            "User-Agent": "curl/8.14.1", **headers})
        try:
            with urllib.request.urlopen(req, timeout=15, context=_TLS) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
        except urllib.error.HTTPError as e:
            raise WyzeError(f"HTTP {e.code} from {url}: {e.read()[:300]!r}") from None
        return json.loads(raw)

    def _web_post(self, path, payload):
        body = json.dumps(payload)
        secret = hashlib.md5((self.access_token + WEB_SIGNING_SECRET).encode()).hexdigest()
        sig = hmac.new(secret.encode(), body.encode(), hashlib.md5).hexdigest()
        return self._post(V4 + path, body, {
            "appId": WEB_APP_ID, "appInfo": WEB_APP_INFO,
            "access_token": self.access_token, "Authorization": self.access_token,
            "signature2": sig, "requestid": "%.6f" % (time.time() % 100000)})

    def login(self):
        """Full login with the .env credentials (same call as `wyze-curl.sh login`)."""
        self.log("wyze: logging in")
        pw = os.environ["WYZE_PASSWORD"]
        if pw.startswith("md5:"):
            pw = pw[4:]
        else:
            for _ in range(3):
                pw = hashlib.md5(pw.encode()).hexdigest()
        resp = self._post("https://auth-prod.api.wyze.com/api/user/login",
                          json.dumps({"email": os.environ["WYZE_EMAIL"], "password": pw}),
                          {"Apikey": os.environ["WYZE_API_KEY"], "Keyid": os.environ["WYZE_KEY_ID"],
                           "User-Agent": "go2rtc"})
        if not resp.get("access_token"):
            raise WyzeError(f"login failed: {str(resp)[:300]}")
        self.access_token, self.refresh_token = resp["access_token"], resp.get("refresh_token", "")
        if not self.phone_id:
            self.phone_id = os.urandom(8).hex()
        self._save()

    def refresh(self):
        self.log("wyze: refreshing access token")
        try:
            resp = self._post("https://api.wyzecam.com/app/user/refresh_token", json.dumps({
                "refresh_token": self.refresh_token, "phone_id": self.phone_id, **APP, "ts": _ms()}), {})
        except WyzeError as e:
            self.log(f"wyze: refresh request failed ({e}); falling back to login")
            return self.login()
        data = resp.get("data") or {}
        if not data.get("access_token"):
            self.log(f"wyze: refresh rejected (code={resp.get('code')}); falling back to login")
            return self.login()
        self.access_token = data["access_token"]
        self.refresh_token = data.get("refresh_token") or self.refresh_token
        self._save()

    def _call(self, path, make_payload):
        for attempt in (1, 2):
            resp = self._web_post(path, make_payload())
            code = str(resp.get("code"))
            if code == "1":
                return resp
            if code in ACCESS_TOKEN_ERRORS and attempt == 1:
                self.refresh()
                continue
            raise WyzeError(f"{path}: code={code} msg={resp.get('msg')}")

    # ---- device list (cloud only - never touches the camera) -----------------
    def get_camera(self):
        """This camera's entry from get_object_list (thumbnail URL/ts, conn_state, ...)."""
        for attempt in (1, 2):
            resp = self._post("https://api.wyzecam.com/app/v2/home_page/get_object_list", json.dumps({
                "access_token": self.access_token, "phone_id": self.phone_id, **APP, "ts": _ms()}), {})
            code = str(resp.get("code"))
            if code == "1":
                for d in (resp.get("data") or {}).get("device_list", []):
                    if d.get("mac") == self.mac:
                        return d
                raise WyzeError(f"camera {self.mac} not in device list")
            if code in ACCESS_TOKEN_ERRORS and attempt == 1:
                self.refresh()
                continue
            raise WyzeError(f"get_object_list: code={code} msg={resp.get('msg')}")

    def download(self, url):
        # prod-sight-safe-auth.wyze.com (thumbnails, event images) rejects the bare signed URL
        # and `Authorization`; the Android app sends the bare token as `Wyze-Authorization`.
        for attempt in (1, 2):
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8.14.1",
                                                       "Wyze-Authorization": self.access_token})
            try:
                with urllib.request.urlopen(req, timeout=15, context=_TLS) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 1:
                    self.refresh()
                    continue
                raise WyzeError(f"thumbnail download HTTP {e.code}") from None

    # ---- lake flow ----------------------------------------------------------
    def lake(self):
        """get-streams -> wakeup -> create-connection. Returns decrypted Agora params."""
        uid = random.randint(10000, 999999)
        streams = self._call("/camera/get-streams", lambda: {
            "device_list": [{"device_id": self.mac, "device_model": self.model,
                             "provider": "lake", "parameters": {"use_trickle": True}}],
            "nonce": str(_ms())})
        d = (streams.get("data") or [{}])[0]
        if d.get("property", {}).get("iot-device::iot-state") != 1:
            raise WyzeError(f"camera offline: {d.get('property')}")
        self._call("/device/wakeup", lambda: {
            "nonce": _ms(), "device_id": self.mac, "device_model": self.model,
            "params": {"mode": 3, "user_id": user_id(self.access_token), "rtc_client_uid": uid}})
        conn = self._call("/wcsa/create-connection", lambda: {
            "nonce": _ms(), "device_id": self.mac, "device_model": self.model, "mode": 3,
            "uid": uid, "expire_time": 3600, "resolution": self.resolution})
        p = dict(d.get("params") or {})
        p.update(conn["data"])
        for f in ("encryption_key", "encryption_salt"):
            if p.get(f):
                p[f] = xxtea_decrypt_b64(p[f], self.access_token)
                if p[f] is None:
                    raise WyzeError(f"{f} failed to decrypt")
        return p
