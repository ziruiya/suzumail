#!/usr/bin/env python3
"""Selftest for clamav_watchdog.py with a fake system adapter.

Covers the frozen watchdog semantics:
  healthy + fresh          -> no action, state published, heartbeat set
  signatures stale (>72h)  -> milter killed, state 'stale'
  recovery                 -> milter auto-restarted
  clamd down               -> milter killed
  dead-man's switch        -> stale heartbeat triggers milter kill +
                              state 'watchdog_dead'; fresh heartbeat
                              leaves everything alone

Run: python3 selftest.py   (exit 0 = all pass)
"""

import importlib.util
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "clamav_watchdog", os.path.join(HERE, "clamav_watchdog.py"))
cw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cw)

FAILURES = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name +
          (f"  {extra}" if extra and not cond else ""))
    if not cond:
        FAILURES.append(name)


class FakeSystem:
    def __init__(self):
        self.clamd_ok = True
        self.milter = True
        self.epoch = time.time()
        self.kills = 0
        self.starts = 0

    def clamd_ping(self):
        return self.clamd_ok

    def milter_running(self):
        return self.milter

    def kill_milter(self):
        self.kills += 1
        self.milter = False
        return True

    def start_milter(self):
        self.starts += 1
        self.milter = True
        return True

    def sig_epoch(self):
        return self.epoch


class QuietLogger:
    def __init__(self):
        self.alerts = []

    def info(self, event, **kw):
        pass

    def alert(self, event, **kw):
        self.alerts.append(event)


def main():
    tmp = tempfile.mkdtemp(prefix="watchdog-selftest-")
    cfg = {"state_dir": tmp, "stale_threshold_s": 72 * 3600,
           "deadman_threshold_s": 180}
    fake = FakeSystem()
    log = QuietLogger()
    wd = cw.Watchdog(cfg, fake, logger=log)

    st = wd.cycle()
    check("healthy: milter untouched", fake.milter and fake.kills == 0)
    check("healthy: state fresh/ok",
          st["sig_status"] == "fresh" and st["condition"] == "ok")
    check("heartbeat written",
          os.path.exists(os.path.join(tmp, "watchdog-heartbeat")))
    saved = json.load(open(os.path.join(tmp, "av-state.json")))
    check("av-state.json published for the scanner",
          saved["sig_status"] == "fresh"
          and saved["watchdog_heartbeat"] > 0)

    fake.epoch = time.time() - 73 * 3600
    st = wd.cycle()
    check("stale: milter killed", not fake.milter and fake.kills == 1)
    check("stale: state reports stale", st["sig_status"] == "stale")
    check("stale: blocked flag set",
          st["milter_blocked_by_watchdog"] is True)
    wd.cycle()
    check("stale: no repeated kill", fake.kills == 1)

    fake.epoch = time.time()
    st = wd.cycle()
    check("recovery: milter auto-restarted",
          fake.milter and fake.starts == 1)
    check("recovery: blocked flag cleared",
          st["milter_blocked_by_watchdog"] is False)

    fake.clamd_ok = False
    st = wd.cycle()
    check("clamd down: milter killed", not fake.milter
          and st["condition"] == "clamd_down")
    fake.clamd_ok = True
    wd.cycle()
    check("clamd back: milter restored", fake.milter)

    # Blocked flag must not outlive the block: if the milter comes
    # back by external action while the watchdog was not looking,
    # the next healthy cycle clears the flag.
    fake.epoch = time.time() - 73 * 3600
    wd.cycle()
    check("stale again: blocked flag set",
          wd._blocked is True and not fake.milter)
    fake.milter = True            # external restore
    fake.epoch = time.time()      # and signatures fresh again
    st = wd.cycle()
    check("external restore: blocked flag cleared",
          st["milter_blocked_by_watchdog"] is False and fake.milter)

    # Dead-man's switch: fresh heartbeat -> alive, nothing happens.
    kills_before = fake.kills
    alive = cw.deadman_check(cfg, fake, logger=log)
    check("deadman: fresh heartbeat = alive, no action",
          alive and fake.kills == kills_before and fake.milter)

    # Stale heartbeat -> triggered: milter killed, state rewritten.
    with open(os.path.join(tmp, "watchdog-heartbeat"), "w") as f:
        f.write(str(time.time() - 10000))
    alive = cw.deadman_check(cfg, fake, logger=log)
    check("deadman: stale heartbeat triggers", not alive)
    check("deadman: milter made unavailable", not fake.milter)
    saved = json.load(open(os.path.join(tmp, "av-state.json")))
    check("deadman: state says watchdog_dead / unknown",
          saved["condition"] == "watchdog_dead"
          and saved["sig_status"] == "unknown")
    check("deadman: alert logged", "deadman_triggered" in log.alerts)

    print()
    if FAILURES:
        print(f"SELFTEST FAILED: {FAILURES}")
        return 1
    print("SELFTEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
