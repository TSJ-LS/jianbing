"""活水模块 v3.3 阶段 3：受控补词 + 6 词沙盒验真 + 全链路节点血缘溯源。

边界：
- 所有生成的新词默认 `approval_status='pending_approval'`，未经人工 approve 绝不进入可消费队列
  （B 线 harvest_tavily 已加消费过滤：只消费 COALESCE(approval_status,'approved')='approved'）。
- 不做基于回复率的自动剪枝；只做单批次 / 单 query_id 级漏斗诊断与人工一键止损 / 转正。
- 零新增 Hermes cron；不改 B 线 harvest_tavily.py。
- 审计：living_water_events 不可变（只 INSERT）；_activity.jsonl 记录动作摘要（不记密钥）。

CLI（只读诊断）：
    python tools/living_water.py --list [--db PATH]
    python tools/living_water.py --batch 1 [--db PATH]
"""
import argparse
import json
import re
import sqlite3
import sys
from datetime import date, datetime
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
# ROOT 必须排在 TOOLS 前：tools/workbench.py 与 workbench/ 包同名
for _p in (str(ROOT), str(TOOLS)):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT))

import daily_card  # noqa: E402
import llm_client  # noqa: E402

ACTIVITY_FILE = ROOT / "02-线索" / "_activity.jsonl"

MAX_BATCH_WORDS = 6
MIN_BATCH_WORDS = 1
MAX_ACTIVE_SANDBOX = 2
MODES = ("fission", "sandbox")
TRIGGER_TYPES = ("low_terminal_stock", "winner_fission", "manual_sandbox")
BATCH_STATUSES = ("proposed", "approved", "running", "evaluated", "promoted", "stopped")
QUERY_ORIGINS = {"fission": "lw_fission", "sandbox": "lw_sandbox"}
SANDBOX_EXCLUSIONS = ("-blog", "-news", "-amazon", "-aliexpress")
ZERO_OUTPUT_NODES = ("agri-automation", "lab-automation", "fixture")
FISSION_BRANCHES = ("kit-shop", "ptz", "hands-grippers", "specialty-motion")

# 评估口径（写进文档 / 返回 metrics，方便 UI 显示与人工复核）
LIVE_RATE_FOR_EMAIL = 0.25      # “存活率达标”阈值（live_terminal / new_domains）
EMAIL_FRACTION_FLOOR = 0.30     # “有效邮偏低”阈值（with_email / live_terminal）
REPLY_KEYWORDS = ("回复", "有兴趣", "有回复", "要样", "索要样品", "样品", "成单", "成交", "订单")

DIAGNOSTIC_LABELS = {
    "too_broad_zero_live": ("命中过宽 · 终端存活 0", "err",
                            "已抓回 ≥10 个新域但存活终端为 0：收窄 query 或直接止损"),
    "form_heavy_no_email": ("存活率达标但有效邮偏低", "warn",
                            "存活终端有了但有效邮箱不足，可能偏表单/联系页：改词找有邮箱的商业站"),
    "duplicate_overlap": ("与老词重叠", "warn",
                          "已跑词但抓回新域为 0：与既有 query 重叠，停止继续消耗额度"),
    "stop_recommended": ("建议止损", "err",
                         "跑满 ≥4 词且存活终端 0，或跑满 6 词且存活终端 <2：人工一键止损"),
    "healthy_ready_promote": ("达标可转正", "ok",
                              "存活非鬼屋终端 ≥3：可人工转正 promote"),
}


class LivingWaterError(ValueError):
    """业务错误（带 HTTP 语义状态码与 reason，供 API 层映射）。"""

    def __init__(self, message, status_code=400, reason=""):
        super().__init__(message)
        self.status_code = int(status_code)
        self.reason = reason or ""


# ─────────────────────────── 基础工具 ───────────────────────────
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


def _as_int_list(value):
    """解析 seed_candidate_ids：支持 [1,2] / '1,2' / '1 2' / JSON 字符串。"""
    if value is None or value == "":
        return []
    items = value
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("["):
            try:
                items = json.loads(s)
            except (ValueError, TypeError):
                items = re.split(r"[,\s]+", s.strip("[]"))
        else:
            items = re.split(r"[,\s]+", s)
    if not isinstance(items, (list, tuple, set)):
        items = [items]
    out = []
    for x in items:
        try:
            n = int(str(x).strip())
        except (TypeError, ValueError):
            continue
        if n not in out:
            out.append(n)
    return out


def _parse_json(text, fallback):
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text) if text else fallback
    except (ValueError, TypeError):
        return fallback


def _norm_query(q):
    s = str(q or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def _quotes_balanced_for_strip(text, left, right):
    """校验去掉最外层引号后的内部引号是否仍成对平衡（短语引号需在空白边界，避免 a" OR "b）。"""
    if not text:
        return True
    if left == right:
        positions = [i for i, ch in enumerate(text) if ch == left]
        if len(positions) % 2:
            return False
        for k in range(0, len(positions), 2):
            i, j = positions[k], positions[k + 1]
            if i > 0 and not text[i - 1].isspace():
                return False
            if j < len(text) - 1 and not text[j + 1].isspace():
                return False
        return True
    depth = 0
    for ch in text:
        if ch == left:
            depth += 1
        elif ch == right:
            if depth <= 0:
                return False
            depth -= 1
    return depth == 0


def _strip_wrapping_quotes(value):
    """仅当整条词首尾被同类型引号成对完整包裹、且内部引号仍平衡时才剥最外层引号。

    绝不单边截断：如 `"medical manikin" OR ... -aliexpress`（以合法引号短语开头、不以下引号结尾）
    不会被削掉左侧引号；`"a" OR "b"` 这类首尾恰好也是引号的布尔词同样原样保留。
    """
    s = str(value or "").strip()
    for left, right in (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’")):
        if len(s) >= 2 and s.startswith(left) and s.endswith(right):
            inner = s[len(left):len(s) - len(right)].strip()
            if _quotes_balanced_for_strip(inner, left, right):
                s = inner
            break
    return s


def _queries_similar(a, b):
    """高相似度判定：精确相等 / 词集合 Jaccard ≥0.88 / 字符序列相似度 ≥0.90。"""
    if not a or not b:
        return False
    if a == b:
        return True
    sa, sb = set(a.split()), set(b.split())
    if sa and sb:
        j = len(sa & sb) / float(len(sa | sb))
        if j >= 0.88:
            return True
    return SequenceMatcher(None, a, b).ratio() >= 0.90


def _active_sandbox_count(con, exclude_batch_id=None):
    tables = _tables(con)
    if "living_water_batches" not in tables:
        return 0
    sql = "SELECT COUNT(*) FROM living_water_batches WHERE mode='sandbox' AND status IN ('approved','running')"
    args = []
    if exclude_batch_id is not None:
        sql += " AND id<>?"
        args.append(int(exclude_batch_id))
    return int(con.execute(sql, args).fetchone()[0] or 0)


def _next_batch_code(con, today=None):
    day = today or date.today()
    prefix = "LW-" + day.strftime("%Y%m%d") + "-"
    rows = con.execute("SELECT code FROM living_water_batches WHERE code LIKE ?", (prefix + "%",)).fetchall()
    mx = 0
    for r in rows:
        code = str(r[0] or "")
        tail = code[len(prefix):]
        if tail.isdigit():
            mx = max(mx, int(tail))
    return "%s%02d" % (prefix, mx + 1)


# ─────────────────────────── 上下文准备 ───────────────────────────
def _winner_view(r):
    return {
        "id": r.get("id"),
        "name": r.get("name") or r.get("company") or "",
        "company": r.get("company") or "",
        "domain": r.get("domain") or "",
        "root_domain": r.get("root_domain") or "",
        "location": r.get("location") or "",
        "f_what": r.get("f_what") or "",
        "suppliers": r.get("suppliers") or r.get("f_supplier") or "",
        "bucket": r.get("bucket") or "",
        "priority": r.get("_priority") or "",
    }


def _winner_candidates(con, seed_ids=None):
    rows = _dict_rows(con, "SELECT * FROM candidates ORDER BY id DESC")
    wanted = set(int(x) for x in (seed_ids or []))
    out = []
    if wanted:
        for r in rows:
            if r["id"] in wanted:
                try:
                    r["_priority"] = daily_card.priority_of(r)
                except Exception:  # noqa: BLE001
                    r["_priority"] = ""
                out.append(_winner_view(r))
                if len(out) >= 6:
                    break
        out.sort(key=lambda x: (0 if x["priority"] == "P1" else 1, -int(x["id"] or 0)))
        return out
    # 无指定 seed：近期已验证的高优非鬼屋终端（P1/P2）
    for r in rows:
        if (r.get("status") or "") in ("rejected", "parked_qdd"):
            continue
        if (r.get("bucket") or "") != "terminal":
            continue
        try:
            if daily_card.is_animatronics(r):
                continue
            pr = daily_card.priority_of(r)
        except Exception:  # noqa: BLE001
            continue
        if pr not in ("P1", "P2"):
            continue
        r["_priority"] = pr
        out.append(_winner_view(r))
    out.sort(key=lambda x: (0 if x["priority"] == "P1" else 1, -int(x["id"] or 0)))
    return out[:6]


def _avoid_context(con):
    """负向避坑：已 stopped 批次的方向/词 + 既有 0 产出节点。"""
    stopped = []
    tables = _tables(con)
    if "living_water_batches" in tables:
        rows = _dict_rows(con, "SELECT * FROM living_water_batches WHERE status='stopped' ORDER BY id DESC LIMIT 20")
        qq_cols = _cols(con, "query_queue") if "query_queue" in tables else set()
        for b in rows:
            qs = []
            if "batch_id" in qq_cols:
                qs = [r["query"] for r in _dict_rows(
                    con, "SELECT query FROM query_queue WHERE batch_id=? ORDER BY id", (b["id"],))]
            stopped.append({
                "code": b.get("code") or "",
                "mode": b.get("mode") or "",
                "target_tree_node_id": b.get("target_tree_node_id") or "",
                "parent_tree_node_id": b.get("parent_tree_node_id") or "",
                "hypothesis": b.get("hypothesis") or "",
                "decision_note": b.get("decision_note") or "",
                "queries": qs,
            })
    return {"stopped_batches": stopped, "zero_output_nodes": list(ZERO_OUTPUT_NODES)}


def prepare_propose(con, mode, target_tree_node_id=None, parent_tree_node_id=None,
                    bucket_hint="terminal", trigger_type=None, hypothesis="",
                    seed_candidate_ids=None, count=None, instruction="", today=None):
    """校验 + 读取赢家/避坑/既有词上下文（只读）。供 API 在调 DeepSeek 前关闭 DB。"""
    mode = str(mode or "").strip().lower()
    if mode not in MODES:
        raise LivingWaterError("mode 只允许 fission / sandbox", 400, "bad_mode")
    bucket_hint = str(bucket_hint or "terminal").strip().lower()
    if bucket_hint not in ("terminal", "channel"):
        raise LivingWaterError("bucket_hint 只允许 terminal / channel", 400, "bad_bucket")
    target = str(target_tree_node_id or "").strip()
    parent = str(parent_tree_node_id or "").strip()
    if mode == "fission":
        if not target:
            raise LivingWaterError("fission 必须指定 target_tree_node_id", 400, "missing_target")
        parent = parent or target
    else:
        parent = parent or "sandbox"
    if mode == "sandbox" and _active_sandbox_count(con) >= MAX_ACTIVE_SANDBOX:
        raise LivingWaterError(
            "并行沙盒批次已达上限（%d 个 approved/running）；请先止损/评估现有沙盒" % MAX_ACTIVE_SANDBOX,
            409, "sandbox_limit")
    trig = str(trigger_type or "").strip().lower()
    if not trig:
        trig = "winner_fission" if mode == "fission" else "manual_sandbox"
    if trig not in TRIGGER_TYPES:
        raise LivingWaterError("trigger_type 只允许 %s" % " / ".join(TRIGGER_TYPES), 400, "bad_trigger")
    default_count = 6 if mode == "sandbox" else 4
    try:
        want = int(count) if count not in (None, "") else default_count
    except (TypeError, ValueError):
        raise LivingWaterError("count 必须是 1–6 的整数", 400, "bad_count")
    want = max(MIN_BATCH_WORDS, min(MAX_BATCH_WORDS, want))
    seeds = _as_int_list(seed_candidate_ids)
    hypothesis = str(hypothesis or "").strip()
    instruction = str(instruction or "").strip()
    winners = _winner_candidates(con, seeds)
    avoid = _avoid_context(con)
    tables = _tables(con)
    existing = []
    if "query_queue" in tables:
        existing = [r[0] or "" for r in con.execute("SELECT query FROM query_queue ORDER BY id").fetchall()]
    return {
        "mode": mode,
        "trigger_type": trig,
        "target_tree_node_id": target,
        "parent_tree_node_id": parent,
        "bucket_hint": bucket_hint,
        "hypothesis": hypothesis,
        "instruction": instruction,
        "seed_candidate_ids": seeds,
        "winners": winners,
        "avoid": avoid,
        "existing_queries": existing,
        "count": want,
        "code": _next_batch_code(con, today=today),
    }


def build_prompt(ctx):
    mode = ctx["mode"]
    want = ctx["count"]
    system_prompt = (
        "你是尖兵外贸获客的受控活水补词器（v3.3 阶段 3）。"
        "只输出严格 JSON 对象：{\"queries\": [\"...\"]}，不要解释、不要 markdown。"
        "每条 query 是可直接交给搜索/采集引擎（Tavily）的高信噪比商业站查询词；"
        "不要泛泛行业词、不要博客/新闻/图库/电商平台聚合页；"
        "禁止与已有 query 重复或高度相似；禁止重走已止损方向与 0 产出节点。"
    )
    payload = {
        "mode": mode,
        "target_tree_node_id": ctx.get("target_tree_node_id") or "",
        "parent_tree_node_id": ctx.get("parent_tree_node_id") or "",
        "bucket_hint": ctx.get("bucket_hint") or "terminal",
        "hypothesis": ctx.get("hypothesis") or "",
        "extra_instruction": ctx.get("instruction") or "",
        "max_queries": want,
        "reference_winners": ctx.get("winners") or [],
        "avoid_stopped_batches": (ctx.get("avoid") or {}).get("stopped_batches") or [],
        "zero_output_nodes_must_avoid": (ctx.get("avoid") or {}).get("zero_output_nodes") or [],
        "existing_queries_must_not_duplicate": ctx.get("existing_queries") or [],
    }
    rules = []
    if mode == "sandbox":
        rules = [
            "这是「新垂类 6 词沙盒」：最多输出 %d 条（硬上限 6）query。" % want,
            "每条必须包含舵机/执行器硬锚点（servo / actuator / motor / drive 等）。",
            "每条必须自带排除词：-blog -news -amazon -aliexpress。",
            "围绕用户输入的细分场景与五问假设（谁在买 / 买什么 / 为什么买 / 怎么搜 / 从哪验真）生成可验真的商业站词。",
        ]
    elif mode == "fission":
        rules = [
            "这是「赢家多语种 / 型号裂变」：最多输出 %d 条 query（1–6 硬上限 6）。" % want,
            "围绕现有高良率枝（%s）按真实型号、真实产品线或欧美日多语种商业站词横向扩词；" % " / ".join(FISSION_BRANCHES),
            "可参考 reference_winners 的 f_what / suppliers / domain / location 信号；",
            "不要重复已止损批次或 0 产出节点的方向。",
        ]
    payload["mode_rules"] = rules
    user_prompt = (
        "请按下面的上下文生成候选词，只返回 JSON：\n" +
        json.dumps(payload, ensure_ascii=False, indent=1)
    )
    return system_prompt, user_prompt


def _ensure_sandbox_guard(q):
    """沙盒词护栏：补硬锚点与排除词（小写比较，保持查询词原样）。"""
    s = str(q or "").strip()
    if not s:
        return s
    if not re.search(r"servo|actuator|舵机|执行器", s, re.I):
        s += " servo actuator"
    low = s.lower()
    missing = [tok for tok in SANDBOX_EXCLUSIONS if tok not in low]
    if missing:
        s += " " + " ".join(missing)
    return s


def generate_propose_queries(ctx, llm_fn=None):
    """调用 LLM（可注入）→ 解析 → 沙盒护栏 → 精确/高相似去重 → 截断 1–6 条。"""
    system_prompt, user_prompt = build_prompt(ctx)
    fn = llm_fn or llm_client.chat_json
    data = fn(system_prompt, user_prompt)
    if not isinstance(data, dict):
        raise LivingWaterError("LLM 返回不是 JSON 对象", 502, "llm_bad_json")
    raw = data.get("queries")
    if raw is None:
        raw = data.get("words")
    if not isinstance(raw, list):
        raise LivingWaterError("LLM 返回缺少 queries 数组", 502, "llm_bad_queries")
    existing_norm = [_norm_query(x) for x in (ctx.get("existing_queries") or []) if _norm_query(x)]
    selected = []
    selected_norm = []
    dropped = 0
    for item in raw:
        if isinstance(item, dict):
            q = item.get("query") or item.get("text") or item.get("q") or ""
        else:
            q = item
        s = _strip_wrapping_quotes(q)
        if not s:
            continue
        if ctx.get("mode") == "sandbox":
            s = _ensure_sandbox_guard(s)
        n = _norm_query(s)
        if not n:
            continue
        if any(n == e or _queries_similar(n, e) for e in existing_norm):
            dropped += 1
            continue
        if any(n == e or _queries_similar(n, e) for e in selected_norm):
            dropped += 1
            continue
        selected.append(s)
        selected_norm.append(n)
        if len(selected) >= ctx["count"]:
            break
    if not selected:
        raise LivingWaterError("去重后没有新的可入库查询词", 409, "no_new_queries")
    return {"queries": selected, "dropped_duplicates": dropped, "raw_count": len(raw)}


# ─────────────────────────── 事件 / 审计 ───────────────────────────
def _add_event(con, batch_id, tree_node_id, stage, query_id=None, metric=None,
               note="", actor="system", created_at=None):
    cur = con.execute(
        "INSERT INTO living_water_events (batch_id, tree_node_id, query_id, stage, metric_json, "
        "note, actor, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (int(batch_id), str(tree_node_id or ""), query_id, stage,
         json.dumps(metric or {}, ensure_ascii=False), str(note or ""),
         str(actor or "system"), created_at or _now()),
    )
    return cur.lastrowid


def _log_activity(activity_path, batch_id, action, company, detail, actor="operator"):
    from workbench import activity as wb_activity
    path = Path(activity_path) if activity_path else ACTIVITY_FILE
    return wb_activity.log_activity("living_water", batch_id, action, company=str(company or ""),
                                    field="", old_val="", new_val=str(detail or ""),
                                    actor=str(actor or "operator"), path=path)


def _batch_queries(con, batch_id):
    tables = _tables(con)
    if "query_queue" not in tables or "batch_id" not in _cols(con, "query_queue"):
        return []
    return _dict_rows(
        con,
        "SELECT id, tree_node_id, bucket_hint, query, status, used_on, COALESCE(found_cnt,0) AS found_cnt, "
        "created_on, batch_id, COALESCE(origin,'manual') AS origin, "
        "COALESCE(approval_status,'approved') AS approval_status "
        "FROM query_queue WHERE batch_id=? ORDER BY id", (int(batch_id),))


def _batch_dict(con, row):
    b = dict(row)
    b["seed_candidate_ids"] = _as_int_list(b.get("seed_candidate_ids"))
    b["queries"] = _batch_queries(con, b["id"])
    return b


def _get_batch(con, batch_id):
    tables = _tables(con)
    if "living_water_batches" not in tables:
        raise LivingWaterError("living_water_batches 表不存在（请先运行迁移）", 500, "no_table")
    rows = _dict_rows(con, "SELECT * FROM living_water_batches WHERE id=?", (int(batch_id),))
    if not rows:
        raise LivingWaterError("活水批次不存在：id=%s" % batch_id, 404, "batch_not_found")
    return _batch_dict(con, rows[0])


def _event_dicts(con, where="", args=(), limit=None):
    tables = _tables(con)
    if "living_water_events" not in tables:
        return []
    sql = "SELECT * FROM living_water_events " + where + " ORDER BY id"
    if limit:
        sql += " LIMIT %d" % int(limit)
    rows = _dict_rows(con, sql, args)
    for r in rows:
        r["metric"] = _parse_json(r.get("metric_json"), {})
    return rows


# ─────────────────────────── 生成落库 / 审批 / 止损 / 转正 ───────────────────────────
def save_proposed_batch(con, ctx, generated, actor="system", activity_path=None):
    """把生成的词落 living_water_batches(proposed) + query_queue(pending_approval) + propose 事件。

    并行沙盒 ≤2 与批次编号都在 BEGIN IMMEDIATE 写锁内原子复查，避免并发 propose 绕过上限或撞 UNIQUE。
    """
    queries = [str(q or "").strip() for q in (generated.get("queries") if isinstance(generated, dict) else generated) or []
               if str(q or "").strip()]
    if not queries:
        raise LivingWaterError("没有可落库的查询词", 400, "empty_queries")
    queries = queries[:MAX_BATCH_WORDS]
    mode = ctx["mode"]
    if con.in_transaction:
        con.rollback()
    con.execute("BEGIN IMMEDIATE")
    try:
        if mode == "sandbox" and _active_sandbox_count(con) >= MAX_ACTIVE_SANDBOX:
            raise LivingWaterError(
                "并行沙盒批次已达上限（%d 个 approved/running）" % MAX_ACTIVE_SANDBOX,
                409, "sandbox_limit")
        code = ctx.get("code") or _next_batch_code(con)
        exists = con.execute("SELECT 1 FROM living_water_batches WHERE code=?", (code,)).fetchone()
        if exists:
            code = _next_batch_code(con)
        parent = ctx.get("parent_tree_node_id") or ("sandbox" if mode == "sandbox" else ctx.get("target_tree_node_id"))
        target = ctx.get("target_tree_node_id") or ""
        if mode == "sandbox" and not target:
            trunk = parent.split("/")[0] if "/" in parent else (parent or "sandbox")
            target = "%s/%s" % (trunk, code.lower())
        if not target:
            raise LivingWaterError("fission 必须指定 target_tree_node_id", 400, "missing_target")
        origin = QUERY_ORIGINS[mode]
        now = _now()
        cur = con.execute(
            "INSERT INTO living_water_batches (code, trigger_type, mode, target_tree_node_id, "
            "parent_tree_node_id, bucket_hint, seed_candidate_ids, hypothesis, status, decision_note, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,'proposed','',?,?)",
            (code, ctx.get("trigger_type") or ("winner_fission" if mode == "fission" else "manual_sandbox"),
             mode, target, parent, ctx.get("bucket_hint") or "terminal",
             json.dumps(ctx.get("seed_candidate_ids") or [], ensure_ascii=False),
             ctx.get("hypothesis") or "", now, now),
        )
        batch_id = int(cur.lastrowid)
        ids = []
        skipped = 0
        for q in queries:
            try:
                c2 = con.execute(
                    "INSERT INTO query_queue (tree_node_id, bucket_hint, query, status, batch_id, origin, approval_status) "
                    "VALUES (?,?,?,'pending',?,?, 'pending_approval')",
                    (target, ctx.get("bucket_hint") or "terminal", q, batch_id, origin),
                )
                ids.append(int(c2.lastrowid))
            except sqlite3.IntegrityError:
                skipped += 1
        if not ids:
            raise LivingWaterError("去重后没有新的可入库查询词", 409, "no_new_queries")
        _add_event(con, batch_id, target, "propose", None,
                   {"query_ids": ids, "queries": queries, "count": len(ids),
                    "seed_candidate_ids": ctx.get("seed_candidate_ids") or [],
                    "mode": mode, "trigger_type": ctx.get("trigger_type") or ""},
                   note=ctx.get("hypothesis") or "", actor=actor, created_at=now)
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, batch_id, "proposed", code,
                  "提议 %s（%s · %d 词）" % (code, mode, len(ids)), actor=actor)
    batch = _get_batch(con, batch_id)
    batch["queries"] = _batch_queries(con, batch_id)
    return {"batch": batch, "queries": batch["queries"], "skipped_duplicates": skipped,
            "dropped_duplicates": int((generated or {}).get("dropped_duplicates", 0))
            if isinstance(generated, dict) else 0}

def propose_batch(con, mode, target_tree_node_id=None, parent_tree_node_id=None,
                  bucket_hint="terminal", trigger_type=None, hypothesis="",
                  seed_candidate_ids=None, count=None, instruction="", actor="system",
                  activity_path=None, llm_fn=None, today=None):
    """一站式提议（CLI / 测试 / 直接导入用）。API 层为「调 LLM 前关 DB」走 prepare→generate→save。"""
    ctx = prepare_propose(con, mode, target_tree_node_id=target_tree_node_id,
                          parent_tree_node_id=parent_tree_node_id, bucket_hint=bucket_hint,
                          trigger_type=trigger_type, hypothesis=hypothesis,
                          seed_candidate_ids=seed_candidate_ids, count=count,
                          instruction=instruction, today=today)
    generated = generate_propose_queries(ctx, llm_fn=llm_fn)
    return save_proposed_batch(con, ctx, generated, actor=actor, activity_path=activity_path)


def approve_batch(con, batch_id, note="", actor="user", activity_path=None):
    if con.in_transaction:
        con.rollback()
    con.execute("BEGIN IMMEDIATE")
    try:
        b = _get_batch(con, batch_id)
        if b["status"] != "proposed":
            raise LivingWaterError("仅 proposed 批次可审批（当前 %s）" % b["status"], 409, "bad_status")
        if b["mode"] == "sandbox" and _active_sandbox_count(con, exclude_batch_id=batch_id) >= MAX_ACTIVE_SANDBOX:
            raise LivingWaterError(
                "并行沙盒批次已达上限（%d 个 approved/running）" % MAX_ACTIVE_SANDBOX, 409, "sandbox_limit")
        now = _now()
        cur = con.execute(
            "UPDATE query_queue SET approval_status='approved' WHERE batch_id=? AND approval_status='pending_approval'",
            (int(batch_id),))
        n = int(cur.rowcount or 0)
        con.execute(
            "UPDATE living_water_batches SET status='approved', approved_at=?, decision_note=?, updated_at=? WHERE id=?",
            (now, str(note or ""), now, int(batch_id)))
        _add_event(con, batch_id, b["target_tree_node_id"], "approve", None,
                   {"approved_queries": n, "query_ids": [q["id"] for q in b.get("queries") or []]},
                   note=note, actor=actor, created_at=now)
        con.commit()
    except Exception:
        con.rollback()
        raise
    _log_activity(activity_path, batch_id, "approved", b.get("code") or "",
                  "批准 %s（%d 词）" % (b.get("code") or "", n), actor=actor)
    out = _get_batch(con, batch_id)
    out["approved_queries"] = n
    return out

def stop_batch(con, batch_id, note="", actor="user", activity_path=None):
    b = _get_batch(con, batch_id)
    if b["status"] == "promoted":
        raise LivingWaterError("已转正批次不可止损", 409, "bad_status")
    if b["status"] == "stopped":
        return b
    now = _now()
    cur = con.execute(
        "UPDATE query_queue SET status='skipped', approval_status='rejected' "
        "WHERE batch_id=? AND status='pending'", (int(batch_id),))
    skipped = int(cur.rowcount or 0)
    con.execute(
        "UPDATE query_queue SET approval_status='rejected' "
        "WHERE batch_id=? AND approval_status='pending_approval'", (int(batch_id),))
    con.execute(
        "UPDATE living_water_batches SET status='stopped', decision_note=?, updated_at=? WHERE id=?",
        (str(note or ""), now, int(batch_id)))
    _add_event(con, batch_id, b["target_tree_node_id"], "stop", None,
               {"skipped_queries": skipped, "note": str(note or "")},
               note=note, actor=actor, created_at=now)
    con.commit()
    _log_activity(activity_path, batch_id, "stopped", b.get("code") or "",
                  "止损 %s（跳过 %d 条未跑词）" % (b.get("code") or "", skipped), actor=actor)
    out = _get_batch(con, batch_id)
    out["skipped_queries"] = skipped
    return out


def promote_batch(con, batch_id, note="", actor="user", activity_path=None):
    b = _get_batch(con, batch_id)
    if b["status"] not in ("approved", "running", "evaluated"):
        if b["status"] == "stopped":
            raise LivingWaterError("已止损批次不可转正", 409, "bad_status")
        raise LivingWaterError("仅 approved / running / evaluated 批次可转正（当前 %s）" % b["status"],
                               409, "bad_status")
    ev = evaluate_batch(con, batch_id)
    now = _now()
    con.execute(
        "UPDATE living_water_batches SET status='promoted', decision_note=?, updated_at=? WHERE id=?",
        (str(note or ""), now, int(batch_id)))
    _add_event(con, batch_id, b["target_tree_node_id"], "promote", None,
               {"metrics": ev.get("metrics"), "diagnostic_codes": ev.get("diagnostic_codes")},
               note=note, actor=actor, created_at=now)
    con.commit()
    _log_activity(activity_path, batch_id, "promoted", b.get("code") or "",
                  "转正 %s" % (b.get("code") or ""), actor=actor)
    out = _get_batch(con, batch_id)
    out["evaluation"] = eval_batch_for_output(con, batch_id)
    return out


def _editable_query(con, qid):
    tables = _tables(con)
    if "query_queue" not in tables:
        raise LivingWaterError("query_queue 不存在", 500, "no_table")
    cols = _cols(con, "query_queue")
    if "approval_status" not in cols or "batch_id" not in cols:
        raise LivingWaterError("query_queue 尚未迁移活水列", 409, "no_migration")
    rows = _dict_rows(con, "SELECT * FROM query_queue WHERE id=?", (int(qid),))
    if not rows:
        raise LivingWaterError("查询词不存在：id=%s" % qid, 404, "query_not_found")
    q = rows[0]
    if (q.get("approval_status") or "") != "pending_approval":
        raise LivingWaterError("仅允许修改 / 删除 pending_approval 词", 409, "not_pending_approval")
    b = _get_batch(con, q.get("batch_id"))
    if b["status"] != "proposed":
        raise LivingWaterError("仅 proposed 批次下的待审词可改 / 删（当前批次 %s）" % b["status"],
                               409, "batch_not_proposed")
    return q, b


def edit_query(con, qid, new_query, note="", actor="user", activity_path=None):
    q, b = _editable_query(con, qid)
    nq = str(new_query or "").strip()
    if not nq:
        raise LivingWaterError("新查询词不能为空", 400, "empty_query")
    old = q.get("query") or ""
    nn = _norm_query(nq)
    for r in _dict_rows(con, "SELECT id, query FROM query_queue WHERE id<>?", (int(qid),)):
        en = _norm_query(r["query"])
        if nn == en or _queries_similar(nn, en):
            raise LivingWaterError("新查询词与已有词重复或高度相似（#%s）" % r["id"], 409, "duplicate_query")
    if nq == old:
        return {"query": _batch_queries_by_id(con, qid), "unchanged": True}
    con.execute("UPDATE query_queue SET query=? WHERE id=?", (nq, int(qid)))
    _add_event(con, q["batch_id"], q.get("tree_node_id") or b["target_tree_node_id"], "edit_query",
               int(qid), {"old": old, "new": nq}, note=note, actor=actor)
    con.commit()
    _log_activity(activity_path, q["batch_id"], "edited", b.get("code") or "",
                  "改词 #%s：%s → %s" % (qid, old[:30], nq[:30]), actor=actor)
    return {"query": _batch_queries_by_id(con, qid), "unchanged": False}


def delete_query(con, qid, note="", actor="user", activity_path=None):
    q, b = _editable_query(con, qid)
    old = q.get("query") or ""
    con.execute("DELETE FROM query_queue WHERE id=?", (int(qid),))
    _add_event(con, q["batch_id"], q.get("tree_node_id") or b["target_tree_node_id"], "edit_query",
               int(qid), {"deleted": True, "query": old}, note=note, actor=actor)
    con.commit()
    _log_activity(activity_path, q["batch_id"], "deleted", b.get("code") or "",
                  "删词 #%s：%s" % (qid, old[:40]), actor=actor)
    return {"deleted": True, "query_id": int(qid), "query": old}


def _batch_queries_by_id(con, qid):
    rows = _dict_rows(
        con,
        "SELECT id, tree_node_id, bucket_hint, query, status, used_on, COALESCE(found_cnt,0) AS found_cnt, "
        "created_on, batch_id, COALESCE(origin,'manual') AS origin, "
        "COALESCE(approval_status,'approved') AS approval_status FROM query_queue WHERE id=?", (int(qid),))
    return rows[0] if rows else None


# ─────────────────────────── 全链路血缘评估 ───────────────────────────
def _domain_of(r):
    d = str(r.get("root_domain") or r.get("domain") or "").strip().lower()
    if d.startswith("www."):
        d = d[4:]
    return d


def _is_reply_result(result):
    s = str(result or "")
    return any(k in s for k in REPLY_KEYWORDS)


def _candidate_metrics(con, cand_ids):
    ids = sorted({int(x) for x in (cand_ids or []) if x is not None})
    base = {"new_domains": 0, "live_terminal": 0, "live_rate": 0.0, "with_email": 0,
            "verified_ok": 0, "drafted": 0, "replied": 0, "non_anim_live_terminal": 0,
            "candidates": 0}
    if not ids:
        return base
    ph = ",".join("?" * len(ids))
    rows = _dict_rows(con, "SELECT * FROM candidates WHERE id IN (%s)" % ph, tuple(ids))
    domains = set()
    live_rows = []
    for r in rows:
        d = _domain_of(r)
        if d:
            domains.add(d)
        st = str(r.get("status") or "")
        if st not in ("rejected", "parked_qdd") and str(r.get("bucket") or "").lower() == "terminal":
            live_rows.append(r)
    live_domains = {_domain_of(r) for r in live_rows if _domain_of(r)}
    with_email = sum(1 for r in live_rows
                     if (r.get("verified_email") or "").strip() or (r.get("emails") or "").strip())
    verified_ok = sum(1 for r in rows
                      if (r.get("verified_email") or "").strip()
                      and str(r.get("verify_status") or "").lower() in ("valid", "safe", "role_account"))
    drafted_ids = {r[0] for r in con.execute(
        "SELECT DISTINCT candidate_id FROM outreach_drafts WHERE candidate_id IN (%s)" % ph, tuple(ids))} \
        if "outreach_drafts" in _tables(con) else set()
    drafted = 0
    for r in rows:
        if (r.get("delivered_on") or "").strip() or (r.get("sent_on") or "").strip() or int(r["id"]) in drafted_ids:
            drafted += 1
    replied_ids = set()
    if "feedback" in _tables(con):
        for fr in _dict_rows(con, "SELECT candidate_id, result FROM feedback WHERE candidate_id IN (%s)" % ph, tuple(ids)):
            if _is_reply_result(fr.get("result")):
                replied_ids.add(int(fr["candidate_id"]))
    non_anim = 0
    for r in live_rows:
        try:
            if not daily_card.is_animatronics(r):
                non_anim += 1
        except Exception:  # noqa: BLE001
            non_anim += 1
    nd = len(domains)
    lt = len(live_rows)
    return {"new_domains": nd, "live_terminal": lt,
            "live_rate": round(len(live_domains) / float(nd), 4) if nd else 0.0,
            "with_email": with_email, "verified_ok": verified_ok,
            "drafted": drafted, "replied": len(replied_ids),
            "non_anim_live_terminal": non_anim, "candidates": len(rows)}


def _diagnostics(m, done_queries):
    codes = []
    nd, lt = m["new_domains"], m["live_terminal"]
    if nd >= 10 and lt == 0:
        codes.append("too_broad_zero_live")
    if lt > 0 and m["live_rate"] >= LIVE_RATE_FOR_EMAIL and (m["with_email"] / float(lt)) < EMAIL_FRACTION_FLOOR:
        codes.append("form_heavy_no_email")
    if done_queries > 0 and nd == 0:
        codes.append("duplicate_overlap")
    if (done_queries >= 4 and lt == 0) or (done_queries >= 6 and lt < 2):
        codes.append("stop_recommended")
    if m.get("non_anim_live_terminal", 0) >= 3:
        codes.append("healthy_ready_promote")
    return codes


def _diag_objs(codes):
    return [{"code": c, "label": DIAGNOSTIC_LABELS[c][0], "level": DIAGNOSTIC_LABELS[c][1],
             "advice": DIAGNOSTIC_LABELS[c][2]} for c in codes]


def _funnel_view(m, total_q, done_q):
    return [
        {"key": "queries", "label": "已跑词 / 总词", "done": done_q, "total": total_q},
        {"key": "domains", "label": "抓回新域", "value": m["new_domains"]},
        {"key": "live_terminal", "label": "快筛存活终端（存活率）",
         "value": m["live_terminal"], "rate": m["live_rate"]},
        {"key": "with_email", "label": "有效邮箱", "value": m["with_email"]},
        {"key": "verified_ok", "label": "验活通过", "value": m["verified_ok"]},
        {"key": "outreach", "label": "出卡 / 回信", "drafted": m["drafted"], "replied": m["replied"]},
    ]


def evaluate_batch(con, batch_id, write_event=False, actor="system", note="", activity_path=None):
    """按 living_water_batches.id → query_queue.batch_id → candidate_nodes.query_id → candidates
    → outreach_drafts / feedback 精确汇总批次与单条 query_id 级 6 段漏斗 + 5 类诊断标签。"""
    b = _get_batch(con, batch_id)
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
    bm = _candidate_metrics(con, all_cids)
    done_total = sum(1 for q in qrows if (q.get("status") or "") == "done")
    bm.update({"queries_total": len(qrows), "queries_done": done_total})
    bcodes = _diagnostics(bm, done_total)
    per_query = []
    for q in qrows:
        qm = _candidate_metrics(con, cand_by_query.get(int(q["id"]), set()))
        qdone = 1 if (q.get("status") or "") == "done" else 0
        qcodes = _diagnostics(qm, qdone)
        per_query.append({
            "query_id": q["id"],
            "query": q.get("query") or "",
            "tree_node_id": q.get("tree_node_id") or "",
            "status": q.get("status") or "",
            "approval_status": q.get("approval_status") or "",
            "origin": q.get("origin") or "manual",
            "batch_id": q.get("batch_id"),
            "found_cnt": int(q.get("found_cnt") or 0),
            "used_on": q.get("used_on") or "",
            "metrics": qm,
            "funnel": _funnel_view(qm, 1, qdone),
            "diagnostics": _diag_objs(qcodes),
            "diagnostic_codes": qcodes,
        })
    metrics = {k: bm[k] for k in ("queries_total", "queries_done", "new_domains", "live_terminal",
                                  "live_rate", "with_email", "verified_ok", "drafted", "replied",
                                  "non_anim_live_terminal", "candidates")}
    result = {
        "batch_id": int(batch_id),
        "code": b.get("code") or "",
        "status": b.get("status") or "",
        "mode": b.get("mode") or "",
        "target_tree_node_id": b.get("target_tree_node_id") or "",
        "metrics": metrics,
        "funnel": _funnel_view(bm, len(qrows), done_total),
        "diagnostic_codes": bcodes,
        "diagnostics": _diag_objs(bcodes),
        "per_query": per_query,
        "evaluated_at": _now(),
    }
    if write_event:
        now = result["evaluated_at"]
        eid = _add_event(con, batch_id, b["target_tree_node_id"], "evaluate", None,
                         {"metrics": metrics, "diagnostic_codes": bcodes,
                          "queries": [{"query_id": pq["query_id"], "status": pq["status"],
                                       "metrics": pq["metrics"]} for pq in per_query]},
                         note=note, actor=actor, created_at=now)
        con.execute("UPDATE living_water_batches SET evaluated_at=?, updated_at=? WHERE id=?",
                    (now, now, int(batch_id)))
        con.commit()
        _log_activity(activity_path, batch_id, "evaluated", b.get("code") or "",
                      "评估 %s（diagnostics=%s）" % (b.get("code") or "", ",".join(bcodes) or "无"),
                      actor=actor)
        result["event_id"] = eid
        result["written"] = True
    else:
        result["written"] = False
    return result


def eval_batch_for_output(con, batch_id):
    return evaluate_batch(con, batch_id, write_event=False)


def _reference_candidates(con, seed_ids):
    ids = [int(x) for x in (seed_ids or []) if str(x).strip().isdigit()]
    if not ids or "candidates" not in _tables(con):
        return []
    ph = ",".join("?" * len(ids))
    rows = _dict_rows(con, "SELECT * FROM candidates WHERE id IN (%s)" % ph, tuple(ids))
    out = []
    for r in rows:
        try:
            r["_priority"] = daily_card.priority_of(r)
        except Exception:  # noqa: BLE001
            r["_priority"] = ""
        out.append(_winner_view(r))
    return out


def get_batch_detail(con, batch_id):
    b = _get_batch(con, batch_id)
    ev = evaluate_batch(con, batch_id, write_event=False)
    events = _event_dicts(con, "WHERE batch_id=?", (int(batch_id),))
    return {
        "batch": {k: b[k] for k in b if k != "queries"},
        "queries": ev["per_query"],
        "evaluation": ev,
        "events": events,
        "reference_candidates": _reference_candidates(con, b.get("seed_candidate_ids")),
    }


def list_batches(con, status=None, tree_node_id=None):
    tables = _tables(con)
    if "living_water_batches" not in tables:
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
    out = []
    for row in rows:
        b = _batch_dict(con, row)
        b["evaluation"] = evaluate_batch(con, b["id"], write_event=False)
        b["queries"] = b["evaluation"]["per_query"]
        out.append(b)
    return out


def graph_data(con):
    """供 /api/tree-graph 使用：返回 (batches, events)（events 为最近 1000 条，含 parsed metric）。"""
    tables = _tables(con)
    batches = _dict_rows(con, "SELECT * FROM living_water_batches ORDER BY id") if "living_water_batches" in tables else []
    for b in batches:
        b["seed_candidate_ids"] = _as_int_list(b.get("seed_candidate_ids"))
    events = _event_dicts(con, "", (), limit=1000) if "living_water_events" in tables else []
    return batches, events


# ─────────────────────────── CLI（只读诊断） ───────────────────────────
def _ro_conn(db_path):
    return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description="活水模块只读诊断（v3.3 阶段 3；不提供写库参数）")
    ap.add_argument("--db", default=str(ROOT / "02-线索" / "leads.db"))
    ap.add_argument("--list", action="store_true", help="列出全部活水批次及实时评估诊断")
    ap.add_argument("--batch", type=int, default=None, help="查看单个批次详情（单条词漏斗 + 事件）")
    a = ap.parse_args(argv)
    con = _ro_conn(a.db)
    con.row_factory = sqlite3.Row
    try:
        if a.batch is not None:
            d = get_batch_detail(con, a.batch)
            print(json.dumps(d, ensure_ascii=False, indent=1))
            return 0
        rows = list_batches(con)
        print("活水批次：%d" % len(rows))
        for b in rows:
            ev = b.get("evaluation") or {}
            m = ev.get("metrics") or {}
            print("  #%s %s %-8s %-8s target=%s parent=%s queries=%s/%s domains=%s live=%s(%s) diag=%s" % (
                b["id"], b.get("code") or "", b.get("mode") or "", b.get("status") or "",
                b.get("target_tree_node_id") or "", b.get("parent_tree_node_id") or "",
                m.get("queries_done", 0), m.get("queries_total", 0),
                m.get("new_domains", 0), m.get("live_terminal", 0),
                m.get("live_rate", 0), ",".join(ev.get("diagnostic_codes") or []) or "无"))
        return 0
    except LivingWaterError as e:
        print("错误：%s" % e)
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
