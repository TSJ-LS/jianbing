"""IMAP 薄封装（M2）：所有读写统一经过 mailbox_id="default"（v1 映射到 .env 的 MAIL_*）。

- 只复用 tools/outreach_push.py 的 imap_connect / find_folder / append_draft / build_msg / sync_sent，不改共享函数。
- ImapSession 负责草稿箱：记录旧 UID/Message-ID、追加新草稿、按新 Message-ID 读回确认、删除旧草稿。
"""
import email as _email
import sys
from email.header import decode_header, make_header
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import outreach_push  # noqa: E402

DEFAULT_MAILBOX_ID = "default"


class MailboxError(RuntimeError):
    """IMAP 操作失败。"""


def load_env(mailbox_id=DEFAULT_MAILBOX_ID):
    if mailbox_id != DEFAULT_MAILBOX_ID:
        raise MailboxError("v1 只支持 mailbox_id='default'（收到 %r）" % (mailbox_id,))
    env = outreach_push.load_env()
    for key in ("MAIL_IMAP_HOST", "MAIL_USER", "MAIL_PASS"):
        if not env.get(key):
            raise MailboxError("邮箱配置缺失 %s（.env）" % key)
    return env


def _decode_header_value(v):
    try:
        return str(make_header(decode_header(v or "")))
    except Exception:
        return str(v or "")


def _norm_message_id(mid):
    return (mid or "").strip().strip("<>").strip().lower()


class ImapSession:
    """默认邮箱草稿箱会话（with 语法自动 logout）。"""

    def __init__(self, mailbox_id=DEFAULT_MAILBOX_ID):
        self.mailbox_id = mailbox_id
        self.env = load_env(mailbox_id)
        self.M = None
        self.folder = None
        try:
            self.M = outreach_push.imap_connect(self.env)
            self.folder = outreach_push.find_folder(self.M, "\\Drafts", ("drafts",))
            if not self.folder:
                raise MailboxError("找不到草稿箱（\\Drafts）")
        except Exception:
            self.close()                     # 初始化失败也要 logout，不泄漏 IMAP 连接
            raise

    def close(self):
        M = self.M
        self.M = None
        if M is None:
            return
        try:
            M.logout()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def _select(self, readonly=True):
        typ, _ = self.M.select('"' + self.folder + '"', readonly=readonly)
        if typ != "OK":
            raise MailboxError("选择草稿箱失败：%s" % typ)

    def list_headers(self):
        """拉草稿箱全部邮件的 UID / Message-ID / Subject / To（本地解码，避开 SEARCH HEADER 对非 ASCII 的 BAD）。"""
        self._select(readonly=True)
        typ, data = self.M.search(None, "ALL")
        if typ != "OK":
            raise MailboxError("搜索草稿箱失败：%s" % typ)
        ids = data[0].split() if data and data[0] else []
        out = []
        for uid in ids:
            t, msg = self.M.fetch(uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID SUBJECT TO)])")
            if t != "OK" or not msg or not msg[0]:
                continue
            h = _email.message_from_bytes(msg[0][1])
            out.append({
                "uid": uid.decode() if isinstance(uid, bytes) else str(uid),
                "message_id": (h.get("Message-ID") or "").strip(),
                "subject": _decode_header_value(h.get("Subject", "")).strip(),
                "to": (h.get("To") or "").strip(),
            })
        return out

    def find_old_drafts(self, recipient_email, old_subject=""):
        """找同一收件人 + 同一旧主题的旧草稿；返回 [{uid, message_id, subject, to}]。"""
        email_l = (recipient_email or "").strip().lower()
        subj = (old_subject or "").strip()
        hits = []
        for h in self.list_headers():
            if email_l and email_l not in (h["to"] or "").lower():
                continue
            if subj and h["subject"].strip() != subj:
                continue
            hits.append(h)
        return hits

    def append(self, raw):
        typ = outreach_push.append_draft(self.M, self.folder, raw)
        if typ != "OK":
            raise MailboxError("追加草稿失败：%s" % typ)
        return True

    def find_by_message_id(self, message_id):
        want = _norm_message_id(message_id)
        if not want:
            return None
        for h in self.list_headers():
            if _norm_message_id(h["message_id"]) == want:
                return h
        return None

    def delete(self, uids):
        """按 UID 标记 \\Deleted 并 expunge；返回已删 UID 列表。"""
        uids = [str(u) for u in (uids or []) if str(u)]
        if not uids:
            return []
        self._select(readonly=False)
        for u in uids:
            typ, _ = self.M.store(u, "+FLAGS", "\\Deleted")
            if typ != "OK":
                raise MailboxError("标记删除旧草稿失败 uid=%s typ=%s" % (u, typ))
        typ, _ = self.M.expunge()
        if typ != "OK":
            raise MailboxError("expunge 旧草稿失败：%s" % typ)
        return uids


def build_message(env, to_addr, subject, body):
    """复用 outreach_push.build_msg 生成 raw，返回 (raw_bytes, message_id)。"""
    raw = outreach_push.build_msg(env, to_addr, subject, body)
    msg = _email.message_from_bytes(raw)
    return raw, (msg.get("Message-ID") or "").strip()


def build_followup_message(env, to_addr, subject, body, in_reply_to):
    """构造 Touch 2 同线程回复草稿：Subject: Re: ... + In-Reply-To / References 指向首封已发 Message-ID。

    返回 (raw_bytes, message_id)；Message-ID 由 build_msg 新生成（用于读回确认新草稿）。
    """
    raw = outreach_push.build_msg(env, to_addr, subject, body)
    msg = _email.message_from_bytes(raw)
    mid_ref = (in_reply_to or "").strip()
    if mid_ref and not mid_ref.startswith("<"):
        mid_ref = "<" + mid_ref.strip("<>") + ">"
    if mid_ref:
        msg["In-Reply-To"] = mid_ref
        msg["References"] = mid_ref
    return msg.as_bytes(), (msg.get("Message-ID") or "").strip()


def sync_sent(con, mailbox_id=DEFAULT_MAILBOX_ID, days=30):
    """扫已发箱（readonly + BODY.PEEK）：回填 sent_on 与 sent_message_id / sent_at。"""
    env = load_env(mailbox_id)
    return outreach_push.sync_sent(con, env, days=days)


def sync_replies(con, mailbox_id=DEFAULT_MAILBOX_ID, days=30, activity_path=None, db_path=None):
    """只读同步收件箱 / 垃圾箱的回信与退信 → reply_events（待人工确认，不自动入账）。"""
    env = load_env(mailbox_id)
    import reply_sync as reply_sync_tool
    return reply_sync_tool.sync_replies(con, env, days=days, activity_path=activity_path, db_path=db_path)
