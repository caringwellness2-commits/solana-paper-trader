#!/usr/bin/env python3
"""Supervisor: runs each job as its own subprocess on its own interval.
A job that is still running when its next slot comes is SKIPPED (never overlaps);
a job exceeding its timeout is killed. One failure never kills the loop. PAPER trading only.

Intervals (tuned from measured runtimes, see NOTES.md):
  trader    every 10 s  (~0.2-0.5 s; 2 DexScreener calls/run -> ~12 req/min of the 300/min pair limit)
  publisher every 15 s  (~0.5-2 s; commits only when state.json changed AND no Pages build is
                          queued/building, so each Pages build completes; ~1 commit per ~45-60 s,
                          well under GitHub's 500 content-writes/hour secondary limit)
  sniper    every 5 s   (~0.3 s; pump.fun newest coins + GeckoTerminal/DexScreener new lists, research -> sniper_signals.json)
  recorder  every 60 s  (~0.5 s; snapshots every discovered token to data/*.jsonl for the tuner)
  tuner     every 45 min (walk-forward replay of recorded snapshots -> strategy.json)
  scout     every 30 s  (~0.5 s warm, up to ~15 s with fresh RugCheck calls; 4 req/run on the
                          60/min profile/boost endpoints -> 8 req/min)
"""
import os, subprocess, sys, time, datetime, traceback

BASE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(BASE, "logs", "loop.log")
PY = sys.executable
JOBS = {  # name: (interval_s, timeout_s)
    "trader": (10, 30),
    "publisher": (15, 90),
    "scout": (30, 120),
    "recorder": (60, 50),
    "sniper": (5, 20),
    "tuner": (2700, 900),
    "shadow": (20, 40),   # strategy-lab shadow sleeves (separate virtual ledgers)
}
if os.environ.get("GITHUB_ACTIONS") == "true":
    JOBS["persist"] = (1800, 300)  # commit bot/data + strategy to the repo every 30 min
HEARTBEAT = os.path.join(BASE, "logs", "loop.heartbeat")
TICK = 0.5


def log(m):
    with open(LOG, "a") as f:
        f.write(f"{datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {m}\n")


def main():
    log(f"loop started pid={os.getpid()} token={'yes' if os.environ.get('GITHUB_TOKEN_PAPER_TRADER') else 'no'} "
        f"intervals={ {k: v[0] for k, v in JOBS.items()} }")
    procs, started, last = {}, {}, {k: 0.0 for k in JOBS}
    stats = {k: [] for k in JOBS}
    last_stats = time.time()
    if "persist" in JOBS:
        last["persist"] = time.time()  # first persist after 30 min, not at start
    while True:
        try:
            now = time.time()
            for name, (interval, timeout) in JOBS.items():
                p = procs.get(name)
                if p is not None:
                    rc = p.poll()
                    if rc is not None:
                        dur = now - started[name]
                        stats[name].append(dur)
                        if rc != 0:
                            log(f"{name} exit={rc} {dur:.1f}s")
                        procs[name] = None
                    elif now - started[name] > timeout:
                        p.kill(); p.wait(5)
                        log(f"{name} TIMEOUT after {timeout}s (killed)"); procs[name] = None
                if now - last[name] >= interval:
                    if procs.get(name) is not None:
                        log(f"{name} still running at its next slot: skipped (no overlap)")
                        last[name] = now
                        continue
                    last[name] = started[name] = now
                    out = open(os.path.join(BASE, "logs", f"{name}.out"), "a")
                    procs[name] = subprocess.Popen([PY, os.path.join(BASE, f"{name}.py")], cwd=BASE,
                                                   stdout=out, stderr=subprocess.STDOUT)
                    out.close()
            if now - last_stats >= 300:  # 5-min runtime summary
                parts = []
                for k, v in stats.items():
                    if v:
                        parts.append(f"{k}: runs={len(v)} avg={sum(v)/len(v):.2f}s max={max(v):.2f}s")
                log("runtime summary (5 min) " + "; ".join(parts))
                stats = {k: [] for k in JOBS}
                last_stats = now
        except Exception:
            log("loop error: " + traceback.format_exc().replace("\n", " | "))
        try:
            with open(HEARTBEAT, "w") as hb:
                hb.write(str(time.time()))
        except Exception:
            pass
        time.sleep(TICK)


if __name__ == "__main__":
    main()
