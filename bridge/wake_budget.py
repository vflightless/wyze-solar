"""Wake budget: caps how often a live session may wake the camera.

Every live session appends a line to WAKE_LOG. A new session is refused (before any
cloud call or wakeup) if more than BRIDGE_MAX_WAKES_PER_HOUR sessions started in the
last hour, or the previous one started less than BRIDGE_MIN_WAKE_GAP seconds ago.
This protects the battery from misconfigured clients (e.g. a Scrypted prebuffer or
snapshot loop) that would otherwise wake the camera over and over.
"""
import json
import os
import time

WAKE_LOG = os.environ.get("WAKE_LOG", "/tmp/snap/wakes.jsonl")
MAX_PER_HOUR = int(os.environ.get("BRIDGE_MAX_WAKES_PER_HOUR", "12"))
MIN_GAP = float(os.environ.get("BRIDGE_MIN_WAKE_GAP", "20"))
MAX_LIVE_PER_HOUR = float(os.environ.get("BRIDGE_MAX_LIVE_PER_HOUR", "900"))


class WakeBudget:
    def _read(self):
        out = []
        try:
            with open(WAKE_LOG) as f:
                for line in f:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
        except FileNotFoundError:
            pass
        return [e for e in out if e.get("t", 0) > time.time() - 86400]

    def sessions(self, ev=None):
        """[(start_t, duration_s, end_event|None)]. A start without an end (process killed,
        or still running) counts until the next start / now, capped at the max session."""
        ev = self._read() if ev is None else ev
        max_s = float(os.environ.get("BRIDGE_MAX_SESSION", "600"))
        out, now = [], time.time()
        starts = [i for i, e in enumerate(ev) if e.get("event") == "start"]
        for n, i in enumerate(starts):
            nxt = starts[n + 1] if n + 1 < len(starts) else len(ev)
            end = next((e for e in ev[i + 1:nxt] if e.get("event") == "end"), None)
            if end:
                dur = end.get("duration", end["t"] - ev[i]["t"])
            else:
                limit = ev[nxt]["t"] if nxt < len(ev) else now
                dur = min(limit - ev[i]["t"], max_s)
            out.append((ev[i]["t"], max(0.0, dur), end))
        return out

    def live_seconds(self, window=3600):
        cut = time.time() - window
        return sum(min(d, t + d - cut) for t, d, _ in self.sessions() if t + d > cut)

    def check(self):
        """Return None if a wake is allowed, else a reason string."""
        recent = [e for e in self._read() if e.get("event") == "start"]
        hour = [e for e in recent if e["t"] > time.time() - 3600]
        if len(hour) >= MAX_PER_HOUR:
            return f"wake budget exhausted: {len(hour)} sessions in the last hour (max {MAX_PER_HOUR})"
        if recent and time.time() - recent[-1]["t"] < MIN_GAP:
            return f"last wake {time.time() - recent[-1]['t']:.0f}s ago (min gap {MIN_GAP:.0f}s)"
        live = self.live_seconds()
        if live >= MAX_LIVE_PER_HOUR:
            return f"live-time budget exhausted: {live:.0f}s live in the last hour (max {MAX_LIVE_PER_HOUR:.0f}s)"
        return None

    def record(self, event, **kw):
        os.makedirs(os.path.dirname(WAKE_LOG), exist_ok=True)
        with open(WAKE_LOG, "a") as f:
            f.write(json.dumps({"t": time.time(), "event": event, **kw}) + "\n")

    def status(self):
        ev = self._read()
        sess = self.sessions(ev)
        return {
            "wakes_last_hour": sum(1 for t, _, _ in sess if t > time.time() - 3600),
            "wakes_last_24h": len(sess),
            "refused_last_24h": sum(1 for e in ev if e.get("event") == "refused"),
            "live_seconds_last_hour": int(self.live_seconds(3600)),
            "live_seconds_last_24h": int(self.live_seconds(86400)),
            "max_wakes_per_hour": MAX_PER_HOUR, "min_wake_gap_s": MIN_GAP,
            "max_live_seconds_per_hour": MAX_LIVE_PER_HOUR,
            "recent_sessions": [
                {"started": time.strftime("%H:%M:%S", time.localtime(t)), "duration_s": int(d),
                 **({k: v for k, v in end.items() if k not in ("t", "event", "duration")} if end
                    else {"reason": "running or killed"})}
                for t, d, end in sess[-10:]],
        }
