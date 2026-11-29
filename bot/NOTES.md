# Solana meme coin PAPER trader (box-local, 24/7 while the box is up)
Paper trading only. No wallets/keys/exchanges/real money. Data: DexScreener + RugCheck public APIs,
plus GeckoTerminal public pool lists (discovery only, no key). Never invents prices.
Repo: caringwellness2-commits/solana-paper-trader (main). Only index.html and state.json are ever written.
Site: https://caringwellness2-commits.github.io/solana-paper-trader/

## Restart everything (also after the box is replaced): ONE command
    cd /workspace/paper-trader && ./start.sh
(run it from a shell that has GITHUB_TOKEN_PAPER_TRADER; or put `export GITHUB_TOKEN_PAPER_TRADER=...` in
secrets.env, chmod 600, which start.sh sources). Idempotent. Stop: ./stop.sh. Full restart: ./stop.sh && ./start.sh
Check: logs/guard.log, logs/loop.log (token=yes), state.json "heartbeat".

## Process tree
guard.py (nohup/setsid; checks logs/loop.heartbeat every 10 s; restarts run_loop.py if dead or heartbeat > 60 s;
logs box pauses) -> run_loop.py (writes heartbeat every 0.5 s; each job is a fresh subprocess, skipped not
overlapped if still running, killed on timeout; 5-min runtime summary in logs/loop.log):
| worker | interval | timeout | job |
|---|---|---|---|
| trader.py | 10 s | 30 s | sole writer of state.json; live prices; strategy_lib rules |
| publisher.py | 15 s | 90 s | pushes state.json byte-for-byte if changed and no Pages build in progress; 3 tries on sha conflicts |
| scout.py | 30 s | 120 s | universe + safety filters -> candidates.json (all passing, by 1h volume) |
| recorder.py | 60 s | 50 s | live snapshots of every discovered token (liq >= $10k, age <= 30 d, plus anything recorded in the last 6 h) -> data/snapshots-YYYYMMDD.jsonl (7 days kept) |
| sniper.py | 5 s | 20 s | newest coins (pump.fun public API + GeckoTerminal new_pools every ~30 s + DexScreener profiles every ~15 s), automated research -> sniper_signals.json; detection latency logged to data/sniper_detections.jsonl |
| tuner.py | 45 min | 15 min | walk-forward replay of recorded snapshots -> strategy.json |
Rate budget: DexScreener profile/boost 8/min (limit 60), pair/token/search ~40-60/min (limit 300);
GeckoTerminal 3 lists x 2/min = 6/min (limit ~30); RugCheck 2 concurrent, <= 12 new reports per scout run,
10-min cache, backoff on 429/5xx; GitHub ~1 commit per 45-60 s.

## Staleness: root cause and fix (2026-11-28)
Root cause: the box itself pauses for minutes at a time (VM suspended: no process runs, logs show 3-6 min
holes, trader ran 8-15 times per 5 min instead of 30). Nothing on the box can run during a pause. Secondary:
pushing faster than a Pages build (~32 s) cancels builds. Fixes: guard + heartbeat self-healing, publisher
waits for Pages builds, dashboard reads freshest of Pages and raw GitHub copies, badge Live < 3 min /
Delayed 3-10 min / Stale > 10 min. True 24/7 during box pauses would need an always-on host.

## Strategy: flow-survivor v1 (strategy_lib.py; defaults from research, tuner may adjust a small grid)
- Universe: pair age 2 h-30 d, liquidity >= $40k, 1h volume >= $30k. Safety: no RugCheck danger, mint+freeze
  revoked, top-10 ex-LP < 30%.
- Entry (live): 5m volume pace >= 1.5x 1h average, 5m buy share >= 58%, >= 25 5m txns, 5m change +1..+15%,
  1h change > -10%; rank by acceleration.
- Size 25% of equity, max 3 open, min 0.06 SOL (fixed 0.002 SOL/side makes small orders expensive).
- Exits: stop -15%, sell 50% at +35%, trailing 15% after +25%, time stop 45 min if within +-8%, exit if
  liquidity < $5k or drains > 40% since entry. Cooldown 2 h per mint. Floor: no buys below 0.15 SOL equity.
  At 50 SOL: log GOAL REACHED, stop buying, keep managing open positions.
- Tuner grid: accel_min {1.2,1.5,2.0}, buy_ratio_min {.55,.58,.62}, stop {-10,-15,-20}, trail {.10,.15,.25},
  time stop {30,60}. Needs >= 60 recorded timesteps and >= 30 train trades; adopts only if out-of-sample
  (last 30%) expectancy >= defaults. Evidence in strategy.json.

## Sleeves (added 2026-11-28 22:05 Manila; NEVER pause, per user: only warnings)
Trader executes all sleeves (still the sole writer of state.json). Sniper + scalper together <= 20% of equity
(cost basis); min position 0.035 SOL; if 20% of equity is below that, one 0.035 SOL sleeve position is still
allowed. Positions/trades carry "strategy": main | sniper | scalper; per-sleeve stats in state.json "sleeves";
tuner writes sleeves_review in strategy.json. Warnings (no pause): daily realized loss >= 30% of the cap;
negative expectancy (and lower bound) after >= 30 trades.
- sniper: max 1 open. Buys a pair <= 30 min old only if research passes: liq >= $12k, >= 30 5m txns with >= 60%
  buys, 5m change -5..+40%, >= 1 social/website on DexScreener, RugCheck no danger, mint+freeze revoked, top-10
  ex-LP < 30%, creator < 5%, LP locked >= 90% (when reported), insider graph <= 30. Signal valid 120 s; bought at
  the live price. Exits on price move from entry: SL -25%, sell half at +60%, trail 25% after +40%, time stop 30 min
  within +-10%, liquidity < $5k or drained 40%.
- scalper: max 1 open. Shortlisted tokens with liq >= $100k, 5m pace >= 2x, >= 60% buys, >= 40 txns, rising, and
  the realized 5m move >= round-trip cost (2x0.002 SOL + 2x1% fee + 2x slippage) + 2%. TP = that, SL = 0.6x,
  time stop 10 min. At today's small sizes round trip is ~14%, so it rarely fires (honest by design).
- Main strategy floor 0.15 SOL stays for main only; sleeves keep trading at minimum size below it.

## Research sources (read 2026-11-28)
- pumpdata.fun 2025 stats: 0.80% of pump.fun tokens graduated in 2025. https://pumpdata.fun/stats/2025
- CoinGecko Research: 68.7% of pump.fun tokens die on launch day; 4.6% survive 90+ days.
  https://www.coingecko.com/research/publications/average-lifespan-of-pumpfun-tokens
- Entermind summary of Solidus Labs/Chainalysis: ~98.6% of pump.fun tokens fall below $1k liquidity.
  https://entermind.io/blog/pump-fun-rug-pulls
- ArrowAlgo 1,411-launch paper study: mean -31% at 1 h after 30-min entry; 416 strategies, none significantly
  positive out-of-sample. https://arrowalgo.com/solana-memecoin-trading/
- Timothy trading research: every exit grid lost after costs. https://timothymycompc.github.io/trading.html
- Swaphunt 2,380 tokens: best trailing config +0.3%/trade, ~zero; runners peak hours later.
  https://swaphunt.dev/research/solana-memecoin-null-result
- Parasol 17,723 paper trades: volume-climax + buy ratio > 0.58 the only positive entry; trailing-stop exits made
  all profit; don't treat post-pump sell pressure as a rug. https://parasol.so/blog/paper-trading-retrospective
- Launchtape: stops fill worse than set (-20% filled ~-24%). https://launchtape.io/solana-memecoin-backtesting-data
- DEFADE 2026: 99.7% of rugs pass mint/freeze checks; bundled wallets are the main signal.
  https://defade.org/blog/state-of-solana-rugs-2026
- SolRugDetector (arXiv 2603.24625): freeze abuse, liquidity withdrawal, pump-and-dump patterns.
Honest takeaway: published evidence says short-term meme coin strategies rarely beat costs; 0.5 -> 50 SOL is a
100x target that is very unlikely. The bot trades selectively and keeps measuring.

## 2026-11-29 — strategy v2 + GitHub Actions move (pending one permission)
- Strategy "flow-structure v2" (strategy_lib.py): universe 20 min–30 d, liq >= $25k, vol1h >= $20k, top10 < 30%;
  entry = flow (accel/buy-ratio/txns) AND chart.trend_ok AND social ok; exits borrowed from the sniper:
  stop -18%, sell half at +40%, 20% trailing stop after +30%, 40-min flat time stop, liquidity drain/emergency exits.
- chart.py: VWAP, distance from high, higher lows, breakout, volume confirmation, extension caps (data/series.json, GeckoTerminal OHLCV fallback).
- social.py: links from DexScreener + pump.fun metadata; website reachable, recycled links, single-tweet X link,
  description length, serial creator. X account age = "unavailable (no free public endpoint)". The user's X account is never used.
- Scalper v2: chart breakout + volume + above VWAP, and expected move >= round-trip cost + 2%.
- Tuner: replays real recorded snapshots without lookahead; backtest numbers are labelled BACKTEST, never live.
- Actions: actions/paper-trader.yml (cron */5 + dispatch, concurrency, ~5h45m run, persist.py commits bot/data, self-chains).
  Push was REJECTED: PAT lacks the Workflows permission. After adding it run ./push_workflow.sh — it pushes the
  workflow, dispatches, waits for a run in progress, then touches MOVED_TO_ACTIONS and stops the box.
- Box fallback (only if Actions is down): rm MOVED_TO_ACTIONS; ./start.sh   (or FORCE_BOX=1 ./start.sh)

## 2026-11-29 06:03 AM Manila — Actions is live
- Workflow pushed: commit a068ee002d on main (`.github/workflows/paper-trader.yml`).
- First run (workflow_dispatch): https://github.com/caringwellness2-commits/solana-paper-trader/actions/runs/46194184079
  started 2026-11-28T21:57:25Z (5:57:25 AM Manila time). Author of state.json commits is github-actions[bot].
- Box workers stopped; `/workspace/paper-trader/MOVED_TO_ACTIONS` blocks `./start.sh`.
  Fallback only if Actions is down: `cd /workspace/paper-trader && FORCE_BOX=1 ./start.sh` (or `rm MOVED_TO_ACTIONS && ./start.sh`).
- After adding the Workflows permission, `./push_workflow.sh` was run once and succeeded (dispatch HTTP 204).
- Self-chain: the job's final step is `gh workflow run paper-trader.yml --ref main` with the in-workflow GITHUB_TOKEN and `permissions: actions: write`.
  Official docs (2022-09-08 changelog and "Triggering a workflow from a workflow") say workflow_dispatch from GITHUB_TOKEN always starts a run.
  Cron `*/5` is the fallback if that step fails (`|| true`). Concurrency group `paper-trader` keeps one running + at most one queued.
- Pages: live site stays in sync (~40s–2 min lag). Each state commit currently kicks off a twin Pages build (one errors instantly, one succeeds). The site still advances; no action required unless lag grows past a few minutes.

## 2026-11-29 ~06:30 AM Manila — data source switched to GeckoTerminal; strategy lab live
DexScreener has been REMOVED from all code (user decision). Data now:
- GeckoTerminal public API (gt.py) for prices (native SOL price), liquidity (reserve_in_usd), volume
  and txn counts (m5/m15/m30/h1/h6/h24), price change, pool age, trending/new/top pools, token info
  (websites, X/Telegram handles, description, holder count) and 1-minute OHLCV.
- pump.fun public API: new-coin detection + metadata links. RugCheck: safety. Website checks unchanged.
- One shared budget across all processes: 10 calls/min, >= 5.5 s apart (24/min and 12/min still drew HTTP 429 on ~1 in 3 calls from the shared GitHub runner IP), file-locked
  sliding window in logs/gt_bucket.json. Priorities: 0 open positions (whole budget), 1 entries/sniper
  (keeps 4 spare), 2 discovery/recorder/charts/social (keeps 9 spare). HTTP 429 -> every bot backs off
  15 s doubling to 120 s. Batched endpoints only (/pools/multi, /tokens/multi?include=top_pools, 30 per call).
  Shared pool cache data/gt_pools.json; token->top pool map data/gt_token_pool.json.
- Refresh rates: open positions (main + shadow) every ~20 s (one call covers 30 pools); entry candidates
  reuse pool data <= 45-60 s old; recorder snapshots up to 90 tokens/min (tracked first); scout fetches one
  discovery list per 30 s (rotating 6 lists; universe kept 2 h in data/universe.json); sniper new_pools every
  ~30 s and its focus coins every 15 s. GeckoTerminal's CDN caches ~60 s, so prices can lag up to ~1 min.
- Budget status is published in state.json lab.gt_budget and shown on the site.

Strategy lab (lab_strategies.py, lab/backtest.py, lab/fetch_history.py, shadow.py, lab_sleeves.json):
- 11 entry rules x 120 exit plans, backtested on real data only (own snapshots + GeckoTerminal 1-min
  OHLCV for 280 pools), honest costs, exits at bar close, 70/30 time split + 4-fold walk-forward.
- 13 shadow sleeves trade live on Actions, each with its own virtual 0.5 SOL ledger (lab_state.json,
  embedded in state.json["lab"], restored from the published state after a run hand-off).
- Promotion rule: >= 30 live closed trades, 95% lower bound of avg P&L > 0 after costs, avg P&L and win rate
  >= main's. Flagged "promotable" on the site; promotion into the main portfolio is a manual code change.
- Re-run backtest: cd /workspace/paper-trader && python3 lab/fetch_history.py && python3 lab/backtest.py

## 2026-11-29 ~06:50 AM Manila — research-driven validation (lab v3)
Input: /workspace/research/solana-memecoin-patterns.md (18 sourced findings). Applied:
- Pre-registration: lab/preregistration.json (sleeves, exits, promotion test, file hashes) written before live trades.
- Backtest: held-out last 20% of signals never used for any choice; Bonferroni threshold 0.05/#rules on held-out
  p-values; mean without the 10 best trades; entries fill 1 bar (~60 s) after the signal; exits only in minutes with
  trades (sellability); positions skipped if > 2% of pool liquidity (fills capped by depth); take-profits capped at TP.
- Controls: ctrl_postmig_dip (published -15.7%/trade; our replication -9.8% held-out), baseline_age30 (buy every pool at
  30 min, hold 1 h; own real-time snapshots -65..-71%/trade), control_any (random token). Controls are never promoted.
- Survivor bias: OHLCV pools from trending/top-volume lists survived by construction; OHLCV_REC (pools our recorder picked)
  and SNAP (real-time snapshots) are the honest datasets.
- Sniper sleeves exclude instant graduations (< 5 s coin->pool), serial deployers (>= 3 launches/24 h) and use distinct-wallet
  buy share (GeckoTerminal buyers/sellers). Bundled-launch (31+ buyers in first 10 s) and SOL-weighted buy ratio need
  per-trade data beyond the free budget: recorded as unavailable, not guessed.
- Result: no rule is significant after correction; best walk-forward rule (dip_reclaim) is negative on the held-out period.


## 2026-11-29 ~07:10 AM Manila — lab v4 (avoid filters, catalog, official fees, fill delay)
Input: `/workspace/research/why-memecoins-run.md`, locked `/workspace/research/test-rules.md`.
Existing v3 sleeve ledgers were kept (not silently reset). New sleeves start fresh. Main portfolio history is unchanged.

Avoid filters (top-10 non-pool holders >= 65%, creator with a prior rug, copycat name/ticker rank >= 2):
applied to existing non-control sleeves except `snipe_loose` (unfiltered comparison).
`snipe_safe_quick` is filtered. Controls stay unfiltered. Official A vs A+ measurement is
`h2h_sniper_live` (unfiltered, as-live sniper) vs `h2h_sniper_filtered` (same + three avoids).
`h2h_skip_fresh` is Rule B (universe cut only, not the three A+ avoids).

New pre-registered sleeves (thresholds frozen, no tuning):
- H2H-A / H2H-A+ / H2H-B: 0.322 SOL ledgers (live equity at v4 start), 12% / 0.04–0.07 SOL, max 1, live-sniper exits, halt at 25% / −0.05 SOL day / 0.20 floor.
- C-MIG, C-DIP40, C-AGE30, C-RAND: unfiltered negative controls, 0.50 SOL ledger, fixed 0.04 SOL, published exits (E-HOLD60 / E-BRACKET / E-STD).
- R01–R12: lab sizing and E-STD, only the cut named in the row (R11 is the one allowed combo and includes the three avoids).

Fees (pump.fun docs/fees, updated 16 Nov 2026), applied to main and every sleeve:
1.25%/side on the bonding curve and on PumpSwap below 420 SOL market cap; official stepwise
schedule above that (1.00% from 4,420 SOL, then lower); 1.25% if market cap is unknown;
plus 0.002 SOL/side and max(1%, AMM impact).

Fills never use the decision-instant price. Default 2 s landing delay (FILL_DELAY_S), fill at the
first later real trade or at the first later snapshot in which the pool traded. No trade within
~60 s skips the entry; exits wait and are marked delayed (failed if liquidity is pulled or there
are no trades in the window). PumpPortal / PumpDev were not added (user has not approved that feed).
Each fill logs pool liquidity USD, price_age_s of the price used, fill delay, and for sells
whether the fill was full, partial, or failed (with reason).

Entry logs (R01–R12 fields): holder count, top-10 share (RugCheck official, GT fallback),
dev holding from GeckoTerminal token info (fetched once per mint, cached 30 min, priority 2),
RugCheck risk/insider flags, graduation/migration time from pump.fun (not PumpPortal).
Creator past-rug is logged only when already in our rug log or a cached RugCheck report; otherwise null.

The site leaderboard compares dip_reclaim_big with its tight twin and with C-DIP40.
Buyer-velocity snapshots (GT buyers / unique_traders at m5/m15/m30) and market regime
(launches/hour bucket) are logged from this version; they cannot be back-filled.
No DexScreener. Promotion still requires 30 live unique-mint trades, Bonferroni over
non-control sleeves, drop-top-trades mean > 0, and beating main. Controls are never promoted.

## Lab v5 (29 Nov 2026, Asia/Manila) — live feeds, snipe_liq20, retire tight sleeves

Live data (paper only; no wallets, no DexScreener, no all-pump.fun firehose):

- Launches: PumpDev `subscribeNewToken` (anonymous; uses `PUMPDEV_API_KEY` when that secret is set, auth per connection, key never logged). This was the faster and more complete free launch feed in the 29 Nov tests (198 vs 29 PumpPortal keyless launches, ~365 ms earlier).
- Migrations: PumpPortal `subscribeMigration` as a cross-check/dedupe (one connection; PumpPortal ban rules respected: never a connection per token, ≤200 sub messages/s, ≤5,000 addresses/message).
- Prices for **open positions and pending fills only**: Solana `accountSubscribe` at `processed` commitment on the mint's bonding-curve account and, after migration, the PumpSwap vault token accounts. Price is decoded from reserves (never invented). `HELIUS_API_KEY` if present, otherwise the public mainnet websocket within its limits. Never `logsSubscribe` the pump program.
- GeckoTerminal and Jupiter Price v3 are **backup only** (reconnect snapshots and when the account feed is down). Jupiter marks are not used as official 2s fills.
- PumpDev `subscribeNewToken` uses `PUMPDEV_API_KEY` when that secret is set (auth per connection, key never logged; launches are unmetered). `subscribeTokenTrade` is used only for open positions and pending fills, at most 25 live subscriptions, and is counted against the 50k trade-msgs/month free-plan cap (logged in `data/pumpdev_usage.json` and `state.json` feeds.pumpdev; trade subs pause at 45k to leave headroom). Without a key, token trades are not used (anonymous quota is 1k/month/IP). Helius `accountSubscribe` remains the main price source for open positions.
- One websocket per service, reconnect with 1–30 s exponential backoff and ±25% jitter, honour Retry-After, PumpDev silence watchdog 60 s. On account-feed reconnect, take an HTTP reserve snapshot plus a Jupiter snapshot so stops are not missed during the gap.
- `feed_go_live_at` is recorded once in `state.json` when the first live event arrives. Every trade is tagged `feed_era` (`poll` before go-live, `live_feed` after) and `data_source` so sleeves can be evaluated on live-feed trades only. Existing history is back-filled as `poll`.

Also in this version (existing ledgers and the main portfolio are not reset):

- New shadow sleeve `snipe_liq20`: identical to the live sniper (`h2h_sniper_live`) except `liq_min` $20,000. Unfiltered, same frozen 12%/0.04–0.07 sizing, ledger 0.322 SOL. Control = `h2h_sniper_live` at $12,000. Pass after 30+ entries each: fewer liquidity-pull exits and a higher mean net per entry. Pre-registered 2026-11-29.
- `dip_reclaim_tight` and `brk60_tight` are retired: no new entries, records kept, marked retired on the leaderboard.
- Trade logs include signal time, launch/creation time, decision time, fill time, entry and exit price, stop level, exit reason, fees, plus the fill fields already added (liq, price age, sell result).
- `actions_run.sh` traps SIGTERM and always publishes+persists; a Save state workflow step also runs before chaining so cancelled runs do not lose data. `run_loop.py` honours `DEADLINE_S` and shuts down the feeds process cleanly.

The lab backtester now uses the same official pump.fun fee function as live trading (it had been a flat 1%). Fills also log `market_cap_sol`, `fee_rate` and `pool_type` (bonding curve / canonical PumpSwap / other; non-canonical is 1.25%) so a fee below 1.25% can be checked against the 420 SOL market-cap threshold. Each trade records `feeds_up` at entry and exit, and splits launch-to-fill into `detection_s`, `gate_wait_s` and `fill_delay_s`. `state.json` feeds carry connected/disconnected windows, duration and uptime percentage per feed. Backtest series and events are sorted by (timestamp, mint, pool) so the 70/30 and held-out cuts are deterministic.

Promotion and official fees are unchanged. Official fills still wait `FILL_DELAY_S` (2 s) and never use the decision-instant price.
