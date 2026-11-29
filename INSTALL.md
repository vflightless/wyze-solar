# Installation

Setup and configuration for [wyze-solar](README.md). For how it works, debugging tools and known limitations, see the [README](README.md).

## Quick start

```bash
# Find your camera's device id (the "mac" field, e.g. ME_WCO3_AABBCCDDEEFF) and put it in .env:
tools/wyze-curl.sh login && tools/wyze-curl.sh devices

cd bridge && docker compose up -d --build
docker logs -f wyze-solar
```

To test the stream (this wakes the camera):

```bash
docker run --rm --network host --entrypoint ffprobe wyze-solar -rtsp_transport tcp rtsp://127.0.0.1:8554/solar
```

You should see `resolution 2k: ack result=1` and `starting output at keyframe 2304x1296 H265` in the logs, `ffprobe` reporting `h264 … 1920x1080`, and about 15 s later `leaving channel`.

## Scrypted / HomeKit setup

1. Install the **RTSP Camera** plugin and add a camera with the URL `rtsp://127.0.0.1:8554/solar`.
2. Set the camera's **Snapshot URL** to `http://127.0.0.1:8767/snapshot.jpg`.
3. **Turn prebuffering off** in the camera's Rebroadcast settings. With it on, Scrypted holds the stream open all the time and the camera never sleeps.
4. Enable the camera in the **HomeKit** plugin and pair Scrypted with the Home app. The stream is already H.264, so no transcoding is needed there.

**Don't** enable HomeKit Secure Video recording, Scrypted NVR or object detection for this camera. They all need a stream that's always on, which a battery camera can't provide.

If you have another Wyze plugin installed (for example *Wyze Native*), remove or disable its device for this camera. It can't stream this model, and its retry loop keeps poking the camera.

## Configuration

Set these in [bridge/docker-compose.yml](bridge/docker-compose.yml):

| Variable | Default | Description |
|---|---|---|
| `BRIDGE_RESOLUTION` | `2k` | Resolution requested from the camera: `2k`, `360p` or `auto` |
| `BRIDGE_HW` | `vaapi` | Transcoding: `vaapi` (Intel iGPU), `sw` (libx264) or `copy` (pass H.265 through untouched) |
| `BRIDGE_QP` | `26` | H.264 quality (constant QP). Lower means better quality and more bits |
| `BRIDGE_MAX_SESSION` | `600` | Maximum length of one live session, in seconds |
| `BRIDGE_MAX_LIVE_PER_HOUR` | `900` | Refuse new sessions after this many live seconds in the past hour |
| `BRIDGE_MAX_WAKES_PER_HOUR` | `12` | Refuse wakes beyond this many per hour |
| `BRIDGE_MIN_WAKE_GAP` | `20` | Minimum seconds between wakes |
| `SNAPSHOT_CLOUD_TTL` | `300` | How often (seconds) to check Wyze for a new cloud thumbnail. This is a cloud call only |

## Endpoints (localhost only)

| Endpoint | Wakes camera? | Description |
|---|---|---|
| `rtsp://127.0.0.1:8554/solar` | **yes** | Live H.264 stream (on demand) |
| `GET http://127.0.0.1:8767/snapshot.jpg` | no | Newest image. Headers `X-Snapshot-Source` (`wyze-cloud` / `last-session`) and `X-Snapshot-Age` |
| `GET http://127.0.0.1:8767/status` | no | Wakes and live time over the past hour and day, refused wakes, recent sessions and why they ended, snapshot ages |
| `POST http://127.0.0.1:8767/refresh` | no | Check the Wyze cloud for a new thumbnail now |
| `POST http://127.0.0.1:8766/ptz/{left,right,up,down}` | only while live | Pan or tilt one step |
| `POST http://127.0.0.1:8766/scan` | only while live | Start a 360° scan |
| `POST http://127.0.0.1:8766/resolution/{2k,360p,auto}` | only while live | Change resolution mid-session |
| `GET http://127.0.0.1:8766/status` | only while live | Current resolution and frame counts |