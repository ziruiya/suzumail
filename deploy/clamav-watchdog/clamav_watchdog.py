#!/usr/bin/env python3
"""SuzuMail ClamAV watchdog.

Implements the frozen watchdog semantics of p0-determinations-r2
section 4 / p0-determinations-r3 section 4:

  * The watchdog watches the ClamAV deployment that serves the
    realtime milter chain: signature age and the availability of
    clamd / clamav-milter.
  * If signatures are older than 72h, or clamd is unreachable, the
    milter is made unavailable, so the SMTP family (inbound SMTP,
    submission, JMAP submission) hits the existing OnFail Defer path
    and senders get a 4xx temporary failure instead of unscanned
    delivery. The 72h forced deferral is never relaxed.
  * When the condition clears, the milter is restarted automatically
    (auto-reset) and the recovery is logged/alerted.
  * Dead-man's switch: the watchdog writes a heartbeat every cycle.
    An independent checker (--deadman-check, run from a separate
    cron/systemd timer) treats a missing/stale heartbeat as "state
    unknown = unavailable": it makes the milter unavailable and
    alerts. A dead watchdog must never leave a stale signature
    database looking valid forever.
  * The watchdog publishes av-state.json (signature epoch/age/status,
    clamd and milter health, its own heartbeat) into the shared state
    directory. The storage scanner reads it: while signatures are
    stale it registers stored mail as deferred and rescans it with
    priority after recovery.

The watchdog runs on the ClamAV host. Two system adapters are
provided: "docker" (ClamAV in a container, controlled with
docker exec -- the shape used by the SuzuMail test stack and the
UMIDORI remote-ClamAV deployment) and "local" (host-installed
clamd/clamav-milter, commands run directly). Alerts are structured
JSON log lines plus the state file; routing them onward is a
deployment-stage wrapper (see README).

Stdlib only.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

STALE_THRESHOLD_S = 72 * 3600


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Logger:
    def __init__(self, log_path=""):
        self._file = open(log_path, "a", buffering=1) if log_path else None

    def log(self, obj):
        obj = {"ts": now_iso(), **obj}
        line = json.dumps(obj, ensure_ascii=False)
        print(line, flush=True)
        if self._file:
            self._file.write(line + "\n")

    def info(self, event, **kw):
        self.log({"event": event, **kw})

    def alert(self, event, **kw):
        self.log({"level": "ALERT", "event": event, **kw})


def run_cmd(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


# ---------------------------------------------------------------------------
# System adapters
# ---------------------------------------------------------------------------

class DockerSystem:
    """ClamAV in a Docker container on this host."""

    def __init__(self, cfg):
        self.container = cfg["container"]
        self.sock = cfg.get("clamd_sock", "/tmp/clamd.sock")
        self.db_files = cfg.get("clamd_db_files", [
            "/var/lib/clamav/daily.cld", "/var/lib/clamav/daily.cvd",
            "/var/lib/clamav/main.cvd", "/var/lib/clamav/main.cld"])
        self.milter_conf = cfg.get(
            "milter_conf", "/etc/clamav/clamav-milter.conf")

    def _exec(self, *args, timeout=30, detach=False):
        cmd = ["docker", "exec"] + (["-d"] if detach else []) + \
              [self.container] + list(args)
        return run_cmd(cmd, timeout=timeout)

    def clamd_ping(self):
        rc, out = self._exec("clamdscan", "--ping", "1", timeout=20)
        return rc == 0 and "PONG" in out

    def milter_running(self):
        # pgrep alone is not enough: a killed clamav-milter can linger
        # as a zombie (the image's init does not reap it) and pgrep
        # still matches zombies. Require a non-zombie process.
        rc, _ = self._exec(
            "sh", "-c",
            "for p in $(pgrep -x clamav-milter); do "
            "s=$(cut -d' ' -f3 /proc/$p/stat 2>/dev/null); "
            "[ \"$s\" != 'Z' ] && [ -n \"$s\" ] && exit 0; done; exit 1")
        return rc == 0

    def kill_milter(self):
        rc, _ = self._exec("pkill", "-x", "clamav-milter")
        return rc in (0, 1)      # 1 = already gone: goal state reached

    def start_milter(self):
        rc, _ = self._exec("clamav-milter", "-c", self.milter_conf,
                           detach=True)
        return rc == 0

    def sig_epoch(self):
        best = None
        for path in self.db_files:
            rc, out = self._exec("stat", "-c", "%Y", path)
            if rc == 0:
                try:
                    v = int(out.strip())
                    best = v if best is None else max(best, v)
                except ValueError:
                    pass
        return best


class LocalSystem:
    """Host-installed clamd / clamav-milter (systemd or direct)."""

    def __init__(self, cfg):
        self.sock = cfg.get("clamd_sock", "/run/clamav/clamd.sock")
        self.db_files = cfg.get("clamd_db_files", [
            "/var/lib/clamav/daily.cld", "/var/lib/clamav/daily.cvd",
            "/var/lib/clamav/main.cvd", "/var/lib/clamav/main.cld"])
        self.milter_conf = cfg.get(
            "milter_conf", "/etc/clamav/clamav-milter.conf")
        self.stop_cmd = cfg.get("milter_stop_cmd",
                                ["pkill", "-x", "clamav-milter"])
        self.start_cmd = cfg.get("milter_start_cmd",
                                 ["clamav-milter", "-c", self.milter_conf])

    def clamd_ping(self):
        rc, out = run_cmd(["clamdscan", "--ping", "1"], timeout=20)
        return rc == 0 and "PONG" in out

    def milter_running(self):
        rc, out = run_cmd(["pgrep", "-x", "clamav-milter"])
        if rc != 0:
            return False
        for pid in out.split():
            try:
                with open(f"/proc/{pid}/stat") as f:
                    state = f.read().rsplit(")", 1)[1].split()[0]
                if state != "Z":
                    return True
            except OSError:
                return True
        return False

    def kill_milter(self):
        rc, _ = run_cmd(self.stop_cmd)
        return rc in (0, 1)

    def start_milter(self):
        rc, _ = run_cmd(self.start_cmd)
        return rc == 0

    def sig_epoch(self):
        best = None
        for path in self.db_files:
            try:
                v = int(os.stat(path).st_mtime)
                best = v if best is None else max(best, v)
            except OSError:
                pass
        return best


# ---------------------------------------------------------------------------
# Watchdog core (system adapter injected -> selftest uses a fake)
# ---------------------------------------------------------------------------

class Watchdog:
    def __init__(self, cfg, system, logger=None):
        self.cfg = cfg
        self.sys = system
        self.state_dir = cfg["state_dir"]
        os.makedirs(self.state_dir, exist_ok=True)
        self.log = logger or Logger(cfg.get("log_file", ""))
        self.stale_threshold = float(
            cfg.get("stale_threshold_s", STALE_THRESHOLD_S))
        self.state_path = os.path.join(self.state_dir, "av-state.json")
        self.heartbeat_path = os.path.join(self.state_dir,
                                           "watchdog-heartbeat")
        # Gate hold (lib/ops.sh): while a stop-write window is open,
        # backup/restore stop the milter ON PURPOSE. The watchdog
        # must not fight them — it keeps monitoring and publishing
        # state, but performs no kill/start actions. Path defaults to
        # <state_dir>/gate-hold.json (same file gate.sh writes).
        self.gate_hold_path = cfg.get(
            "gate_hold_path",
            os.path.join(self.state_dir, "gate-hold.json"))
        self._blocked = False       # we made the milter unavailable
        self._prev_condition = None

    def gate_hold(self):
        """Gate-hold state, three-valued (GPT P2 review round 2,
        P2-06-R1-R1: state that cannot be read must never be
        treated as 'no hold / AV normal'):

        * file absent -> None (no hold in force);
        * file present and parses with held=true -> the hold dict;
        * file present but UNREADABLE/corrupt -> the sentinel
          {"held": True, "unreadable": True, ...}. The cycle treats
          the sentinel exactly like a hold (no kill/start actions)
          and publishes condition `gate_hold_unreadable`, because
          the conservative reading of 'someone may have closed the
          gate' is to keep hands off the milter until a human
          looks. The old code silently mapped corrupt -> None,
          which let the watchdog restart a deliberately stopped
          milter."""
        if not os.path.exists(self.gate_hold_path):
            return None
        try:
            with open(self.gate_hold_path) as f:
                hold = json.load(f)
            return hold if hold.get("held") else None
        except (OSError, ValueError):
            return {"held": True, "unreadable": True,
                    "held_by": "unknown",
                    "reason": "gate-hold file present but unreadable"}

    def sig_epoch(self):
        override = self.cfg.get("sig_override_file")
        if override and os.path.exists(override):
            try:
                return int(open(override).read().strip())
            except (OSError, ValueError):
                pass
        return self.sys.sig_epoch()

    def cycle(self):
        epoch = self.sig_epoch()
        age = None if epoch is None else time.time() - epoch
        stale = age is not None and age > self.stale_threshold
        clamd_ok = self.sys.clamd_ping()
        milter_ok = self.sys.milter_running()
        if epoch is None:
            sig_status = "unknown"
        elif stale:
            sig_status = "stale"
        else:
            sig_status = "fresh"
        unavailable_needed = stale or not clamd_ok or epoch is None
        alerts = []
        hold = self.gate_hold()
        if hold is not None:
            # Deliberate stop (stop-write window) — or a hold whose
            # state cannot be read, which is treated the same way
            # (hands off) and reported distinctly.
            cond = ("gate_hold_unreadable" if hold.get("unreadable")
                    else "gate_hold")
            if self._prev_condition != cond:
                if hold.get("unreadable"):
                    self.log.alert(
                        "gate_hold_unreadable",
                        detail="gate-hold file exists but cannot be "
                               "parsed; treating as HOLD (no milter "
                               "actions) until an operator inspects it")
                else:
                    self.log.info(
                        "gate_hold_active",
                        held_by=hold.get("held_by"),
                        detail="milter state is operator-controlled; "
                               "watchdog will not kill or start it")
            self._prev_condition = cond
        elif unavailable_needed and milter_ok:
            if self.sys.kill_milter():
                self._blocked = True
                # SIGTERM exit is not instantaneous (and a zombie can
                # linger): poll until the milter is really gone.
                for _ in range(10):
                    milter_ok = self.sys.milter_running()
                    if not milter_ok:
                        break
                    time.sleep(0.5)
                a = ("milter made unavailable: "
                     + ("signatures stale "
                        f"({round(age)}s > {round(self.stale_threshold)}s)"
                        if stale else
                        "clamd unreachable or signature state unknown"))
                alerts.append(a)
                self.log.alert("milter_blocked", detail=a)
        if hold is None and not unavailable_needed and not milter_ok:
            if self.sys.start_milter():
                for _ in range(20):
                    milter_ok = self.sys.milter_running()
                    if milter_ok:
                        break
                    time.sleep(0.5)
                if milter_ok:
                    a = "milter restored (auto-reset)"
                    alerts.append(a)
                    self.log.alert("milter_restored", detail=a)
                    self._blocked = False
        if hold is None and not unavailable_needed and milter_ok:
            # Also covers a milter restored by someone else: the
            # blocked flag must never outlive the actual block.
            self._blocked = False
        condition = ("gate_hold_unreadable"
                     if hold is not None and hold.get("unreadable") else
                     "gate_hold" if hold is not None else
                     "stale" if stale else
                     "clamd_down" if not clamd_ok else
                     "unknown" if epoch is None else "ok")
        if condition != self._prev_condition:
            self.log.info("condition_change", condition=condition,
                          sig_age_s=None if age is None else round(age),
                          clamd_ok=clamd_ok, milter_running=milter_ok)
            self._prev_condition = condition
        state = {
            "updated_at": now_iso(),
            "watchdog_heartbeat": time.time(),
            "sig_epoch": epoch,
            "sig_age_s": None if age is None else round(age),
            "sig_status": sig_status,
            "clamd_ok": clamd_ok,
            "milter_running": milter_ok,
            "milter_blocked_by_watchdog": self._blocked,
            "gate_hold": hold,
            "condition": condition,
            "alerts": alerts,
        }
        with open(self.state_path, "w") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        with open(self.heartbeat_path, "w") as f:
            f.write(str(time.time()))
        return state


def deadman_check(cfg, system, logger=None):
    """Independent dead-man's switch: if the watchdog heartbeat is
    missing or older than deadman_threshold_s, treat the AV state as
    unknown = unavailable: make the milter unavailable and alert.
    Returns True if the watchdog looks alive."""
    log = logger or Logger(cfg.get("log_file", ""))
    state_dir = cfg["state_dir"]
    hb_path = os.path.join(state_dir, "watchdog-heartbeat")
    threshold = float(cfg.get("deadman_threshold_s", 180))
    alive = False
    try:
        hb = float(open(hb_path).read().strip())
        alive = (time.time() - hb) <= threshold
    except (OSError, ValueError):
        alive = False
    if alive:
        return True
    log.alert("deadman_triggered",
              detail="watchdog heartbeat missing/stale; treating AV "
                     "state as unavailable and blocking the milter")
    if system.milter_running():
        system.kill_milter()
        # Poll briefly: SIGTERM exit is not instantaneous, and the
        # state published below must reflect the real end state.
        for _ in range(10):
            if not system.milter_running():
                break
            time.sleep(0.5)
    state_path = os.path.join(state_dir, "av-state.json")
    state = {}
    if os.path.exists(state_path):
        try:
            state = json.load(open(state_path))
        except (OSError, ValueError):
            state = {}
    state.update({"updated_at": now_iso(), "sig_status": "unknown",
                  "condition": "watchdog_dead",
                  "milter_running": system.milter_running(),
                  "deadman_triggered_at": now_iso()})
    with open(state_path, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    return False


def make_system(cfg):
    mode = cfg.get("mode", "docker")
    if mode == "docker":
        return DockerSystem(cfg)
    if mode == "local":
        return LocalSystem(cfg)
    raise ValueError(f"unknown mode {mode!r}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--deadman-check", action="store_true",
                    help="run only the dead-man's switch check and exit "
                         "(exit code 0 = watchdog alive, 3 = triggered)")
    args = ap.parse_args()
    cfg = json.load(open(args.config))
    cfg.setdefault("state_dir", "/var/lib/suzumail-av")
    system = make_system(cfg)
    if args.deadman_check:
        alive = deadman_check(cfg, system)
        sys.exit(0 if alive else 3)
    wd = Watchdog(cfg, system)
    interval = float(cfg.get("check_interval_s", 60))
    while True:
        t0 = time.time()
        try:
            wd.cycle()
        except Exception as e:
            wd.log.alert("watchdog_cycle_failed",
                         error=f"{type(e).__name__}: {e}")
        if args.once:
            return
        time.sleep(max(1.0, interval - (time.time() - t0)))


if __name__ == "__main__":
    main()
