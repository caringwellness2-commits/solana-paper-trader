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
