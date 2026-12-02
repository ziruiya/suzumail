"""双法核对（独立手算表）：与价表引擎逐项对账。

本文件的期望值全部是按契约 §C 原始数字（基础价表、特征乘数、租期折扣）
人工算出的字面值，不调用 pricing.py 的任何内部函数，只调用公开 quote()
取引擎结果做对比。任一项不一致即非零退出。

运行：cd sales/backend && PYTHONPATH=. python tests/handcalc.py
"""

from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sales_api.db import connect  # noqa: E402
from sales_api.pricing import quote  # noqa: E402
from sales_api.seed_data import seed_all  # noqa: E402

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)

# (名字, 租期, 期望月租分, 期望总价分) —— 手算依据注在行尾
CASES: list[tuple[str, str, int, int]] = [
    ("739", "month", 4350, 4350),        # 29元×纯数字1.5
    ("520", "month", 8700, 8700),        # 29元×吉利3.0
    ("aaa", "month", 5800, 5800),        # 29元×重复2.0
    ("love", "month", 2850, 2850),       # 19元×词典1.5
    ("1314", "month", 5700, 5700),       # 19元×吉利3.0
    ("520", "quarter", 8700, 24795),     # 8700×3×0.95
    ("520", "half", 8700, 46980),        # 8700×6×0.90
    ("520", "three_year", 8700, 250560), # 8700×36×0.80
    ("zxqvj", "quarter", 990, 2822),     # 990×3×0.95＝2821.5→2822
    ("8", "month", 19900, 19900),        # 1位数字基础价
    ("a", "month", 12900, 12900),        # 1位字母基础价
    ("73", "month", 7900, 7900),         # 2位数字、无乘数
    ("ab", "month", 4900, 4900),         # 2位字母
    ("a1", "month", 3900, 3900),         # 2位混合
    ("88", "month", 15800, 15800),       # 79元×重复2.0
    ("123", "month", 5800, 5800),        # 29元×连续2.0
    ("hello", "month", 1485, 1485),      # 9.9元×词典1.5
    ("739", "quarter", 4350, 12398),     # 4350×3×0.95＝12397.5→12398
    ("love", "three_year", 2850, 82080), # 2850×36×0.80
    ("1212", "month", 3800, 3800),       # 19元×规律2.0
]


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        db_path = Path(td) / "handcalc.db"
        seed_all(db_path, NOW)
        conn = connect(db_path)
        failures = 0
        print(f"{'name':<10} {'term':<11} {'hand_month':>10} {'eng_month':>10} "
              f"{'hand_total':>10} {'eng_total':>10}  result")
        for name, term, hand_month, hand_total in CASES:
            q = quote(conn, name, term, NOW)
            ok = q.monthly_minor == hand_month and q.quoted_amount_minor == hand_total
            if not ok:
                failures += 1
            print(f"{name:<10} {term:<11} {hand_month:>10} {q.monthly_minor:>10} "
                  f"{hand_total:>10} {q.quoted_amount_minor:>10}  "
                  f"{'OK' if ok else 'MISMATCH'}")
        conn.close()
    print(f"\n{len(CASES)} cases, {failures} mismatches")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
