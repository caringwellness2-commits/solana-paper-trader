#!/usr/bin/env python3
"""Guard: tiny outer watchdog. Every 10 s it checks the supervisor's heartbeat file; if the
loop process is gone or its heartbeat is older than 60 s it (re)starts run_loop.py in its own
session. It also logs box pauses (when its own 10 s sleep took much longer). PAPER only."""
import os, signal, subprocess, sys, time, datetime

BASE = os.path.dirname(os.path.abspath(__file__))
LOGS = os.path.join(BASE, "logs")
HB = os.path.join(LOGS, "loop.heartbeat")
LOOP_PID = os.path.join(LOGS, "loop.pid")
LOG = os.path.join(LOGS, "guard.log")


def log(m):
    with open(LOG, "a") as f:
        f.write(f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {m}\n")


def alive(pid):
    try:
        os.kill(pid, 0)
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"run_loop.py" in f.read()
    except Exception:
        return False


def start_loop():
    out = open(os.path.join(LOGS, "loop.out"), "a")
    p = subprocess.Popen([sys.executable, os.path.join(BASE, "run_loop.py")], cwd=BASE, stdout=out,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    with open(LOOP_PID, "w") as f:
        f.write(str(p.pid))
    with open(HB, "w") as f:
        f.write(str(time.time()))
    return p.pid


def main():
    log(f"guard started pid={os.getpid()} token={'yes' if os.environ.get('GITHUB_TOKEN_PAPER_TRADER') else 'no'}")
    last = time.time()
    while True:
        now = time.time()
        if now - last > 30:
            log(f"box pause detected: guard slept {now-last:.0f}s instead of 10s")
        last = now
        try:
            pid = int(open(LOOP_PID).read().strip()) if os.path.exists(LOOP_PID) else None
        except ValueError:
            pid = None
        try:
            hb_age = now - float(open(HB).read().strip())
        except Exception:
            hb_age = 1e9
        if pid is None or not alive(pid):
            log(f"loop not running (pid {pid}); starting -> pid {start_loop()}")
        elif hb_age > 60:
            log(f"loop heartbeat {hb_age:.0f}s old; restarting pid {pid}")
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except Exception:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            time.sleep(2)
            log(f"started loop pid {start_loop()}")
        time.sleep(10)


if __name__ == "__main__":
    main()
