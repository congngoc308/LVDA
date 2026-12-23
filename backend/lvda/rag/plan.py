"""M7 Lập đường join & grain (Context-Weighted Steiner, Fan-out / Chasm Trap) và M8 Liên kết giá trị & tham số PII.

M7.1 w(e) = w_base − α·[khóa ngoại thuộc cột M6] − β·LineageTrust + γ·[cạnh dẫn tới bảng con 1-n]; cây Steiner xấp xỉ
     (networkx) nối mọi bảng của slice.
M7.2 Fan-out: bảng chứa phép đo nằm phía "1" của cạnh 1-n trong cây → SUM trên bảng đó bị nhân dòng.
     Chasm: một bảng có ≥ 2 nhánh con 1-n trong cây → nhân chéo giữa hai nhánh.
M7.3 Sinh join_hints và khung CTE gộp trước từng nhánh 1-n về khóa grain của bảng đo.
M8   mention (M0.4) → (cột, giá trị thật); nhiều cột ứng viên thì DecisionPort chọn theo ngữ cảnh; PII → tham số :pN.
"""

from __future__ import annotations

from typing import Any

import networkx as nx
from networkx.algorithms.approximation import steiner_tree

from lvda.rag import decision

ALPHA, BETA, GAMMA = 0.4, 0.3, 0.5


def _pick_relations(rels: list[dict[str, Any]], question: str, picks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Hai bảng nối được bằng nhiều khóa (đơn hàng → khách qua người mua hoặc người nhận): đồ thị chỉ giữ được một cạnh
    mỗi cặp, nên chọn theo câu hỏi qua DecisionPort (cross-encoder, không chắc thì JEV). Không có câu hỏi thì giữ cạnh đầu."""
    by_pair: dict[frozenset, list[dict[str, Any]]] = {}
    for r in rels:
        by_pair.setdefault(frozenset((r["child"], r["parent"])), []).append(r)
    out = []
    for group in by_pair.values():
        if len(group) == 1 or not question:
            out.append(group[0])
            continue
        opts = {str(i): f"{r['keys'][0]} = {r['keys'][1]}" + (f" ({r['description']})" if r.get("description") else "")
                for i, r in enumerate(group)}
        d = decision.choose(question, opts, allow_none=False)
        chosen = group[int(d.choice)] if d.choice is not None else group[0]
        out.append(chosen)
        picks.append({"on": opts[str(group.index(chosen))], "p": d.p, "adapter": d.adapter, "options": list(opts.values())})
    return out


def plan_joins(slice_: dict[str, Any], cat, trust: dict[str, float], measure_hint: set[str], question: str = "") -> dict[str, Any]:
    tables = [t["table"] for t in slice_["tables"]]
    slice_cols = {f"{t['table']}.{c['name']}" for t in slice_["tables"] for c in t["columns"]}
    G = nx.Graph()
    picks: list[dict[str, Any]] = []
    in_slice = set(tables)
    rels = [r for r in cat.relationships if r["child"] in in_slice and r["parent"] in in_slice]
    rels = _pick_relations(rels, question, picks) + [r for r in cat.relationships if not (r["child"] in in_slice and r["parent"] in in_slice)]
    for r in rels:
        k0, k1 = r["keys"]
        w = 1.0 - ALPHA * (k0 in slice_cols or k1 in slice_cols) - BETA * max(trust.get(r["child"], 0), trust.get(r["parent"], 0), 0)
        w += GAMMA * (r["child"].split(".")[-1].startswith("fct_") and not r.get("unique_when"))
        G.add_edge(r["child"], r["parent"], w=max(w, 0.05), rel=r)
    terminals = [t for t in tables if t in G]
    out: dict[str, Any] = {"tables": tables, "edges": [], "fanout": [], "chasm": [], "hints": [], "cte": None, "isolated": [],
                           "picks": picks}
    out["isolated"] = [t for t in tables if t not in G and len(tables) > 1]
    if len(terminals) < 2:
        return out
    # Steiner trên thành phần liên thông chứa nhiều bảng của slice nhất (đồ thị gồm cả lớp raw và mart, không liên thông)
    comps = sorted((c for c in nx.connected_components(G) if any(t in c for t in terminals)), key=lambda c: -sum(t in c for t in terminals))
    comp = G.subgraph(comps[0]).copy() if comps else G
    terminals = [t for t in terminals if t in comp]
    try:
        tree = steiner_tree(comp, terminals, weight="w") if len(terminals) >= 2 else None
    except (nx.NetworkXError, KeyError):
        tree = None
    if tree is None:
        out["isolated"] += [t for t in tables if t not in terminals]
        return out
    out["isolated"] = [t for t in tables if t not in tree]
    for a, b in tree.edges():
        r = G[a][b]["rel"]
        out["edges"].append({"child": r["child"], "parent": r["parent"], "on": f"{r['keys'][0]} = {r['keys'][1]}",
                             "w": round(G[a][b]["w"], 3), "unique_when": r.get("unique_when")})
    extra = [n for n in tree.nodes if n not in tables]
    if extra:
        out["hints"].append(f"Cần đi qua bảng trung gian: {', '.join(extra)}")
    measure_tables = {c.rsplit(".", 1)[0] for c in measure_hint} or {t for t in tables if t.split(".")[-1].startswith("fct_")}
    children: dict[str, list[str]] = {}
    for e in out["edges"]:
        # nhánh có unique_when vẫn là 1-n cho tới khi SQL thật sự áp điều kiện đó (gợi ý ở dưới)
        children.setdefault(e["parent"], []).append(e["child"])
    for parent, kids in children.items():
        if parent in measure_tables:
            out["fanout"].append({"measure_table": parent, "via": kids})
            out["hints"].append(f"Bẫy nhân dòng (fan-out): phép đo trên {parent} bị nhân khi join {', '.join(kids)} (quan hệ 1-n). "
                                f"Gộp {', '.join(kids)} về khóa của {parent} trong CTE trước, hoặc dùng COUNT(DISTINCT).")
        if len(kids) >= 2:
            out["chasm"].append({"root": parent, "branches": kids})
            out["hints"].append(f"Bẫy chasm: {parent} nối cùng lúc hai nhánh 1-n ({', '.join(kids)}); gộp từng nhánh về khóa của {parent} "
                                "trong CTE riêng rồi mới join.")
    for e in out["edges"]:
        if e["unique_when"]:
            uw = e["unique_when"]
            out["hints"].append(f"Khi join {e['child']}: thêm điều kiện {uw['column']} = {uw['value']!r} để còn 1 dòng mỗi {e['parent']}.")
    if out["fanout"] or out["chasm"]:
        root = (out["chasm"] or out["fanout"])[0].get("root") or out["fanout"][0]["measure_table"]
        key = (cat.meta.get("grains", {}).get(root) or ["id"])[0]
        branches = (out["chasm"] or [{"branches": out["fanout"][0]["via"]}])[0]["branches"]
        ctes = [f"{b.split('.')[-1]}_agg AS (SELECT {key}, <tổng hợp> FROM {b} GROUP BY {key})" for b in branches]
        out["cte"] = "WITH " + ",\n     ".join(ctes) + f"\nSELECT ... FROM {root} LEFT JOIN " + \
                     " LEFT JOIN ".join(f"{b.split('.')[-1]}_agg USING ({key})" for b in branches)
    return out


def direct_joins(slice_: dict[str, Any], cat) -> dict[str, Any]:
    """Ablation `steiner`: chỉ liệt kê các khóa nối khai báo giữa hai bảng cùng nằm trong slice. Không cây Steiner (không
    thêm bảng trung gian), không chọn khóa theo câu hỏi, không gợi ý bẫy fan-out/chasm (bộ kiểm V05 vẫn bắt sau)."""
    tables = [t["table"] for t in slice_["tables"]]
    in_slice = set(tables)
    edges = [{"child": r["child"], "parent": r["parent"], "on": f"{r['keys'][0]} = {r['keys'][1]}", "w": 1.0,
              "unique_when": r.get("unique_when")}
             for r in cat.relationships if r["child"] in in_slice and r["parent"] in in_slice]
    linked = {e["child"] for e in edges} | {e["parent"] for e in edges}
    return {"tables": tables, "edges": edges, "fanout": [], "chasm": [], "hints": [], "cte": None,
            "isolated": [t for t in tables if t not in linked and len(tables) > 1], "picks": [], "ablated": True}


def link_values(st: dict[str, Any], slice_: dict[str, Any], cat, perm: dict[str, Any], question: str) -> dict[str, Any]:
    slice_tables = {t["table"] for t in slice_.get("tables", [])}
    links: list[dict[str, Any]] = []
    params: dict[str, Any] = {}
    param_links: list[dict[str, Any]] = []
    notes: list[str] = []
    for m in st.get("value_mentions", []):
        if m["pii"]:
            name = f"p{len(params) + 1}"
            params[name] = m["span"]
            keycols = [f"{t['table']}.{c['name']}" for t in slice_.get("tables", []) for c in t["columns"]
                       if c["name"].endswith("_id")] if m["kind"] == "id" else []
            param_links.append({"param": f":{name}", "kind": m["kind"], "column_hint": keycols[:3]})
            continue
        cols = [c for c in m.get("columns", []) if c.rsplit(".", 1)[0] not in cat.deprecated]
        in_slice = [c for c in cols if c.rsplit(".", 1)[0] in slice_tables] or cols
        if not in_slice:
            continue
        chosen, how = in_slice[0], "duy nhất"
        if len(in_slice) > 1:
            opts = {c: f"Cột {c.split('.', 1)[1].replace('.', ' ')}: {'bang của khách hàng (người mua)' if 'customer' in c else 'bang của người bán' if 'seller' in c else c}"
                    for c in in_slice}
            seller = any(h["type"] == "entity" and h["id"] == "seller" for h in st.get("lexicon_hits", []))
            prior = {c: 2.0 for c in in_slice if ("seller" in c) == seller and ("customer" in c or "seller" in c or "fct_orders" in c)}
            d = decision.choose(question, opts, allow_none=False, prior=prior)
            chosen, how = d.choice or in_slice[0], f"{d.adapter} p={d.p} ({d.zone})"
            if d.zone != "high":
                notes.append(f"“{m['span']}” có thể thuộc {', '.join(in_slice[:3])}; đang dùng {chosen}")
        if chosen in cat.pii:
            if perm.get("hide_pii"):
                notes.append(f"Không lọc theo cột nhạy cảm {chosen} với quyền hiện tại")
                continue
            name = f"p{len(params) + 1}"
            params[name] = m["value"]
            param_links.append({"param": f":{name}", "kind": "value", "column": chosen})
            continue
        links.append({"span": m["span"], "column": chosen, "value": m["value"], "how": how})
    # loại trùng (cùng cột, cùng giá trị)
    uniq = {(lk["column"], lk["value"]): lk for lk in links}
    return {"value_links": list(uniq.values()), "params": params, "param_links": param_links, "notes": notes}
