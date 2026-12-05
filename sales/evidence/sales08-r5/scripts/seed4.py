"""Quota-state inspect tool for the s08d live stack (host side).

Read-only dump of every suzu-send-quota row in the SQLite store
(state / pending journal v1+v2 / committed fact), decoding each
layout from crates/common/src/send_quota.rs. Run against the hooks
store (HOOKS_DB) or the main store (MAIN_DB).
"""
import os
import sqlite3
import struct
import sys

DB = os.environ.get("SEED_DB", "/root/s08d/hooks-data/data.db")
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


def decode_state(value):
    magic, di, dc, hi, hc, bm, ts, rem = struct.unpack(FMT, value)
    return {"magic": magic, "day_index": di, "day_count": dc,
            "hour_index": hi, "hour_count": hc, "bucket_milli": bm,
            "bucket_ts": ts, "refill_rem": rem}


def decode_pending(value):
    if len(value) == 24 and value[:4] == b"SQJ2":
        _m, r, d, h, ts = struct.unpack(">4sIIIQ", value)
        return {"recipients": r, "day_index": d, "hour_index": h,
                "created_ts": ts, "layout": "v2"}
    if len(value) == 16 and value[:4] == b"SQJ1":
        _m, r, d, h = struct.unpack(">4sIII", value)
        return {"recipients": r, "day_index": d, "hour_index": h,
                "created_ts": 0, "layout": "v1"}
    return None


def decode_committed(value):
    if len(value) == 12 and value[:4] == b"SQC1":
        (ts,) = struct.unpack(">Q", value[4:12])
        return {"committed_ts": ts}
    return None


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "dump"
    conn = sqlite3.connect(DB)
    rows = quota_rows(conn)
    if cmd == "dump":
        for t, kb, vb in rows:
            print(f"table={t} key={kb}")
            if b":pending:" in kb:
                decoded = decode_pending(vb)
                if decoded is not None:
                    print("  pending:", decoded)
                else:
                    print("  pending undecodable:", len(vb))
                continue
            if b":committed:" in kb:
                decoded = decode_committed(vb)
                if decoded is not None:
                    print("  committed:", decoded)
                else:
                    print("  committed undecodable:", len(vb))
                continue
            try:
                print("  state:", decode_state(vb))
            except Exception as e:  # noqa: BLE001
                print("  undecodable:", len(vb), "bytes", e)
        if not rows:
            print("no quota rows")
        return
    raise SystemExit(f"unknown cmd {cmd}")


if __name__ == "__main__":
    main()
