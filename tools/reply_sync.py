"""IMAP 只读回信 / 退信同步（reply_sync）。

铁律：所有收件箱 / 垃圾箱 / 已发箱扫描一律 M.select(..., readonly=True) + BODY.PEEK，
绝不改变邮箱未读态；绝不自动修改 candidates.status / verify_status；
所有回信 / 退信只写入 reply_events（confirmed=0），须经操作员在工作台确认后才入账 feedback 或标退信失效。

分类顺序（先排干扰，再认回复）：
  1) bounced：发件人 mailer-daemon/postmaster 或 Content-Type 含 multipart/report / delivery-status
     → BODY.PEEK[] 解析 message/delivery-status 的 Final-Recipient / Original-Recipient（正文邮箱正则兜底）反查候选/草稿
  2) ooo：Auto-Submitted: auto-replied / X-Autoreply / X-Autoresponder / Precedence: bulk|auto_reply / 主题命中 OOO 关键词
  3) replied / referral：
     ① In-Reply-To / References 命中 outreach_drafts.sent_message_id（发件人 != 原收件人 → referral）
     ② 发件人邮箱精确命中已发候选（outreach_drafts.recipient_email）
     ③ 发件人主域命中已发客户 root_domain 且去 Re:/AW:/SV:/Fwd:/回复: 后主题吻合 → referral
  未命中候选的无关邮件直接跳过不存库；只对命中候选的邮件才 BODY.PEEK 拉正文前 200 字做 snippet。

用法：
    python tools/reply_sync.py --days 30
    python tools/reply_sync.py --days 30 --json
"""
import argparse
import base64
import email as _email
import json
import re
import sqlite3
import sys
from datetime import date, datetime
from email.header import decode_header, make_header
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
# ROOT 必须排在 TOOLS 前：tools/workbench.py 与 workbench/ 包同名
for _p in (str(ROOT), str(TOOLS)):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT))

import outreach_push  # noqa: E402

DB = ROOT / "02-线索" / "leads.db"
SNIPPET_LEN = 200
HEADER_FIELDS = ("FROM TO SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES "
                 "AUTO-SUBMITTED X-AUTOREPLY X-AUTORESPONDER PRECEDENCE CONTENT-TYPE")

_OOO_SUBJECT_RE = re.compile(
    r"(out\s+of\s+(the\s+)?office|auto(matic)?[\s\-]*reply|自动回复|自動回覆|abwesenheitsnotiz|"
    r"automatische\s+antwort|r[ée]ponse\s+automatique|respuesta\s+autom[áa]tica|fuori\s+ufficio)", re.I)
_REPLY_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|aw|sv|vs|fwd?|tr|wg)\s*(?:\[\d+\])?\s*[:：]|回复|答复|转发|回复全部|自動回覆)\s*", re.I)
_BOUNCE_SENDER_RE = re.compile(r"(mailer[-_]?daemon|postmaster|mail[-_]?daemon)", re.I)
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{6,}|(?i:(?:api[_-]?key|token|secret|password|passwd)\s*[=:]\s*\S+))")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_MOVED_RE = re.compile(
    r"(?:\bnew\s+(?:email|e-mail|contact\s+info(?:rmation)?|address)\b|"
    r"\bno\s+longer\s+monitored\b|\bmailbox\s+is\s+closed\b|"
    r"\bhas\s+moved\s+to\b|\bplease\s+contact\b[\s\S]{0,160}?\binstead\b)", re.I)
_AUTO_ACK_RE = re.compile(
    r"(?:\bticket\b[\s\S]{0,100}?\breceived\b|"
    r"\bticket\s*(?:number|id|no\.?|#)\s*(?:is\s*)?#?\d+|"
    r"\bcase\s*(?:number|id|no\.?|#)\s*(?:is\s*)?#?\d+|"
    r"\bwe\s+(?:have\s+received|have|got)\s+your\s+(?:message|email|inquiry|enquiry)\b|"
    r"\banswer\s+messages\s+in\s+the\s+order\s+they\s+arrive\b|"
    r"\breply\s+to\s+this\s+email\s+rather\s+than\s+starting\s+a\s+new\s+one\b|"
    r"\brequest\s+has\s+been\s+received\b|"
    r"\bhubspot[-_ ]?inbox\b|\bzendesk\b|\bfreshdesk\b|\bintercom\b)", re.I)
_NOISE_TARGET_DOMAINS = {
    "robotreal.cn", "linkedin.com", "facebook.com", "twitter.com", "x.com",
    "instagram.com", "youtube.com", "github.com", "tiktok.com", "pinterest.com",
    "medium.com", "google.com", "goo.gl", "bit.ly", "w3.org", "schema.org",
}
_TARGET_TLDS = {
    "com", "net", "org", "io", "co", "ai", "cn", "cz", "de", "uk", "fr", "it", "es",
    "nl", "pl", "eu", "shop", "store", "biz", "info", "tech", "me", "us", "ca", "au",
    "jp", "kr", "in", "br", "mx", "se", "ch", "at", "be", "dk", "no", "fi", "pt",
    "gr", "ru", "ua", "tr", "za", "xyz", "top", "online", "site", "app", "dev",
    "cloud", "group", "global", "tv", "cc",
}
_DOMAIN_RE = re.compile(
    r"(?<![@\w.\-])(?:https?://)?(?:www\.)?"
    r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)", re.I)


def _hdr(msg, name):
    v = msg.get(name)
    if v is None:
        return ""
    try:
        return str(make_header(decode_header(v))).strip()
    except Exception:
        return str(v).strip()


def _norm(s):
    return re.sub(r"\s+", " ", s or "").strip().lower()


def _norm_mid(v):
    return (v or "").strip().strip("<>").strip().lower()


def _decode_mutf7(name):
    """IMAP modified-UTF7（&xxx-）→ 可读 Unicode，用于识别「垃圾邮件」等文件夹名。"""
    def repl(m):
        chunk = m.group(1)
        if not chunk:
            return "&"
        try:
            b = base64.b64decode(chunk.replace(",", "/") + "=" * (-len(chunk) % 4))
            return b.decode("utf-16-be")
        except Exception:
            return m.group(0)
    return re.sub(r"&([A-Za-z0-9+,]*)-", repl, name or "")


def _parse_mail_date_local(value):
    """邮件 Date 头 → (本地日期 YYYY-MM-DD, 本地时间 YYYY-MM-DD HH:MM:SS)；失败 (None, None)。"""
    try:
        dt = parsedate_to_datetime(str(value or "").strip())
    except Exception:
        return None, None
    if dt is None:
        return None, None
    try:
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None, None


def _strip_subject_prefix(s):
    out = str(s or "").strip()
    for _ in range(6):
        new = _REPLY_PREFIX_RE.sub("", out, count=1).strip()
        if new == out:
            break
        out = new
    return out


def _dict_rows(con, sql, args=()):
    cur = con.execute(sql, args)
    keys = [d[0] for d in cur.description]
    return [dict(zip(keys, r)) for r in cur.fetchall()]


def _list_folders(M):
    typ, data = M.list()
    out = []
    for raw in data or []:
        if raw is None:
            continue
        line = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
        m = re.match(r'\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.*)$', line)
        if not m:
            continue
        flags = m.group("flags").lower()
        name = m.group("name").strip()
        if name.startswith('"') and name.endswith('"') and len(name) >= 2:
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        out.append({"name": name, "flags": flags, "decoded": _decode_mutf7(name)})
    return out


def discover_folders(M):
    r"""动态发现只读扫描目标：INBOX + 垃圾箱（\Junk / Junk / Spam / 垃圾邮件）+ \Archive（如存在）。"""
    folders = _list_folders(M)
    picked, seen = [], set()

    def add(name, kind):
        if not name:
            return
        if name.lower() in seen:
            return
        seen.add(name.lower())
        picked.append({"name": name, "kind": kind})

    inbox = next((f["name"] for f in folders if f["name"].upper() == "INBOX"), "INBOX")
    add(inbox, "inbox")
    for f in folders:
        nm = f["decoded"].lower()
        if "\\junk" in f["flags"] or any(k in nm for k in ("junk", "spam", "垃圾邮件", "垃圾箱", "垃圾郵件")):
            add(f["name"], "junk")
    for f in folders:
        if "\\archive" in f["flags"]:
            add(f["name"], "archive")
    return picked


def _uidvalidity(M):
    try:
        typ, d = M.response("UIDVALIDITY")
        if d and d[0] is not None:
            v = d[0]
            return v.decode("ascii", "ignore") if isinstance(v, bytes) else str(v)
    except Exception:
        pass
    return ""


def _uid_ints(data_blob):
    """IMAP UID SEARCH 返回的 b"10 11 12" → {10, 11, 12}。"""
    out = set()
    for x in (data_blob or b"").split():
        try:
            out.add(int(x))
        except (TypeError, ValueError):
            pass
    return out


def _fetch_raw(M, uid, what):
    typ, data = M.uid("fetch", str(uid), what)
    if typ != "OK" or not data:
        return None
    for part in data:
        if isinstance(part, tuple) and len(part) > 1:
            return part[1]
    return None


def _fetch_headers(M, uid):
    return _fetch_raw(M, uid, "(BODY.PEEK[HEADER.FIELDS (%s)])" % HEADER_FIELDS)


def _fetch_full(M, uid):
    return _fetch_raw(M, uid, "(BODY.PEEK[])")


def _body_text(raw):
    """从原始邮件取纯文本正文（优先 text/plain，其次去标签的 text/html）。"""
    if not raw:
        return ""
    try:
        msg = _email.message_from_bytes(raw)
    except Exception:
        return ""
    plain, html = [], []
    for part in msg.walk():
        if part.get_content_maintype() != "text":
            continue
        if (part.get_content_disposition() or "") == "attachment":
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        if part.get_content_subtype() == "html":
            html.append(text)
        else:
            plain.append(text)
    text = "\n".join(plain).strip()
    if not text and html:
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", "\n".join(html))
        text = re.sub(r"(?s)<[^>]+>", " ", text)
    return text


def _snippet(text, limit=SNIPPET_LEN):
    """前 200 字纯文本摘要：折叠空白、跳过引用行（> 开头）、脱敏后截断。"""
    parts, total = [], 0
    for ln in (text or "").replace("\r", "").splitlines():
        s = ln.strip()
        if not s or s.startswith(">"):
            continue
        parts.append(s)
        total += len(s) + 1
        if total > limit * 2:
            break
    s = re.sub(r"\s+", " ", " ".join(parts)).strip()
    s = _SECRET_RE.sub("***", s)
    if len(s) > limit:
        s = s[:limit - 1] + "…"
    return s


def _dsn_recipients(raw):
    """解析退信（DSN）：message/delivery-status 的 Final-Recipient / Original-Recipient；正文邮箱正则兜底。"""
    found = []
    seen = set()

    def add(addr, method):
        a = (addr or "").strip().strip("<>").lower()
        if not a or "@" not in a or a in seen:
            return
        if _BOUNCE_SENDER_RE.search(a.split("@")[0]):
            return
        seen.add(a)
        found.append((a, method))

    if raw:
        try:
            msg = _email.message_from_bytes(raw)
            for part in msg.walk():
                if part.get_content_type() != "message/delivery-status":
                    continue
                payload = part.get_payload()
                blocks = payload if isinstance(payload, list) else [payload]
                for blk in blocks:
                    if isinstance(blk, _email.message.Message):
                        for key, meth in (("Final-Recipient", "dsn_final_recipient"),
                                          ("Original-Recipient", "dsn_original_recipient")):
                            v = blk.get(key)
                            if v:
                                m = _EMAIL_RE.search(str(v))
                                if m:
                                    add(m.group(0), meth)
                    else:
                        txt = str(blk or "")
                        for key, meth in (("Final-Recipient", "dsn_final_recipient"),
                                          ("Original-Recipient", "dsn_original_recipient")):
                            for m in re.finditer(key + r"\s*:[^\r\n]*?(" + _EMAIL_RE.pattern + ")", txt, re.I):
                                add(m.group(1), meth)
        except Exception:
            pass
    if not found:
        for m in _EMAIL_RE.finditer(_body_text(raw)):
            add(m.group(0), "dsn_body_email")
    return found


def _match_by_addr(con, addr):
    """按邮箱反查候选/草稿（退信收件人）：先草稿收件人，再候选人 verified_email。"""
    rows = _dict_rows(
        con,
        "SELECT d.id, d.candidate_id FROM outreach_drafts d WHERE LOWER(d.recipient_email)=LOWER(?) "
        "ORDER BY (COALESCE(d.sent_message_id,'')<>'') DESC, COALESCE(d.card_date,'') DESC, d.id DESC LIMIT 1",
        (addr,))
    if rows:
        return rows[0]["candidate_id"], rows[0]["id"], "draft_recipient"
    rows = _dict_rows(con, "SELECT id FROM candidates WHERE LOWER(COALESCE(verified_email,''))=LOWER(?) LIMIT 1",
                      (addr,))
    if rows:
        cid = rows[0]["id"]
        d = _dict_rows(con, "SELECT id FROM outreach_drafts WHERE candidate_id=? "
                            "ORDER BY COALESCE(card_date,'') DESC, id DESC LIMIT 1", (cid,))
        return cid, (d[0]["id"] if d else None), "candidate_email"
    return None, None, ""


def _find_sent_draft_by_mids(con, mids):
    """In-Reply-To / References 命中已发 Message-ID：先 outreach_drafts（首封），再 followup_drafts（Touch 2）。

    Touch 2 命中时返回的 draft 行 id 回填为 parent_draft_id（原首封草稿），并带 _touch2_id 标记。
    """
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for mid in mids:
        key = _norm_mid(mid)
        if not key:
            continue
        rows = _dict_rows(
            con,
            "SELECT id, candidate_id, recipient_email, subject FROM outreach_drafts "
            "WHERE COALESCE(sent_message_id,'')<>'' AND "
            "REPLACE(REPLACE(LOWER(COALESCE(sent_message_id,'')),'<',''),'>','')=? LIMIT 1", (key,))
        if rows:
            return rows[0], mid
        if "followup_drafts" in tables:
            frows = _dict_rows(
                con,
                "SELECT id, parent_draft_id, candidate_id, recipient_email, subject FROM followup_drafts "
                "WHERE COALESCE(sent_message_id,'')<>'' AND "
                "REPLACE(REPLACE(LOWER(COALESCE(sent_message_id,'')),'<',''),'>','')=? LIMIT 1", (key,))
            if frows:
                f = frows[0]
                return {"id": f["parent_draft_id"], "candidate_id": f["candidate_id"],
                        "recipient_email": f["recipient_email"], "subject": f["subject"],
                        "_touch2_id": f["id"]}, mid
    return None, None


def _find_sent_draft_by_from(con, from_email):
    rows = _dict_rows(
        con,
        "SELECT id, candidate_id, recipient_email, subject FROM outreach_drafts "
        "WHERE LOWER(recipient_email)=LOWER(?) AND COALESCE(sent_message_id,'')<>'' "
        "ORDER BY COALESCE(card_date,'') DESC, id DESC LIMIT 1", (from_email,))
    return rows[0] if rows else None


def _find_sent_draft_by_domain_subject(con, from_email, subject):
    """兜底：发件人主域命中已发客户 root_domain/domain，且剥掉 Re:/AW:/SV:/Fwd:/回复: 后主题吻合 → 转介。"""
    if "@" not in (from_email or ""):
        return None
    dom = from_email.split("@")[-1].strip().lower()
    dom = dom[4:] if dom.startswith("www.") else dom
    if not dom:
        return None
    key = _norm(_strip_subject_prefix(subject))
    if not key:
        return None
    rows = _dict_rows(
        con,
        "SELECT d.id, d.candidate_id, d.subject, d.recipient_email, "
        "COALESCE(NULLIF(d.root_domain,''), NULLIF(c.root_domain,''), c.domain, '') AS dom "
        "FROM outreach_drafts d LEFT JOIN candidates c ON c.id=d.candidate_id "
        "WHERE COALESCE(d.sent_message_id,'')<>''")
    for r in rows:
        rd = (r.get("dom") or "").strip().lower()
        rd = rd[4:] if rd.startswith("www.") else rd
        if rd and rd == dom and _norm(r.get("subject")) == key:
            return r
    return None


def _root_like_domain(value):
    d = str(value or "").strip().lower().strip(".,;:()[]<>\"'")
    if "@" in d:
        d = d.rsplit("@", 1)[-1]
    for sep in ("://", "/", "?"):
        if sep in d:
            d = d.split(sep)[-1] if sep == "://" else d.split(sep)[0]
    if d.startswith("www.") and d.count(".") >= 2:
        d = d[4:]
    return d.rstrip(".")


def _valid_target_domain(d):
    if not d or len(d) > 253 or "." not in d:
        return False
    labels = d.split(".")
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", lb) for lb in labels):
        return False
    tld = labels[-1]
    return tld in _TARGET_TLDS or (len(tld) == 2 and tld.isalpha())


def _target_domain_excluded(d, orig_dom):
    d = _root_like_domain(d)
    if not d:
        return True
    for n in _NOISE_TARGET_DOMAINS:
        if d == n or d.endswith("." + n):
            return True
    o = _root_like_domain(orig_dom)
    if o and (d == o or d.endswith("." + o) or o.endswith("." + d)):
        return True
    return False


def _extract_migration_target(text, from_email):
    """从全文提取新的非本域邮箱/主域（排除 robotreal.cn、原发件域、社媒噪音域）。"""
    orig_dom = (from_email or "").split("@")[-1] if "@" in (from_email or "") else ""
    body = str(text or "")
    for m in _EMAIL_RE.finditer(body):
        em = m.group(0).strip().strip(".,;:()[]<>\"'").lower()
        if "@" not in em:
            continue
        local, dom = em.rsplit("@", 1)
        if local in ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster"):
            continue
        if not _valid_target_domain(_root_like_domain(dom)):
            continue
        if _target_domain_excluded(dom, orig_dom):
            continue
        return em
    for m in _DOMAIN_RE.finditer(body):
        dom = _root_like_domain(m.group(1))
        if not _valid_target_domain(dom):
            continue
        if _target_domain_excluded(dom, orig_dom):
            continue
        return dom
    return ""


def _classify(con, msg, full_raw, from_email, subject):
    """返回 (event_type, candidate_id, draft_id, match_method) 或 None（无关邮件，跳过）。"""
    ctype = (msg.get_content_type() or "").lower()
    auto_sub = _hdr(msg, "Auto-Submitted").lower()
    precedence = _hdr(msg, "Precedence").lower()
    looks_bounce = (bool(_BOUNCE_SENDER_RE.search(from_email or "")) or ctype == "multipart/report"
                    or "delivery-status" in ctype)
    if looks_bounce:
        for addr, meth in _dsn_recipients(full_raw):
            cid, did, ameth = _match_by_addr(con, addr)
            if cid is not None:
                return "bounced", cid, did, "%s+%s" % (meth, ameth) if ameth else meth
        return None

    # 匹配链（OOO 与真实回信共用）：① In-Reply-To → ② 发件人邮箱 → ③ 同主域+主题
    in_reply_raw = _hdr(msg, "In-Reply-To")
    refs_raw = _hdr(msg, "References")
    mids = re.findall(r"<[^<>\s]+>", (in_reply_raw or "") + " " + (refs_raw or ""))
    if not mids:
        mids = [t for t in ((in_reply_raw or "") + " " + (refs_raw or "")).split() if "@" in t]

    matched = None  # (candidate_id, draft_id, method, is_other_sender)
    d, mid_hit = _find_sent_draft_by_mids(con, mids)
    if d:
        same_sender = (d.get("recipient_email") or "").strip().lower() == (from_email or "").strip().lower()
        if d.get("_touch2_id"):
            method = "in_reply_to_touch2" if same_sender else "in_reply_to_touch2_other_sender"
        else:
            method = "in_reply_to" if same_sender else "in_reply_to_other_sender"
        matched = (d["candidate_id"], d["id"], method, not same_sender)
    if matched is None:
        d = _find_sent_draft_by_from(con, from_email)
        if d:
            matched = (d["candidate_id"], d["id"], "from_email", False)
    if matched is None:
        d = _find_sent_draft_by_domain_subject(con, from_email, subject)
        if d:
            matched = (d["candidate_id"], d["id"], "domain_subject", True)
    if matched is None:
        return None
    cid, did, method, is_referral = matched

    body_text = _body_text(full_raw) if full_raw else ""
    full_text = (subject or "") + "\n" + body_text
    if _MOVED_RE.search(full_text):
        return "mailbox_moved", cid, did, method
    if _AUTO_ACK_RE.search(full_text):
        return "auto_ack", cid, did, method

    is_ooo = bool((auto_sub and auto_sub != "no") or msg.get("X-Autoreply") or msg.get("X-Autoresponder")
                  or precedence in ("bulk", "auto_reply") or _OOO_SUBJECT_RE.search(subject or ""))
    if is_ooo:
        return "ooo", cid, did, method
    return ("referral" if is_referral else "replied"), cid, did, method


def _company_of(con, cid):
    rows = _dict_rows(con, "SELECT COALESCE(NULLIF(company,''), name, '') AS company FROM candidates WHERE id=?",
                      (cid,))
    return rows[0]["company"] if rows else ""


def _process_message(con, folder, uidvalidity, uid, M):
    """处理单条邮件；命中候选 → INSERT OR IGNORE reply_events；返回 (inserted_id or None, info or None)。"""
    raw_hdr = _fetch_headers(M, uid)
    if not raw_hdr:
        return None, None
    try:
        msg = _email.message_from_bytes(raw_hdr)
    except Exception:
        return None, None
    from_addrs = [a for _, a in getaddresses([_hdr(msg, "From")]) if a]
    from_email = (from_addrs[0] if from_addrs else "").strip().lower()
    subject = _hdr(msg, "Subject")
    mid = _hdr(msg, "Message-ID")
    in_reply_raw = _hdr(msg, "In-Reply-To")
    ctype = (msg.get_content_type() or "").lower()
    needs_full = (bool(_BOUNCE_SENDER_RE.search(from_email or "")) or ctype == "multipart/report"
                  or "delivery-status" in ctype)
    full_raw = _fetch_full(M, uid) if needs_full else None
    cls = _classify(con, msg, full_raw, from_email, subject)
    if cls is None:
        return None, None
    event_type, cid, did, method = cls
    if full_raw is None:
        full_raw = _fetch_full(M, uid)          # 只对命中候选的邮件拉正文（BODY.PEEK[]）
    body_text = _body_text(full_raw)
    if event_type != "bounced":
        # 首次 _classify 时未取正文；拿到正文后再分类一次，让 mailbox_moved / auto_ack 覆盖 ooo/replied/referral
        cls2 = _classify(con, msg, full_raw, from_email, subject)
        if cls2 is not None:
            event_type, cid, did, method = cls2
    snippet = _snippet(body_text)
    if event_type == "mailbox_moved":
        target = _extract_migration_target((subject or "") + "\n" + body_text, from_email)
        if target:
            prefix = "[迁移目标: %s] " % target
            room = max(20, SNIPPET_LEN - len(prefix))
            snippet = (prefix + _snippet(body_text, limit=room))[:SNIPPET_LEN]
    _, received_dt = _parse_mail_date_local(_hdr(msg, "Date"))
    received_at = received_dt or date.today().isoformat()

    # 幂等：同 message_id 已在库（如 UIDVALIDITY 变更重扫）→ 不重复入库
    if (mid or "").strip():
        dup = _dict_rows(con, "SELECT id FROM reply_events WHERE COALESCE(message_id,'')<>'' "
                              "AND LOWER(message_id)=LOWER(?) LIMIT 1", (mid.strip(),))
        if dup:
            return None, {"deduped": True, "event_type": event_type}

    cur = con.execute(
        "INSERT OR IGNORE INTO reply_events (folder, uidvalidity, uid, event_type, message_id, in_reply_to, "
        "from_email, subject, snippet, received_at, candidate_id, draft_id, match_method, confirmed, ignored, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,0,?)",
        (folder, uidvalidity or "", str(uid), event_type, (mid or "").strip(), (in_reply_raw or "").strip(),
         from_email, (subject or "")[:300], snippet, received_at, cid, did, method,
         datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    if cur.rowcount == 0:
        return None, {"deduped": True, "event_type": event_type}
    new_id = cur.lastrowid
    con.commit()
    company = _company_of(con, cid)
    info = {"id": new_id, "event_type": event_type, "candidate_id": cid, "draft_id": did,
            "from_email": from_email, "subject": (subject or "")[:120], "match_method": method,
            "snippet": snippet[:80], "company": company, "received_at": received_at,
            "folder": folder}
    try:
        from workbench.activity import log_activity
        log_activity("reply", new_id, event_type, company=company, field="reply",
                     old_val="", new_val="%s | %s | %s" % (event_type, from_email, (subject or "")[:50]),
                     path=_ACTIVITY_PATH or None)
    except Exception:
        pass
    return new_id, info


_ACTIVITY_PATH = None


def sync_replies(con, env, days=30, activity_path=None, db_path=None):
    """只读扫描 INBOX / 垃圾箱（/Archive），增量（uidvalidity + last_uid）写入 reply_events。

    返回摘要：{"ok", "scanned", "new", "deduped", "by_type", "folders": {...}, "new_items": [...], "error"?}
    """
    global _ACTIVITY_PATH
    _ACTIVITY_PATH = activity_path
    summary = {"ok": True, "scanned": 0, "new": 0, "deduped": 0, "by_type": {}, "folders": {},
               "new_items": [], "days": days}
    try:
        from workbench.db import migrate_reply_sync
        migrate_reply_sync(con, db_path=(db_path or DB))
    except Exception as e:  # noqa: BLE001
        summary["migration_error"] = str(e)
    M = None
    try:
        M = outreach_push.imap_connect(env)
        folders = discover_folders(M)
        since = outreach_push.imap_since_date(days)
        for f in folders:
            name, kind = f["name"], f["kind"]
            typ, _ = M.select('"' + name + '"', readonly=True)
            if typ != "OK":
                summary["folders"][name] = {"kind": kind, "error": "select failed：%s" % typ}
                continue
            uidv = _uidvalidity(M)
            cur_rows = _dict_rows(con, "SELECT uidvalidity, last_uid FROM imap_cursors WHERE folder=?", (name,))
            prev = cur_rows[0] if cur_rows else None
            prev_uid = int(prev["last_uid"] or 0) if prev else 0
            if prev and str(prev.get("uidvalidity") or "") == uidv and prev_uid > 0:
                mode = "incremental"
                typ, data = M.uid("search", None, "UID", "%d:*" % (prev_uid + 1))
                uids = sorted(u for u in _uid_ints(data[0] if typ == "OK" and data and data[0] else b"")
                              if u > prev_uid)
            else:
                mode = "init_since"
                typ, data = M.uid("search", None, "SINCE", since)
                uids = sorted(_uid_ints(data[0] if typ == "OK" and data and data[0] else b""))
            fstat = {"kind": kind, "uidvalidity": uidv, "mode": mode, "fetched": 0, "new": 0}
            last_uid = prev_uid
            for uid in uids:
                fstat["fetched"] += 1
                summary["scanned"] += 1
                new_id, info = _process_message(con, name, uidv, uid, M)
                if info and info.get("deduped"):
                    summary["deduped"] += 1
                elif new_id is not None:
                    fstat["new"] += 1
                    summary["new"] += 1
                    et = info["event_type"]
                    summary["by_type"][et] = summary["by_type"].get(et, 0) + 1
                    if len(summary["new_items"]) < 50:
                        summary["new_items"].append(info)
                if uid > last_uid:
                    last_uid = uid
            con.execute(
                "INSERT INTO imap_cursors (folder, uidvalidity, last_uid, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(folder) DO UPDATE SET uidvalidity=excluded.uidvalidity, "
                "last_uid=excluded.last_uid, updated_at=excluded.updated_at",
                (name, uidv, last_uid, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            con.commit()
            summary["folders"][name] = fstat
    except Exception as e:  # noqa: BLE001
        summary["ok"] = False
        summary["error"] = "%s: %s" % (type(e).__name__, e)
    finally:
        if M is not None:
            try:
                M.logout()
            except Exception:
                pass
        _ACTIVITY_PATH = None
    return summary


def _fmt_summary(s):
    lines = ["=== reply_sync（只读）==="]
    if not s.get("ok"):
        lines.append("❌ 失败：%s" % s.get("error"))
    for name, f in s.get("folders", {}).items():
        lines.append("  [%s] %s uidvalidity=%s mode=%s 拉取 %s 封 · 新增 %s 条" % (
            f.get("kind"), name, f.get("uidvalidity"), f.get("mode"), f.get("fetched"), f.get("new")))
    lines.append("新增 %d 条 · 去重跳过 %d · 分类=%s" % (
        s.get("new", 0), s.get("deduped", 0),
        ", ".join("%s=%d" % (k, v) for k, v in (s.get("by_type") or {}).items()) or "无"))
    for it in s.get("new_items", [])[:20]:
        lines.append("  #%s %-9s %-28s cid=%s %s | %s" % (
            it.get("id"), it.get("event_type"), it.get("from_email"), it.get("candidate_id"),
            it.get("match_method"), (it.get("subject") or "")[:50]))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="IMAP 只读回信 / 退信同步（readonly + BODY.PEEK，不改邮箱状态）")
    ap.add_argument("--days", type=int, default=30, help="首次/Uidvalidity 变更时回看天数（默认 30）")
    ap.add_argument("--db", default=str(DB), help="数据库路径（默认生产 leads.db）")
    ap.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    a = ap.parse_args(argv)
    env = outreach_push.load_env()
    con = sqlite3.connect(a.db, timeout=30)
    try:
        summary = sync_replies(con, env, days=a.days, db_path=a.db)
    finally:
        con.close()
    if a.json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(_fmt_summary(summary))
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
