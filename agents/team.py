"""The agent team.

Each agent has a What (its job), a How (the rule it checks) and a Why (the reason the
rule exists). Every vote an agent casts comes with a plain-English reason, so the site
can show exactly why a trade was proposed or blocked.
"""
from datetime import timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

# Typical spreads on a practice account, in pips. Used as the trading cost.
SPREAD_PIPS = {"EUR_USD": 1.0, "GBP_USD": 1.4, "USD_JPY": 1.2, "AUD_USD": 1.3}

# Session windows in New York time (start hour, end hour).
SESSIONS = {"new_york": (7, 10), "london": (2, 5)}

AGENTS = [
    {"id": "session", "name": "Session gate",
     "what": "Decides whether we are inside a trading window at all.",
     "how": "Only lets a trade through during the chosen session (New York 7-10am ET; London 2-5am ET for Aggressive).",
     "why": "Most of a currency's movement happens while its home market is open. Outside it, price tends to drift and stops get hit for nothing."},
    {"id": "trend", "name": "Trend analyst",
     "what": "Reads the 4-hour chart and says up, down, or sideways.",
     "how": "Compares price with its 50-candle average and checks the average's slope. Too flat = sideways = no trade. Strict also needs the 1-hour chart to agree.",
     "why": "The higher the timeframe, the stronger the data. Trading with the big trend tilts the odds; sideways markets chop stops."},
    {"id": "zone", "name": "Zone mapper",
     "what": "Marks supply and demand zones on the 1-hour chart.",
     "how": "A demand zone is the last candle before a strong rally; a supply zone is the last candle before a strong drop. Only fresh (untouched) zones count.",
     "why": "Big orders were filled there before; when price returns, the leftover orders often push it away again."},
    {"id": "candle", "name": "Candle reader",
     "what": "Waits for a 5-minute entry signal.",
     "how": "Looks for a hammer (long wick, small body) or an engulfing candle (closes beyond the previous candle's high/low) in the trend direction. Only closed candles count.",
     "why": "A long wick shows rejection; an engulfing close shows one side took control. An open candle can still flip, so it is ignored."},
    {"id": "rr", "name": "R:R checker",
     "what": "Places the stop and target and checks the reward is worth the risk.",
     "how": "Stop goes just beyond the signal candle or zone. Target = entry + R x risk (3 for Strict/Balanced, 2 for Aggressive). Rejects if an opposite zone blocks the path or the stop is too small or too big.",
     "why": "At 1:3 you only need to win about 25% of trades to break even. A blocked path means the target is unlikely to be reached."},
    {"id": "sizer", "name": "Position sizer",
     "what": "Works out the lot size.",
     "how": "Lots = dollars at risk / (stop distance x value per pip). Risk is 1% of the account per trade.",
     "why": "You choose how much you can lose first; the size follows. That keeps every loss the same small size."},
    {"id": "skeptic", "name": "Skeptic",
     "what": "Argues against every trade.",
     "how": "Objects if the spread eats too much of the stop, it's Friday afternoon, there were already 2 losses today, the day is down 4%, or the 1-hour chart disagrees. One hard objection or two soft ones = veto.",
     "why": "Agents that only look for reasons to trade over-trade. Someone has to look for reasons not to."},
    {"id": "manager", "name": "Trade manager",
     "what": "Watches open trades until they finish.",
     "how": "Closes at the stop or the target. If a candle touches both, it assumes the stop (the cautious choice). Strict moves the stop to breakeven at +1.5R.",
     "why": "Rules decided in advance stop you from moving targets or stops out of fear or greed."},
    {"id": "auditor", "name": "Auditor",
     "what": "Grades each strategy version.",
     "how": "Win rate, average R, expectancy, drawdown, profit factor, costs included, and whether a prop-firm challenge would have been passed.",
     "why": "The only question that matters: does this make money after costs, over many trades? If not, don't run it."},
]

VERSIONS = {
    "strict": {
        "name": "Strict", "pairs": ["EUR_USD", "GBP_USD"], "sessions": ["new_york"],
        "min_rr": 3.0, "need_h1": True, "need_zone": True, "risk_pct": 1.0, "breakeven_r": 1.5,
        "blurb": "Fewest trades. New York only, 4h and 1h must agree, needs a zone, 1:3.",
    },
    "balanced": {
        "name": "Balanced", "pairs": ["EUR_USD", "GBP_USD", "USD_JPY"], "sessions": ["new_york"],
        "min_rr": 3.0, "need_h1": False, "need_zone": True, "risk_pct": 1.0, "breakeven_r": None,
        "blurb": "The video's rules: New York session, 4h trend, zone, 5m candle, 1:3.",
    },
    "aggressive": {
        "name": "Aggressive", "pairs": ["EUR_USD", "GBP_USD", "USD_JPY", "AUD_USD"], "sessions": ["new_york", "london"],
        "min_rr": 2.0, "need_h1": False, "need_zone": False, "risk_pct": 1.0, "breakeven_r": None,
        "blurb": "Most trades. London + New York, no zone needed, 1:2.",
    },
}


def pip_size(pair):
    return 0.01 if pair.endswith("JPY") else 0.0001


def usd_per_quote(pair, price):
    """Value of 1 unit of the quote currency in USD."""
    if pair.endswith("_USD"):
        return 1.0
    if pair.startswith("USD_"):
        return 1.0 / price
    return 1.0


def ema(values, n):
    k = 2 / (n + 1)
    out, e = [], values[0]
    for v in values:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def atr(candles, n=14):
    trs = []
    for i, c in enumerate(candles):
        prev_c = candles[i - 1].c if i else c.o
        trs.append(max(c.h - c.l, abs(c.h - prev_c), abs(c.l - prev_c)))
    tail = trs[-n:]
    return sum(tail) / len(tail) if tail else 0.0


def vote(agent, ok, why, **data):
    return {"agent": agent, "ok": ok, "why": why, **data}


# ---------------------------------------------------------------- agents

def session_gate(bar_end, version):
    ny = bar_end.astimezone(NY)
    if ny.weekday() >= 5:
        return vote("session", False, "Weekend.")
    hour = ny.hour + ny.minute / 60
    for name in version["sessions"]:
        a, b = SESSIONS[name]
        if a <= hour < b:
            return vote("session", True, f"Inside the {name.replace('_', ' ').title()} window ({ny:%H:%M} ET).")
    return vote("session", False, f"{ny:%H:%M} ET is outside the trading window.")


def trend_of(candles, label):
    """Return ('up'|'down'|'flat', reason) from closed candles."""
    if len(candles) < 60:
        return "flat", f"Not enough {label} history yet."
    closes = [c.c for c in candles[-120:]]
    e = ema(closes, 50)
    a = atr(candles[-30:])
    slope = e[-1] - e[-6]
    price = closes[-1]
    if price > e[-1] and slope > 0.1 * a:
        return "up", f"{label}: price above its rising 50-average."
    if price < e[-1] and slope < -0.1 * a:
        return "down", f"{label}: price below its falling 50-average."
    return "flat", f"{label}: average is flat or price is on the wrong side - sideways."


def trend_analyst(h4, h1, version):
    t4, why4 = trend_of(h4, "4h")
    if t4 == "flat":
        return vote("trend", False, why4, direction="flat")
    t1, why1 = trend_of(h1, "1h")
    if version["need_h1"] and t1 != t4:
        return vote("trend", False, f"{why4} But {why1.lower()}", direction=t4, h1=t1)
    return vote("trend", True, why4, direction=t4, h1=t1)


class ZoneMapper:
    """Keeps a list of fresh supply/demand zones built from closed 1-hour candles."""

    def __init__(self, pair):
        self.pair = pair
        self.zones = []          # dicts: kind, top, bottom, born, touched_at
        self.seen = 0            # how many h1 candles processed

    def update(self, h1, upto):
        """Look at 1-hour candles h1[0:upto] (all closed) for new zones."""
        for i in range(max(self.seen, 15), upto):
            imp, base = h1[i], h1[i - 1]
            a = atr(h1[i - 15:i])
            if a <= 0 or imp.range <= 0:
                continue
            strong = imp.body >= 1.5 * a and imp.body / imp.range >= 0.6
            if not strong:
                continue
            if imp.c > imp.o:
                self.zones.append({"kind": "demand", "bottom": base.l, "top": max(base.o, base.c),
                                   "born": imp.end, "touched_at": None})
            else:
                self.zones.append({"kind": "supply", "bottom": min(base.o, base.c), "top": base.h,
                                   "born": imp.end, "touched_at": None})
        self.seen = max(self.seen, upto)

    def expire(self, bar):
        keep = []
        for z in self.zones:
            if bar.end - z["born"] > timedelta(days=10):
                continue
            if z["kind"] == "demand" and bar.c < z["bottom"]:
                continue                     # broken
            if z["kind"] == "supply" and bar.c > z["top"]:
                continue
            if z["touched_at"] and bar.end - z["touched_at"] > timedelta(hours=2):
                continue                     # touched and nothing happened: used up
            keep.append(z)
        self.zones = keep

    def check(self, bar, direction, need_zone):
        want = "demand" if direction == "up" else "supply"
        hit = None
        for z in self.zones:
            if z["kind"] == want and bar.l <= z["top"] and bar.h >= z["bottom"]:
                if z["touched_at"] is None:
                    z["touched_at"] = bar.end
                hit = z
        if hit:
            return vote("zone", True, f"Price is in a fresh {want} zone ({hit['bottom']:.5g}-{hit['top']:.5g}).", zone=hit)
        if need_zone:
            return vote("zone", False, f"Price is not in a fresh {want} zone.")
        return vote("zone", True, "No zone, but this version doesn't need one.", zone=None)

    def blocking(self, direction, entry, target):
        opp = "supply" if direction == "up" else "demand"
        for z in self.zones:
            if z["kind"] != opp:
                continue
            edge = z["bottom"] if direction == "up" else z["top"]
            if (direction == "up" and entry < edge < target) or (direction == "down" and target < edge < entry):
                return z
        return None


def candle_reader(bar, prev, direction):
    rng = bar.range
    if rng <= 0:
        return vote("candle", False, "Flat candle.")
    lower = min(bar.o, bar.c) - bar.l
    upper = bar.h - max(bar.o, bar.c)
    body = max(bar.body, 0.1 * rng)
    if direction == "up":
        if lower >= 2 * body and upper <= 0.3 * rng:
            return vote("candle", True, "Bullish hammer: long lower wick, buyers rejected lower prices.", signal="hammer")
        if bar.c > prev.h and bar.c > bar.o:
            return vote("candle", True, "Bullish engulfing: closed above the previous candle's high.", signal="engulfing")
        return vote("candle", False, "No bullish signal on the closed 5m candle.")
    if upper >= 2 * body and lower <= 0.3 * rng:
        return vote("candle", True, "Bearish hammer (shooting star): long upper wick, sellers rejected higher prices.", signal="hammer")
    if bar.c < prev.l and bar.c < bar.o:
        return vote("candle", True, "Bearish engulfing: closed below the previous candle's low.", signal="engulfing")
    return vote("candle", False, "No bearish signal on the closed 5m candle.")


def rr_checker(pair, bar, direction, zone, zones, version, entry):
    pip = pip_size(pair)
    buffer = (0.5 + SPREAD_PIPS.get(pair, 1.5)) * pip
    if direction == "up":
        stop = min(bar.l, zone["bottom"] if zone else bar.l) - buffer
        risk = entry - stop
        target = entry + version["min_rr"] * risk
    else:
        stop = max(bar.h, zone["top"] if zone else bar.h) + buffer
        risk = stop - entry
        target = entry - version["min_rr"] * risk
    stop_pips = risk / pip
    if stop_pips < 3:
        return vote("rr", False, f"Stop is only {stop_pips:.1f} pips - too tight, noise would hit it.")
    if stop_pips > 30:
        return vote("rr", False, f"Stop would be {stop_pips:.1f} pips - too wide for this style.")
    block = zones.blocking(direction, entry, target)
    if block:
        return vote("rr", False, f"An opposite {block['kind']} zone sits between entry and target.")
    return vote("rr", True, f"Stop {stop_pips:.1f} pips, target {version['min_rr']:.0f}x that.",
                stop=stop, target=target, stop_pips=stop_pips)


def position_sizer(pair, entry, stop, balance, version):
    risk_usd = balance * version["risk_pct"] / 100
    per_unit = abs(entry - stop) * usd_per_quote(pair, entry)
    units = risk_usd / per_unit if per_unit else 0
    lots = units / 100000
    return vote("sizer", units > 0, f"Risking ${risk_usd:,.0f} ({version['risk_pct']}%) = {lots:.2f} lots.",
                units=units, lots=lots, risk_usd=risk_usd)


def skeptic(pair, bar_end, stop_pips, day_pnl_pct, losses_today, trend_vote, version):
    hard, soft = [], []
    spread = SPREAD_PIPS.get(pair, 1.5)
    if spread / stop_pips > 0.2:
        hard.append(f"the spread ({spread} pips) eats {spread / stop_pips:.0%} of the stop")
    if day_pnl_pct <= -4:
        hard.append("the day is already down 4% (prop-firm daily limit is 5%)")
    ny = bar_end.astimezone(NY)
    if ny.weekday() == 4 and ny.hour >= 12:
        soft.append("it's Friday afternoon - thin markets and weekend gaps")
    if losses_today >= 2:
        soft.append("two losses already today")
    if not version["need_h1"] and trend_vote.get("h1") not in (None, trend_vote.get("direction")):
        soft.append("the 1h chart disagrees with the 4h")
    if hard or len(soft) >= 2:
        return vote("skeptic", False, "Veto: " + "; ".join(hard + soft) + ".")
    if soft:
        return vote("skeptic", True, "One concern, not enough to veto: " + soft[0] + ".")
    return vote("skeptic", True, "No objections.")
