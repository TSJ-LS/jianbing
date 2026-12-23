"""工作台轻量 JSONL 审计（02-线索/_activity.jsonl）与合并时间线（M2）。

- log_activity(): 在 file_lock 保护下追加一行 UTF-8 JSON；字段值截断 ≤ 80 字符并做密钥脱敏；
  绝不记录邮件正文与 .env 密钥（调用方只传字段摘要）。
- build_timeline(): 合并 _activity.jsonl 与库内 candidates / outreach_drafts / feedback 事件，
  按时间倒序返回；纯日期事件补 T00:00:00 并标 precision="day"。
"""
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from workbench.db import feedback_attribution, file_lock

ROOT = Path(__file__).resolve().parent.parent
ACTIVITY_FILE = ROOT / "02-线索" / "_activity.jsonl"
MAX_FIELD_LEN = 80
GROUPS = ("candidate", "draft", "config", "feedback", "reply", "followup", "living_water")

_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{6,}|(?i:(?:api[_-]?key|token|secret|password|passwd|mail_pass)\s*[=:]\s*\S+))")


def _clean(value, limit=MAX_FIELD_LEN):
    s = "" if value is None else str(value)
    s = re.sub(r"\s+", " ", s).strip()
    s = _SECRET_RE.sub("***", s)
    if limit and len(s) > limit:
        s = s[:limit - 1] + "…"
    return s


def event_type_of(entity, action):
    entity = (entity or "").strip()
    action = (action or "event").strip()
    if entity and action.startswith(entity + "_"):
        return action
    return "%s_%s" % (entity, action) if entity else action


def group_of(event_type):
    t = event_type or ""
    if t.startswith("candidate"):
        return "candidate"
    if t.startswith("draft") or t.startswith("sync"):
        return "draft"
    if t.startswith("mode") or t.startswith("queue") or t.startswith("config"):
        return "config"
    if t.startswith("feedback"):
        return "feedback"
    if t.startswith("reply"):
        return "reply"
    if t.startswith("followup"):
        return "followup"
    if t.startswith("living_water") or t.startswith("lw_"):
        return "living_water"
    return "other"


def log_activity(entity, entity_id, action, company="", field="", old_val="", new_val="",
                 actor="operator", path=None):
    """在 file_lock 下追加一行审计；返回写入的记录 dict。"""
    path = Path(path) if path else ACTIVITY_FILE
    etype = event_type_of(entity, action)
    rec = {
        "time": datetime.now().isoformat(timespec="seconds"),
        "precision": "second",
        "type": etype,
        "group": group_of(etype),
        "entity": entity,
        "entity_id": entity_id,
        "action": action,
        "company": _clean(company),
        "field": _clean(field, 60),
        "old_val": _clean(old_val),
        "new_val": _clean(new_val),
        "actor": actor,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(str(path) + ".lock"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def read_activity(path=None, since=None):
    """逐行流式读取审计 JSONL（不整文件读入）；给了 since 时边读边按日期过滤。"""
    p = Path(path) if path else ACTIVITY_FILE
    out = []
    if not p.is_file():
        return out
    since_day = str(since)[:10] if since else ""
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            if since_day and str(rec.get("time") or "")[:10] < since_day:
                continue
            out.append(rec)
    return out


def _rows_as_dicts(cur):
    keys = [d[0] for d in cur.description]
    return [dict(zip(keys, r)) for r in cur.fetchall()]


def _iso_time(value):
    """返回 (iso_time, precision)。纯日期补 T00:00:00 并标 day；带时分秒的标 second。"""
    s = str(value or "").strip()
    if not s:
        return "", "day"
    if "T" in s or " " in s:
        return s.replace(" ", "T"), "second"
    return s + "T00:00:00", "day"


def _on_or_after(value, since):
    if not value:
        return False
    return (not since) or str(value)[:10] >= since


def _mk_event(value, etype, entity_id, company, detail, actor="pipeline"):
    iso, precision = _iso_time(value)
    return {"time": iso, "precision": precision, "type": etype, "group": group_of(etype),
            "company": _clean(company), "entity_id": entity_id,
            "detail": _clean(detail, 160), "actor": actor}


def _db_events(con, since=None):
    events = []
    # candidates：新增 / 验活 / 出卡 / 已发
    try:
        cands = _rows_as_dicts(con.execute(
            "SELECT id, COALESCE(NULLIF(company,''), name, '') AS company, source, "
            "found_on, verified_on, verify_status, delivered_on, sent_on FROM candidates "
            "WHERE COALESCE(found_on,'')<>'' OR COALESCE(verified_on,'')<>'' "
            "OR COALESCE(delivered_on,'')<>'' OR COALESCE(sent_on,'')<>''"))
    except sqlite3.Error:
        cands = []
    for c in cands:
        cid = c["id"]
        company = c.get("company") or ""
        if _on_or_after(c.get("found_on"), since):
            events.append(_mk_event(c["found_on"], "candidate_added", cid, company,
                                    "新增线索（%s）" % (c.get("source") or "unknown")))
        if _on_or_after(c.get("verified_on"), since):
            events.append(_mk_event(c["verified_on"], "candidate_verified", cid, company,
                                    "验活：%s" % (c.get("verify_status") or "已完成")))
        if _on_or_after(c.get("delivered_on"), since):
            events.append(_mk_event(c["delivered_on"], "candidate_delivered", cid, company, "已出卡"))
        if _on_or_after(c.get("sent_on"), since):
            events.append(_mk_event(c["sent_on"], "candidate_sent", cid, company, "已发信"))

    # outreach_drafts：生成 / 推草稿箱
    try:
        drafts = _rows_as_dicts(con.execute(
            "SELECT d.id, d.candidate_id, d.created_at, d.imap_pushed_on, d.subject, "
            "COALESCE(NULLIF(c.company,''), c.name, '') AS company FROM outreach_drafts d "
            "LEFT JOIN candidates c ON c.id = d.candidate_id"))
    except sqlite3.Error:
        drafts = []
    for d in drafts:
        company = d.get("company") or ""
        subject = _clean(d.get("subject") or "", 80)
        if _on_or_after(d.get("created_at"), since):
            events.append(_mk_event(d["created_at"], "draft_generated", d["id"], company,
                                    "生成草稿：%s" % subject))
        if _on_or_after(d.get("imap_pushed_on"), since):
            events.append(_mk_event(d["imap_pushed_on"], "draft_pushed", d["id"], company,
                                    "推入草稿箱：%s" % subject))

    # feedback：回填（旧行按 email/company fallback 归因，不丢历史）
    try:
        fb_rows = feedback_attribution(con)
    except sqlite3.Error:
        fb_rows = []
    for f in fb_rows:
        if not _on_or_after(f.get("logged_at"), since):
            continue
        company = f.get("company_resolved") or f.get("company") or ""
        detail = f.get("result") or ""
        if f.get("note"):
            detail += "：" + str(f["note"])
        events.append(_mk_event(f["logged_at"], "feedback_added", f.get("id"), company,
                                detail, actor="operator"))
    return events


def _record_event(rec):
    etype = rec.get("type") or event_type_of(rec.get("entity", ""), rec.get("action", ""))
    field = rec.get("field") or ""
    old = rec.get("old_val") or ""
    new = rec.get("new_val") or ""
    detail = ("%s: %s → %s" % (field, old or "∅", new or "∅")) if field else (new or old or etype)
    return {"time": rec.get("time") or "", "precision": rec.get("precision") or "second",
            "type": etype, "group": rec.get("group") or group_of(etype),
            "company": rec.get("company") or "", "entity_id": rec.get("entity_id"),
            "detail": _clean(detail, 160), "actor": rec.get("actor") or "operator"}


def build_timeline(con, since=None, limit=100, type_filter=None, activity_path=None):
    events = [_record_event(r) for r in read_activity(activity_path, since=since)] + _db_events(con, since)
    if since:
        events = [e for e in events if (e.get("time") or "")[:10] >= since]
    if type_filter and type_filter != "all":
        tf = str(type_filter).strip()
        if tf in GROUPS:
            events = [e for e in events if e.get("group") == tf]
        else:
            events = [e for e in events if e.get("type") == tf]
    events.sort(key=lambda e: (e.get("time") or "", e.get("type") or "", str(e.get("entity_id") or "")),
                reverse=True)
    return events[:limit] if limit else events
