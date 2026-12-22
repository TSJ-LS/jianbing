"""低频只读同步脚本（建议每 60 分钟、每小时第 35 分跑一次）：sync_sent(days=30) → reply_sync。

只读铁律：邮箱扫描一律 readonly select + BODY.PEEK；不自动改 candidates.status / verify_status；
回信 / 退信只写 reply_events（confirmed=0），必须经操作员在工作台确认后才入账 feedback。
避开 07:00 / 08:15 / 13:00 定时任务窗口（脚本内再守一道；--force 可跳过窗口判断）。

供两处复用同一份单次执行函数 run_once()：命令行（本脚本 main）与工作台内置后台定时器（workbench/app.py）。

用法：
    python tools/reply_sync_cron.py
    python tools/reply_sync_cron.py --days 30
    python tools/reply_sync_cron.py --force
"""
import argparse
import contextlib
import io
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

import outreach_push  # noqa: E402
import reply_sync  # noqa: E402
from workbench.db import file_lock, get_conn, migrate_reply_sync  # noqa: E402

DB = ROOT / "02-线索" / "leads.db"
LOCK = ROOT / "02-线索" / ".reply_sync_cron.lock"
# 与 07:00 / 08:15 / 13:00 定时任务错开的保护窗（分钟）
BLACKOUT = ((6 * 60 + 50, 7 * 60 + 10), (8 * 60 + 5, 8 * 60 + 25), (12 * 60 + 50, 13 * 60 + 10))


def in_blackout(now=None):
    now = now or datetime.now()
    m = now.hour * 60 + now.minute
    return any(lo <= m <= hi for lo, hi in BLACKOUT)


def run_once(days=30, force=False, db_path=None, lock_path=None, log=print):
    """单次执行 sync_sent(days) → reply_sync（沿用窗口保护 + file_lock）。

    返回汇总 dict（不抛异常）：
      ok / skipped(blackout|locked) / error / rc / new / by_type / scanned / folders / deduped / line
    """
    db_path = Path(db_path) if db_path else DB
    lock_path = Path(lock_path) if lock_path else LOCK
    days = max(1, int(days or 30))

    def _log(msg):
        if log:
            log(msg)

    if in_blackout() and not force:
        msg = "当前处于 07:00 / 08:15 / 13:00 定时窗口保护期，跳过本轮"
        _log("[reply_sync_cron] " + msg)
        return {"ok": False, "skipped": "blackout", "message": msg, "rc": 0,
                "new": 0, "by_type": {}, "scanned": 0, "folders": {}, "deduped": 0}
    try:
        with file_lock(str(lock_path), timeout=1.0):
            try:
                env = outreach_push.load_env()
                con = get_conn(db_path)
                try:
                    migrate_reply_sync(con, db_path=db_path)
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = outreach_push.sync_sent(con, env, days=days)
                    ssum = reply_sync.sync_replies(con, env, days=days, db_path=db_path)
                finally:
                    con.close()
            except Exception as e:  # noqa: BLE001
                msg = "%s: %s" % (type(e).__name__, e)
                _log("[reply_sync_cron] 本轮失败：%s" % msg)
                return {"ok": False, "error": msg, "rc": None,
                        "new": 0, "by_type": {}, "scanned": 0, "folders": {}, "deduped": 0}
            ssum = ssum if isinstance(ssum, dict) else {}
            ok = bool(rc in (0, None) and ssum.get("ok"))
            if ok:
                err = ""
            elif rc not in (0, None):
                err = "sync_sent rc=%s" % rc
            else:
                err = ssum.get("error") or "reply_sync 返回失败"
            line = ("[reply_sync_cron] %s sync_sent rc=%s · reply_sync ok=%s scanned=%s new=%s by_type=%s" % (
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"), rc, ssum.get("ok"), ssum.get("scanned"),
                ssum.get("new"), ssum.get("by_type")))
            _log(line)
            return {"ok": ok, "rc": rc, "new": int(ssum.get("new") or 0),
                    "by_type": ssum.get("by_type") or {}, "scanned": int(ssum.get("scanned") or 0),
                    "folders": ssum.get("folders") or {}, "deduped": int(ssum.get("deduped") or 0),
                    "error": err, "line": line}
    except TimeoutError:
        msg = "已有同步在跑（lock），跳过本轮"
        _log("[reply_sync_cron] " + msg)
        return {"ok": False, "skipped": "locked", "message": msg, "rc": 0,
                "new": 0, "by_type": {}, "scanned": 0, "folders": {}, "deduped": 0}
    except OSError as e:
        msg = "锁获取失败：%s: %s" % (type(e).__name__, e)
        _log("[reply_sync_cron] " + msg)
        return {"ok": False, "skipped": "lock_error", "message": msg, "rc": 0,
                "new": 0, "by_type": {}, "scanned": 0, "folders": {}, "deduped": 0}


def main(argv=None):
    ap = argparse.ArgumentParser(description="低频只读同步：补 sent_message_id → 扫回信/退信（不自动入账）")
    ap.add_argument("--days", type=int, default=30, help="Sent / 首次回看天数（默认 30）")
    ap.add_argument("--force", action="store_true", help="忽略 07:00 / 08:15 / 13:00 窗口保护")
    a = ap.parse_args(argv)
    res = run_once(days=a.days, force=a.force)
    if res.get("skipped"):
        return 0
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
