#!/usr/bin/env bash
# Sends the same Wyze cloud calls the Scrypted Wyze Native plugin makes, using curl,
# plus the Agora ("lake") live-view flow for the Solar Cam Pan (ME_WCO3), ported
# from wyzeapy PR #336. Needs curl, openssl and python3; jq is optional.
#
# Credentials live in .env in the repo root (see .env.example). Never commit it.
#
# Usage:
#   tools/wyze-curl.sh login      # once: saves tokens to ./wyze-session
#   tools/wyze-curl.sh refresh    # get a new access token without logging in again
#   tools/wyze-curl.sh devices    # camera discovery (reuses the saved token)
#   tools/wyze-curl.sh events     # events from the last 24h
#   tools/wyze-curl.sh streams    # get-streams provider=lake (raw response)
#   tools/wyze-curl.sh wakeup     # device/wakeup (raw response) - uses battery!
#   tools/wyze-curl.sh connect    # wcsa/create-connection (raw response)
#   tools/wyze-curl.sh lake       # all three + decrypt -> ./agora.json (chmod 600)
#   tools/wyze-curl.sh props      # camera stream/battery properties (devicemgmt get_iot_prop)
set -euo pipefail
umask 077

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$DIR/.." && pwd)"   # repo root: .env, wyze-session, agora.json live here
ENV_FILE="${WYZE_ENV_FILE:-$ROOT/.env}"
SESSION_FILE="$ROOT/wyze-session"
AGORA_FILE="$ROOT/agora.json"

# ---- Load .env (KEY=value per line; optional surrounding quotes) -----------
[ -f "$ENV_FILE" ] || { echo "missing $ENV_FILE - copy .env.example and fill it in" >&2; exit 1; }
while IFS= read -r line || [ -n "$line" ]; do
  [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
  key="${line%%=*}"; val="${line#*=}"
  [[ "$key" =~ ^[A-Z_][A-Z0-9_]*$ ]] || continue
  if [[ "$val" =~ ^\"(.*)\"$ || "$val" =~ ^\'(.*)\'$ ]]; then val="${BASH_REMATCH[1]}"; fi
  printf -v "$key" '%s' "$val"
done < "$ENV_FILE"
: "${WYZE_EMAIL:?set in .env}" "${WYZE_PASSWORD:?set in .env}" "${WYZE_API_KEY:?set in .env}" "${WYZE_KEY_ID:?set in .env}"
WYZE_CAM_MAC="${WYZE_CAM_MAC:-}"; WYZE_CAM_MODEL="${WYZE_CAM_MODEL:-ME_WCO3}"

# ---- Public app constants (from wyzeapy src/wyzeapy/const.py) --------------
APP='"app_name":"com.hualai.WyzeCam","app_ver":"com.hualai.WyzeCam___2.50.0","app_version":"2.50.0","phone_system_type":1,"sc":"9f275790cab94a72bd206c8876429f3c","sv":"9d74946e652647e9b6c9d59326aef104"'
WEB_APP_ID="strv_e7f78e9e7738dc50"
WEB_APP_INFO="wyze_web_2.3.1"
WEB_SIGNING_SECRET="gbJojEBViLklgwyyDikx5ztSvKBXI5oU"

md5() { printf '%s' "$1" | openssl md5 | awk '{print $NF}'; }
ts_ms() { echo $(( $(date +%s%N) / 1000000 )); }
field() { sed -n "s/.*\"$1\" *: *\"\([^\"]*\)\".*/\1/p" | head -1; }
codemsg() { grep -oE '"(code|msg|message)" *: *("[^"]*"|[0-9]+)' | head -3 | tr '\n' ' '; echo; }

# Keep one phone_id and the tokens between runs.
ACCESS_TOKEN=""; REFRESH_TOKEN=""
[ -f "$SESSION_FILE" ] && . "$SESSION_FILE"
PHONE_ID="${PHONE_ID:-$(openssl rand -hex 8)}"
save() { printf 'PHONE_ID=%s\nACCESS_TOKEN=%s\nREFRESH_TOKEN=%s\n' \
  "$PHONE_ID" "$ACCESS_TOKEN" "$REFRESH_TOKEN" > "$SESSION_FILE"; }
need_token() { [ -n "$ACCESS_TOKEN" ] || { echo "no access token - run '$0 login' first" >&2; exit 1; }; }
need_cam() { [ -n "$WYZE_CAM_MAC" ] || { echo "set WYZE_CAM_MAC in .env" >&2; exit 1; }; }

# -i prints response headers too, so rate-limit headers are visible.
post() { curl -sS -i -X POST "$1" -H 'Content-Type: application/json' "${@:3}" --data "$2"; }

# app.wyzecam.com/app/v4 "web" API: signature2 = HMAC-MD5(key=md5hex(token+secret), body).
# The body is signed byte-for-byte as sent. Extra args are passed to curl (e.g. -i).
web_post() {
  local url="$1" body="$2"; shift 2
  local secret sig
  secret=$(md5 "${ACCESS_TOKEN}${WEB_SIGNING_SECRET}")
  sig=$(printf '%s' "$body" | openssl dgst -md5 -hmac "$secret" | awk '{print $NF}')
  curl -sS --compressed -X POST "$url" "$@" \
    -H 'Content-Type: application/json' -H 'Accept-Encoding: gzip' \
    -H "appId: $WEB_APP_ID" -H "appInfo: $WEB_APP_INFO" \
    -H "access_token: $ACCESS_TOKEN" -H "Authorization: $ACCESS_TOKEN" \
    -H "signature2: $sig" -H "requestid: $(awk -v t="$(date +%s.%N)" 'BEGIN{printf "%.6f", t % 100000}')" \
    --data-binary "$body"
}

streams_body() { printf '{"device_list":[{"device_id":"%s","device_model":"%s","provider":"lake","parameters":{"use_trickle":true}}],"nonce":"%s"}' \
  "$WYZE_CAM_MAC" "$WYZE_CAM_MODEL" "$(ts_ms)"; }
wakeup_body() { printf '{"nonce":%s,"device_id":"%s","device_model":"%s","params":{"mode":3,"user_id":"%s","rtc_client_uid":%s}}' \
  "$(ts_ms)" "$WYZE_CAM_MAC" "$WYZE_CAM_MODEL" "$1" "$2"; }
# resolution: the web app sends 2 (gave 640x360 H265). Override with WYZE_RESOLUTION=N to experiment.
connect_body() { printf '{"nonce":%s,"device_id":"%s","device_model":"%s","mode":3,"uid":%s,"expire_time":3600,"resolution":%s}' \
  "$(ts_ms)" "$WYZE_CAM_MAC" "$WYZE_CAM_MODEL" "$1" "${WYZE_RESOLUTION:-2}"; }
helper() { WYZE_ACCESS_TOKEN="$ACCESS_TOKEN" python3 -I "$ROOT/bridge/wyze_crypto.py" "$@"; }
rtc_uid() { echo $(( (RANDOM * 32768 + RANDOM) % 990000 + 10000 )); }

V4=https://app.wyzecam.com/app/v4

case "${1:-}" in
login)
  pw="${WYZE_PASSWORD}"
  if [[ "$pw" == md5:* ]]; then pw="${pw#md5:}"; else pw=$(md5 "$(md5 "$(md5 "$pw")")"); fi
  resp=$(post https://auth-prod.api.wyze.com/api/user/login \
    "{\"email\":\"$WYZE_EMAIL\",\"password\":\"$pw\"}" \
    -H "Apikey: $WYZE_API_KEY" -H "Keyid: $WYZE_KEY_ID" -H 'User-Agent: go2rtc')
  echo "$resp" | sed -E 's/("(access|refresh)_token" *: *")[^"]+/\1<saved>/g'
  ACCESS_TOKEN=$(echo "$resp" | field access_token)
  REFRESH_TOKEN=$(echo "$resp" | field refresh_token)
  [ -n "$ACCESS_TOKEN" ] && save && echo ">> tokens saved to $SESSION_FILE"
  ;;
refresh)
  resp=$(post https://api.wyzecam.com/app/user/refresh_token \
    "{\"refresh_token\":\"$REFRESH_TOKEN\",\"phone_id\":\"$PHONE_ID\",$APP,\"ts\":$(ts_ms)}")
  echo "$resp" | sed -E 's/("(access|refresh)_token" *: *")[^"]+/\1<saved>/g'
  new=$(echo "$resp" | field access_token)
  if [ -n "$new" ]; then ACCESS_TOKEN="$new"
    r=$(echo "$resp" | field refresh_token); [ -n "$r" ] && REFRESH_TOKEN="$r"
    save && echo ">> tokens updated"; fi
  ;;
devices)
  need_token
  post https://api.wyzecam.com/app/v2/home_page/get_object_list \
    "{\"access_token\":\"$ACCESS_TOKEN\",\"phone_id\":\"$PHONE_ID\",$APP,\"ts\":$(ts_ms)}"
  ;;
events)
  need_token; now=$(ts_ms)
  post https://api.wyzecam.com/app/v2/device/get_event_list \
    "{\"access_token\":\"$ACCESS_TOKEN\",\"phone_id\":\"$PHONE_ID\",$APP,\"ts\":$now,\"count\":20,\"order_by\":2,\"begin_time\":$((now-86400000)),\"end_time\":$((now+60000)),\"device_mac_list\":[],\"event_value_list\":[],\"event_tag_list\":[]}"
  ;;
streams)
  need_token; need_cam
  web_post "$V4/camera/get-streams" "$(streams_body)" -i; echo
  ;;
wakeup)
  need_token; need_cam
  web_post "$V4/device/wakeup" "$(wakeup_body "$(helper userid)" "${2:-$(rtc_uid)}")" -i; echo
  ;;
connect)
  need_token; need_cam
  web_post "$V4/wcsa/create-connection" "$(connect_body "${2:-$(rtc_uid)}")" -i; echo
  ;;
props)
  # devicemgmt get_iot_prop: camera stream settings + battery. Compare before/after changing quality in the app.
  need_token; need_cam
  body=$(printf '{"capabilities":[{"iid":2,"name":"camera","properties":["resolution","bit-rate","live-stream-mode","frame-rate","live-stream-protocol","recording-resolution","night-shot-state"]},{"iid":7,"name":"battery","properties":["battery-level","power-source","charging-status","power-saving"]},{"iid":1,"name":"iot-device","properties":["iot-state","iot-power"]}],"nonce":%s,"targetInfo":{"id":"%s","productModel":"%s","type":"DEVICE"}}' \
    "$(ts_ms)" "$WYZE_CAM_MAC" "$WYZE_CAM_MODEL")
  curl -sS --compressed -X POST https://devicemgmt-service-beta.wyze.com/device-management/api/device-property/get_iot_prop \
    -H 'Content-Type: application/json' -H "authorization: $ACCESS_TOKEN" --data-binary "$body"; echo
  ;;
lake)
  need_token; need_cam
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  uid=$(rtc_uid); user=$(helper userid)
  echo ">> rtc uid $uid"
  echo -n ">> 1/3 get-streams:        "; web_post "$V4/camera/get-streams" "$(streams_body)" > "$tmp/s.json"; codemsg < "$tmp/s.json"
  t0=$(ts_ms)
  echo -n ">> 2/3 wakeup:             "; web_post "$V4/device/wakeup" "$(wakeup_body "$user" "$uid")" > "$tmp/w.json"; codemsg < "$tmp/w.json"
  echo -n ">> 3/3 create-connection:  "; web_post "$V4/wcsa/create-connection" "$(connect_body "$uid")" > "$tmp/c.json"; codemsg < "$tmp/c.json"
  echo ">> wakeup+connect API time: $(( $(ts_ms) - t0 )) ms"
  if helper merge "$tmp/s.json" "$tmp/c.json" > "$AGORA_FILE.tmp"; then
    mv "$AGORA_FILE.tmp" "$AGORA_FILE"
    echo ">> Agora params saved to $AGORA_FILE. Fields (secrets shown as length only):"
    python3 -I -c 'import json,sys
d=json.load(open(sys.argv[1]))
for k,v in sorted(d.items()):
    s=str(v); secret=any(x in k.lower() for x in ("token","key","salt","sign"))
    print(f"   {k:<20} " + (f"<{len(s)} chars>" if secret else s[:80]))' "$AGORA_FILE"
  else
    rm -f "$AGORA_FILE.tmp"; echo ">> merge failed - raw responses:" >&2
    for f in s w c; do echo "--- $f" >&2; sed -E 's/("[a-z_]*(token|key|salt)" *: *")[^"]+/\1<redacted>/g' "$tmp/$f.json" | head -c 2000 >&2; echo >&2; done
    exit 1
  fi
  ;;
*) echo "usage: $0 login|refresh|devices|events|streams|wakeup|connect|lake|props"; exit 1 ;;
esac
