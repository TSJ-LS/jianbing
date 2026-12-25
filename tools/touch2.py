"""Touch 2 二次轻跟进引擎（v3.1 阶段 1，纯后端）。

职责：
- 资格筛选与免打扰硬锁（只对 outreach_drafts 有真实 sent_message_id + sent_at 的记录生效）；
- 5 个工作日硬口径：严格按 outreach_drafts.sent_at（本地日期）算工作日（周一至周五），
  min_biz_days=5、max_cal_days=30 超窗排除；严禁回落到 candidates.sent_on / card_date；
- 5 类新筹码角度 + DeepSeek 生成（最多 2 轮打回重试）+ qa_check_touch2 硬门禁；
- 只落 followup_drafts(status='draft') 预览；绝不自动推草稿箱、绝不自动发送（push 由人工触发）。

用法（只读自检）：
    python tools/touch2.py --eligible [--db PATH]
"""
import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta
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

DB = ROOT / "02-线索" / "leads.db"

MIN_BIZ_DAYS = 5
MAX_CAL_DAYS = 30
OOO_EXTRA_DAYS = 7
MAX_WORDS = 55
MAX_RETRIES = 2

ANGLE_ORDER = ("step_cad", "wire_custom", "sample_spec", "referral_nudge", "moq_restock")
ANGLES = {
    "step_cad": "Offer the 3D STEP (CAD) drawing of the servo for their design review",
    "wire_custom": "Offer custom wire length / connector termination options",
    "sample_spec": "Offer measured sample data / spec sheet for bench evaluation",
    "referral_nudge": "Light referral nudge: ask them to point to the right colleague "
                      "(default for generic / front-desk inboxes)",
    "moq_restock": "Channel angle: small 7-day mixed-model trial order / low-MOQ restock",
}

BANNED_PHRASES = (
    "just checking in",
    "circling back",
    "bumping this",
    "touching base",
    "did you see my last email",
    "following up",
    "follow up",
    "just wanted to check",
    "any update on",
)

_SKU_RE = re.compile(r"\b[A-Z]{2,4}-[A-Z0-9]{1,}(?:-[A-Z0-9]+)*\b")
_SKU_CI_RE = re.compile(r"\b[A-Za-z]{2,4}-[A-Za-z0-9]{1,}(?:-[A-Za-z0-9]+)*\b")
_PRICE_RE = re.compile(
    r"(?:US\$|\$|EUR\s?|€|£|¥)\s?\d+(?:[.,]\d+)?|\b\d+(?:[.,]\d+)?\s*(?:USD|EUR|RMB|CNY)\b")
_SIG_RE = re.compile(r"(?is)\s*Best,\s*\n?\s*Suzhi Ou\s*$")
_SUBJ_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|aw|sv|vs|fwd?|tr|wg)\s*(?:\[\d+\])?\s*[:：]|回复|答复|转发|回复全部|自動回覆)\s*", re.I)
_GENERIC_LOCAL_RE = re.compile(
    r"^(info|infodesk|sales|support|contact|hello|hi|office|admin|service|enquiry|inquiry|"
    r"order|orders|shop|mail|team|marketing|hr|careers|"
    # 2026-12-23 同步 B 线欧洲职能前缀（status_map.ROLE_LOCALS / outreach_route.ROLE_LOCAL）：
    # anfrage(德·询价) / pedidos(西·订单) / obchod(捷·商店) / sklep(波·商店) / biuro(波·办公室)
    # / kontakt(德波·联系) + objednavky(捷·订单，#646 Peckamodel 同为 safe 职能箱)
    r"anfrage|pedidos|obchod|sklep|biuro|kontakt|objednavky)([+._-].*)?$", re.I)


def _sku_tokens(text):
    """SKU 候选：原大写严格式 ∪ 大小写无关且必含数字（拦住小写新 SKU，不误伤 low-cost / high-torque / re-check）。"""
    found = {s.upper() for s in _SKU_RE.findall(text or "")}
    for tok in _SKU_CI_RE.findall(text or ""):
        if any(ch.isdigit() for ch in tok):
            found.add(tok.upper())
    return found
_LINK_RE = re.compile(r"https?://|www\.|\[[^\]]+\]\([^)]+\)", re.I)


class Touch2Error(ValueError):
    """业务错误（带 HTTP 语义状态码与 reason，供 API 层映射）。"""

    def __init__(self, message, status_code=400, reason=""):
        super().__init__(message)
        self.status_code = int(status_code)
        self.reason = reason or ""


def _dict_rows(con, sql, args=()):
    cur = con.execute(sql, args)
    keys = [d[0] for d in cur.description]
    return [dict(zip(keys, r)) for r in cur.fetchall()]


def _tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def parse_day(value):
    """'YYYY-MM-DD' 或 'YYYY-MM-DD HH:MM:SS' / ISO → date；失败 None。"""
    s = str(value or "").strip()
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def biz_days_between(start, end):
    """(start, end] 之间的工作日数（周一至周五）；end <= start 返回 0。"""
    if start is None or end is None or end <= start:
        return 0
    n = 0
    d = start + timedelta(days=1)
    while d <= end:
        if d.weekday() < 5:
            n += 1
        d += timedelta(days=1)
    return n


def recommended_angle(email, cand=None):
    """通用箱 / 前台箱默认推荐 referral_nudge；其余默认 step_cad。"""
    local = (email or "").split("@")[0].strip().lower()
    vs = ((cand or {}).get("verify_status") or "").strip().lower()
    if vs == "role_account" or _GENERIC_LOCAL_RE.match(local):
        return "referral_nudge"
    return "step_cad"


def default_subject(parent_subject):
    out = str(parent_subject or "").strip()
    for _ in range(6):
        new = _SUBJ_PREFIX_RE.sub("", out, count=1).strip()
        if new == out:
            break
        out = new
    return "Re: " + out if out else ""


# ────────────────────────── 免打扰硬锁 + 资格评估 ──────────────────────────
def _check_locks(con, parent, cand, exclude_followup_id=None, include_status_lock=True):
    cand = cand or {}
    reasons = []
    had_ooo = False
    ooo_gate = None
    tables = _tables(con)
    cid = parent.get("candidate_id")
    did = parent.get("id")
    if "reply_events" in tables:
        rows = _dict_rows(
            con,
            "SELECT event_type, received_at FROM reply_events WHERE (candidate_id=? OR draft_id=?) "
            "AND COALESCE(ignored, 0) = 0 "
            "AND event_type IN ('replied','referral','bounced','mailbox_moved','ooo')", (cid, did))
        for r in rows:
            et = (r.get("event_type") or "").strip().lower()
            if et in ("replied", "referral", "bounced", "mailbox_moved"):
                code = "reply_event:%s" % et
                if code not in reasons:
                    reasons.append(code)
            elif et == "ooo":
                had_ooo = True
                day = parse_day(r.get("received_at"))
                if day:
                    gate = day + timedelta(days=OOO_EXTRA_DAYS)
                    if ooo_gate is None or gate > ooo_gate:
                        ooo_gate = gate
    email = (parent.get("recipient_email") or "").strip().lower()
    if "feedback" in tables:
        fb = _dict_rows(
            con,
            "SELECT id FROM feedback WHERE (candidate_id=? OR (COALESCE(email,'')<>'' AND LOWER(TRIM(email))=?)) "
            "AND (COALESCE(result,'')<>'' OR COALESCE(note,'')<>'') LIMIT 1", (cid, email))
        if fb:
            reasons.append("feedback")
    if "unsubscribe_blacklist" in tables:
        doms = set()
        for d_ in (cand.get("root_domain"), cand.get("domain"), (parent or {}).get("root_domain")):
            x = (d_ or "").strip().lower()
            if x.startswith("www."):
                x = x[4:]
            if x:
                doms.add(x)
        if "@" in email:
            doms.add(email.split("@")[-1])
        expanded = set()
        for x in doms:
            expanded.add(x)
            expanded.add("www." + x)
        hit_email = _dict_rows(
            con, "SELECT 1 FROM unsubscribe_blacklist WHERE COALESCE(email,'')<>'' "
                 "AND LOWER(TRIM(email))=? LIMIT 1", (email,)) if email else []
        hit_dom = []
        if expanded:
            ph = ",".join("?" * len(expanded))
            hit_dom = _dict_rows(
                con, "SELECT 1 FROM unsubscribe_blacklist WHERE COALESCE(root_domain,'')<>'' "
                     "AND LOWER(TRIM(root_domain)) IN (%s) LIMIT 1" % ph, tuple(sorted(expanded)))
        if hit_email:
            reasons.append("unsubscribe:email")
        elif hit_dom:
            reasons.append("unsubscribe:domain")
    vs = (cand.get("verify_status") or "").strip().lower()
    if vs in ("invalid", "spamtrap"):
        reasons.append("verify_status:%s" % vs)
    st = (cand.get("status") or "").strip().lower()
    if st in ("rejected", "parked_qdd"):
        reasons.append("candidate_status:%s" % st)
    # B 线 27bc524：已出卡/已发单命中 hard_reject 时保留 status='delivered' 只改 bucket → 同样必须拦截
    if (cand.get("bucket") or "").strip().lower() == "hard_reject":
        if "candidate_bucket:hard_reject" not in reasons:
            reasons.append("candidate_bucket:hard_reject")
    # 工作台客户对话已人工发出回复 → 锁 Touch 2，避免重复跟进（表不存在时安全跳过）
    if cid is not None and "customer_outbound_emails" in tables:
        co = _dict_rows(con, "SELECT 1 FROM customer_outbound_emails WHERE candidate_id=? LIMIT 1", (cid,))
        if co and "customer_outbound:manual_reply" not in reasons:
            reasons.append("customer_outbound:manual_reply")
    if include_status_lock and "followup_drafts" in tables:
        extra, args = "", []
        if exclude_followup_id is not None:
            extra, args = " AND id<>?", [exclude_followup_id]
        rows2 = _dict_rows(con, "SELECT status FROM followup_drafts WHERE parent_draft_id=?" + extra, [did] + args)
        for r2 in rows2:
            s2 = (r2.get("status") or "").strip().lower()
            if s2 in ("pushed", "sent", "skipped"):
                code = "followup_status:%s" % s2
                if code not in reasons:
                    reasons.append(code)
    return {"blocked": reasons, "had_ooo": had_ooo,
            "ooo_gate_date": ooo_gate.isoformat() if ooo_gate else None}


def _evaluate(con, parent, cand, today, min_biz_days=MIN_BIZ_DAYS, max_cal_days=MAX_CAL_DAYS,
              exclude_followup_id=None, include_status_lock=True):
    locks = _check_locks(con, parent, cand, exclude_followup_id=exclude_followup_id,
                         include_status_lock=include_status_lock)
    reasons = list(locks["blocked"])
    sent_day = parse_day((parent or {}).get("sent_at"))
    cal_days = None
    biz_days = 0
    if sent_day is None:
        code = "not_sent" if not ((parent or {}).get("sent_at") or "").strip() else "sent_at_unparseable"
        if code not in reasons:
            reasons.append(code)
    else:
        cal_days = (today - sent_day).days
        biz_days = biz_days_between(sent_day, today)
        if cal_days > max_cal_days:
            reasons.append("out_of_window")
    gate = locks["ooo_gate_date"]
    ooo_pending = bool(gate and today < date.fromisoformat(gate))
    ready = (not reasons) and biz_days >= min_biz_days and not ooo_pending
    wait_reason = ""
    if not reasons and not ready:
        if ooo_pending and biz_days >= min_biz_days:
            wait_reason = "ooo_gate"
        elif ooo_pending:
            wait_reason = "biz_days+ooo_gate"
        else:
            wait_reason = "biz_days"
    return {"blocked": reasons, "ready": ready, "not_ready": wait_reason,
            "sent_day": sent_day.isoformat() if sent_day else None,
            "cal_days": cal_days, "biz_days": biz_days, "had_ooo": locks["had_ooo"],
            "ooo_gate_date": gate, "ooo_pending": ooo_pending,
            "min_biz_days": min_biz_days, "max_cal_days": max_cal_days}


def _load_parent(con, parent_draft_id):
    rows = _dict_rows(con, "SELECT * FROM outreach_drafts WHERE id=?", (parent_draft_id,))
    if not rows:
        raise Touch2Error("首封草稿不存在：id=%s" % parent_draft_id, 404, "parent_not_found")
    parent = rows[0]
    cand = None
    if parent.get("candidate_id") is not None:
        crows = _dict_rows(con, "SELECT * FROM candidates WHERE id=?", (parent["candidate_id"],))
        cand = crows[0] if crows else None
    return parent, cand


def evaluate_parent(con, parent_draft_id, today=None, **kw):
    """评估单个首封草稿（供 generate / push 复用）。返回 (parent, cand, ev)。"""
    today = today or date.today()
    parent, cand = _load_parent(con, parent_draft_id)
    if not (parent.get("sent_message_id") or "").strip() or not (parent.get("sent_at") or "").strip():
        raise Touch2Error("首封草稿缺少 sent_message_id / sent_at，不进入 Touch 2 资格池", 409, "not_sent")
    ev = _evaluate(con, parent, cand, today, **kw)
    return parent, cand, ev


def eligible_followups(con, today=None, min_biz_days=MIN_BIZ_DAYS, max_cal_days=MAX_CAL_DAYS):
    """待跟进清单 + blocked_summary 拦截计数 + upcoming 尚未满 5 工作日的已发预览数（只读）。"""
    today = today or date.today()
    tables = _tables(con)
    rows = _dict_rows(
        con,
        "SELECT d.id AS parent_draft_id, d.candidate_id, d.recipient_email, d.subject, d.body AS parent_body, "
        "d.sent_at, d.sent_message_id, d.root_domain AS draft_root_domain, d.card_date, "
        "c.company, c.name AS cand_name, c.verify_status, c.status AS cand_status, "
        "c.root_domain AS cand_root_domain, c.domain AS cand_domain, c.tree_node_id, c.email_type, "
        "c.bucket AS cand_bucket, c.location AS cand_location "
        "FROM outreach_drafts d LEFT JOIN candidates c ON c.id=d.candidate_id "
        "WHERE COALESCE(d.sent_message_id,'')<>'' AND COALESCE(d.sent_at,'')<>'' "
        "ORDER BY COALESCE(d.sent_at,'') ASC, d.id ASC")
    existing = {}
    if "followup_drafts" in tables:
        for r in _dict_rows(con, "SELECT id, parent_draft_id, status FROM followup_drafts WHERE touch_no=2"):
            existing[r["parent_draft_id"]] = r
    eligible, upcoming = [], []
    blocked_summary = {}
    for r in rows:
        parent = {"id": r["parent_draft_id"], "candidate_id": r["candidate_id"],
                  "recipient_email": r["recipient_email"], "subject": r["subject"],
                  "sent_at": r["sent_at"], "sent_message_id": r["sent_message_id"],
                  "root_domain": r["draft_root_domain"]}
        cand = {"company": r.get("company"), "name": r.get("cand_name"),
                "verify_status": r.get("verify_status"), "status": r.get("cand_status"),
                "root_domain": r.get("cand_root_domain"), "domain": r.get("cand_domain"),
                "tree_node_id": r.get("tree_node_id"), "email_type": r.get("email_type"),
                "bucket": r.get("cand_bucket")}
        ev = _evaluate(con, parent, cand, today, min_biz_days=min_biz_days, max_cal_days=max_cal_days)
        ex = existing.get(r["parent_draft_id"])
        item = {
            "parent_draft_id": r["parent_draft_id"], "candidate_id": r["candidate_id"],
            "company": cand["company"] or cand["name"] or "",
            "country": r.get("cand_location") or "",
            "recipient_email": r["recipient_email"] or "", "subject": r["subject"] or "",
            "parent_body": r.get("parent_body") or "",
            "sent_message_id": r.get("sent_message_id") or "",
            "sent_at": r["sent_at"] or "", "sent_day": ev["sent_day"],
            "biz_days": ev["biz_days"], "cal_days": ev["cal_days"],
            "had_ooo": ev["had_ooo"], "ooo_gate_date": ev["ooo_gate_date"],
            "recommended_angle": recommended_angle(r["recipient_email"], cand),
            "tree_node_id": cand["tree_node_id"] or "",
            "verify_status": cand["verify_status"] or "",
            "existing_followup_id": ex["id"] if ex else None,
            "existing_followup_status": ex["status"] if ex else None,
        }
        if ev["blocked"]:
            for code in ev["blocked"]:
                blocked_summary[code] = blocked_summary.get(code, 0) + 1
            continue
        if ev["ready"]:
            eligible.append(item)
        else:
            item["wait_reason"] = ev["not_ready"]
            item["biz_days_left"] = max(0, min_biz_days - ev["biz_days"])
            upcoming.append(item)
    return {"today": today.isoformat(), "total_sent": len(rows),
            "eligible": eligible, "upcoming": len(upcoming), "upcoming_items": upcoming[:100],
            "blocked_summary": blocked_summary,
            "eligible_count": len(eligible)}


# ────────────────────────── QA 硬门禁 ──────────────────────────
def _norm_price(tok):
    return re.sub(r"\s+", "", str(tok or "")).lower().replace(",", ".")


def qa_check_touch2(subject, body, parent_body):
    """Touch 2 硬质检：返回错误列表（空列表 = 通过）。"""
    err = []
    subject = "" if subject is None else str(subject)
    body = "" if body is None else str(body)
    parent_body = parent_body or ""
    b = body.replace("\r\n", "\n").strip()
    if not subject.strip():
        err.append("主题为空")
    if not b:
        err.append("正文为空")
    if not subject.isascii():
        err.append("主题含非 ASCII 字符")
    if not b.isascii():
        bad = sorted({c for c in b if ord(c) > 127})[:5]
        err.append("含非 ASCII 字符：%s" % "".join(bad))
    if not re.match(r"^\s*Re:\s+\S", subject):
        err.append("主题须以 Re: 开头")
    if _LINK_RE.search(b) or _LINK_RE.search(subject):
        err.append("含外链（http/https/www/markdown 链接）")
    m = _SIG_RE.search(b)
    if not m:
        err.append("缺极简署名（结尾须为 Best,\\nSuzhi Ou）")
        content = b
    else:
        content = b[:m.start()].strip()
    words = len(content.split())
    if words > MAX_WORDS:
        err.append("词数 %d > %d（去签名后）" % (words, MAX_WORDS))
    low = content.lower()
    for ph in BANNED_PHRASES:
        if ph in low:
            err.append("空话黑名单：%s" % ph)
    pb_up = parent_body.upper()
    for sku in sorted(_sku_tokens(content)):
        if sku not in pb_up:
            err.append("新 SKU 未在首封出现：%s" % sku)
    parent_prices = {_norm_price(x) for x in _PRICE_RE.findall(parent_body)}
    for tok in _PRICE_RE.findall(content):
        if _norm_price(tok) not in parent_prices:
            err.append("价格未在首封出现（禁改价）：%s" % tok)
    q = content.count("?")
    if q > 1:
        err.append("问号多于 1 个（实际 %d）" % q)
    elif q == 1 and not content.rstrip().endswith("?"):
        err.append("问号未落在结尾")
    return err


# ────────────────────────── 生成（DeepSeek，最多 2 轮重试） ──────────────────────────
TOUCH2_SYSTEM_PROMPT = """You are an expert B2B sales copywriter writing a very short, low-pressure second follow-up email (Touch 2) on behalf of Suzhi Ou at Shenzhen BianJie Robotics (robotreal.cn, servo motors).

Hard rules (every one is machine-checked):
1. Output ONLY a JSON object: {"subject": "...", "body": "..."}.
2. subject must be exactly "Re: <first email subject with any Re:/Fwd:/AW: prefix removed>".
3. body must be plain ASCII only: no URLs, no HTML, no markdown.
4. body must be <= 55 words EXCLUDING the signature.
5. The body must end with this exact minimal signature on its own lines:
Best,
Suzhi Ou
6. At most ONE question mark; if you ask a question it must be the LAST sentence of the body content and end with "?".
7. Do NOT mention any SKU / model code that does not already appear in the first email body. Do NOT mention, add or change any price.
8. Never use these cliche phrases: just checking in, circling back, bumping this, touching base, did you see my last email, following up, follow up, just wanted to check, any update on.
9. Keep the same English language and low-pressure tone; add no new claims beyond the first email and the new angle."""


def build_prompts(ctx, instruction="", prev_errors=None):
    prof = ctx.get("candidate_profile") or {}
    user = (
        "First email (Touch 1) subject: %s\n"
        "First email (Touch 1) body:\n\"\"\"\n%s\n\"\"\"\n\n"
        "Candidate background:\n"
        "- Company: %s\n- Contact email: %s\n- What they do: %s\n- Pain: %s\n- Hook: %s\n"
        "- Tree node: %s\n\n"
        "New angle for Touch 2: %s - %s\n"
        "Operator instruction: %s\n\n"
        "Write the Touch 2 follow-up now. Remember: subject = \"%s\", body ASCII, <=55 words before signature, "
        "end signature with \"Best,\\nSuzhi Ou\", at most one question ending with \"?\"."
        % (ctx.get("parent_subject") or "", ctx.get("parent_body") or "",
           prof.get("company") or ctx.get("company") or "", ctx.get("recipient_email") or "",
           prof.get("f_what") or "", prof.get("f_pain") or "", prof.get("f_hook") or "",
           prof.get("tree_node_id") or "", ctx["angle"], ANGLES.get(ctx["angle"], ""),
           instruction or "(none)", ctx.get("default_subject") or "")
    )
    if prev_errors:
        user += "\n\nYour previous draft failed these checks. Fix ALL of them:\n- " + "\n- ".join(prev_errors)
    return TOUCH2_SYSTEM_PROMPT, user


def prepare_generation(con, parent_draft_id, angle, today=None, instruction="",
                       min_biz_days=MIN_BIZ_DAYS, max_cal_days=MAX_CAL_DAYS):
    """校验角度 / 免打扰锁 / 5 工作日口径，返回生成上下文（不调模型、不写库）。"""
    angle = (angle or "").strip()
    if angle not in ANGLES:
        raise Touch2Error("angle 只允许 %s（收到 %r）" % (" / ".join(ANGLE_ORDER), angle), 400, "bad_angle")
    parent, cand, ev = evaluate_parent(con, parent_draft_id, today=today,
                                       min_biz_days=min_biz_days, max_cal_days=max_cal_days)
    if ev["blocked"]:
        raise Touch2Error("免打扰拦截：%s" % ", ".join(ev["blocked"]), 409, ",".join(ev["blocked"]))
    if not ev["ready"]:
        raise Touch2Error("尚未满 %d 个工作日 / OOO 顺延未到期（biz_days=%s, wait=%s）"
                          % (min_biz_days, ev["biz_days"], ev["not_ready"]), 409, ev["not_ready"])
    cand = cand or {}
    profile = {k: cand.get(k) or "" for k in
               ("company", "name", "f_what", "f_pain", "f_hook", "f_timing", "f_caution",
                "f_contact", "title", "tree_node_id", "verify_status", "domain", "root_domain")}
    return {
        "parent": parent, "parent_draft_id": parent["id"], "candidate_id": parent.get("candidate_id"),
        "recipient_email": parent.get("recipient_email") or "", "company": profile["company"] or profile["name"],
        "parent_subject": parent.get("subject") or "", "parent_body": parent.get("body") or "",
        "parent_sku_price_tag": parent.get("sku_price_tag") or "",
        "default_subject": default_subject(parent.get("subject") or ""),
        "angle": angle, "angle_hint": ANGLES[angle], "candidate_profile": profile,
        "instruction": instruction or "", "today": (today or date.today()).isoformat(),
        "biz_days": ev["biz_days"], "had_ooo": ev["had_ooo"], "ooo_gate_date": ev["ooo_gate_date"],
    }


def generate_with_llm(ctx, instruction="", llm_call=None, max_retries=MAX_RETRIES):
    """调模型生成 + QA 打回重试（最多 max_retries 轮）；返回 {subject, body, qa_passed, qa_errors, attempts}。"""
    llm_call = llm_call or llm_client.chat_json
    attempts = 0
    prev = None
    last = None
    for attempts in range(1, max(0, int(max_retries)) + 2):
        system, user = build_prompts(ctx, instruction, prev)
        data = llm_call(system, user)
        if not isinstance(data, dict):
            raise llm_client.LLMError("模型返回不是 JSON 对象")
        subject = str(data.get("subject") or "").strip()
        body = str(data.get("body") or "").replace("\r\n", "\n").strip()
        errs = qa_check_touch2(subject, body, ctx.get("parent_body") or "")
        last = {"subject": subject, "body": body, "qa_passed": not errs,
                "qa_errors": errs, "attempts": attempts}
        if not errs:
            break
        prev = errs
    return last


# ────────────────────────── followup_drafts 读写 ──────────────────────────
def _qa_list(value):
    if not value:
        return []
    if isinstance(value, list):
        return value
    try:
        obj = json.loads(value)
    except Exception:
        return [str(value)]
    if isinstance(obj, list):
        return obj
    return [str(obj)]


def followup_dict(row):
    d = dict(row)
    d["qa_errors"] = _qa_list(d.get("qa_errors"))
    d["qa_passed"] = bool(d.get("qa_passed"))
    d["touch_no"] = int(d.get("touch_no") or 2)
    return d


def _qa_store(errs):
    return json.dumps(list(errs or []), ensure_ascii=False) if errs else ""


def get_followup(con, fid):
    rows = _dict_rows(
        con,
        "SELECT f.*, COALESCE(NULLIF(c.company,''), c.name, '') AS company, "
        "d.subject AS parent_subject, d.body AS parent_body, d.sent_at AS parent_sent_at "
        "FROM followup_drafts f LEFT JOIN candidates c ON c.id=f.candidate_id "
        "LEFT JOIN outreach_drafts d ON d.id=f.parent_draft_id WHERE f.id=?", (fid,))
    if not rows:
        raise Touch2Error("跟进草稿不存在：id=%s" % fid, 404, "followup_not_found")
    return followup_dict(rows[0])


def list_followups(con, status="all"):
    status = (status or "all").strip().lower()
    allowed = ("draft", "pushed", "sent", "skipped", "all")
    if status not in allowed:
        raise Touch2Error("status 只允许 %s" % " / ".join(allowed), 400, "bad_status")
    where, args = ("", ()) if status == "all" else ("WHERE f.status=?", (status,))
    rows = _dict_rows(
        con,
        "SELECT f.*, COALESCE(NULLIF(c.company,''), c.name, '') AS company, "
        "d.subject AS parent_subject, d.sent_at AS parent_sent_at, d.body AS parent_body, "
        "d.sent_message_id AS parent_sent_message_id "
        "FROM followup_drafts f LEFT JOIN candidates c ON c.id=f.candidate_id "
        "LEFT JOIN outreach_drafts d ON d.id=f.parent_draft_id %s ORDER BY f.id DESC" % where, args)
    counts = {r["status"]: r["n"] for r in _dict_rows(
        con, "SELECT status, COUNT(*) n FROM followup_drafts GROUP BY 1")}
    return {"total": len(rows), "counts": counts, "items": [followup_dict(r) for r in rows]}


def save_generation(con, ctx, outcome):
    """把生成结果落 followup_drafts（同 parent 已有 draft 则覆盖重写；非 draft 拒绝覆盖）。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    parent = ctx["parent"]
    existing = _dict_rows(con, "SELECT * FROM followup_drafts WHERE parent_draft_id=? AND touch_no=2",
                          (parent["id"],))
    qa_s = _qa_store(outcome.get("qa_errors"))
    if existing:
        row = existing[0]
        if (row.get("status") or "draft") != "draft":
            raise Touch2Error("已存在状态为 %s 的跟进记录，不能覆盖" % row.get("status"), 409,
                              "followup_status:%s" % row.get("status"))
        con.execute(
            "UPDATE followup_drafts SET angle=?, subject=?, body=?, qa_passed=?, qa_errors=?, "
            "in_reply_to_message_id=?, updated_at=? WHERE id=?",
            (ctx["angle"], outcome["subject"], outcome["body"], 1 if outcome.get("qa_passed") else 0,
             qa_s, (parent.get("sent_message_id") or "").strip(), now, row["id"]))
        fid = row["id"]
    else:
        cur = con.execute(
            "INSERT INTO followup_drafts (parent_draft_id, candidate_id, touch_no, recipient_email, "
            "in_reply_to_message_id, angle, subject, body, qa_passed, qa_errors, status, created_at, updated_at) "
            "VALUES (?,?,2,?,?,?,?,?,?,?,'draft',?,?)",
            (parent["id"], parent.get("candidate_id"), ctx.get("recipient_email") or "",
             (parent.get("sent_message_id") or "").strip(), ctx["angle"], outcome["subject"],
             outcome["body"], 1 if outcome.get("qa_passed") else 0, qa_s, now, now))
        fid = cur.lastrowid
    con.commit()
    return get_followup(con, fid)


def _load_followup_row(con, fid):
    rows = _dict_rows(con, "SELECT * FROM followup_drafts WHERE id=?", (fid,))
    if not rows:
        raise Touch2Error("跟进草稿不存在：id=%s" % fid, 404, "followup_not_found")
    return rows[0]


def update_followup_text(con, fid, subject=None, body=None):
    """人工改主题/正文 → 重跑 QA 并落 qa_passed/qa_errors（只允许改 draft）。"""
    row = _load_followup_row(con, fid)
    if (row.get("status") or "draft") != "draft":
        raise Touch2Error("状态为 %s 的跟进草稿不可修改" % row.get("status"), 409,
                          "followup_status:%s" % row.get("status"))
    new_subject = row.get("subject") or "" if subject is None else str(subject)
    new_body = row.get("body") or "" if body is None else str(body)
    if not new_subject.strip() or not new_body.strip():
        raise Touch2Error("subject / body 不能为空", 400, "empty_text")
    prows = _dict_rows(con, "SELECT body FROM outreach_drafts WHERE id=?", (row["parent_draft_id"],))
    parent_body = prows[0].get("body") if prows else ""
    errs = qa_check_touch2(new_subject, new_body, parent_body or "")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    con.execute(
        "UPDATE followup_drafts SET subject=?, body=?, qa_passed=?, qa_errors=?, updated_at=? WHERE id=?",
        (new_subject, new_body, 1 if not errs else 0, _qa_store(errs), now, fid))
    con.commit()
    return get_followup(con, fid)


def run_followup_qa(con, fid, subject=None, body=None):
    """实时 QA。无覆盖文本：按库内主题/正文重跑并落库；带覆盖文本（前端未保存编辑）：
    按覆盖文本计算并返回，但不写库（等 PUT 保存时统一落 qa_passed/qa_errors）。"""
    row = _load_followup_row(con, fid)
    prows = _dict_rows(con, "SELECT body FROM outreach_drafts WHERE id=?", (row["parent_draft_id"],))
    parent_body = prows[0].get("body") if prows else ""
    subj = (row.get("subject") or "") if subject is None else str(subject)
    bod = (row.get("body") or "") if body is None else str(body)
    overridden = (subj != (row.get("subject") or "") or bod != (row.get("body") or ""))
    errs = qa_check_touch2(subj, bod, parent_body or "")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not overridden:
        con.execute("UPDATE followup_drafts SET qa_passed=?, qa_errors=?, updated_at=? WHERE id=?",
                    (1 if not errs else 0, _qa_store(errs), now, fid))
        con.commit()
    return {"id": fid, "qa_passed": not errs, "qa_errors": errs, "persisted": not overridden,
            "updated_at": now, "schedule_note": ""}


def precheck_push(con, fid, today=None):
    """推箱前二次复查：重跑 _evaluate（lock1–4 + hard_reject bucket + 非自身 followup 状态锁
    + OOO 顺延 ooo_pending + 30 天超窗 out_of_window）+ 实时 QA。不写库。"""
    row = _load_followup_row(con, fid)
    if (row.get("status") or "draft") != "draft":
        raise Touch2Error("状态为 %s 的跟进草稿不可推送" % row.get("status"), 409,
                          "followup_status:%s" % row.get("status"))
    parent, cand = _load_parent(con, row["parent_draft_id"])
    ev = _evaluate(con, parent, cand, today or date.today(),
                   exclude_followup_id=fid, include_status_lock=True)
    blocked = list(ev["blocked"])
    if ev.get("ooo_pending") and "ooo_gate" not in blocked:
        blocked.append("ooo_gate")
    errs = qa_check_touch2(row.get("subject") or "", row.get("body") or "", parent.get("body") or "")
    return {"row": row, "parent": parent, "candidate": cand,
            "blocked_reasons": blocked, "qa_errors": errs}


def mark_pushed(con, fid, imap_pushed_on):
    """draft → pushed（原子：仅当仍为 draft 才更新）；返回更新后的行。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur = con.execute(
        "UPDATE followup_drafts SET status='pushed', imap_pushed_on=?, updated_at=?"
        " WHERE id=? AND COALESCE(status,'draft')='draft'", (imap_pushed_on, now, fid))
    if cur.rowcount == 0:
        con.rollback()
        raise Touch2Error("跟进草稿状态已变化（并发推送？）", 409, "status_changed")
    con.commit()
    return get_followup(con, fid)


def skip_followup(con, fid, reason=""):
    row = _load_followup_row(con, fid)
    if (row.get("status") or "draft") != "draft":
        raise Touch2Error("状态为 %s 的跟进草稿不可跳过" % row.get("status"), 409,
                          "followup_status:%s" % row.get("status"))
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    why = str(reason or "").strip()[:200]
    con.execute("UPDATE followup_drafts SET status='skipped', skip_reason=?, updated_at=? WHERE id=?",
                (why, now, fid))
    con.commit()
    return get_followup(con, fid)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Touch 2 资格自检（只读）")
    ap.add_argument("--eligible", action="store_true", help="打印待跟进 / upcoming / blocked 统计")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--today", default="", help="覆盖今天日期 YYYY-MM-DD（测试用）")
    a = ap.parse_args(argv)
    if not a.eligible:
        ap.error("请指定 --eligible（只读打印待跟进 / upcoming / blocked 统计）")
    import sqlite3
    con = sqlite3.connect(str(Path(a.db).resolve().as_uri()) + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        today = date.fromisoformat(a.today) if a.today else date.today()
        res = eligible_followups(con, today=today)
    finally:
        con.close()
    print(json.dumps({k: res[k] for k in ("today", "total_sent", "eligible_count", "upcoming", "blocked_summary")},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
