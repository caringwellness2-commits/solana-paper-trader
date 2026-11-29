#!/usr/bin/env python3
"""Publisher: if paper-trader/state.json changed since last publish, PUT it byte-for-byte
unchanged to state.json at the repo root (main). Never edits its contents.
Waits while a GitHub Pages build is queued/building, because a new push cancels the
in-progress build and with frequent pushes Pages would never finish deploying."""
import hashlib, os, sys, traceback, datetime
from gh import put_file, put_files, token, pages_build_busy, request_pages_build

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE, "state.json")
MARK = os.path.join(BASE, "logs", "publisher_last_hash.txt")
LOG = os.path.join(BASE, "logs", "publisher.log")
SHAF = os.path.join(BASE, "logs", "publisher_blob_sha.txt")


def log(m):
    with open(LOG, "a") as f:
        f.write(f"{datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {m}\n")
    print(m, flush=True)


def main():
    if not token():
        log("no token yet (GITHUB_TOKEN_PAPER_TRADER not set); skipping publish")  # logged each run
        return 0
    try:
        data = open(STATE, "rb").read()
    except FileNotFoundError:
        log("state.json not found; nothing to publish")
        return 0
    h = hashlib.sha256(data).hexdigest()
    last = open(MARK).read().strip() if os.path.exists(MARK) else ""
    if h == last:
        return 0  # unchanged; nothing to publish (not logged to keep the log small)
    if pages_build_busy():
        return 0  # a Pages build is in progress; pushing now would cancel it. Retry next slot.
    blob = open(SHAF).read().strip() if os.path.exists(SHAF) else None
    sig = None
    try:
        import live_signals
        sig = live_signals.write()
    except Exception:
        log("live_signals build failed: " + traceback.format_exc().replace("\n", " | "))
    if sig is not None:
        try:
            commit, blobs = put_files({"state.json": data, "live_signals.json": sig},
                                      "Update paper-trading state.json and live_signals.json")
            blob = blobs.get("state.json")
        except Exception:
            log("multi-file publish failed, falling back to state.json only: "
                + traceback.format_exc().replace("\n", " | "))
            commit, blob = put_file("state.json", data, "Update paper-trading state.json", known_sha=None)
    else:
        commit, blob = put_file("state.json", data, "Update paper-trading state.json", known_sha=blob)
    with open(MARK, "w") as f:
        f.write(h)
    with open(SHAF, "w") as f:
        f.write(blob or "")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        request_pages_build()  # GITHUB_TOKEN commits don't trigger Pages builds by themselves
    log(f"published state.json ({len(data)} bytes, sha256 {h[:12]}) commit {commit}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("publish failed: " + traceback.format_exc().replace("\n", " | "))
        sys.exit(1)
