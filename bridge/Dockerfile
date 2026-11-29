# Build context is the repo root:
#   docker build -f bridge/Dockerfile -t wyze-solar .      (or: cd bridge && docker compose build)
FROM bluenviron/mediamtx:1.9.3 AS mediamtx

FROM python:3.12-slim

# ffmpeg + Intel VAAPI drivers (tested on Kaby Lake / Iris Plus 640):
# HEVC decode + H.264 low-power encode. Other GPUs: see README "Transcoding".
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg intel-media-va-driver i965-va-driver vainfo \
 && rm -rf /var/lib/apt/lists/*

# Agora server SDK (native libs ship inside the wheel; nothing is downloaded at runtime).
RUN pip install --no-cache-dir agora-python-server-sdk==2.4.11 \
 && python -c "import agora.rtc.agora_service"

COPY --from=mediamtx /mediamtx /usr/local/bin/mediamtx

WORKDIR /app
COPY bridge/*.py bridge/mediamtx.yml /app/
COPY tools/capture.py /app/
ENV LIBVA_DRIVER_NAME=iHD

# Default: MediaMTX, which starts bridge.py on demand and runs snapshot_server.py.
# Debug capture:  docker run ... --entrypoint python wyze-solar -u /app/capture.py --seconds 20
ENTRYPOINT ["/usr/local/bin/mediamtx"]
CMD ["/app/mediamtx.yml"]
