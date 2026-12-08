"""样例库的断言。

钉两件事：

1. **本体不悬空。** `ontology.v2.json` 里写到的每个物理列，`fixtures/retail.sql` 里必须有。
   这条是补出来的：补之前本体里写着 `dwd_order_di.pay_amount`，而整个仓库没有一张表
   有这一列——文章里「跑一遍数据就能验」没有落点。
2. **坑还在。** 渠道有脏值、预聚合对不上明细、同店不等于全量。三条都靠数说话，不靠注释。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

import bench.retail as R

ROOT = Path(__file__).resolve().parent.parent
ONT = json.loads((ROOT / "fixtures" / "ontology.v2.json").read_text(encoding="utf-8"))

# expr / requires 里的 SQL 词，不是列名
SQL_NOUNS = {"sum", "count", "distinct", "avg", "min", "max",
             "case", "when", "then", "else", "end", "and", "or", "not", "in", "is", "null"}


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"pragma table_info({table})")}


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "retail.db"
    R.build(path)
    conn = sqlite3.connect(path)
    yield conn
    conn.close()


def test_ontology_does_not_point_at_nothing(db):
    tables = {r[0] for r in db.execute("select name from sqlite_master where type = 'table'")}
    computed_from = {e["src"]: e["dst"] for e in ONT["edges"] if e["predicate"] == "computed_from"}
    metrics = {o["name"] for o in ONT["objects"] if o["type"] == "metric"}

    for obj in ONT["objects"]:
        if obj["type"] != "table_object":
            continue
        assert obj["name"] in tables, f"本体声明了 {obj['name']}，库里没有这张表"
        assert obj["fields"]["grain"] in _cols(db, obj["name"]), obj["name"]

    for obj in ONT["objects"]:
        if obj["type"] != "metric" or obj["fields"]["kind"] != "basic":
            continue
        table = computed_from[f"metric:{obj['name']}"].split(":")[1]
        cols = _cols(db, table)
        for text in (obj["fields"]["expr"], obj["fields"].get("requires", "")):
            text = re.sub(r"'[^']*'", " ", text)  # 去掉 'success' 这类字面量
            for token in re.findall(r"[a-z_][a-z0-9_]*", text):
                if token in SQL_NOUNS or token in metrics:
                    continue
                assert token in cols, f"{obj['name']} 指向 {table}.{token}，库里没有这一列"


def test_three_traps_are_real(db):
    q = lambda sql: db.execute(sql).fetchone()[0]

    # 坑一：渠道有脏值。本体声明的取值只有 app / miniapp / h5
    assert q("select count(*) from dwd_order_di where channel = 'APP'") > 0
    assert q("select count(*) from dwd_order_di where channel = 'app'") > 0

    # 坑二：选错表真的产生错数——差得不小，但也不荒谬
    ads = q("select sum(gmv) from ads_store_gmv_1d")
    detail = q("select sum(pay_amount) from dwd_order_di where is_valid = 1")
    assert 0.03 < abs(ads / detail - 1) < 0.15, ads / detail

    # 坑三：同店不是全量。按 expr（只有一个词 gmv）执行出来的是 detail，不是这个数
    same = db.execute(
        R.SAME_STORE_SQL, {"open_by": R.OPEN_BY, "q_end": R.Q_END.isoformat()}
    ).fetchone()[0]
    assert same < detail * 0.85, same / detail


def test_same_seed_same_readings(tmp_path):
    a = R.build(tmp_path / "a.db")
    b = R.build(tmp_path / "b.db")
    assert a == b
