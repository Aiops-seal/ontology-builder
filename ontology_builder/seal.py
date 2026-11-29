"""提案、签字、变更清单。

这个模块回答一个问题：**一版本体是怎么被签出来的。**

三条边界，改之前先读 SPEC §4.4：

1. **`propose` 只读。** 它把候选应用到内存里的副本上，算出「签下去会变成什么样」。
   它跟 `sign` 走的是同一个函数，所以预览不可能跟落地不一致——如果预览另写一遍，
   它迟早会走岔，而走岔的时候没人知道。
2. **`sign` 是唯一的人签入口，且必须带签字人。** 免批的候选不走这里：它们由
   `apply` 落地，`confirmed_by` 留空。两道门分开不是洁癖——合起来就等于「免批的
   也能被人重签一次」，那这条白名单就没意义了。
3. **签字是字段级的。** `confirmed_by` 挂在 field 行上，不挂在对象上。签一条别名
   不等于签了它的口径。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field as dc_field
from typing import Any

from . import store
from .route import basis_of
from .route import basis_of

ROUTE_SIGN = "sign"
ROUTE_EXEMPT = "exempt"

# 落地顺序：先有对象，才有它的字段和它出发的边。
_KIND_ORDER = {"object": 0, "field": 1, "grain": 2, "foreign_key": 3}


class SealError(store.StoreError):
    """签不动。每条都要说清下一步该做什么。"""


_MISSING = object()


@dataclass
class Change:
    action: str  # add_object / set_field / add_edge
    object_id: str
    field: str | None = None
    before: Any = None
    after: Any = None
    candidate: int = 0
    overwritten_by: str | None = None  # 覆盖了谁签的值，格式 "aiops@2026-11-27"
    by: str | None = None  # 谁签的；None = 走白名单落地


@dataclass
class Plan:
    """一次签字的预览。`state` 是签完之后的完整状态，不落盘。"""

    version_id: int | None
    state: dict[str, Any]
    changes: list[Change] = dc_field(default_factory=list)
    ids: list[int] = dc_field(default_factory=list)

    def overwrites(self) -> list[Change]:
        return [c for c in self.changes if c.overwritten_by]


# ---------------------------------------------------------------- 应用候选


def _require_object(state: dict[str, Any], oid: str) -> dict[str, Any]:
    otype, sep, name = oid.partition(":")
    if sep != ":" or not otype or not name:
        raise SealError(f"{oid!r} 不是 '类型:名字' 的形式")
    body = state["objects"].get((otype, name))
    if body is None:
        raise SealError(
            f"本体里没有 {oid}。要写它的字段，得先签一条 object 候选把它建出来——"
            "字段挂在对象上，不能凭空落一个"
        )
    return body


def _set_field(
    state: dict[str, Any],
    cand: dict[str, Any],
    oid: str,
    fname: str,
    value: Any,
    *,
    by: str | None,
    at: str,
    source: dict[str, Any],
) -> Change:
    body = _require_object(state, oid)
    cur = body["fields"].get(fname)
    before = cur["value"] if cur else _MISSING
    overwritten = None
    if cur and cur.get("by") and before != value:
        # 覆盖一个已签的值不是错误——签字这个动作本身就是批准。但预览必须把它喊出来，
        # 否则「谁把别人签过的东西改了」只能事后翻版本。
        overwritten = f"{cur['by']}@{cur.get('at') or '?'}"

    if value == before and cur is not None:
        # 值没变，只补签字。
        body["fields"][fname] = {**cur, "by": by, "at": at if by else None, "source": source}
    else:
        body["fields"][fname] = {
            "value": value,
            "by": by,
            "at": at if by else None,
            "source": source,
        }
    return Change(
        action="set_field",
        object_id=oid,
        field=fname,
        before=None if before is _MISSING else before,
        after=value,
        candidate=cand["id"],
        overwritten_by=overwritten,
        by=by,
    )


def _apply_one(
    state: dict[str, Any], cand: dict[str, Any], by: str | None, at: str
) -> list[Change]:
    kind = cand["kind"]
    p = cand["payload"]
    source = {
        "candidate": cand["id"],
        "route": cand["route"],
        "rule": cand["evidence_form"],
    }

    if kind == "object":
        otype, name = p.get("type"), p.get("name")
        if otype not in store.OBJECT_TYPES:
            raise SealError(
                f"候选 #{cand['id']} 的对象类型 {otype!r} 不在 "
                f"{list(store.OBJECT_TYPES)} 里。类型是受控词表，不是一个自由字符串"
            )
        key = (otype, name)
        if key in state["objects"]:
            return []
        state["objects"][key] = {"fields": {}}
        return [Change("add_object", f"{otype}:{name}", candidate=cand["id"])]

    if kind == "field":
        oid, fname = p.get("object"), p.get("field")
        if not (oid and fname):
            raise SealError(f"候选 #{cand['id']} 的 payload 缺 object 或 field")
        if fname in store.SEED_PREDICATES:
            # `inputs` 这类名字在两个地方各存一份：对象上的字段、edge 表里的边。
            # 只签字段，边不动，导出物里同一句话就有两个值——所以字段这条路直接封掉，
            # 要走就走 foreign_key 那条（那边会检查层，语义边本来也签不了）。
            raise SealError(
                f"候选 #{cand['id']} 要写 {oid}.{fname}，但 {fname!r} 是谓词名："
                "它是边上的一句话，不是字段。改边请用 kind=foreign_key / grain，"
                "不要写成字段——同一句话存两处，签一处另一处不动"
            )
        value = p.get("value")
        op = p.get("op", "set")
        if op == "append":
            cur = _require_object(state, oid)["fields"].get(fname)
            base = cur["value"] if cur else []
            if not isinstance(base, list) or not isinstance(value, list):
                raise SealError(
                    f"候选 #{cand['id']} 要 append，但 {oid}.{fname} 不是数组。"
                    "append 只对列表字段有意义，别的用 set"
                )
            value = base + [v for v in value if v not in base]
        elif op != "set":
            raise SealError(f"候选 #{cand['id']} 的 op={op!r}，只认 set / append")
        return [
            _set_field(state, cand, oid, fname, value, by=by, at=at, source=source)
        ]

    if kind == "grain":
        table, columns = p.get("table"), p.get("columns")
        if not table or not columns:
            raise SealError(f"候选 #{cand['id']} 的 payload 缺 table 或 columns")
        return [
            _set_field(
                state, cand, f"table_object:{table}", "grain", columns,
                by=by, at=at, source=source,
            )
        ]

    if kind == "foreign_key":
        table, ref = p.get("table"), p.get("ref_table")
        pred = p.get("predicate")
        if not (table and ref and pred):
            raise SealError(f"候选 #{cand['id']} 的 payload 缺 table / ref_table / predicate")
        layer = (store.SEED_PREDICATES.get(pred) or {}).get("layer")
        if layer != "structural":
            # 语义边改的是结论（多一条 inputs，那个指标就不是原来的指标），
            # 而 edge 表这一版没有签字位。写进来就是「没人签但生效」。宁可不做。
            raise SealError(
                f"谓词 {pred!r} 是 {layer or '未知'} 层，这一版边还没有签字位，"
                "签不了。结构边（joins_on / belongs_to）可以先走"
            )
        edge = (f"table_object:{table}", pred, f"table_object:{ref}")
        _require_object(state, edge[0])
        _require_object(state, edge[2])
        if edge in state["edges"]:
            return []
        state["edges"] = sorted([*state["edges"], edge])
        return [
            Change("add_edge", edge[0], field=pred, after=edge[2], candidate=cand["id"])
        ]

    raise SealError(
        f"候选 #{cand['id']} 的 kind={kind!r} 不知道怎么落地。"
        "加一个新 kind 就得同时写清它往本体里写什么，不能只进候选表"
    )


def _plan(
    conn: sqlite3.Connection, cands: list[dict[str, Any]], by: str | None, at: str
) -> Plan:
    vid = store.current_version(conn)
    state = store.load(conn, vid) if vid is not None else store.empty_state()
    if state is None:
        state = store.empty_state()

    ordered = sorted(cands, key=lambda c: (_KIND_ORDER.get(c["kind"], 9), c["id"]))
    changes: list[Change] = []
    for c in ordered:
        changes.extend(_apply_one(state, c, by, at))
    return Plan(version_id=vid, state=state, changes=changes, ids=[c["id"] for c in cands])


# ---------------------------------------------------------------- 三道门


def _load_pending(conn: sqlite3.Connection, ids: list[int], want: str) -> list[dict[str, Any]]:
    cands = store.candidates_by_ids(conn, ids)
    for c in cands:
        if c["state"] != "pending":
            raise SealError(
                f"候选 #{c['id']} 已经落地过（v{c['applied_version']}），不能再来一次。"
                "要改同一个位置，重新提一条候选"
            )
        if c["route"] != want:
            other = "sign" if want == "exempt" else "apply"
            raise SealError(
                f"候选 #{c['id']} 的 route={c['route']}，不该走这道门。"
                f"它该走 `{other}`" + (
                    "——这条按 §4.3 白名单免批，不用人签" if c["route"] == "exempt"
                    else "——不在白名单里，必须有人签"
                )
            )
    return cands


def propose(conn: sqlite3.Connection, ids: list[int]) -> Plan:
    """只读预览：这批候选签下去会变成什么样。不写库，可以反复跑。"""
    cands = store.candidates_by_ids(conn, ids)
    return _plan(conn, cands, None, "")


def sign(
    conn: sqlite3.Connection, ids: list[int], by: str, at: str = "", note: str = ""
) -> tuple[int, bool, list[Change]]:
    """人签。返回 (新版本号, 是否真的新建, 变更清单)。

    `by` 没有默认值。给一个默认值（哪怕叫 `system`）就等于留了一个没人负责的入口。
    """
    if not by or not by.strip():
        raise SealError("签字必须有名字。空字符串不是匿名，是没有签")
    cands = _load_pending(conn, ids, ROUTE_SIGN)
    plan = _plan(conn, cands, by, at)
    vid, created = store.commit(
        conn, plan.state, note=note or f"sign by {by}: #{', #'.join(str(i) for i in ids)}", at=at
    )
    store.mark_applied(conn, ids, vid, by)
    return vid, created, plan.changes


def apply(
    conn: sqlite3.Connection, ids: list[int], at: str = "", note: str = ""
) -> tuple[int, bool, list[Change]]:
    """免批落地。只吃 `route=exempt`，`confirmed_by` 留空。

    留空是结论，不是遗漏：这一版里「这个字段有没有人签过」这个问题的答案就是「没有」。
    它凭什么在这里，去 `field.source_json` 里查（导出成 `placed`）。
    """
    cands = _load_pending(conn, ids, ROUTE_EXEMPT)
    for c in cands:
        if basis_of(c["kind"], c["evidence_form"]) is None:
            raise SealError(
                f"候选 #{c['id']} 的 route 是 exempt，但 (kind, evidence_form) 不在白名单里。"
                "这一行是被手工改过，还是白名单改了？两种都得先查清"
            )
    plan = _plan(conn, cands, None, at)
    vid, created = store.commit(
        conn, plan.state, note=note or f"exempt: #{', #'.join(str(i) for i in ids)}", at=at
    )
    store.mark_applied(conn, ids, vid, None)
    return vid, created, plan.changes


# ---------------------------------------------------------------- 变更清单


def diff(a: dict[str, Any], b: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """两版之间到底改了什么。纯计算，不碰库。

    **值变了** 和 **只是签了字** 分开报。混成一条，就分不清「谁改了数」和「谁认了数」。
    """
    out: dict[str, list[dict[str, Any]]] = {
        "objects_added": [],
        "objects_removed": [],
        "fields_added": [],
        "fields_removed": [],
        "fields_changed": [],
        "fields_signed": [],
        "edges_added": [],
        "edges_removed": [],
    }

    oa, ob = a["objects"], b["objects"]
    # 新增/删除对象上带的字段也要报。只报对象的话，「新增 25 个对象」会盖住
    # 那 24 个 grain——读者以为只多了空壳，其实每个壳里都有一句 DDL 抄来的话。
    for key in sorted(set(oa) - set(ob)):
        oid = f"{key[0]}:{key[1]}"
        out["objects_removed"].append({"object": oid})
        for fname in sorted(oa[key]["fields"]):
            out["fields_removed"].append(
                {"object": oid, "field": fname, "before": oa[key]["fields"][fname]["value"]}
            )
    for key in sorted(set(ob) - set(oa)):
        oid = f"{key[0]}:{key[1]}"
        out["objects_added"].append({"object": oid})
        for fname in sorted(ob[key]["fields"]):
            out["fields_added"].append(
                {"object": oid, "field": fname, "after": ob[key]["fields"][fname]["value"]}
            )

    for key in sorted(set(oa) & set(ob)):
        oid = f"{key[0]}:{key[1]}"
        fa, fb = oa[key]["fields"], ob[key]["fields"]
        for fname in sorted(set(fb) - set(fa)):
            out["fields_added"].append(
                {"object": oid, "field": fname, "after": fb[fname]["value"]}
            )
        for fname in sorted(set(fa) - set(fb)):
            out["fields_removed"].append(
                {"object": oid, "field": fname, "before": fa[fname]["value"]}
            )
        for fname in sorted(set(fa) & set(fb)):
            if fa[fname]["value"] != fb[fname]["value"]:
                out["fields_changed"].append(
                    {
                        "object": oid,
                        "field": fname,
                        "before": fa[fname]["value"],
                        "after": fb[fname]["value"],
                        "was_signed_by": fa[fname]["by"],
                    }
                )
            elif fa[fname]["by"] != fb[fname]["by"] and fb[fname]["by"]:
                out["fields_signed"].append(
                    {"object": oid, "field": fname, "by": fb[fname]["by"],
                     "was": fa[fname]["by"]}
                )

    ea, eb = set(a["edges"]), set(b["edges"])
    for edge in sorted(ea - eb):
        out["edges_removed"].append({"src": edge[0], "predicate": edge[1], "dst": edge[2]})
    for edge in sorted(eb - ea):
        out["edges_added"].append({"src": edge[0], "predicate": edge[1], "dst": edge[2]})
    return out


def is_empty(d: dict[str, list[dict[str, Any]]]) -> bool:
    return not any(d.values())
