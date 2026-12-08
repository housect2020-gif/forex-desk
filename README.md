# Forex agent desk

A team of agents that tries the forex process from the video on **paper money only**.
Each agent has a What, a How and a Why, and explains every vote it casts.

| Agent | Job |
|---|---|
| Session gate | Only trades inside the New York (or London) window |
| Trend analyst | 4-hour trend: up, down or sideways |
| Zone mapper | Fresh supply and demand zones on the 1-hour chart |
| Candle reader | 5-minute hammer or engulfing signal |
| R:R checker | Places the stop and target, needs 1:3 (1:2 for Aggressive) |
| Position sizer | Lot size from 1% risk |
| Skeptic | Argues against every trade, can veto |
| Trade manager | Exits at the stop or target |
| Auditor | Grades each version, including a prop-firm challenge test |

Three versions run the same agents with different settings: **Strict**, **Balanced** (the video's rules) and **Aggressive**.

## What's in the repo

```
index.html                   the website (GitHub Pages)
config.js                    your Supabase address and public key
data/backtest.json           results the website shows (demo data until the first real run)
agents/team.py               the agents and the three versions
agents/backtest.py           runs the versions on past prices and grades them
agents/oanda.py              downloads prices from your free OANDA practice account
supabase/schema.sql          tables and access rules (run once in Supabase)
.github/workflows/backtest.yml   runs the backtest every Sunday or on demand
.github/workflows/live.yml       runs the live agents every 5 minutes during the sessions
agents/live.py               the live runner
supabase/phase2.sql          tables for live paper trading
```

## Status

- Phase 1: sign-in for you as admin, the agents, the backtest, the money split.
- Phase 2: live agents (`agents/live.py`, every 5 minutes in the sessions) post trade cards you Take or Skip,
  settle them into your paper accounts, and keep an "agents alone" scoreboard.

Nothing here trades real money. Results on past prices don't guarantee future results.

## Run it on your own computer (optional)

```
python agents/backtest.py --demo        # made-up prices, no token needed
OANDA_TOKEN=... python agents/backtest.py   # real prices
python -m http.server                   # then open http://localhost:8000
```
