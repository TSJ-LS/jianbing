"""v4.0-Shadow Phase 1：独立影子库基础设施（A 线）。

边界：
- 影子库独立文件 02-线索/shadow_leads.db，不修改主库 leads.db 的任何结构或数据；
- 主库读取一律走 get_main_ro_conn()（URI mode=ro + PRAGMA query_only=ON）；
- 影子库只初始化自身表结构，并从主库（只读）/ sources.json 同步老树基线作为种子。
"""
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN_DB = ROOT / "02-线索" / "leads.db"
SHADOW_DB = ROOT / "02-线索" / "shadow_leads.db"
SOURCES_FILE = ROOT / "tools" / "sources.json"

# 与主库字段兼容的基础表（按主库 DDL 复制；query_queue 额外保证活水 3 列）
BASE_TABLES = (
    "candidates", "candidate_nodes", "leads", "query_queue",
    "living_water_batches", "living_water_events", "usage_log",
)
QUERY_QUEUE_LIVING_COLUMNS = (
    ("batch_id", "INTEGER"),
    ("origin", "TEXT DEFAULT 'manual'"),
    ("approval_status", "TEXT DEFAULT 'approved'"),
)

TREE_NODES_DDL = """CREATE TABLE IF NOT EXISTS tree_nodes (
  id TEXT PRIMARY KEY,
  trunk TEXT NOT NULL,
  parent_id TEXT,
  level TEXT NOT NULL,
  label TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  origin TEXT DEFAULT 'seed',
  hypothesis TEXT DEFAULT '',
  weight REAL DEFAULT 1.0,
  created_at TEXT,
  updated_at TEXT
)"""
INTEL_SIGNALS_DDL = """CREATE TABLE IF NOT EXISTS intel_signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_type TEXT NOT NULL,
  title TEXT NOT NULL,
  summary TEXT DEFAULT '',
  url TEXT DEFAULT '',
  country TEXT DEFAULT '',
  suggested_trunk TEXT DEFAULT '',
  suggested_node TEXT DEFAULT '',
  raw_json TEXT DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'new',
  created_at TEXT
)"""
SHADOW_JOBS_DDL = """CREATE TABLE IF NOT EXISTS shadow_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_type TEXT NOT NULL,
  payload_json TEXT DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'queued',
  log_text TEXT DEFAULT '',
  result_json TEXT DEFAULT '{}',
  created_at TEXT,
  started_at TEXT,
  finished_at TEXT
)"""
SHADOW_PROMOTIONS_DDL = """CREATE TABLE IF NOT EXISTS shadow_promotions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  shadow_candidate_id INTEGER UNIQUE NOT NULL,
  main_candidate_id INTEGER NOT NULL,
  root_domain TEXT NOT NULL,
  tree_node_id TEXT DEFAULT '',
  note TEXT DEFAULT '',
  promoted_by TEXT DEFAULT 'user',
  promoted_at TEXT NOT NULL
)"""
SHADOW_SETTINGS_DDL = """CREATE TABLE IF NOT EXISTS shadow_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT
)"""

# Phase 4.2 Autopilot 设置默认值（仅影子库 shadow_settings，不改主库）
SHADOW_SETTING_DEFS = {
    "autopilot_enabled": ("bool", False),
    "max_auto_batches_per_day": ("int", 2),
    "max_auto_queries_per_day": ("int", 8),
    "auto_prune_zero_live": ("bool", True),
}
SHADOW_SETTING_LIMITS = {
    "max_auto_batches_per_day": (0, 10),
    "max_auto_queries_per_day": (0, 100),
}

BASELINE_TRUNKS = {"industry": "行业树", "ecosystem": "生态树", "geo": "地域树"}


def _now():
    return datetime.now().isoformat(timespec="seconds")


def get_main_ro_conn(main_db_path=MAIN_DB):
    """主库强制只读连接：SQLite URI mode=ro + PRAGMA query_only=ON。"""
    path = Path(main_db_path)
    if not path.is_file():
        raise FileNotFoundError("主库不存在：%s" % path)
    uri = path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    return con


def _table_names(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _copy_base_schema(con_shadow, con_main):
    """从主库只读复制指定基础表的 DDL 与索引（影子库已有表不覆盖）。"""
    main_tables = _table_names(con_main)
    missing = [t for t in BASE_TABLES if t not in main_tables]
    if missing:
        raise RuntimeError("主库缺少基础表，无法对齐 shadow 结构：%s" % ", ".join(missing))
    existing = _table_names(con_shadow)
    created = []
    for table in BASE_TABLES:
        if table in existing:
            continue
        row = con_main.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        ddl = row[0] if row else ""
        if not ddl:
            raise RuntimeError("主库表 %s 无 DDL" % table)
        ddl = re.sub(r"^\s*CREATE\s+TABLE\s+(?!IF\s+NOT\s+EXISTS)",
                     "CREATE TABLE IF NOT EXISTS ", ddl, count=1, flags=re.I)
        con_shadow.execute(ddl)
        created.append(table)
    # 索引（含 candidates.root_domain 的唯一索引）；按名字幂等
    existing_idx = {r[0] for r in con_shadow.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    for row in con_main.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' "
            "AND sql IS NOT NULL AND tbl_name IN (%s)" % ",".join("?" * len(BASE_TABLES)),
            BASE_TABLES).fetchall():
        name, sql = row[0], row[1]
        if not sql or name in existing_idx:
            continue
        sql = re.sub(r"^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+(?!IF\s+NOT\s+EXISTS)",
                     lambda m: "CREATE %sINDEX IF NOT EXISTS " % (m.group(1) or ""),
                     sql, count=1, flags=re.I)
        con_shadow.execute(sql)
        existing_idx.add(name)
    return created


def _ensure_query_queue_living_columns(con):
    cols = {r[1] for r in con.execute("PRAGMA table_info(query_queue)")}
    added = []
    for name, ddl in QUERY_QUEUE_LIVING_COLUMNS:
        if name not in cols:
            con.execute("ALTER TABLE query_queue ADD COLUMN %s %s" % (name, ddl))
            added.append(name)
    return added


def _sync_baseline_tree_nodes(con_shadow, con_main, sources_path=SOURCES_FILE):
    """从主库（只读）与 sources.json 同步 industry/ecosystem/geo 老树基线。

    只 INSERT OR IGNORE：幂等且不覆盖影子库里人工/后续阶段新建的树节点。
    """
    now = _now()
    src_labels = {}
    p = Path(sources_path) if sources_path else None
    if p and p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            for s in (data.get("sources") or []):
                if not isinstance(s, dict):
                    continue
                tree, node = str(s.get("tree") or "").strip(), str(s.get("node") or "").strip()
                if tree in BASELINE_TRUNKS and node:
                    src_labels.setdefault("%s/%s" % (tree, node),
                                          str(s.get("name") or node).strip() or node)
        except Exception:  # noqa: BLE001
            pass

    node_ids = set(src_labels)
    main_tables = _table_names(con_main)
    for table in ("candidates", "query_queue", "candidate_nodes"):
        if table not in main_tables:
            continue
        try:
            for row in con_main.execute(
                    "SELECT DISTINCT tree_node_id FROM %s "
                    "WHERE COALESCE(tree_node_id,'')<>''" % table).fetchall():
                tid = str(row[0] or "").strip()
                if "/" in tid and tid.split("/", 1)[0] in BASELINE_TRUNKS:
                    node_ids.add(tid)
        except sqlite3.Error:
            continue

    added = 0
    for trunk, label in BASELINE_TRUNKS.items():
        cur = con_shadow.execute(
            "INSERT OR IGNORE INTO tree_nodes "
            "(id, trunk, parent_id, level, label, status, origin, hypothesis, weight, created_at, updated_at) "
            "VALUES (?,?,?,?,?,'active','seed','',1.0,?,?)",
            (trunk, trunk, None, "trunk", label, now, now))
        added += max(0, cur.rowcount)
    for tid in sorted(node_ids):
        trunk = tid.split("/", 1)[0]
        if trunk not in BASELINE_TRUNKS:
            continue
        label = src_labels.get(tid) or (tid.split("/", 1)[1] if "/" in tid else tid)
        cur = con_shadow.execute(
            "INSERT OR IGNORE INTO tree_nodes "
            "(id, trunk, parent_id, level, label, status, origin, hypothesis, weight, created_at, updated_at) "
            "VALUES (?,?,?,?,?,'active','seed','',1.0,?,?)",
            (tid, trunk, trunk, "leaf", label, now, now))
        added += max(0, cur.rowcount)
    return added


def _setting_value_to_db(kind, value):
    if kind == "bool":
        if isinstance(value, bool):
            b = value
        elif isinstance(value, int) and value in (0, 1):
            b = bool(value)
        elif isinstance(value, float):
            if value not in (0.0, 1.0):
                raise ValueError("布尔设置只接受 true / false")
            b = bool(int(value))
        else:
            if value is None:
                raise ValueError("布尔设置只接受 true / false")
            s = str(value).strip().lower()
            if s in ("1", "true", "yes", "on"):
                b = True
            elif s in ("0", "false", "no", "off", ""):
                b = False
            else:
                raise ValueError("布尔设置只接受 true / false")
        return "true" if b else "false"
    if isinstance(value, bool):
        raise ValueError("整型设置不能是布尔值")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("整型设置必须是整数")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError("整型设置必须是数字")
    return str(n)


def _setting_value_from_db(kind, raw, default):
    if raw is None:
        return default
    try:
        if kind == "bool":
            s = str(raw).strip().lower()
            if s in ("1", "true", "yes", "on"):
                return True
            if s in ("0", "false", "no", "off"):
                return False
            return default
        return int(raw)
    except (TypeError, ValueError):
        return default


def default_shadow_settings():
    return {k: v[1] for k, v in SHADOW_SETTING_DEFS.items()}


def get_shadow_settings(con):
    """读取 shadow_settings 并合并默认值（只读；表不存在时返回默认安全值）。"""
    out = default_shadow_settings()
    if con is None or "shadow_settings" not in _table_names(con):
        return out
    rows = con.execute("SELECT key, value FROM shadow_settings").fetchall()
    raw_map = {str(r[0]): r[1] for r in rows}
    for key, (kind, default) in SHADOW_SETTING_DEFS.items():
        out[key] = _setting_value_from_db(kind, raw_map.get(key), default)
    return out


def set_shadow_settings(con, updates, now=None):
    """校验并持久化 Autopilot 设置，返回完整设置 dict。仅写影子库。"""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("至少提供一个设置项")
    unknown = [k for k in updates if k not in SHADOW_SETTING_DEFS]
    if unknown:
        raise ValueError("未知设置项：%s（可选 %s）" % (
            ", ".join(sorted(unknown)), " / ".join(SHADOW_SETTING_DEFS)))
    prepared = {}
    for key, value in updates.items():
        kind, _default = SHADOW_SETTING_DEFS[key]
        db_val = _setting_value_to_db(kind, value)
        if kind == "int":
            lo, hi = SHADOW_SETTING_LIMITS.get(key, (0, 1000))
            n = int(db_val)
            if n < lo or n > hi:
                raise ValueError("%s 必须在 %d–%d 之间" % (key, lo, hi))
        prepared[key] = db_val
    if "shadow_settings" not in _table_names(con):
        con.execute(SHADOW_SETTINGS_DDL)
    now = now or _now()
    for key, value in prepared.items():
        con.execute(
            "INSERT INTO shadow_settings (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, now))
    con.commit()
    return get_shadow_settings(con)


def _seed_shadow_settings(con):
    now = _now()
    for key, (kind, default) in SHADOW_SETTING_DEFS.items():
        con.execute(
            "INSERT OR IGNORE INTO shadow_settings (key, value, updated_at) VALUES (?,?,?)",
            (key, _setting_value_to_db(kind, default), now))


def init_shadow_db(db_path=SHADOW_DB, main_db_path=MAIN_DB, sources_path=SOURCES_FILE):
    """幂等初始化影子库：兼容基础表 + v4.0 三表 + 主库/sources 老树基线同步。

    返回 {"db_path", "created_tables", "added_query_queue_columns",
          "tree_nodes_added", "tree_nodes_total", "trunks"}。
    """
    shadow_path = Path(db_path)
    shadow_path.parent.mkdir(parents=True, exist_ok=True)
    con_main = get_main_ro_conn(main_db_path)
    con = sqlite3.connect(str(shadow_path))
    con.row_factory = sqlite3.Row
    try:
        before = _table_names(con)
        created_base = _copy_base_schema(con, con_main)
        added_qq = _ensure_query_queue_living_columns(con)
        for ddl in (TREE_NODES_DDL, INTEL_SIGNALS_DDL, SHADOW_JOBS_DDL, SHADOW_PROMOTIONS_DDL,
                    SHADOW_SETTINGS_DDL):
            con.execute(ddl)
        _seed_shadow_settings(con)
        con.execute("CREATE INDEX IF NOT EXISTS idx_tree_nodes_trunk ON tree_nodes(trunk)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_shadow_jobs_status ON shadow_jobs(status)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_shadow_promotions_domain "
                    "ON shadow_promotions(root_domain)")
        tree_added = _sync_baseline_tree_nodes(con, con_main, sources_path)
        con.commit()
        after = _table_names(con)
        created = sorted((after - before) | set(created_base))
        return {
            "db_path": str(shadow_path),
            "created_tables": created,
            "added_query_queue_columns": added_qq,
            "tree_nodes_added": tree_added,
            "tree_nodes_total": int(con.execute("SELECT COUNT(*) FROM tree_nodes").fetchone()[0]),
            "trunks": sorted(BASELINE_TRUNKS),
        }
    finally:
        con.close()
        con_main.close()


# ─────────────────────────── 主库只读汲取函数（4 个） ───────────────────────────
def read_winner_candidates(main_db_path=MAIN_DB, limit=50):
    """读取主库赢家候选：未拒绝、terminal、已交付/已发信或有正向反馈，按 score/id 倒序。"""
    con = get_main_ro_conn(main_db_path)
    try:
        tables = _table_names(con)
        if "candidates" not in tables:
            return []
        fb_cond = ""
        if "feedback" in tables:
            fb_cond = (
                " OR EXISTS (SELECT 1 FROM feedback f WHERE f.candidate_id=c.id AND ("
                "COALESCE(f.result,'') LIKE '%回复%' OR COALESCE(f.result,'') LIKE '%有兴趣%' "
                "OR COALESCE(f.result,'') LIKE '%要样%' OR COALESCE(f.result,'') LIKE '%样品%' "
                "OR COALESCE(f.result,'') LIKE '%成单%' OR COALESCE(f.result,'') LIKE '%成交%' "
                "OR COALESCE(f.result,'') LIKE '%订单%'))")
        sql = (
            "SELECT c.* FROM candidates c "
            "WHERE COALESCE(c.status,'') NOT IN ('rejected','parked_qdd') "
            "AND COALESCE(c.bucket,'')='terminal' "
            "AND (COALESCE(c.delivered_on,'')<>'' OR COALESCE(c.sent_on,'')<>''" + fb_cond + ") "
            "ORDER BY COALESCE(c.score,0) DESC, c.id DESC LIMIT ?")
        return [dict(r) for r in con.execute(sql, (max(1, int(limit or 50)),)).fetchall()]
    finally:
        con.close()


def read_feedback_node_attribution(main_db_path=MAIN_DB):
    """读取主库 feedback 节点归因（按 candidate_id 关联；旧行按 email 只读兜底）。"""
    con = get_main_ro_conn(main_db_path)
    try:
        tables = _table_names(con)
        if "feedback" not in tables:
            return []
        if "candidates" in tables:
            sql = (
                "SELECT f.id, f.candidate_id, f.draft_id, COALESCE(f.company,'') AS company, "
                "COALESCE(f.email,'') AS email, COALESCE(f.result,'') AS result, "
                "COALESCE(f.note,'') AS note, COALESCE(f.logged_at,'') AS logged_at, "
                "COALESCE(c.tree_node_id,'') AS tree_node_id, COALESCE(c.root_domain,'') AS root_domain, "
                "COALESCE(c.company,'') AS candidate_company "
                "FROM feedback f LEFT JOIN candidates c ON c.id=f.candidate_id "
                "OR (f.candidate_id IS NULL AND COALESCE(f.email,'')<>'' "
                "AND LOWER(TRIM(COALESCE(c.verified_email,''))) = LOWER(TRIM(f.email))) "
                "ORDER BY f.id")
        else:
            sql = (
                "SELECT id, candidate_id, draft_id, COALESCE(company,'') AS company, "
                "COALESCE(email,'') AS email, COALESCE(result,'') AS result, "
                "COALESCE(note,'') AS note, COALESCE(logged_at,'') AS logged_at, "
                "'' AS tree_node_id, '' AS root_domain, '' AS candidate_company "
                "FROM feedback ORDER BY id")
        return [dict(r) for r in con.execute(sql).fetchall()]
    finally:
        con.close()


def read_stock_out_signals(main_db_path=MAIN_DB, limit=100):
    """读取主库 stock_events 新增断货信号（to_avail=0），按检测日/ID 倒序。"""
    con = get_main_ro_conn(main_db_path)
    try:
        if "stock_events" not in _table_names(con):
            return []
        rows = con.execute(
            "SELECT * FROM stock_events WHERE COALESCE(to_avail,1)=0 "
            "ORDER BY COALESCE(detected_on,'') DESC, id DESC LIMIT ?",
            (max(1, int(limit or 100)),)).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def read_known_root_domains(main_db_path=MAIN_DB):
    """读取主库已入库的 root_domain 集合（小写去空白，只读）。"""
    con = get_main_ro_conn(main_db_path)
    try:
        if "candidates" not in _table_names(con):
            return set()
        rows = con.execute(
            "SELECT DISTINCT LOWER(TRIM(root_domain)) AS d FROM candidates "
            "WHERE TRIM(COALESCE(root_domain,''))<>''").fetchall()
        return {str(r[0]).strip().lower() for r in rows if str(r[0] or "").strip()}
    finally:
        con.close()
