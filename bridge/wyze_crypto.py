#!/usr/bin/env python3
"""Wyze crypto helpers (XXTEA decrypt of the Agora key/salt, JWT user_id). Stdlib only.
Used by the bridge (wyze_cloud.py) and as a CLI by tools/wyze-curl.sh.

Subcommands (the access token is read from the WYZE_ACCESS_TOKEN env var,
never from argv, so it doesn't show up in `ps`):

  userid                          print the user_id claim from the JWT
  merge STREAMS.json CONN.json    check responses, decrypt key/salt, print
                                  merged Agora params as JSON

XXTEA port of wyzeapy PR #336 (src/wyzeapy/crypto.py), which mirrors the
Wyze web app's decryptFromBase64ToStr(value, access_token).
"""
import base64
import json
import os
import sys

_DELTA = 0x9E3779B9


def _to_u32(data):
    n = (len(data) + 3) >> 2
    out = [0] * n
    for i, b in enumerate(data):
        out[i >> 2] |= b << ((i & 3) << 3)
    return out


def _to_bytes(v):
    n = (len(v) << 2) - 4
    m = v[-1]
    if m < n - 3 or m > n:
        return None
    return bytes((v[i >> 2] >> ((i & 3) << 3)) & 0xFF for i in range(m))


def _mx(s, y, z, p, e, k):
    return ((((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4)))
            ^ ((s ^ y) + (k[(p & 3) ^ e] ^ z))) & 0xFFFFFFFF


def xxtea_decrypt(data, key):
    if not data:
        return data
    if len(key) < 16:
        key = key + b"\x00" * (16 - len(key))
    v, k = _to_u32(data), _to_u32(key)
    n = len(v)
    last = n - 1
    y = v[0]
    s = (_DELTA * (6 + 52 // n)) & 0xFFFFFFFF
    while s:
        e = (s >> 2) & 3
        for p in range(last, 0, -1):
            z = v[p - 1]
            v[p] = (v[p] - _mx(s, y, z, p, e, k)) & 0xFFFFFFFF
            y = v[p]
        z = v[last]
        v[0] = (v[0] - _mx(s, y, z, 0, e, k)) & 0xFFFFFFFF
        y = v[0]
        s = (s - _DELTA) & 0xFFFFFFFF
    return _to_bytes(v)


def xxtea_decrypt_b64(value, token):
    if not value:
        return value
    out = xxtea_decrypt(base64.b64decode(value), token.encode())
    return out.decode() if out is not None else None


def user_id(token):
    seg = token.split(".")[1]
    seg += "=" * (-len(seg) % 4)
    return json.loads(base64.urlsafe_b64decode(seg))["user_id"]


def die(msg, obj=None):
    print("error: " + msg, file=sys.stderr)
    if obj is not None:
        print(json.dumps(obj, indent=2)[:2000], file=sys.stderr)
    sys.exit(1)


def merge(streams_path, conn_path, token):
    streams = json.load(open(streams_path))
    conn = json.load(open(conn_path))
    if str(streams.get("code")) == "3019":
        die("camera offline (get-streams code 3019)", streams)
    data = streams.get("data")
    if not isinstance(data, list) or len(data) != 1:
        die("unexpected get-streams response", streams)
    d = data[0]
    if d.get("property", {}).get("iot-device::iot-state") != 1:
        die("camera reports iot-state != 1 (offline)", d.get("property"))
    if not isinstance(conn.get("data"), dict):
        die("unexpected create-connection response", conn)
    params = dict(d.get("params") or {})
    params.update(conn["data"])
    params["provider"] = "lake"
    for f in ("encryption_key", "encryption_salt"):
        if params.get(f):
            dec = xxtea_decrypt_b64(params[f], token)
            if dec is None:
                die(f"{f} did not decrypt (bad length) - wrong token?")
            params[f] = dec
    return params


def main():
    token = os.environ.get("WYZE_ACCESS_TOKEN", "")
    if not token:
        die("WYZE_ACCESS_TOKEN not set")
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "userid":
        print(user_id(token))
    elif cmd == "merge" and len(sys.argv) == 4:
        print(json.dumps(merge(sys.argv[2], sys.argv[3], token), indent=2))
    else:
        die("usage: wyze_crypto.py userid | merge STREAMS.json CONN.json")


if __name__ == "__main__":
    main()
