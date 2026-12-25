"""工作台启动入口（M4）。

默认且仅监听 127.0.0.1:8787（--port 可改端口，不提供 0.0.0.0）。
启动时先做只读体检（DB 存在 / WAL / 只读查询 / feedback 列 / DeepSeek Key 尾号），
若 feedback 缺列则按计划先 backup() 再做一次性迁移；然后打印本机访问地址并启动。

内置后台只读同步（每小时第 35 分跑 sync_sent(30) → reply_sync）默认开启；
--no-auto-sync 可关闭（多 worker 部署或改用外部 cron 跑 tools/reply_sync_cron.py 时）。

用法：
    python tools/workbench.py                # 127.0.0.1:8787（自动同步开启）
    python tools/workbench.py --port 8788
    python tools/workbench.py --no-auto-sync # 关闭后台自动同步
"""
import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
# 注意：tools/workbench.py 与 workbench/ 包同名 → ROOT 必须排在 TOOLS 前面
for _p in (str(ROOT), str(TOOLS)):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT))

DB = ROOT / "02-线索" / "leads.db"
HOST = "127.0.0.1"
DEFAULT_PORT = 8787


def _ro_conn():
    return sqlite3.connect(Path(DB).resolve().as_uri() + "?mode=ro", uri=True)


def _feedback_cols():
    con = _ro_conn()
    try:
        return {r[1] for r in con.execute("PRAGMA table_info(feedback)")}
    finally:
        con.close()


def ensure_feedback_migration():
    """feedback 缺 candidate_id / draft_id 时按 M0 方案先 backup 再迁移（已就位则直接返回 None）。"""
    try:
        cols = _feedback_cols()
    except sqlite3.Error:
        return None
    if {"candidate_id", "draft_id"} <= cols:
        return None
    from workbench.db import get_conn, migrate_feedback
    con = get_conn(DB)
    try:
        return migrate_feedback(con, db_path=DB)
    finally:
        con.close()


def ensure_reply_sync_migration():
    """reply_sync 缺表/缺列时先 backup 再迁移（已就位返回 None）。"""
    try:
        con = _ro_conn()
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            cols = {r[1] for r in con.execute("PRAGMA table_info(outreach_drafts)")}
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if {"reply_events", "imap_cursors"} <= tables and {"sent_message_id", "sent_at"} <= cols:
        return None
    from workbench.db import get_conn, migrate_reply_sync
    con = get_conn(DB)
    try:
        return migrate_reply_sync(con, db_path=DB)
    finally:
        con.close()


def ensure_touch2_migration():
    """followup_drafts 缺表或缺列时先 backup 再迁移（已就位返回 None）。"""
    from workbench.db import FOLLOWUP_COLUMNS
    need = {name for name, _ in FOLLOWUP_COLUMNS}
    try:
        con = _ro_conn()
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            cols = ({r[1] for r in con.execute("PRAGMA table_info(followup_drafts)")}
                    if "followup_drafts" in tables else set())
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if "followup_drafts" in tables and need <= cols:
        return None
    from workbench.db import get_conn, migrate_touch2
    con = get_conn(DB)
    try:
        return migrate_touch2(con, db_path=DB)
    finally:
        con.close()


def ensure_customer_chat_migration():
    """客户对话表（customer_outbound_emails / reply_event_bodies）缺表或缺 archive_ok 列时先 backup 再迁移。"""
    try:
        con = _ro_conn()
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            co_cols = ({r[1] for r in con.execute("PRAGMA table_info(customer_outbound_emails)")}
                       if "customer_outbound_emails" in tables else set())
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if {"customer_outbound_emails", "reply_event_bodies"} <= tables and "archive_ok" in co_cols:
        return None
    from workbench.db import get_conn, migrate_customer_chat
    con = get_conn(DB)
    try:
        return migrate_customer_chat(con, db_path=DB)
    finally:
        con.close()


def ensure_living_water_migration():
    """活水 v3.3 阶段 3 缺表/缺列（含两张活水表自身列与 query_queue 3 列）时先 backup 再迁移（已就位返回 None）。"""
    from workbench.db import (LIVING_WATER_BATCH_COLUMNS, LIVING_WATER_EVENT_COLUMNS,
                              LIVING_WATER_QUERY_COLUMNS)
    qq_need = {name for name, _ in LIVING_WATER_QUERY_COLUMNS}
    batch_need = {name for name, _ in LIVING_WATER_BATCH_COLUMNS}
    event_need = {name for name, _ in LIVING_WATER_EVENT_COLUMNS}
    try:
        con = _ro_conn()
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            qq_cols = ({r[1] for r in con.execute("PRAGMA table_info(query_queue)")}
                       if "query_queue" in tables else set())
            batch_cols = ({r[1] for r in con.execute("PRAGMA table_info(living_water_batches)")}
                          if "living_water_batches" in tables else set())
            event_cols = ({r[1] for r in con.execute("PRAGMA table_info(living_water_events)")}
                          if "living_water_events" in tables else set())
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if ({"living_water_batches", "living_water_events"} <= tables
            and batch_need <= batch_cols and event_need <= event_cols and qq_need <= qq_cols):
        return None
    from workbench.db import get_conn, migrate_living_water
    con = get_conn(DB)
    try:
        return migrate_living_water(con, db_path=DB)
    finally:
        con.close()


def startup_health():
    """只读体检，返回 (ok, lines)。不写库、不切 journal_mode。"""
    if not DB.is_file():
        return False, ["❌ 找不到数据库：%s" % DB]
    try:
        con = _ro_conn()
        try:
            jm = str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            n = con.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
            cols = {r[1] for r in con.execute("PRAGMA table_info(feedback)")}
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            fcols = ({r[1] for r in con.execute("PRAGMA table_info(followup_drafts)")}
                     if "followup_drafts" in tables else set())
            qqcols = ({r[1] for r in con.execute("PRAGMA table_info(query_queue)")}
                      if "query_queue" in tables else set())
            lw_batch_cols = ({r[1] for r in con.execute("PRAGMA table_info(living_water_batches)")}
                             if "living_water_batches" in tables else set())
            lw_event_cols = ({r[1] for r in con.execute("PRAGMA table_info(living_water_events)")}
                             if "living_water_events" in tables else set())
        finally:
            con.close()
    except Exception as e:
        return False, ["❌ 只读体检失败：%s" % e]
    lines = []
    if jm == "wal":
        lines.append("✅ WAL 模式：wal")
    else:
        lines.append("⚠️ journal_mode=%s（期望 wal）" % jm)
    lines.append("✅ 只读体检：candidates %d 行可读" % n)
    if {"candidate_id", "draft_id"} <= cols:
        lines.append("✅ feedback 迁移就位（candidate_id / draft_id）")
    else:
        lines.append("⚠️ feedback 缺 candidate_id / draft_id（启动时会先 backup 再迁移）")
    if {"reply_events", "imap_cursors"} <= tables:
        lines.append("✅ reply_sync 表就位（reply_events / imap_cursors）")
    else:
        lines.append("⚠️ reply_sync 表缺失（启动时会先 backup 再迁移）")
    if {"customer_outbound_emails", "reply_event_bodies"} <= tables:
        lines.append("✅ 客户对话表就位（customer_outbound_emails / reply_event_bodies）")
    else:
        lines.append("⚠️ 客户对话表缺失（启动时会先 backup 再迁移）")
    try:
        from workbench.db import FOLLOWUP_COLUMNS as _FU_COLS
        _need_fu = {name for name, _ in _FU_COLS}
    except Exception:  # noqa: BLE001
        _need_fu = set()
    if "followup_drafts" in tables and _need_fu and _need_fu <= fcols:
        lines.append("✅ Touch 2 表就位（followup_drafts）")
    elif "followup_drafts" not in tables:
        lines.append("⚠️ followup_drafts 缺失（启动时会先 backup 再迁移）")
    else:
        _miss_fu = sorted(_need_fu - fcols) if _need_fu else ["<列校验不可用>"]
        lines.append("⚠️ followup_drafts 缺列（%s；启动时会先 backup 再迁移）" % ", ".join(_miss_fu))
    try:
        from workbench.db import (LIVING_WATER_BATCH_COLUMNS as _LW_BATCH_COLS,
                                  LIVING_WATER_EVENT_COLUMNS as _LW_EVENT_COLS,
                                  LIVING_WATER_QUERY_COLUMNS as _LW_QQ_COLS)
        _batch_need = {name for name, _ in _LW_BATCH_COLS}
        _event_need = {name for name, _ in _LW_EVENT_COLS}
        _qq_need = {name for name, _ in _LW_QQ_COLS}
    except Exception:  # noqa: BLE001
        _batch_need, _event_need, _qq_need = set(), set(), set()
    _lw_ready = ({"living_water_batches", "living_water_events"} <= tables
                 and (not _batch_need or _batch_need <= lw_batch_cols)
                 and (not _event_need or _event_need <= lw_event_cols)
                 and (not _qq_need or _qq_need <= qqcols))
    if _lw_ready:
        lines.append("✅ 活水表就位（living_water_batches / living_water_events / query_queue 3 列）")
    else:
        _miss = []
        for _t, _need, _have in (("living_water_batches", _batch_need, lw_batch_cols),
                                 ("living_water_events", _event_need, lw_event_cols),
                                 ("query_queue", _qq_need, qqcols)):
            if _t not in tables:
                _miss.append(_t)
            else:
                _miss += ["%s.%s" % (_t, n) for n in sorted(_need - _have)]
        lines.append("⚠️ 活水缺表/缺列（%s；启动时会先 backup 再迁移）" % ", ".join(_miss or ["<未知>"]))

    try:
        import llm_client
        try:
            cfg = llm_client.get_config()
            tail = cfg["api_key"][-4:] if len(cfg["api_key"]) >= 4 else cfg["api_key"]
            lines.append("✅ DeepSeek Key 已配置（尾号 %s，model=%s）" % (tail, cfg["model"]))
        except llm_client.LLMConfigError as e:
            lines.append("⚠️ %s（其余页面可用，AI 重写不可用）" % e)
    except Exception as e:  # noqa: BLE001
        lines.append("⚠️ DeepSeek Key 状态检查失败：%s" % e)
    return jm == "wal", lines


def main(argv=None):
    ap = argparse.ArgumentParser(description="尖兵外贸获客工作台 v1（仅监听 127.0.0.1，无 0.0.0.0 选项）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口（默认 8787；仅绑定 127.0.0.1）")
    ap.add_argument("--no-auto-sync", action="store_true",
                    help="关闭内置后台回信/退信自动同步（默认开启；多 worker 或外部 cron 时使用）")
    ap.add_argument("--no-shadow-worker", action="store_true",
                    help="关闭内置 Phase 3 影子实时 Worker（默认开启；多 worker 或单独跑 shadow_worker.py 时使用）")
    a = ap.parse_args(argv)
    if not (1 <= a.port <= 65535):
        ap.error("--port 必须在 1–65535 之间")
    # 必须在 import workbench.app 前显式写入：模块默认关闭（防 TestClient / 普通 import 触发真实 IMAP）
    os.environ["JIANBING_REPLY_AUTO_SYNC"] = "0" if a.no_auto_sync else "1"
    os.environ["JIANBING_SHADOW_WORKER"] = "0" if a.no_shadow_worker else "1"

    print("=" * 60)
    print("尖兵外贸获客工作台 · v1 本地单操作员工位")
    print("=" * 60)
    try:
        mig = ensure_feedback_migration()
        if mig:
            print("  ✅ feedback 已完成一次性迁移：%s" % mig)
        mig2 = ensure_reply_sync_migration()
        if mig2:
            print("  ✅ reply_sync 已完成一次性迁移：%s" % {k: v for k, v in mig2.items() if k != "backup"})
        mig3 = ensure_touch2_migration()
        if mig3:
            print("  ✅ Touch 2 已完成一次性迁移：%s" % {k: v for k, v in mig3.items() if k != "backup"})
        mig4 = ensure_living_water_migration()
        if mig4:
            print("  ✅ 活水已完成一次性迁移：%s" % {k: v for k, v in mig4.items() if k != "backup"})
        mig5 = ensure_customer_chat_migration()
        if mig5:
            print("  ✅ 客户对话表已完成一次性迁移：%s" % {k: v for k, v in mig5.items() if k != "backup"})
    except Exception as e:  # noqa: BLE001
        print("  ❌ 数据库迁移失败：%s" % e)
        return 1
    ok, lines = startup_health()
    for line in lines:
        print("  " + line)
    if not ok:
        print("\n❌ 启动前体检未通过，已中止。")
        return 1
    from workbench.app import REPLY_SYNC_MINUTE, next_reply_sync_run
    if a.no_auto_sync:
        print("  ⏸ 自动同步回信 / 退信：已关闭（--no-auto-sync；可用外部定时跑 tools/reply_sync_cron.py）")
    else:
        _nxt, _wait = next_reply_sync_run()
        print("  ✅ 自动同步回信 / 退信：已开启（每小时 :%02d，下次 %s；--no-auto-sync 可关闭）"
              % (REPLY_SYNC_MINUTE, _nxt.strftime("%H:%M")))
    if a.no_shadow_worker:
        print("  ⏸ 影子实时 Worker：已关闭（--no-shadow-worker；可单独运行 workbench/shadow_worker.py）")
    else:
        print("  ✅ 影子实时 Worker：已开启（串行消费 shadow_jobs；--no-shadow-worker 可关闭）")
    print("\n  访问地址：http://%s:%d/" % (HOST, a.port))
    print("  监听：%s:%d（不提供 0.0.0.0；无鉴权，仅本机可访问）" % (HOST, a.port))
    print("  首封只推草稿箱不代发；销售反馈页客户对话回复需人工确认后发送；写操作请避开 07:00 / 08:15 / 13:00 定时任务窗口")
    print("=" * 60)
    import uvicorn
    from workbench.app import app
    uvicorn.run(app, host=HOST, port=a.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
