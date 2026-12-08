"""Live paper trading. GitHub Actions runs this every 5 minutes during the sessions.

Each run:
  1. closes the vote window on proposals whose timer ran out (Take / Skip / your default)
  2. checks open trades against the newest candles: stop, target, breakeven
  3. settles finished trades into everyone's paper accounts (and the "agents alone" shadow)
  4. replays the same agents as the backtest over recent candles and posts any fresh signal
     as a new proposal card
  5. optionally emails you about new cards

Needs secrets: OANDA_TOKEN, SUPABASE_URL, SUPABASE_SERVICE_KEY
Optional:      GMAIL_USER, GMAIL_APP_PASSWORD, ALERT_TO, SITE_URL
"""
import json
import os
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import oanda  # noqa: E402
from backtest import run_version  # noqa: E402
from team import NY, SPREAD_PIPS, VERSIONS, pip_size, trend_of, usd_per_quote  # noqa: E402

FRESH_MINUTES = 15          # only post signals this recent (protects against late runs)
REPLAY_DAYS = 10


def ts(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


# --------------------------------------------------------------------- database
class SupabaseDB:
    """Tiny client for the Supabase REST API, using the service key (skips row rules)."""

    def __init__(self, url, key):
        self.base = url.rstrip("/") + "/rest/v1/"
        self.headers = {"apikey": key, "Content-Type": "application/json"}
        if key.startswith("eyJ"):                    # legacy service_role key is a JWT
            self.headers["Authorization"] = "Bearer " + key

    def _req(self, method, table, params=None, body=None, prefer=None):
        url = self.base + table + ("?" + urllib.parse.urlencode(params, safe="(),.:*") if params else "")
        headers = dict(self.headers)
        if prefer:
            headers["Prefer"] = prefer
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(5):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    text = resp.read().decode()
                return json.loads(text) if text else None
            except urllib.error.HTTPError as e:
                detail = e.read().decode()[:300]
                if e.code < 500 or attempt == 4:          # 4xx = our mistake, don't retry
                    raise SystemExit(f"Supabase {method} {table} failed: {e.code} {detail}")
                print(f"Supabase busy ({e.code}), retrying in {2 ** attempt * 3}s ...", flush=True)
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt == 4:
                    raise SystemExit(f"Supabase {method} {table} unreachable: {e}")
                print(f"Supabase unreachable ({e}), retrying ...", flush=True)
            time.sleep(2 ** attempt * 3)              # 3, 6, 12, 24 seconds

    def settings(self):
        return self._req("GET", "forex_settings", {"select": "*"})[0]

    def members(self):
        return self._req("GET", "forex_members", {"select": "*", "status": "eq.approved"})

    def allocations(self):
        return self._req("GET", "forex_allocations", {"select": "*"})

    def accounts(self):
        return self._req("GET", "forex_accounts", {"select": "*"})

    def insert_accounts(self, rows):
        self._req("POST", "forex_accounts", {"on_conflict": "user_id,version"}, rows,
                  prefer="return=minimal,resolution=ignore-duplicates")

    def update_account(self, user_id, version, fields):
        self._req("PATCH", "forex_accounts", {"user_id": f"eq.{user_id}", "version": f"eq.{version}"}, fields)

    def live_proposals(self):
        return self._req("GET", "forex_proposals", {"select": "*", "status": "in.(open,active)"})

    def votes(self, ids):
        if not ids:
            return []
        return self._req("GET", "forex_votes", {"select": "*", "proposal_id": f"in.({','.join(map(str, ids))})"})

    def positions(self, ids):
        if not ids:
            return []
        return self._req("GET", "forex_positions", {"select": "*", "proposal_id": f"in.({','.join(map(str, ids))})"})

    def update_position(self, proposal_id, user_id, fields):
        self._req("PATCH", "forex_positions", {"proposal_id": f"eq.{proposal_id}", "user_id": f"eq.{user_id}"}, fields)

    def update_proposal(self, proposal_id, fields):
        self._req("PATCH", "forex_proposals", {"id": f"eq.{proposal_id}"}, fields)

    def insert_proposal(self, row):
        out = self._req("POST", "forex_proposals", {"on_conflict": "version,pair,entry_time"}, [row],
                        prefer="return=representation,resolution=ignore-duplicates")
        return out[0] if out else None

    def insert_positions(self, rows):
        if rows:
            self._req("POST", "forex_positions", {"on_conflict": "proposal_id,user_id"}, rows,
                      prefer="return=minimal,resolution=ignore-duplicates")

    def upsert_charts(self, rows):
        self._req("POST", "forex_chart", {"on_conflict": "pair"}, rows,
                  prefer="resolution=merge-duplicates,return=minimal")

    def get_state(self, key):
        out = self._req("GET", "forex_runner_state", {"select": "value", "key": f"eq.{key}"})
        return out[0]["value"] if out else None

    def set_state(self, key, value):
        self._req("POST", "forex_runner_state", {"on_conflict": "key"},
                  [{"key": key, "value": value, "updated_at": ts(datetime.now(timezone.utc))}],
                  prefer="resolution=merge-duplicates,return=minimal")


# --------------------------------------------------------------------- the run
def trade_r(p, exit_px):
    """Result in R for a proposal, spread included."""
    up = p["side"] == "buy"
    entry, stop = float(p["entry"]), float(p["stop"])
    risk = abs(entry - stop)
    move = (exit_px - entry) * (1 if up else -1)
    cost = SPREAD_PIPS.get(p["pair"], 1.5) * pip_size(p["pair"])
    return (move - cost) / risk


def check_exit(p, m5):
    """Walk candles since entry. Returns (exit_price, reason, exit_time, breakeven_now)."""
    up = p["side"] == "buy"
    entry, stop, target = float(p["entry"]), float(p["stop"]), float(p["target"])
    risk = abs(entry - stop)
    be = bool(p.get("breakeven"))
    be_r = VERSIONS[p["version"]]["breakeven_r"]
    start = parse_ts(p["entry_time"])
    for c in m5:
        if c.t < start:
            continue
        cur_stop = entry if be else stop
        if (up and c.l <= cur_stop) or (not up and c.h >= cur_stop):
            return cur_stop, ("breakeven" if be else "stop"), c.end, be
        if (up and c.h >= target) or (not up and c.l <= target):
            return target, "target", c.end, be
        if be_r and not be:
            trigger = entry + (1 if up else -1) * be_r * risk
            if (up and c.h >= trigger) or (not up and c.l <= trigger):
                be = True
    return None, None, None, be


def run(db, data, now, log=print):
    settings = db.settings()
    window = int(settings.get("vote_window_minutes") or 5)
    members = {m["user_id"]: m for m in db.members()}
    allocs = [a for a in db.allocations() if a["user_id"] in members]
    accounts = {(a["user_id"], a["version"]): a for a in db.accounts()}

    # 0) give every member accounts for their split, if they don't have any yet
    missing = []
    for a in allocs:
        if (a["user_id"], a["version"]) not in accounts:
            amt = float(members[a["user_id"]]["paper_balance"]) * float(a["pct"]) / 100
            row = {"user_id": a["user_id"], "version": a["version"], "start_balance": amt,
                   "balance": amt, "shadow_balance": amt}
            missing.append(row)
            accounts[(a["user_id"], a["version"])] = row
    if missing:
        db.insert_accounts(missing)
        log(f"Created {len(missing)} paper accounts")

    proposals = db.live_proposals()
    ids = [p["id"] for p in proposals]
    votes = {(v["proposal_id"], v["user_id"]): v["choice"] for v in db.votes(ids)}
    positions = {}
    for pos in db.positions(ids):
        positions.setdefault(pos["proposal_id"], []).append(pos)

    def close_votes(p):
        for pos in positions.get(p["id"], []):
            if pos.get("taken") is None:
                choice = votes.get((p["id"], pos["user_id"]))
                default = members.get(pos["user_id"], {}).get("default_vote", "follow")
                pos["taken"] = (choice == "take") if choice else (default == "follow")
                db.update_position(p["id"], pos["user_id"], {"taken": pos["taken"]})

    closed = 0
    for p in proposals:
        # 1) vote window over -> lock in Take / Skip
        if p["status"] == "open" and parse_ts(p["expires_at"]) <= now:
            close_votes(p)
            db.update_proposal(p["id"], {"status": "active"})
            p["status"] = "active"
        # 2) trade manager
        if p["pair"] not in data:
            continue
        exit_px, reason, exit_time, be = check_exit(p, data[p["pair"]]["m5"])
        if exit_px is None:
            if be and not p.get("breakeven"):
                db.update_proposal(p["id"], {"breakeven": True})
            continue
        close_votes(p)
        r = trade_r(p, exit_px)
        db.update_proposal(p["id"], {"status": "closed", "result_r": round(r, 2), "breakeven": be,
                                     "exit_price": exit_px, "exit_reason": reason, "exit_time": ts(exit_time)})
        # 3) settle into accounts
        for pos in positions.get(p["id"], []):
            pnl = round(r * float(pos["risk_usd"]), 2)
            db.update_position(p["id"], pos["user_id"], {"pnl": pnl})
            acct = accounts.get((pos["user_id"], pos["version"]))
            if acct:
                acct["shadow_balance"] = round(float(acct["shadow_balance"]) + pnl, 2)
                if pos["taken"]:
                    acct["balance"] = round(float(acct["balance"]) + pnl, 2)
                db.update_account(pos["user_id"], pos["version"],
                                  {"balance": acct["balance"], "shadow_balance": acct["shadow_balance"]})
        closed += 1
        log(f"Closed {p['version']} {p['side']} {p['pair']}: {reason}, {r:+.2f}R")

    # 4) look for fresh signals with the same agents as the backtest
    still_live = {(p["version"], p["pair"]) for p in proposals if p["status"] != "closed"}
    last_seen = db.get_state("last_seen") or {}
    new_cards = []
    zones_now = {}
    for key, v in VERSIONS.items():
        signals = []
        subset = {p: data[p] for p in v["pairs"] if p in data}
        run_version(key, v, subset, on_open=lambda pair, tr: signals.append((pair, tr)), live=True,
                    snapshot=zones_now)
        seen = parse_ts(last_seen[key]) if key in last_seen else now - timedelta(minutes=FRESH_MINUTES)
        for pair, tr in signals:
            et = tr["entry_time"]
            if et <= seen or et < now - timedelta(minutes=FRESH_MINUTES) or (key, pair) in still_live:
                continue
            risk = abs(tr["entry"] - tr["stop"])
            conv = usd_per_quote(pair, tr["entry"])
            row = db.insert_proposal({
                "version": key, "pair": pair, "side": tr["side"], "signal": tr["signal"],
                "entry_time": ts(et), "entry": round(tr["entry"], 6), "stop": round(tr["stop"], 6),
                "target": round(tr["target"], 6), "stop_pips": round(tr["stop_pips"], 1),
                "lots_per_100k": round(1000 * v["risk_pct"] / (risk * conv) / 100000, 2),
                "votes": tr["votes"], "status": "open", "expires_at": ts(now + timedelta(minutes=window)),
            })
            if not row:
                continue
            still_live.add((key, pair))
            new_pos = []
            for (uid, ver), acct in accounts.items():
                if ver != key or float(acct["balance"]) <= 0:
                    continue
                risk_usd = round(float(acct["balance"]) * v["risk_pct"] / 100, 2)
                new_pos.append({"proposal_id": row["id"], "user_id": uid, "version": key,
                                "units": round(risk_usd / (risk * conv)), "risk_usd": risk_usd})
            db.insert_positions(new_pos)
            new_cards.append(row)
            log(f"New card: {v['name']} {tr['side']} {pair} @ {tr['entry']:.5f} (stop {tr['stop_pips']:.1f} pips)")
        if signals:
            newest = max(tr["entry_time"] for _, tr in signals)
            if key not in last_seen or newest > parse_ts(last_seen[key]):
                last_seen[key] = ts(newest)
    db.set_state("last_seen", last_seen)
    db.set_state("last_run", {"at": ts(now), "new_cards": len(new_cards), "closed": closed,
                              "open": len(still_live)})
    log(f"Done: {len(new_cards)} new, {closed} closed, {len(still_live)} live")
    save_charts(db, data, zones_now, now, log)
    return new_cards


def chart_payload(pair, d, zones, now):
    """Recent candles, fresh zones and trends for the website's 'What the agents see' chart."""
    dec = 3 if pair.endswith("JPY") else 5
    row = lambda c: [int(c.t.timestamp()), round(c.o, dec), round(c.h, dec), round(c.l, dec), round(c.c, dec)]
    h1 = [c for c in d["h1"] if c.end <= now]
    h4 = [c for c in d["h4"] if c.end <= now]
    t4, why4 = trend_of(h4[-120:], "4h")
    t1, why1 = trend_of(h1[-120:], "1h")
    return {
        "m5": [row(c) for c in d["m5"][-288:]],
        "h1": [row(c) for c in h1[-168:]],
        "zones": [{"kind": z["kind"], "bottom": round(z["bottom"], dec), "top": round(z["top"], dec),
                   "born": int(z["born"].timestamp())} for z in zones],
        "trend4h": t4, "trend4h_why": why4, "trend1h": t1, "trend1h_why": why1,
        "pip": pip_size(pair), "spread_pips": SPREAD_PIPS.get(pair, 1.5), "decimals": dec,
        "at": ts(now),
    }


def save_charts(db, data, zones_now, now, log=print):
    """Optional: a chart problem must never stop the trading agents."""
    try:
        rows = [{"pair": p, "payload": chart_payload(p, d, zones_now.get(p, []), now), "updated_at": ts(now)}
                for p, d in data.items()]
        db.upsert_charts(rows)
        log(f"Saved charts for {len(rows)} pairs")
    except (SystemExit, Exception) as e:  # noqa: BLE001
        log(f"Chart not saved (the agents still ran fine): {e}")


def email_alert(cards):
    user, pw = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    if not (cards and user and pw):
        return
    site = os.environ.get("SITE_URL", "")
    lines = [f"{c['side'].upper()} {c['pair'].replace('_', '/')} ({VERSIONS[c['version']]['name']}) "
             f"entry {c['entry']}, stop {c['stop']}, target {c['target']}" for c in cards]
    msg = EmailMessage()
    msg["Subject"] = f"Forex desk: {len(cards)} new trade card(s) - vote now"
    msg["From"], msg["To"] = user, os.environ.get("ALERT_TO") or user
    msg.set_content("\n".join(lines) + f"\n\nTake or Skip within a few minutes:\n{site}\n")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pw)
        s.send_message(msg)
    print("Email sent")


def report(db, now, stage, message):
    """Save why a run failed (or that it worked), so the check page can explain it."""
    if db is None:
        return
    try:
        db.set_state("last_error", {"at": ts(now), "ok": stage == "ok", "stage": stage, "message": message})
    except (SystemExit, Exception) as e:  # noqa: BLE001 - reporting must never hide the real error
        print(f"(Couldn't save the error report: {e})")


def main():
    now = datetime.now(timezone.utc)
    db, stage = None, "settings"
    try:
        if os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_KEY"):
            db = SupabaseDB(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
        for k in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "OANDA_TOKEN"):
            if not os.environ.get(k):
                raise SystemExit(f"{k} is not set. Add it as a GitHub secret.")
        if now.astimezone(NY).weekday() == 5:
            print("Saturday - market closed.")
        stage = "oanda"
        pairs = sorted({p for v in VERSIONS.values() for p in v["pairs"]})
        data = {}
        for p in pairs:
            m5, h1, h4, test_start = oanda.load(p, REPLAY_DAYS)
            data[p] = {"m5": m5, "h1": h1, "h4": h4, "test_start": test_start}
        stage = "database"
        db.set_state("oanda_ok", {"at": ts(now), "pairs": len(data),
                                  "newest_candle": ts(max(d["m5"][-1].end for d in data.values() if d["m5"]))})
        stage = "agents"
        cards = run(db, data, now)
    except SystemExit as e:
        report(db, now, stage, str(e))
        raise
    except Exception as e:  # noqa: BLE001
        report(db, now, stage, f"{type(e).__name__}: {e}")
        raise
    report(db, now, "ok", None)
    try:
        email_alert(cards)
    except Exception as e:  # noqa: BLE001 - a failed email must not fail the run
        print(f"Email not sent: {e}")


if __name__ == "__main__":
    main()
