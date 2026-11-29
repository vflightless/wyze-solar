# Wyze Solar Cam Pan (ME_WCO3) — live-view protocol notes

Reverse-engineered on 2026-11-29 from the Wyze web/app flow, wyzeapy PR #336, and
by watching the Agora channel while the Wyze Android/iOS app controlled the camera.
Firmware seen: 2.0.1.2388.

## 1. Session setup (Wyze cloud, `app.wyzecam.com/app/v4`)

All three are POSTs signed with the "web" scheme:
`signature2 = HMAC-MD5(key = md5hex(access_token + WEB_SIGNING_SECRET), msg = exact JSON body)`,
plus headers `appId`, `appInfo`, `access_token`, `Authorization` (bare token), `requestid`.

| Step | Path | Body (key fields) | Returns |
| --- | --- | --- | --- |
| 1 | `/camera/get-streams` | `device_list[{device_id, device_model, provider:"lake", parameters:{use_trickle:true}}]`, `nonce` (string ms) | `channel`, `encryption_mode` (7), `encryption_key`, `encryption_salt` (both XXTEA+base64, key = access token) |
| 2 | `/device/wakeup` | `nonce`, `device_id`, `device_model`, `params{mode:3, user_id (JWT claim), rtc_client_uid}` | `{tid}` |
| 3 | `/wcsa/create-connection` | `nonce`, `device_id`, `device_model`, `mode:3`, `uid` (= rtc_client_uid), `expire_time:3600`, `resolution` (ignored) | `app_id`, `rtc_token`, `uid`, `device_uid` (1), `p2p_mode` |

`device_id` is the cloud id `ME_WCO3_<MAC>`. The channel name is stable per device.

Cloud API time ≈ 0.7–0.9 s. Camera joins the channel ≈ 0.1 s (already awake) to ≈ 2 s (cold) after we join;
first decoded frame 1.6–4.4 s after starting.

## 2. Agora channel

- Join with `app_id`, `channel`, `rtc_token`, `uid` from step 3. Communication ("rtc") profile works.
- Media encryption: `aes-128-gcm2` (mode 7), key = decrypted string (32 chars), salt = base64-decoded (32 bytes).
- **Data stream messages are NOT encrypted** (enable media encryption with data-stream encryption off).
- Participants: `uid 1` = camera (video H.265 + audio), `uid 3` = audio-only (unknown; possibly talkback path),
  phone app joins with its own uid (e.g. 14264), muted.
- Video: single stream (no dual-stream). Default ("auto") = 640×360 @ ~20 fps H.265; 2K = 2304×1296 H.265, 0.4–3.5 Mbps.

## 3. Control protocol (Agora data stream, JSON text)

Requests from any client; the camera (uid 1) broadcasts an `_ack` with the same `tid` and `result: 1` on success.
`tid` = random int (app uses 5 digits), `ts` = ms epoch. Key order doesn't matter.

### Properties — `{"cmd":"set_property","tid":N,"props":{...},"ts":MS}` → `set_property_ack`

| Prop | Values | Effect |
| --- | --- | --- |
| `camera::resolution` | `"2k"`, `"360p"`, `"auto"` | Live stream resolution (applies to everyone in the channel) |
| `camera-pnt::360scan` | `true` | Start a 360° pan scan |
| `camera::speech-mode` | `1` / `0` | Two-way audio on/off (app then publishes its mic audio) — TODO |
| `camera-position::edit-waypoint` | `0` | Sent by app on leaving the PTZ screen (housekeeping) |

### Actions — `{"cmd":"run_action","tid":N,"action":"...","params":{...},"ts":MS}` → `run_action_ack`

| Action | Params | Effect |
| --- | --- | --- |
| `camera-position::move-position` | `{"direction":"left"\|"right"\|"up"\|"down","step":1}` | Pan/tilt one step |
| `sd-card::playback-end` | — | App housekeeping (stops SD playback) |

### Example exchange

```text
→ {"cmd":"set_property","tid":60230,"props":{"camera::resolution":"2k"},"ts":1795975092641}
← {"cmd":"set_property_ack","props":{"camera::resolution":"2k"},"tid":60230,"ts":1795975089636,"result":1}
```

## 4. Cloud-side properties (devicemgmt `get_iot_prop`)

`camera.live-stream-mode` stays `"Auto"` regardless of the in-session resolution — the resolution is per session.
Battery: `battery-level`, `power-source` (3 = solar?), `charging-status`, `power-saving`.
Calling `get_iot_prop` while the app is in live view disrupted the app's controls (it re-queries the device).

## 5. Snapshots

`get_object_list` → `device_params.camera_thumbnails.thumbnails_url` (signed URL, refreshed with events) —
use for HomeKit tiles so they never wake the camera.

The thumbnail host (`prod-sight-safe-auth.wyze.com`, also used for event images) rejects the bare signed URL
and the `Authorization` header with `401 {"error": "Access token is invalid."}`. Send the bare access token
as **`Wyze-Authorization: <access_token>`** (no `Bearer`), as the Android app does → `200 image/jpeg`.
