"""v4.0-Shadow Phase 3：外部情报雷达（A 线新增文件）。

只读主库 + 写影子库 intel_signals；不写主库 leads.db，不写 _activity.jsonl，不调用
daily_card / outreach_push / 任何发信接口。CLI：
    python tools/intel_radar.py --scan [--dry-run]
"""
import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
# ROOT 必须排在 TOOLS 前：tools/workbench.py 与 workbench/ 包同名
for _p in (str(ROOT), str(TOOLS)):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT))

import llm_client  # noqa: E402
from workbench import shadow_db as sdb  # noqa: E402

SHADOW_DB = sdb.SHADOW_DB
MAIN_DB = sdb.MAIN_DB
MAX_TAVILY_CALLS = 4
POLICY_QUERIES = (
    "US EU tariffs robotics servo motor components supply chain 2026 manufacturing",
    "robot actuator manufacturing reshoring subsidy Europe 2026",
)
EXPO_QUERIES = (
    "Europe USA robotics medical simulation theme park expo exhibitors 2026",
    "robotics hardware startup manufacturer exhibition 2026 animatronics marine",
)


class IntelRadarError(ValueError):
    """情报雷达业务错误（带 HTTP 语义状态码）。"""

    def __init__(self, message, status_code=400, reason=""):
        super().__init__(message)
        self.status_code = int(status_code)
        self.reason = reason or ""


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _clean(value, max_len=600):
    return re.sub(r"\s+", " ", str(value or "")).strip()[:max_len]


def _tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _parse_json(text, fallback=None):
    try:
        return json.loads(text) if isinstance(text, str) and text.strip() else fallback
    except (TypeError, ValueError):
        return fallback


def _default_tavily(query, max_results=6):
    """默认 Tavily 实现：复用 harvest_tavily 的 key 池与 tv()，只读网络、不写库。"""
    try:
        import harvest_tavily as ht
        for key in ht.keys():
            try:
                return ht.tv(query, key, n=max_results) or []
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return []


def _signal_key(source_type, title):
    return (str(source_type or "").strip().lower(), _clean(title, 300).lower())


def _existing_signal_keys(con):
    urls, keys = set(), set()
    if con is None or "intel_signals" not in _tables(con):
        return urls, keys
    for r in con.execute("SELECT source_type, title, url FROM intel_signals").fetchall():
        u = str(r[2] or "").strip().lower()
        if u:
            urls.add(u)
        keys.add(_signal_key(r[0], r[1]))
    return urls, keys


def _mk_signal(source_type, title, summary="", url="", country="", suggested_trunk="",
               suggested_node="", raw=None):
    return {
        "source_type": str(source_type or "").strip() or "unknown",
        "title": _clean(title, 500) or "(untitled)",
        "summary": _clean(summary, 1200),
        "url": str(url or "").strip(),
        "country": str(country or "").strip(),
        "suggested_trunk": str(suggested_trunk or "").strip(),
        "suggested_node": str(suggested_node or "").strip(),
        "raw_json": json.dumps(raw or {}, ensure_ascii=False),
    }


def _collect_signals(main_db, tavily_fn, calls):
    """汇聚 4 路信号，返回 signal dict 列表（未去重）。"""
    out = []
    # 1) 竞品断货（零成本，只读主库 stock_events）
    try:
        stock_rows = sdb.read_stock_out_signals(main_db)
    except Exception:  # noqa: BLE001
        stock_rows = []
    for r in stock_rows or []:
        name = r.get("title") or r.get("sku") or r.get("store") or "unknown"
        summary = "断货信号：store=%s sku=%s from_avail=%s to_avail=%s detected_on=%s note=%s" % (
            r.get("store") or "", r.get("sku") or "", r.get("from_avail"),
            r.get("to_avail"), r.get("detected_on") or "", r.get("note") or "")
        out.append(_mk_signal(
            "stock_out", "断货信号：%s" % name, summary=summary,
            url=str(r.get("url") or ""), suggested_trunk="competitor",
            suggested_node="competitor", raw={"lane": "stock_out", "stock_event": r}))

    # 2) + 3) 政策与行业展会（Tavily，硬上限 4 次）
    fn = tavily_fn or _default_tavily
    plans = [("policy", q) for q in POLICY_QUERIES] + [("expo", q) for q in EXPO_QUERIES]
    for lane, query in plans:
        if calls[0] >= MAX_TAVILY_CALLS:
            break
        calls[0] += 1
        try:
            results = fn(query) or []
        except TypeError:
            results = []
        except Exception:  # noqa: BLE001
            results = []
        if isinstance(results, dict):
            results = results.get("results") or []
        if not isinstance(results, list):
            results = []
        for item in results[:4]:
            if not isinstance(item, dict):
                continue
            title = item.get("title") or item.get("name") or item.get("url") or query
            url = item.get("url") or item.get("link") or ""
            summary = item.get("content") or item.get("snippet") or item.get("description") or ""
            suggested_node = "policy_expo/tariff-shift" if lane == "policy" else "policy_expo/expo-startup"
            out.append(_mk_signal(
                lane, title, summary=summary, url=url,
                country=item.get("country") or "", suggested_trunk="policy_expo",
                suggested_node=suggested_node,
                raw={"lane": lane, "query": query, "result": item}))

    # 4) 旧树赢家交叉复盘（只读主库）
    try:
        winners = sdb.read_winner_candidates(main_db, limit=5)
    except Exception:  # noqa: BLE001
        winners = []
    try:
        feedback = sdb.read_feedback_node_attribution(main_db)
    except Exception:  # noqa: BLE001
        feedback = []
    fb_by_cid = {}
    for f in feedback or []:
        cid = f.get("candidate_id")
        if cid is not None:
            fb_by_cid.setdefault(int(cid), []).append(f)
    for r in winners or []:
        name = r.get("company") or r.get("name") or r.get("domain") or ("candidate-%s" % r.get("id"))
        fb = fb_by_cid.get(int(r["id"]), []) if r.get("id") is not None else []
        fb_txt = "; ".join("%s:%s" % (_clean(x.get("result"), 60), _clean(x.get("note"), 120))
                           for x in fb[:3])
        summary = "旧树赢家复盘：f_what=%s | f_pain=%s | suppliers=%s | feedback=%s" % (
            _clean(r.get("f_what"), 240), _clean(r.get("f_pain"), 240),
            _clean(r.get("suppliers"), 160), fb_txt)
        dom = _clean(r.get("root_domain") or r.get("domain"), 160)
        url = ("https://" + dom) if dom else ""
        tid = _clean(r.get("tree_node_id"), 120)
        out.append(_mk_signal(
            "winner_review", "旧树赢家复盘：%s" % name, summary=summary, url=url,
            country=_clean(r.get("location"), 80),
            suggested_trunk=tid.split("/", 1)[0] if "/" in tid else "",
            suggested_node=tid,
            raw={"lane": "winner", "candidate": r, "feedback": fb}))
    if not winners and feedback:
        out.append(_mk_signal(
            "winner_review", "旧树反馈复盘（%d 条）" % len(feedback),
            summary="; ".join("%s:%s" % (_clean(x.get("result"), 60), _clean(x.get("note"), 120))
                              for x in feedback[:5]),
            raw={"lane": "winner", "feedback": feedback[:20]}))
    return out


def run_radar_scan(shadow_db=SHADOW_DB, main_db=MAIN_DB, tavily_fn=None, llm_fn=None, dry_run=False):
    """汇聚 4 路外部信号并落影子库 intel_signals（按 url 或 source_type+title 去重）。

    dry_run=True 只读、不新建/不写入影子库；Tavily 调用硬上限 4 次（policy/expo 各 2 次）。
    """
    shadow_path = Path(shadow_db)
    main_path = Path(main_db)
    calls = [0]
    signals = _collect_signals(main_path, tavily_fn, calls)

    con = None
    inserted_ids = []
    skipped = 0
    try:
        if not dry_run:
            sdb.init_shadow_db(db_path=shadow_path, main_db_path=main_path)
            con = sqlite3.connect(str(shadow_path), timeout=30)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=30000")
        elif shadow_path.is_file():
            con = sqlite3.connect(str(shadow_path), timeout=5)
            con.row_factory = sqlite3.Row
        urls, keys = _existing_signal_keys(con)
        fresh = []
        for sig in signals:
            url_key = str(sig.get("url") or "").strip().lower()
            key = _signal_key(sig.get("source_type"), sig.get("title"))
            if (url_key and url_key in urls) or key in keys:
                skipped += 1
                continue
            if url_key:
                urls.add(url_key)
            keys.add(key)
            fresh.append(sig)
        if not dry_run and con is not None:
            con.execute("BEGIN IMMEDIATE")
            now = _now()
            for sig in fresh:
                cur = con.execute(
                    "INSERT INTO intel_signals (source_type,title,summary,url,country,"
                    "suggested_trunk,suggested_node,raw_json,status,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,'new',?)",
                    (sig["source_type"], sig["title"], sig["summary"], sig["url"],
                     sig["country"], sig["suggested_trunk"], sig["suggested_node"],
                     sig["raw_json"], now))
                inserted_ids.append(int(cur.lastrowid))
            con.commit()
        by_type = {}
        for sig in fresh:
            by_type[sig["source_type"]] = by_type.get(sig["source_type"], 0) + 1
        return {
            "ok": True, "scanned_at": _now(), "dry_run": bool(dry_run),
            "tavily_calls": calls[0], "generated": len(fresh),
            "inserted": len(inserted_ids), "skipped_duplicates": skipped,
            "signal_ids": inserted_ids, "by_source_type": by_type,
            "signals": fresh,
        }
    except Exception:
        if con is not None:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
        raise
    finally:
        if con is not None:
            con.close()


def list_signals(con, status=None, source_type=None, limit=100):
    if "intel_signals" not in _tables(con):
        return []
    where, args = [], []
    if status:
        where.append("status=?")
        args.append(str(status))
    if source_type:
        where.append("source_type=?")
        args.append(str(source_type))
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    lim = max(1, min(int(limit or 100), 500))
    rows = con.execute("SELECT * FROM intel_signals" + clause + " ORDER BY id DESC LIMIT ?",
                       tuple(args + [lim])).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["raw"] = _parse_json(d.get("raw_json"), {})
        out.append(d)
    return out


def _prepare_signal_proposal(shadow_con, signal_id, main_db=MAIN_DB):
    from workbench import shadow_trees as st
    if "intel_signals" not in _tables(shadow_con):
        raise IntelRadarError("intel_signals 表不存在", 500, "no_table")
    row = shadow_con.execute("SELECT * FROM intel_signals WHERE id=?", (int(signal_id),)).fetchone()
    if not row:
        raise IntelRadarError("情报信号不存在：id=%s" % signal_id, 404, "signal_not_found")
    signal = dict(row)
    raw = _parse_json(signal.get("raw_json"), {})
    avoid = st._shadow_avoid(shadow_con, main_db)
    existing = st._merge_queries(st._main_existing_queries(main_db),
                                 st._shadow_existing_queries(shadow_con),
                                 [x.get("query") for x in (avoid.get("lexical_avoid_queries") or [])])
    suggested_node = str(signal.get("suggested_node") or "").strip()
    suggested_trunk = str(signal.get("suggested_trunk") or "").strip()
    target_status = ""
    if suggested_node and "tree_nodes" in _tables(shadow_con):
        nrow = shadow_con.execute("SELECT status, level, trunk FROM tree_nodes WHERE id=?",
                                  (suggested_node,)).fetchone()
        if nrow:
            target_status = str(nrow["status"] or "")
    if target_status in ("pruned", "pruned_query", "pruned_niche"):
        hint = "wake_dormant"
    elif suggested_node and target_status:
        hint = "new_branch"
    else:
        hint = "new_tree" if suggested_trunk else "new_branch"
    return {
        "signal": signal, "raw": raw, "link": str(signal.get("url") or ""),
        "suggested_mode": hint, "target_status": target_status,
        "main_db": str(main_db),
        "winners": st._main_winners(main_db, limit=5),
        "feedback": st._main_feedback(main_db),
        "avoid": avoid, "existing_queries": existing,
        "templates": st.NEW_TREE_TEMPLATES,
    }


def _proposal_prompt(prep):
    sig = prep["signal"]
    system = (
        "你是尖兵外贸获客 v4.0-Shadow 外部情报提案生成器（A 线）。只输出严格 JSON 对象，不要 markdown。"
        "根据外部情报信号 + 旧树赢家经验 + 避坑上下文，起草一个可人工审批的种树/开枝/唤醒提案。"
        "只输出以下字段：proposal_type(new_tree|new_branch|wake_dormant), trunk, trunk_label, "
        "branch_slug, branch_label, target_node_id, hypothesis, five_questions(数组 5 条), queries(数组 6 条)。"
        "queries 必须是可直接给 Tavily 的商业站查询词，去重且不得重复旧词/失败词/止损方向；"
        "不强行用引号绑死 servo motor / actuator 等内部零件词，优先行业产品词 + 商业实体锚点；"
        "红线：不碰飞特 FEETECH 欧洲存量经销商、不主动开发敏感军用无人机、不生成博客/新闻/电商聚合页。"
    )
    payload = {
        "signal": {
            "id": sig.get("id"), "source_type": sig.get("source_type"), "title": sig.get("title"),
            "summary": sig.get("summary"), "url": prep.get("link") or "",
            "country": sig.get("country"), "suggested_trunk": sig.get("suggested_trunk"),
            "suggested_node": sig.get("suggested_node"), "raw": prep.get("raw") or {},
        },
        "suggested_mode": prep.get("suggested_mode"),
        "target_status": prep.get("target_status"),
        "reference_winners_old_tree": prep.get("winners") or [],
        "real_feedback_old_tree": prep.get("feedback") or [],
        "avoid_stopped_batches": (prep.get("avoid") or {}).get("stopped_batches") or [],
        "pruned_niche_nodes_must_avoid": (prep.get("avoid") or {}).get("shadow_pruned_nodes") or [],
        "lexical_avoid_queries_must_avoid": (prep.get("avoid") or {}).get("lexical_avoid_query_texts") or [],
        "existing_queries_must_not_duplicate": prep.get("existing_queries") or [],
        "tree_templates": prep.get("templates") or {},
        "redlines": ["不碰飞特 FEETECH 欧洲存量经销商", "不主动开发敏感军用无人机",
                     "不强行用引号绑死 servo motor / actuator", "不生成博客/新闻/电商聚合页"],
    }
    return system, "请根据以下情报上下文起草 JSON 提案：\n" + json.dumps(payload, ensure_ascii=False, indent=1)


def generate_signal_proposal(prep, llm_fn=None):
    from workbench import shadow_trees as st
    if llm_fn is not None:
        data = llm_fn(*_proposal_prompt(prep))
    else:
        system, user = _proposal_prompt(prep)
        data = llm_client.chat_json(system, user)
    if not isinstance(data, dict):
        raise IntelRadarError("LLM 返回不是 JSON 对象", 502, "llm_bad_json")
    ptype = str(data.get("proposal_type") or data.get("mode") or data.get("type") or "").strip().lower()
    if ptype in ("wake", "wake_node", "wake_dormant"):
        ptype = "wake_dormant"
    if ptype not in ("new_tree", "new_branch", "wake_dormant"):
        ptype = prep.get("suggested_mode") or "new_tree"
    raw_queries = data.get("queries") or data.get("words") or []
    if not isinstance(raw_queries, list):
        raw_queries = []
    existing_norm = [st.lw._norm_query(x) for x in (prep.get("existing_queries") or [])
                     if st.lw._norm_query(x)]
    for x in ((prep.get("avoid") or {}).get("lexical_avoid_query_texts") or []):
        n = st.lw._norm_query(x)
        if n:
            existing_norm.append(n)
    queries = []
    seen = []
    for item in raw_queries:
        q = item.get("query") if isinstance(item, dict) else item
        s = st.lw._strip_wrapping_quotes(q)
        if not s:
            continue
        n = st.lw._norm_query(s)
        if not n or any(n == e or st.lw._queries_similar(n, e) for e in existing_norm + seen):
            continue
        queries.append(s)
        seen.append(n)
        if len(queries) >= 6:
            break
    five = data.get("five_questions")
    if isinstance(five, dict):
        five = ["%s: %s" % (k, v) for k, v in five.items()]
    if not isinstance(five, list):
        five = []
    five = [_clean(x, 500) for x in five if str(x or "").strip()]
    if not five and data.get("hypothesis"):
        five = [_clean(data.get("hypothesis"), 800)]
    hy = _clean(data.get("hypothesis") or "", 2000)
    if not hy and five:
        hy = "五问假设：" + "；".join(five)
    out = {
        "proposal_type": ptype,
        "trunk": str(data.get("trunk") or data.get("trunk_slug") or "").strip(),
        "trunk_label": _clean(data.get("trunk_label") or data.get("trunk_name") or "", 200),
        "branch_slug": str(data.get("branch_slug") or data.get("branch") or "").strip(),
        "branch_label": _clean(data.get("branch_label") or data.get("branch_name") or "", 200),
        "target_node_id": str(data.get("target_node_id") or data.get("node_id") or "").strip(),
        "hypothesis": hy,
        "five_questions": five,
        "queries": queries,
        "link": prep.get("link") or "",
        "signal_id": (prep.get("signal") or {}).get("id"),
    }
    if not out["queries"]:
        raise IntelRadarError("LLM 未生成去重后的查询词", 409, "no_new_queries")
    return out


def _signal_attachment(prep, proposal):
    sig = prep.get("signal") or {}
    url = prep.get("link") or sig.get("url") or ""
    five = proposal.get("five_questions") or []
    tail = "[signal #%s] %s %s" % (sig.get("id"), _clean(sig.get("title"), 140), url)
    if five:
        tail += " | five_questions=" + json.dumps(five, ensure_ascii=False)
    return tail


def save_signal_proposal(shadow_con, prep, proposal, activity_path=None, actor="user"):
    from workbench import shadow_trees as st
    sig = prep.get("signal") or {}
    signal_id = int(sig.get("id"))
    ptype = proposal.get("proposal_type") or "new_tree"
    queries = proposal.get("queries") or []
    if not queries:
        raise IntelRadarError("提案没有可落库查询词", 400, "empty_queries")
    attachment = _signal_attachment(prep, proposal)
    hy = _clean(proposal.get("hypothesis") or "", 1500)
    hy_full = (hy + " | " + attachment) if hy else attachment
    main_db = prep.get("main_db") or MAIN_DB
    activity_path = activity_path or st.SHADOW_ACTIVITY_FILE
    if ptype in ("new_tree", "new_branch"):
        trunk = proposal.get("trunk") or sig.get("suggested_trunk") or ""
        branch_slug = proposal.get("branch_slug") or ""
        target_hint = proposal.get("target_node_id") or sig.get("suggested_node") or ""
        parent_id = None
        if ptype == "new_branch":
            # target_hint 可能指向已有 branch/sub_branch（父枝）或待建分支完整 id
            if target_hint and "tree_nodes" in _tables(shadow_con):
                prow = shadow_con.execute("SELECT * FROM tree_nodes WHERE id=?", (target_hint,)).fetchone()
                if prow and str(prow["level"]) in ("branch", "sub_branch") and not branch_slug:
                    parent_id = prow["id"]
                    branch_slug = str(proposal.get("branch_slug") or "signal-branch")
                elif prow and str(prow["level"]) == "trunk" and not trunk:
                    trunk = str(prow["id"])
            if target_hint and "/" in target_hint and not parent_id:
                cand_parent = target_hint if target_hint.count("/") == 1 else target_hint.rsplit("/", 1)[0]
                if "tree_nodes" in _tables(shadow_con):
                    prow = shadow_con.execute("SELECT * FROM tree_nodes WHERE id=?", (cand_parent,)).fetchone()
                    if prow and str(prow["level"]) in ("branch", "sub_branch"):
                        parent_id = prow["id"]
            if not branch_slug:
                branch_slug = "signal-branch-%s" % signal_id
            if not trunk and parent_id:
                prow = shadow_con.execute("SELECT trunk FROM tree_nodes WHERE id=?", (parent_id,)).fetchone()
                trunk = str(prow["trunk"]) if prow else ""
        if ptype == "new_tree" and not branch_slug:
            branch_slug = "signal-branch-%s" % signal_id
        ctx = st.prepare_propose(
            shadow_con, mode=ptype, trunk=trunk, branch_slug=branch_slug,
            label=proposal.get("branch_label") or proposal.get("trunk_label") or "",
            branch_label=proposal.get("branch_label") or "",
            trunk_label=proposal.get("trunk_label") or "",
            parent_tree_node_id=parent_id,
            hypothesis=hy_full, count=len(queries),
            trigger_type=("manual_new_tree" if ptype == "new_tree" else "manual_new_branch"),
            main_db_path=main_db)
        res = st.shadow_save_proposed_batch(shadow_con, ctx, {"queries": queries},
                                            actor=actor, activity_path=activity_path)
        batch = res.get("batch") or {}
        batch_id = batch.get("id")
        mode = ptype
        qrows = res.get("queries") or []
        created_nodes = res.get("tree_nodes_created") or []
    elif ptype == "wake_dormant":
        target = proposal.get("target_node_id") or sig.get("suggested_node") or ""
        node = None
        if target and "tree_nodes" in _tables(shadow_con):
            node = shadow_con.execute("SELECT * FROM tree_nodes WHERE id=?", (target,)).fetchone()
        if not node:
            raise IntelRadarError("wake_dormant 缺少有效目标节点：%s" % target, 400, "missing_target")
        node = dict(node)
        now = _now()
        code = st.lw._next_batch_code(shadow_con)
        st._begin_immediate(shadow_con)
        try:
            cur = shadow_con.execute(
                "INSERT INTO living_water_batches (code, trigger_type, mode, target_tree_node_id, "
                "parent_tree_node_id, bucket_hint, seed_candidate_ids, hypothesis, status, decision_note, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,'proposed','',?,?)",
                (code, "signal_wake", "wake_dormant", node["id"],
                 node.get("parent_id") or node.get("trunk") or node["id"], "terminal", "[]",
                 hy_full, now, now))
            batch_id = int(cur.lastrowid)
            ids, skipped_dup = [], 0
            for q in queries[:6]:
                try:
                    c2 = shadow_con.execute(
                        "INSERT INTO query_queue (tree_node_id, bucket_hint, query, status, batch_id, "
                        "origin, approval_status) VALUES (?,?,?,'pending',?,?,'pending_approval')",
                        (node["id"], "terminal", q, batch_id, "shadow_intel_signal"))
                    ids.append(int(c2.lastrowid))
                except sqlite3.IntegrityError:
                    skipped_dup += 1
            if not ids:
                raise IntelRadarError("去重后没有新的可入库查询词", 409, "no_new_queries")
            st.lw._add_event(shadow_con, batch_id, node["id"], "propose", None,
                             {"query_ids": ids, "queries": queries, "count": len(ids),
                              "mode": "wake_dormant", "signal_id": signal_id,
                              "signal_url": prep.get("link") or "",
                              "five_questions": proposal.get("five_questions") or []},
                             note=hy_full, actor=actor, created_at=now)
            raw = _parse_json(sig.get("raw_json"), {})
            raw["proposal"] = {"batch_id": batch_id, "proposal_type": "wake_dormant"}
            shadow_con.execute("UPDATE intel_signals SET status='proposed', raw_json=? WHERE id=?",
                               (json.dumps(raw, ensure_ascii=False), signal_id))
            shadow_con.commit()
        except Exception:
            shadow_con.rollback()
            raise
        qrows = st._batch_queries(shadow_con, batch_id)
        batch = dict(shadow_con.execute("SELECT * FROM living_water_batches WHERE id=?",
                                        (batch_id,)).fetchone())
        mode = "wake_dormant"
        created_nodes = []
        res = {"batch": batch, "queries": qrows, "tree_nodes_created": [],
               "skipped_duplicates": skipped_dup}
        st._log_activity(activity_path, batch_id, "proposed", code,
                         "情报提案 %s（wake_dormant · %d 词）" % (code, len(qrows)), actor=actor)
    else:
        raise IntelRadarError("不支持的提案类型：%s" % ptype, 400, "bad_proposal_type")

    # 标记信号已提议
    if ptype != "wake_dormant":
        try:
            raw = _parse_json(sig.get("raw_json"), {})
            raw["proposal"] = {"batch_id": batch_id, "proposal_type": ptype}
            shadow_con.execute("UPDATE intel_signals SET status='proposed', raw_json=? WHERE id=?",
                               (json.dumps(raw, ensure_ascii=False), signal_id))
            shadow_con.commit()
        except sqlite3.Error:
            pass
    return {
        "ok": True, "signal_id": signal_id, "proposal_type": ptype, "mode": mode,
        "link": prep.get("link") or "",
        "five_questions": proposal.get("five_questions") or [],
        "hypothesis": hy_full, "batch": batch, "queries": qrows,
        "tree_nodes_created": created_nodes,
        "skipped_duplicates": res.get("skipped_duplicates", 0),
        "proposal": proposal,
    }


prepare_signal_proposal = _prepare_signal_proposal


def propose_from_signal(shadow_con, signal_id, main_db=MAIN_DB, llm_fn=None, activity_path=None):
    prep = _prepare_signal_proposal(shadow_con, signal_id, main_db=main_db)
    proposal = generate_signal_proposal(prep, llm_fn=llm_fn)
    return save_signal_proposal(shadow_con, prep, proposal, activity_path=activity_path)


def main(argv=None):
    ap = argparse.ArgumentParser(description="v4.0-Shadow Phase 3 外部情报雷达（默认只写影子库）")
    ap.add_argument("--scan", action="store_true", help="汇聚 4 路外部信号并写入影子库 intel_signals")
    ap.add_argument("--dry-run", action="store_true", help="只扫描不写库")
    ap.add_argument("--db", default=str(SHADOW_DB), help="影子库路径（默认 02-线索/shadow_leads.db）")
    ap.add_argument("--main-db", default=str(MAIN_DB), help="主库只读路径（默认 02-线索/leads.db）")
    a = ap.parse_args(argv)
    if not a.scan:
        ap.print_help()
        return 0
    res = run_radar_scan(shadow_db=a.db, main_db=a.main_db, dry_run=a.dry_run)
    print(json.dumps({k: v for k, v in res.items() if k != "signals"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
