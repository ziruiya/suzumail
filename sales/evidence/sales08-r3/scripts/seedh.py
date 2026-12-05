"""Quota-state seed/inspect tool for the s08b live stack (host side).

The s08b server uses the SQLite store, which shards kv pairs across
26 tables named a..z with columns (k BLOB PRIMARY KEY, v BLOB).
Send-quota state values are 40 bytes (crates/common/src/send_quota.rs):
  magic 'SQ1\\0' | day_index u32 | day_count u32 | hour_index u32 |
  hour_count u32 | bucket_milli i64 | bucket_ts u64 | refill_rem u32
(all big-endian). Run ONLY while the server container is stopped.
"""
import sqlite3
import struct
import sys
import time

import os
DB = os.environ.get("HOOKS_DB", "/root/s08c/hooks-data/data.db")
FMT = ">4sIIIIqQI"
assert struct.calcsize(FMT) == 40


def shard_tables(conn):
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND length(name)=1 ORDER BY name")]


def quota_rows(conn):
    out = []
    for t in shard_tables(conn):
        if [r[1] for r in conn.execute(f"PRAGMA table_info({t})")] != ["k", "v"]:
            continue
        for key, value in conn.execute(f"SELECT k, v FROM {t}"):
            kb = bytes(key)
            if b"suzu-send-quota" in kb:
                out.append((t, kb, bytes(value)))
    return out


def decode(value):
    magic, di, dc, hi, hc, bm, ts, rem = struct.unpack(FMT, value)
    return {"magic": magic, "day_index": di, "day_count": dc,
            "hour_index": hi, "hour_count": hc, "bucket_milli": bm,
            "bucket_ts": ts, "refill_rem": rem}


def main():
    cmd = sys.argv[1]
    conn = sqlite3.connect(DB)
    if cmd == "tables":
        print("shards:", shard_tables(conn))
        return
    rows = quota_rows(conn)
    if cmd == "dump":
        for t, kb, vb in rows:
            print(f"table={t} key={kb}")
            if b":pending:" in kb:
                import struct as _s
                try:
                    _m, _r, _d, _h = _s.unpack(">4sIII", vb)
                    print("  pending:", {"recipients": _r,
                                         "day_index": _d,
                                         "hour_index": _h})
                except Exception as e:  # noqa: BLE001
                    print("  pending undecodable:", len(vb), e)
                continue
            try:
                print("  state:", decode(vb))
            except Exception as e:  # noqa: BLE001
                print("  undecodable:", len(vb), "bytes", e)
        if not rows:
            print("no quota rows")
        return
    uid = sys.argv[2]
    target = None
    for t, kb, vb in rows:
        if kb.endswith(b":" + uid.encode()) or kb.endswith(uid.encode()):
            target = (t, kb, vb)
    if target is None:
        raise SystemExit(f"no quota row for account {uid}: "
                         f"{[k for _, k, _ in rows]}")
    t, kb, vb = target
    if cmd == "delete":
        conn.execute(f"DELETE FROM {t} WHERE k=?", (kb,))
        conn.commit()
        print("deleted", kb)
        return
    if cmd == "corrupt":
        conn.execute(f"UPDATE {t} SET v=? WHERE k=?", (b"GARBAGE!!", kb))
        conn.commit()
        print("corrupted", kb)
        return
    if cmd == "set":
        st = decode(vb)
        now = int(time.time())
        args = sys.argv[3:]
        flags = {"--stale-hour", "--stale-day", "--fresh-indexes"}
        pairs = []
        i = 0
        while i < len(args):
            if args[i] in flags:
                pairs.append((args[i], "1")); i += 1
            else:
                pairs.append((args[i], args[i + 1])); i += 2
        for k, v in pairs:
            if k == "--day-count":
                st["day_count"] = int(v)
            elif k == "--hour-count":
                st["hour_count"] = int(v)
            elif k == "--bucket-milli":
                st["bucket_milli"] = int(v)
            elif k == "--ts-ago":
                st["bucket_ts"] = now - int(v)
            elif k == "--stale-hour":
                st["hour_index"] = now // 3600 - 1
            elif k == "--stale-day":
                st["day_index"] = now // 86400 - 1
            elif k == "--fresh-indexes":
                st["day_index"] = now // 86400
                st["hour_index"] = now // 3600
            else:
                raise SystemExit(f"unknown arg {k}")
        new = struct.pack(FMT, b"SQ1\0", st["day_index"], st["day_count"],
                          st["hour_index"], st["hour_count"],
                          st["bucket_milli"], st["bucket_ts"],
                          st["refill_rem"])
        conn.execute(f"UPDATE {t} SET v=? WHERE k=?", (new, kb))
        conn.commit()
        print("updated", kb, "->", decode(new))
        return
    raise SystemExit(f"unknown cmd {cmd}")


if __name__ == "__main__":
    main()
