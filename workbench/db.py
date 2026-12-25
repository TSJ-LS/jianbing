"""工作台数据层（M0）。

- get_conn(): SQLite 连接统一开启 WAL + busy_timeout=30000
- backup_db(): 用 sqlite3.Connection.backup() 生成在线一致快照，保留最近 20 份
- file_lock(): Windows 兼容的跨平台文件锁（os.O_CREAT | os.O_EXCL + pid/token + 超时重试 + 仅删自己的锁）
- migrate_feedback(): feedback 表一次性加 candidate_id / draft_id 列并回填历史行
- feedback_attribution(): 归因读取，对 candidate_id 仍为 NULL 的旧行做 email/company fallback
"""
import contextlib
import json
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
BACKUP_DIR = ROOT / "02-线索" / "backups"
BACKUP_KEEP = 20
FEEDBACK_EXTRA_COLUMNS = (("candidate_id", "INTEGER"), ("draft_id", "INTEGER"))
# 轻量商机 5 字段（feedback 表幂等补列；旧行默认空串，不改历史语义）
FEEDBACK_OPP_COLUMNS = (
    ("opp_stage", "TEXT DEFAULT ''"),
    ("opp_need", "TEXT DEFAULT ''"),
    ("next_action", "TEXT DEFAULT ''"),
    ("next_follow_on", "TEXT DEFAULT ''"),
    ("loss_reason", "TEXT DEFAULT ''"),
)
OPP_STAGES = ("", "询价", "技术验证", "要求试样", "已寄样", "测试中", "首单", "复购", "暂缓", "关闭")
OPP_LOSS_REASONS = ("", "价格过高", "尺寸不匹配", "寿命不达标", "协议不兼容", "MOQ不匹配",
                    "已有稳定供应商", "采购周期未到", "项目取消", "原因未知")
OPP_DEMAND_STAGES = ("询价", "技术验证", "要求试样", "已寄样", "测试中", "首单", "复购")
OPP_LOSS_STAGES = ("暂缓", "关闭")


def get_conn(db_path=DB):
    """返回统一配置的连接：WAL + busy_timeout=30000，Row 工厂。"""
    con = sqlite3.connect(str(db_path), timeout=30.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA journal_mode=WAL")
    return con


def _pid_alive(pid):
    """判断 pid 是否仍存活；无法确认时保守返回 True（绝不误删活进程持有的锁）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        h = k32.OpenProcess(0x1000, 0, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            # 5=ACCESS_DENIED（进程存在但无权查询 → 当存活）；87=参数无效（PID 不存在 → 已死）
            return ctypes.get_last_error() != 87
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return code.value == 259               # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _read_lock_info(path):
    """读锁文件里的 {pid, token}；兼容旧格式 pid=123；读不到返回 {}。"""
    try:
        raw = Path(path).read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return {}
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            info = json.loads(raw)
            return info if isinstance(info, dict) else {}
        except json.JSONDecodeError:
            return {}
    m = re.match(r"pid=(\d+)", raw)
    return {"pid": int(m.group(1))} if m else {}


@contextlib.contextmanager
def file_lock(path, timeout=15.0, poll=0.05, stale_after=300.0):
    """跨平台文件锁 context manager。

    os.open(O_CREAT | O_EXCL) 原子建锁，锁文件写入 {"pid", "token"}；超时抛 TimeoutError。
    只有「超过 stale_after 且持有 pid 已死（或旧格式无 pid）」才接管陈旧锁；
    退出时仅在锁文件 token 仍属于本进程时才 unlink，绝不误删别人的锁。
    """
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    token = os.urandom(12).hex()
    payload = json.dumps({"pid": os.getpid(), "token": token, "time": time.time()})
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if stale_after and age > stale_after:
                    info = _read_lock_info(lock_path)
                    holder = info.get("pid")
                    if holder is None or not _pid_alive(holder):
                        lock_path.unlink()
                        continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError("等待文件锁超时：%s（%.0fs）" % (lock_path, timeout))
            time.sleep(poll)
    try:
        os.write(fd, payload.encode("utf-8"))
        yield
    finally:
        try:
            os.close(fd)
        finally:
            try:
                if _read_lock_info(lock_path).get("token") == token:
                    lock_path.unlink()
            except OSError:
                pass

def _prune_backups(out_dir, keep):
    """只清理本模块生成的 leads-<ts>-<tag>.db，按文件名（时间戳前缀）保留最新 keep 份。"""
    files = sorted(out_dir.glob("leads-*.db"), key=lambda p: p.name)
    removed = []
    if keep > 0 and len(files) > keep:
        for p in files[:-keep]:
            try:
                p.unlink()
                removed.append(p)
            except OSError:
                pass
    return removed


def backup_db(tag="manual", db_path=DB, backup_dir=None, keep=BACKUP_KEEP):
    """在线备份到 02-线索/backups/，返回备份文件 Path；自动保留最近 keep 份。"""
    db_path = Path(db_path)
    out_dir = Path(backup_dir) if backup_dir else BACKUP_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_tag = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(tag or "manual")).strip("-") or "manual"
    dest = out_dir / ("leads-%s-%s.db" % (datetime.now().strftime("%Y%m%d-%H%M%S-%f"), safe_tag))
    with file_lock(out_dir / ".backup.lock"):
        src = get_conn(db_path)
        dst = sqlite3.connect(str(dest))
        ok = False
        try:
            # 必须走 SQLite Backup API：WAL 模式下 shutil.copy 可能拿到坏快照
            src.backup(dst)
            ok = True
        finally:
            dst.close()
            src.close()
            if not ok:                       # 备份失败不留半成品，避免占 keep 名额
                try:
                    dest.unlink()
                except OSError:
                    pass
        _prune_backups(out_dir, keep)
    return dest


# ─────────────────────────── feedback 迁移与回填 ───────────────────────────
def _rows_as_dicts(cur):
    keys = [d[0] for d in cur.description]
    return [dict(zip(keys, r)) for r in cur.fetchall()]


def _norm_company(s):
    return re.sub(r"\s+", " ", str(s or "").strip().lower())


def _split_emails(s):
    return [x.strip().lower() for x in re.split(r"[\s,;]+", str(s or "")) if "@" in x]


def _split_domains(s):
    return [x.strip().lower() for x in re.split(r"[\s,;]+", str(s or "")) if x.strip()]


def _build_lookup(con):
    """一次性构建 feedback 归因用的反查表（只读）。"""
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    lookup = {
        "cand_by_email": {}, "cand_by_domain": {}, "cand_by_company": {},
        "cand_by_id": {}, "draft_cids_by_email": {}, "drafts_by_cid": {}, "draft_by_id": {},
        "lead_to_cid": {}, "contact_to_cid": {},
    }

    def add(bucket, key, cid):
        if key and cid is not None:
            lookup[bucket].setdefault(key, set()).add(cid)

    if "candidates" in tables:
        for r in _rows_as_dicts(con.execute(
                "SELECT id, company, name, verified_email, gh_email, emails, domain, root_domain, tree_node_id "
                "FROM candidates")):
            cid = r["id"]
            lookup["cand_by_id"][cid] = {"id": cid, "company": r["company"] or r["name"] or "",
                                         "tree_node_id": r["tree_node_id"] or ""}
            for em in _split_emails(r["verified_email"]) + _split_emails(r["gh_email"]) + _split_emails(r["emails"]):
                add("cand_by_email", em, cid)
            for dom in (r["domain"], r["root_domain"]):
                add("cand_by_domain", _split_domains(dom)[0] if _split_domains(dom) else "", cid)
            add("cand_by_company", _norm_company(r["company"]), cid)

    if "outreach_drafts" in tables:
        for r in _rows_as_dicts(con.execute(
                "SELECT id, candidate_id, recipient_email, hook_type, sku_price_tag, gate_tag, card_date "
                "FROM outreach_drafts")):
            cid = r["candidate_id"]
            info = {"id": r["id"], "candidate_id": cid, "recipient_email": r["recipient_email"] or "",
                    "hook_type": r["hook_type"] or "", "sku_price_tag": r["sku_price_tag"] or "",
                    "gate_tag": r["gate_tag"] or "", "card_date": r["card_date"] or ""}
            lookup["draft_by_id"][r["id"]] = info
            if cid is not None:
                lookup["drafts_by_cid"].setdefault(cid, []).append(info)
            if r["recipient_email"]:
                add("draft_cids_by_email", r["recipient_email"].strip().lower(), cid)

    if "leads" in tables:
        leads = _rows_as_dicts(con.execute("SELECT id, company, domain, contact_email FROM leads"))
        for r in leads:
            cid = _unique(lookup["cand_by_email"].get((r["contact_email"] or "").strip().lower()))
            if cid is None:
                for dom in _split_domains(r["domain"]):
                    cid = _unique(lookup["cand_by_domain"].get(dom))
                    if cid is not None:
                        break
            if cid is None:
                cid = _unique(lookup["cand_by_company"].get(_norm_company(r["company"])))
            if cid is not None:
                lookup["lead_to_cid"][r["id"]] = cid

    if "contacts" in tables:
        for r in _rows_as_dicts(con.execute("SELECT id, lead_id, email FROM contacts")):
            cid = _unique(lookup["cand_by_email"].get((r["email"] or "").strip().lower()))
            if cid is None and r["lead_id"] is not None:
                cid = lookup["lead_to_cid"].get(r["lead_id"])
            if cid is not None:
                lookup["contact_to_cid"][r["id"]] = cid

    return lookup


def _unique(ids):
    return next(iter(ids)) if ids and len(ids) == 1 else None


def _resolve_candidate(row, lookup):
    """按 草稿收件人邮箱 / 候选人邮箱 → contact_id → lead_id → company 反查，歧义即跳过。"""
    email = (row.get("email") or "").strip().lower()
    if email:
        for bucket in ("draft_cids_by_email", "cand_by_email"):
            cid = _unique(lookup[bucket].get(email))
            if cid is not None:
                return cid
    if row.get("contact_id") is not None:
        cid = lookup["contact_to_cid"].get(row["contact_id"])
        if cid is not None:
            return cid
    if row.get("lead_id") is not None:
        cid = lookup["lead_to_cid"].get(row["lead_id"])
        if cid is not None:
            return cid
    return _unique(lookup["cand_by_company"].get(_norm_company(row.get("company"))))


def _resolve_draft(row, cid, lookup):
    """精确锁定草稿：优先同邮箱草稿；无邮箱时仅当该候选只有 1 封草稿才认。"""
    cand_drafts = lookup["drafts_by_cid"].get(cid) or []
    email = (row.get("email") or "").strip().lower()
    if email:
        hits = [d["id"] for d in cand_drafts if (d["recipient_email"] or "").strip().lower() == email]
        return hits[0] if len(hits) == 1 else None
    return cand_drafts[0]["id"] if len(cand_drafts) == 1 else None


def migrate_feedback(con, db_path=DB, backup_dir=None, keep=BACKUP_KEEP):
    """feedback 表一次性加列（缺哪列补哪列）+ 旧行回填；幂等。返回摘要 dict。"""
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    created = False
    if "feedback" not in tables:
        con.execute("""CREATE TABLE feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id INTEGER, contact_id INTEGER,
            company TEXT, person TEXT, email TEXT,
            result TEXT, note TEXT,
            refer_name TEXT, refer_email TEXT,
            logged_at TEXT,
            opp_stage TEXT DEFAULT '', opp_need TEXT DEFAULT '',
            next_action TEXT DEFAULT '', next_follow_on TEXT DEFAULT '',
            loss_reason TEXT DEFAULT '')""")
        created = True
    cols = {r[1] for r in con.execute("PRAGMA table_info(feedback)")}
    missing = [name for name, _ in FEEDBACK_EXTRA_COLUMNS if name not in cols]
    missing_opp = [name for name, _ in FEEDBACK_OPP_COLUMNS if name not in cols]
    if not created and Path(db_path).exists() and str(db_path) != ":memory:":
        if missing:
            backup_db("before-feedback-migration", db_path=db_path, backup_dir=backup_dir, keep=keep)
        if missing_opp:
            backup_db("before-feedback-opp", db_path=db_path, backup_dir=backup_dir, keep=keep)
    for name in missing:
        con.execute("ALTER TABLE feedback ADD COLUMN %s INTEGER" % name)
    for name, ddl in FEEDBACK_OPP_COLUMNS:
        if name in missing_opp:
            con.execute("ALTER TABLE feedback ADD COLUMN %s %s" % (name, ddl))
    if missing or missing_opp:
        con.commit()
    added = list(missing)
    added_opp = list(missing_opp)

    lookup = _build_lookup(con)
    rows = _rows_as_dicts(con.execute(
        "SELECT id, lead_id, contact_id, company, email, candidate_id, draft_id FROM feedback"))
    filled_c = filled_d = 0
    for row in rows:
        cid = row["candidate_id"]
        if cid is None:
            cid = _resolve_candidate(row, lookup)
            if cid is not None:
                con.execute("UPDATE feedback SET candidate_id=? WHERE id=?", (cid, row["id"]))
                filled_c += 1
        if row["draft_id"] is None and cid is not None:
            did = _resolve_draft(row, cid, lookup)
            if did is not None:
                con.execute("UPDATE feedback SET draft_id=? WHERE id=?", (did, row["id"]))
                filled_d += 1
    con.commit()
    unresolved = con.execute("SELECT COUNT(*) FROM feedback WHERE candidate_id IS NULL").fetchone()[0]
    return {"created": created, "added_columns": added, "added_opp_columns": added_opp,
            "backfilled_candidate": filled_c, "backfilled_draft": filled_d,
            "unresolved": unresolved, "total": len(rows)}


def feedback_attribution(con):
    """读 feedback 并做只读 fallback 归因（旧行 candidate_id 为空时按 email/company 反查）。"""
    lookup = _build_lookup(con)
    out = []
    for row in _rows_as_dicts(con.execute("SELECT * FROM feedback ORDER BY id")):
        cid = row.get("candidate_id")
        if cid is None:
            cid = _resolve_candidate(row, lookup)
        did = row.get("draft_id")
        if did is None and cid is not None:
            did = _resolve_draft(row, cid, lookup)
        draft = lookup["draft_by_id"].get(did) if did is not None else None
        cand = lookup["cand_by_id"].get(cid) if cid is not None else None
        out.append({
            "id": row["id"], "candidate_id": cid, "draft_id": did,
            "company": row.get("company") or "", "email": row.get("email") or "",
            "result": row.get("result") or "", "note": row.get("note") or "",
            "logged_at": row.get("logged_at") or "",
            "opp_stage": row.get("opp_stage") or "", "opp_need": row.get("opp_need") or "",
            "next_action": row.get("next_action") or "",
            "next_follow_on": row.get("next_follow_on") or "",
            "loss_reason": row.get("loss_reason") or "",
            "hook_type": draft["hook_type"] if draft else "",
            "sku_price_tag": draft["sku_price_tag"] if draft else "",
            "card_date": draft["card_date"] if draft else "",
            "tree_node_id": cand["tree_node_id"] if cand else "",
            "company_resolved": cand["company"] if cand else "",
            "resolved": bool(cid is not None),
        })
    return out


# ─────────────────────────── reply_sync 增量迁移 ───────────────────────────
REPLY_DRAFT_COLUMNS = (("sent_message_id", "TEXT DEFAULT ''"), ("sent_at", "TEXT DEFAULT ''"))
REPLY_INTENT_COLUMNS = (
    ("intent_label", "TEXT DEFAULT ''"),
    ("action_required", "TEXT DEFAULT ''"),
    ("ai_summary", "TEXT DEFAULT ''"),
    ("ticket_id", "TEXT DEFAULT ''"),
    ("parent_reply_id", "INTEGER"),
    ("revisit_after", "TEXT DEFAULT ''"),
)
REPLY_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS reply_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  folder TEXT NOT NULL,
  uidvalidity TEXT NOT NULL DEFAULT '',
  uid TEXT NOT NULL,
  event_type TEXT NOT NULL DEFAULT '',
  message_id TEXT DEFAULT '',
  in_reply_to TEXT DEFAULT '',
  from_email TEXT DEFAULT '',
  subject TEXT DEFAULT '',
  snippet TEXT DEFAULT '',
  received_at TEXT DEFAULT '',
  candidate_id INTEGER,
  draft_id INTEGER,
  match_method TEXT DEFAULT '',
  confirmed INTEGER DEFAULT 0,
  ignored INTEGER DEFAULT 0,
  intent_label TEXT DEFAULT '',
  action_required TEXT DEFAULT '',
  ai_summary TEXT DEFAULT '',
  ticket_id TEXT DEFAULT '',
  parent_reply_id INTEGER,
  revisit_after TEXT DEFAULT '',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(folder, uidvalidity, uid)
)"""
IMAP_CURSORS_DDL = """
CREATE TABLE IF NOT EXISTS imap_cursors (
  folder TEXT PRIMARY KEY,
  uidvalidity TEXT DEFAULT '',
  last_uid INTEGER DEFAULT 0,
  updated_at TEXT DEFAULT ''
)"""


def migrate_reply_sync(con, db_path=DB, backup_dir=None, keep=BACKUP_KEEP):
    """reply_sync 增量迁移（幂等）：outreach_drafts 补 sent_message_id / sent_at，
    新建 reply_events（UNIQUE(folder, uidvalidity, uid)）与 imap_cursors；
    reply_events 再幂等补 reply_sync v2 的 intent / action / ticket / parent 6 列。
    有缺表/缺列时先备份：基础迁移 before-reply-sync，仅 v2 意图列缺失 before-reply-v2。"""
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    have = {r[1] for r in con.execute("PRAGMA table_info(outreach_drafts)")} if "outreach_drafts" in tables else set()
    missing_cols = [name for name, _ in REPLY_DRAFT_COLUMNS if name not in have] if "outreach_drafts" in tables else []
    missing_tables = [t for t in ("reply_events", "imap_cursors") if t not in tables]
    reply_have = ({r[1] for r in con.execute("PRAGMA table_info(reply_events)")}
                  if "reply_events" in tables else set())
    missing_reply_cols = ([name for name, _ in REPLY_INTENT_COLUMNS if name not in reply_have]
                          if "reply_events" in tables else [])
    if not missing_cols and not missing_tables and not missing_reply_cols:
        return {"added_columns": [], "created_tables": [], "added_reply_columns": [], "backup": None}
    backup_path = None
    if Path(db_path).exists() and str(db_path) != ":memory:":
        tag = "before-reply-sync" if (missing_cols or missing_tables) else "before-reply-v2"
        backup_path = backup_db(tag, db_path=db_path, backup_dir=backup_dir, keep=keep)
    def _add_column(table, name, ddl):
        have_now = {r[1] for r in con.execute("PRAGMA table_info(%s)" % table)}
        if name in have_now:
            return
        try:
            con.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, ddl))
        except sqlite3.OperationalError as e:
            # 并发首次请求同时迁移：另一线程已加列 → duplicate column，视为成功
            if "duplicate column" not in str(e).lower():
                raise
    for name, ddl in REPLY_DRAFT_COLUMNS:
        if name in missing_cols:
            _add_column("outreach_drafts", name, ddl)
    if "reply_events" in missing_tables:
        con.execute(REPLY_EVENTS_DDL)
    if "imap_cursors" in missing_tables:
        con.execute(IMAP_CURSORS_DDL)
    for name, ddl in REPLY_INTENT_COLUMNS:
        if name in missing_reply_cols:
            _add_column("reply_events", name, ddl)
    con.commit()
    return {"added_columns": missing_cols, "created_tables": missing_tables,
            "added_reply_columns": missing_reply_cols,
            "backup": str(backup_path) if backup_path else None}

# ─────────────────────────── Touch 2 跟进草稿增量迁移 ───────────────────────────
FOLLOWUP_COLUMNS = (
    ("parent_draft_id", "INTEGER NOT NULL DEFAULT 0"),
    ("candidate_id", "INTEGER NOT NULL DEFAULT 0"),
    ("touch_no", "INTEGER NOT NULL DEFAULT 2"),
    ("recipient_email", "TEXT NOT NULL DEFAULT ''"),
    ("in_reply_to_message_id", "TEXT NOT NULL DEFAULT ''"),
    ("angle", "TEXT NOT NULL DEFAULT ''"),
    ("subject", "TEXT NOT NULL DEFAULT ''"),
    ("body", "TEXT NOT NULL DEFAULT ''"),
    ("qa_passed", "INTEGER DEFAULT 0"),
    ("qa_errors", "TEXT DEFAULT ''"),
    ("status", "TEXT DEFAULT 'draft'"),
    ("imap_pushed_on", "TEXT"),
    ("sent_message_id", "TEXT"),
    ("sent_at", "TEXT"),
    ("skip_reason", "TEXT DEFAULT ''"),
    ("created_at", "TEXT"),
    ("updated_at", "TEXT"),
)
FOLLOWUP_DDL = """
CREATE TABLE IF NOT EXISTS followup_drafts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  parent_draft_id INTEGER NOT NULL,
  candidate_id INTEGER NOT NULL,
  touch_no INTEGER NOT NULL DEFAULT 2,
  recipient_email TEXT NOT NULL,
  in_reply_to_message_id TEXT NOT NULL,
  angle TEXT NOT NULL,
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  qa_passed INTEGER DEFAULT 0,
  qa_errors TEXT DEFAULT '',
  status TEXT DEFAULT 'draft',
  imap_pushed_on TEXT,
  sent_message_id TEXT,
  sent_at TEXT,
  skip_reason TEXT DEFAULT '',
  created_at TEXT,
  updated_at TEXT,
  UNIQUE(parent_draft_id, touch_no)
)"""


def migrate_touch2(con, db_path=DB, backup_dir=None, keep=BACKUP_KEEP):
    """Touch 2 增量迁移（幂等）：新建独立表 followup_drafts（UNIQUE(parent_draft_id, touch_no)）。

    缺表 / 缺列时先 backup_db("before-touch2")；绝不改 outreach_drafts 的已有约束。
    返回 {"created": bool, "added_columns": [...], "backup": path|None}。
    """
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    created = False
    missing_cols = []
    if "followup_drafts" not in tables:
        created = True
    else:
        have = {r[1] for r in con.execute("PRAGMA table_info(followup_drafts)")}
        missing_cols = [name for name, _ in FOLLOWUP_COLUMNS if name not in have]
        if not missing_cols:
            return {"created": False, "added_columns": [], "backup": None}
    backup_path = None
    if Path(db_path).exists() and str(db_path) != ":memory:":
        backup_path = backup_db("before-touch2", db_path=db_path, backup_dir=backup_dir, keep=keep)
    if created:
        con.execute(FOLLOWUP_DDL)
    else:
        for name in missing_cols:
            ddl = dict(FOLLOWUP_COLUMNS)[name]
            # ALTER ADD COLUMN 不接受无默认值的 NOT NULL；已带 DEFAULT 的按原样加
            con.execute("ALTER TABLE followup_drafts ADD COLUMN %s %s" % (name, ddl))
    con.commit()
    return {"created": created, "added_columns": missing_cols,
            "backup": str(backup_path) if backup_path else None}



# ─────────────────────────── 活水 v3.3 阶段 3 增量迁移 ───────────────────────────
LIVING_WATER_BATCH_COLUMNS = (
    ("code", "TEXT"),
    ("trigger_type", "TEXT DEFAULT ''"),
    ("mode", "TEXT DEFAULT ''"),
    ("target_tree_node_id", "TEXT NOT NULL DEFAULT ''"),
    ("parent_tree_node_id", "TEXT NOT NULL DEFAULT ''"),
    ("bucket_hint", "TEXT DEFAULT 'terminal'"),
    ("seed_candidate_ids", "TEXT DEFAULT '[]'"),
    ("hypothesis", "TEXT DEFAULT ''"),
    ("status", "TEXT DEFAULT 'proposed'"),
    ("decision_note", "TEXT DEFAULT ''"),
    ("created_at", "TEXT"),
    ("approved_at", "TEXT"),
    ("evaluated_at", "TEXT"),
    ("updated_at", "TEXT"),
)
LIVING_WATER_EVENT_COLUMNS = (
    ("batch_id", "INTEGER NOT NULL DEFAULT 0"),
    ("tree_node_id", "TEXT NOT NULL DEFAULT ''"),
    ("query_id", "INTEGER"),
    ("stage", "TEXT NOT NULL DEFAULT ''"),
    ("metric_json", "TEXT DEFAULT '{}'"),
    ("note", "TEXT DEFAULT ''"),
    ("actor", "TEXT DEFAULT 'system'"),
    ("created_at", "TEXT"),
)
LIVING_WATER_QUERY_COLUMNS = (
    ("batch_id", "INTEGER"),
    ("origin", "TEXT DEFAULT 'manual'"),
    ("approval_status", "TEXT DEFAULT 'approved'"),
)
LIVING_WATER_BATCHES_DDL = """
CREATE TABLE IF NOT EXISTS living_water_batches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT UNIQUE,
  trigger_type TEXT DEFAULT '',
  mode TEXT DEFAULT '',
  target_tree_node_id TEXT NOT NULL,
  parent_tree_node_id TEXT NOT NULL,
  bucket_hint TEXT DEFAULT 'terminal',
  seed_candidate_ids TEXT DEFAULT '[]',
  hypothesis TEXT DEFAULT '',
  status TEXT DEFAULT 'proposed',
  decision_note TEXT DEFAULT '',
  created_at TEXT,
  approved_at TEXT,
  evaluated_at TEXT,
  updated_at TEXT
)
"""
LIVING_WATER_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS living_water_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id INTEGER NOT NULL,
  tree_node_id TEXT NOT NULL,
  query_id INTEGER,
  stage TEXT NOT NULL,
  metric_json TEXT DEFAULT '{}',
  note TEXT DEFAULT '',
  actor TEXT DEFAULT 'system',
  created_at TEXT
)
"""
QUERY_QUEUE_BASE_DDL = """
CREATE TABLE IF NOT EXISTS query_queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tree_node_id TEXT NOT NULL,
  bucket_hint TEXT NOT NULL,
  query TEXT NOT NULL UNIQUE,
  status TEXT DEFAULT 'pending',
  used_on TEXT,
  found_cnt INTEGER DEFAULT 0,
  created_on TEXT DEFAULT (date('now')),
  batch_id INTEGER,
  origin TEXT DEFAULT 'manual',
  approval_status TEXT DEFAULT 'approved'
)
"""


def migrate_living_water(con, db_path=DB, backup_dir=None, keep=BACKUP_KEEP):
    """活水 v3.3 阶段 3 增量迁移（幂等）。

    - 新建 living_water_batches / living_water_events（缺列时 ALTER 补齐）
    - query_queue 补 batch_id / origin / approval_status 三列（旧行默认 manual / approved）
    - 有缺表/缺列时先 backup_db("before-living-water")
    返回 {"created_tables": [...], "added_columns": [...], "query_queue_added_columns": [...], "backup": path|None}
    """
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    created_tables = []
    added_columns = []
    qq_added = []

    if "living_water_batches" not in tables:
        created_tables.append("living_water_batches")
    else:
        have = {r[1] for r in con.execute("PRAGMA table_info(living_water_batches)")}
        added_columns += ["living_water_batches.%s" % n for n, _ in LIVING_WATER_BATCH_COLUMNS if n not in have]

    if "living_water_events" not in tables:
        created_tables.append("living_water_events")
    else:
        have = {r[1] for r in con.execute("PRAGMA table_info(living_water_events)")}
        added_columns += ["living_water_events.%s" % n for n, _ in LIVING_WATER_EVENT_COLUMNS if n not in have]

    if "query_queue" not in tables:
        qq_added = [n for n, _ in LIVING_WATER_QUERY_COLUMNS]
    else:
        have = {r[1] for r in con.execute("PRAGMA table_info(query_queue)")}
        qq_added = [n for n, _ in LIVING_WATER_QUERY_COLUMNS if n not in have]

    if not created_tables and not added_columns and not qq_added:
        return {"created_tables": [], "added_columns": [], "query_queue_added_columns": [], "backup": None}

    backup_path = None
    if Path(db_path).exists() and str(db_path) != ":memory:":
        backup_path = backup_db("before-living-water", db_path=db_path, backup_dir=backup_dir, keep=keep)

    if "living_water_batches" in created_tables:
        con.execute(LIVING_WATER_BATCHES_DDL)
    if "living_water_events" in created_tables:
        con.execute(LIVING_WATER_EVENTS_DDL)
    for label in added_columns:
        tbl, name = label.split(".", 1)
        ddl = dict(LIVING_WATER_BATCH_COLUMNS if tbl == "living_water_batches" else LIVING_WATER_EVENT_COLUMNS)[name]
        con.execute("ALTER TABLE %s ADD COLUMN %s %s" % (tbl, name, ddl))

    if "query_queue" not in tables:
        con.execute(QUERY_QUEUE_BASE_DDL)
    else:
        for name, ddl in LIVING_WATER_QUERY_COLUMNS:
            if name in qq_added:
                con.execute("ALTER TABLE query_queue ADD COLUMN %s %s" % (name, ddl))
    con.commit()
    return {"created_tables": created_tables, "added_columns": added_columns,
            "query_queue_added_columns": qq_added,
            "backup": str(backup_path) if backup_path else None}


# ─────────────────────────── 客户对话 / 人工回复发送表 ───────────────────────────
CUSTOMER_OUTBOUND_DDL = """
CREATE TABLE IF NOT EXISTS customer_outbound_emails (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  candidate_id INTEGER NOT NULL,
  draft_id INTEGER,
  recipient_email TEXT NOT NULL,
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  message_id TEXT DEFAULT '',
  in_reply_to TEXT DEFAULT '',
  sent_at TEXT NOT NULL DEFAULT '',
  archived_sent INTEGER DEFAULT 0,
  archive_ok INTEGER DEFAULT 0,
  archive_error TEXT DEFAULT '',
  client_token TEXT UNIQUE,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
)
"""
REPLY_EVENT_BODIES_DDL = """
CREATE TABLE IF NOT EXISTS reply_event_bodies (
  reply_event_id INTEGER PRIMARY KEY,
  body_text TEXT DEFAULT '',
  fetched_at TEXT DEFAULT ''
)
"""


def migrate_customer_chat(con, db_path=DB, backup_dir=None, keep=BACKUP_KEEP):
    """客户对话（反馈页聊天/背调）增量迁移（幂等）：新建 customer_outbound_emails + reply_event_bodies 两张表。

    只在缺表时先 backup_db("before-customer-chat")；已存在则无备份、无变更。
    """
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = [t for t in ("customer_outbound_emails", "reply_event_bodies") if t not in tables]
    added_cols = []
    if "customer_outbound_emails" in tables:
        have = {r[1] for r in con.execute("PRAGMA table_info(customer_outbound_emails)")}
        if "archive_ok" not in have:
            added_cols.append("archive_ok")
    if not missing and not added_cols:
        return {"created_tables": [], "added_columns": [], "backup": None}
    backup_path = None
    if Path(db_path).exists() and str(db_path) != ":memory:":
        tag = "before-customer-chat" if missing else "before-customer-chat-archive-ok"
        backup_path = backup_db(tag, db_path=db_path, backup_dir=backup_dir, keep=keep)
    if "customer_outbound_emails" in missing:
        con.execute(CUSTOMER_OUTBOUND_DDL)
        con.execute("CREATE INDEX IF NOT EXISTS idx_cust_out_candidate ON customer_outbound_emails(candidate_id)")
    if "reply_event_bodies" in missing:
        con.execute(REPLY_EVENT_BODIES_DDL)
    if added_cols:
        try:
            con.execute("ALTER TABLE customer_outbound_emails ADD COLUMN archive_ok INTEGER DEFAULT 0")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise
        con.execute("UPDATE customer_outbound_emails SET archive_ok=COALESCE(archived_sent,0)")
    con.commit()
    return {"created_tables": missing, "added_columns": added_cols,
            "backup": str(backup_path) if backup_path else None}
