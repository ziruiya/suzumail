"""COMM-CAP-01 历史预留修复入口（受控运维 CLI，不开 HTTP 路由）。

用法（sales 容器内，PYTHONPATH 含 backend）：
  python comm_cap01_historical_repair.py --operator <标识> [--apply]
      [--db /data/sales.db] [--allowlist allowlist.json] [--report out.json]

默认 --dry-run（零写入）。生产 --apply 必须带冻结 allowlist
（CAP-D03）：清单外候选、目标变化或证据不匹配即整批停并报告；
逐账户独立事务，部分完成在报告中如实标注 COMPLETE/PARTIAL/ABORTED。

回滚口径（CAP-D04）：dry-run 失败切回原镜像；apply 事务内失败靠
事务回滚；部分已提交优先保留审计、按幂等重跑收敛；资金哈希异常
只停写保全现场送审——本工具不做任何无条件快照覆盖，权威账本
单调追加、永不随快照回退。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.environ.get("SALES_BACKEND_DIR", "/app/backend"))

from sales_api import lifecycle  # noqa: E402
from sales_api.db import connect  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get("SALES_DB_PATH", "/data/sales.db"))
    parser.add_argument("--operator", required=True,
                        help="操作人标识（必填非空，如 comm-cap01-repair-20261210）")
    parser.add_argument("--apply", action="store_true",
                        help="实际写入；缺省为 dry-run（零写入）")
    parser.add_argument("--allowlist", default=None,
                        help="冻结清单 JSON：{\"targets\": [{reservation_id, account_id, "
                             "handover_generation, quota_bytes, deletion_case_id}]}")
    parser.add_argument("--report", default=None, help="报告 JSON 落盘路径")
    args = parser.parse_args(argv)

    if not args.operator.strip():
        print("OPERATOR_MISSING", file=sys.stderr)
        return 1
    allowlist = None
    if args.allowlist:
        data = json.loads(Path(args.allowlist).read_text(encoding="utf-8"))
        allowlist = data["targets"] if isinstance(data, dict) else data
    if args.apply and allowlist is None:
        print("ALLOWLIST_REQUIRED_FOR_APPLY（CAP-D03：生产 apply 必须冻结清单）",
              file=sys.stderr)
        return 1

    conn = connect(args.db)
    try:
        report = lifecycle.repair_handed_over_releases(
            conn, datetime.now(timezone.utc), operator=args.operator,
            dry_run=not args.apply, allowlist=allowlist)
    finally:
        conn.close()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8")
    return 0 if report["status"] in ("DRY_RUN", "COMPLETE") else 2


if __name__ == "__main__":
    raise SystemExit(main())
