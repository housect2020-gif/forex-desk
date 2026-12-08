"""Price data for the forex desk.

Two sources:
  * OANDA practice API (free demo account) -> real 5-minute candles
  * demo generator -> made-up prices, so the site works before you have a token

Only the Python standard library is used, so GitHub Actions needs no installs.
"""
import json
import math
import os
import random
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

OANDA_URL = "https://api-fxpractice.oanda.com/v3/instruments/{pair}/candles"


class Candle:
    __slots__ = ("t", "end", "o", "h", "l", "c")

    def __init__(self, t, minutes, o, h, l, c):
        self.t = t                                   # open time (UTC)
        self.end = t + timedelta(minutes=minutes)    # close time (UTC)
        self.o, self.h, self.l, self.c = o, h, l, c

    @property
    def body(self):
        return abs(self.c - self.o)

    @property
    def range(self):
        return self.h - self.l


def _parse_time(s):
    # OANDA returns e.g. 2026-11-30T14:05:00.000000000Z
    s = s.replace("Z", "")
    if "." in s:
        s = s.split(".")[0]
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def _get_json(req):
    """GET with a few retries, because busy servers sometimes answer 5xx for a moment."""
    import time
    import urllib.error
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 4:
                raise SystemExit(f"OANDA request failed: {e.code} {e.read().decode()[:300]}")
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == 4:
                raise SystemExit(f"OANDA unreachable: {e}")
        print("OANDA busy, retrying ...", flush=True)
        time.sleep(2 ** attempt * 3)


def fetch_m5(pair, start, end, token):
    """Download completed 5-minute mid-price candles from OANDA, 5000 at a time."""
    out = []
    cursor = start
    while cursor < end:
        params = urllib.parse.urlencode({
            "granularity": "M5",
            "price": "M",
            "from": cursor.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "count": 5000,
        })
        req = urllib.request.Request(
            OANDA_URL.format(pair=pair) + "?" + params,
            headers={"Authorization": "Bearer " + token},
        )
        data = _get_json(req)
        batch = [c for c in data.get("candles", []) if c.get("complete")]
        if not batch:
            break
        for c in batch:
            t = _parse_time(c["time"])
            if t >= end:
                break
            m = c["mid"]
            out.append(Candle(t, 5, float(m["o"]), float(m["h"]), float(m["l"]), float(m["c"])))
        last = _parse_time(batch[-1]["time"])
        if last <= cursor:
            break
        cursor = last + timedelta(minutes=5)
    return out


def demo_m5(pair, start, end, seed=7):
    """Made-up prices: a random walk that switches between up, down and sideways moods."""
    rnd = random.Random(f"{pair}-{seed}")
    price = {"EUR_USD": 1.08, "GBP_USD": 1.27, "USD_JPY": 150.0, "AUD_USD": 0.66}.get(pair, 1.0)
    pip = 0.01 if pair.endswith("JPY") else 0.0001
    out, t = [], start
    drift, mood_left = 0.0, 0
    while t < end:
        if t.weekday() == 5 or (t.weekday() == 6 and t.hour < 22) or (t.weekday() == 4 and t.hour >= 22):
            t += timedelta(minutes=5)
            continue
        if mood_left <= 0:
            drift = rnd.choice([-1, 0, 0, 1]) * rnd.uniform(0.05, 0.25) * pip
            mood_left = rnd.randint(200, 1500)
        mood_left -= 1
        ny_hour = (t.hour - 5) % 24
        vol = (1.8 if 2 <= ny_hour <= 11 else 0.8) * pip
        o = price
        path = [o]
        for _ in range(4):
            path.append(path[-1] + drift / 4 + rnd.gauss(0, vol))
        c = path[-1]
        h = max(path) + abs(rnd.gauss(0, vol * 0.5))
        l = min(path) - abs(rnd.gauss(0, vol * 0.5))
        out.append(Candle(t, 5, o, h, l, c))
        price = c
        t += timedelta(minutes=5)
    return out


def aggregate(m5, minutes):
    """Build 1-hour or 4-hour candles from 5-minute ones (UTC buckets)."""
    out, cur, bucket = [], None, None
    for c in m5:
        epoch = int(c.t.timestamp() // 60)
        b = epoch - epoch % minutes
        if b != bucket:
            if cur:
                out.append(cur)
            bucket = b
            start = datetime.fromtimestamp(b * 60, tz=timezone.utc)
            cur = Candle(start, minutes, c.o, c.h, c.l, c.c)
        else:
            cur.h = max(cur.h, c.h)
            cur.l = min(cur.l, c.l)
            cur.c = c.c
    if cur:
        out.append(cur)
    return out


def load(pair, days, warmup_days=25, demo=False):
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    end -= timedelta(minutes=end.minute % 5)
    start = end - timedelta(days=days + warmup_days)
    if demo:
        m5 = demo_m5(pair, start, end)
    else:
        token = os.environ.get("OANDA_TOKEN")
        if not token:
            raise SystemExit("OANDA_TOKEN is not set. Add it as a GitHub secret, or run with --demo.")
        m5 = fetch_m5(pair, start, end, token)
    test_start = end - timedelta(days=days)
    return m5, aggregate(m5, 60), aggregate(m5, 240), test_start
