#!/usr/bin/env python3
"""GitHub Actions only: persists bot data between runs by committing it to the repo
(bot/data/*, bot/strategy.json, bot/candidates.json, bot/sniper_signals.json). Finished hourly
snapshot files are gzipped first. No secrets are ever written. The published root state.json is
updated separately by publisher.py (contents API); bot/state.json (working copy) is ignored."""
import glob, gzip, os, shutil, subprocess, sys, time, datetime

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
LOG = os.path.join(BASE, "logs", "persist.log")


def log(m):
    with open(LOG, "a") as f:
        f.write(f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {m}\n")
    print(m, flush=True)


def git(*a, check=True):
    r = subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, timeout=120)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(a)}: {r.stderr.strip()[:300]}")
    return r


def main():
    cur = f"snapshots-{datetime.datetime.now(datetime.timezone.utc):%Y%m%d%H}.jsonl"
    for fn in glob.glob(os.path.join(BASE, "data", "snapshots-*.jsonl")):
        if os.path.basename(fn) != cur:
            with open(fn, "rb") as src, gzip.open(fn + ".gz", "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.remove(fn)
    git("config", "user.name", "paper-trader-bot")
    git("config", "user.email", "paper-trader-bot@users.noreply.github.com")
    paths = ["bot/data", "bot/strategy.json", "bot/candidates.json", "bot/sniper_signals.json"]
    git("add", "-A", "--", *[p for p in paths if os.path.exists(os.path.join(ROOT, p))])
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        log("nothing to persist"); return 0
    git("commit", "-q", "-m", "Persist paper-trader data (bot/data, strategy)")
    for i in range(4):
        # root state.json is changed remotely by publisher.py; we never edit it locally
        git("checkout", "--", "state.json", check=False)
        pr = git("pull", "-q", "--rebase", "-X", "theirs", "origin", "main", check=False)
        ps = git("push", "-q", "origin", "HEAD:main", check=False)
        if ps.returncode == 0:
            log("persisted data commit"); return 0
        time.sleep(5 + 5 * i)
    log("persist push failed after retries: " + ps.stderr.strip()[:200])
    return 1


if __name__ == "__main__":
    sys.exit(main())
