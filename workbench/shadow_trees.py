"""v4.0-Shadow Phase 2：动态森林 / 种树与剪枝 / 影子活水三模式闭环（A 线）。

边界：
- 只操作影子库 shadow_leads.db；主库一律经 shadow_db.get_main_ro_conn() 只读；
- 不调用 daily_card / outreach_push / 任何邮件发送接口；
- 影子活动日志写独立 02-线索/_shadow_activity.jsonl，绝不写生产 _activity.jsonl；
- 新词默认 pending_approval，必须人工 approve；并行活跃沙盒（new_branch/new_tree/sandbox
  且 approved/running）上限 2。
"""
import json
import logging
import re
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
for _p in (str(ROOT), str(TOOLS)):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT))

import llm_client  # noqa: E402
import living_water as lw  # noqa: E402
from workbench import activity as wb_activity  # noqa: E402
from workbench import shadow_db as sdb  # noqa: E402

SHADOW_ACTIVITY_FILE = ROOT / "02-线索" / "_shadow_activity.jsonl"
logger = logging.getLogger(__name__)
LAST_WINNER_WARNINGS = []
MAX_BATCH_WORDS = 6
MIN_BATCH_WORDS = 1
MAX_ACTIVE_SANDBOX = 2
MODES = ("fission", "new_branch", "new_tree")
ACTIVE_SANDBOX_MODES = ("new_branch", "new_tree", "sandbox")
NODE_STATUSES = ("sandbox", "active", "pruned", "pruned_query", "pruned_niche")
PRUNE_TYPES = ("pruned_query", "pruned_niche")
TRIGGER_TYPES = ("low_terminal_stock", "winner_fission", "manual_sandbox",
                 "manual_new_branch", "manual_new_tree")
QUERY_ORIGINS = {
    "fission": "shadow_fission",
    "new_branch": "shadow_new_branch",
    "new_tree": "shadow_new_tree",
    "sandbox": "shadow_sandbox",
}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
REPLY_KEYWORDS = lw.REPLY_KEYWORDS

NEW_TREE_TEMPLATES = {
    "competitor": {
        "slug": "competitor",
        "label": "竞品替代树",
        "hypothesis": "围绕 DYNAMIXEL/KST/Savox/Hiwonder 缺货或替代方案，挖使用这些品牌但存在替代/降本/交期痛点的整机厂",
        "branch_slug": "dynamixel-alt",
        "branch_label": "Dynamixel 替代方案",
        "prompt_hint": "搜索使用 DYNAMIXEL/KST/Savox/Hiwonder 的整机厂、机器人集成商与自动化设备商；关注缺货、降本、交期与 replacement/alternative 信号。",
    },
    "policy_expo": {
        "slug": "policy_expo",
        "label": "政策与展会机遇树",
        "hypothesis": "结合关税政策、产业链转移与欧美专业展名录，定位有采购/国产替代/本地化制造需求的新客户",
        "branch_slug": "tariff-shift",
        "branch_label": "关税与产业链转移",
        "prompt_hint": "围绕欧美关税变化、制造业回流、近岸外包与专业展参展商/历届展商名录找新客户。",
    },
    "spec": {
        "slug": "spec",
        "label": "特种规格需求树",
        "hypothesis": "从 IP68 防水、75 万次高寿命无刷、离合器防扫齿等差异化规格反推有特殊工况需求的整机厂",
        "branch_slug": "ip68-waterproof",
        "branch_label": "IP68 防水需求",
        "prompt_hint": "按 IP68 防水、长寿命无刷、防扫齿离合等特种规格反推水下/户外/工业/清洁等整机应用场景。",
    },
}


class ShadowTreeError(ValueError):
    """影子树/活水业务错误（带 HTTP 语义状态码与 reason）。"""

    def __init__(self, message, status_code=400, reason=""):
        super().__init__(message)
        self.status_code = int(status_code)
        self.reason = reason or ""


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _cols(con, table):
    return {r[1] for r in con.execute("PRAGMA table_info(%s)" % table)}


def _dict_rows(con, sql, args=()):
    cur = con.execute(sql, args)
    keys = [d[0] for d in cur.description]
    return [dict(zip(keys, r)) for r in cur.fetchall()]


def _begin_immediate(con):
    if con.in_transaction:
        con.rollback()
    con.execute("BEGIN IMMEDIATE")


def _validate_slug(slug, label="slug"):
    s = str(slug or "").strip()
    if not s or len(s) > 64 or not SLUG_RE.fullmatch(s):
        raise ShadowTreeError("%s 非法：只允许 [a-z0-9][a-z0-9_-]*（≤64 字符）" % label,
                              400, "bad_slug")
    return s


def _clean_text(value, max_len=2000):
    return re.sub(r"\s+", " ", str(value or "")).strip()[:max_len]


def _is_pruned(status):
    return str(status or "") in ("pruned", "pruned_query", "pruned_niche")


def _is_niche_pruned(status):
    return str(status or "") in ("pruned", "pruned_niche")


def _node_dict(row):
    if row is None:
        return None
    d = dict(row)
    try:
        d["weight"] = float(d.get("weight") if d.get("weight") is not None else 1.0)
    except (TypeError, ValueError):
        d["weight"] = 1.0
    status = str(d.get("status") or "")
    d["is_pruned"] = _is_pruned(status)
    d["prune_type"] = ("pruned_niche" if status == "pruned" else status) if status in ("pruned", "pruned_query", "pruned_niche") else ""
    return d


def _get_node(con, node_id, required=True):
    rows = _dict_rows(con, "SELECT * FROM tree_nodes WHERE id=?", (str(node_id or ""),))
    if not rows:
        if required:
            raise ShadowTreeError("树节点不存在：%s" % node_id, 404, "node_not_found")
        return None
    return _node_dict(rows[0])


def _log_activity(activity_path, entity_id, action, company="", detail="", actor="user"):
    path = Path(activity_path) if activity_path else SHADOW_ACTIVITY_FILE
    return wb_activity.log_activity("shadow", entity_id, action, company=str(company or ""),
                                    field="", old_val="", new_val=str(detail or ""),
                                    actor=str(actor or "user"), path=path)


# ─────────────────────────── 树谱管理（全部事务内校验） ───────────────────────────
def _insert_trunk_tx(con, slug, label, hypothesis="", origin="user", status="active", weight=1.0):
    slug = _validate_slug(slug, "trunk")
    label = _clean_text(label or slug, 200)
    if not label:
        raise ShadowTreeError("树干 label 不能为空", 400, "empty_label")
    if status not in NODE_STATUSES:
        raise ShadowTreeError("status 只允许 %s" % " / ".join(NODE_STATUSES), 400, "bad_status")
    if con.execute("SELECT 1 FROM tree_nodes WHERE id=?", (slug,)).fetchone():
        raise ShadowTreeError("树节点 / 树干已存在：%s" % slug, 409, "node_exists")
    now = _now()
    con.execute(
        "INSERT INTO tree_nodes (id, trunk, parent_id, level, label, status, origin, hypothesis, weight, created_at, updated_at) "
        "VALUES (?,?,?,'trunk',?,?,?,?,?,?,?)",
        (slug, slug, None, label, status, str(origin or "user"), _clean_text(hypothesis, 2000),
         float(weight), now, now))
    return _get_node(con, slug)


def _insert_branch_tx(con, trunk, branch_slug, label, parent_id=None, hypothesis="",
                      origin="user", status="sandbox", weight=1.0):
    trunk = _validate_slug(trunk, "trunk")
    branch_slug = _validate_slug(branch_slug, "branch_slug")
    trunk_row = _get_node(con, trunk, required=False)
    if not trunk_row or trunk_row.get("level") != "trunk":
        raise ShadowTreeError("树干不存在：%s（请先创建 level=trunk 的树干）" % trunk,
                              404, "trunk_not_found")
    if status not in NODE_STATUSES:
        raise ShadowTreeError("status 只允许 %s" % " / ".join(NODE_STATUSES), 400, "bad_status")
    requested_parent = str(parent_id or trunk).strip() or trunk
    parent_row = trunk_row
    node_id = "%s/%s" % (trunk, branch_slug)
    level = "branch"
    if requested_parent != trunk:
        parent_row = _get_node(con, requested_parent, required=False)
        if not parent_row:
            raise ShadowTreeError("父节点不存在：%s" % requested_parent, 404, "parent_not_found")
        if str(parent_row.get("trunk") or "") != trunk:
            raise ShadowTreeError("父节点不属于树干 %s" % trunk, 400, "parent_trunk_mismatch")
        if str(parent_row.get("level") or "") not in ("branch", "sub_branch", "leaf"):
            raise ShadowTreeError("仅允许在 branch / sub_branch / leaf 下挂子枝：%s" % requested_parent,
                                  400, "bad_parent_level")
        if _is_pruned(parent_row.get("status")):
            raise ShadowTreeError("父节点已剪枝，不可挂子枝：%s" % requested_parent, 409, "parent_pruned")
        node_id = "%s/%s" % (parent_row["id"], branch_slug)
        level = "sub_branch"
    if con.execute("SELECT 1 FROM tree_nodes WHERE id=?", (node_id,)).fetchone():
        raise ShadowTreeError("分支节点已存在：%s" % node_id, 409, "node_exists")
    label = _clean_text(label or branch_slug, 200)
    if not label:
        raise ShadowTreeError("分支 label 不能为空", 400, "empty_label")
    now = _now()
    parent = parent_row["id"]
    con.execute(
        "INSERT INTO tree_nodes (id, trunk, parent_id, level, label, status, origin, hypothesis, weight, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (node_id, trunk, parent, level, label, status, str(origin or "user"),
         _clean_text(hypothesis, 2000), float(weight), now, now))
    return _get_node(con, node_id)


def create_trunk(con, slug, label, hypothesis="", origin="user", activity_path=None, actor="user"):
    _begin_immediate(con)
    try:
        node = _insert_trunk_tx(con, slug, label, hypothesis=hypothesis, origin=origin,
                               status="active", weight=1.0)
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, node["id"], "trunk_created", node.get("label") or "",
                  "新建树干 %s" % node["id"], actor=actor)
    return node


def create_branch(con, trunk, branch_slug, label, parent_id=None, hypothesis="", origin="user",
                  status="sandbox", activity_path=None, actor="user"):
    _begin_immediate(con)
    try:
        node = _insert_branch_tx(con, trunk, branch_slug, label, parent_id=parent_id,
                                 hypothesis=hypothesis, origin=origin, status=status, weight=1.0)
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, node["id"], "branch_created", node.get("label") or "",
                  "新建%s %s" % ("子枝" if node.get("level") == "sub_branch" else "分支", node["id"]),
                  actor=actor)
    return node


def create_tree_template(con, template, activity_path=None, actor="user"):
    """按推荐模板一键创建「树干 + 首个语义分支」。"""
    key = str(template or "").strip().lower()
    tmpl = NEW_TREE_TEMPLATES.get(key)
    if not tmpl:
        raise ShadowTreeError("未知模板：%s（可选 %s）" % (template, " / ".join(NEW_TREE_TEMPLATES)),
                              400, "bad_template")
    _begin_immediate(con)
    try:
        trunk = _insert_trunk_tx(con, tmpl["slug"], tmpl["label"],
                                 hypothesis=tmpl.get("hypothesis") or "", origin="user",
                                 status="active", weight=1.0)
        branch = _insert_branch_tx(con, tmpl["slug"], tmpl["branch_slug"], tmpl["branch_label"],
                                   parent_id=tmpl["slug"], hypothesis=tmpl.get("hypothesis") or "",
                                   origin="user", status="sandbox", weight=1.0)
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, trunk["id"], "template_tree_created", trunk.get("label") or "",
                  "按模板 %s 建树（%s + %s）" % (key, trunk["id"], branch["id"]), actor=actor)
    return {"trunk": trunk, "branch": branch}


def _promote_node_tx(con, node_id, note=""):
    node = _get_node(con, node_id)
    if _is_niche_pruned(node.get("status")):
        raise ShadowTreeError("赛道已证伪剪枝的节点不可转正（请先唤醒）：%s" % node_id, 409, "node_pruned")
    now = _now()
    trunk_promoted = False
    if node.get("status") != "active":
        con.execute("UPDATE tree_nodes SET status='active', updated_at=? WHERE id=?", (now, node_id))
        node = _get_node(con, node_id)
    trunk_id = node.get("trunk") or (node_id if node.get("level") == "trunk" else "")
    trunk = _get_node(con, trunk_id, required=False) if trunk_id else None
    if trunk and trunk.get("level") == "trunk" and trunk.get("status") == "sandbox":
        con.execute("UPDATE tree_nodes SET status='active', updated_at=? WHERE id=?",
                    (now, trunk["id"]))
        trunk_promoted = True
    return _get_node(con, node_id), trunk_promoted, (_get_node(con, trunk_id, required=False) if trunk_id else None)


def promote_node(con, node_id, note="", activity_path=None, actor="user"):
    _begin_immediate(con)
    try:
        node, trunk_promoted, trunk = _promote_node_tx(con, node_id, note=note)
        con.commit()
    except Exception:
        con.rollback()
        raise
    node["trunk_promoted"] = bool(trunk_promoted)
    if trunk:
        node["trunk_status"] = trunk.get("status")
    _log_activity(activity_path, node_id, "node_promoted", node.get("label") or "",
                  "转正 %s%s" % (node_id, "（树干同步 active）" if trunk_promoted else ""), actor=actor)
    return node


def _prune_node_tx(con, node_id, reason="", prune_type="pruned_niche"):
    node = _get_node(con, node_id)
    prune_type = str(prune_type or "pruned_niche").strip()
    if prune_type not in PRUNE_TYPES:
        raise ShadowTreeError("prune_type 只允许 pruned_query / pruned_niche", 400, "bad_prune_type")
    hyp = str(node.get("hypothesis") or "").strip()
    r = _clean_text(reason, 500)
    marker = "[%s]" % prune_type
    if r and marker + " " + r not in hyp:
        hyp = (hyp + " | " + marker + " " + r) if hyp else (marker + " " + r)
    now = _now()
    con.execute("UPDATE tree_nodes SET status=?, hypothesis=?, updated_at=? WHERE id=?",
                (prune_type, hyp, now, node_id))
    return _get_node(con, node_id)


def prune_node(con, node_id, reason="", prune_type="pruned_niche", activity_path=None, actor="user"):
    prune_type = str(prune_type or "pruned_niche").strip()
    if prune_type not in PRUNE_TYPES:
        raise ShadowTreeError("prune_type 只允许 pruned_query / pruned_niche", 400, "bad_prune_type")
    _begin_immediate(con)
    try:
        node = _prune_node_tx(con, node_id, reason=reason, prune_type=prune_type)
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, node_id, "node_pruned", node.get("label") or "",
                  "剪枝（%s）%s：%s" % (prune_type, node_id, _clean_text(reason, 120)), actor=actor)
    return node


def wake_node(con, node_id, signal_id=None, reason="", activity_path=None, actor="user"):
    """将 pruned_query / pruned_niche 节点重新唤醒回 sandbox，并记入审计。"""
    _begin_immediate(con)
    try:
        node = _get_node(con, node_id)
        if not _is_pruned(node.get("status")):
            raise ShadowTreeError("仅已剪枝节点可唤醒（当前 %s）" % node.get("status"), 409, "not_pruned")
        hyp = str(node.get("hypothesis") or "").strip()
        r = _clean_text(reason, 500)
        tail = "[wake]"
        if signal_id not in (None, ""):
            tail += " signal_id=%s" % signal_id
        if r:
            tail += " " + r
        hyp = (hyp + " | " + tail) if hyp else tail
        now = _now()
        con.execute("UPDATE tree_nodes SET status='sandbox', hypothesis=?, updated_at=? WHERE id=?",
                    (hyp, now, node_id))
        if signal_id not in (None, "") and "intel_signals" in _tables(con):
            try:
                con.execute("UPDATE intel_signals SET status='woken' WHERE id=?",
                            (int(signal_id),))
            except (ValueError, sqlite3.Error):
                pass
        con.commit()
    except Exception:
        con.rollback()
        raise
    out = _get_node(con, node_id)
    out["signal_id"] = signal_id
    _log_activity(activity_path, node_id, "node_woken", out.get("label") or "",
                  "唤醒 %s%s：%s" % (node_id, "（signal=%s）" % signal_id if signal_id not in (None, "") else "",
                                   _clean_text(reason, 120)), actor=actor)
    return out


def _validate_weight(weight):
    try:
        w = float(weight)
    except (TypeError, ValueError):
        raise ShadowTreeError("weight 必须是 0.1–3.0 的数字", 400, "bad_weight")
    if w < 0.1 or w > 3.0:
        raise ShadowTreeError("weight 必须在 0.1–3.0 之间", 400, "bad_weight")
    return round(w, 2)


def update_node_weight(con, node_id, weight, activity_path=None, actor="user"):
    w = _validate_weight(weight)
    _begin_immediate(con)
    try:
        _get_node(con, node_id)
        con.execute("UPDATE tree_nodes SET weight=?, updated_at=? WHERE id=?",
                    (w, _now(), node_id))
        node = _get_node(con, node_id)
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, node_id, "node_weight_updated", node.get("label") or "",
                  "weight %.2f" % w, actor=actor)
    return node


def update_node(con, node_id, label=None, weight=None, hypothesis=None,
                activity_path=None, actor="user"):
    sets, args = [], []
    if label is not None:
        lab = _clean_text(label, 200)
        if not lab:
            raise ShadowTreeError("label 不能为空", 400, "empty_label")
        sets.append("label=?")
        args.append(lab)
    if weight is not None:
        sets.append("weight=?")
        args.append(_validate_weight(weight))
    if hypothesis is not None:
        sets.append("hypothesis=?")
        args.append(_clean_text(hypothesis, 2000))
    if not sets:
        raise ShadowTreeError("至少提供 label / weight / hypothesis 之一", 400, "empty_patch")
    sets.append("updated_at=?")
    args.append(_now())
    _begin_immediate(con)
    try:
        _get_node(con, node_id)
        con.execute("UPDATE tree_nodes SET %s WHERE id=?" % ", ".join(sets), tuple(args + [node_id]))
        node = _get_node(con, node_id)
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, node_id, "node_updated", node.get("label") or "",
                  "更新节点字段：%s" % ",".join(sets[:-1]), actor=actor)
    return node


# ─────────────────────────── 只读主库 / 跨库上下文 ───────────────────────────
def _main_ro_conn(main_db_path):
    return sdb.get_main_ro_conn(main_db_path or sdb.MAIN_DB)


def _main_existing_queries(main_db_path):
    con = _main_ro_conn(main_db_path)
    try:
        if "query_queue" not in _tables(con):
            return []
        return [str(r[0] or "") for r in con.execute("SELECT query FROM query_queue ORDER BY id").fetchall()
                if str(r[0] or "").strip()]
    finally:
        con.close()


def _shadow_existing_queries(con):
    if "query_queue" not in _tables(con):
        return []
    return [str(r[0] or "") for r in con.execute("SELECT query FROM query_queue ORDER BY id").fetchall()
            if str(r[0] or "").strip()]


def _merge_queries(*lists):
    seen, out = set(), []
    for items in lists:
        for q in items or []:
            s = str(q or "").strip()
            if not s:
                continue
            k = lw._norm_query(s)
            if k and k not in seen:
                seen.add(k)
                out.append(s)
    return out


def _main_winners(main_db_path, limit=6):
    """主库赢家参考投影（v4.3 S1-A）：需求优先 + 画像补足；不含邮箱/联系人/原信/内部计划。"""
    LAST_WINNER_WARNINGS.clear()
    try:
        rows = sdb.read_winner_candidates(main_db_path or sdb.MAIN_DB, limit=limit)
    except Exception as e:  # noqa: BLE001
        msg = "read_winner_candidates 异常（%s: %s）" % (type(e).__name__, e)
        LAST_WINNER_WARNINGS.append(msg)
        logger.warning("shadow winner selection: %s", msg)
        rows = []
    out = []
    for r in rows:
        try:
            v = lw._winner_view(r)
        except Exception:  # noqa: BLE001
            v = {"id": r.get("id"), "name": r.get("name") or r.get("company") or "",
                 "company": r.get("company") or "", "domain": r.get("domain") or "",
                 "root_domain": r.get("root_domain") or "", "location": r.get("location") or "",
                 "f_what": r.get("f_what") or "", "suppliers": r.get("suppliers") or "",
                 "bucket": r.get("bucket") or "", "priority": ""}
        kind = str(r.get("sample_kind") or "profile").strip().lower()
        if kind not in ("demand", "profile"):
            kind = "profile"
        proj = {
            "id": v.get("id"),
            "name": v.get("name") or v.get("company") or "",
            "company": v.get("company") or "",
            "domain": v.get("domain") or "",
            "root_domain": v.get("root_domain") or "",
            "location": v.get("location") or "",
            "f_what": v.get("f_what") or "",
            "suppliers": v.get("suppliers") or "",
            "bucket": v.get("bucket") or "",
            "priority": v.get("priority") or "",
            "source": "main",
            "sample_kind": kind,
            "opp_stage": str(r.get("opp_stage") or "").strip()[:40] if kind == "demand" else "",
            "need_summary": (sdb.sanitize_need_summary(r.get("need_summary"), 120)
                             if kind == "demand" else ""),
        }
        out.append(proj)
        if len(out) >= int(limit):
            break
    return out


def _shadow_winners(con, limit=6):
    if "candidates" not in _tables(con):
        return []
    try:
        rows = _dict_rows(
            con,
            "SELECT * FROM candidates WHERE COALESCE(status,'') NOT IN ('rejected','parked_qdd') "
            "AND COALESCE(bucket,'')='terminal' AND ("
            "(COALESCE(verified_email,'')<>'' AND LOWER(COALESCE(verify_status,'')) IN ('valid','safe','role_account')) "
            "OR COALESCE(delivered_on,'')<>'' OR COALESCE(sent_on,'')<>'') "
            "ORDER BY COALESCE(score,0) DESC, id DESC LIMIT ?", (int(limit),))
    except sqlite3.Error:
        rows = []
    out = []
    for r in rows:
        try:
            v = lw._winner_view(r)
        except Exception:  # noqa: BLE001
            v = {"id": r.get("id"), "name": r.get("name") or r.get("company") or "",
                 "company": r.get("company") or "", "domain": r.get("domain") or "",
                 "root_domain": r.get("root_domain") or "", "location": r.get("location") or "",
                 "f_what": r.get("f_what") or "", "suppliers": r.get("suppliers") or ""}
        v["source"] = "shadow"
        out.append(v)
    return out


def _main_feedback(main_db_path):
    try:
        rows = sdb.read_feedback_node_attribution(main_db_path or sdb.MAIN_DB)
    except Exception:  # noqa: BLE001
        rows = []
    return rows[-12:]


def _main_zero_output_nodes(main_db_path):
    out = set(lw.ZERO_OUTPUT_NODES)
    con = _main_ro_conn(main_db_path)
    try:
        tabs = _tables(con)
        if "query_queue" in tabs and "candidates" in tabs:
            done = {str(r[0] or "").strip() for r in con.execute(
                "SELECT DISTINCT COALESCE(tree_node_id,'') FROM query_queue "
                "WHERE status='done' AND COALESCE(tree_node_id,'')<>''").fetchall()}
            live = {str(r[0] or "").strip() for r in con.execute(
                "SELECT DISTINCT COALESCE(tree_node_id,'') FROM candidates "
                "WHERE COALESCE(status,'') NOT IN ('rejected','parked_qdd') "
                "AND COALESCE(tree_node_id,'')<>''").fetchall()}
            out |= {x for x in done if x and x not in live}
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return sorted(out)


def _shadow_avoid(con, main_db_path):
    pruned_niche = []
    pruned_query_nodes = []
    lexical_queries = []
    stopped = []
    tabs = _tables(con)
    if "tree_nodes" in tabs:
        for r in _dict_rows(con, "SELECT id, trunk, label, hypothesis, parent_id, status FROM tree_nodes "
                                  "WHERE status IN ('pruned','pruned_niche','pruned_query') ORDER BY id"):
            rec = {"id": r.get("id") or "", "trunk": r.get("trunk") or "",
                   "label": r.get("label") or "", "hypothesis": r.get("hypothesis") or "",
                   "status": r.get("status") or "",
                   "prune_type": ("pruned_query" if r.get("status") == "pruned_query" else "pruned_niche")}
            if _is_niche_pruned(r.get("status")):
                pruned_niche.append(rec)
            else:
                pruned_query_nodes.append(rec)
    if pruned_query_nodes and "query_queue" in tabs:
        qids = [r["id"] for r in pruned_query_nodes]
        ph = ",".join("?" * len(qids))
        for r in _dict_rows(
                con, "SELECT COALESCE(query,'') AS query, tree_node_id FROM query_queue "
                     "WHERE tree_node_id IN (%s) ORDER BY id" % ph, tuple(qids)):
            q = str(r.get("query") or "").strip()
            if q:
                lexical_queries.append({"query": q, "tree_node_id": r.get("tree_node_id") or ""})
    if "living_water_batches" in tabs:
        qq_cols = _cols(con, "query_queue") if "query_queue" in tabs else set()
        for b in _dict_rows(con, "SELECT * FROM living_water_batches WHERE status='stopped' "
                                 "ORDER BY id DESC LIMIT 20"):
            qs = []
            if "batch_id" in qq_cols:
                qs = [str(r.get("query") or "") for r in _dict_rows(
                    con, "SELECT query FROM query_queue WHERE batch_id=? ORDER BY id", (b["id"],))]
            stopped.append({"code": b.get("code") or "", "mode": b.get("mode") or "",
                            "target_tree_node_id": b.get("target_tree_node_id") or "",
                            "parent_tree_node_id": b.get("parent_tree_node_id") or "",
                            "hypothesis": b.get("hypothesis") or "",
                            "decision_note": b.get("decision_note") or "", "queries": qs})
    main_zero = _main_zero_output_nodes(main_db_path)
    lex_texts = [x["query"] for x in lexical_queries]
    return {"stopped_batches": stopped, "shadow_pruned_nodes": pruned_niche,
            "shadow_pruned_query_nodes": pruned_query_nodes,
            "lexical_avoid_queries": lexical_queries,
            "lexical_avoid_query_texts": lex_texts,
            "main_zero_output_nodes": main_zero,
            "zero_output_nodes_must_avoid": sorted(set(main_zero) | set(lw.ZERO_OUTPUT_NODES))}


def _active_sandbox_count(con, exclude_batch_id=None):
    if "living_water_batches" not in _tables(con):
        return 0
    sql = ("SELECT COUNT(*) FROM living_water_batches WHERE mode IN ('new_branch','new_tree','sandbox') "
           "AND status IN ('approved','running')")
    args = []
    if exclude_batch_id is not None:
        sql += " AND id<>?"
        args.append(int(exclude_batch_id))
    return int(con.execute(sql, args).fetchone()[0] or 0)


# ─────────────────────────── 提议上下文 / Prompt / 生成 ───────────────────────────
def _resolve_new_tree_params(template=None, trunk=None, branch_slug=None, trunk_label=None,
                             branch_label=None, label=None):
    key = str(template or "").strip().lower()
    tmpl = None
    if key:
        tmpl = NEW_TREE_TEMPLATES.get(key)
        if not tmpl:
            raise ShadowTreeError("未知模板：%s（可选 %s）" % (template, " / ".join(NEW_TREE_TEMPLATES)),
                                  400, "bad_template")
    tslug = _validate_slug(trunk or (tmpl or {}).get("slug"), "trunk")
    bslug = _validate_slug(branch_slug or (tmpl or {}).get("branch_slug"), "branch_slug")
    tlabel = _clean_text(trunk_label or (tmpl or {}).get("label") or label or tslug, 200)
    blabel = _clean_text(branch_label or (tmpl or {}).get("branch_label") or bslug, 200)
    return tslug, tlabel, bslug, blabel, tmpl


def prepare_propose(con, mode, target_tree_node_id=None, parent_tree_node_id=None,
                    trunk=None, branch_slug=None, label=None, branch_label=None,
                    trunk_label=None, template=None, bucket_hint="terminal",
                    trigger_type=None, hypothesis="", seed_candidate_ids=None,
                    count=None, instruction="", today=None, main_db_path=None):
    """校验三模式并准备跨库上下文（只读主库 + 影子库）；供 API 在调 LLM 前关闭 DB。"""
    mode = str(mode or "").strip().lower()
    if mode not in MODES:
        raise ShadowTreeError("mode 只允许 fission / new_branch / new_tree", 400, "bad_mode")
    bucket_hint = str(bucket_hint or "terminal").strip().lower()
    if bucket_hint not in ("terminal", "channel"):
        raise ShadowTreeError("bucket_hint 只允许 terminal / channel", 400, "bad_bucket")
    try:
        want = int(count) if count not in (None, "") else (6 if mode != "fission" else 4)
    except (TypeError, ValueError):
        raise ShadowTreeError("count 必须是 1–6 的整数", 400, "bad_count")
    want = max(MIN_BATCH_WORDS, min(MAX_BATCH_WORDS, want))
    trig = str(trigger_type or "").strip().lower()
    if not trig:
        trig = {"fission": "winner_fission", "new_branch": "manual_new_branch",
                "new_tree": "manual_new_tree"}[mode]
    if trig not in TRIGGER_TYPES:
        raise ShadowTreeError("trigger_type 只允许 %s" % " / ".join(TRIGGER_TYPES), 400, "bad_trigger")
    if mode in ACTIVE_SANDBOX_MODES and _active_sandbox_count(con) >= MAX_ACTIVE_SANDBOX:
        raise ShadowTreeError(
            "并行活跃沙盒已达上限（%d 个）；请先转正或止损现有沙盒" % MAX_ACTIVE_SANDBOX,
            409, "sandbox_limit")

    target = str(target_tree_node_id or "").strip()
    parent = str(parent_tree_node_id or "").strip()
    trunk_slug = str(trunk or "").strip()
    bslug = str(branch_slug or "").strip()
    tlabel, blabel = "", ""
    tmpl = None
    if mode == "fission":
        if not target:
            raise ShadowTreeError("fission 必须指定 target_tree_node_id", 400, "missing_target")
        row = _get_node(con, target)
        if _is_niche_pruned(row.get("status")):
            raise ShadowTreeError("目标节点赛道已证伪剪枝，不可裂变（可先唤醒）：%s" % target, 409, "node_pruned")
        parent = parent or target
        trunk_slug = row.get("trunk") or (target.split("/", 1)[0] if "/" in target else target)
        bslug = target.split("/", 1)[1] if "/" in target else target
        tlabel = row.get("label") or trunk_slug
        blabel = row.get("label") or bslug
    elif mode == "new_branch":
        parent_node = None
        if parent:
            prow0 = _get_node(con, parent, required=False)
            if prow0 and prow0.get("level") == "trunk":
                trunk_slug = trunk_slug or prow0["id"]
                parent = prow0["id"]
            elif prow0:
                parent_node = prow0
                trunk_slug = trunk_slug or (prow0.get("trunk") or "")
        if parent_node is None and target and "/" in target:
            tpart, bpart = target.split("/", 1)
            trunk_slug = trunk_slug or tpart
            bslug = bslug or bpart
        if not bslug and target and "/" not in target:
            bslug = target
        if not trunk_slug and parent and "/" not in parent:
            trunk_slug = parent
        if not trunk_slug or not bslug:
            raise ShadowTreeError("new_branch 必须提供已有树干 trunk 与语义 branch_slug", 400, "missing_branch")
        trunk_slug = _validate_slug(trunk_slug, "trunk")
        bslug = _validate_slug(bslug, "branch_slug")
        trunk_row = _get_node(con, trunk_slug, required=False)
        if not trunk_row or trunk_row.get("level") != "trunk":
            raise ShadowTreeError("树干不存在：%s" % trunk_slug, 404, "trunk_not_found")
        if parent_node is not None:
            if str(parent_node.get("trunk") or "") != trunk_slug:
                raise ShadowTreeError("父节点不属于树干 %s" % trunk_slug, 400, "parent_trunk_mismatch")
            if str(parent_node.get("level") or "") not in ("branch", "sub_branch", "leaf"):
                raise ShadowTreeError("仅允许在 branch / sub_branch / leaf 下挂子枝：%s" % parent_node["id"],
                                      400, "bad_parent_level")
            if _is_pruned(parent_node.get("status")):
                raise ShadowTreeError("父节点已剪枝，不可挂子枝：%s" % parent_node["id"],
                                      409, "parent_pruned")
            parent = parent_node["id"]
            target = "%s/%s" % (parent, bslug)
        else:
            parent = parent or trunk_slug
            target = "%s/%s" % (trunk_slug, bslug)
        if _get_node(con, target, required=False):
            raise ShadowTreeError("分支节点已存在：%s" % target, 409, "node_exists")
        blabel = _clean_text(branch_label or label or bslug, 200)
        tlabel = trunk_row.get("label") or trunk_slug
    else:  # new_tree
        trunk_slug, tlabel, bslug, blabel, tmpl = _resolve_new_tree_params(
            template=template, trunk=trunk or trunk_slug, branch_slug=branch_slug or bslug,
            trunk_label=trunk_label or label, branch_label=branch_label, label=label)
        if _get_node(con, trunk_slug, required=False):
            raise ShadowTreeError("树干已存在：%s" % trunk_slug, 409, "trunk_exists")
        target = "%s/%s" % (trunk_slug, bslug)
        if _get_node(con, target, required=False):
            raise ShadowTreeError("分支节点已存在：%s" % target, 409, "node_exists")
        parent = parent or trunk_slug

    hy = _clean_text(hypothesis or (tmpl or {}).get("hypothesis") or "", 2000)
    instruction = _clean_text(instruction, 1000)
    seeds = lw._as_int_list(seed_candidate_ids)
    main_winners = _main_winners(main_db_path, limit=6)
    shadow_winners = _shadow_winners(con, limit=6)
    feedback = _main_feedback(main_db_path)
    avoid = _shadow_avoid(con, main_db_path)
    lexical = [x.get("query") for x in (avoid.get("lexical_avoid_queries") or []) if x.get("query")]
    existing = _merge_queries(_main_existing_queries(main_db_path), _shadow_existing_queries(con), lexical)
    return {
        "mode": mode,
        "trigger_type": trig,
        "target_tree_node_id": target,
        "parent_tree_node_id": parent,
        "trunk": trunk_slug,
        "branch_slug": bslug,
        "trunk_label": tlabel,
        "branch_label": blabel,
        "label": blabel,
        "bucket_hint": bucket_hint,
        "hypothesis": hy,
        "instruction": instruction,
        "seed_candidate_ids": seeds,
        "count": want,
        "code": lw._next_batch_code(con, today=today),
        "winners": main_winners + shadow_winners,
        "main_winners": main_winners,
        "shadow_winners": shadow_winners,
        "winner_selection_warnings": (list(sdb.LAST_WINNER_SELECTION_WARNINGS)
                                      + list(LAST_WINNER_WARNINGS)),
        "feedback": feedback,
        "avoid": avoid,
        "existing_queries": existing,
        "template": tmpl.copy() if tmpl else None,
    }


def build_prompt(ctx):
    mode = ctx["mode"]
    want = ctx["count"]
    system_prompt = (
        "你是尖兵外贸获客的 v4.0-Shadow 影子轨活水词生成器。"
        "只输出严格 JSON 对象：{\"queries\": [\"...\"]}，不要解释、不要 markdown。"
        "每条 query 是可直接交给 Tavily 的高信噪比商业站查询词；"
        "禁止与已有 query 重复或高度相似；禁止重走已止损方向、已剪枝节点与 0 产出节点。"
        "搜索终端整机厂时，不要强行用引号绑死 \"servo motor\" / \"actuator\" 等内部零件词；"
        "优先使用行业产品词 + 商业实体锚点（manufacturer / OEM / studio / Hersteller / fabricant）。"
        "禁区红线：不碰飞特 FEETECH 欧洲存量经销商；不主动开发敏感军用无人机业务。"
    )
    avoid = ctx.get("avoid") or {}
    payload = {
        "mode": mode,
        "target_tree_node_id": ctx.get("target_tree_node_id") or "",
        "parent_tree_node_id": ctx.get("parent_tree_node_id") or "",
        "trunk": ctx.get("trunk") or "",
        "branch_slug": ctx.get("branch_slug") or "",
        "trunk_label": ctx.get("trunk_label") or "",
        "branch_label": ctx.get("branch_label") or "",
        "bucket_hint": ctx.get("bucket_hint") or "terminal",
        "hypothesis": ctx.get("hypothesis") or "",
        "extra_instruction": ctx.get("instruction") or "",
        "template": ctx.get("template") or None,
        "max_queries": want,
        "reference_winners_main": ctx.get("main_winners") or [],
        "reference_winners_shadow": ctx.get("shadow_winners") or [],
        "real_feedback_main": ctx.get("feedback") or [],
        "winner_selection_warnings": ctx.get("winner_selection_warnings") or [],
        "avoid_stopped_batches": avoid.get("stopped_batches") or [],
        "shadow_pruned_nodes_must_avoid": avoid.get("shadow_pruned_nodes") or [],
        "shadow_pruned_query_nodes": avoid.get("shadow_pruned_query_nodes") or [],
        "lexical_avoid_queries_must_avoid": avoid.get("lexical_avoid_query_texts") or [],
        "main_zero_output_nodes_must_avoid": avoid.get("main_zero_output_nodes") or [],
        "zero_output_nodes_must_avoid": avoid.get("zero_output_nodes_must_avoid") or [],
        "existing_queries_must_not_duplicate": ctx.get("existing_queries") or [],
        "prohibited_redlines": [
            "不碰飞特 FEETECH 欧洲存量经销商",
            "不主动开发敏感军用无人机业务",
            "不生成博客/新闻/图库/电商平台聚合页",
            "不强行用引号绑死 servo motor / actuator 等内部零件词",
        ],
    }
    rules = [
        "最多输出 %d 条 query（硬上限 6，最少 1）；只返回严格 JSON。" % want,
        "搜索终端整机厂：优先行业产品词 + 商业实体锚点（manufacturer / OEM / studio / Hersteller / fabricant）；"
        "不要强行用引号绑死 \"servo motor\" / \"actuator\" 等内部零件词。",
        "禁止重复或高度仿写 existing_queries_must_not_duplicate 与 lexical_avoid_queries_must_avoid（词路跑偏的失败词）；必须避开 pruned_niche/stopped/0 产出方向；pruned_query 仅词法避坑不封杀赛道，可换词路重试。",
        "reference_winners_main 中 sample_kind=demand 是主库人工维护的真实需求/商机（带 opp_stage 与脱敏 need_summary），同类需求优先；sample_kind=profile 只是画像参考，不能作为购买证据；终端试验不得把 channel_parked 渠道样本计为终端客户，渠道批次不得把终端样本计为渠道。",
        "不碰飞特 FEETECH 欧洲存量经销商；不主动开发敏感军用无人机。",
    ]
    if mode == "fission":
        rules += [
            "这是「老枝/已转正枝裂变」：围绕当前节点 %s 的真实产品线、型号、多语种商业站词横向扩词；" % ctx.get("target_tree_node_id"),
            "参考 reference_winners_main / reference_winners_shadow 与 real_feedback_main 的真实痛点。",
        ]
    elif mode == "new_branch":
        rules += [
            "这是「现有树干开语义新枝」：新分支 %s（%s），hypothesis=%s。" % (
                ctx.get("target_tree_node_id"), ctx.get("branch_label"), ctx.get("hypothesis") or "—"),
            "围绕该语义分支找客户，不再生成无含义的 lw-YYYYMMDD-NN 临时编号方向。",
        ]
    else:
        rules += [
            "这是「开辟全新树干 + 首个验证枝」：新树干 %s（%s），首枝 %s（%s）。" % (
                ctx.get("trunk"), ctx.get("trunk_label"), ctx.get("target_tree_node_id"), ctx.get("branch_label")),
            "按 template / hypothesis 生成 6 条可用于验证该新树方向的词；参考主库与影子库赢家，但不要照抄老树方向。",
        ]
    payload["mode_rules"] = rules
    user_prompt = "请按下面的上下文生成影子轨候选词，只返回 JSON：\n" + json.dumps(
        payload, ensure_ascii=False, indent=1)
    return system_prompt, user_prompt


def generate_propose_queries(ctx, llm_fn=None):
    system_prompt, user_prompt = build_prompt(ctx)
    fn = llm_fn or llm_client.chat_json
    data = fn(system_prompt, user_prompt)
    if not isinstance(data, dict):
        raise ShadowTreeError("LLM 返回不是 JSON 对象", 502, "llm_bad_json")
    raw = data.get("queries")
    if raw is None:
        raw = data.get("words")
    if not isinstance(raw, list):
        raise ShadowTreeError("LLM 返回缺少 queries 数组", 502, "llm_bad_queries")
    avoid = ctx.get("avoid") or {}
    _base_existing = list(ctx.get("existing_queries") or []) + list(avoid.get("lexical_avoid_query_texts") or [])
    existing_norm = [lw._norm_query(x) for x in _base_existing if lw._norm_query(x)]
    selected, selected_norm = [], []
    dropped = 0
    for item in raw:
        if isinstance(item, dict):
            q = item.get("query") or item.get("text") or item.get("q") or ""
        else:
            q = item
        s = lw._strip_wrapping_quotes(q)
        if not s:
            continue
        n = lw._norm_query(s)
        if not n:
            continue
        if any(n == e or lw._queries_similar(n, e) for e in existing_norm):
            dropped += 1
            continue
        if any(n == e or lw._queries_similar(n, e) for e in selected_norm):
            dropped += 1
            continue
        selected.append(s)
        selected_norm.append(n)
        if len(selected) >= ctx["count"]:
            break
    if not selected:
        raise ShadowTreeError("跨库去重后没有新的可入库查询词", 409, "no_new_queries")
    return {"queries": selected, "dropped_duplicates": dropped, "raw_count": len(raw)}


# ─────────────────────────── 指标 / 评估（影子库内，不调 daily_card） ───────────────────────────
_MULTI_SUFFIX = {"co.uk", "org.uk", "com.au", "net.au", "co.jp", "co.nz", "com.br",
                 "com.cn", "com.hk", "com.tw", "co.kr", "co.in", "com.tr", "com.mx",
                 "co.za", "com.sg"}


def _canonical_domain(value):
    s = str(value or "").strip().lower().strip(".")
    if not s:
        return ""
    if "://" in s:
        s = s.split("://", 1)[1]
    s = s.split("/", 1)[0].split(":", 1)[0].strip(".")
    if s.startswith("www."):
        s = s[4:]
    parts = [p for p in s.split(".") if p]
    if len(parts) > 2:
        tail2 = ".".join(parts[-2:])
        if tail2 in _MULTI_SUFFIX and len(parts) >= 3:
            return ".".join(parts[-3:])
        return ".".join(parts[-2:])
    return ".".join(parts)


def _domain_of(r):
    return _canonical_domain(r.get("root_domain") or r.get("domain") or "")


def _is_reply_result(result):
    s = str(result or "")
    return any(k in s for k in REPLY_KEYWORDS)


# ─────────────────────────── 影子侧质量门禁（只读，不改 B 线 classify） ───────────────────────────
SHADOW_PEER_PATTERNS = (
    "lewansoul", "hiwonder", "feetech", "dspower", "fashionstar", "yfrobot", "sinoedtech",
)
SHADOW_NOISE_DOMAIN_PATTERNS = (
    "robotspoint", "humanoidmaxalliance", "ces2026",
    "linkedin.com", "indeed.com", "glassdoor.com", "crunchbase.com",
)
# 门户/新闻/招聘/财经类词根：域名按词边界全量扫；自由文本只扫标题且保留内容站点类词，
# 避免公司名/标题里含 jobs / financial（如 Steve Jobs Robotics、ABC Financial）被误杀。
_PORTAL_DOMAIN_RE = re.compile(
    r"(?<![a-z])(?:news|jobs?|careers?|recruit(?:ment|ing)?|hiring|salary|finance|financial|"
    r"directory|portal|linkedin|indeed|glassdoor|crunchbase|wikipedia|reddit)(?![a-z])"
    r"|新闻|招聘|求职|财经|目录|门户", re.I)
_PORTAL_TITLE_RE = re.compile(
    r"(?<![a-z])(?:news|directory|portal|linkedin|indeed|glassdoor|crunchbase|wikipedia|reddit)(?![a-z])"
    r"|新闻|目录|门户", re.I)


def _shadow_noise_reason(row):
    """影子评估/模拟卡池只读噪音过滤：同行原厂 / 门户 / 空壳站返回原因，正常返回 ''。

    不修改 B 线 tools/classify.py；被拦项不计入 live_terminal，也不进默认模拟卡池。
    """
    if row is None:
        return ""
    r = dict(row) if not isinstance(row, dict) else row
    dom = _domain_of(r) or str(r.get("domain") or "").strip().lower()
    dom = dom[4:] if dom.startswith("www.") else dom
    text = " ".join(str(r.get(k) or "") for k in (
        "root_domain", "domain", "website", "handle", "name", "company", "title")).lower()
    title = str(r.get("title") or "").lower()
    for pat in SHADOW_PEER_PATTERNS:
        if pat in text:
            return "peer_or_factory:%s" % pat
    for pat in SHADOW_NOISE_DOMAIN_PATTERNS:
        if pat in dom or pat in text:
            return "noise_domain:%s" % pat
    m = _PORTAL_DOMAIN_RE.search(dom) or _PORTAL_TITLE_RE.search(title)
    if m:
        return "portal_or_news:%s" % m.group(0)
    raw_title = str(r.get("title") or r.get("name") or r.get("company") or "").strip()
    has_title = bool(raw_title) and raw_title.lower() not in (dom, "unknown", "untitled", "n/a", "-")
    has_body = any(_clean_text(r.get(k), 200) for k in ("f_what", "f_hook", "f_pain", "bio", "summary"))
    email = " ".join(str(r.get(k) or "").strip() for k in ("verified_email", "emails")).strip()
    if not has_title and not has_body and not email:
        return "empty_shell_no_title_no_email"
    return ""


EXPLORATION_RULE_VERSION = "exploration_v2"
VERIFICATION_POLICY = "main_only"


def _safe_nonneg_int(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def normalize_bucket(bucket):
    b = str(bucket or "terminal").strip().lower()
    if b in ("channel", "channel_parked", "channel-parked"):
        return "channel"
    return "terminal"


def evaluate_exploration_verdict(counts, phase="complete", bucket="terminal",
                                 evidence_refs=None):
    """探索判定 v2（绿/黄/红/白/蓝 = green/yellow/red/insufficient/incomplete）。

    纯函数：先看数据完整性(phase)，再看业务结论。规则版本 exploration_v2；
    不依赖 Reoon/verified_ok；red 只建议停词，不自动剪行业/国家/需求子树。
    """
    c = counts or {}
    Q = _safe_nonneg_int(c.get("Q", c.get("q", 0)))
    N = _safe_nonneg_int(c.get("N", c.get("n", 0)))
    S = _safe_nonneg_int(c.get("S", c.get("s", 0)))
    R = _safe_nonneg_int(c.get("R", c.get("r", 0)))
    E = _safe_nonneg_int(c.get("E", c.get("e", 0)))
    F = _safe_nonneg_int(c.get("F", c.get("f", 0)))
    U = _safe_nonneg_int(c.get("U", c.get("u", 0)))
    if U == 0 and N > S:
        U = N - S
    b = normalize_bucket(bucket)
    ph = str(phase or "complete").strip().lower()
    cov_sn = round(S / float(N), 4) if N else None
    cov_er = round(E / float(R), 4) if R else None
    cov_fr = round(F / float(R), 4) if R else None
    cov_rs = round(R / float(S), 4) if S else None
    rel_per_q = round(R / float(Q), 4) if Q else None
    coverage = {
        "S_over_N": cov_sn, "E_over_R": cov_er, "F_over_R": cov_fr,
        "R_over_S": cov_rs, "relevant_per_query": rel_per_q,
        "contact_evidence_union_known": False,
    }
    reasons = []
    if ph in ("running", "collecting", "enriching", "pending", "in_progress"):
        verdict = "running"
        reasons = ["running_in_progress"]
    elif ph in ("cancelled", "stopped"):
        verdict = "incomplete"
        reasons = ["manual_stopped", "incomplete_" + ph]
    elif ph in ("provider_error", "budget_exhausted", "failed", "partial",
                "incomplete", "timeout", "rate_limited"):
        verdict = "incomplete"
        reasons = ["incomplete_" + ph]
    elif ph != "complete":
        verdict = "incomplete"
        reasons = ["incomplete_unknown_phase:" + ph]
    else:
        if R >= 2 and E >= 1:
            verdict = "green"
            reasons = ["green_r_ge_2_e_ge_1"]
        elif R >= 1:
            verdict = "yellow"
            reasons = ["yellow_r_ge_1"]
            if E == 0:
                reasons.append("no_credible_email")
            if F > 0 and E == 0:
                reasons.append("form_only_contact")
            if R == 1:
                reasons.append("single_relevant_company")
        elif Q >= 3 and S >= 12 and N > 0 and (S / float(N)) >= 0.8:
            verdict = "red"
            reasons = ["red_low_yield_words", "suggest_stop_words_only"]
        else:
            verdict = "insufficient"
            reasons = ["insufficient_sample"]
            if Q < 3:
                reasons.append("q_lt_3")
            if N == 0:
                reasons.append("no_new_domains")
            elif S < 12:
                reasons.append("s_lt_12")
            elif (S / float(N)) < 0.8:
                reasons.append("coverage_lt_80")
    return {
        "rule_version": EXPLORATION_RULE_VERSION,
        "verdict": verdict,
        "phase": ph,
        "bucket": b,
        "reason_codes": reasons,
        "counts": {"Q": Q, "N": N, "S": S, "R": R, "E": E, "F": F, "U": U},
        "coverage": coverage,
        "evidence_refs": list(evidence_refs or []),
        "verification_policy": VERIFICATION_POLICY,
        "verification_applicable": False,
    }


def _row_public_emails(row):
    raw = " ".join(str(row.get(k) or "") for k in ("verified_email", "emails"))
    out = []
    for part in re.split(r"[\s,;<>]+", raw.strip().lower()):
        em = part.strip("'\"()[]")
        if em and "@" in em and "." in em.split("@")[-1] and em not in out:
            out.append(em)
    return out


def _row_credible_email(row):
    bad = {"invalid", "spamtrap", "inbox_full", "catch_all", "no_guess_hit",
           "guessed", "pattern", "inferred", "bounced"}
    if str(row.get("verify_status") or "").strip().lower() in bad:
        return False
    if str(row.get("email_status") or "").strip().lower() in ("guessed", "pattern", "inferred", "invalid"):
        return False
    return bool(_row_public_emails(row))


_FORM_URL_RE = re.compile(r"(contact|kontakt|contacto|impressum|imprint|inquiry|enquiry|quote|rfq|form|联系|留言|get-in-touch|reach-us)", re.I)
_BAD_FORM_URL_RE = re.compile(r"(\.pdf$|\.jpe?g$|\.png$|\.webp$|/blog|/news|/article|/press/|/post/|/docs/|/video/|indexlist|/company/|/firm/|/corp/)", re.I)


def _row_has_form(row):
    """只有已 enrich（fetched=1）且检测到真实联系表单/表单 URL 才算 form。"""
    if not row:
        return False
    try:
        if int(row.get("fetched") or 0) != 1:
            return False
    except (TypeError, ValueError):
        return False
    for k in ("has_form", "contact_form"):
        v = row.get(k)
        if v in (1, True, "1", "true", "True", "yes", "YES"):
            return True
    if str(row.get("contact_kind") or "").strip().lower() == "form":
        return True
    for k in ("form_url", "contact_url"):
        u = str(row.get(k) or "").strip()
        if u and _FORM_URL_RE.search(u) and not _BAD_FORM_URL_RE.search(u):
            return True
    txt = str(row.get("f_contact") or "").lower()
    return any(k in txt for k in ("form", "表单", "contact form"))


def _row_app_evidence(row):
    return bool(_clean_text(row.get("f_what") or row.get("f_hook") or row.get("f_pain")
                            or row.get("summary") or row.get("bio") or "", 240))


def _row_relevant(row, noise=""):
    st = str(row.get("status") or "").strip().lower()
    if st in ("rejected", "parked_qdd"):
        return False
    b = str(row.get("bucket") or "").strip().lower()
    if b not in ("terminal", "channel_parked", "channel"):
        return False
    if noise or _shadow_noise_reason(row):
        return False
    return _row_app_evidence(row)


def _row_screened(row, noise=""):
    """仅真正完成 enrich（fetched=1）且 classify 产出桶位/备注/背调的样本计入 screened。"""
    if noise:
        return False
    try:
        if int(row.get("fetched") or 0) != 1:
            return False
    except (TypeError, ValueError):
        return False
    bucket = str(row.get("bucket") or "").strip().lower()
    if bucket in ("terminal", "channel", "channel_parked", "hard_reject"):
        return True
    note = str(row.get("note") or "").lower()
    if "deep_probe" in note or "分流:" in note:
        return True
    return _row_app_evidence(row)


def _candidate_metrics(con, cand_ids, exclude_domains=None):
    ids = sorted({int(x) for x in (cand_ids or []) if x is not None})
    excluded = {_canonical_domain(x) for x in (exclude_domains or set()) if _canonical_domain(x)}
    base = {"new_domains": 0, "live_terminal": 0, "live_rate": 0.0, "with_email": 0,
            "verified_ok": 0, "drafted": 0, "replied": 0, "non_anim_live_terminal": 0,
            "candidates": 0, "screened_domains": 0, "uncertain_domains": 0,
            "relevant_domains": 0, "relevant_terminal": 0, "relevant_channel": 0,
            "email_evidence": 0, "form_evidence": 0,
            "email_terminal": 0, "email_channel": 0, "form_terminal": 0, "form_channel": 0,
            "evidence_refs": []}
    if not ids or "candidates" not in _tables(con):
        return base
    ph = ",".join("?" * len(ids))
    rows = _dict_rows(con, "SELECT * FROM candidates WHERE id IN (%s)" % ph, tuple(ids))
    if excluded:
        rows = [r for r in rows if _domain_of(r) not in excluded]
    noise_by_id = {r.get("id"): _shadow_noise_reason(r) for r in rows}
    domains, live_rows = set(), []
    domain_rows = {}
    for r in rows:
        d = _domain_of(r)
        if d:
            domains.add(d)
            domain_rows.setdefault(d, []).append(r)
        st = str(r.get("status") or "")
        if (st not in ("rejected", "parked_qdd")
                and str(r.get("bucket") or "").lower() == "terminal"
                and not noise_by_id.get(r.get("id"))):
            live_rows.append(r)
    noise_domains = {d for d, drows in domain_rows.items()
                     if drows and all(noise_by_id.get(r.get("id")) for r in drows)}
    domains -= noise_domains
    live_domains = {_domain_of(r) for r in live_rows if _domain_of(r)}
    with_email = sum(1 for r in live_rows
                     if (r.get("verified_email") or "").strip() or (r.get("emails") or "").strip())
    verified_ok = sum(1 for r in live_rows
                      if (r.get("verified_email") or "").strip()
                      and str(r.get("verify_status") or "").lower() in ("valid", "safe", "role_account"))
    drafted_ids = set()
    if "outreach_drafts" in _tables(con):
        drafted_ids = {r[0] for r in con.execute(
            "SELECT DISTINCT candidate_id FROM outreach_drafts WHERE candidate_id IN (%s)" % ph,
            tuple(ids)).fetchall()}
    drafted = sum(1 for r in rows
                  if (r.get("delivered_on") or "").strip() or (r.get("sent_on") or "").strip()
                  or int(r["id"]) in drafted_ids)
    replied_ids = set()
    if "feedback" in _tables(con):
        for fr in _dict_rows(con, "SELECT candidate_id, result FROM feedback WHERE candidate_id IN (%s)" % ph,
                             tuple(ids)):
            if _is_reply_result(fr.get("result")):
                replied_ids.add(int(fr["candidate_id"]))

    screened, relevant, email_set, form_set = set(), set(), set(), set()
    rel_term, rel_chan, email_term, email_chan = set(), set(), set(), set()
    form_term, form_chan = set(), set()
    refs = []
    for d, drows in domain_rows.items():
        if d in noise_domains:
            continue
        noises = {r.get("id"): noise_by_id.get(r.get("id"), "") for r in drows}
        if any(_row_screened(r, noises.get(r.get("id"), "")) for r in drows):
            screened.add(d)
        ref = None
        for r in drows:
            noise = noises.get(r.get("id"), "")
            if not _row_relevant(r, noise):
                continue
            b = str(r.get("bucket") or "").lower()
            target = "channel" if b in ("channel_parked", "channel") else "terminal"
            relevant.add(d)
            if target == "channel":
                rel_chan.add(d)
            else:
                rel_term.add(d)
            if _row_credible_email(r):
                email_set.add(d)
                if target == "channel":
                    email_chan.add(d)
                else:
                    email_term.add(d)
            if _row_has_form(r):
                form_set.add(d)
                if target == "channel":
                    form_chan.add(d)
                else:
                    form_term.add(d)
            if ref is None:
                ref = {
                    "domain": d, "candidate_id": r.get("id"), "bucket": r.get("bucket") or "",
                    "f_what": _clean_text(r.get("f_what"), 120),
                    "has_credible_email": _row_credible_email(r),
                    "has_form": _row_has_form(r),
                    "found_on": str(r.get("found_on") or r.get("enriched_on") or ""),
                }
        if ref:
            refs.append(ref)
    nd, lt = len(domains), len(live_rows)
    return {"new_domains": nd, "live_terminal": lt,
            "live_rate": round(len(live_domains) / float(nd), 4) if nd else 0.0,
            "with_email": with_email, "verified_ok": verified_ok,
            "drafted": drafted, "replied": len(replied_ids),
            "non_anim_live_terminal": lt, "candidates": len(rows),
            "screened_domains": len(screened),
            "uncertain_domains": max(0, nd - len(screened)),
            "relevant_domains": len(relevant),
            "relevant_terminal": len(rel_term), "relevant_channel": len(rel_chan),
            "email_evidence": len(email_set), "form_evidence": len(form_set),
            "email_terminal": len(email_term), "email_channel": len(email_chan),
            "form_terminal": len(form_term), "form_channel": len(form_chan),
            "evidence_refs": refs[:50]}


def _batch_dedupe_info(con, batch_id, cids, main_db_path=None, main_dups_cache=None):
    """A09：主库已存在域 / 跨批历史重复域排重，返回可查原因；新域才计入 N。

    main_dups_cache 为可选的已知主库域名集合，批量评估时复用单次主库读取，避免 N+1 全表扫。
    """
    ids = sorted({int(x) for x in (cids or []) if x is not None})
    info = {"raw_domains": 0, "new_domains": 0, "main_duplicate_domains": [],
            "historical_repeat_domains": [], "excluded_domains": [],
            "overlap_batches": {}, "reasons": {}, "delta_after_exclusion": 0,
            "main_dedupe_error": "", "degraded": False}
    if not ids:
        return info
    tabs = _tables(con)
    if "candidates" not in tabs:
        return info
    ph = ",".join("?" * len(ids))
    rows = _dict_rows(con, "SELECT id, COALESCE(root_domain,'') AS rd, COALESCE(domain,'') AS d "
                           "FROM candidates WHERE id IN (%s)" % ph, tuple(ids))
    dom_by_cid, domains = {}, set()
    for r in rows:
        d = _canonical_domain(r.get("rd") or r.get("d") or "")
        if d:
            dom_by_cid[int(r["id"])] = d
            domains.add(d)
    main_dups = set()
    main_dedupe_error = ""
    try:
        if main_dups_cache is None:
            main_domains = sdb.read_known_root_domains(main_db_path or sdb.MAIN_DB)
            main_canon = {_canonical_domain(x) for x in main_domains if _canonical_domain(x)}
        else:
            main_canon = {_canonical_domain(x) for x in main_dups_cache if _canonical_domain(x)}
        main_dups = {d for d in domains if d in main_canon}
    except Exception as exc:  # noqa: BLE001
        logger.warning("影子排重读取主库已知域名失败，主库排重降级跳过：%s: %s",
                       type(exc).__name__, exc)
        main_dups = set()
        main_dedupe_error = "%s: %s" % (type(exc).__name__, exc)
    hist = set()
    overlap_batches = {}
    if "candidate_nodes" in tabs and "query_queue" in tabs:
        try:
            links = _dict_rows(
                con,
                "SELECT cn.candidate_id, q.batch_id FROM candidate_nodes cn "
                "JOIN query_queue q ON q.id = cn.query_id WHERE cn.candidate_id IN (%s)" % ph,
                tuple(ids))
            for lk in links:
                cid = lk.get("candidate_id")
                bid = lk.get("batch_id")
                if cid is None or bid is None:
                    continue
                if int(bid) != int(batch_id):
                    d = dom_by_cid.get(int(cid))
                    if d:
                        hist.add(d)
                        overlap_batches.setdefault(d, set()).add(int(bid))
        except (sqlite3.Error, TypeError, ValueError):
            pass
    excluded = main_dups | hist
    new_domains = domains - excluded
    reasons = {}
    for d in sorted(excluded):
        rs = []
        if d in main_dups:
            rs.append("main_existing")
        if d in hist:
            rs.append("historical_repeat")
        reasons[d] = "+".join(rs)
    info.update({
        "raw_domains": len(domains), "new_domains": len(new_domains),
        "main_duplicate_domains": sorted(main_dups),
        "historical_repeat_domains": sorted(hist),
        "excluded_domains": sorted(excluded),
        "overlap_batches": {k: sorted(v) for k, v in sorted(overlap_batches.items())},
        "reasons": reasons,
        "delta_after_exclusion": len(domains) - len(new_domains),
        "main_dedupe_error": main_dedupe_error,
        "degraded": bool(main_dedupe_error),
    })
    return info


def _counts_for_bucket(m, bucket, q_done=None):
    m = m or {}
    b = normalize_bucket(bucket)
    N = int(m.get("new_domains") or 0)
    S = int(m.get("screened_domains") or 0)
    if b == "channel":
        R = int(m.get("relevant_channel") or 0)
        E = int(m.get("email_channel") or 0)
        F = int(m.get("form_channel") or 0)
    else:
        R = int(m.get("relevant_terminal") or 0)
        E = int(m.get("email_terminal") or 0)
        F = int(m.get("form_terminal") or 0)
    Q = int(m.get("queries_done") or 0) if q_done is None else int(q_done or 0)
    return {"Q": Q, "N": N, "S": min(S, N) if N else S, "R": R, "E": E, "F": F,
            "U": max(0, N - S)}


def _batch_queries(con, batch_id):
    return lw._batch_queries(con, batch_id)


def _event_dicts(con, where="", args=(), limit=None):
    return lw._event_dicts(con, where=where, args=args, limit=limit)


def _batch_eval_phase(batch_status, batch_queries):
    st = str(batch_status or "").strip().lower()
    if st in ("proposed", "approved", "running", "collecting", "enriching", "evaluating"):
        return "running"
    if st in ("stopped", "cancelled"):
        return "cancelled"
    if st in ("failed", "provider_error"):
        return "provider_error"
    if st == "evaluated":
        qs = [str(q.get("status") or "").strip().lower() for q in (batch_queries or [])]
        if not qs or all(x == "done" for x in qs):
            return "complete"
        if any(x in ("failed", "error", "provider_error") for x in qs):
            return "provider_error"
        if any(x in ("pending", "running") for x in qs):
            return "running"
        return "incomplete"
    return "incomplete"


EXTRA_DIAGNOSTIC_LABELS = {
    "insufficient_screened": ("有效取证不足 · 仅少量样本完成 enrich+classify", "warn",
                              "先补有效海外样本，勿直接按红牌止损"),
}


def _diag_objs_safe(codes):
    out = []
    for c in codes or []:
        if c in lw.DIAGNOSTIC_LABELS:
            out.extend(lw._diag_objs([c]))
        elif c in EXTRA_DIAGNOSTIC_LABELS:
            lab, lvl, advice = EXTRA_DIAGNOSTIC_LABELS[c]
            out.append({"code": c, "label": lab, "level": lvl, "advice": advice})
        else:
            out.append({"code": c, "label": c, "level": "warn", "advice": ""})
    return out


def evaluate_batch(con, batch_id, write_event=False, actor="system", note="", activity_path=None,
                   main_db_path=None, main_dups_cache=None):
    b = lw._get_batch(con, batch_id)
    qrows = b.get("queries") or []
    qids = [q["id"] for q in qrows]
    cand_by_query = {}
    if qids and "candidate_nodes" in _tables(con):
        ph = ",".join("?" * len(qids))
        for r in _dict_rows(con, "SELECT query_id, candidate_id FROM candidate_nodes WHERE query_id IN (%s)" % ph,
                            tuple(qids)):
            if r.get("query_id") is None:
                continue
            cand_by_query.setdefault(int(r["query_id"]), set()).add(int(r["candidate_id"]))
    all_cids = set()
    for s in cand_by_query.values():
        all_cids |= s
    # A09：主库已存在域/跨批历史重复域单列，不计入本轮新发现 N（也不刷绿）
    dedupe = _batch_dedupe_info(con, batch_id, all_cids, main_db_path=main_db_path,
                                main_dups_cache=main_dups_cache)
    excluded_domains = set(dedupe.get("excluded_domains") or [])
    bucket = normalize_bucket(b.get("bucket_hint") or "terminal")
    phase = _batch_eval_phase(b.get("status"), qrows)
    bm = _candidate_metrics(con, all_cids, exclude_domains=excluded_domains)
    done_total = sum(1 for q in qrows if (q.get("status") or "") == "done")
    bm.update({"queries_total": len(qrows), "queries_done": done_total})
    b_counts = _counts_for_bucket(bm, bucket, q_done=done_total)
    bv2 = evaluate_exploration_verdict(
        b_counts, phase=phase, bucket=bucket, evidence_refs=bm.get("evidence_refs") or [])
    green_light = bv2["verdict"] == "green"
    # v4.3：新结果不再进入 awaiting_verify；旧 verified_ok 仅保留历史实测值
    awaiting_verify = False
    bcodes = [c for c in lw._diagnostics(bm, done_total) if c != "healthy_ready_promote"]
    if green_light:
        bcodes.append("healthy_ready_promote")
    _N = int(bm.get("new_domains") or 0)
    _S = int(bm.get("screened_domains") or 0)
    if bv2.get("verdict") == "insufficient" or (
            not green_light and int(bv2.get("counts", {}).get("R") or 0) == 0
            and (_S < 12 or (_N > 0 and (_S / float(_N)) < 0.8))):
        bcodes = [c for c in bcodes if c not in ("too_broad_zero_live", "stop_recommended")]
        if "insufficient_screened" not in bcodes:
            bcodes.append("insufficient_screened")
    per_query = []
    for q in qrows:
        q_cids = cand_by_query.get(int(q["id"]), set())
        qm = _candidate_metrics(con, q_cids, exclude_domains=excluded_domains)
        qdone = 1 if (q.get("status") or "") == "done" else 0
        qm.update({"queries_total": 1, "queries_done": qdone})
        qstatus = str(q.get("status") or "").strip().lower()
        if qstatus in ("pending", "running"):
            qphase = "running"
        elif qstatus in ("failed", "error", "provider_error"):
            qphase = "provider_error"
        elif phase == "cancelled":
            qphase = "cancelled"
        elif qdone:
            qphase = "complete"
        else:
            qphase = "incomplete"
        q_counts = _counts_for_bucket(qm, bucket, q_done=qdone)
        qv2 = evaluate_exploration_verdict(
            q_counts, phase=qphase, bucket=bucket, evidence_refs=qm.get("evidence_refs") or [])
        q_ready = qv2["verdict"] == "green"
        qcodes = [c for c in lw._diagnostics(qm, qdone) if c != "healthy_ready_promote"]
        if q_ready:
            qcodes.append("healthy_ready_promote")
        per_query.append({
            "query_id": q["id"], "query": q.get("query") or "",
            "tree_node_id": q.get("tree_node_id") or "", "status": q.get("status") or "",
            "approval_status": q.get("approval_status") or "", "origin": q.get("origin") or "manual",
            "batch_id": q.get("batch_id"), "found_cnt": int(q.get("found_cnt") or 0),
            "used_on": q.get("used_on") or "", "metrics": qm,
            "funnel": lw._funnel_view(qm, 1, qdone), "diagnostics": lw._diag_objs(qcodes),
            "diagnostic_codes": qcodes,
            "rule_version": qv2["rule_version"], "verdict": qv2["verdict"],
            "phase": qphase, "reason_codes": qv2["reason_codes"],
            "counts": qv2["counts"], "coverage": qv2["coverage"],
            "verification_policy": VERIFICATION_POLICY, "verification_applicable": False,
        })
    lone_star_buds = []
    # 孤星芽保留（不依赖 verified_ok、不自动嫁接）：整批未绿时，单词有相关/邮箱证据即列出
    if not green_light:
        for pq in per_query:
            qm = pq.get("metrics") or {}
            qc = pq.get("counts") or {}
            hit_live = int(qm.get("live_terminal") or 0)
            hit_email = int(qm.get("with_email") or 0)
            hit_verified = int(qm.get("verified_ok") or 0)
            if (int(qc.get("R") or 0) >= 1 or int(qc.get("E") or 0) >= 1
                    or hit_live >= 1 or hit_email >= 1 or hit_verified >= 1):
                cids = sorted(cand_by_query.get(int(pq["query_id"]), set()))
                lone_star_buds.append({
                    "query_id": pq["query_id"], "query": pq.get("query") or "",
                    "tree_node_id": pq.get("tree_node_id") or "",
                    "candidates": len(cids), "candidate_ids": cids,
                    "live_terminal": hit_live, "with_email": hit_email, "verified_ok": hit_verified,
                    "verdict": pq.get("verdict") or "",
                    "metrics": qm,
                })
    metric_keys = ("queries_total", "queries_done", "new_domains", "live_terminal",
                   "live_rate", "with_email", "verified_ok", "drafted", "replied",
                   "non_anim_live_terminal", "candidates", "screened_domains",
                   "uncertain_domains", "relevant_domains", "relevant_terminal",
                   "relevant_channel", "email_evidence", "form_evidence",
                   "email_terminal", "email_channel", "form_terminal", "form_channel")
    metrics = {k: bm[k] for k in metric_keys}
    result = {
        "batch_id": int(batch_id), "code": b.get("code") or "", "status": b.get("status") or "",
        "mode": b.get("mode") or "", "target_tree_node_id": b.get("target_tree_node_id") or "",
        "bucket": bucket, "phase": phase,
        "rule_version": bv2["rule_version"], "verdict": bv2["verdict"],
        "reason_codes": bv2["reason_codes"], "counts": bv2["counts"],
        "coverage": bv2["coverage"], "evidence_refs": bv2["evidence_refs"],
        "domain_dedupe": dedupe,
        "verification_policy": VERIFICATION_POLICY, "verification_applicable": False,
        "metrics": metrics, "funnel": lw._funnel_view(bm, len(qrows), done_total),
        "diagnostic_codes": bcodes, "diagnostics": _diag_objs_safe(bcodes),
        "green_light": bool(green_light),
        "ready_state": ("healthy_ready_promote" if green_light else "not_ready"),
        "awaiting_verify": False,
        "promote_gate": {"green_light": bool(green_light),
                         "live_terminal_min": 2, "with_email_min": 1,
                         "verified_ok_min": 0, "verification_applicable": False,
                         "verification_policy": VERIFICATION_POLICY,
                         "rule_version": EXPLORATION_RULE_VERSION,
                         "verdict": bv2["verdict"],
                         "live_terminal": int(bm.get("live_terminal") or 0),
                         "with_email": int(bm.get("with_email") or 0),
                         "verified_ok": int(bm.get("verified_ok") or 0)},
        "per_query": per_query, "lone_star_buds": lone_star_buds, "evaluated_at": _now(),
    }
    if write_event:
        now = result["evaluated_at"]
        eid = lw._add_event(con, batch_id, b["target_tree_node_id"], "evaluate", None,
                            {"metrics": metrics, "diagnostic_codes": bcodes,
                             "green_light": bool(green_light), "ready_state": result["ready_state"],
                             "rule_version": EXPLORATION_RULE_VERSION, "verdict": bv2["verdict"],
                             "reason_codes": bv2["reason_codes"], "counts": bv2["counts"],
                             "coverage": bv2["coverage"],
                             "domain_dedupe": dedupe,
                             "verification_policy": VERIFICATION_POLICY,
                             "verification_applicable": False,
                             "lone_star_buds": [{"query_id": x["query_id"], "query": x["query"],
                                                 "candidates": x["candidates"]} for x in lone_star_buds],
                             "queries": [{"query_id": pq["query_id"], "status": pq["status"],
                                          "verdict": pq.get("verdict"),
                                          "metrics": pq["metrics"]} for pq in per_query]},
                            note=note, actor=actor, created_at=now)
        con.execute("UPDATE living_water_batches SET evaluated_at=?, updated_at=? WHERE id=?",
                    (now, now, int(batch_id)))
        con.commit()
        _log_activity(activity_path, batch_id, "evaluated", b.get("code") or "",
                      "评估 %s（diagnostics=%s verdict=%s）" % (
                          b.get("code") or "", ",".join(bcodes) or "无", bv2["verdict"]),
                      actor=actor)
        result["event_id"] = eid
        result["written"] = True
    else:
        result["written"] = False
    return result


# ─────────────────────────── 落库 / 审批 / 止损 / 转正 / 转正入谱 ───────────────────────────
def shadow_save_proposed_batch(con, ctx, generated, actor="system", activity_path=None, before_commit=None):
    queries = [str(q or "").strip()
               for q in ((generated.get("queries") if isinstance(generated, dict) else generated) or [])
               if str(q or "").strip()]
    if not queries:
        raise ShadowTreeError("没有可落库的查询词", 400, "empty_queries")
    queries = queries[:MAX_BATCH_WORDS]
    mode = ctx["mode"]
    _begin_immediate(con)
    try:
        if mode in ACTIVE_SANDBOX_MODES and _active_sandbox_count(con) >= MAX_ACTIVE_SANDBOX:
            raise ShadowTreeError("并行活跃沙盒已达上限（%d 个）" % MAX_ACTIVE_SANDBOX,
                                  409, "sandbox_limit")
        code = ctx.get("code") or lw._next_batch_code(con)
        if con.execute("SELECT 1 FROM living_water_batches WHERE code=?", (code,)).fetchone():
            code = lw._next_batch_code(con)
        target = ctx.get("target_tree_node_id") or ""
        parent = ctx.get("parent_tree_node_id") or ""
        created_nodes = []
        if mode == "new_tree":
            trunk_slug = ctx.get("trunk") or target.split("/", 1)[0]
            if _get_node(con, trunk_slug, required=False):
                raise ShadowTreeError("树干已存在：%s" % trunk_slug, 409, "trunk_exists")
            if _get_node(con, target, required=False):
                raise ShadowTreeError("分支节点已存在：%s" % target, 409, "node_exists")
            trunk = _insert_trunk_tx(con, trunk_slug, ctx.get("trunk_label") or trunk_slug,
                                     hypothesis=ctx.get("hypothesis") or "", origin="user",
                                     status="sandbox", weight=1.0)
            branch = _insert_branch_tx(con, trunk_slug, ctx.get("branch_slug") or target.split("/", 1)[-1],
                                       ctx.get("branch_label") or ctx.get("label") or target.split("/", 1)[-1],
                                       parent_id=trunk_slug, hypothesis=ctx.get("hypothesis") or "",
                                       origin="user", status="sandbox", weight=1.0)
            created_nodes = [trunk["id"], branch["id"]]
            target, parent = branch["id"], trunk_slug
        elif mode == "new_branch":
            trunk_slug = ctx.get("trunk") or (target.split("/", 1)[0] if "/" in target else parent)
            parent_id = ctx.get("parent_tree_node_id") or trunk_slug
            bslug = ctx.get("branch_slug") or (target.split("/", 1)[-1] if target else "")
            branch = _insert_branch_tx(con, trunk_slug, bslug,
                                       ctx.get("branch_label") or ctx.get("label") or bslug,
                                       parent_id=parent_id,
                                       hypothesis=ctx.get("hypothesis") or "", origin="user",
                                       status="sandbox", weight=1.0)
            created_nodes = [branch["id"]]
            target, parent = branch["id"], branch.get("parent_id") or trunk_slug
        else:
            if not target:
                raise ShadowTreeError("fission 必须指定 target_tree_node_id", 400, "missing_target")
            row = _get_node(con, target)
            if _is_niche_pruned(row.get("status")):
                raise ShadowTreeError("目标节点赛道已证伪剪枝，不可裂变（请先唤醒）：%s" % target, 409, "node_pruned")
        if not target:
            raise ShadowTreeError("缺少 target_tree_node_id", 400, "missing_target")
        origin = QUERY_ORIGINS.get(mode, "shadow")
        now = _now()
        cur = con.execute(
            "INSERT INTO living_water_batches (code, trigger_type, mode, target_tree_node_id, "
            "parent_tree_node_id, bucket_hint, seed_candidate_ids, hypothesis, status, decision_note, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,'proposed','',?,?)",
            (code, ctx.get("trigger_type") or "manual_new_branch", mode, target,
             parent or "", ctx.get("bucket_hint") or "terminal",
             json.dumps(ctx.get("seed_candidate_ids") or [], ensure_ascii=False),
             ctx.get("hypothesis") or "", now, now))
        batch_id = int(cur.lastrowid)
        ids, skipped = [], 0
        for q in queries:
            try:
                c2 = con.execute(
                    "INSERT INTO query_queue (tree_node_id, bucket_hint, query, status, batch_id, origin, approval_status) "
                    "VALUES (?,?,?,'pending',?,?, 'pending_approval')",
                    (target, ctx.get("bucket_hint") or "terminal", q, batch_id, origin))
                ids.append(int(c2.lastrowid))
            except sqlite3.IntegrityError:
                skipped += 1
        if not ids:
            raise ShadowTreeError("去重后没有新的可入库查询词", 409, "no_new_queries")
        lw._add_event(con, batch_id, target, "propose", None,
                      {"query_ids": ids, "queries": queries, "count": len(ids),
                       "seed_candidate_ids": ctx.get("seed_candidate_ids") or [],
                       "mode": mode, "trigger_type": ctx.get("trigger_type") or "",
                       "trunk": ctx.get("trunk") or "", "branch_slug": ctx.get("branch_slug") or "",
                       "tree_nodes_created": created_nodes},
                      note=ctx.get("hypothesis") or "", actor=actor, created_at=now)
        if before_commit is not None:
            # 供调用方（如情报雷达）在同一 BEGIN IMMEDIATE 事务内联动更新信号/溯源状态；
            # 任一步失败会整体回滚，避免“批次已落但信号仍 new”的不一致。
            before_commit(con, {"batch_id": batch_id, "code": code,
                                "target_tree_node_id": target,
                                "created_nodes": created_nodes, "queries": queries})
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, batch_id, "proposed", code,
                  "提议 %s（%s · %d 词）" % (code, mode, len(ids)), actor=actor)
    batch = lw._get_batch(con, batch_id)
    batch["queries"] = _batch_queries(con, batch_id)
    return {"batch": batch, "queries": batch["queries"], "skipped_duplicates": skipped,
            "dropped_duplicates": int((generated or {}).get("dropped_duplicates", 0))
            if isinstance(generated, dict) else 0,
            "tree_nodes_created": created_nodes}


def _read_main_dups_cache(main_db_path=None):
    """批量评估复用：读取一次主库已知域名集合；失败返回 None 并告警（逐批评估会标 degraded）。"""
    try:
        return {_canonical_domain(x) for x in sdb.read_known_root_domains(main_db_path or sdb.MAIN_DB)
                if _canonical_domain(x)}
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取主库已知域名缓存失败，本次批量评估逐批重试：%s: %s",
                       type(exc).__name__, exc)
        return None


def _boost_guard_missing_table(exc):
    return "no such table" in str(exc or "").lower()


def _guard_boost_reserved(con, batch_id):
    """加速会话保留的批次禁止旧审批/改词/删词/转正等抢占入口。

    仅旧库缺表（no such table）兼容放行；其余校验异常记录告警并 fail-closed。
    """
    try:
        from workbench import shadow_boost as _sb  # noqa: PLC0415
        locked = bool(_sb.batch_locked(con, batch_id))
    except ShadowTreeError:
        raise
    except Exception as exc:  # noqa: BLE001
        if _boost_guard_missing_table(exc):
            logger.warning("加速保留校验跳过（旧库缺表）：%s", exc)
            return
        logger.warning("加速保留校验异常，按已保留处理（fail-closed）：%s: %s",
                       type(exc).__name__, exc)
        raise ShadowTreeError("无法验证批次是否被加速会话保留，已阻止本次操作：%s" % exc,
                              503, "boost_guard_unavailable") from exc
    if locked:
        raise ShadowTreeError(
            "该批次已被加速会话保留（batch_reserved），请通过加速停止/恢复控制",
            409, "batch_reserved")


def shadow_approve_batch(con, batch_id, note="", actor="user", activity_path=None, now=None):
    _begin_immediate(con)
    try:
        _guard_boost_reserved(con, batch_id)
        b = lw._get_batch(con, batch_id)
        retry_failed = b["status"] == "failed"
        if b["status"] not in ("proposed", "failed"):
            raise ShadowTreeError("仅 proposed / failed 批次可审批（当前 %s）" % b["status"], 409, "bad_status")
        if b["mode"] in ACTIVE_SANDBOX_MODES and _active_sandbox_count(con, exclude_batch_id=batch_id) >= MAX_ACTIVE_SANDBOX:
            raise ShadowTreeError("并行活跃沙盒已达上限（%d 个）" % MAX_ACTIVE_SANDBOX,
                                  409, "sandbox_limit")
        now = str(now or _now())
        cur = con.execute(
            "UPDATE query_queue SET approval_status='approved' WHERE batch_id=? AND approval_status='pending_approval'",
            (int(batch_id),))
        n = int(cur.rowcount or 0)
        con.execute("UPDATE living_water_batches SET status='approved', approved_at=COALESCE(approved_at,?), "
                    "decision_note=?, updated_at=? WHERE id=?",
                    (now, str(note or ""), now, int(batch_id)))
        wake_node_out = None
        if str(b.get("mode") or "") == "wake_dormant":
            tgt = _get_node(con, b["target_tree_node_id"], required=False)
            if tgt and _is_pruned(tgt.get("status")):
                w_hyp = str(tgt.get("hypothesis") or "").strip()
                w_mark = "[wake] approved batch #%s" % int(batch_id)
                w_hyp = (w_hyp + " | " + w_mark) if w_hyp else w_mark
                con.execute("UPDATE tree_nodes SET status='sandbox', hypothesis=?, updated_at=? WHERE id=?",
                            (w_hyp, now, tgt["id"]))
                wake_node_out = tgt["id"]
        lw._add_event(con, batch_id, b["target_tree_node_id"], "approve", None,
                      {"approved_queries": n, "query_ids": [q["id"] for q in b.get("queries") or []],
                       "wake_node": wake_node_out, "retry_failed": bool(retry_failed)},
                      note=note, actor=actor, created_at=now)
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, batch_id, "approved", b.get("code") or "",
                  ("重试批准 %s（%d 词）" if retry_failed else "批准 %s（%d 词）") % (b.get("code") or "", n),
                  actor=actor)
    out = lw._get_batch(con, batch_id)
    out["approved_queries"] = n
    out["queries"] = _batch_queries(con, batch_id)
    return out


def shadow_stop_batch(con, batch_id, note="", prune_node=False, prune_type="pruned_niche",
                      actor="user", activity_path=None):
    _begin_immediate(con)
    try:
        b = lw._get_batch(con, batch_id)
        if b["status"] == "promoted":
            raise ShadowTreeError("已转正批次不可止损", 409, "bad_status")
        skipped = 0
        pruned = None
        if b["status"] != "stopped":
            now = _now()
            cur = con.execute(
                "UPDATE query_queue SET status='skipped', approval_status='rejected' "
                "WHERE batch_id=? AND status='pending'", (int(batch_id),))
            skipped = int(cur.rowcount or 0)
            con.execute("UPDATE query_queue SET approval_status='rejected' "
                        "WHERE batch_id=? AND approval_status='pending_approval'", (int(batch_id),))
            con.execute("UPDATE living_water_batches SET status='stopped', decision_note=?, updated_at=? WHERE id=?",
                        (str(note or ""), now, int(batch_id)))
            lw._add_event(con, batch_id, b["target_tree_node_id"], "stop", None,
                          {"skipped_queries": skipped, "note": str(note or ""),
                           "prune_node": bool(prune_node)},
                          note=note, actor=actor, created_at=now)
            if prune_node:
                target = b.get("target_tree_node_id") or ""
                if target and _get_node(con, target, required=False):
                    pruned = _prune_node_tx(con, target, reason=note or "batch stopped", prune_type=prune_type)
            con.commit()
        elif prune_node:
            target = b.get("target_tree_node_id") or ""
            if target and _get_node(con, target, required=False):
                pruned = _prune_node_tx(con, target, reason=note or "batch stopped", prune_type=prune_type)
                con.commit()
        out = lw._get_batch(con, batch_id)
        out["queries"] = _batch_queries(con, batch_id)
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, batch_id, "stopped", b.get("code") or "",
                  "止损 %s（跳过 %d 条未跑词%s）" % (
                      b.get("code") or "", skipped,
                      "，剪枝 %s" % pruned.get("id") if pruned else ""), actor=actor)
    out["skipped_queries"] = skipped
    out["pruned_node"] = pruned
    return out

def shadow_promote_batch(con, batch_id, note="", actor="user", activity_path=None):
    _begin_immediate(con)
    try:
        _guard_boost_reserved(con, batch_id)
        b = lw._get_batch(con, batch_id)
        if b["status"] not in ("approved", "running", "evaluated"):
            if b["status"] == "stopped":
                raise ShadowTreeError("已止损批次不可转正", 409, "bad_status")
            raise ShadowTreeError("仅 approved / running / evaluated 批次可转正（当前 %s）" % b["status"],
                                  409, "bad_status")
        main_cache = _read_main_dups_cache()
        ev = evaluate_batch(con, batch_id, write_event=False, main_dups_cache=main_cache)
        now = _now()
        con.execute("UPDATE living_water_batches SET status='promoted', decision_note=?, updated_at=? WHERE id=?",
                    (str(note or ""), now, int(batch_id)))
        node, trunk_promoted, trunk = _promote_node_tx(con, b["target_tree_node_id"], note=note)
        lw._add_event(con, batch_id, b["target_tree_node_id"], "promote", None,
                      {"metrics": ev.get("metrics"), "diagnostic_codes": ev.get("diagnostic_codes"),
                       "promoted_node": node.get("id"), "node_status": node.get("status"),
                       "trunk_promoted": bool(trunk_promoted)},
                      note=note, actor=actor, created_at=now)
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, batch_id, "promoted", b.get("code") or "",
                  "转正 %s（节点 %s）" % (b.get("code") or "", node.get("id")), actor=actor)
    out = lw._get_batch(con, batch_id)
    out["queries"] = _batch_queries(con, batch_id)
    out["evaluation"] = evaluate_batch(con, batch_id, write_event=False, main_dups_cache=main_cache)
    out["promoted_node"] = node
    out["trunk_promoted"] = bool(trunk_promoted)
    out["trunk"] = trunk
    return out


def edit_query(con, qid, new_query, note="", actor="user", activity_path=None):
    try:
        row = con.execute("SELECT batch_id FROM query_queue WHERE id=?", (int(qid),)).fetchone()
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询词批次归属读取失败，按保留保护失败处理（fail-closed）：%s", exc)
        raise ShadowTreeError("无法验证查询词所属批次，已阻止本次修改：%s" % exc,
                              503, "boost_guard_unavailable") from exc
    if row is not None and row[0] is not None:
        _guard_boost_reserved(con, int(row[0]))
    return lw.edit_query(con, qid, new_query, note=note, actor=actor,
                         activity_path=activity_path or SHADOW_ACTIVITY_FILE)


def delete_query(con, qid, note="", actor="user", activity_path=None):
    try:
        row = con.execute("SELECT batch_id FROM query_queue WHERE id=?", (int(qid),)).fetchone()
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询词批次归属读取失败，按保留保护失败处理（fail-closed）：%s", exc)
        raise ShadowTreeError("无法验证查询词所属批次，已阻止本次删除：%s" % exc,
                              503, "boost_guard_unavailable") from exc
    if row is not None and row[0] is not None:
        _guard_boost_reserved(con, int(row[0]))
    return lw.delete_query(con, qid, note=note, actor=actor,
                           activity_path=activity_path or SHADOW_ACTIVITY_FILE)


def graft_bud(con, source_query_id, target_trunk, new_branch_slug, label,
              parent_id=None, hypothesis="", activity_path=None, actor="user"):
    """将孤星芽（单条词命中的存活终端/有效邮箱）嫁接为新的精准枝/子枝（sandbox）。

    保留原 query 的候选种子引用（seed_candidate_ids），不自动消耗采集额度；后续需人工审批/提案。
    """
    qid = int(source_query_id)
    source_query = ""
    seed_ids = []
    tabs = _tables(con)
    if "query_queue" in tabs:
        rows = _dict_rows(con, "SELECT * FROM query_queue WHERE id=?", (qid,))
        if not rows:
            raise ShadowTreeError("源查询词不存在：query_id=%s" % qid, 404, "query_not_found")
        source_query = str(rows[0].get("query") or "")
    else:
        raise ShadowTreeError("query_queue 不存在", 500, "no_table")
    if "candidate_nodes" in tabs:
        for r in con.execute("SELECT candidate_id FROM candidate_nodes WHERE query_id=? ORDER BY candidate_id",
                             (qid,)).fetchall():
            try:
                seed_ids.append(int(r[0]))
            except (TypeError, ValueError):
                pass
    trunk = _validate_slug(target_trunk, "trunk")
    bslug = _validate_slug(new_branch_slug, "branch_slug")
    marker = "[graft] source_query_id=%s query=%s" % (qid, source_query[:180])
    hy = _clean_text(hypothesis or "", 2000)
    hy = (hy + " | " + marker) if hy else marker
    _begin_immediate(con)
    try:
        node = _insert_branch_tx(con, trunk, bslug, label, parent_id=parent_id,
                                 hypothesis=hy, origin="user", status="sandbox", weight=1.0)
        con.commit()
    except Exception:
        con.rollback()
        raise
    node["source_query_id"] = qid
    node["source_query"] = source_query
    node["seed_candidate_ids"] = seed_ids
    _log_activity(activity_path, node["id"], "bud_grafted", node.get("label") or "",
                  "孤星芽嫁接 %s ← query #%s：%s" % (node["id"], qid, source_query[:80]),
                  actor=actor)
    return node


def list_batches(con, status=None, tree_node_id=None):
    if "living_water_batches" not in _tables(con):
        return []
    where, args = [], []
    if status:
        where.append("status=?")
        args.append(str(status))
    if tree_node_id:
        where.append("(target_tree_node_id=? OR parent_tree_node_id=?)")
        args += [str(tree_node_id), str(tree_node_id)]
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    rows = _dict_rows(con, "SELECT * FROM living_water_batches" + clause + " ORDER BY id DESC", tuple(args))
    main_cache = _read_main_dups_cache()
    out = []
    for row in rows:
        b = lw._batch_dict(con, row)
        b["evaluation"] = evaluate_batch(con, b["id"], write_event=False, main_dups_cache=main_cache)
        b["queries"] = b["evaluation"]["per_query"]
        out.append(b)
    return out


def get_batch_detail(con, batch_id, main_db_path=None):
    b = lw._get_batch(con, batch_id)
    ev = evaluate_batch(con, batch_id, write_event=False, main_db_path=main_db_path)
    events = _event_dicts(con, "WHERE batch_id=?", (int(batch_id),))
    return {"batch": {k: b[k] for k in b if k != "queries"},
            "queries": ev["per_query"], "evaluation": ev, "events": events,
            "reference_candidates": []}


# ─────────────────────────── 动态森林视图 ───────────────────────────
def _read_main_baseline(main_db_path):
    con = _main_ro_conn(main_db_path)
    out = {}
    try:
        tabs = _tables(con)
        if "candidates" in tabs:
            for r in con.execute(
                    "SELECT COALESCE(tree_node_id,'') AS tid, COUNT(*) AS total, "
                    "SUM(CASE WHEN COALESCE(delivered_on,'')<>'' THEN 1 ELSE 0 END) AS delivered, "
                    "SUM(CASE WHEN COALESCE(sent_on,'')<>'' THEN 1 ELSE 0 END) AS sent "
                    "FROM candidates WHERE COALESCE(tree_node_id,'')<>'' GROUP BY 1").fetchall():
                d = dict(r)
                out[d["tid"]] = {"total": int(d.get("total") or 0),
                                 "delivered": int(d.get("delivered") or 0),
                                 "sent": int(d.get("sent") or 0), "replied": 0}
    except sqlite3.Error:
        pass
    finally:
        con.close()
    try:
        for r in sdb.read_feedback_node_attribution(main_db_path or sdb.MAIN_DB):
            tid = str(r.get("tree_node_id") or "").strip()
            if tid and _is_reply_result(r.get("result")):
                rec = out.setdefault(tid, {"total": 0, "delivered": 0, "sent": 0, "replied": 0})
                rec["replied"] = int(rec.get("replied") or 0) + 1
    except Exception:  # noqa: BLE001
        pass
    return out


def _health_score(node, m, q_total):
    """v4.3：新健康展示只用 R/S、E/R、S/N、每词新增相关主域；不奖励/惩罚 Reoon、草稿、回复。"""
    if _is_pruned(node.get("status")):
        return 0.0, 0.1
    if not q_total and not m.get("candidates"):
        return 0.0, float(node.get("weight") or 1.0)
    screened = int(m.get("screened_domains") or 0)
    new_domains = int(m.get("new_domains") or 0)
    relevant = int(m.get("relevant_domains") or 0)
    emails = int(m.get("email_evidence") or 0)
    q_done = int(m.get("queries_done") or 0)
    r_over_s = (float(relevant) / screened) if screened else 0.0
    e_over_r = (float(emails) / relevant) if relevant else 0.0
    s_over_n = (float(screened) / new_domains) if new_domains else 0.0
    per_query = (float(relevant) / float(q_done * 2)) if q_done else 0.0
    score = 100.0 * (0.40 * min(1.0, max(0.0, r_over_s))
                     + 0.25 * min(1.0, max(0.0, e_over_r))
                     + 0.20 * min(1.0, max(0.0, s_over_n))
                     + 0.15 * min(1.0, max(0.0, per_query)))
    if node.get("status") == "stopped":
        score = min(score, 20.0)
    score = round(score, 1)
    if score >= 75:
        sug = 1.5
    elif score >= 50:
        sug = 1.2
    elif score >= 25:
        sug = 0.8
    elif score > 0:
        sug = 0.5
    else:
        sug = 0.4
    if node.get("status") == "stopped":
        sug = 0.5
    sug = round(max(0.1, min(3.0, sug)), 2)
    return score, sug


_FOREST_SUM_KEYS = ("queries_total", "queries_done", "new_domains", "live_terminal",
                    "with_email", "verified_ok", "drafted", "replied",
                    "non_anim_live_terminal", "candidates", "screened_domains",
                    "uncertain_domains", "relevant_domains", "relevant_terminal",
                    "relevant_channel", "email_evidence", "form_evidence",
                    "email_terminal", "email_channel", "form_terminal", "form_channel")


def _empty_agg():
    d = {k: 0 for k in _FOREST_SUM_KEYS}
    d["pending_queries"] = 0
    d["live_rate"] = 0.0
    return d


def _add_agg(acc, m):
    m = m or {}
    for k in _FOREST_SUM_KEYS:
        try:
            acc[k] += int(m.get(k) or 0)
        except (TypeError, ValueError):
            pass
    try:
        acc["pending_queries"] += int(m.get("pending_queries") or 0)
    except (TypeError, ValueError):
        pass


def _finish_agg(acc):
    nd = int(acc.get("new_domains") or 0)
    lt = int(acc.get("live_terminal") or 0)
    acc["live_rate"] = round(lt / float(nd), 4) if nd else 0.0
    return acc


def build_forest(shadow_con, main_db_path=None):
    """动态森林：按 parent_id 递归组装 3–4 层树，保留直属 metrics + 含子枝 aggregate_metrics。"""
    main_db_path = main_db_path or sdb.MAIN_DB
    baseline = _read_main_baseline(main_db_path)
    templates = [dict({"key": k}, **v) for k, v in NEW_TREE_TEMPLATES.items()]
    tabs = _tables(shadow_con)
    empty_ret = {"generated_at": _now(), "trunk_count": 0, "trunks": [], "nodes": [],
                 "templates": templates, "template_keys": sorted(NEW_TREE_TEMPLATES),
                 "main_baseline": baseline, "propose_modes": list(MODES),
                 "prune_types": list(PRUNE_TYPES)}
    if "tree_nodes" not in tabs:
        return empty_ret
    nodes_raw = [_node_dict(r) for r in _dict_rows(
        shadow_con, "SELECT * FROM tree_nodes ORDER BY CASE level WHEN 'trunk' THEN 0 ELSE 1 END, id")]
    q_rows = _dict_rows(
        shadow_con,
        "SELECT id, COALESCE(tree_node_id,'') AS tid, COALESCE(batch_id,0) AS batch_id, "
        "COALESCE(status,'') AS status, COALESCE(approval_status,'approved') AS approval_status "
        "FROM query_queue ORDER BY id") if "query_queue" in tabs else []
    qids_by_tid = {}
    for q in q_rows:
        qids_by_tid.setdefault(q.get("tid") or "", []).append(q)
    cand_by_query = {}
    if "candidate_nodes" in tabs:
        for r in _dict_rows(shadow_con, "SELECT query_id, candidate_id FROM candidate_nodes"):
            if r.get("query_id") is not None:
                cand_by_query.setdefault(int(r["query_id"]), set()).add(int(r["candidate_id"]))
    cand_by_tid = {}
    if "candidates" in tabs:
        for r in _dict_rows(shadow_con, "SELECT id, COALESCE(tree_node_id,'') AS tid FROM candidates "
                                        "WHERE COALESCE(tree_node_id,'')<>''"):
            cand_by_tid.setdefault(r.get("tid") or "", set()).add(int(r["id"]))
    batches = _dict_rows(shadow_con, "SELECT id, code, mode, status, target_tree_node_id, parent_tree_node_id, "
                                     "hypothesis, decision_note FROM living_water_batches ORDER BY id") \
        if "living_water_batches" in tabs else []

    views = {}
    for n in nodes_raw:
        nid = n.get("id") or ""
        qs = qids_by_tid.get(nid, [])
        q_total = len(qs)
        q_done = sum(1 for q in qs if (q.get("status") or "") == "done")
        q_pending = sum(1 for q in qs if (q.get("status") or "") == "pending")
        cids = set(cand_by_tid.get(nid, set()))
        for q in qs:
            cids |= cand_by_query.get(int(q["id"]), set())
        m = _candidate_metrics(shadow_con, cids)
        m.update({"queries_total": q_total, "queries_done": q_done, "pending_queries": q_pending})
        health, sug = _health_score(n, m, q_total)
        nb = [b for b in batches if nid in (b.get("target_tree_node_id"), b.get("parent_tree_node_id"))]
        if q_pending > 0 or any(str(b.get("status") or "") in ("approved", "running") for b in nb):
            node_phase = "running"
        elif q_total and q_done == q_total:
            node_phase = "complete"
        elif q_total == 0:
            node_phase = "complete"
        else:
            node_phase = "incomplete"
        nv2 = evaluate_exploration_verdict(
            _counts_for_bucket(m, "terminal", q_done=q_done), phase=node_phase,
            bucket="terminal", evidence_refs=m.get("evidence_refs") or [])
        v = dict(n)
        v.update({
            "node_id": nid,
            "metrics": m,
            "direct_metrics": m,
            "funnel": lw._funnel_view(m, q_total, q_done),
            "direct_funnel": lw._funnel_view(m, q_total, q_done),
            "queries_total": q_total, "queries_done": q_done, "pending_queries": q_pending,
            "batch_count": len(nb),
            "batches": [{"id": b.get("id"), "code": b.get("code") or "", "mode": b.get("mode") or "",
                         "status": b.get("status") or ""} for b in nb],
            "health_score": health, "suggested_weight": sug,
            "weight_suggestion": sug,
            "weight_delta": round(sug - float(v.get("weight") or 1.0), 2),
            "main_baseline": baseline.get(nid) or {"total": 0, "delivered": 0, "sent": 0, "replied": 0},
            "rule_version": nv2["rule_version"], "verdict": nv2["verdict"],
            "phase": node_phase, "reason_codes": nv2["reason_codes"],
            "counts": nv2["counts"], "coverage": nv2["coverage"],
            "verification_policy": VERIFICATION_POLICY, "verification_applicable": False,
        })
        views[nid] = v

    trunk_rows = [n for n in nodes_raw if n.get("level") == "trunk"]
    trunk_ids = {n["id"] for n in trunk_rows}
    children_by_parent = {}
    for n in nodes_raw:
        nid = n.get("id") or ""
        if n.get("level") == "trunk":
            continue
        pid = str(n.get("parent_id") or "").strip()
        if pid and pid in views and pid != nid:
            children_by_parent.setdefault(pid, []).append(nid)
        else:
            t = str(n.get("trunk") or "").strip()
            if t in trunk_ids:
                children_by_parent.setdefault(t, []).append(nid)
            else:
                # 保留原 trunk 身份；缺 trunk 的孤儿按 trunk slug 分别合成树干，避免多个树干被合并且丢身份
                children_by_parent.setdefault(t or "__orphan__", []).append(nid)

    agg_done = set()

    def _build_subtree(nid, stack):
        v = views[nid]
        if nid in agg_done:
            return v
        if nid in stack:
            return v
        stack.add(nid)
        kids = []
        for cid in children_by_parent.get(nid, []):
            if cid == nid or cid in stack or cid not in views:
                continue
            kids.append(_build_subtree(cid, set(stack)))
        stack.discard(nid)
        agg = _empty_agg()
        _add_agg(agg, v.get("direct_metrics") or v.get("metrics"))
        for kid in kids:
            kg = kid.get("aggregate_metrics") or kid.get("direct_metrics") or kid.get("metrics")
            _add_agg(agg, kg)
        _finish_agg(agg)
        v["children"] = kids
        v["sub_branches"] = kids
        v["child_count"] = len(kids)
        v["aggregate_metrics"] = agg
        v["metrics_with_children"] = agg
        v["metrics_including_children"] = agg
        v["aggregate_funnel"] = lw._funnel_view(agg, agg["queries_total"], agg["queries_done"])
        v["funnel_with_children"] = v["aggregate_funnel"]
        v["funnel_including_children"] = v["aggregate_funnel"]
        agg_done.add(nid)
        return v

    trunk_views = []
    seen_trunks = set()
    for t in trunk_rows:
        tid = t["id"]
        seen_trunks.add(tid)
        tv = _build_subtree(tid, set())
        branches = [views[c] for c in children_by_parent.get(tid, []) if c in views]
        trunk_views.append(_forest_trunk(tv, branches, synthetic=False))
    for tid in children_by_parent.keys():
        if tid in seen_trunks or tid in views:
            continue
        # 孤儿分支归入合成树干，保证不丢节点
        raw_kids = [views[c] for c in children_by_parent.get(tid, []) if c in views]
        for kid in raw_kids:
            _build_subtree(kid["id"], set())
        synth = {"id": tid, "node_id": tid, "trunk": tid, "parent_id": None, "level": "trunk",
                 "label": tid, "status": "active", "origin": "derived", "hypothesis": "",
                 "weight": 1.0, "created_at": "", "updated_at": "",
                 "metrics": _candidate_metrics(shadow_con, []),
                 "direct_metrics": _candidate_metrics(shadow_con, []),
                 "funnel": lw._funnel_view(_candidate_metrics(shadow_con, []), 0, 0),
                 "health_score": 0.0, "suggested_weight": 1.0,
                 "main_baseline": {"total": 0, "delivered": 0, "sent": 0, "replied": 0}}
        agg = _empty_agg()
        for kid in raw_kids:
            _add_agg(agg, kid.get("aggregate_metrics") or kid.get("metrics"))
        _finish_agg(agg)
        synth["aggregate_metrics"] = agg
        synth["metrics_with_children"] = agg
        synth["aggregate_funnel"] = lw._funnel_view(agg, agg["queries_total"], agg["queries_done"])
        synth["funnel_with_children"] = synth["aggregate_funnel"]
        synth["direct_funnel"] = synth["funnel"]
        trunk_views.append(_forest_trunk(synth, raw_kids, synthetic=True))
    return {"generated_at": _now(), "trunk_count": len(trunk_views), "trunks": trunk_views,
            "nodes": list(views.values()), "templates": templates,
            "template_keys": sorted(NEW_TREE_TEMPLATES), "main_baseline": baseline,
            "propose_modes": list(MODES), "prune_types": list(PRUNE_TYPES)}


def _forest_trunk(trunk_view, branches, synthetic=False):
    stat_keys = _FOREST_SUM_KEYS
    agg = trunk_view.get("aggregate_metrics") or _empty_agg()
    stats = {k: int(agg.get(k) or 0) for k in stat_keys}
    stats["pending_queries"] = int(agg.get("pending_queries") or 0)

    def _descendants(nodes):
        for node in nodes or []:
            yield node
            for child in node.get("children") or []:
                yield from _descendants([child])

    all_branches = list(_descendants(branches))
    all_with_root = [trunk_view] + all_branches
    stats["main_baseline"] = {
        "delivered": sum(int((b.get("main_baseline") or {}).get("delivered") or 0) for b in all_with_root),
        "sent": sum(int((b.get("main_baseline") or {}).get("sent") or 0) for b in all_with_root),
        "replied": sum(int((b.get("main_baseline") or {}).get("replied") or 0) for b in all_with_root),
    }
    tv = dict(trunk_view)
    tv.update({"synthetic": bool(synthetic), "branches": branches, "leaves": branches,
               "children": branches, "sub_branches": branches,
               "node_count": len(all_branches), "stats": stats})
    return tv
