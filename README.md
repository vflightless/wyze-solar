# wyze-solar

Run a **Wyze Solar Cam Pan** (`ME_WCO3`) in **Apple Home** via [Scrypted](https://www.scrypted.app/). 


I primarily want visibility through HomeKit for the time being. This project wakes the camera through Wyze's cloud, joins its Agora channel with Agora's Linux server SDK, and republishes the video as a normal RTSP stream for Scrypted.

### How it works

```
Apple Home ◄── Scrypted (HomeKit plugin) ◄── rtsp://127.0.0.1:8554/solar ◄── MediaMTX
                       │                                                       │ first viewer → start
                       └── snapshot URL: http://127.0.0.1:8767/snapshot.jpg    ▼
                                                                     bridge.py (one per session)
  Wyze cloud:  get-streams → device/wakeup → wcsa/create-connection   ① wake + get Agora credentials
  Agora RTC:   join channel (aes-128-gcm2), receive camera's H.265     ②
  Data stream: {"cmd":"set_property","props":{"camera::resolution":"2k"}} ③
  ffmpeg:      H.265 → H.264 (VAAPI) → RTSP publish to MediaMTX          ④
```

Full protocol notes, including endpoints, signing, encryption and the control commands, are in [PROTOCOL.md](PROTOCOL.md).

For the full setup (requirements, credentials, testing, Scrypted/HomeKit, configuration and endpoints), see **[INSTALL.md](INSTALL.md)**.

## Transcoding notes

HomeKit only plays H.264, up to 1080p. The camera sends H.265, so the bridge converts it. On the tested Intel Kaby Lake iGPU with Debian's free `intel-media-va-driver`:

- HEVC decoding runs in hardware. H.264 encoding only works in **low-power mode with constant QP** (`-low_power 1 -rc_mode CQP`); bitrate modes need HuC firmware that's often not loaded.
- `scale_vaapi` isn't supported, so the bridge scales on the CPU between hardware decode and encode. That still runs at about 5× real time.

For other GPUs, try `BRIDGE_HW=sw` (CPU), or `BRIDGE_HW=copy` and let Scrypted do the transcoding.

## Debugging tools (`tools/`)

| Tool | Purpose |
|---|---|
| `wyze-curl.sh` | Wyze cloud API from the command line: `login`, `devices`, `events`, `props`, and the `streams` / `wakeup` / `connect` / `lake` steps (writes Agora credentials to `agora.json`) |
| `agora-test/` | Local browser player (`./serve.py`, then open http://localhost:8765). It joins the camera's channel, shows codec, resolution and timings, logs data-stream messages, and has buttons for resolution and PTZ. This is how the control protocol was found |
| `capture.py` | Join the channel from the bridge image and write raw H.265 to a file (see its docstring) |

## Known limitations / TODO

- **Audio** isn't bridged yet. The camera publishes audio and two-way talk uses `camera::speech-mode` (see PROTOCOL.md).
- **PTZ in Apple Home.** HomeKit has no pan/tilt controls. A Scrypted plugin could expose PTZ, cloud motion events and battery level as HomeKit accessories.
- **Motion** isn't bridged. Wyze's cloud events (about 30 s delay) are the obvious source.
- One camera per container.
- The Agora SDK prints a harmless `TypeError` in `_on_capabilities_changed` on connect.

## Credits

- [wyzeapy PR #336](https://github.com/SecKatie/wyzeapy/pull/336) and [ha-wyzeapi PR #917](https://github.com/SecKatie/ha-wyzeapi/pull/917) by jeffbryner, which worked out the Agora ("lake") session flow and XXTEA key decryption. This project's request signing and XXTEA code are ported from wyzeapy.
- [Wyze-Tunnel PR #148](https://github.com/itskiwi/Wyze-Tunnel/pull/148), which found the `Wyze-Authorization` header thumbnails require.
- [MediaMTX](https://github.com/bluenviron/mediamtx) (RTSP server) and Agora's [Python server SDK](https://pypi.org/project/agora-python-server-sdk/).
