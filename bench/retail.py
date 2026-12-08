"""零售样例库：一个读者能真跑的小库。

    python -m bench.retail /tmp/retail.db

为什么不用 TPC-DS：那边的列名是 `c_customer_sk`、`ss_ticket_number`，读者看不出
「同店」「渠道」这些词落在哪一列上。这里的表名、列名就是文章里出现的那些。

**造它不是为了考自己。** 造数据的人知道答案，所以它不能当外键推断的答案键
（见 `docs/IDEAS.md` I-001 的补注）。它只干两件事：核本体里写的列在不在、
跑一句 SQL 看两条数一不一样。

三个坑是故意埋的，都有断言盯着（`tests/test_retail.py`）：

1. `channel` 里有 `'APP'`——本体声明的取值只有 app / miniapp / h5；
2. `ads_store_gmv_1d` 含运费、不含前置仓，和明细对不上，但差得不多；
3. 「同店」没有列，只能从 `dim_store` 的三个条件推：线下、开业满 13 个月、统计期内未闭店。
"""

from __future__ import annotations

import random
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

DDL = Path(__file__).resolve().parent.parent / "fixtures" / "retail.sql"

Q_START, Q_END = date(2026, 1, 1), date(2026, 3, 31)
OPEN_BY = "2025-02-28"      # 统计期末倒推 13 个月；同店「开业满 13 个月」的界
CLOSED_ON = "2025-12-15"    # 统计期中途闭店——统计期内不可比，不算同店
SHIPPING = 6.0              # 预聚合表里的运费，明细没有

CITIES = [
    ("上海", "华东"), ("杭州", "华东"), ("南京", "华东"), ("苏州", "华东"),
    ("宁波", "华东"), ("广州", "华南"), ("深圳", "华南"),
    ("北京", "华北"), ("天津", "华北"),
]
CHANNELS = [("app", 45), ("miniapp", 30), ("h5", 22), ("APP", 3)]
REFUND_STATUS = [("success", 70), ("partial", 15), ("applying", 10), ("rejected", 5)]


def _day(rng: random.Random, a: date, b: date) -> str:
    return (a + timedelta(days=rng.randint(0, (b - a).days))).isoformat()


def _pick(rng: random.Random, table: list[tuple[str, int]]) -> str:
    x = rng.random() * sum(w for _, w in table)
    for value, weight in table:
        x -= weight
        if x < 0:
            return value
    return table[-1][0]


def _stores(rng: random.Random) -> list[tuple]:
    """200 家店，四类。同店集合只认第一类。"""
    rows: list[tuple] = []

    def add(lo: date, hi: date, store_type: str, close: str | None = None) -> None:
        n = len(rows) + 1
        city, region = CITIES[rng.randrange(len(CITIES))]
        rows.append((f"S{n:04d}", f"{city}{n:03d}店", city, region, store_type,
                     _day(rng, lo, hi), close))

    for _ in range(130):    # 老店：线下、开业满 13 个月、未闭店
        add(date(2021, 1, 1), date(2023, 11, 30), "线下")
    for _ in range(50):     # 新店：开业不满 13 个月
        add(date(2025, 7, 1), date(2026, 2, 1), "线下")
    for _ in range(20):     # 统计期内闭店
        add(date(2021, 1, 1), date(2022, 12, 31), "线下", CLOSED_ON)
    for _ in range(15):     # 前置仓：不是「线下门店」
        add(date(2022, 1, 1), date(2023, 11, 30), "前置仓")
    return rows


def build(path: str | Path, seed: int = 7) -> dict:
    """建库并返回一组能直接进文章的读数。同 seed 两次结果逐位相同。"""
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.executescript(DDL.read_text(encoding="utf-8"))
    rng = random.Random(seed)

    stores = _stores(rng)
    conn.executemany("insert into dim_store values (?,?,?,?,?,?,?)", stores)

    orders, refunds, ads = [], [], {}
    seq = 0
    for store_id, _, _, _, store_type, _, _ in stores:
        for _ in range(rng.randint(30, 90)):
            seq += 1
            valid = 0 if rng.random() < 0.04 else 1
            dt = _day(rng, Q_START, Q_END)
            amount = round(rng.uniform(30, 900), 2)
            orders.append((f"O{seq:08d}", store_id, dt, _pick(rng, CHANNELS), amount, valid))
            if valid and store_type != "前置仓":
                key = f"{store_id}|{dt}"
                ads[key] = ads.get(key, 0.0) + amount + SHIPPING
            if rng.random() < 0.08:
                refunds.append((f"R{seq:08d}", f"O{seq:08d}",
                                _day(rng, Q_START, date(2026, 4, 15)),
                                round(amount * rng.uniform(0.3, 1.0), 2),
                                _pick(rng, REFUND_STATUS)))

    conn.executemany("insert into dwd_order_di values (?,?,?,?,?,?)", orders)
    conn.executemany("insert into dwd_refund_di values (?,?,?,?,?)", refunds)
    conn.executemany(
        "insert into ads_store_gmv_1d values (?,?,?)",
        [(k.split("|")[0], k.split("|")[1], round(v, 2)) for k, v in ads.items()],
    )
    conn.commit()

    stats = summary(conn)
    conn.close()
    return stats


SAME_STORE_SQL = """
select coalesce(sum(o.pay_amount), 0)
  from dwd_order_di o
  join dim_store s using (store_id)
 where o.is_valid = 1
   and s.store_type = '线下'
   and s.open_date <= :open_by
   and (s.close_date is null or s.close_date > :q_end)
"""


def summary(conn: sqlite3.Connection) -> dict:
    one = lambda sql, **kw: conn.execute(sql, kw).fetchone()[0]
    stats = {
        "stores": one("select count(*) from dim_store"),
        "orders": one("select count(*) from dwd_order_di"),
        "refunds": one("select count(*) from dwd_refund_di"),
        "ads_rows": one("select count(*) from ads_store_gmv_1d"),
        # 全量 GMV：本体里 gmv 的 expr，就是这一句
        "gmv": one("select sum(pay_amount) from dwd_order_di where is_valid = 1"),
        # 真实同店：三个条件都在 dim_store，一个都不在本体的字段里
        "same_store_gmv": one(SAME_STORE_SQL, open_by=OPEN_BY, q_end=Q_END.isoformat()),
        # 预聚合合计：选错表就落在这个数上
        "ads_gmv": one("select sum(gmv) from ads_store_gmv_1d"),
        # 脏值：本体声明的取值里没有 'APP'
        "channel_app": one("select count(*) from dwd_order_di where channel = 'app'"),
        "channel_APP": one("select count(*) from dwd_order_di where channel = 'APP'"),
    }
    stats["same_share"] = stats["same_store_gmv"] / stats["gmv"]
    stats["ads_gap"] = stats["ads_gmv"] / stats["gmv"] - 1
    return stats


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else Path("retail.db")
    s = build(path)
    print(f"零售样例库：{path}")
    print(f"  dim_store {s['stores']} 行 / dwd_order_di {s['orders']} 行 / "
          f"dwd_refund_di {s['refunds']} 行 / ads_store_gmv_1d {s['ads_rows']} 行\n")
    print(f"  全量 GMV（明细，is_valid=1）      {s['gmv']:>14,.2f}")
    print(f"  真同店 GMV（三个条件在 dim_store）{s['same_store_gmv']:>14,.2f}"
          f"   = 全量的 {s['same_share']:.1%}")
    print(f"  预聚合合计                       {s['ads_gmv']:>14,.2f}"
          f"   = 明细 {s['ads_gap']:+.1%}")
    print(f"\n  channel: 'app' {s['channel_app']} 行，'APP' {s['channel_APP']} 行"
          f"  ← 按 channel in ('app') 切会漏掉后面这批")
    print("\n本体里 same_store_gmv 的 expr 只有 \"gmv\" 一个词，")
    print("所以按 expr 执行出来的是第一行那个数，不是第二行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
