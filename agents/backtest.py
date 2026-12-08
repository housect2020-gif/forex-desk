"""Run every strategy version through the agent team on past prices and grade it.

    python agents/backtest.py            # real OANDA prices (needs OANDA_TOKEN)
    python agents/backtest.py --demo     # made-up prices, for testing the site

Writes data/backtest.json, which the website reads.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import oanda  # noqa: E402
from team import (AGENTS, NY, SPREAD_PIPS, VERSIONS, ZoneMapper, candle_reader,  # noqa: E402
                  pip_size, position_sizer, rr_checker, session_gate, skeptic,
                  trend_analyst, usd_per_quote)

START_BALANCE = 100_000
FUNNEL = ["bars", "session", "trend", "zone", "candle", "rr", "skeptic"]


def run_version(key, v, data, on_open=None, live=False, snapshot=None):
    """Replay the agents over the data.

    on_open(pair, trade) is called whenever the team opens a trade. With live=True,
    a signal on the very last closed candle is allowed and enters at its close price
    (that's "now"), which is how the live runner spots fresh signals.
    """
    balance = START_BALANCE
    trades, open_trades = [], {}
    funnel = {k: 0 for k in FUNNEL}
    zones = {p: ZoneMapper(p) for p in v["pairs"]}
    ptr = {p: {"h1": 0, "h4": 0} for p in v["pairs"]}
    day, day_start, losses_today = None, balance, 0

    events = []
    for p in v["pairs"]:
        test_start = data[p]["test_start"]
        for i, bar in enumerate(data[p]["m5"]):
            if bar.t >= test_start and i > 0:
                events.append((bar.end, p, i))
    events.sort()

    for end, pair, i in events:
        d = data[pair]
        m5, h1, h4 = d["m5"], d["h1"], d["h4"]
        bar, prev = m5[i], m5[i - 1]
        pt = ptr[pair]
        while pt["h1"] < len(h1) and h1[pt["h1"]].end <= end:
            pt["h1"] += 1
        while pt["h4"] < len(h4) and h4[pt["h4"]].end <= end:
            pt["h4"] += 1
        zm = zones[pair]
        zm.update(h1, pt["h1"])
        zm.expire(bar)

        today = end.astimezone(NY).date()
        if today != day:
            day, day_start, losses_today = today, balance, 0

        # 1) Trade manager: look after an open trade on this pair
        tr = open_trades.get(pair)
        if tr and bar.t >= tr["entry_time"]:
            up = tr["side"] == "buy"
            exit_px = None
            if (up and bar.l <= tr["stop"]) or (not up and bar.h >= tr["stop"]):
                exit_px, how = tr["stop"], ("breakeven" if tr["be"] else "stop")
            elif (up and bar.h >= tr["target"]) or (not up and bar.l <= tr["target"]):
                exit_px, how = tr["target"], "target"
            elif v["breakeven_r"] and not tr["be"]:
                trigger = tr["entry"] + (1 if up else -1) * v["breakeven_r"] * tr["risk"]
                if (up and bar.h >= trigger) or (not up and bar.l <= trigger):
                    tr["stop"], tr["be"] = tr["entry"], True
            if exit_px is not None:
                conv = usd_per_quote(pair, exit_px)
                move = (exit_px - tr["entry"]) * (1 if up else -1)
                cost = SPREAD_PIPS.get(pair, 1.5) * pip_size(pair) * tr["units"] * conv
                pnl = move * tr["units"] * conv - cost
                balance += pnl
                r = pnl / tr["risk_usd"]
                if pnl < 0:
                    losses_today += 1
                trades.append({
                    "opened": tr["entry_time"].astimezone(NY).strftime("%Y-%m-%d %H:%M"),
                    "closed": end.astimezone(NY).strftime("%Y-%m-%d %H:%M"),
                    "day": end.astimezone(NY).strftime("%Y-%m-%d"),
                    "pair": pair, "side": tr["side"], "signal": tr["signal"],
                    "lots": round(tr["units"] / 100000, 2), "exit": how,
                    "r": round(r, 2), "pnl": round(pnl, 2), "balance": round(balance, 2),
                    "why": tr["why"],
                })
                del open_trades[pair]
            continue

        if tr or len(open_trades) >= 2:
            continue
        if i + 1 < len(m5):
            nxt = m5[i + 1]
            if nxt.t - bar.end > timedelta(minutes=10):
                continue    # market gap (weekend) - don't enter into it
            entry, entry_time = nxt.o, nxt.t
        elif live:
            entry, entry_time = bar.c, bar.end
        else:
            continue

        # 2) The analysis chain - each agent can stop the trade
        funnel["bars"] += 1
        s = session_gate(end, v)
        if not s["ok"]:
            continue
        funnel["session"] += 1
        t = trend_analyst(h4[max(0, pt["h4"] - 120):pt["h4"]], h1[max(0, pt["h1"] - 120):pt["h1"]], v)
        if not t["ok"]:
            continue
        funnel["trend"] += 1
        direction = t["direction"]
        z = zm.check(bar, direction, v["need_zone"])
        if not z["ok"]:
            continue
        funnel["zone"] += 1
        c = candle_reader(bar, prev, direction)
        if not c["ok"]:
            continue
        funnel["candle"] += 1
        r = rr_checker(pair, bar, direction, z.get("zone"), zm, v, entry)
        if not r["ok"]:
            continue
        funnel["rr"] += 1
        day_pnl = (balance - day_start) / day_start * 100
        k = skeptic(pair, end, r["stop_pips"], day_pnl, losses_today, t, v)
        if not k["ok"]:
            continue
        funnel["skeptic"] += 1
        size = position_sizer(pair, entry, r["stop"], balance, v)
        if z.get("zone") in zm.zones:
            zm.zones.remove(z["zone"])          # a zone is only traded once
        open_trades[pair] = {
            "side": "buy" if direction == "up" else "sell", "entry_time": entry_time, "entry": entry,
            "stop": r["stop"], "target": r["target"], "risk": abs(entry - r["stop"]),
            "stop_pips": r["stop_pips"],
            "units": size["units"], "risk_usd": size["risk_usd"], "be": False, "signal": c["signal"],
            "why": [s["why"], t["why"], z["why"], c["why"], r["why"], k["why"], size["why"]],
            "votes": [{"agent": x["agent"], "ok": x["ok"], "why": x["why"]} for x in (s, t, z, c, r, k, size)],
        }
        if on_open:
            on_open(pair, open_trades[pair])

    if snapshot is not None:            # live chart: which zones are still fresh right now
        for p, zm in zones.items():
            snapshot.setdefault(p, list(zm.zones))
    return grade(key, v, trades, funnel, len(open_trades))


def challenge(trades, risk_pct):
    """Would a prop-firm 2-step challenge (8% then 5%, 5% daily loss, 12% max loss) pass?"""
    out, idx = [], 0
    for phase, target in ((1, 8.0), (2, 5.0)):
        bal = start = 100_000.0
        day, day_start, result = None, bal, None
        n = 0
        while idx < len(trades):
            t = trades[idx]
            idx += 1
            n += 1
            if t["day"] != day:
                day, day_start = t["day"], bal
            bal += bal * risk_pct / 100 * t["r"]
            if (day_start - bal) / day_start * 100 >= 5:
                result = f"Failed on {t['day']} (daily loss limit) after {n} trades"
                break
            if (start - bal) / start * 100 >= 12:
                result = f"Failed on {t['day']} (max loss limit) after {n} trades"
                break
            if (bal - start) / start * 100 >= target:
                result = f"Passed on {t['day']} after {n} trades"
                break
        out.append({"phase": phase, "target_pct": target, "result": result or f"Not finished ({(bal - start) / start * 100:+.1f}% so far)"})
        if not result or not result.startswith("Passed"):
            break
    return out


def grade(key, v, trades, funnel, still_open):
    n = len(trades)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in losses)
    peak, max_dd = START_BALANCE, 0.0
    curve = [{"t": "start", "b": START_BALANCE}]
    for t in trades:
        peak = max(peak, t["balance"])
        max_dd = max(max_dd, (peak - t["balance"]) / peak * 100)
        curve.append({"t": t["closed"], "b": t["balance"]})
    if len(curve) > 200:
        step = len(curve) / 200
        curve = [curve[int(i * step)] for i in range(200)] + [curve[-1]]
    final = trades[-1]["balance"] if trades else START_BALANCE
    avg_win = sum(t["r"] for t in wins) / len(wins) if wins else 0
    avg_loss = sum(t["r"] for t in losses) / len(losses) if losses else 0
    pairs = {}
    for t in trades:
        p = pairs.setdefault(t["pair"], {"trades": 0, "wins": 0, "r": 0.0})
        p["trades"] += 1
        p["wins"] += t["pnl"] > 0
        p["r"] = round(p["r"] + t["r"], 2)
    expectancy = sum(t["r"] for t in trades) / n if n else 0
    verdict = ("Not enough trades to judge (need 30+)." if n < 30 else
               "Makes money after costs in this test." if expectancy > 0.05 else
               "Roughly breaks even - no clear edge." if expectancy > -0.05 else
               "Loses money after costs - don't run it as is.")
    return {
        "key": key, "name": v["name"], "blurb": v["blurb"], "settings": {k: v[k] for k in
                ("pairs", "sessions", "min_rr", "need_h1", "need_zone", "risk_pct", "breakeven_r")},
        "trades": n, "still_open": still_open,
        "win_rate": round(len(wins) / n * 100, 1) if n else 0,
        "breakeven_win_rate": round(100 / (1 + v["min_rr"]), 1),
        "avg_win_r": round(avg_win, 2), "avg_loss_r": round(avg_loss, 2),
        "expectancy_r": round(expectancy, 3),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "return_pct": round((final - START_BALANCE) / START_BALANCE * 100, 2),
        "max_drawdown_pct": round(max_dd, 2), "final_balance": round(final, 2),
        "verdict": verdict, "funnel": funnel, "pairs": pairs,
        "challenge": challenge(trades, v["risk_pct"]),
        "curve": curve, "recent": trades[-40:][::-1],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="use made-up prices")
    ap.add_argument("--days", type=int, default=180, help="days of history to test")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "..", "data", "backtest.json"))
    args = ap.parse_args()

    pairs = sorted({p for v in VERSIONS.values() for p in v["pairs"]})
    data = {}
    for p in pairs:
        print(f"Loading {p} ...", flush=True)
        m5, h1, h4, test_start = oanda.load(p, args.days, demo=args.demo)
        print(f"  {len(m5)} five-minute candles", flush=True)
        data[p] = {"m5": m5, "h1": h1, "h4": h4, "test_start": test_start}

    results = []
    for key, v in VERSIONS.items():
        print(f"Running {v['name']} ...", flush=True)
        res = run_version(key, v, data)
        print(f"  {res['trades']} trades, win rate {res['win_rate']}%, "
              f"expectancy {res['expectancy_r']}R, return {res['return_pct']}%", flush=True)
        results.append(res)

    out = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "mode": "demo" if args.demo else "oanda",
        "days": args.days, "start_balance": START_BALANCE,
        "agents": AGENTS, "versions": results,
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(out, f, indent=1)
    print("Saved", os.path.abspath(args.out))


if __name__ == "__main__":
    main()
