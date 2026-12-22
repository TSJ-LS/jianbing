"""低频只读同步脚本（建议 cron 每 60 分钟、每小时第 35 分跑一次）：sync_sent(days=30) → reply_sync。

只读铁律：邮箱扫描一律 readonly select + BODY.PEEK；不自动改 candidates.status / verify_status；
回信 / 退信只写 reply_events（confirmed=0），必须经操作员在工作台确认后才入账 feedback。
避开 07:00 / 08:15 / 13:00 定时任务窗口（脚本内再守一道；--force 可跳过窗口判断）。

用法：
    python tools/reply_sync_cron.py
    python tools/reply_sync_cron.py --days 30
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


def main(argv=None):
    ap = argparse.ArgumentParser(description="低频只读同步：补 sent_message_id → 扫回信/退信（不自动入账）")
    ap.add_argument("--days", type=int, default=30, help="Sent / 首次回看天数（默认 30）")
    ap.add_argument("--force", action="store_true", help="忽略 07:00 / 08:15 / 13:00 窗口保护")
    a = ap.parse_args(argv)
    if in_blackout() and not a.force:
        print("[reply_sync_cron] 当前处于 07:00 / 08:15 / 13:00 定时窗口保护期，跳过本轮")
        return 0
    try:
        with file_lock(LOCK, timeout=1.0):
            env = outreach_push.load_env()
            con = get_conn(DB)
            try:
                migrate_reply_sync(con, db_path=DB)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = outreach_push.sync_sent(con, env, days=a.days)
                ssum = reply_sync.sync_replies(con, env, days=a.days, db_path=DB)
            finally:
                con.close()
            print("[reply_sync_cron] %s sync_sent rc=%s · reply_sync ok=%s scanned=%s new=%s by_type=%s" % (
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"), rc, ssum.get("ok"), ssum.get("scanned"),
                ssum.get("new"), ssum.get("by_type")))
            return 0 if (rc in (0, None) and ssum.get("ok")) else 1
    except TimeoutError:
        print("[reply_sync_cron] 已有同步在跑（lock），跳过本轮")
        return 0


if __name__ == "__main__":
    sys.exit(main())
