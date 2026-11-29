"""签字：谁能写、写在哪一级、签完留下什么。

这一组测试钉的是 SPEC §4.4 的三条边界：提案只读、签字必须有名字、签字是字段级的。
"""

import json
import sqlite3
from pathlib import Path

import pytest

from ontology_builder import seal, store

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "ontology.v2.json"


def _db(tmp_path) -> sqlite3.Connection:
    conn = store.connect(tmp_path / "o.db")
    store.init(conn)
    store.commit(conn, store.state_from_json(FIXTURE), note="import", at="2026-11-29T10:00:00")
    return conn


def _propose_alias(conn, value, op="append"):
    return store.add_candidate(
        conn,
        "field",
        {"object": "metric:same_store_gmv", "field": "aliases", "op": op, "value": value},
        "human_judgement",
    )


def _field(conn, vid, oid, name):
    return store.load(conn, vid)["objects"][tuple(oid.split(":"))]["fields"][name]


# ---------------------------------------------------------------- 提案只读


def test_propose_writes_nothing(tmp_path):
    conn = _db(tmp_path)
    cid = _propose_alias(conn, ["同店销售额"])
    before = conn.execute("SELECT count(*) AS c FROM version").fetchone()["c"]
    plan = seal.propose(conn, [cid])
    after = conn.execute("SELECT count(*) AS c FROM version").fetchone()["c"]
    assert before == after
    assert plan.changes, "预览得说得出来会改什么"
    assert conn.execute(
        "SELECT state FROM candidate WHERE id = ?", (cid,)
    ).fetchone()["state"] == "pending"


def test_propose_and_sign_agree(tmp_path):
    """预览和落地走同一份代码，所以预览说的就是签完的样子。"""
    conn = _db(tmp_path)
    cid = _propose_alias(conn, ["同店销售额"])
    plan = seal.propose(conn, [cid])
    vid, _, _ = seal.sign(conn, [cid], by="aiops", at="2026-11-29T11:00:00")
    after = store.load(conn, vid)
    assert sorted(plan.state["objects"]) == sorted(after["objects"])
    assert plan.state["objects"][("metric", "same_store_gmv")]["fields"]["aliases"]["value"] == (
        after["objects"][("metric", "same_store_gmv")]["fields"]["aliases"]["value"]
    )


# ---------------------------------------------------------------- 三道门


def test_sign_without_a_name_is_refused(tmp_path):
    conn = _db(tmp_path)
    cid = _propose_alias(conn, ["同店销售额"])
    with pytest.raises(seal.SealError, match="签字必须有名字"):
        seal.sign(conn, [cid], by="   ")


def test_sign_refuses_exempt_candidates(tmp_path):
    conn = _db(tmp_path)
    cid = store.add_candidate(
        conn, "grain", {"table": "dwd_order_di", "columns": ["order_id"]}, "ddl_pk"
    )
    assert store.candidates_by_ids(conn, [cid])[0]["route"] == "exempt"
    with pytest.raises(seal.SealError, match="apply"):
        seal.sign(conn, [cid], by="aiops")


def test_apply_refuses_signed_candidates(tmp_path):
    conn = _db(tmp_path)
    cid = _propose_alias(conn, ["同店销售额"])
    with pytest.raises(seal.SealError, match="sign"):
        seal.apply(conn, [cid])


def test_candidate_cannot_be_landed_twice(tmp_path):
    conn = _db(tmp_path)
    cid = _propose_alias(conn, ["同店销售额"])
    seal.sign(conn, [cid], by="aiops")
    with pytest.raises(seal.SealError, match="已经落地过"):
        seal.sign(conn, [cid], by="aiops")


def test_missing_candidate_id_is_an_error(tmp_path):
    conn = _db(tmp_path)
    with pytest.raises(store.StoreError, match="不存在"):
        seal.propose(conn, [999])


# ---------------------------------------------------------------- 签到哪一级


def test_signature_is_field_level(tmp_path):
    """签一条别名，不等于签了这个指标的口径。"""
    conn = _db(tmp_path)
    cid = _propose_alias(conn, ["同店销售额"])
    vid, created, _ = seal.sign(conn, [cid], by="aiops", at="2026-11-29T11:00:00")
    assert created
    assert _field(conn, vid, "metric:same_store_gmv", "aliases")["by"] == "aiops"
    assert _field(conn, vid, "metric:same_store_gmv", "expr")["by"] is None
    assert _field(conn, vid, "metric:same_store_gmv", "scope")["by"] is None


def test_append_keeps_what_was_there(tmp_path):
    conn = _db(tmp_path)
    cid = _propose_alias(conn, ["同店销售额"])
    vid, _, _ = seal.sign(conn, [cid], by="aiops")
    aliases = _field(conn, vid, "metric:same_store_gmv", "aliases")["value"]
    assert aliases == ["同店成交额", "同店增长", "同店销售额"]


def test_set_replaces_as_a_whole(tmp_path):
    conn = _db(tmp_path)
    cid = _propose_alias(conn, ["同店销售额"], op="set")
    vid, _, _ = seal.sign(conn, [cid], by="aiops")
    assert _field(conn, vid, "metric:same_store_gmv", "aliases")["value"] == ["同店销售额"]


# ---------------------------------------------------------------- 只签字也出新版本


def test_signing_the_same_value_still_makes_a_version(tmp_path):
    """值一个没改，只是多了一个签字人——这也得是一版。

    content_hash 覆盖签字信息，所以「谁认了这个数」变了就是内容变了。
    """
    conn = _db(tmp_path)
    v1 = store.current_version(conn)
    gmv_expr = _field(conn, v1, "metric:gmv", "expr")["value"]
    assert _field(conn, v1, "metric:gmv", "expr")["by"] is None

    cid = store.add_candidate(
        conn,
        "field",
        {"object": "metric:gmv", "field": "expr", "value": gmv_expr},
        "human_judgement",
    )
    vid, created, _ = seal.sign(conn, [cid], by="aiops")
    assert created and vid == v1 + 1
    assert _field(conn, vid, "metric:gmv", "expr")["value"] == gmv_expr
    assert _field(conn, vid, "metric:gmv", "expr")["by"] == "aiops"

    d = seal.diff(store.load(conn, v1), store.load(conn, vid))
    assert d["fields_changed"] == []
    assert [r["field"] for r in d["fields_signed"]] == ["expr"]


# ---------------------------------------------------------------- 免批落地


def test_apply_leaves_no_signer_and_shows_up_as_placed(tmp_path):
    conn = _db(tmp_path)
    cid = store.add_candidate(
        conn, "grain", {"table": "dwd_order_di", "columns": ["order_id"]}, "ddl_pk"
    )
    vid, created, _ = seal.apply(conn, [cid])
    assert created
    assert _field(conn, vid, "table_object:dwd_order_di", "grain")["by"] is None

    out = tmp_path / "out.json"
    store.export(conn, out, vid)
    raw = json.loads(out.read_text(encoding="utf-8"))
    item = next(o for o in raw["objects"] if o["name"] == "dwd_order_di")
    assert item["placed"]["grain"]["rule"] == "ddl_pk"
    assert item["placed"]["grain"]["candidate"] == cid
    assert "confirmed" not in item or "grain" not in item.get("confirmed", {})


def test_placed_survives_export_and_import(tmp_path):
    conn = _db(tmp_path)
    cid = store.add_candidate(
        conn, "grain", {"table": "dwd_order_di", "columns": ["order_id"]}, "ddl_pk"
    )
    vid, _, _ = seal.apply(conn, [cid])
    out = tmp_path / "out.json"
    store.export(conn, out, vid)

    back = store.state_from_dict(json.loads(out.read_text(encoding="utf-8")))
    f = back["objects"][("table_object", "dwd_order_di")]["fields"]["grain"]
    assert f["by"] is None
    assert f["source"]["rule"] == "ddl_pk"


# ---------------------------------------------------------------- 拒绝静默


def test_field_on_a_missing_object_is_refused(tmp_path):
    conn = _db(tmp_path)
    cid = store.add_candidate(
        conn,
        "field",
        {"object": "metric:nope", "field": "aliases", "value": ["x"]},
        "human_judgement",
    )
    with pytest.raises(seal.SealError, match="先签一条 object"):
        seal.sign(conn, [cid], by="aiops")


def test_semantic_edge_is_refused(tmp_path):
    """边没有签字位，所以语义边这一版签不了。宁可不做，不写没人签的边。"""
    conn = _db(tmp_path)
    cid = store.add_candidate(
        conn,
        "foreign_key",
        {
            "table": "dwd_order_di",
            "column": "channel",
            "ref_table": "dim_store",
            "ref_column": "store_id",
            "predicate": "inputs",  # 语义层
        },
        "data_containment",
    )
    with pytest.raises(seal.SealError, match="边还没有签字位"):
        seal.sign(conn, [cid], by="aiops")


def test_predicate_name_as_field_is_refused(tmp_path):
    """`inputs` 这类名字既是字段又是边。只签字段、边不动，同一句话就有两个值。"""
    conn = _db(tmp_path)
    cid = store.add_candidate(
        conn,
        "field",
        {
            "object": "metric:same_store_gmv",
            "field": "inputs",
            "op": "append",
            "value": ["metric:order_cnt"],
        },
        "human_judgement",
    )
    with pytest.raises(seal.SealError, match="是谓词名"):
        seal.sign(conn, [cid], by="aiops")
    # 拒了就是拒了，库和候选状态都不许动
    st = store.load(conn)
    assert st["objects"][("metric", "same_store_gmv")]["fields"]["inputs"]["value"] == [
        "metric:gmv"
    ]
    assert [c for c in store.candidates(conn) if c["id"] == cid][0]["state"] == "pending"


def test_unknown_object_type_is_refused(tmp_path):
    conn = _db(tmp_path)
    cid = store.add_candidate(
        conn, "object", {"type": "metirc", "name": "gmv"}, "ddl_table", route="sign"
    )
    with pytest.raises(seal.SealError, match="受控词表"):
        seal.sign(conn, [cid], by="aiops")


# ---------------------------------------------------------------- 提案者不影响判定


def test_origin_does_not_change_route(tmp_path):
    conn = _db(tmp_path)
    payload = {"table": "dwd_order_di", "columns": ["order_id"]}
    a = store.add_candidate(conn, "grain", payload, "ddl_pk", origin="probe")
    b = store.add_candidate(conn, "grain", payload, "ddl_pk", origin="human")
    routes = [c["route"] for c in store.candidates_by_ids(conn, [a, b])]
    assert routes == ["exempt", "exempt"]
