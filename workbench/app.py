"""尖兵外贸获客工作台 · FastAPI 后端（M2）。

边界：
- 所有旧工具（tools/*.py）只 import / 调用，不修改；
- workbench 写操作统一走 get_conn() + file_lock()，并在写前做 mtime 乐观校验（旧 cron 不读锁，靠 mtime 兜底）；
- 所有写接口都写 02-线索/_activity.jsonl（log_activity），不记录正文与 .env 密钥；
- 任何接口都不返回 .env 明文密钥（仅脱敏尾号）；不提供重置全表 / 自动发信。
"""
import contextlib
import csv
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
# ROOT 必须排在 TOOLS 前：tools/workbench.py 与 workbench/ 包同名
for _p in (str(ROOT), str(TOOLS)):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT))

import ai_draft              # noqa: E402
import daily_card            # noqa: E402
import llm_client            # noqa: E402
import living_water          # noqa: E402
import outreach_push         # noqa: E402
import outreach_route        # noqa: E402
import plan as plan_tool     # noqa: E402
import reply_sync as reply_sync_tool        # noqa: E402
import reply_sync_cron        # noqa: E402
import touch2                 # noqa: E402
from workbench import activity as wb_activity   # noqa: E402
from workbench import mailbox                   # noqa: E402
from workbench import customer_chat             # noqa: E402
from workbench import shadow_cards            # noqa: E402
from workbench import shadow_db                 # noqa: E402
from workbench import shadow_trees              # noqa: E402
from workbench import shadow_worker             # noqa: E402
from workbench import shadow_boost              # noqa: E402
from workbench import task_center               # noqa: E402
import intel_radar                              # noqa: E402
from workbench.db import (                      # noqa: E402
    backup_db, feedback_attribution, file_lock, get_conn, migrate_customer_chat,
    migrate_reply_sync, migrate_touch2, migrate_feedback, FEEDBACK_OPP_COLUMNS,
    OPP_STAGES, OPP_LOSS_REASONS, OPP_DEMAND_STAGES,
)

# 测试可 patch 的模块级路径
DB = ROOT / "02-线索" / "leads.db"
OUT_DIR = ROOT / "02-线索"
BACKUP_DIR = ROOT / "02-线索" / "backups"
MODE_FILE = ROOT / "tools" / "mode.json"
SOURCES_FILE = ROOT / "tools" / "sources.json"
REPORT_DIR = ROOT / "04-报告"
BALANCE_CSV = OUT_DIR / "balance_log.csv"
ACTIVITY_FILE = OUT_DIR / "_activity.jsonl"
SHADOW_DB = OUT_DIR / "shadow_leads.db"
SHADOW_ACTIVITY_FILE = OUT_DIR / "_shadow_activity.jsonl"
ENV_FILE = ROOT / ".env"
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_INDEX = STATIC_DIR / "index.html"
TASK_CENTER_HERMES_ROOT_ENV = "JIANBING_HERMES_ROOT"
TASK_CENTER_SHANGHAI = timezone(timedelta(hours=8))

SCHEDULE_NOTE = "写操作请避开 07:00 / 08:15 / 13:00 定时任务窗口"
QUOTA_CACHE_TTL = 60.0
_QUOTA_CACHE = {"ts": 0.0, "data": None}
_QUOTA_LOCK = threading.Lock()

# ───────────────── 后台只读同步调度器（方案 2：内置轻量定时器，默认关闭） ─────────────────
REPLY_AUTO_SYNC_ENV = "JIANBING_REPLY_AUTO_SYNC"
REPLY_SYNC_MINUTE = 35          # 每小时第 35 分（00:35 / 01:35 / …），避开 07:00 / 08:15 / 13:00
REPLY_SYNC_DAYS = 30

# 进程内非阻塞互斥：后台轮次与手动 POST /api/replies/sync（含 /api/drafts/sync-sent）不并发连 IMAP
_REPLY_SYNC_MUTEX = threading.Lock()
_REPLY_SYNC_STATE = {
    "enabled": False,
    "minute": REPLY_SYNC_MINUTE,
    "next_run_at": None,      # "YYYY-MM-DD HH:MM"（本地时间）
    "last_run_at": None,
    "last_ok": None,
    "last_error": None,
    "last_summary": None,
    "running": False,
}
_REPLY_SYNC_STATE_LOCK = threading.Lock()


def reply_auto_sync_enabled():
    """内置后台同步是否开启（默认关闭；tools/workbench.py 启动时显式置 JIANBING_REPLY_AUTO_SYNC=1）。"""
    return str(os.environ.get(REPLY_AUTO_SYNC_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


def next_reply_sync_run(now=None, minute=None):
    """本地时间到下一个整点 :minute 的 (datetime, 等待秒数)。"""
    now = now or datetime.now()
    minute = REPLY_SYNC_MINUTE if minute is None else int(minute)
    nxt = now.replace(minute=minute, second=0, microsecond=0)
    if nxt <= now:
        nxt = nxt + timedelta(hours=1)
    return nxt, max(0.0, (nxt - now).total_seconds())


def _set_reply_sync_state(**kw):
    with _REPLY_SYNC_STATE_LOCK:
        _REPLY_SYNC_STATE.update(kw)


def reply_scheduler_status():
    """GET /api/replies 附带的后台调度器只读状态。"""
    with _REPLY_SYNC_STATE_LOCK:
        st = dict(_REPLY_SYNC_STATE)
    st["busy"] = bool(_REPLY_SYNC_MUTEX.locked())
    return st


def _reply_sync_tick():
    """后台单轮：与手动同步共用进程内互斥（手动在跑则当次跳过）；异常只记状态与动态，不抛出。"""
    if not _REPLY_SYNC_MUTEX.acquire(blocking=False):
        return {"ok": False, "skipped": "busy"}
    try:
        started = datetime.now().strftime("%Y-%m-%d %H:%M")
        _set_reply_sync_state(running=True)
        try:
            res = reply_sync_cron.run_once(days=REPLY_SYNC_DAYS, db_path=DB,
                                           lock_path=OUT_DIR / ".reply_sync_cron.lock", log=None)
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        res = res if isinstance(res, dict) else {}
        nxt = next_reply_sync_run()[0].strftime("%Y-%m-%d %H:%M")
        if res.get("skipped"):
            reason = str(res.get("message") or ("skipped:" + str(res.get("skipped"))))
            _set_reply_sync_state(running=False, next_run_at=nxt, last_summary="跳过：%s" % reason[:60])
            return res
        new = int(res.get("new") or 0)
        by_type = res.get("by_type") or {}
        if res.get("ok"):
            summary = "新回信/退信 %d 条（%s）" % (new, ", ".join("%s=%s" % kv for kv in by_type.items()) or "无")
            _set_reply_sync_state(running=False, next_run_at=nxt, last_run_at=started,
                                  last_ok=True, last_error=None, last_summary=summary)
            try:
                wb_activity.log_activity("reply", 0, "auto_sync", company="", field="synced",
                                         new_val=summary, actor="scheduler", path=ACTIVITY_FILE)
            except Exception:  # noqa: BLE001
                pass
        else:
            err = str(res.get("error") or "unknown")[:200]
            _set_reply_sync_state(running=False, next_run_at=nxt, last_run_at=started,
                                  last_ok=False, last_error=err, last_summary="自动同步失败：%s" % err[:60])
            try:
                wb_activity.log_activity("reply", 0, "auto_sync_failed", company="", field="error",
                                         new_val=err, actor="scheduler", path=ACTIVITY_FILE)
            except Exception:  # noqa: BLE001
                pass
        return res
    finally:
        _set_reply_sync_state(running=False)
        _REPLY_SYNC_MUTEX.release()


def _reply_sync_loop(stop_event, minute=None):
    """守护线程主循环：stop_event.wait(到下一个 :minute 的秒数)，收到停止信号立即退出。"""
    minute = REPLY_SYNC_MINUTE if minute is None else int(minute)
    while not stop_event.is_set():
        nxt, wait_s = next_reply_sync_run(minute=minute)
        _set_reply_sync_state(enabled=True, minute=minute, next_run_at=nxt.strftime("%Y-%m-%d %H:%M"))
        if stop_event.wait(wait_s):
            break
        try:
            _reply_sync_tick()
        except Exception as e:  # noqa: BLE001  # 单轮异常绝不杀线程
            _set_reply_sync_state(running=False, last_ok=False,
                                  last_error="%s: %s" % (type(e).__name__, e))


@contextlib.asynccontextmanager
async def _app_lifespan(_app):
    """FastAPI lifespan：显式开启时启动后台只读同步 + Phase3 影子实时 Worker 守护线程。"""
    stop_event = threading.Event()
    thread = None
    if reply_auto_sync_enabled():
        thread = threading.Thread(target=_reply_sync_loop, args=(stop_event,),
                                  name="reply-auto-sync", daemon=True)
        thread.start()
    else:
        _set_reply_sync_state(enabled=False, running=False)
    sw_stop = threading.Event()
    sw_thread = None
    if shadow_worker.shadow_worker_enabled():
        sw_thread = threading.Thread(
            target=shadow_worker.run_worker_loop,
            args=(sw_stop,),
            kwargs={"interval": 5.0, "db_path": SHADOW_DB, "main_db_path": DB,
                    "activity_path": SHADOW_ACTIVITY_FILE,
                    "lock_path": OUT_DIR / ".shadow_worker.lock"},
            name="shadow-worker", daemon=True)
        sw_thread.start()
    else:
        shadow_worker._set_worker_state(enabled=False, running=False, busy=False)
    try:
        yield
    finally:
        stop_event.set()
        if thread is not None:
            thread.join(timeout=5.0)
        _set_reply_sync_state(enabled=False, running=False, next_run_at=None)
        sw_stop.set()
        if sw_thread is not None:
            sw_thread.join(timeout=5.0)
        shadow_worker._set_worker_state(enabled=False, running=False, busy=False)


app = FastAPI(title="尖兵外贸获客工作台", version="1.0.0", lifespan=_app_lifespan)


class MtimeConflict(RuntimeError):
    """目标文件在读后发生变动，拒绝写入。"""


# ─────────────────────────── 通用小工具 ───────────────────────────
def _validate_date_str(s, name="date"):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(s or "")):
        raise HTTPException(400, detail="%s 必须为 YYYY-MM-DD" % name)
    try:
        date.fromisoformat(s)
    except ValueError:
        raise HTTPException(400, detail="%s 不是合法日期：%s" % (name, s))
    return s


def _mtime_ns(path):
    try:
        return Path(path).stat().st_mtime_ns
    except FileNotFoundError:
        return None


def _check_mtime(path, expected_ns):
    cur = _mtime_ns(path)
    if cur != expected_ns:
        raise MtimeConflict(
            "文件在读后发生变动（可能被 07:00 / 08:15 / 13:00 定时任务改写），已拒绝写入：%s；"
            "请刷新后重试（建议避开 07:00 / 08:15 / 13:00 定时窗口）" % Path(path).name)


def _atomic_write_text(path, text, expected_mtime_ns, lock_path=None):
    path = Path(path)
    lock_path = Path(lock_path) if lock_path else path.with_name("." + path.name + ".lock")
    with file_lock(lock_path, timeout=15):
        _check_mtime(path, expected_mtime_ns)
        tmp = path.with_name(path.name + ".tmp.%d" % os.getpid())
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


def _read_env_file(path=None):
    p = Path(path) if path else ENV_FILE
    env = {}
    if not p.is_file():
        return env
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        k, _, v = line.partition("=")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        env[k.strip()] = v
    return env


def _env_val(env, name):
    v = os.environ.get(name)
    if v is not None and v.strip():
        return v.strip()
    return (env.get(name) or "").strip()


def _products_by_id():
    products = outreach_route.load_products()
    by_id = {p.get("id"): p for p in products if isinstance(p, dict) and p.get("id")}
    if not by_id:
        raise HTTPException(500, detail="产品目录 products.json 缺失或为空，无法做 SKU 校验")
    return by_id


def _drafts_json_path(card_date):
    return OUT_DIR / ("_outreach_drafts_%s.json" % card_date.replace("-", ""))


def _todo_json_path(card_date):
    return OUT_DIR / ("_outreach_todo_%s.json" % card_date.replace("-", ""))


def _load_todo_file(card_date):
    p = _todo_json_path(card_date)
    if not p.is_file():
        raise HTTPException(404, detail="找不到当日 todo：%s" % p.name)
    try:
        todo = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        raise HTTPException(409, detail="todo JSON 解析失败：%s" % e)
    if not isinstance(todo, dict):
        raise HTTPException(409, detail="todo JSON 必须是对象")
    return todo


def _find_todo_item(todo, candidate_id):
    for item in todo.get("drafts") or []:
        if item.get("candidate_id") == candidate_id:
            return item
    raise HTTPException(404, detail="candidate_id=%s 不在当日 todo 写出名单" % candidate_id)


def _load_drafts_json(card_date):
    p = _drafts_json_path(card_date)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        raise HTTPException(409, detail="草稿 JSON 解析失败：%s" % e)
    if not isinstance(data, list):
        raise HTTPException(409, detail="草稿 JSON 必须是数组")
    return data


def _batch_entries(drafts_json, con, card_date):
    if drafts_json is not None:
        return [{"candidate_id": d.get("candidate_id"),
                 "hook_type": (d.get("hook_type") or "").strip(),
                 "sku_price_tag": (d.get("sku_price_tag") or "").strip()}
                for d in drafts_json if isinstance(d, dict)]
    rows = con.execute("SELECT candidate_id, hook_type, sku_price_tag FROM outreach_drafts WHERE card_date=?",
                       (card_date,)).fetchall()
    return [{"candidate_id": r["candidate_id"], "hook_type": (r["hook_type"] or "").strip(),
             "sku_price_tag": (r["sku_price_tag"] or "").strip()} for r in rows]


def _drafts_from_db(con, card_date):
    rows = con.execute(
        "SELECT candidate_id, recipient_email, route_persona, angle, hook_source, hook_type, "
        "sku_price_tag, gate_tag, subject, body FROM outreach_drafts WHERE card_date=? ORDER BY id",
        (card_date,)).fetchall()
    return [{"candidate_id": r["candidate_id"], "recipient_email": r["recipient_email"] or "",
             "route_persona": r["route_persona"] or "", "angle": r["angle"] or "",
             "hook_source": r["hook_source"] or "", "hook_type": r["hook_type"] or "",
             "sku_price_tag": r["sku_price_tag"] or "", "gate_tag": r["gate_tag"] or "",
             "subject": r["subject"] or "", "body": r["body"] or ""} for r in rows]


def _draft_context(con, draft_row):
    row = dict(draft_row)
    card_date = row.get("card_date") or ""
    if not card_date:
        raise HTTPException(400, detail="该草稿没有 card_date，无法校验")
    candidate_id = row.get("candidate_id")
    todo = _load_todo_file(card_date)
    todo_item = _find_todo_item(todo, candidate_id)
    drafts_json = _load_drafts_json(card_date)
    entry = None
    if drafts_json:
        entry = next((d for d in drafts_json
                      if isinstance(d, dict) and d.get("candidate_id") == candidate_id), None)
    draft_rule = {"require_private_label": entry.get("require_private_label", True) if entry else True}
    return {"row": row, "card_date": card_date, "candidate_id": candidate_id, "todo": todo,
            "todo_item": todo_item, "drafts_json": drafts_json, "entry": entry,
            "draft_rule": draft_rule, "batch": _batch_entries(drafts_json, con, card_date)}


def _entry_from_row(row, todo_item):
    return {"candidate_id": row["candidate_id"], "recipient_email": row.get("recipient_email") or "",
            "route_persona": row.get("route_persona") or todo_item.get("route_persona") or "",
            "angle": row.get("angle") or todo_item.get("angle") or "",
            "hook_source": row.get("hook_source") or "", "hook_type": row.get("hook_type") or "",
            "sku_price_tag": row.get("sku_price_tag") or "", "gate_tag": row.get("gate_tag") or "",
            "subject": row.get("subject") or "", "body": row.get("body") or ""}


# ─────────────────────────── 总控驾驶舱 ───────────────────────────
def _fetch_quota():
    return plan_tool.get_quota()


def _get_quota(force=False):
    now = time.time()
    with _QUOTA_LOCK:
        if not force and _QUOTA_CACHE["data"] is not None and now - _QUOTA_CACHE["ts"] < QUOTA_CACHE_TTL:
            data = dict(_QUOTA_CACHE["data"])
            data["cached"] = True
            return data
    daily, instant, ok, key_count = _fetch_quota()
    data = {"daily": daily, "instant": instant, "ok": bool(ok), "key_count": key_count,
            "fetched_at": datetime.now().isoformat(timespec="seconds")}
    with _QUOTA_LOCK:
        _QUOTA_CACHE["ts"] = time.time()
        _QUOTA_CACHE["data"] = dict(data)
    data["cached"] = False
    return data


def _read_balance(days=7):
    p = Path(BALANCE_CSV)
    if not p.is_file():
        return []
    cutoff = (date.today() - timedelta(days=days - 1)).isoformat()
    rows = []
    with open(p, encoding="utf-8-sig", newline="") as f:
        lines = [ln for ln in f if ln.strip()]
    if not lines:
        return []
    first_cols = [c.strip() for c in lines[0].split(",")]
    has_header = first_cols and first_cols[0].lower() == "ts"
    if has_header:
        header = first_cols
        data_lines = lines[1:]
    else:
        # 兼容 balance_log.sh 重写后无表头的混排格式：ts,d1,i1,d2,i2[,d3,i3]
        header = ["ts", "daily_key1", "instant_key1", "daily_key2", "instant_key2",
                  "daily_key3", "instant_key3"]
        data_lines = lines
    def _opt_float(v):
        s = str(v or "").strip()
        if not s or s.upper() in ("NA", "N/A", "NULL", "-"):
            return None
        try:
            return float(s)
        except (TypeError, ValueError):
            return None

    for ln in data_lines:
        vals = [c.strip() for c in ln.rstrip("\r\n").split(",")]
        r = dict(zip(header, vals))
        ts = (r.get("ts") or "").strip()
        if not ts or ts[:10] < cutoff:
            continue
        def _parts(prefix):
            # 旧 5 列格式（ts,d1,i1,d2,i2）缺 key3 列 → 按 0 计；只有列存在且值为 NA/非法才跳过该行
            out = []
            for i in (1, 2, 3):
                key = "%s_key%d" % (prefix, i)
                if key not in r:
                    out.append(0.0)
                    continue
                v = _opt_float(r.get(key))
                if v is None:
                    return None
                out.append(v)
            return out

        daily_parts = _parts("daily")
        instant_parts = _parts("instant")
        if daily_parts is None or instant_parts is None:
            continue
        rows.append({
            "ts": ts,
            "daily": sum(daily_parts),
            "instant": sum(instant_parts),
        })
    return rows


def _latest_report():
    files = sorted(Path(REPORT_DIR).glob("报告-*-近3天.md"))
    if not files:
        return None
    p = files[-1]
    try:
        raw = p.read_bytes().decode("utf-8", errors="replace")
        # 报告文件可能被写成 \r\r\n（CRLF 二次转换）：统一成 LF，避免前端 Markdown 表格被空行打断
        raw = raw.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
        return {"name": p.name, "content": raw}
    except OSError:
        return None


_API_KEY_BASES = ("REOON_API_KEY", "REOON_API_KEY_2", "REOON_API_KEY_3",
                  "HUNTER_API_KEY", "HUNTER_API_KEY_2",
                  "TAVILY_API_KEY", "TAVILY_API_KEY_2", "DEEPSEEK_API_KEY")


def _api_keys_status(quota_ok):
    env = _read_env_file()
    out = []
    for base in _API_KEY_BASES:
        val = _env_val(env, base)
        if base == "DEEPSEEK_API_KEY" and not val:
            val = _env_val(env, "LLM_API_KEY")
        configured = bool(val)
        tail = val[-4:] if len(val) >= 4 else (val if val else "")
        if not configured:
            status = "missing"
        elif base.startswith("REOON"):
            status = "quota_ok" if quota_ok else "quota_fail"
        else:
            status = "configured"
        out.append({"name": base, "configured": configured, "tail": tail, "status": status})
    return out


def _load_mode_pair():
    try:
        return plan_tool.load_mode(path=MODE_FILE)
    except SystemExit as e:
        raise HTTPException(500, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(500, detail="找不到 mode.json：%s" % MODE_FILE)
    except Exception as e:
        raise HTTPException(500, detail="mode.json 解析失败：%s" % e)


def _non_anim_terminal_stock(con):
    """非鬼屋终端现货（与 plan.pool_counts inv_terminal 同口径，去掉 daily_card.is_animatronics 命中的鬼屋/特效/人偶）。"""
    try:
        rows = con.execute(
            "SELECT tree_node_id, name, company, f_what, f_hook, f_pain, industry_tags FROM candidates "
            "WHERE status NOT IN ('rejected','parked_qdd') "
            "AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>'' "
            "AND COALESCE(verified_email,'')<>'' AND verify_status IN ('valid','safe','role_account') "
            "AND COALESCE(sent_on,'')='' AND COALESCE(delivered_on,'')='' "
            "AND COALESCE(bucket,'')='terminal'").fetchall()
        return sum(1 for r in rows if not daily_card.is_animatronics(r))
    except sqlite3.Error:
        return 0


def _touch2_overview_counts(con):
    try:
        res = touch2.eligible_followups(con)
        return int(len(res.get("eligible") or [])), int(res.get("upcoming") or 0)
    except Exception:  # noqa: BLE001
        return 0, 0


def _replies_pending_count(con):
    try:
        return int(con.execute(
            "SELECT COUNT(*) FROM reply_events WHERE COALESCE(confirmed,0)=0 AND COALESCE(ignored,0)=0"
        ).fetchone()[0])
    except sqlite3.Error:
        return 0


def _drafts_pending_review_count(con):
    try:
        return int(con.execute(
            "SELECT COUNT(*) FROM outreach_drafts WHERE COALESCE(status,'')<>'sent'").fetchone()[0])
    except sqlite3.Error:
        return 0


# ─────────────────────────── v4.3-H1 只读任务中心 ───────────────────────────
def _task_center_hermes_root():
    """服务端固定 Hermes 根目录；支持环境变量覆盖，前端不可传路径。"""
    raw = str(os.environ.get(TASK_CENTER_HERMES_ROOT_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser()
    raw_home = str(os.environ.get("HERMES_HOME") or "").strip()
    if raw_home:
        return Path(raw_home).expanduser()
    local = str(os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        candidate = Path(local) / "hermes"
        if candidate.exists():
            return candidate
    return Path.home() / "AppData" / "Local" / "hermes"


def _task_center_now():
    return datetime.now(TASK_CENTER_SHANGHAI)


def _task_center_local_iso(value):
    """把本地时间字符串/ISO 转成带 +08:00 的 ISO；无法解析返回 None。"""
    if value is None or value == "":
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TASK_CENTER_SHANGHAI)
    return dt.astimezone(TASK_CENTER_SHANGHAI).replace(microsecond=0).isoformat()


def _task_center_reply_service():
    """工作台内置服务：回信自动同步（仅内存状态精简投影，不返回原始错误）。"""
    st = reply_scheduler_status()
    enabled = bool(st.get("enabled"))
    running = bool(st.get("running")) or bool(st.get("busy"))
    last_run_at = _task_center_local_iso(st.get("last_run_at"))
    last_ok = st.get("last_ok")
    last_run = None
    if last_run_at is not None:
        if last_ok is True:
            status = business = "completed"
            summary = "上次同步成功"
            error_code = None
        elif last_ok is False:
            status = business = "failed"
            summary = "上次同步失败"
            error_code = "sync_failed"
        else:
            status = business = "unknown"
            summary = "上次执行结果待核实"
            error_code = None
        last_run = {
            "run_id": None,
            "source": "scheduler",
            "scheduled_at": None,
            "started_at": last_run_at,
            "finished_at": None,
            "duration_seconds": None,
            "status": status,
            "business_status": business,
            "delivery_outcome": None,
            "summary": summary,
            "error_code": error_code,
        }
    try:
        minute = int(st.get("minute")) if st.get("minute") is not None else REPLY_SYNC_MINUTE
    except Exception:
        minute = REPLY_SYNC_MINUTE
    return {
        "service_id": "reply_auto_sync",
        "name": "回信自动同步",
        "owner": "workbench",
        "kind": "builtin_service",
        "lifecycle": "随工作台进程启停",
        "enabled": enabled,
        "state": "running" if running else ("scheduled" if enabled else "disabled"),
        "executor": "工作台内置线程",
        "schedule": "每小时第 %d 分 · 回溯 %d 天" % (minute, REPLY_SYNC_DAYS),
        "next_run_at": _task_center_local_iso(st.get("next_run_at")),
        "last_run": last_run,
        "busy": bool(st.get("busy")),
        "access": "readonly",
        "source": "workbench_memory",
        "warnings": [] if enabled else ["service_disabled"],
    }


def _task_center_shadow_service():
    """工作台内置服务：影子 Worker（只看内存状态和本地文件存在性，不建库/不查余额）。"""
    shadow_path = Path(SHADOW_DB)
    initialized = False
    try:
        if shadow_path.is_file():
            initialized = shadow_path.stat().st_size > 0
    except OSError:
        initialized = False
    stt = shadow_worker.get_worker_state()
    enabled = bool(stt.get("enabled")) or bool(shadow_worker.shadow_worker_enabled())
    running = bool(stt.get("running"))
    busy = bool(stt.get("busy"))
    warnings = []
    last_run = None
    if not initialized:
        state = "uninitialized"
        warnings.append("shadow_db_uninitialized")
    else:
        state = "running" if (running or busy) else ("disabled" if not enabled else "idle")
        last_run_at = _task_center_local_iso(stt.get("last_run_at"))
        has_error = bool(stt.get("last_error"))
        if last_run_at is None:
            status = business = "unknown"
            summary = "暂无运行记录"
            error_code = None
        elif has_error:
            status = business = "failed"
            summary = "Worker 最近执行失败"
            error_code = "worker_error"
        else:
            status = business = "completed"
            summary = "Worker 最近运行完成"
            error_code = None
        if last_run_at is not None:
            last_run = {
                "run_id": None,
                "source": "worker",
                "scheduled_at": None,
                "started_at": last_run_at,
                "finished_at": None,
                "duration_seconds": None,
                "status": status,
                "business_status": business,
                "delivery_outcome": None,
                "summary": summary,
                "error_code": error_code,
            }
    return {
        "service_id": "shadow_worker",
        "name": "影子实验室 Worker",
        "owner": "workbench",
        "kind": "builtin_service",
        "lifecycle": "随工作台进程启停",
        "initialized": initialized,
        "enabled": enabled,
        "state": state,
        "executor": "工作台内置线程",
        "schedule": "常驻轮询（每 5 秒）",
        "next_run_at": None,
        "last_run": last_run,
        "busy": busy,
        "access": "readonly",
        "source": "workbench_memory",
        "warnings": warnings,
    }


@app.get("/api/tasks")
def api_tasks():
    """H1 只读任务中心：6 项尖兵 Hermes 任务 + 2 项工作台内置服务。"""
    try:
        data = task_center.list_tasks(
            hermes_root=_task_center_hermes_root(), project_root=ROOT, now=_task_center_now())
    except Exception:  # noqa: BLE001
        raise HTTPException(500, detail="任务中心读取失败")
    out = dict(data)
    out["services"] = [_task_center_reply_service(), _task_center_shadow_service()]
    return out


@app.get("/api/tasks/{task_id}/runs")
def api_task_runs(task_id: str, limit: int = Query(20, ge=1, le=50),
                  offset: int = Query(0, ge=0)):
    """H1 只读任务运行历史（最近优先，分页，脱敏）。"""
    try:
        return task_center.list_runs(
            task_id, hermes_root=_task_center_hermes_root(), project_root=ROOT,
            now=_task_center_now(), limit=limit, offset=offset)
    except task_center.UnknownTaskError:
        raise HTTPException(404, detail="未知任务 ID")
    except ValueError:
        raise HTTPException(422, detail="分页参数非法：limit 1–50，offset ≥ 0")


@app.get("/api/overview")
def api_overview(refresh: int = 0):
    con = get_conn(DB)
    try:
        mode_name, mode_cfg = _load_mode_pair()
        pools = plan_tool.pool_counts(con)
        inventory_error = ""
        inventory = None
        delivery_sim = None
        try:
            inventory = plan_tool.inventory_pools(con)
            delivery_sim = daily_card.simulate_delivery_days(
                inventory, mode_cfg.get("card", {}), 5)
        except Exception as e:  # noqa: BLE001
            # 库存必须与命令行同口径；读取失败显示未知，不能回退为“全部非特效”
            inventory_error = "%s: %s" % (type(e).__name__, e)
        non_anim_terminal_stock = (int(inventory.get("terminal_non_anim") or 0)
                                   if inventory is not None else None)
        t2_eligible, t2_upcoming = _touch2_overview_counts(con)
        replies_pending_count = _replies_pending_count(con)
        drafts_pending_review_count = _drafts_pending_review_count(con)
    finally:
        con.close()
    raw, verify_n, inv_t, inv_c, ca_term = pools
    quota = _get_quota(force=bool(refresh))
    if inventory is not None and isinstance(delivery_sim, dict):
        sim_arg = dict(delivery_sim)
        sim_arg["is_estimate"] = False
        plan_lines = plan_tool.build_plan(
            mode_name, mode_cfg, raw, verify_n, inv_t, inv_c, ca_term,
            quota["daily"], quota["instant"], quota["ok"], quota["key_count"],
            pools=inventory, sim=sim_arg)
    else:
        plan_lines = ["库存读取失败：%s（不按“全部非特效”口径回退）" % (inventory_error or "unknown")]
    return {
        "mode": {"name": mode_name, "cfg": mode_cfg},
        "pools": {"raw": raw, "verify": verify_n, "inv_terminal": inv_t,
                  "inv_channel": inv_c, "catch_all_terminal": ca_term},
        "inventory": inventory,
        "delivery_simulation": delivery_sim,
        "inventory_error": inventory_error,
        "quota": quota,
        "plan": plan_lines,
        "balance": {"days": _read_balance(7), "source": Path(BALANCE_CSV).name},
        "report": _latest_report(),
        "api_keys": _api_keys_status(quota["ok"]),
        "server_time": datetime.now().isoformat(timespec="seconds"),
        "schedule_note": SCHEDULE_NOTE,
        "touch2_eligible_count": t2_eligible,
        "touch2_upcoming_count": t2_upcoming,
        "replies_pending_count": replies_pending_count,
        "non_anim_terminal_stock": non_anim_terminal_stock,
        "drafts_pending_review_count": drafts_pending_review_count,
    }


@app.get("/api/activity")
def api_activity(since: Optional[str] = None, limit: int = Query(100), type: Optional[str] = None,
                 offset: int = 0):
    if since is None:
        since = (date.today() - timedelta(days=6)).isoformat()
    else:
        since = _validate_date_str(since, "since")
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    con = get_conn(DB)
    try:
        items = wb_activity.build_timeline(con, since=since, limit=min(5000, limit + offset),
                                           type_filter=type, activity_path=ACTIVITY_FILE)
    finally:
        con.close()
    return items[offset: offset + limit]


# ─────────────────────────── 出卡预览（严格只读） ───────────────────────────
def _preview_item(r):
    return {
        "id": r["id"],
        "name": daily_card.clean(r["name"] or ""),
        "domain": r["domain"] or "",
        "website": r["website"] or "",
        "country": daily_card.country_of(r["location"], r["domain"]),
        "email": daily_card.email_cell(r),
        "bucket": r["bucket"] or "",
        "priority": daily_card.priority_of(r),
        "prio_override": daily_card.field(r, "prio_override"),
        "animatronics": daily_card.is_animatronics(r),
    }


def _preview_selection(con, card_date):
    """镜像 daily_card.main() 的选池逻辑，但纯 SELECT、不 ensure_fill_cols、不写 xlsx/不记账。"""
    try:
        mode_name, mode_cfg = daily_card.load_mode(MODE_FILE)
    except SystemExit as e:
        raise HTTPException(500, detail=str(e))
    except Exception as e:
        raise HTTPException(500, detail="mode.json 读取失败：%s" % e)
    card_cfg = mode_cfg.get("card", {})
    cfg_term = int(card_cfg.get("terminal", 6))
    cfg_chan = int(card_cfg.get("channel_cap", 4))
    ca_cap = max(0, int(card_cfg.get("catch_all_cap", 1)))
    anim_cap = max(0, int(card_cfg.get("animatronics_cap", cfg_term)))
    cap = int(card_cfg.get("cap", 10))

    gate = daily_card.gate_unqualified(con, 0, card_date)
    if gate:
        return {"date": card_date, "mode": mode_name, "would_block": True,
                "blocked": [_preview_item(r) for r in gate],
                "selected": [], "counts": {"selected": 0, "terminal": 0, "channel": 0, "cap": cap}}

    term_pool = [r for r in daily_card.select(con, 0, card_date) if daily_card.usable(r)]
    ca_term = [r for r in daily_card.select_catch_all_terminal(con, 0, card_date) if daily_card.usable(r)]
    chan_pool = daily_card.select_channel_main(con, card_date)
    ca_chan = [r for r in chan_pool if (r["verify_status"] or "") == "catch_all"]
    ca_seats = []
    if ca_cap > 0:
        ca_seats = ca_term[:ca_cap]
        remain = ca_cap - len(ca_seats)
        if remain > 0:
            ca_seats += ca_chan[:remain]
    if ca_seats:
        # 与 daily_card.main() 一致：P0 终端排普通 catch_all 席位之前（B 线 merge_catch_all_seats）
        term_pool = daily_card.merge_catch_all_seats(term_pool, ca_seats)
    chan_seats = [r for r in ca_seats if (r["bucket"] or "") != "terminal"]
    chan_pool = chan_seats + [r for r in chan_pool if (r["verify_status"] or "") != "catch_all"]
    an_used = 0

    def _cap_anim(pool):
        nonlocal an_used
        out = []
        for r in pool:
            if daily_card.is_animatronics(r):
                if an_used >= anim_cap:
                    continue
                an_used += 1
            out.append(r)
        return out

    term_pool = _cap_anim(term_pool)
    chan_pool = _cap_anim(chan_pool)
    _keep_ids = {r["id"] for r in term_pool} | {r["id"] for r in chan_pool}
    ca_seats = [r for r in ca_seats if r["id"] in _keep_ids]
    main_rows, picked_t, picked_c = daily_card.apply_ratio(term_pool, chan_pool, cfg_term, cfg_chan, cap)
    return {
        "date": card_date, "mode": mode_name, "would_block": False, "blocked": [],
        "pools": {"terminal_available": len(term_pool), "channel_available": len(chan_pool),
                  "catch_all_seats": len(ca_seats)},
        "counts": {"selected": len(main_rows), "terminal": len(picked_t),
                   "channel": len(picked_c), "cap": cap},
        "selected": [_preview_item(r) for r in main_rows],
    }


@app.get("/api/preview-card")
def api_preview_card(date_str: Optional[str] = Query(None, alias="date")):
    card_date = date_str or (date.today() + timedelta(days=1)).isoformat()
    card_date = _validate_date_str(card_date, "date")
    con = sqlite3.connect(Path(DB).resolve().as_uri() + "?mode=ro", uri=True)  # 严格只读连接
    con.row_factory = sqlite3.Row
    try:
        data = _preview_selection(con, card_date)
    finally:
        con.close()
    data["readonly"] = True
    data["schedule_note"] = SCHEDULE_NOTE
    return data


# ─────────────────────────── 获客树 + 来源 ───────────────────────────
@app.get("/api/tree-and-sources")
def api_tree_and_sources():
    con = get_conn(DB)
    try:
        cand_rows = con.execute("""
            SELECT COALESCE(tree_node_id,'') AS tid, COUNT(*) AS total,
                   SUM(CASE WHEN status NOT IN ('rejected','parked_qdd')
                         AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>''
                         AND COALESCE(verified_email,'')<>''
                         AND verify_status IN ('valid','safe','role_account')
                         AND COALESCE(sent_on,'')='' AND COALESCE(delivered_on,'')='' THEN 1 ELSE 0 END) AS in_stock,
                   SUM(CASE WHEN COALESCE(sent_on,'')<>'' THEN 1 ELSE 0 END) AS sent
            FROM candidates GROUP BY 1""").fetchall()
        q_rows = con.execute("SELECT COALESCE(tree_node_id,'') AS tid, status, COUNT(*) AS n "
                             "FROM query_queue GROUP BY 1,2").fetchall()
        channels = [dict(r) for r in con.execute("SELECT * FROM channels ORDER BY id").fetchall()]
        attr = feedback_attribution(con)
    finally:
        con.close()

    sources_data = {}
    try:
        if Path(SOURCES_FILE).is_file():
            sources_data = json.loads(Path(SOURCES_FILE).read_text(encoding="utf-8"))
    except Exception:
        sources_data = {}
    name_by_tid = {}
    for s in (sources_data.get("sources") or []):
        if isinstance(s, dict) and s.get("tree") and s.get("node"):
            name_by_tid["%s/%s" % (s["tree"], s["node"])] = s.get("name") or ""

    nodes = {}

    def _node(tid):
        if tid not in nodes:
            prefix = tid.split("/")[0] if "/" in tid else (tid or "unknown")
            label = name_by_tid.get(tid) or (tid.split("/", 1)[1] if "/" in tid else tid) or "（未分类）"
            nodes[tid] = {"tree_node_id": tid, "prefix": prefix, "label": label, "total": 0,
                          "in_stock": 0, "sent": 0, "queries_total": 0, "queries_pending": 0,
                          "replies": 0, "reply_rate": 0.0}
        return nodes[tid]

    for r in cand_rows:
        n = _node(r["tid"] or "")
        n["total"] = int(r["total"] or 0)
        n["in_stock"] = int(r["in_stock"] or 0)
        n["sent"] = int(r["sent"] or 0)
    for r in q_rows:
        n = _node(r["tid"] or "")
        cnt = int(r["n"] or 0)
        n["queries_total"] += cnt
        if r["status"] == "pending":
            n["queries_pending"] += cnt
    for a in attr:
        if a.get("resolved") and _classify_feedback(a.get("result"))["reply"]:
            _node(a.get("tree_node_id") or "")["replies"] += 1
    for n in nodes.values():
        n["reply_rate"] = round(n["replies"] / n["sent"], 4) if n["sent"] else 0.0

    order = ["industry", "ecosystem", "geo"]
    prefixes = [p for p in order if any(n["prefix"] == p for n in nodes.values())]
    prefixes += sorted({n["prefix"] for n in nodes.values()} - set(order))
    group_labels = {"industry": "行业树", "ecosystem": "生态树", "geo": "地域树"}
    groups = []
    for p in prefixes:
        items = [n for n in nodes.values() if n["prefix"] == p]
        items.sort(key=lambda x: (-x["total"], -x["queries_pending"], x["tree_node_id"]))
        groups.append({"prefix": p, "label": group_labels.get(p, p),
                       "node_count": len(items), "nodes": items})
    return {"generated_at": datetime.now().isoformat(timespec="seconds"),
            "groups": groups, "nodes": list(nodes.values()),
            "sources": sources_data, "channels": channels}


# ─────────────────────────── 获客树知识图谱（v3.2，只读） ───────────────────────────
TRUNK_ORDER = ("industry", "ecosystem", "geo", "signal", "card", "websearch", "sandbox")
TRUNK_LABELS = {"industry": "行业树", "ecosystem": "生态树", "geo": "地域树", "signal": "信号源",
                "card": "历史卡片", "websearch": "网页搜索", "sandbox": "活水沙盒"}
GRAPH_STATUS_LABELS = {"core": "高良率主力", "active": "活跃现货", "stopped": "已止损",
                       "sandbox": "活水沙盒", "pending_approval": "活水待审批"}


def _graph_status(node, override=""):
    """节点状态自动推演：sandbox/pending_approval 预留（sources.json status 或 sandbox 树）；
    stopped=已跑词但 0 交付/0 已发/无待跑词且存活<=1；core=有稳定存活终端且有产出；其余 active。"""
    ov = (override or "").strip().lower()
    if ov in ("sandbox", "pending_approval", "stopped"):
        return ov
    if node.get("trunk") == "sandbox" or str(node.get("id") or "").startswith("sandbox/"):
        return "sandbox"
    if (node.get("delivered", 0) == 0 and node.get("sent", 0) == 0
            and node.get("pending_queries", 0) == 0 and node.get("live", 0) <= 1
            and node.get("total", 0) > 0):
        return "stopped"
    if (node.get("delivered", 0) >= 2 or node.get("sent", 0) >= 2) and node.get("live", 0) >= 3:
        return "core"
    return "active"


def _empty_living_water():
    return {"status": "reserved", "batches": [], "events": []}


@app.get("/api/tree-graph")
def api_tree_graph():
    """三层结构（root → trunks → leaves）：漏斗统计 + 节点 queries[] + 活水预留槽位（阶段 3 直接填充）。"""
    con = get_conn(DB)
    try:
        cand_rows = con.execute("""
            SELECT COALESCE(tree_node_id,'') AS tid, COUNT(*) AS total,
                   SUM(CASE WHEN status NOT IN ('rejected','parked_qdd') THEN 1 ELSE 0 END) AS live,
                   SUM(CASE WHEN status NOT IN ('rejected','parked_qdd')
                         AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>''
                         AND COALESCE(verified_email,'')<>''
                         AND verify_status IN ('valid','safe','role_account')
                         AND COALESCE(sent_on,'')='' AND COALESCE(delivered_on,'')='' THEN 1 ELSE 0 END) AS in_stock,
                   SUM(CASE WHEN COALESCE(delivered_on,'')<>'' THEN 1 ELSE 0 END) AS delivered,
                   SUM(CASE WHEN COALESCE(sent_on,'')<>'' THEN 1 ELSE 0 END) AS sent
            FROM candidates GROUP BY 1""").fetchall()
        q_rows = con.execute(
            "SELECT id, COALESCE(tree_node_id,'') AS tid, COALESCE(bucket_hint,'') AS bucket_hint, "
            "query, status, COALESCE(found_cnt,0) AS found_cnt, used_on FROM query_queue ORDER BY id").fetchall()
        attr = feedback_attribution(con)
        lw_batches, lw_events = living_water.graph_data(con)
    finally:
        con.close()
    try:
        sources_data = json.loads(Path(SOURCES_FILE).read_text(encoding="utf-8")) if Path(SOURCES_FILE).is_file() else {}
    except Exception:  # noqa: BLE001
        sources_data = {}
    src_rows = [s for s in (sources_data.get("sources") or []) if isinstance(s, dict) and s.get("tree") and s.get("node")]
    name_by_tid, status_override, declared = {}, {}, set()
    for s in src_rows:
        tid = "%s/%s" % (s["tree"], s["node"])
        declared.add(tid)
        if s.get("name"):
            name_by_tid[tid] = s["name"]
        ov = str(s.get("status") or "").strip().lower()
        if ov in ("sandbox", "pending_approval"):
            status_override[tid] = ov
        elif s.get("tree") == "sandbox":
            status_override[tid] = "sandbox"

    nodes = {}

    def _node(tid):
        if tid not in nodes:
            trunk = tid.split("/")[0] if "/" in tid else (tid or "unknown")
            label = name_by_tid.get(tid) or (tid.split("/", 1)[1] if "/" in tid else tid) or "（未分类）"
            nodes[tid] = {"id": tid, "tree_node_id": tid, "trunk": trunk, "label": label,
                          "total": 0, "live": 0, "in_stock": 0, "delivered": 0, "sent": 0,
                          "replied": 0, "pending_queries": 0, "done_queries": 0}
        return nodes[tid]

    for tid in declared:
        _node(tid)
    for r in cand_rows:
        n = _node(r["tid"] or "")
        n["total"] = int(r["total"] or 0)
        n["live"] = int(r["live"] or 0)
        n["in_stock"] = int(r["in_stock"] or 0)
        n["delivered"] = int(r["delivered"] or 0)
        n["sent"] = int(r["sent"] or 0)
    queries_by_tid = {}
    for r in q_rows:
        n = _node(r["tid"] or "")
        q = {"id": r["id"], "query": r["query"] or "", "bucket_hint": r["bucket_hint"] or "",
             "status": r["status"] or "", "found_cnt": int(r["found_cnt"] or 0),
             "used_on": r["used_on"] or ""}
        queries_by_tid.setdefault(n["id"], []).append(q)
        if q["status"] == "pending":
            n["pending_queries"] += 1
        elif q["status"] == "done":
            n["done_queries"] += 1
    for a in attr:
        if a.get("resolved") and _classify_feedback(a.get("result"))["reply"]:
            _node(a.get("tree_node_id") or "")["replied"] += 1
    # ── 活水 v3.3：节点真实 living_water + 新沙盒节点挂到 parent_tree_node_id 树干下 ──
    lw_by_tid, lw_ev_by_tid = {}, {}
    for _b in lw_batches:
        _keys = {str(_b.get("target_tree_node_id") or "").strip(),
                 str(_b.get("parent_tree_node_id") or "").strip()}
        for _k in _keys:
            if _k:
                lw_by_tid.setdefault(_k, []).append(_b)
    for _e in lw_events:
        lw_ev_by_tid.setdefault(_e.get("tree_node_id") or "", []).append(_e)
    # 父节点也带出挂靠子批次的事件时间线（去重，不重复塞同一事件）
    for _tid, _bs in lw_by_tid.items():
        _bids = {_b.get("id") for _b in _bs}
        _evs = lw_ev_by_tid.setdefault(_tid, [])
        _seen = {x.get("id") for x in _evs}
        for _e in lw_events:
            if _e.get("batch_id") in _bids and _e.get("id") not in _seen:
                _evs.append(_e)
                _seen.add(_e.get("id"))
    _lw_batch_keys = ("id", "code", "mode", "status", "trigger_type", "target_tree_node_id",
                      "parent_tree_node_id", "bucket_hint", "hypothesis", "decision_note",
                      "created_at", "approved_at", "evaluated_at", "updated_at", "seed_candidate_ids")

    def _lw_batch_view(b):
        return {k: b.get(k) for k in _lw_batch_keys}

    def _lw_node_payload(tid):
        bs = sorted(lw_by_tid.get(tid) or [], key=lambda x: -int(x.get("id") or 0))
        evs = lw_ev_by_tid.get(tid) or []
        if not bs and not evs:
            return _empty_living_water()
        sts = [(b.get("status") or "").lower() for b in bs]
        if any(x == "proposed" for x in sts):
            agg = "pending_approval"
        elif any(x in ("approved", "running") for x in sts):
            agg = "running"
        elif any(x == "promoted" for x in sts):
            agg = "promoted"
        elif any(x == "evaluated" for x in sts):
            agg = "evaluated"
        elif sts and all(x == "stopped" for x in sts):
            agg = "stopped"
        else:
            agg = "idle"
        return {"status": agg, "batches": [_lw_batch_view(b) for b in bs],
                "events": [{"id": e.get("id"), "batch_id": e.get("batch_id"), "query_id": e.get("query_id"),
                            "stage": e.get("stage"), "note": e.get("note"), "actor": e.get("actor"),
                            "created_at": e.get("created_at"), "metric": e.get("metric") or {}}
                           for e in evs]}

    for _b in lw_batches:
        if (_b.get("mode") or "") != "sandbox":
            continue
        _bst = (_b.get("status") or "").lower()
        _tid = (_b.get("target_tree_node_id") or "").strip()
        if not _tid or _bst not in ("proposed", "approved", "running", "stopped", "evaluated", "promoted"):
            continue
        _parent = (_b.get("parent_tree_node_id") or "").strip()
        if "/" in _parent:
            _trunk = _parent.split("/")[0]
        elif _parent:
            _trunk = _parent
        else:
            _trunk = _tid.split("/")[0] if "/" in _tid else "sandbox"
        _sn = _node(_tid)
        _sn["trunk"] = _trunk
        _sn["synthetic"] = True
        _leaf_default = _tid.split("/", 1)[1] if "/" in _tid else _tid
        if not _sn.get("label") or _sn.get("label") == _leaf_default:
            _hyp = (_b.get("hypothesis") or "").strip()
            _sn["label"] = "活水·" + (_hyp[:20] if _hyp else (_b.get("code") or _tid))
        if _bst == "proposed":
            status_override[_tid] = "pending_approval"
        elif _bst == "stopped":
            status_override[_tid] = "stopped"
        else:
            status_override[_tid] = "sandbox"

    for n in nodes.values():
        n["yield_rate"] = round(n["replied"] / n["sent"], 4) if n["sent"] else 0.0
        n["status"] = _graph_status(n, status_override.get(n["id"], ""))
        n["queries"] = queries_by_tid.get(n["id"], [])
        n["living_water"] = _lw_node_payload(n["id"])

    all_nodes = list(nodes.values())
    trunks_seen = {n["trunk"] for n in all_nodes}
    order = [p for p in TRUNK_ORDER if p in trunks_seen] + sorted(trunks_seen - set(TRUNK_ORDER))
    trunks = []
    for p in order:
        leaves = [n for n in all_nodes if n["trunk"] == p]
        leaves.sort(key=lambda x: (-x["total"], -x["live"], x["id"]))
        trunks.append({
            "id": p, "prefix": p, "label": TRUNK_LABELS.get(p, p), "node_count": len(leaves),
            "stats": {k: sum(x[k] for x in leaves) for k in
                      ("total", "live", "in_stock", "delivered", "sent", "replied",
                       "pending_queries", "done_queries")},
            "leaves": leaves,
        })
    root_stats = {k: sum(t["stats"][k] for t in trunks) for k in
                  ("total", "live", "in_stock", "delivered", "sent", "replied", "pending_queries", "done_queries")}
    by_status = {k: 0 for k in GRAPH_STATUS_LABELS}
    for n in all_nodes:
        by_status[n["status"]] = by_status.get(n["status"], 0) + 1
    if lw_batches:
        lw_top = {"status": "active", "pending_count": sum(1 for b in lw_batches if (b.get("status") or "").lower() == "proposed"),
                  "batches": [_lw_batch_view(b) for b in lw_batches],
                  "events": [{"id": e.get("id"), "batch_id": e.get("batch_id"), "tree_node_id": e.get("tree_node_id"),
                              "query_id": e.get("query_id"), "stage": e.get("stage"), "note": e.get("note"),
                              "actor": e.get("actor"), "created_at": e.get("created_at"),
                              "metric": e.get("metric") or {}} for e in lw_events]}
    else:
        lw_top = {"status": "reserved", "batches": [], "events": []}
    return {"generated_at": datetime.now().isoformat(timespec="seconds"),
            "root": {"id": "root", "label": "尖兵获客", **root_stats},
            "trunks": trunks, "nodes": all_nodes,
            "status_labels": GRAPH_STATUS_LABELS, "stats": {"leaf_count": len(all_nodes), "by_status": by_status},
            "living_water": lw_top}


# ─────────────────────────── 线索与背调 ───────────────────────────
_STAGE_WHERE = {
    "all": None,
    "terminal_stock": ("status NOT IN ('rejected','parked_qdd') AND bucket='terminal' "
                       "AND COALESCE(sent_on,'')='' AND COALESCE(delivered_on,'')='' "
                       "AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>'' "
                       "AND COALESCE(verified_email,'')<>'' AND verify_status IN ('valid','safe','role_account')"),
    "channel_stock": ("status NOT IN ('rejected','parked_qdd') AND bucket='channel_parked' "
                      "AND COALESCE(sent_on,'')='' AND COALESCE(delivered_on,'')='' "
                      "AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>'' "
                      "AND COALESCE(verified_email,'')<>'' AND verify_status IN ('valid','safe','role_account')"),
    "raw": "COALESCE(f_what,'')='' AND status NOT IN ('rejected','parked_qdd')",
    "parked_qdd": "status='parked_qdd'",
    "sent": "COALESCE(sent_on,'')<>''",
    "delivered": "COALESCE(delivered_on,'')<>''",
}

CANDIDATE_PATCH_FIELDS = ("f_what", "f_pain", "f_hook", "f_caution", "f_timing", "f_supplier",
                          "f_contact", "f_contact_title", "bucket", "status", "location", "note",
                          "name", "prio_override")

# 人工出卡优先级：空串 = 清回自动计算（daily_card.priority_of）；P0 = 出卡置顶插队
PRIO_OVERRIDE_VALUES = ("", "P0", "P1", "P2", "P3", "P4")

# 列表列须覆盖 daily_card.priority_of() 读取的字段（emails / hunter_* / prio_override）
_CANDIDATE_LIST_COLS = ("id, name, company, domain, website, location, bucket, status, verify_status, "
                        "verified_email, emails, email_status, email_type, tree_node_id, sent_on, delivered_on, "
                        "score, servo_hits, hunter_name, hunter_position, f_what, f_pain, f_hook, f_caution, "
                        "f_timing, f_supplier, f_contact, f_contact_title, note, prio_override, source, found_on")


def _escape_like(s):
    return str(s).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@app.get("/api/candidates")
def api_candidates(stage: str = "all", bucket: Optional[str] = None, status: Optional[str] = None,
                   tree_node_id: Optional[str] = None, verify_status: Optional[str] = None,
                   country: Optional[str] = None, q: Optional[str] = None,
                   page: int = Query(1), page_size: int = Query(50)):
    if stage not in _STAGE_WHERE:
        raise HTTPException(400, detail="未知 stage=%r（可选：%s）" % (stage, ", ".join(_STAGE_WHERE)))
    page = max(1, int(page))
    page_size = max(1, min(int(page_size), 200))
    where, args = [], []
    if _STAGE_WHERE[stage]:
        where.append("(" + _STAGE_WHERE[stage] + ")")
    for col, val in (("bucket", bucket), ("status", status), ("tree_node_id", tree_node_id),
                     ("verify_status", verify_status)):
        if val is not None and str(val) != "":
            where.append("%s = ?" % col)
            args.append(val)
    if country:
        where.append("COALESCE(location,'') LIKE ? ESCAPE '\\'")
        args.append("%" + _escape_like(country) + "%")
    if q:
        like = "%" + _escape_like(q) + "%"
        where.append("(" + " OR ".join("COALESCE(%s,'') LIKE ? ESCAPE '\\'" % c for c in
                                       ("name", "company", "domain", "website", "f_what", "verified_email", "note")) + ")")
        args += [like] * 7
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    con = get_conn(DB)
    try:
        total = con.execute("SELECT COUNT(*) FROM candidates" + clause, args).fetchone()[0]
        rows = con.execute("SELECT " + _CANDIDATE_LIST_COLS + " FROM candidates" + clause +
                           " ORDER BY COALESCE(score,0) DESC, id DESC LIMIT ? OFFSET ?",
                           args + [page_size, (page - 1) * page_size]).fetchall()
        countries = [r[0] for r in con.execute(
            "SELECT DISTINCT location FROM candidates WHERE TRIM(COALESCE(location,''))<>'' ORDER BY 1").fetchall()]
    finally:
        con.close()
    items = []
    for r in rows:
        item = dict(r)
        item["prio_override"] = item.get("prio_override") or ""
        item["priority"] = daily_card.priority_of(r)
        items.append(item)
    return {"total": total, "page": page, "page_size": page_size, "countries": countries,
            "items": items}


def _candidate_lineage(con, candidate_id):
    """candidate_nodes.query_id → query_queue.batch_id → living_water_batches.code（若来自活水）。"""
    out = {"query_ids": [], "queries": [], "living_water_batches": []}
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "candidate_nodes" not in tables:
            return out
        qq_cols = {r[1] for r in con.execute("PRAGMA table_info(query_queue)")} if "query_queue" in tables else set()
        has_batch = "batch_id" in qq_cols and "living_water_batches" in tables
        has_origin = "origin" in qq_cols
        sql = ("SELECT cn.query_id, cn.tree_node_id, q.query AS query_text, q.status AS query_status, "
               + ("q.batch_id AS batch_id, " if "batch_id" in qq_cols else "NULL AS batch_id, ")
               + ("COALESCE(q.origin,'manual') AS origin, " if has_origin else "'manual' AS origin, ")
               + ("b.code AS batch_code, b.mode AS batch_mode, b.status AS batch_status " if has_batch else
                  "NULL AS batch_code, NULL AS batch_mode, NULL AS batch_status ")
               + "FROM candidate_nodes cn LEFT JOIN query_queue q ON q.id = cn.query_id "
               + ("LEFT JOIN living_water_batches b ON b.id = q.batch_id " if has_batch else "")
               + "WHERE cn.candidate_id=? ORDER BY cn.query_id, cn.tree_node_id")
        rows = [dict(r) for r in con.execute(sql, (candidate_id,)).fetchall()]
    except sqlite3.Error:
        return out
    seen_q = []
    batches = []
    for r in rows:
        qid = r.get("query_id")
        if qid is not None and qid not in seen_q:
            seen_q.append(qid)
        if r.get("batch_code") and r["batch_code"] not in [x["code"] for x in batches]:
            batches.append({"code": r["batch_code"], "mode": r.get("batch_mode") or "",
                            "status": r.get("batch_status") or "", "batch_id": r.get("batch_id")})
        if qid is not None:
            out["queries"].append({"query_id": qid, "tree_node_id": r.get("tree_node_id") or "",
                                   "query": r.get("query_text") or "", "status": r.get("query_status") or "",
                                   "origin": r.get("origin") or "manual",
                                   "batch_id": r.get("batch_id"), "batch_code": r.get("batch_code") or ""})
    out["query_ids"] = seen_q
    out["living_water_batches"] = batches
    return out


@app.get("/api/candidates/{candidate_id}")
def api_candidate_detail(candidate_id: int):
    con = get_conn(DB)
    try:
        row = con.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        if not row:
            raise HTTPException(404, detail="线索不存在：id=%s" % candidate_id)
        cand = dict(row)
        cand["prio_override"] = cand.get("prio_override") or ""
        cand["priority"] = daily_card.priority_of(row)
        drafts = [dict(r) for r in con.execute(
            "SELECT id, candidate_id, recipient_email, route_persona, angle, hook_source, hook_type, "
            "sku_price_tag, gate_tag, subject, body, qa_passed, qa_errors, card_date, imap_pushed_on, "
            "status, created_at FROM outreach_drafts WHERE candidate_id=? ORDER BY id DESC",
            (candidate_id,)).fetchall()]
        lineage = _candidate_lineage(con, candidate_id)
    finally:
        con.close()
    return {"candidate": cand, "drafts": drafts, "lineage": lineage}


@app.patch("/api/candidates/{candidate_id}")
def api_patch_candidate(candidate_id: int, payload: dict = Body(...)):
    if not isinstance(payload, dict) or not payload:
        raise HTTPException(400, detail="请求体必须是非空 JSON 对象")
    unknown = sorted(set(payload) - set(CANDIDATE_PATCH_FIELDS))
    if unknown:
        raise HTTPException(400, detail="不允许修改字段：%s（白名单：%s）" %
                            (", ".join(unknown), ", ".join(CANDIDATE_PATCH_FIELDS)))
    con = get_conn(DB)
    try:
        row = con.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        if not row:
            raise HTTPException(404, detail="线索不存在：id=%s" % candidate_id)
        old = dict(row)
        updates, logs = {}, []
        for k, v in payload.items():
            if v is not None and not isinstance(v, str):
                raise HTTPException(400, detail="字段 %s 必须是字符串或 null" % k)
            new_val = "" if v is None else v
            if k == "prio_override":
                new_val = new_val.strip()
                if new_val not in PRIO_OVERRIDE_VALUES:
                    raise HTTPException(400, detail="prio_override 只允许 %s（空串=自动计算）" %
                                        " / ".join(repr(x) for x in PRIO_OVERRIDE_VALUES))
            elif k == "name":
                new_val = new_val.strip()
                if not new_val:
                    raise HTTPException(400, detail="name 不能为空（去首尾空格后）")
            old_val = old.get(k)
            old_s = "" if old_val is None else str(old_val)
            if old_s != new_val:
                updates[k] = new_val
                logs.append((k, old_s, new_val))
        if updates:
            sets = ", ".join("%s=?" % k for k in updates)
            con.execute("UPDATE candidates SET %s WHERE id=?" % sets, list(updates.values()) + [candidate_id])
            con.commit()
    finally:
        con.close()
    company = old.get("company") or old.get("name") or ""
    for k, ov, nv in logs:
        wb_activity.log_activity("candidate", candidate_id, "updated", company=company,
                                 field=k, old_val=ov, new_val=nv, path=ACTIVITY_FILE)
    return {"ok": True, "candidate_id": candidate_id, "updated": sorted(updates),
            "activity_logged": len(logs)}


# ─────────────────────────── 开发信草稿 ───────────────────────────
@app.get("/api/drafts")
def api_drafts(date_str: Optional[str] = Query(None, alias="date")):
    if date_str:
        date_str = _validate_date_str(date_str, "date")
    con = get_conn(DB)
    try:
        dates = [r[0] for r in con.execute(
            "SELECT DISTINCT card_date FROM outreach_drafts WHERE card_date IS NOT NULL AND card_date<>'' "
            "ORDER BY card_date DESC").fetchall()]
        sel = date_str or (dates[0] if dates else None)
        drafts_out = []
        if sel:
            rows = con.execute("""
                SELECT d.*, c.company AS c_company, c.name AS c_name, c.location AS c_location,
                       c.verified_email AS c_verified_email, c.email_status AS c_email_status,
                       c.verify_status AS c_verify_status, c.sent_on AS c_sent_on,
                       c.delivered_on AS c_delivered_on, c.tree_node_id AS c_tree_node_id,
                       c.bucket AS c_bucket, c.f_what, c.f_pain, c.f_hook, c.f_caution,
                       c.f_timing, c.f_supplier
                FROM outreach_drafts d LEFT JOIN candidates c ON c.id = d.candidate_id
                WHERE d.card_date=? ORDER BY d.id""", (sel,)).fetchall()
            drafts_json = _load_drafts_json(sel) or []
            by_cid = {d.get("candidate_id"): d for d in drafts_json if isinstance(d, dict)}
            todo = {}
            tp = _todo_json_path(sel)
            if tp.is_file():
                try:
                    todo = json.loads(tp.read_text(encoding="utf-8"))
                except Exception:
                    todo = {}
            todo_by_cid = {t.get("candidate_id"): t for t in (todo.get("drafts") or [])}
            for r in rows:
                j = by_cid.get(r["candidate_id"]) or {}
                t = todo_by_cid.get(r["candidate_id"]) or {}
                drafts_out.append({
                    "id": r["id"], "candidate_id": r["candidate_id"], "card_date": r["card_date"],
                    "recipient_email": r["recipient_email"] or "",
                    "route_persona": t.get("route_persona") or r["route_persona"] or "",
                    "route_label": t.get("route_label") or "",
                    "angle": t.get("angle") or r["angle"] or "", "hook_source": r["hook_source"] or "",
                    "hook_type": j.get("hook_type", r["hook_type"] or ""),
                    "sku_price_tag": j.get("sku_price_tag", r["sku_price_tag"] or ""),
                    "gate_tag": j.get("gate_tag", r["gate_tag"] or ""),
                    "subject": j.get("subject", r["subject"] or ""),
                    "body": j.get("body", r["body"] or ""),
                    "qa_passed": bool(r["qa_passed"]), "qa_errors": r["qa_errors"] or "",
                    "imap_pushed_on": r["imap_pushed_on"] or "", "status": r["status"] or "",
                    "company": t.get("company") or r["c_company"] or r["c_name"] or "",
                    "country": t.get("country") or r["c_location"] or "",
                    "recipient_name": t.get("recipient_name") or "",
                    "recipient_title": t.get("recipient_title") or "",
                    "allowed_skus": t.get("allowed_skus") or [],
                    "max_words": t.get("max_words"),
                    "needs_referral_cta": bool(t.get("needs_referral_cta")),
                    "require_private_label": bool(j.get("require_private_label", True)),
                    "context": t.get("context") or {},
                    "f_what": r["f_what"] or "", "f_pain": r["f_pain"] or "",
                    "f_hook": r["f_hook"] or "", "f_caution": r["f_caution"] or "",
                    "f_timing": r["f_timing"] or "", "f_supplier": r["f_supplier"] or "",
                    "email_status": r["c_email_status"] or "",
                    "verify_status": r["c_verify_status"] or "",
                    "sent_on": r["c_sent_on"] or "",
                    "tree_node_id": r["c_tree_node_id"] or "",
                    "bucket": r["c_bucket"] or "",
                    "has_local_edits": any(
                        str(j.get(k, r[k] or "") or "") != str(r[k] or "")
                        for k in ("subject", "body", "hook_type", "sku_price_tag", "gate_tag")),
                })
    finally:
        con.close()
    return {"dates": dates, "card_date": sel, "count": len(drafts_out), "drafts": drafts_out}


def _draft_qa_warnings(subject, body):
    """v3.4 软兼容透传 B 线 outreach_push.qa_warnings(subject, body)：未合入/异常时返回 []。"""
    fn = getattr(outreach_push, "qa_warnings", None)
    if not callable(fn):
        return []
    try:
        out = fn(subject or "", body or "")
    except Exception:  # noqa: BLE001
        return []
    if out is None:
        return []
    if isinstance(out, str):
        return [out.strip()] if out.strip() else []
    if isinstance(out, (list, tuple, set)):
        return [str(x).strip() for x in out if str(x).strip()]
    return [str(out).strip()] if str(out).strip() else []


@app.post("/api/drafts/{draft_id}/qa")
def api_draft_qa(draft_id: int, payload: dict = Body(...)):
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    con = get_conn(DB)
    try:
        row = con.execute("SELECT * FROM outreach_drafts WHERE id=?", (draft_id,)).fetchone()
        if not row:
            raise HTTPException(404, detail="草稿不存在：id=%s" % draft_id)
        ctx = _draft_context(con, row)
    finally:
        con.close()
    base = {"subject": ctx["row"].get("subject") or "", "body": ctx["row"].get("body") or "",
            "hook_type": ctx["row"].get("hook_type") or "", "sku_price_tag": ctx["row"].get("sku_price_tag") or "",
            "gate_tag": ctx["row"].get("gate_tag") or "", "rationale": ""}
    if isinstance(ctx["entry"], dict):
        for k in ("subject", "body", "hook_type", "sku_price_tag", "gate_tag"):
            if k in ctx["entry"]:
                base[k] = ctx["entry"][k] or ""
    for k in ("subject", "body", "hook_type", "sku_price_tag", "gate_tag"):
        if k in payload and payload[k] is not None:
            base[k] = str(payload[k])
    result, errors = ai_draft._validate(base, candidate_id=ctx["candidate_id"], card_date=ctx["card_date"],
                                        todo_item=ctx["todo_item"], draft=ctx["draft_rule"],
                                        products_by_id=_products_by_id(), batch=ctx["batch"])
    words = len(outreach_push.content_of(result["body"]).split())
    warnings = _draft_qa_warnings(result.get("subject") or "", result.get("body") or "")
    return {"passed": not errors, "qa_errors": errors, "warnings": warnings, "words": words,
            "word_limit": ai_draft._word_limit(ctx["todo_item"], ctx["todo_item"].get("route_persona") or ""),
            "card_date": ctx["card_date"]}


def _payload_text(payload, key, fallback, strip=True):
    """取写接口的文本字段：缺省或显式 null → 用 fallback；非字符串 → 400（杜绝 str(None)=='None'）。"""
    v = payload.get(key)
    if v is None:
        v = fallback
    if not isinstance(v, str):
        raise HTTPException(400, detail="字段 %s 必须是字符串或 null" % key)
    return v.strip() if strip else v


@app.put("/api/drafts/{draft_id}")
def api_draft_save(draft_id: int, payload: dict = Body(...)):
    """仅保存草稿（不推 IMAP）：5 项校验通过才写 _outreach_drafts_<date>.json 与 outreach_drafts。"""
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    con = get_conn(DB)
    try:
        row = con.execute("SELECT * FROM outreach_drafts WHERE id=?", (draft_id,)).fetchone()
        if not row:
            raise HTTPException(404, detail="草稿不存在：id=%s" % draft_id)
        # 先 stat 再读 JSON：若旧 cron 在读后改了文件，后续 mtime 校验才能发现（与 save-and-repush 一致）
        json_before = _mtime_ns(_drafts_json_path(row["card_date"] or ""))
        ctx = _draft_context(con, row)
    finally:
        con.close()
    entry = ctx["entry"] or {}
    rowd = ctx["row"]
    old_subject = str(entry.get("subject") or rowd.get("subject") or "")
    raw = {
        "subject": _payload_text(payload, "subject", old_subject),
        "body": _payload_text(payload, "body", entry.get("body") or rowd.get("body") or "", strip=False),
        "hook_type": _payload_text(payload, "hook_type", entry.get("hook_type") or rowd.get("hook_type") or ""),
        "sku_price_tag": _payload_text(payload, "sku_price_tag",
                                       entry.get("sku_price_tag") or rowd.get("sku_price_tag") or ""),
        "gate_tag": _payload_text(payload, "gate_tag", entry.get("gate_tag") or rowd.get("gate_tag") or ""),
        "rationale": "",
    }
    result, errors = ai_draft._validate(raw, candidate_id=ctx["candidate_id"], card_date=ctx["card_date"],
                                        todo_item=ctx["todo_item"], draft=ctx["draft_rule"],
                                        products_by_id=_products_by_id(), batch=ctx["batch"],
                                        instruction=str(payload.get("instruction") or ""))
    if errors:
        raise HTTPException(400, detail={"message": "后端校验未通过，草稿未保存", "errors": errors})
    if ctx["drafts_json"] is not None:
        drafts_data = ctx["drafts_json"]
    else:
        con = get_conn(DB)
        try:
            drafts_data = _drafts_from_db(con, ctx["card_date"])
        finally:
            con.close()
    new_entry = dict(ctx["entry"]) if ctx["entry"] else _entry_from_row(ctx["row"], ctx["todo_item"])
    new_entry.update({"candidate_id": ctx["candidate_id"],
                      "recipient_email": new_entry.get("recipient_email") or ctx["row"].get("recipient_email") or "",
                      "route_persona": ctx["todo_item"].get("route_persona") or new_entry.get("route_persona") or "",
                      "angle": ctx["todo_item"].get("angle") or new_entry.get("angle") or "",
                      "hook_type": result["hook_type"], "sku_price_tag": result["sku_price_tag"],
                      "gate_tag": result["gate_tag"], "subject": result["subject"], "body": result["body"]})
    new_drafts = [new_entry if (isinstance(d, dict) and d.get("candidate_id") == ctx["candidate_id"]) else d
                  for d in drafts_data]
    if not any(isinstance(d, dict) and d.get("candidate_id") == ctx["candidate_id"] for d in drafts_data):
        new_drafts.append(new_entry)
    try:
        _atomic_write_text(_drafts_json_path(ctx["card_date"]),
                           json.dumps(new_drafts, ensure_ascii=False, indent=1) + "\n", json_before,
                           lock_path=OUT_DIR / (".draft-save-%s.lock" % ctx["card_date"]))
    except MtimeConflict as e:
        raise HTTPException(409, detail={"message": str(e), "schedule_note": SCHEDULE_NOTE})
    # 注：outreach_drafts 表保留「上次推送状态」（旧主题用于覆推时匹配 IMAP 旧草稿），
    # 这里只落 JSON 工作副本；正式推草稿箱时由 save-and-repush 统一更新 DB。
    words = len(outreach_push.content_of(result["body"]).split())
    if old_subject != result["subject"]:
        wb_activity.log_activity("draft", draft_id, "saved", company=ctx["todo_item"].get("company") or "",
                                 field="subject", old_val=old_subject, new_val=result["subject"],
                                 path=ACTIVITY_FILE)
    else:
        wb_activity.log_activity("draft", draft_id, "saved", company=ctx["todo_item"].get("company") or "",
                                 field="draft",
                                 new_val="hook=%s sku=%s words=%d" % (result["hook_type"], result["sku_price_tag"], words),
                                 path=ACTIVITY_FILE)
    return {"ok": True, "draft_id": draft_id, "subject": result["subject"], "hook_type": result["hook_type"],
            "sku_price_tag": result["sku_price_tag"], "gate_tag": result["gate_tag"],
            "qa_passed": True, "qa_errors": [], "words": words, "schedule_note": SCHEDULE_NOTE}


@app.post("/api/drafts/{draft_id}/ai-rewrite")
def api_draft_ai_rewrite(draft_id: int, payload: dict = Body(default={})):
    """同步 def → Starlette 自动丢线程池；等待模型期间不持有 DB 写事务。"""
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    con = get_conn(DB)
    try:
        row = con.execute("SELECT id, candidate_id, card_date FROM outreach_drafts WHERE id=?",
                          (draft_id,)).fetchone()
    finally:
        con.close()
    if not row:
        raise HTTPException(404, detail="草稿不存在：id=%s" % draft_id)
    instruction = str(payload.get("instruction") or payload.get("note") or "")
    try:
        res = ai_draft.rewrite_one(row["candidate_id"], row["card_date"], instruction, db_path=DB)
    except llm_client.LLMConfigError as e:
        raise HTTPException(400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(404, detail=str(e))
    except ValueError as e:
        raise HTTPException(400, detail=str(e))
    except llm_client.LLMError as e:
        raise HTTPException(502, detail=str(e))
    res["warnings"] = _draft_qa_warnings(res.get("subject") or "", res.get("body") or "")
    res["draft_id"] = draft_id
    res["schedule_note"] = SCHEDULE_NOTE
    return res


def _sheet_rows(todo, drafts_data, con, updated_cid, updated_draft_status):
    by_cid = {}
    for d in drafts_data:
        if isinstance(d, dict) and d.get("candidate_id") is not None:
            by_cid[d["candidate_id"]] = d
    rows = []
    for t in todo.get("drafts") or []:
        cid = t.get("candidate_id")
        d = by_cid.get(cid)
        if not d:
            rows.append(dict(company=t.get("company") or "", email=t.get("recipient_email") or "",
                             recipient_name=t.get("recipient_name") or "",
                             persona_label=t.get("route_label") or "", subject="", body="",
                             qa_status="未生成草稿", draft_status="-", attr_tags=""))
            continue
        if cid == updated_cid:
            qa_status, draft_status = "通过", updated_draft_status
        else:
            dbrow = con.execute("SELECT qa_passed, qa_errors, imap_pushed_on FROM outreach_drafts "
                                "WHERE candidate_id=? AND recipient_email=?",
                                (cid, d.get("recipient_email") or "")).fetchone()
            if dbrow and dbrow["imap_pushed_on"]:
                qa_status, draft_status = "通过", "已推草稿箱"
            elif dbrow and dbrow["qa_passed"]:
                qa_status, draft_status = "通过", "质检通过（未推）"
            elif dbrow:
                qa_status, draft_status = (dbrow["qa_errors"] or "质检未通过"), "质检未通过"
            else:
                qa_status, draft_status = "未落库", "-"
        subj, body = d.get("subject") or "", d.get("body") or ""
        warns = _draft_qa_warnings(subj, body)
        if warns and qa_status and not str(qa_status).startswith(("质检未通过", "未落库", "blocked")):
            fmt_fn = getattr(outreach_push, "_qa_status_with_warnings", None)
            if callable(fmt_fn):
                try:
                    qa_status = fmt_fn(qa_status, warns)
                except Exception:  # noqa: BLE001
                    fmt_fn = None
            if not callable(fmt_fn):
                qa_status = ("通过（疑似型号错配，人工复核）" if qa_status == "通过"
                             else "%s；疑似型号错配，人工复核" % qa_status)
        rows.append(dict(company=t.get("company") or "", email=d.get("recipient_email") or t.get("recipient_email") or "",
                         recipient_name=t.get("recipient_name") or "", persona_label=t.get("route_label") or "",
                         subject=subj, body=body,
                         qa_status=qa_status, qa_warning=bool(warns),
                         draft_status=draft_status, attr_tags=outreach_push.attr_tags_of(d)))
    for m in todo.get("blocked") or []:
        rows.append(dict(company=m.get("company") or "", email=m.get("recipient_email") or m.get("email") or "",
                         recipient_name="", persona_label="阻断（blocked）", subject="", body="",
                         qa_status="blocked：%s" % (m.get("reason") or ""), draft_status="未推", attr_tags=""))
    return rows


def _persist_repush(*, card_date, candidate_id, drafts_path, card_path, json_mtime, xlsx_mtime,
                    drafts_data, entry, todo, result, row, recipient_email, todo_item):
    """本地落盘：mtime 校验 → 原子写 JSON + 原子重建 xlsx → 更新 DB。任何失败抛异常（旧草稿不删）。"""
    new_entry = dict(entry)
    new_entry.update({
        "candidate_id": candidate_id, "recipient_email": recipient_email,
        "route_persona": todo_item.get("route_persona") or new_entry.get("route_persona") or row.get("route_persona") or "",
        "angle": todo_item.get("angle") or new_entry.get("angle") or row.get("angle") or "",
        "hook_source": new_entry.get("hook_source") or row.get("hook_source") or "",
        "hook_type": result["hook_type"], "sku_price_tag": result["sku_price_tag"],
        "gate_tag": result["gate_tag"], "subject": result["subject"], "body": result["body"],
    })
    new_drafts = [new_entry if (isinstance(d, dict) and d.get("candidate_id") == candidate_id) else d
                  for d in drafts_data]
    if not any(isinstance(d, dict) and d.get("candidate_id") == candidate_id for d in drafts_data):
        new_drafts.append(new_entry)

    lock_path = OUT_DIR / (".repush-%s.lock" % card_date)
    tmp_json = drafts_path.with_name(drafts_path.name + ".tmp.%d" % os.getpid())
    tmp_xlsx = card_path.with_name(card_path.name + ".tmp.%d.xlsx" % os.getpid())
    with file_lock(lock_path, timeout=15):
        _check_mtime(drafts_path, json_mtime)
        _check_mtime(card_path, xlsx_mtime)
        con = get_conn(DB)
        try:
            try:
                tmp_json.write_text(json.dumps(new_drafts, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
                shutil.copy2(card_path, tmp_xlsx)
                sheet_rows = _sheet_rows(todo, new_drafts, con, candidate_id, "已推草稿箱（安全覆推）")
                outreach_push.write_sheet(tmp_xlsx, sheet_rows)
                os.replace(tmp_json, drafts_path)
                os.replace(tmp_xlsx, card_path)
                now_iso = datetime.now().isoformat(timespec="seconds")
                d_for_db = {
                    "candidate_id": candidate_id,
                    "root_domain": todo_item.get("root_domain") or row.get("root_domain") or "",
                    "recipient_email": recipient_email,
                    "route_persona": new_entry.get("route_persona") or "",
                    "angle": new_entry.get("angle") or "",
                    "hook_source": new_entry.get("hook_source") or "",
                    "hook_type": result["hook_type"], "sku_price_tag": result["sku_price_tag"],
                    "gate_tag": result["gate_tag"], "subject": result["subject"], "body": result["body"],
                    "qa_errors": [], "card_date": card_date,
                }
                outreach_push.upsert_draft(con, d_for_db)
                con.execute("UPDATE outreach_drafts SET imap_pushed_on=?, status='pushed' "
                            "WHERE candidate_id=? AND recipient_email=?", (now_iso, candidate_id, recipient_email))
                con.commit()
            finally:
                con.close()
        finally:
            for tmp in (tmp_json, tmp_xlsx):
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass


@app.post("/api/drafts/{draft_id}/save-and-repush")
def api_save_and_repush(draft_id: int, payload: dict = Body(default={})):
    """安全覆推 6 步：校验 → backup+记旧 UID/Message-ID → 推新+读回 → 本地落盘 → 删旧 → activity。"""
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    con = get_conn(DB)
    try:
        row = con.execute("SELECT * FROM outreach_drafts WHERE id=?", (draft_id,)).fetchone()
        if not row:
            raise HTTPException(404, detail="草稿不存在：id=%s" % draft_id)
        row = dict(row)
        card_date = row.get("card_date") or ""
        candidate_id = row.get("candidate_id")
        if not card_date:
            raise HTTPException(400, detail="该草稿缺少 card_date，无法覆推")
        todo = _load_todo_file(card_date)
        todo_item = _find_todo_item(todo, candidate_id)
        drafts_path = _drafts_json_path(card_date)
        card_path = OUT_DIR / ("客户卡-%s.xlsx" % card_date)
        json_before = _mtime_ns(drafts_path)
        if json_before is None:
            raise HTTPException(404, detail="找不到草稿 JSON：%s" % drafts_path.name)
        xlsx_before = _mtime_ns(card_path)
        if xlsx_before is None:
            raise HTTPException(404, detail="找不到客户卡 xlsx：%s" % card_path.name)
        drafts_data = _load_drafts_json(card_date)
        if drafts_data is None:
            raise HTTPException(404, detail="找不到草稿 JSON：%s" % drafts_path.name)
        entry = next((d for d in drafts_data if isinstance(d, dict) and d.get("candidate_id") == candidate_id), None)
        if entry is None:
            entry = _entry_from_row(row, todo_item)
        batch = _batch_entries(drafts_data, con, card_date)
    finally:
        con.close()

    recipient_email = str(entry.get("recipient_email") or row.get("recipient_email") or "")
    if not recipient_email:
        raise HTTPException(400, detail="缺少收件人邮箱，无法覆推")
    old_subject = str(entry.get("subject") or row.get("subject") or "")
    old_pushed_subject = str(row.get("subject") or entry.get("subject") or "")
    raw = {
        "subject": _payload_text(payload, "subject", old_subject),
        "body": _payload_text(payload, "body", entry.get("body") or row.get("body") or "", strip=False),
        "hook_type": _payload_text(payload, "hook_type", entry.get("hook_type") or row.get("hook_type") or ""),
        "sku_price_tag": _payload_text(payload, "sku_price_tag",
                                       entry.get("sku_price_tag") or row.get("sku_price_tag") or ""),
        "gate_tag": _payload_text(payload, "gate_tag", entry.get("gate_tag") or row.get("gate_tag") or ""),
        "rationale": str(payload.get("rationale") or ""),
    }
    draft_rule = {"require_private_label": entry.get("require_private_label", True)}
    result, errors = ai_draft._validate(raw, candidate_id=candidate_id, card_date=card_date,
                                        todo_item=todo_item, draft=draft_rule,
                                        products_by_id=_products_by_id(), batch=batch,
                                        instruction=str(payload.get("instruction") or ""))
    if errors:
        raise HTTPException(400, detail={"message": "后端校验未通过，未推送、未改本地", "errors": errors})

    # ② 覆推前备份 + 记录旧 UID / Message-ID
    try:
        backup_path = _backup_before_repush()
    except Exception as e:
        raise HTTPException(500, detail="覆推前备份失败，已中止：%s" % e)

    old_drafts = []
    deleted_old = []
    delete_error = None
    new_mid = ""
    try:
        mb_session = mailbox.ImapSession(mailbox_id="default")
    except Exception as e:
        raise HTTPException(502, detail="连接邮箱草稿箱失败：%s；未推新稿、未改本地" % e)
    with mb_session as mb:
        try:
            old_drafts = mb.find_old_drafts(recipient_email=recipient_email, old_subject=old_pushed_subject)
        except Exception as e:
            raise HTTPException(502, detail="记录旧草稿 UID/Message-ID 失败，已中止（未推新稿、未改本地）：%s" % e)
        try:
            _check_mtime(drafts_path, json_before)
            _check_mtime(card_path, xlsx_before)
        except MtimeConflict as e:
            raise HTTPException(409, detail={"message": str(e) + "（未推新稿、未改本地）",
                                             "schedule_note": SCHEDULE_NOTE})
        raw_msg, new_mid = mailbox.build_message(mb.env, recipient_email, result["subject"], result["body"])
        try:
            mb.append(raw_msg)
        except Exception as e:
            raise HTTPException(502, detail="推送新草稿到草稿箱失败：%s；旧草稿未删、本地未改" % e)
        try:
            found = mb.find_by_message_id(new_mid)
        except Exception:
            found = None
        if not found:
            raise HTTPException(502, detail="新草稿推送后按 Message-ID 读回确认失败（%s）；旧草稿未删、本地未改" % new_mid)
        # ④ 本地落盘（mtime 校验 + 原子写 JSON + 重建 xlsx + 更新 DB）
        try:
            _persist_repush(card_date=card_date, candidate_id=candidate_id, drafts_path=drafts_path,
                            card_path=card_path, json_mtime=json_before, xlsx_mtime=xlsx_before,
                            drafts_data=drafts_data, entry=entry, todo=todo, result=result, row=row,
                            recipient_email=recipient_email, todo_item=todo_item)
        except MtimeConflict as e:
            raise HTTPException(409, detail={
                "message": "%s；新草稿已推入草稿箱，但旧草稿未删除、本地未改，请刷新后重试/人工清理" % e,
                "new_draft_pushed": True,
                "old_drafts_kept": [{"uid": d["uid"], "message_id": d["message_id"]} for d in old_drafts],
                "schedule_note": SCHEDULE_NOTE})
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(500, detail={
                "message": "新草稿已推入草稿箱并读回确认，但本地落盘失败：%s；旧草稿未删除，请人工处理" % e,
                "new_draft_pushed": True,
                "old_drafts_kept": [{"uid": d["uid"], "message_id": d["message_id"]} for d in old_drafts]})
        # ⑤ 本地全部成功后再删旧草稿
        try:
            if old_drafts:
                deleted_old = mb.delete([d["uid"] for d in old_drafts])
        except Exception as e:
            delete_error = str(e)

    # ⑥ 写 activity
    wb_activity.log_activity("draft", draft_id, "repushed", company=todo_item.get("company") or "",
                             field="subject", old_val=old_pushed_subject, new_val=result["subject"],
                             path=ACTIVITY_FILE)
    resp = {
        "ok": True, "draft_id": draft_id, "candidate_id": candidate_id, "card_date": card_date,
        "subject": result["subject"], "hook_type": result["hook_type"],
        "sku_price_tag": result["sku_price_tag"], "gate_tag": result["gate_tag"],
        "message_id": new_mid,
        "old_drafts": [{"uid": d["uid"], "message_id": d["message_id"]} for d in old_drafts],
        "deleted_old": deleted_old, "backup": str(backup_path),
        "schedule_note": SCHEDULE_NOTE,
    }
    if delete_error:
        resp["warning"] = ("新稿已推入草稿箱并落盘，但删除旧草稿失败（%s）；旧草稿保留，请人工清理（UID: %s）"
                           % (delete_error, ", ".join(d["uid"] for d in old_drafts)))
    return resp


def _backup_before_repush():
    from workbench.db import backup_db
    return backup_db("before-repush", db_path=DB, backup_dir=BACKUP_DIR)


def _ensure_reply_sync(con):
    """幂等确保 reply_events / imap_cursors / sent_message_id 列存在（首次变更前先 backup before-reply-sync）。"""
    return migrate_reply_sync(con, db_path=DB, backup_dir=BACKUP_DIR)


@app.post("/api/drafts/sync-sent")
def api_sync_sent():
    if not _REPLY_SYNC_MUTEX.acquire(blocking=False):
        raise HTTPException(409, detail="已有同步在运行（后台自动同步或另一次手动同步），请稍后重试")
    try:
        # 与后台调度器 / 外部 reply_sync_cron.py 共用跨进程文件锁，避免双开 IMAP
        try:
            with file_lock(OUT_DIR / ".reply_sync_cron.lock", timeout=1.0):
                return _api_sync_sent_body()
        except TimeoutError:
            raise HTTPException(409, detail="已有同步在运行（外部 cron 或另一工作进程），请稍后重试")
    finally:
        _REPLY_SYNC_MUTEX.release()


def _api_sync_sent_body():
    con = get_conn(DB)
    output = io.StringIO()
    try:
        _ensure_reply_sync(con)
        msgid_before = con.execute(
            "SELECT COUNT(*) FROM outreach_drafts WHERE COALESCE(sent_message_id,'')<>''").fetchone()[0]
        before = {(r["id"], r["sent_on"]) for r in con.execute(
            "SELECT id, sent_on FROM candidates WHERE COALESCE(sent_on,'')<>''").fetchall()}
        try:
            with contextlib.redirect_stdout(output):
                rc = mailbox.sync_sent(con, mailbox_id="default", days=30)
        except Exception as e:
            raise HTTPException(502, detail="同步已发箱失败：%s" % e)
        if rc not in (0, None):
            raise HTTPException(502, detail="同步已发箱返回失败（rc=%s）" % rc)
        after_rows = con.execute(
            "SELECT id, sent_on, COALESCE(NULLIF(company,''), name, '') AS company, verified_email "
            "FROM candidates WHERE COALESCE(sent_on,'')<>''").fetchall()
        newly = [{"candidate_id": r["id"], "company": r["company"] or "",
                  "email": r["verified_email"] or "", "sent_on": r["sent_on"]}
                 for r in after_rows if (r["id"], r["sent_on"]) not in before]
        msgid_after = con.execute(
            "SELECT COUNT(*) FROM outreach_drafts WHERE COALESCE(sent_message_id,'')<>''").fetchone()[0]
    finally:
        con.close()
    msgid_filled = msgid_after - msgid_before
    rec = wb_activity.log_activity(
        "draft", 0, "sync_sent", company="", field="synced",
        new_val="%d 家 %s | sent_message_id +%d" % (len(newly), ", ".join(x["email"] for x in newly[:3]), msgid_filled),
        path=ACTIVITY_FILE)
    return {"ok": True, "count": len(newly), "synced": newly, "output": output.getvalue(),
            "sent_message_id_filled": msgid_filled, "sent_message_id_total": msgid_after,
            "activity": rec, "schedule_note": SCHEDULE_NOTE}


_REPLY_RESULT_MAP = {"replied": "有回复", "referral": "有回复", "ooo": "OOO休假", "bounced": "退信",
                     "mailbox_moved": "邮箱迁移", "auto_ack": "自动回执"}
_REPLY_TYPES = ("replied", "referral", "ooo", "bounced", "mailbox_moved", "auto_ack")
_LEGACY_EVENT_INTENT = {"replied": "unclassified", "referral": "unclassified", "ooo": "system_ooo",
                        "bounced": "system_bounce", "auto_ack": "system_auto_ack",
                        "mailbox_moved": "contact_invalid"}
_REPLY_INTENT_FILTER_LABELS = set(getattr(reply_sync_tool, "INTENT_ALL_LABELS", ()))
_REPLY_ACTION_LABELS = ("urgent", "normal", "none")
_REPLY_GROUPS = ("urgent", "nurture", "risk", "system")
_HIGH_INTENT_LABELS = {"meeting", "positive", "question", "referral", "negotiation"}
_BUSINESS_INTENT_LABELS = set(reply_sync_tool.INTENT_BUSINESS_LABELS)


def _reply_effective_intent(ev):
    raw = str(ev.get("intent_label") or "").strip().lower()
    if raw in reply_sync_tool.INTENT_ALL_LABELS:
        return raw
    return _LEGACY_EVENT_INTENT.get(str(ev.get("event_type") or "").strip().lower(), "")


def _reply_effective_action(ev, intent=None):
    raw = str(ev.get("action_required") or "").strip().lower()
    if raw in _REPLY_ACTION_LABELS:
        return raw
    return reply_sync_tool.INTENT_ACTION.get(intent if intent is not None else _reply_effective_intent(ev), "")


def _reply_dict(r):
    d = dict(r)
    d["confirmed"] = bool(d.get("confirmed"))
    d["ignored"] = bool(d.get("ignored"))
    m = re.match(r"^\s*\[迁移目标:\s*([^\]]+)\]", str(d.get("snippet") or ""))
    d["migration_target"] = m.group(1).strip() if m else ""
    eff_intent = _reply_effective_intent(d)
    d["intent_label"] = eff_intent or str(d.get("intent_label") or "")
    d["action_required"] = _reply_effective_action(d, eff_intent)
    d["intent_group"] = reply_sync_tool.INTENT_GROUP.get(d["intent_label"], "")
    d["ai_summary"] = str(d.get("ai_summary") or "")
    d["ticket_id"] = str(d.get("ticket_id") or "")
    d["parent_reply_id"] = d.get("parent_reply_id")
    d["revisit_after"] = str(d.get("revisit_after") or "")
    d["is_ticket_followup"] = bool(d.get("parent_reply_id"))
    return d


def _reply_priority_rank(item):
    intent = item.get("intent_label") or ""
    action = item.get("action_required") or ""
    if intent == "meeting":
        return 0
    if action == "urgent" and intent != "risk_unsub":
        return 1
    if intent == "risk_unsub":
        return 2
    if action == "normal":
        return 3
    return 4


def _norm_target_domain(value):
    x = str(value or "").strip().lower().strip(".,;:()[]<>\"'")
    if "://" in x:
        x = x.split("://", 1)[1]
    x = x.split("/", 1)[0].split("?", 1)[0]
    if x.startswith("www.") and x.count(".") >= 2:
        x = x[4:]
    x = x.rstrip(".")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", x):
        return ""
    return x


def _parse_migration_target(payload):
    raw = str(payload.get("target") or "").strip()
    if not raw:
        raw = str(payload.get("target_email") or "").strip() or str(payload.get("target_domain") or "").strip()
    raw = raw.strip().strip("<>")
    if raw.lower().startswith("mailto:"):
        raw = raw[7:]
    if "@" in raw:
        em = raw.strip().lower().strip(".,;:")
        if not re.fullmatch(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", em):
            raise HTTPException(400, detail="目标新邮箱格式不正确（示例：new@hprobots.com）")
        local, dom_raw = em.rsplit("@", 1)
        dom = _norm_target_domain(dom_raw)
        if not dom:
            raise HTTPException(400, detail="目标新邮箱域名格式不正确")
        return {"target": local + "@" + dom, "email": local + "@" + dom, "domain": dom}
    dom = _norm_target_domain(raw)
    if not dom:
        raise HTTPException(400, detail="请输入目标新域或新邮箱（示例：hprobots.com / sales@hprobots.com）")
    return {"target": dom, "email": "", "domain": dom}


@app.post("/api/replies/sync")
def api_replies_sync():
    if not _REPLY_SYNC_MUTEX.acquire(blocking=False):
        raise HTTPException(409, detail="已有同步在运行（后台自动同步或另一次手动同步），请稍后重试")
    try:
        # 与后台调度器 / 外部 reply_sync_cron.py 共用跨进程文件锁，避免双开 IMAP
        try:
            with file_lock(OUT_DIR / ".reply_sync_cron.lock", timeout=1.0):
                return _api_replies_sync_body()
        except TimeoutError:
            raise HTTPException(409, detail="已有同步在运行（外部 cron 或另一工作进程），请稍后重试")
    finally:
        _REPLY_SYNC_MUTEX.release()


def _api_replies_sync_body():
    """先 sync_sent(days=30) 回填 sent_message_id，再 reply_sync 只读扫 INBOX + 垃圾箱。"""
    con = get_conn(DB)
    output = io.StringIO()
    try:
        _ensure_reply_sync(con)
        msgid_before = con.execute(
            "SELECT COUNT(*) FROM outreach_drafts WHERE COALESCE(sent_message_id,'')<>''").fetchone()[0]
        before = {(r["id"], r["sent_on"]) for r in con.execute(
            "SELECT id, sent_on FROM candidates WHERE COALESCE(sent_on,'')<>''").fetchall()}
        try:
            with contextlib.redirect_stdout(output):
                rc = mailbox.sync_sent(con, mailbox_id="default", days=30)
        except Exception as e:
            raise HTTPException(502, detail="同步已发箱失败：%s" % e)
        if rc not in (0, None):
            raise HTTPException(502, detail="同步已发箱返回失败（rc=%s）" % rc)
        try:
            with contextlib.redirect_stdout(output):
                rsum = mailbox.sync_replies(con, mailbox_id="default", days=30,
                                            activity_path=ACTIVITY_FILE, db_path=DB)
        except Exception as e:
            raise HTTPException(502, detail="同步回信/退信失败：%s" % e)
        if isinstance(rsum, dict) and rsum.get("ok") is False:
            raise HTTPException(502, detail="同步回信/退信失败：%s" % (rsum.get("error") or "unknown"))
        after_rows = con.execute(
            "SELECT id, sent_on, COALESCE(NULLIF(company,''), name, '') AS company, verified_email "
            "FROM candidates WHERE COALESCE(sent_on,'')<>''").fetchall()
        newly = [{"candidate_id": r["id"], "company": r["company"] or "",
                  "email": r["verified_email"] or "", "sent_on": r["sent_on"]}
                 for r in after_rows if (r["id"], r["sent_on"]) not in before]
        msgid_after = con.execute(
            "SELECT COUNT(*) FROM outreach_drafts WHERE COALESCE(sent_message_id,'')<>''").fetchone()[0]
    finally:
        con.close()
    msgid_filled = msgid_after - msgid_before
    rsum = rsum if isinstance(rsum, dict) else {}
    manual = rsum.get("manual_sent") if isinstance(rsum.get("manual_sent"), dict) else {}
    replies = {"new": int(rsum.get("new") or 0), "by_type": rsum.get("by_type") or {},
               "folders": rsum.get("folders") or {}, "scanned": int(rsum.get("scanned") or 0),
               "deduped": int(rsum.get("deduped") or 0),
               "manual_sent_new": int(manual.get("new") or 0),
               "manual_sent": manual}
    rec = wb_activity.log_activity(
        "reply", 0, "sync", company="", field="synced",
        new_val="新回信/退信 %d 条（%s） · 企邮手动回复 +%d · sent_message_id +%d" % (
            replies["new"], ", ".join("%s=%d" % kv for kv in replies["by_type"].items()) or "无",
            replies["manual_sent_new"], msgid_filled),
        path=ACTIVITY_FILE)
    return {"ok": True,
            "sent": {"count": len(newly), "synced": newly,
                     "sent_message_id_filled": msgid_filled, "sent_message_id_total": msgid_after},
            "replies": replies, "manual_sent": manual, "output": output.getvalue(), "activity": rec,
            "schedule_note": SCHEDULE_NOTE}


@app.get("/api/replies")
def api_replies(status: str = "pending", event_type: Optional[str] = None, limit: int = 200,
                action_required: Optional[str] = None, intent_label: Optional[str] = None,
                group: Optional[str] = None):
    if status not in ("pending", "confirmed", "ignored", "all"):
        raise HTTPException(400, detail="status 只允许 pending / confirmed / ignored / all")
    if event_type and event_type not in _REPLY_TYPES:
        raise HTTPException(400, detail="event_type 只允许 %s" % " / ".join(_REPLY_TYPES))
    action_required = str(action_required or "").strip().lower()
    if action_required and action_required not in _REPLY_ACTION_LABELS:
        raise HTTPException(400, detail="action_required 只允许 urgent / normal / none")
    intent_label = str(intent_label or "").strip().lower()
    if intent_label and intent_label not in _REPLY_INTENT_FILTER_LABELS:
        raise HTTPException(400, detail="intent_label 只允许 %s" % " / ".join(reply_sync_tool.INTENT_ALL_LABELS))
    group = str(group or "").strip().lower()
    if group and group != "all" and group not in _REPLY_GROUPS:
        raise HTTPException(400, detail="group 只允许 urgent / nurture / risk / system / all")
    limit = max(1, min(int(limit or 200), 500))
    con = get_conn(DB)
    try:
        _ensure_reply_sync(con)
        rows = con.execute(
            "SELECT r.*, COALESCE(NULLIF(c.company,''), c.name, '') AS company, "
            "COALESCE(c.tree_node_id,'') AS tree_node_id, "
            "COALESCE(NULLIF(c.root_domain,''), c.domain, '') AS root_domain FROM reply_events r "
            "LEFT JOIN candidates c ON c.id = r.candidate_id "
            "ORDER BY COALESCE(r.received_at,'') DESC, r.id DESC").fetchall()
    finally:
        con.close()
    all_items = [_reply_dict(r) for r in rows]
    et_items = [x for x in all_items if not event_type or x.get("event_type") == event_type]
    counts = {
        "pending": sum(1 for x in et_items if not x["confirmed"] and not x["ignored"]),
        "confirmed": sum(1 for x in et_items if x["confirmed"]),
        "ignored": sum(1 for x in et_items if x["ignored"]),
        "all": len(et_items),
    }
    if status == "pending":
        base = [x for x in et_items if not x["confirmed"] and not x["ignored"]]
    elif status == "confirmed":
        base = [x for x in et_items if x["confirmed"]]
    elif status == "ignored":
        base = [x for x in et_items if x["ignored"]]
    else:
        base = list(et_items)
    # 四组待确认条数（供角标；system 含 auto_ack，不计入 urgent 红点）
    counts_by_group = {g: 0 for g in _REPLY_GROUPS}
    for x in et_items:
        if not x["confirmed"] and not x["ignored"]:
            g = x.get("intent_group") or ""
            if g in counts_by_group:
                counts_by_group[g] += 1
    # 净有效回复统计（旧字段基于当前 status/event_type 口径，保留兼容）
    business_labels = _BUSINESS_INTENT_LABELS - {"contact_invalid", "risk_unsub", "risk_alert"}
    system_noise = {"system_auto_ack", "system_ooo", "system_bounce"}

    # 按公司去重统计（candidate_id / root_domain）：同一公司多次追问只算 1 家；
    # 同一公司先工单回执后真人拒绝只算 1 家真人且 0 需求；跨全部事件口径，待人工处理单列。
    def _reply_company_key(x):
        dom = str(x.get("root_domain") or "").strip().lower()
        if dom.startswith("www."):
            dom = dom[4:]
        if dom:
            return "dom:" + dom
        cid = x.get("candidate_id")
        if cid is not None:
            return "cid:%s" % cid
        em = str(x.get("from_email") or "").strip().lower()
        if "@" in em:
            return "dom:" + em.rsplit("@", 1)[-1]
        return "row:%s" % x.get("id")
    human_labels = set(reply_sync_tool.INTENT_BUSINESS_LABELS) - {"contact_invalid"}
    company_keys, human_keys, demand_keys = set(), set(), set()
    company_names = {}
    for x in et_items:
        key = _reply_company_key(x)
        company_keys.add(key)
        if key not in company_names and (x.get("company") or "").strip():
            company_names[key] = x.get("company").strip()
        lbl = x.get("intent_label")
        if lbl in human_labels:
            human_keys.add(key)
        if lbl in _HIGH_INTENT_LABELS:
            demand_keys.add(key)
    stats = {
        "business_replies": sum(1 for x in base if x.get("intent_label") in business_labels),
        "high_intent_replies": sum(1 for x in base if x.get("intent_label") in _HIGH_INTENT_LABELS),
        "system_noise_count": sum(1 for x in et_items if x.get("intent_label") in system_noise),
        "counts_by_group": counts_by_group,
        "pending_manual": counts["pending"],
        "companies_with_events": len(company_keys),
        "human_reply_companies": len(human_keys),
        "demand_companies": len(demand_keys),
        "demand_company_names": sorted(company_names.get(k, k) for k in demand_keys),
    }
    items = base
    if group and group != "all":
        items = [x for x in items if x.get("intent_group") == group]
    if intent_label:
        items = [x for x in items if x.get("intent_label") == intent_label]
    if action_required:
        items = [x for x in items if x.get("action_required") == action_required]
    items = sorted(items, key=lambda x: (x.get("received_at") or "", x.get("id") or 0), reverse=True)
    items.sort(key=_reply_priority_rank)
    items = items[:limit]
    return {"total": len(items), "counts": counts, "stats": stats,
            "items": items, "scheduler": reply_scheduler_status()}


def _reply_body_cache_exists(con):
    return bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_event_bodies'").fetchone())


def _reply_reclassify_rows(rows, con, env, fetch_bodies=None):
    """重判前取完整正文：优先 reply_event_bodies 缓存，缺的批量 IMAP readonly BODY.PEEK 拉取并回填缓存。

    返回 (bodies_by_id, sources_by_id, warnings)。IMAP/配置失败不阻断：缺正文行回落 snippet。
    """
    warnings = []
    bodies, sources = {}, {}
    cached = {}
    cache_exists = _reply_body_cache_exists(con)
    if cache_exists:
        ids = [int(r["id"]) for r in rows]
        if ids:
            placeholders = ",".join("?" for _ in ids)
            cached = {int(r["reply_event_id"]): (r["body_text"] or "")
                      for r in con.execute(
                          "SELECT reply_event_id, body_text FROM reply_event_bodies "
                          "WHERE reply_event_id IN (%s)" % placeholders, tuple(ids))}
    missing = []
    for r in rows:
        rid = int(r["id"])
        text = cached.get(rid, "")
        if str(text).strip():
            bodies[rid] = text
            sources[rid] = "cache"
        else:
            missing.append(r)
    if missing:
        got, errs = {}, []
        if fetch_bodies is not None:
            got = fetch_bodies(missing) or {}
        else:
            if env is None:
                errs = ["邮箱配置不可用，缺少正文的回信改用 snippet 摘要重判"]
            else:
                got, errs = customer_chat._fetch_imap_bodies(missing, env)
        warnings.extend([str(x) for x in (errs or [])])
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for r in missing:
            rid = int(r["id"])
            text = got.get(rid) or ""
            if not str(text).strip():
                continue
            bodies[rid] = text
            sources[rid] = "imap"
            if cache_exists:
                con.execute(
                    "INSERT INTO reply_event_bodies (reply_event_id, body_text, fetched_at) "
                    "VALUES (?,?,?) ON CONFLICT(reply_event_id) DO UPDATE SET "
                    "body_text=excluded.body_text, fetched_at=excluded.fetched_at",
                    (rid, text, stamp))
        if got:
            con.commit()
    for r in rows:
        rid = int(r["id"])
        if rid not in bodies:
            bodies[rid] = str(r.get("snippet") or "")
            sources[rid] = "snippet"
    return bodies, sources, warnings


def _reply_reclassify_one(con, ev, body_text, source="cache", llm_fn=None):
    """用规则 + DeepSeek 重判一条回信；只更新 intent/action/summary/event_type(仅 mailbox_moved 升级)，
    不改 confirmed/ignored。返回结果字典（含 changed 标记）。"""
    rid = int(ev["id"])
    old_intent = str(ev.get("intent_label") or "").strip().lower()
    old_action = str(ev.get("action_required") or "").strip().lower()
    old_summary = str(ev.get("ai_summary") or "")
    old_event_type = str(ev.get("event_type") or "").strip().lower()
    old_revisit = str(ev.get("revisit_after") or "")
    subject = str(ev.get("subject") or "")
    fresh_body = reply_sync_tool._extract_fresh_body(body_text)
    if not fresh_body.strip():
        fresh_body = str(body_text or "")
    topic_text = subject + "\n" + fresh_body
    moved = bool(reply_sync_tool._MOVED_RE.search(topic_text))
    auto_ack = bool(reply_sync_tool._AUTO_ACK_RE.search(topic_text)) and old_event_type != "bounced"
    new_event_type = "mailbox_moved" if moved else old_event_type
    intent_event_type = "mailbox_moved" if moved else ("auto_ack" if auto_ack else old_event_type)
    match_method = str(ev.get("match_method") or "")
    sender_changed = ("other_sender" in match_method or match_method == "domain_subject")
    intent = reply_sync_tool._classify_intent(
        intent_event_type, subject, fresh_body, str(ev.get("from_email") or ""),
        llm_fn=llm_fn, sender_changed=sender_changed)
    new_intent = intent.get("intent_label") or reply_sync_tool.INTENT_UNCLASSIFIED
    new_action = intent.get("action_required") or reply_sync_tool.INTENT_ACTION.get(new_intent, "normal")
    new_summary = intent.get("ai_summary") or ""
    new_revisit = intent.get("revisit_after") or ""
    changed = (new_intent != old_intent or new_action != old_action or
               new_summary != old_summary or new_event_type != old_event_type or
               new_revisit != old_revisit)
    if changed:
        con.execute(
            "UPDATE reply_events SET intent_label=?, action_required=?, ai_summary=?, "
            "event_type=?, revisit_after=? WHERE id=?",
            (new_intent, new_action, new_summary, new_event_type, new_revisit, rid))
        con.commit()
    return {"id": rid, "candidate_id": ev.get("candidate_id"),
            "company": ev.get("company") or "", "changed": changed,
            "event_type_before": old_event_type, "event_type_after": new_event_type,
            "event_type_upgraded": bool(moved and old_event_type != "mailbox_moved"),
            "intent_before": old_intent or _reply_effective_intent(ev),
            "intent_after": new_intent,
            "action_before": old_action or _reply_effective_action(ev),
            "action_after": new_action, "ai_summary": new_summary,
            "revisit_after": new_revisit, "body_source": source}


@app.post("/api/replies/reclassify")
def api_replies_reclassify(payload: dict = Body(default={})):
    """一键重判回信意向：支持 reply_id 单条，或 scope='empty' (旧空意图行) / 'all' 批量。"""
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    raw_rid = payload.get("reply_id")
    reply_id = None
    if raw_rid is not None and raw_rid != "":
        if isinstance(raw_rid, bool):
            raise HTTPException(400, detail="reply_id 必须是整数")
        try:
            reply_id = int(raw_rid)
        except (TypeError, ValueError):
            raise HTTPException(400, detail="reply_id 必须是整数")
        if reply_id <= 0:
            raise HTTPException(400, detail="reply_id 必须是正整数")
    scope = str(payload.get("scope") or "").strip().lower()
    if reply_id is None:
        if scope not in ("empty", "all"):
            raise HTTPException(400, detail="需提供 reply_id，或 scope=empty / all")
    if not _REPLY_SYNC_MUTEX.acquire(blocking=False):
        raise HTTPException(409, detail="已有同步在运行，请稍后重试")
    try:
        try:
            with file_lock(OUT_DIR / ".reply_sync_cron.lock", timeout=1.0):
                return _api_replies_reclassify_body(payload, reply_id, scope)
        except TimeoutError:
            raise HTTPException(409, detail="已有回信同步在运行（外部 cron 或另一工作进程），请稍后重试")
    finally:
        _REPLY_SYNC_MUTEX.release()


def _api_replies_reclassify_body(payload, reply_id, scope):
    con = get_conn(DB)
    try:
        _ensure_reply_sync(con)
        _ensure_customer_chat(con)
        base_sql = ("SELECT r.*, COALESCE(NULLIF(c.company,''), c.name, '') AS company "
                    "FROM reply_events r LEFT JOIN candidates c ON c.id = r.candidate_id ")
        if reply_id is not None:
            rows = [dict(x) for x in con.execute(base_sql + "WHERE r.id=?", (reply_id,)).fetchall()]
            if not rows:
                raise HTTPException(404, detail="回信事件不存在：id=%s" % reply_id)
            scope_out = "single"
        else:
            cond = "WHERE COALESCE(TRIM(r.intent_label),'')=''" if scope == "empty" else ""
            rows = [dict(x) for x in con.execute(
                base_sql + cond + " ORDER BY r.id").fetchall()]
            scope_out = scope
        env = _chat_load_env()
        fetch_fn = payload.get("_fetch_bodies") if callable(payload.get("_fetch_bodies")) else None
        bodies, sources, warnings = _reply_reclassify_rows(rows, con, env, fetch_bodies=fetch_fn)
        results = []
        updated = 0
        for ev in rows:
            rid = int(ev["id"])
            res = _reply_reclassify_one(con, ev, bodies.get(rid, ""), source=sources.get(rid, "cache"))
            results.append(res)
            if res.get("changed"):
                updated += 1
                try:
                    wb_activity.log_activity(
                        "reply", rid, "reclassified", company=res.get("company") or "",
                        field="intent_label", old_val=res.get("intent_before") or "(空)",
                        new_val=res.get("intent_after") or "", path=ACTIVITY_FILE)
                except Exception:  # noqa: BLE001
                    pass
    finally:
        con.close()
    out = {"ok": True, "scope": scope_out, "requested": len(rows), "updated": updated,
           "items": results, "warnings": warnings, "schedule_note": SCHEDULE_NOTE}
    if reply_id is not None and results:
        out["item"] = results[0]
    return out


@app.patch("/api/replies/{reply_id}/intent")
def api_reply_intent(reply_id: int, payload: dict = Body(default={})):
    """人工纠偏：改选 14 个标准意图枚举之一，联动 action_required，不改 confirmed/ignored。"""
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    lbl = str(payload.get("intent_label") or "").strip().lower()
    if lbl not in reply_sync_tool.INTENT_LABELS:
        raise HTTPException(400, detail="intent_label 只允许 %s" % " / ".join(reply_sync_tool.INTENT_LABELS))
    new_action = reply_sync_tool.INTENT_ACTION.get(lbl, "normal")
    con = get_conn(DB)
    company = ""
    old_label = ""
    info = None
    try:
        _ensure_reply_sync(con)
        if con.in_transaction:
            con.rollback()
        con.execute("BEGIN IMMEDIATE")
        r = con.execute(
            "SELECT r.*, COALESCE(NULLIF(c.company,''), c.name, '') AS company "
            "FROM reply_events r LEFT JOIN candidates c ON c.id = r.candidate_id WHERE r.id=?",
            (reply_id,)).fetchone()
        if not r:
            raise HTTPException(404, detail="回信事件不存在：id=%s" % reply_id)
        ev = dict(r)
        old_label = _reply_effective_intent(ev)
        company = ev.get("company") or ""
        con.execute("UPDATE reply_events SET intent_label=?, action_required=? WHERE id=?",
                    (lbl, new_action, reply_id))
        con.commit()
        row2 = con.execute(
            "SELECT r.*, COALESCE(NULLIF(c.company,''), c.name, '') AS company "
            "FROM reply_events r LEFT JOIN candidates c ON c.id = r.candidate_id WHERE r.id=?",
            (reply_id,)).fetchone()
        # 补业务字段（company）保持与列表一致的返回结构
        d = dict(row2)
        d["company"] = d.get("company") or ""
        info = _reply_dict(d)
    except HTTPException:
        con.rollback()
        raise
    finally:
        con.close()
    rec = wb_activity.log_activity(
        "reply", reply_id, "intent_updated", company=company, field="intent_label",
        old_val=old_label or "(空)", new_val=lbl, path=ACTIVITY_FILE)
    return {"ok": True, "id": reply_id, "intent_label": lbl,
            "action_required": new_action, "item": info, "activity": rec,
            "schedule_note": SCHEDULE_NOTE}


@app.post("/api/replies/{reply_id}/migrate")
def api_reply_migrate(reply_id: int, payload: dict = Body(default={})):
    """mailbox_moved 人工确认迁移：单事务确认事件 + 新主域建候选 / 同域新邮箱置顶原候选 emails（不写 feedback）。"""
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    tgt = _parse_migration_target(payload)
    target, target_email, target_domain = tgt["target"], tgt["email"], tgt["domain"]
    con = get_conn(DB)
    cid = None
    same_domain = False
    created_cid = None
    updated_cid = None
    action_detail = ""
    company = ""
    try:
        _ensure_reply_sync(con)
        if con.in_transaction:
            con.rollback()
        con.execute("BEGIN IMMEDIATE")
        try:
            r = con.execute("SELECT * FROM reply_events WHERE id=?", (reply_id,)).fetchone()
            if not r:
                raise HTTPException(404, detail="回信事件不存在：id=%s" % reply_id)
            ev = dict(r)
            if ev.get("confirmed") or ev.get("ignored"):
                raise HTTPException(409, detail="该回信事件已处理（confirmed=%s, ignored=%s）"
                                    % (ev.get("confirmed"), ev.get("ignored")))
            if (ev.get("event_type") or "").strip().lower() != "mailbox_moved":
                raise HTTPException(400, detail="仅 mailbox_moved 事件可确认迁移（当前 %s）" % ev.get("event_type"))
            cid = ev.get("candidate_id")
            if cid is None:
                raise HTTPException(400, detail="该事件未匹配到原候选线索，无法迁移")
            cand = con.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
            if not cand:
                raise HTTPException(404, detail="原候选线索不存在：id=%s" % cid)
            cand_d = dict(cand)
            company = cand_d.get("company") or cand_d.get("name") or ""
            orig_domain = _norm_target_domain(cand_d.get("root_domain") or cand_d.get("domain") or "")
            if not orig_domain:
                fe = (ev.get("from_email") or "").strip().lower()
                orig_domain = _norm_target_domain(fe.split("@")[-1]) if "@" in fe else ""
            same_domain = bool(orig_domain) and (target_domain == orig_domain
                                                 or target_domain.endswith("." + orig_domain)
                                                 or orig_domain.endswith("." + target_domain))
            now_day = date.today().isoformat()
            if same_domain:
                if not target_email:
                    raise HTTPException(400, detail="目标与原候选同域：请填写新邮箱（如 new@%s）" % target_domain)
                old_emails = [x.strip() for x in re.split(r"[,;\s]+", str(cand_d.get("emails") or "")) if x.strip()]
                seen, new_list = set(), []
                for em in [target_email] + old_emails:
                    k = em.lower()
                    if k not in seen:
                        seen.add(k)
                        new_list.append(em)
                con.execute("UPDATE candidates SET emails=?, verified_on='' WHERE id=?",
                            (",".join(new_list), int(cid)))
                updated_cid = int(cid)
                action_detail = "same_domain_email_prepended"
            else:
                dup = con.execute(
                    "SELECT id FROM candidates WHERE LOWER(TRIM(COALESCE(root_domain,''))) IN (?,?) "
                    "OR LOWER(TRIM(COALESCE(domain,''))) IN (?,?) LIMIT 1",
                    (target_domain, "www." + target_domain, target_domain, "www." + target_domain)).fetchone()
                if dup:
                    raise HTTPException(409, detail="目标主域已存在候选 #%s，未新建（请人工核对）" % dup[0])
                brand = ""
                clean_fn = getattr(outreach_push, "clean_brand_name", None)
                if callable(clean_fn):
                    try:
                        brand = str(clean_fn(target_domain) or "").strip()
                    except Exception:  # noqa: BLE001
                        brand = ""
                if not brand:
                    base = target_domain.split(".")[0]
                    brand = (base[:1].upper() + base[1:]) if base else target_domain
                context = ("[mailbox_redirect %s] 原候选 #%s（%s）；原发件 %s；事件 #%s；原域 %s → 新域 %s%s；"
                           "由人工确认迁移并排期重抓") % (
                    now_day, int(cid), company or "—", ev.get("from_email") or "—", int(reply_id),
                    orig_domain or "—", target_domain,
                    ("；新邮箱 %s" % target_email) if target_email else "")
                cur = con.execute(
                    "INSERT INTO candidates (source, handle, name, company, domain, root_domain, website, emails, "
                    "status, fetched, tree_node_id, bucket, f_caution, found_on) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("mailbox_redirect", target_domain, brand, brand, target_domain, target_domain,
                     "https://" + target_domain, target_email, "new", 0,
                     cand_d.get("tree_node_id") or "", cand_d.get("bucket") or "", context[:2000], now_day))
                created_cid = int(cur.lastrowid)
                action_detail = "new_domain_candidate_created"
            new_snip = str(ev.get("snippet") or "")
            hdr = "[迁移目标: %s]" % target
            if re.match(r"^\s*\[迁移目标:\s*[^\]]+\]", new_snip):
                new_snip = re.sub(r"^\s*\[迁移目标:\s*[^\]]+\]", hdr, new_snip, count=1)
            else:
                new_snip = (hdr + " " + new_snip)[:500]
            con.execute("UPDATE reply_events SET confirmed=1, ignored=0, snippet=? WHERE id=?",
                        (new_snip, reply_id))
            con.commit()
        except HTTPException:
            con.rollback()
            raise
        except Exception:
            con.rollback()
            raise
    finally:
        con.close()
    rec = wb_activity.log_activity(
        "reply", reply_id, "mailbox_migrated", company=company, field="mailbox_moved",
        old_val="pending", new_val=target, path=ACTIVITY_FILE)
    return {"ok": True, "id": reply_id, "action": "mailbox_migrated", "target": target,
            "target_domain": target_domain, "target_email": target_email, "same_domain": same_domain,
            "candidate_id": cid, "created_candidate_id": created_cid,
            "updated_candidate_id": updated_cid, "detail": action_detail,
            "feedback_created": False, "activity": rec, "schedule_note": SCHEDULE_NOTE}


@app.post("/api/replies/{reply_id}/confirm")
def api_reply_confirm(reply_id: int, payload: dict = Body(default={})):
    """人工确认：confirm → 写 feedback；bounced + mark_invalid=true 标失效；
    ignore → 忽略；mark_auto_ack → 改写 auto_ack+ignored；unsubscribe → 退订拉黑+feedback(退订)。"""
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    action = str(payload.get("action") or "").strip().lower()
    if action not in ("confirm", "ignore", "mark_auto_ack", "unsubscribe"):
        raise HTTPException(400, detail="action 只允许 confirm / ignore / mark_auto_ack / unsubscribe")
    want_invalid = payload.get("mark_invalid") is True
    block_domain = payload.get("block_domain") is True
    note_extra = str(payload.get("note") or "").strip()[:300]
    con = get_conn(DB)
    try:
        _ensure_reply_sync(con)
        # 认领与写 feedback 原子化：并发确认时第二个请求在 BEGIN IMMEDIATE 处排队，
        # 拿到写锁后再 SELECT 看到 confirmed=1/ignored=1 → 409，不会插入重复 feedback。
        if con.in_transaction:
            con.rollback()
        con.execute("BEGIN IMMEDIATE")
        r = con.execute("SELECT * FROM reply_events WHERE id=?", (reply_id,)).fetchone()
        if not r:
            raise HTTPException(404, detail="回信事件不存在：id=%s" % reply_id)
        ev = dict(r)
        if ev.get("confirmed") or ev.get("ignored"):
            raise HTTPException(409, detail="该回信事件已处理（confirmed=%s, ignored=%s）"
                                % (ev.get("confirmed"), ev.get("ignored")))
        if action == "confirm" and (ev.get("event_type") or "") in ("mailbox_moved", "auto_ack"):
            raise HTTPException(400, detail="%s 事件不写有效回信 feedback；mailbox_moved 请使用「确认迁移并排期重抓」，auto_ack 请忽略"
                                % ev.get("event_type"))
        company = ""
        old_type = ev.get("event_type") or ""
        intent_label = _reply_effective_intent(ev)
        if action == "mark_auto_ack":
            cid = ev.get("candidate_id")
            if cid is not None:
                cand = con.execute("SELECT company, name FROM candidates WHERE id=?", (cid,)).fetchone()
                if cand:
                    company = cand["company"] or cand["name"] or ""
            con.execute("UPDATE reply_events SET event_type='auto_ack', ignored=1 WHERE id=?", (reply_id,))
            con.commit()
            info = {"ok": True, "id": reply_id, "action": "mark_auto_ack", "event_type": "auto_ack"}
        elif action == "ignore":
            con.execute("UPDATE reply_events SET ignored=1 WHERE id=?", (reply_id,))
            con.commit()
            info = {"ok": True, "id": reply_id, "action": "ignore"}
        elif action == "unsubscribe":
            cid = ev.get("candidate_id")
            if cid is None:
                raise HTTPException(400, detail="该事件未匹配到候选线索，无法写入退订反馈")
            from_email = (ev.get("from_email") or "").strip().lower()
            if not from_email or "@" not in from_email:
                raise HTTPException(400, detail="该回信缺少有效发件人邮箱，无法退订拉黑")
            cand = con.execute("SELECT id, company, name, root_domain, domain FROM candidates WHERE id=?",
                               (cid,)).fetchone()
            if not cand:
                raise HTTPException(404, detail="候选线索不存在：id=%s" % cid)
            company = cand["company"] or cand["name"] or ""
            root_domain = ""
            if block_domain:
                root_domain = (cand["root_domain"] or cand["domain"] or "").strip().lower()
                if root_domain.startswith("www."):
                    root_domain = root_domain[4:]
                if not root_domain:
                    root_domain = from_email.split("@")[-1].lower()
            today = date.today().isoformat()
            con.execute(
                "CREATE TABLE IF NOT EXISTS unsubscribe_blacklist (email TEXT UNIQUE, "
                "root_domain TEXT, added_on TEXT, reason TEXT)")
            con.execute(
                "INSERT INTO unsubscribe_blacklist (email, root_domain, added_on, reason) "
                "VALUES (?,?,?, 'reply_unsub') ON CONFLICT(email) DO UPDATE SET "
                "root_domain=CASE WHEN excluded.root_domain<>'' THEN excluded.root_domain "
                "ELSE unsubscribe_blacklist.root_domain END, "
                "added_on=COALESCE(NULLIF(unsubscribe_blacklist.added_on,''), excluded.added_on), "
                "reason='reply_unsub'", (from_email, root_domain, today))
            bits = []
            if intent_label in _BUSINESS_INTENT_LABELS:
                bits.append("[%s]" % intent_label)
            bits.append("一键退订并拉黑")
            if block_domain:
                bits.append("含域名=%s" % (root_domain or "—"))
            if note_extra:
                bits.append(note_extra)
            note = "；".join(bits)[:2000]
            logged_at = (ev.get("received_at") or "")[:10] or today
            cur = con.execute(
                "INSERT INTO feedback (candidate_id, draft_id, company, person, email, result, note, logged_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (cid, ev.get("draft_id"), company, "", from_email, "退订", note, logged_at))
            fb_id = cur.lastrowid
            con.execute("UPDATE reply_events SET confirmed=1, ignored=0 WHERE id=?", (reply_id,))
            con.commit()
            info = {"ok": True, "id": reply_id, "action": "unsubscribe", "result": "退订",
                    "feedback_id": fb_id, "candidate_id": cid, "draft_id": ev.get("draft_id"),
                    "email": from_email, "root_domain": root_domain,
                    "blocked_domain": bool(block_domain and root_domain)}
        else:
            cid, did = ev.get("candidate_id"), ev.get("draft_id")
            if cid is None:
                raise HTTPException(400, detail="该事件未匹配到候选线索，无法自动入账")
            cand = con.execute("SELECT id, company, name FROM candidates WHERE id=?", (cid,)).fetchone()
            if not cand:
                raise HTTPException(404, detail="候选线索不存在：id=%s" % cid)
            company = cand["company"] or cand["name"] or ""
            explicit_result = payload.get("result")
            explicit_result = (explicit_result.strip()[:50]
                               if isinstance(explicit_result, str) and explicit_result.strip() else "")
            if explicit_result:
                result_val = explicit_result
            elif intent_label == "hard_decline":
                result_val = "无需求"
            elif intent_label == "soft_decline":
                result_val = "时机未到"
            else:
                result_val = _REPLY_RESULT_MAP.get(old_type, "有回复")
            bits = []
            if intent_label in _BUSINESS_INTENT_LABELS:
                bits.append("[%s]" % intent_label)
            bits.append("回信同步确认（%s）" % old_type)
            if ev.get("match_method"):
                bits.append("匹配=%s" % ev["match_method"])
            if old_type == "referral" and intent_label == "referral":
                bits.append("转介回信")
            if intent_label == "soft_decline" and ev.get("revisit_after"):
                bits.append("建议回访=%s" % ev["revisit_after"])
            if note_extra:
                bits.append(note_extra)
            note = "；".join(bits)[:2000]
            email = ev.get("from_email") or ""
            logged_at = (ev.get("received_at") or "")[:10] or date.today().isoformat()
            cur = con.execute(
                "INSERT INTO feedback (candidate_id, draft_id, company, person, email, result, note, logged_at) "
                "VALUES (?,?,?,?,?,?,?,?)", (cid, did, company, "", email, result_val, note, logged_at))
            fb_id = cur.lastrowid
            con.execute("UPDATE reply_events SET confirmed=1, ignored=0 WHERE id=?", (reply_id,))
            invalid_applied = False
            if old_type == "bounced" and want_invalid:
                cur2 = con.execute(
                    "UPDATE candidates SET verify_status='invalid', "
                    "verify_note=TRIM(COALESCE(verify_note,'') || ?) WHERE id=?",
                    (" [bounce %s]" % logged_at, cid))
                invalid_applied = cur2.rowcount > 0
            con.commit()
            info = {"ok": True, "id": reply_id, "action": "confirm", "feedback_id": fb_id,
                    "candidate_id": cid, "draft_id": did, "result": result_val,
                    "intent_label": intent_label, "validity_marked": invalid_applied}
    except HTTPException:
        con.rollback()
        raise
    finally:
        con.close()
    if action == "confirm":
        audit_action, audit_field, audit_new = "confirmed", old_type, (info.get("result") or "有回复")
    elif action == "mark_auto_ack":
        audit_action, audit_field, audit_new = "marked_auto_ack", old_type, "auto_ack"
    elif action == "unsubscribe":
        audit_action, audit_field, audit_new = "unsubscribed", old_type, "退订并拉黑"
    else:
        audit_action, audit_field, audit_new = "ignored", old_type, "忽略"
    rec = wb_activity.log_activity(
        "reply", reply_id, audit_action,
        company=company, field=audit_field, old_val="pending",
        new_val=audit_new, path=ACTIVITY_FILE)
    info["activity"] = rec
    info["schedule_note"] = SCHEDULE_NOTE
    return info


# ─────────────────────────── mode.json ───────────────────────────
MODE_SECTION_KEYS = {
    "card": {"terminal": (0, 50), "channel_cap": (0, 50), "catch_all_cap": (0, 10),
             "cap": (1, 100), "animatronics_cap": (0, 50)},
    "harvest": {"term": (0, 100), "chan": (0, 100), "low_watermark": (0, 1000)},
    "watermarks": {"raw_low": (0, 5000), "raw_high": (0, 5000),
                   "verify_low_mult": (0.0, 10.0), "verify_high_mult": (0.0, 10.0)},
    "verify": {"target_remaining": (0, 100), "min_loop_trigger": (0, 1000)},
}


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _validate_mode_payload(payload):
    errors = []
    if not isinstance(payload, dict):
        return ["mode.json 必须是 JSON 对象"]
    active = payload.get("active_mode")
    modes = payload.get("modes")
    if not isinstance(active, str) or not active.strip():
        errors.append("active_mode 必须是非空字符串")
    if not isinstance(modes, dict) or not modes:
        errors.append("modes 必须是非空对象")
        return errors
    if isinstance(active, str) and active and active not in modes:
        errors.append("active_mode=%r 不在 modes 里" % active)
    for name, cfg in modes.items():
        if not isinstance(cfg, dict):
            errors.append("modes.%s 必须是对象" % name)
            continue
        for sec, keys in MODE_SECTION_KEYS.items():
            obj = cfg.get(sec)
            if not isinstance(obj, dict):
                errors.append("modes.%s.%s 缺失或不是对象" % (name, sec))
                continue
            for key, (lo, hi) in keys.items():
                if key not in obj:
                    errors.append("modes.%s.%s.%s 缺失" % (name, sec, key))
                    continue
                v = obj[key]
                if not _is_num(v):
                    errors.append("modes.%s.%s.%s 必须是数字" % (name, sec, key))
                elif not (lo <= v <= hi):
                    errors.append("modes.%s.%s.%s=%s 超出范围 %s–%s" % (name, sec, key, v, lo, hi))
        card = cfg.get("card") if isinstance(cfg.get("card"), dict) else {}
        if all(_is_num(card.get(k)) for k in ("terminal", "channel_cap", "cap")):
            if card["channel_cap"] > card["cap"]:
                errors.append("modes.%s.card.channel_cap=%s 不能大于 cap=%s" % (name, card["channel_cap"], card["cap"]))
            if card["terminal"] > card["cap"]:
                errors.append("modes.%s.card.terminal=%s 不能大于 cap=%s" % (name, card["terminal"], card["cap"]))
        wm = cfg.get("watermarks") if isinstance(cfg.get("watermarks"), dict) else {}
        if all(_is_num(wm.get(k)) for k in ("raw_low", "raw_high")) and wm["raw_high"] < wm["raw_low"]:
            errors.append("modes.%s.watermarks.raw_high=%s 不能小于 raw_low=%s" % (name, wm["raw_high"], wm["raw_low"]))
        if (all(_is_num(wm.get(k)) for k in ("verify_low_mult", "verify_high_mult"))
                and wm["verify_low_mult"] > wm["verify_high_mult"]):
            errors.append("modes.%s.watermarks.verify_low_mult 不能大于 verify_high_mult" % name)
    return errors


def _save_mode_payload(payload, expected_mtime_ns):
    path = Path(MODE_FILE)
    with file_lock(path.with_name(path.name + ".lock"), timeout=15):
        _check_mtime(path, expected_mtime_ns)
        if path.is_file():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        tmp = path.with_name(path.name + ".tmp.%d" % os.getpid())
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    return path


@app.get("/api/mode")
def api_get_mode():
    path = Path(MODE_FILE)
    if not path.is_file():
        raise HTTPException(404, detail="找不到 mode.json")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        raise HTTPException(500, detail="mode.json 解析失败：%s" % e)


@app.put("/api/mode")
def api_put_mode(payload: dict = Body(...)):
    errors = _validate_mode_payload(payload)
    if errors:
        raise HTTPException(400, detail={"message": "mode.json 校验未通过", "errors": errors})
    path = Path(MODE_FILE)
    expected = _mtime_ns(path)
    old_active = ""
    try:
        if path.is_file():
            old_active = str(json.loads(path.read_text(encoding="utf-8")).get("active_mode") or "")
    except Exception:
        old_active = ""
    try:
        _save_mode_payload(payload, expected)
    except MtimeConflict as e:
        raise HTTPException(409, detail={"message": str(e), "schedule_note": SCHEDULE_NOTE})
    rec = wb_activity.log_activity("mode", 0, "updated", company="", field="active_mode",
                                   old_val=old_active, new_val=str(payload.get("active_mode") or ""),
                                   path=ACTIVITY_FILE)
    return {"ok": True, "active_mode": payload.get("active_mode"),
            "backup": str(path.with_name(path.name + ".bak")), "activity": rec,
            "schedule_note": SCHEDULE_NOTE}


# ─────────────────────────── query_queue 词库 ───────────────────────────
@app.get("/api/queue")
def api_queue(tree_node_id: Optional[str] = None, status: Optional[str] = None):
    where, args = [], []
    if tree_node_id:
        where.append("tree_node_id = ?")
        args.append(tree_node_id)
    if status:
        where.append("status = ?")
        args.append(status)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    con = get_conn(DB)
    try:
        qq_cols = {r[1] for r in con.execute("PRAGMA table_info(query_queue)")}
        extra = ""
        if "approval_status" in qq_cols:
            extra = ", COALESCE(batch_id, NULL) AS batch_id, COALESCE(origin,'manual') AS origin, " \
                    "COALESCE(approval_status,'approved') AS approval_status"
        rows = [dict(r) for r in con.execute(
            "SELECT id, tree_node_id, bucket_hint, query, status, used_on, found_cnt, created_on" + extra +
            " FROM query_queue" + clause + " ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, id",
            args).fetchall()]
    finally:
        con.close()
    return {"total": len(rows), "items": rows}


@app.post("/api/queue")
def api_queue_add(payload: dict = Body(...)):
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    items = payload.get("items")
    if items is None and payload.get("query"):
        items = [payload]
    if not isinstance(items, list) or not items:
        raise HTTPException(400, detail="items 必须是非空数组（每项：tree_node_id / bucket_hint / query）")
    clean, errors = [], []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            errors.append("items[%d] 必须是对象" % i)
            continue
        tid = str(it.get("tree_node_id") or "").strip()
        bh = str(it.get("bucket_hint") or "").strip()
        q = str(it.get("query") or "").strip()
        if not tid or not q:
            errors.append("items[%d] 缺少 tree_node_id 或 query" % i)
            continue
        if bh not in ("terminal", "channel"):
            errors.append("items[%d].bucket_hint 只能是 terminal / channel" % i)
            continue
        clean.append((tid, bh, q))
    if errors:
        raise HTTPException(400, detail={"message": "queue 校验未通过", "errors": errors})
    con = get_conn(DB)
    try:
        before = con.execute("SELECT COUNT(*) FROM query_queue").fetchone()[0]
        con.executemany("INSERT OR IGNORE INTO query_queue (tree_node_id, bucket_hint, query) VALUES (?,?,?)", clean)
        con.commit()
        after = con.execute("SELECT COUNT(*) FROM query_queue").fetchone()[0]
    finally:
        con.close()
    added = after - before
    wb_activity.log_activity("queue", 0, "added", company="", field="query",
                             new_val="+%d 条（%s）" % (added, clean[0][2]), path=ACTIVITY_FILE)
    return {"ok": True, "added": added, "skipped": len(clean) - added, "total": after,
            "schedule_note": SCHEDULE_NOTE}


@app.delete("/api/queue")
def api_queue_delete(payload: dict = Body(default={}), id: Optional[int] = Query(None),
                     pause: int = 0):
    payload = payload if isinstance(payload, dict) else {}
    raw_ids = payload.get("ids") if payload.get("ids") is not None else (
        [payload.get("id")] if payload.get("id") is not None else ([id] if id is not None else []))
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(400, detail="必须指定 ids（禁止清空全表；不提供重置全表接口）")
    ids = []
    for v in raw_ids:
        try:
            ids.append(int(v))
        except (TypeError, ValueError):
            raise HTTPException(400, detail="ids 必须是整数数组")
    do_pause = bool(payload.get("pause")) or bool(pause)
    con = get_conn(DB)
    try:
        marks = ",".join("?" for _ in ids)
        if do_pause:
            cur = con.execute("UPDATE query_queue SET status='paused' WHERE id IN (%s) AND status='pending'" % marks, ids)
            action, n = "paused", cur.rowcount
        else:
            cur = con.execute("DELETE FROM query_queue WHERE id IN (%s)" % marks, ids)
            action, n = "deleted", cur.rowcount
        con.commit()
    finally:
        con.close()
    wb_activity.log_activity("queue", 0, action, company="", field="ids",
                             new_val="%s %d 条（ids=%s）" % (action, n, ids[:10]), path=ACTIVITY_FILE)
    return {"ok": True, "action": action, "affected": n, "ids": ids, "schedule_note": SCHEDULE_NOTE}


# ─────────────────────────── 销售反馈归因 ───────────────────────────
_REPLY_KEYS = ("回复", "有兴趣", "有回复")
_SAMPLE_KEYS = ("要样", "索要样品", "样品")
_ORDER_KEYS = ("成单", "成交", "订单")


def _classify_feedback(result):
    r = result or ""
    return {"reply": any(k in r for k in _REPLY_KEYS),
            "sample": any(k in r for k in _SAMPLE_KEYS),
            "order": any(k in r for k in _ORDER_KEYS)}


_OPP_KEYS = ("opp_stage", "opp_need", "next_action", "next_follow_on", "loss_reason")


def _feedback_has_opp_cols(con):
    cols = {r[1] for r in con.execute("PRAGMA table_info(feedback)")}
    return all(name in cols for name, _ in FEEDBACK_OPP_COLUMNS)


def _feedback_opp_rows(con):
    """读取商机字段（旧表缺列时返回空，不抛错）；带候选 root_domain 用于按公司去重。"""
    if not _feedback_has_opp_cols(con):
        return []
    return [dict(r) for r in con.execute(
        "SELECT f.id, f.candidate_id, COALESCE(f.company,'') AS company, "
        "COALESCE(f.opp_stage,'') AS opp_stage, COALESCE(f.opp_need,'') AS opp_need, "
        "COALESCE(f.next_action,'') AS next_action, COALESCE(f.next_follow_on,'') AS next_follow_on, "
        "COALESCE(f.loss_reason,'') AS loss_reason, COALESCE(c.root_domain,'') AS root_domain, "
        "COALESCE(c.domain,'') AS domain FROM feedback f "
        "LEFT JOIN candidates c ON c.id=f.candidate_id ORDER BY f.id").fetchall()]


def _opp_company_key(row):
    dom = str(row.get("root_domain") or row.get("domain") or "").strip().lower()
    if dom.startswith("www."):
        dom = dom[4:]
    if dom:
        return "dom:" + dom
    cid = row.get("candidate_id")
    if cid is not None:
        return "cid:%s" % cid
    comp = str(row.get("company") or "").strip().lower()
    return ("co:" + comp) if comp else ""


def _latest_opp_maps(rows):
    """返回 (按 candidate 的最新非空 opp_stage 记录, 按公司去重后的最新记录)。

    后到的部分更新行（例如只传 opp_stage）会保留之前同候选/同公司的非空字段，
    避免把已保存的 opp_need / next_action / next_follow_on / loss_reason 抹成空串。
    """
    by_cid, by_company = {}, {}
    for r in rows:
        stage = str(r.get("opp_stage") or "").strip()
        if not stage:
            continue
        cur = {k: str(r.get(k) or "").strip() for k in _OPP_KEYS}
        cid = r.get("candidate_id")
        if cid is not None:
            prev = by_cid.get(int(cid), {})
            by_cid[int(cid)] = {k: cur[k] or prev.get(k, "") for k in _OPP_KEYS}
        key = _opp_company_key(r)
        if key:
            prev = by_company.get(key, {})
            by_company[key] = {k: cur[k] or prev.get(k, "") for k in _OPP_KEYS}
    return by_cid, by_company


def _opp_stats_from_rows(rows):
    _, by_company = _latest_opp_maps(rows)
    by_stage = {}
    for rec in by_company.values():
        st = rec.get("opp_stage") or ""
        if st:
            by_stage[st] = by_stage.get(st, 0) + 1
    return {
        "companies_with_stage": len(by_company),
        "demand_companies": sum(1 for r in by_company.values()
                                if (r.get("opp_stage") or "") in OPP_DEMAND_STAGES),
        "by_stage": by_stage,
    }


def _parse_opp_payload(payload):
    """解析可选轻量商机字段；未传任何非空 5 字段返回 (False, {}) 保持旧写入逻辑。"""
    if not any(str(payload.get(k) or "").strip() for k in _OPP_KEYS):
        return False, {}
    stage = "" if payload.get("opp_stage") is None else str(payload.get("opp_stage")).strip()
    if stage not in OPP_STAGES:
        raise HTTPException(400, detail="opp_stage 只允许 %s" % " / ".join(x or "（空）" for x in OPP_STAGES))
    loss = "" if payload.get("loss_reason") is None else str(payload.get("loss_reason")).strip()
    if loss not in OPP_LOSS_REASONS:
        raise HTTPException(400, detail="loss_reason 只允许 %s" % " / ".join(x or "（空）" for x in OPP_LOSS_REASONS))
    follow = "" if payload.get("next_follow_on") is None else str(payload.get("next_follow_on")).strip()
    if follow:
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", follow):
            raise HTTPException(400, detail="next_follow_on 必须是 YYYY-MM-DD 或留空")
        try:
            datetime.strptime(follow, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, detail="next_follow_on 必须是合法日期（YYYY-MM-DD）")
    return True, {
        "opp_stage": stage,
        "opp_need": str(payload.get("opp_need") or "").strip()[:300],
        "next_action": str(payload.get("next_action") or "").strip()[:200],
        "next_follow_on": follow,
        "loss_reason": loss,
    }


def _feedback_summary(con):
    attr = feedback_attribution(con)
    by_tree, by_hook = {}, {}

    def _row(key, val):
        bucket = by_tree if key == "tree_node_id" else by_hook
        if val not in bucket:
            bucket[val] = {key: val, "sent": 0, "replies": 0, "samples": 0, "orders": 0}
        return bucket[val]

    for r in con.execute("SELECT COALESCE(tree_node_id,'') AS tid, COUNT(*) AS n FROM candidates "
                         "WHERE COALESCE(sent_on,'')<>'' GROUP BY 1").fetchall():
        _row("tree_node_id", r["tid"])["sent"] = int(r["n"] or 0)
    for r in con.execute("SELECT COALESCE(d.hook_type,'') AS ht, COUNT(*) AS n FROM outreach_drafts d "
                         "JOIN candidates c ON c.id=d.candidate_id WHERE COALESCE(c.sent_on,'')<>'' "
                         "GROUP BY 1").fetchall():
        _row("hook_type", r["ht"])["sent"] = int(r["n"] or 0)
    for a in attr:
        if not a.get("resolved"):
            continue
        cls = _classify_feedback(a.get("result"))
        for grp in (_row("tree_node_id", a.get("tree_node_id") or ""),
                    _row("hook_type", a.get("hook_type") or "")):
            grp["replies"] += 1 if cls["reply"] else 0
            grp["samples"] += 1 if cls["sample"] else 0
            grp["orders"] += 1 if cls["order"] else 0

    def _finish(bucket, key):
        out = []
        for g in bucket.values():
            sent = g["sent"] or 0
            g = dict(g)
            g["reply_rate"] = round(g["replies"] / sent, 4) if sent else 0.0
            g["sample_rate"] = round(g["samples"] / sent, 4) if sent else 0.0
            g["order_rate"] = round(g["orders"] / sent, 4) if sent else 0.0
            out.append(g)
        out.sort(key=lambda x: (-x["sent"], -x["replies"], str(x.get(key) or "")))
        return out

    opp_stats = _opp_stats_from_rows(_feedback_opp_rows(con))
    return {"by_tree_node": _finish(by_tree, "tree_node_id"),
            "by_hook_type": _finish(by_hook, "hook_type"),
            "opp_stats": opp_stats,
            "totals": {
                "sent": con.execute("SELECT COUNT(*) FROM candidates WHERE COALESCE(sent_on,'')<>''").fetchone()[0],
                "feedback": len(attr),
                "opp_companies_with_stage": opp_stats["companies_with_stage"],
                "opp_demand_companies": opp_stats["demand_companies"],
            }}


@app.get("/api/feedback")
def api_feedback_get(date_filter: str = Query("", alias="date"), q: str = Query(""),
                     opp_stage: str = Query("")):
    df = str(date_filter or "").strip()
    if df and not re.match(r"^\d{4}-\d{2}-\d{2}$", df):
        raise HTTPException(400, detail="date 必须是 YYYY-MM-DD")
    query_str = str(q or "").strip()[:100]
    opp_filter = str(opp_stage or "").strip()
    if opp_filter and opp_filter not in OPP_STAGES:
        raise HTTPException(400, detail="opp_stage 只允许 %s" % " / ".join(x or "（空）" for x in OPP_STAGES))
    con = get_conn(DB)
    try:
        rows = con.execute("""
            SELECT c.id, COALESCE(NULLIF(c.company,''), c.name, '') AS company,
                   COALESCE(c.name,'') AS cand_name, c.location,
                   COALESCE(c.domain,'') AS domain, COALESCE(c.root_domain,'') AS root_domain,
                   COALESCE(c.website,'') AS website,
                   c.tree_node_id, c.bucket, c.verified_email, c.sent_on, c.delivered_on, c.status,
                   d.id AS draft_id, d.recipient_email, d.subject, d.card_date, d.hook_type,
                   d.sku_price_tag, d.route_persona
            FROM candidates c LEFT JOIN outreach_drafts d ON d.id = (
                SELECT d2.id FROM outreach_drafts d2 WHERE d2.candidate_id = c.id
                ORDER BY COALESCE(d2.card_date,'') DESC, d2.id DESC LIMIT 1)
            WHERE COALESCE(c.sent_on,'')<>'' OR COALESCE(c.delivered_on,'')<>'' OR c.status='delivered'
            ORDER BY COALESCE(NULLIF(c.sent_on,''), NULLIF(c.delivered_on,''), '') DESC, c.id DESC
            LIMIT 500""").fetchall()
        latest = {}
        for r in con.execute("SELECT candidate_id, draft_id, result, note, logged_at FROM feedback "
                             "WHERE candidate_id IS NOT NULL ORDER BY id").fetchall():
            if str(r["result"] or "").strip() or str(r["note"] or "").strip():
                latest[r["candidate_id"]] = dict(r)
        opp_rows = _feedback_opp_rows(con)
        opp_by_cid, _ = _latest_opp_maps(opp_rows)
        customers_all = []
        date_counts = {}
        for r in rows:
            item = dict(r)
            item["latest_feedback"] = latest.get(r["id"])
            opp = opp_by_cid.get(r["id"]) or {}
            for k in _OPP_KEYS:
                item[k] = opp.get(k, "")
            disp = str(item.get("delivered_on") or item.get("card_date") or item.get("sent_on") or "").strip()[:10]
            item["card_date_display"] = disp
            if disp:
                date_counts[disp] = date_counts.get(disp, 0) + 1
            customers_all.append(item)
        dates = sorted(date_counts.keys(), reverse=True)
        needle = query_str.lower()
        search_fields = ("company", "cand_name", "recipient_email", "verified_email", "subject",
                         "tree_node_id", "location", "hook_type", "domain", "root_domain", "website",
                         "opp_stage", "opp_need", "next_action")
        customers = []
        for item in customers_all:
            if df and item.get("card_date_display") != df:
                continue
            if opp_filter and item.get("opp_stage") != opp_filter:
                continue
            if needle and needle not in " ".join(str(item.get(k) or "") for k in search_fields).lower():
                continue
            customers.append(item)
        summary = _feedback_summary(con)
    finally:
        con.close()
    return {"customers": customers, "summary": summary, "dates": dates, "date_counts": date_counts,
            "opp_stats": summary.get("opp_stats") if isinstance(summary, dict) else {},
            "total_all": len(customers_all), "total_filtered": len(customers),
            "filter": {"date": df, "q": query_str, "opp_stage": opp_filter}}


def _ensure_customer_chat(con):
    """幂等确保客户对话表存在（缺表先 backup before-customer-chat；旧 outbound 表补 source 列）。"""
    res = migrate_customer_chat(con, db_path=DB, backup_dir=BACKUP_DIR)
    try:
        customer_chat.ensure_outbound_source_schema(con, backup_dir=BACKUP_DIR)
    except Exception as e:  # noqa: BLE001
        print("[workbench] ensure_outbound_source_schema failed: %s: %s" % (type(e).__name__, e),
              file=sys.stderr)
        if isinstance(res, dict):
            res["source_schema_warning"] = "%s: %s" % (type(e).__name__, str(e)[:200])
    return res


def _chat_load_env():
    """读取工作台 .env 的邮箱配置（只用于 IMAP 拉原文 / SMTP 发送，绝不返回给前端）。"""
    try:
        env = llm_client._read_dotenv(ENV_FILE)
    except Exception:  # noqa: BLE001
        return None
    if not (str(env.get("MAIL_USER") or "").strip() and str(env.get("MAIL_PASS") or "").strip()):
        return None
    return env


@app.get("/api/feedback/customers/{candidate_id}/conversation")
def api_feedback_conversation(candidate_id: int):
    con = get_conn(DB)
    try:
        env = _chat_load_env()
        return customer_chat.load_conversation(
            con, candidate_id, env=env,
            mailbox_from=(env or {}).get("MAIL_USER") or "")
    except customer_chat.ChatError as e:
        raise HTTPException(e.status_code, detail=str(e))
    finally:
        con.close()


def _api_feedback_sync_history_body(candidate_id: int, days: int):
    """单客户历史回溯执行体：sync_sent → sync_manual_sent → 扫 INBOX/垃圾箱近 days 天（不受游标限制）。"""
    con = get_conn(DB)
    try:
        _ensure_reply_sync(con)
        _ensure_customer_chat(con)
        cand = con.execute(
            "SELECT id, COALESCE(NULLIF(company,''), name, '') AS company, verified_email, root_domain "
            "FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        if not cand:
            raise HTTPException(404, detail="线索不存在：id=%s" % candidate_id)
        env = _chat_load_env()
        if not env:
            raise HTTPException(400, detail="邮箱配置缺失（.env 需 MAIL_USER / MAIL_PASS / MAIL_IMAP_HOST）")
        warnings = []
        out_buf = io.StringIO()
        sent_rc = None
        try:
            with contextlib.redirect_stdout(out_buf):
                sent_rc = outreach_push.sync_sent(con, env, days=days)
        except Exception as e:  # noqa: BLE001
            warnings.append("sync_sent 失败：%s" % str(e)[:120])
        sent_output = out_buf.getvalue()
        manual = customer_chat.sync_manual_sent(
            con, env, days=days, candidate_id=candidate_id, activity_path=ACTIVITY_FILE)
        manual = manual if isinstance(manual, dict) else {}
        if not manual.get("ok"):
            raise HTTPException(502, detail="同步企邮已发送手动回复失败：%s" % (manual.get("error") or "unknown"))
        hist = reply_sync_tool.sync_replies_history(
            con, env, days=days, candidate_id=candidate_id, activity_path=ACTIVITY_FILE, db_path=DB)
        hist = hist if isinstance(hist, dict) else {}
        if not hist.get("ok"):
            raise HTTPException(502, detail="回溯同步客户来信失败：%s" % (hist.get("error") or "unknown"))
        warnings.extend([str(x) for x in (manual.get("warnings") or [])][:10])
        company = cand["company"] or ""
        manual_new = int(manual.get("new") or 0)
        reply_new = int(hist.get("new") or 0)
        rec = wb_activity.log_activity(
            "reply", candidate_id, "sync_history", company=company, field="history",
            old_val="", new_val="近 %d 天：企邮手动回复 +%d · 客户来信 +%d" % (days, manual_new, reply_new),
            path=ACTIVITY_FILE)
        return {"ok": True, "candidate_id": candidate_id, "company": company, "days": days,
                "sent_sync": {"rc": sent_rc, "output": sent_output}, "manual_added": manual_new, "reply_added": reply_new,
                "manual_sent": manual, "replies": hist, "warnings": warnings,
                "activity": rec, "schedule_note": SCHEDULE_NOTE}
    finally:
        con.close()


@app.post("/api/feedback/customers/{candidate_id}/sync-history")
def api_feedback_sync_history(candidate_id: int, payload: dict = Body(default={})):
    """单客户回溯同步全部往来：默认近 60 天，不受 imap_cursors.last_uid 限制。"""
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    raw_days = payload.get("days", 60)
    if isinstance(raw_days, bool):
        raise HTTPException(400, detail="days 必须是 1–365 的整数")
    try:
        days = int(raw_days)
    except (TypeError, ValueError):
        raise HTTPException(400, detail="days 必须是 1–365 的整数")
    if days < 1 or days > 365:
        raise HTTPException(400, detail="days 必须是 1–365 的整数")
    if not _REPLY_SYNC_MUTEX.acquire(blocking=False):
        raise HTTPException(409, detail="已有回信同步在运行，请稍后重试")
    try:
        try:
            with file_lock(OUT_DIR / ".reply_sync_cron.lock", timeout=1.0):
                return _api_feedback_sync_history_body(candidate_id, days)
        except TimeoutError:
            raise HTTPException(409, detail="已有回信同步在运行（外部 cron 或另一工作进程），请稍后重试")
    finally:
        _REPLY_SYNC_MUTEX.release()


@app.post("/api/feedback/customers/{candidate_id}/ai-reply")
def api_feedback_ai_reply(candidate_id: int, payload: dict = Body(default={})):
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    instruction = str(payload.get("instruction") or "")[:500]
    con = get_conn(DB)
    try:
        env = _chat_load_env()
        return customer_chat.generate_ai_reply(con, candidate_id, instruction=instruction, env=env)
    except customer_chat.ChatError as e:
        raise HTTPException(e.status_code, detail=str(e))
    finally:
        con.close()


@app.post("/api/feedback/customers/{candidate_id}/mail-reply")
def api_feedback_mail_reply(candidate_id: int, payload: dict = Body(...)):
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    con = get_conn(DB)
    try:
        env = _chat_load_env()
        if not env:
            raise HTTPException(400, detail="邮箱配置缺失（.env 需 MAIL_USER / MAIL_PASS / MAIL_IMAP_HOST 或 MAIL_SMTP_HOST）")
        _ensure_customer_chat(con)
        with file_lock(OUT_DIR / ".customer_chat_send.lock", timeout=5.0):
            res = customer_chat.send_chat_email(
                con, candidate_id, payload, env,
                activity_path=ACTIVITY_FILE)
        res["schedule_note"] = SCHEDULE_NOTE
        return res
    except TimeoutError:
        raise HTTPException(409, detail="已有邮件发送操作在进行，请稍后重试")
    except customer_chat.ChatError as e:
        raise HTTPException(e.status_code, detail=str(e))
    finally:
        con.close()


@app.post("/api/feedback")
def api_feedback_add(payload: dict = Body(...)):
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    try:
        candidate_id = int(payload.get("candidate_id"))
    except (TypeError, ValueError):
        raise HTTPException(400, detail="candidate_id 必须是整数")
    has_opp, opp = _parse_opp_payload(payload)
    result_val = str(payload.get("result") or "").strip()
    if not result_val and not has_opp:
        raise HTTPException(400, detail="result 不能为空")
    note = str(payload.get("note") or "")[:2000]
    con = get_conn(DB)
    try:
        if has_opp and not _feedback_has_opp_cols(con):
            migrate_feedback(con, db_path=DB, backup_dir=BACKUP_DIR)
        cand = con.execute("SELECT id, company, name, verified_email, tree_node_id FROM candidates WHERE id=?",
                           (candidate_id,)).fetchone()
        if not cand:
            raise HTTPException(404, detail="线索不存在：id=%s" % candidate_id)
        draft_id = payload.get("draft_id")
        if draft_id is not None:
            try:
                draft_id = int(draft_id)
            except (TypeError, ValueError):
                raise HTTPException(400, detail="draft_id 必须是整数")
            drow = con.execute("SELECT id, candidate_id, recipient_email FROM outreach_drafts WHERE id=?",
                               (draft_id,)).fetchone()
            if not drow:
                raise HTTPException(404, detail="草稿不存在：id=%s" % draft_id)
            if drow["candidate_id"] != candidate_id:
                raise HTTPException(400, detail="draft_id=%s 不属于 candidate_id=%s" % (draft_id, candidate_id))
        else:
            email = str(payload.get("email") or "").strip().lower()
            hit = None
            if email:
                hit = con.execute("SELECT id FROM outreach_drafts WHERE candidate_id=? AND LOWER(recipient_email)=? "
                                  "ORDER BY COALESCE(card_date,'') DESC, id DESC LIMIT 1",
                                  (candidate_id, email)).fetchone()
            if hit is None:
                hit = con.execute("SELECT id FROM outreach_drafts WHERE candidate_id=? "
                                  "ORDER BY COALESCE(card_date,'') DESC, id DESC LIMIT 1",
                                  (candidate_id,)).fetchone()
            draft_id = hit["id"] if hit else None
        drow = con.execute("SELECT recipient_email FROM outreach_drafts WHERE id=?", (draft_id,)).fetchone() \
            if draft_id is not None else None
        email = str(payload.get("email") or (drow["recipient_email"] if drow else "") or cand["verified_email"] or "")
        company = str(payload.get("company") or cand["company"] or cand["name"] or "")
        person = str(payload.get("person") or "")
        logged_at = str(payload.get("logged_at") or date.today().isoformat())
        if has_opp:
            cur = con.execute(
                "INSERT INTO feedback (candidate_id, draft_id, company, person, email, result, note, logged_at, "
                "opp_stage, opp_need, next_action, next_follow_on, loss_reason) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (candidate_id, draft_id, company, person, email, result_val, note, logged_at,
                 opp["opp_stage"], opp["opp_need"], opp["next_action"], opp["next_follow_on"],
                 opp["loss_reason"]))
        else:
            cur = con.execute("INSERT INTO feedback (candidate_id, draft_id, company, person, email, result, note, logged_at) "
                              "VALUES (?,?,?,?,?,?,?,?)",
                              (candidate_id, draft_id, company, person, email, result_val, note, logged_at))
        con.commit()
        fb_id = cur.lastrowid
        summary = _feedback_summary(con)
    finally:
        con.close()
    audit_new = result_val + ((" | " + note) if note else "")
    if has_opp:
        bits = []
        if opp["opp_stage"]:
            bits.append("商机=" + opp["opp_stage"])
        if opp["loss_reason"]:
            bits.append("原因=" + opp["loss_reason"])
        if opp["next_follow_on"]:
            bits.append("跟进=" + opp["next_follow_on"])
        if bits:
            audit_new = (audit_new + " | " if audit_new else "") + "｜".join(bits)
    rec = wb_activity.log_activity("feedback", fb_id, "added", company=company, field="result",
                                   old_val="", new_val=audit_new,
                                   path=ACTIVITY_FILE)
    out = {"ok": True, "id": fb_id, "candidate_id": candidate_id, "draft_id": draft_id,
           "email": email, "result": result_val, "summary": summary, "activity": rec,
           "schedule_note": SCHEDULE_NOTE}
    if has_opp:
        out.update(opp)
    return out


# ─────────────────────────── Touch 2 二次轻跟进（v3.1 阶段 1，纯后端） ───────────────────────────
def _ensure_touch2(con):
    """幂等确保 followup_drafts 表存在（首次创建前先 backup before-touch2）。"""
    return migrate_touch2(con, db_path=DB, backup_dir=BACKUP_DIR)


def _touch2_err(e):
    return HTTPException(getattr(e, "status_code", 400) or 400, detail=str(e))


def _followup_response(row):
    d = touch2.followup_dict(row)
    d.pop("parent_body", None)
    return d


@app.get("/api/followups/eligible")
def api_followups_eligible():
    """只读（?mode=ro）：待跟进清单 + blocked_summary 拦截计数 + upcoming 未满 5 工作日预览数。"""
    con = sqlite3.connect(Path(DB).resolve().as_uri() + "?mode=ro", uri=True)   # 严格只读连接
    try:
        res = touch2.eligible_followups(con)
    finally:
        con.close()
    res["schedule_note"] = SCHEDULE_NOTE
    return res


@app.get("/api/followups")
def api_followups(status: str = "all"):
    con = get_conn(DB)
    try:
        _ensure_touch2(con)
        try:
            res = touch2.list_followups(con, status=status)
        except touch2.Touch2Error as e:
            raise _touch2_err(e)
    finally:
        con.close()
    res["schedule_note"] = SCHEDULE_NOTE
    return res


@app.post("/api/followups/generate")
def api_followup_generate(payload: dict = Body(default={})):
    """调 DeepSeek 生成/重写 Touch 2 草稿并入库（status='draft'，绝不自动推草稿箱）。"""
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    try:
        parent_id = int(payload.get("parent_draft_id"))
    except (TypeError, ValueError):
        raise HTTPException(400, detail="parent_draft_id 必须是整数")
    angle = str(payload.get("angle") or "").strip()
    instruction = str(payload.get("instruction") or "").strip()[:1000]
    con = get_conn(DB)
    try:
        _ensure_touch2(con)
        try:
            ctx = touch2.prepare_generation(con, parent_id, angle, instruction=instruction)
        except touch2.Touch2Error as e:
            raise _touch2_err(e)
    finally:
        con.close()
    try:
        outcome = touch2.generate_with_llm(ctx, instruction)
    except llm_client.LLMConfigError as e:
        raise HTTPException(400, detail=str(e))
    except llm_client.LLMError as e:
        raise HTTPException(502, detail=str(e))
    con = get_conn(DB)
    try:
        _ensure_touch2(con)
        try:
            row = touch2.save_generation(con, ctx, outcome)
        except touch2.Touch2Error as e:
            raise _touch2_err(e)
    finally:
        con.close()
    rec = wb_activity.log_activity(
        "followup", row["id"], "generated", company=row.get("company") or "",
        field=row.get("angle") or "", old_val="",
        new_val="qa=%s attempts=%s | %s" % ("pass" if row.get("qa_passed") else "fail",
                                           outcome.get("attempts"), (row.get("subject") or "")[:50]),
        path=ACTIVITY_FILE)
    res = _followup_response(row)
    res["attempts"] = outcome.get("attempts")
    res["activity"] = rec
    res["schedule_note"] = SCHEDULE_NOTE
    return res


@app.put("/api/followups/{followup_id}")
def api_followup_save(followup_id: int, payload: dict = Body(...)):
    """手工修改主题/正文 → 重算 QA 并落 qa_passed/qa_errors（只允许改 draft）。"""
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    subject = payload.get("subject")
    body = payload.get("body")
    if subject is not None and not isinstance(subject, str):
        raise HTTPException(400, detail="subject 必须是字符串")
    if body is not None and not isinstance(body, str):
        raise HTTPException(400, detail="body 必须是字符串")
    con = get_conn(DB)
    try:
        _ensure_touch2(con)
        try:
            row = touch2.update_followup_text(con, followup_id, subject=subject, body=body)
        except touch2.Touch2Error as e:
            raise _touch2_err(e)
    finally:
        con.close()
    rec = wb_activity.log_activity(
        "followup", followup_id, "edited", company=row.get("company") or "", field="text",
        old_val="", new_val="qa=%s | %s" % ("pass" if row.get("qa_passed") else "fail",
                                           (row.get("subject") or "")[:50]), path=ACTIVITY_FILE)
    res = _followup_response(row)
    res["activity"] = rec
    res["schedule_note"] = SCHEDULE_NOTE
    return res


@app.post("/api/followups/{followup_id}/qa")
def api_followup_qa(followup_id: int, payload: dict = Body(default={})):
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    subject = payload.get("subject")
    body = payload.get("body")
    if subject is not None and not isinstance(subject, str):
        raise HTTPException(400, detail="subject 必须是字符串")
    if body is not None and not isinstance(body, str):
        raise HTTPException(400, detail="body 必须是字符串")
    con = get_conn(DB)
    try:
        _ensure_touch2(con)
        try:
            res = touch2.run_followup_qa(con, followup_id, subject=subject, body=body)
        except touch2.Touch2Error as e:
            raise _touch2_err(e)
    finally:
        con.close()
    res["schedule_note"] = SCHEDULE_NOTE
    return res


@app.post("/api/followups/{followup_id}/push")
def api_followup_push(followup_id: int):
    """二次复查 6 锁 + QA → backup → 同线程推入草稿箱（只替换同收件人同 Re: 主题旧草稿）→ pushed；不代发。"""
    if not _REPLY_SYNC_MUTEX.acquire(blocking=False):
        raise HTTPException(409, detail="已有同步在运行（后台自动同步或手动同步），请稍后重试")
    try:
        con = get_conn(DB)
        try:
            _ensure_touch2(con)
            try:
                pre = touch2.precheck_push(con, followup_id)
            except touch2.Touch2Error as e:
                raise _touch2_err(e)
            if pre["blocked_reasons"]:
                raise HTTPException(409, detail="推箱前二次复查被拦截：%s" % ", ".join(pre["blocked_reasons"]))
            if pre["qa_errors"]:
                now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                con.execute("UPDATE followup_drafts SET qa_passed=0, qa_errors=?, updated_at=? WHERE id=?",
                            (json.dumps(pre["qa_errors"], ensure_ascii=False), now, followup_id))
                con.commit()
                raise HTTPException(409, detail="QA 未通过：" + "；".join(pre["qa_errors"]))
        finally:
            con.close()
        row, parent = pre["row"], pre["parent"]
        # 第 2 步：备份 + 找同收件人同 Re: 主题旧草稿（绝不碰首封）
        backup_db("before-touch2-push", db_path=DB, backup_dir=BACKUP_DIR)
        subject, body = row.get("subject") or "", row.get("body") or ""
        to_addr = row.get("recipient_email") or parent.get("recipient_email") or ""
        in_reply_to = row.get("in_reply_to_message_id") or parent.get("sent_message_id") or ""
        new_mid, deleted, kept, warning, row2 = "", [], [], "", None
        try:
            with mailbox.ImapSession() as sess:
                old = sess.find_old_drafts(to_addr, subject)
                old_uids = [h["uid"] for h in old]
                raw, new_mid = mailbox.build_followup_message(sess.env, to_addr, subject, body, in_reply_to)
                sess.append(raw)                                        # 第 3 步：推新 + 读回确认
                if not sess.find_by_message_id(new_mid):
                    raise mailbox.MailboxError("新草稿读回确认失败（Message-ID=%s），旧草稿保留" % new_mid)
                con = get_conn(DB)
                try:
                    try:
                        row2 = touch2.mark_pushed(con, followup_id, datetime.now().isoformat(timespec="seconds"))
                    except touch2.Touch2Error as e:
                        raise _touch2_err(e)
                finally:
                    con.close()
                if old_uids:                                            # 第 5 步：本地成功后才删旧
                    try:
                        deleted = sess.delete(old_uids)
                    except mailbox.MailboxError as e:
                        kept = old_uids
                        warning = "新草稿已推入，但删除旧草稿失败：%s；旧 UID 保留：%s" % (e, old_uids)
        except HTTPException:
            raise
        except mailbox.MailboxError as e:
            raise HTTPException(502, detail=str(e))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, detail="IMAP 推送失败：%s: %s" % (type(e).__name__, e))
        rec = wb_activity.log_activity(
            "followup", followup_id, "pushed", company=row2.get("company") if row2 else "",
            field="imap_pushed", old_val="draft", new_val="pushed | %s" % (subject or "")[:50],
            path=ACTIVITY_FILE)
        return {"ok": True, "id": followup_id, "status": "pushed",
                "imap_pushed_on": row2.get("imap_pushed_on") if row2 else "",
                "message_id": new_mid, "new_draft_pushed": True,
                "old_drafts_deleted": deleted, "old_drafts_kept": kept, "warning": warning,
                "followup": _followup_response(row2) if row2 else None,
                "activity": rec, "schedule_note": SCHEDULE_NOTE}
    finally:
        _REPLY_SYNC_MUTEX.release()


@app.post("/api/followups/{followup_id}/skip")
def api_followup_skip(followup_id: int, payload: dict = Body(default={})):
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    reason = payload.get("reason") if payload.get("reason") is not None else payload.get("skip_reason")
    if reason is None:
        reason = ""
    if not isinstance(reason, str):
        raise HTTPException(400, detail="reason 必须是字符串")
    con = get_conn(DB)
    try:
        _ensure_touch2(con)
        try:
            row = touch2.skip_followup(con, followup_id, reason)
        except touch2.Touch2Error as e:
            raise _touch2_err(e)
    finally:
        con.close()
    rec = wb_activity.log_activity(
        "followup", followup_id, "skipped", company=row.get("company") or "", field="skip_reason",
        old_val="draft", new_val=(reason or "skipped")[:60], path=ACTIVITY_FILE)
    res = _followup_response(row)
    res["activity"] = rec
    res["schedule_note"] = SCHEDULE_NOTE
    return res


# ─────────────────────────── 活水 v3.3 阶段 3（受控补词 + 沙盒 + 血缘溯源） ───────────────────────────
def _lw_err(e):
    return HTTPException(e.status_code, detail=str(e))


@app.get("/api/living-water/batches")
def api_lw_batches(status: Optional[str] = None, tree_node_id: Optional[str] = None):
    con = get_conn(DB)
    try:
        rows = living_water.list_batches(con, status=status, tree_node_id=tree_node_id)
    except living_water.LivingWaterError as e:
        raise _lw_err(e)
    finally:
        con.close()
    return {"total": len(rows), "items": rows}


@app.get("/api/living-water/batches/{batch_id}")
def api_lw_batch_detail(batch_id: int):
    con = get_conn(DB)
    try:
        data = living_water.get_batch_detail(con, batch_id)
    except living_water.LivingWaterError as e:
        raise _lw_err(e)
    finally:
        con.close()
    return data


@app.post("/api/living-water/propose")
def api_lw_propose(payload: dict = Body(...)):
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    # 两阶段：先在连接内校验并取上下文 → 主动关连接 → 调 DeepSeek → 重开连接落库
    con = get_conn(DB)
    try:
        try:
            ctx = living_water.prepare_propose(
                con, mode=payload.get("mode"), target_tree_node_id=payload.get("target_tree_node_id"),
                parent_tree_node_id=payload.get("parent_tree_node_id"),
                bucket_hint=payload.get("bucket_hint") or "terminal",
                trigger_type=payload.get("trigger_type"),
                hypothesis=payload.get("hypothesis") or "",
                seed_candidate_ids=payload.get("seed_candidate_ids"),
                count=payload.get("count"),
                instruction=payload.get("instruction") or "",
            )
        except living_water.LivingWaterError as e:
            raise _lw_err(e)
    finally:
        con.close()
    try:
        generated = living_water.generate_propose_queries(ctx)
    except living_water.LivingWaterError as e:
        raise _lw_err(e)
    except llm_client.LLMError as e:
        raise HTTPException(502, detail="活水生成失败：%s" % e)
    con = get_conn(DB)
    try:
        res = living_water.save_proposed_batch(con, ctx, generated, actor="user", activity_path=ACTIVITY_FILE)
    except living_water.LivingWaterError as e:
        raise _lw_err(e)
    finally:
        con.close()
    return {"ok": True, "batch": res["batch"], "queries": res["queries"],
            "skipped_duplicates": res.get("skipped_duplicates", 0),
            "dropped_duplicates": res.get("dropped_duplicates", 0),
            "schedule_note": SCHEDULE_NOTE}


@app.patch("/api/living-water/queries/{qid}")
def api_lw_edit_query(qid: int, payload: dict = Body(...)):
    if not isinstance(payload, dict) or "query" not in payload:
        raise HTTPException(400, detail="必须提供 query")
    con = get_conn(DB)
    try:
        try:
            res = living_water.edit_query(con, qid, payload.get("query"),
                                          note=str(payload.get("note") or ""), actor="user",
                                          activity_path=ACTIVITY_FILE)
        except living_water.LivingWaterError as e:
            raise _lw_err(e)
    finally:
        con.close()
    return {"ok": True, "query": res["query"], "unchanged": res.get("unchanged", False)}


@app.delete("/api/living-water/queries/{qid}")
def api_lw_delete_query(qid: int, payload: dict = Body(default={})):
    payload = payload if isinstance(payload, dict) else {}
    con = get_conn(DB)
    try:
        try:
            res = living_water.delete_query(con, qid, note=str(payload.get("note") or ""),
                                            actor="user", activity_path=ACTIVITY_FILE)
        except living_water.LivingWaterError as e:
            raise _lw_err(e)
    finally:
        con.close()
    return {"ok": True, "deleted": True, "query_id": res["query_id"], "query": res["query"]}


@app.post("/api/living-water/batches/{batch_id}/approve")
def api_lw_approve(batch_id: int, payload: dict = Body(default={})):
    payload = payload if isinstance(payload, dict) else {}
    con = get_conn(DB)
    try:
        try:
            out = living_water.approve_batch(con, batch_id, note=str(payload.get("note") or ""),
                                             actor="user", activity_path=ACTIVITY_FILE)
        except living_water.LivingWaterError as e:
            raise _lw_err(e)
    finally:
        con.close()
    return {"ok": True, "batch": out}


@app.post("/api/living-water/batches/{batch_id}/stop")
def api_lw_stop(batch_id: int, payload: dict = Body(default={})):
    payload = payload if isinstance(payload, dict) else {}
    con = get_conn(DB)
    try:
        try:
            out = living_water.stop_batch(con, batch_id, note=str(payload.get("note") or ""),
                                          actor="user", activity_path=ACTIVITY_FILE)
        except living_water.LivingWaterError as e:
            raise _lw_err(e)
    finally:
        con.close()
    return {"ok": True, "batch": out}


@app.post("/api/living-water/batches/{batch_id}/promote")
def api_lw_promote(batch_id: int, payload: dict = Body(default={})):
    payload = payload if isinstance(payload, dict) else {}
    con = get_conn(DB)
    try:
        try:
            out = living_water.promote_batch(con, batch_id, note=str(payload.get("note") or ""),
                                             actor="user", activity_path=ACTIVITY_FILE)
        except living_water.LivingWaterError as e:
            raise _lw_err(e)
    finally:
        con.close()
    return {"ok": True, "batch": out}


@app.post("/api/living-water/batches/{batch_id}/evaluate")
def api_lw_evaluate(batch_id: int, payload: dict = Body(default={})):
    payload = payload if isinstance(payload, dict) else {}
    con = get_conn(DB)
    try:
        try:
            ev = living_water.evaluate_batch(con, batch_id, write_event=True, actor="user",
                                             note=str(payload.get("note") or ""),
                                             activity_path=ACTIVITY_FILE)
        except living_water.LivingWaterError as e:
            raise _lw_err(e)
    finally:
        con.close()
    return {"ok": True, "evaluation": ev, "schedule_note": SCHEDULE_NOTE}


# ─────────────────────────── v4.0-Shadow Phase 2（动态森林 + 影子活水） ───────────────────────────
def _shadow_http_err(e):
    code = int(getattr(e, "status_code", 400) or 400)
    return HTTPException(code, detail=str(e))


def _boost_http_err(e):
    if isinstance(e, shadow_boost.BoostError):
        return JSONResponse(status_code=e.status_code, content=e.to_response())
    return JSONResponse(status_code=500, content={
        "ok": False, "code": "boost_internal_error", "message": "加速接口内部错误",
        "recoverable": True, "next_action": "查看工作台日志后重试", "detail": "加速接口内部错误"})


def _boost_existing_conn():
    shadow_boost.validate_db_paths(SHADOW_DB, DB)
    sp = Path(SHADOW_DB)
    if not sp.is_file():
        raise shadow_boost.BoostError("影子库尚未初始化", 503, "shadow_db_uninitialized",
                                      recoverable=True, next_action="先打开影子实验室初始化影子库")
    con = sqlite3.connect(str(sp), timeout=10)
    con.row_factory = sqlite3.Row
    return con


def _ensure_shadow_db():
    """影子路由统一入口：幂等初始化独立影子库；主库只读。"""
    try:
        return shadow_db.init_shadow_db(db_path=SHADOW_DB, main_db_path=DB, sources_path=SOURCES_FILE)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, detail="影子库初始化失败：%s" % e)


def _shadow_conn():
    return get_conn(SHADOW_DB)


def _shadow_payload_dict(payload):
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="请求体必须是 JSON 对象")
    return payload


@app.get("/api/shadow/forest")
def api_shadow_forest():
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        return shadow_trees.build_forest(con, main_db_path=DB)
    finally:
        con.close()


@app.post("/api/shadow/trees")
def api_shadow_create_tree(payload: dict = Body(...)):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            tmpl = payload.get("template")
            branch_marker = (payload.get("branch_slug") or payload.get("branch")
                             or payload.get("new_branch") or payload.get("parent_id"))
            level = str(payload.get("level") or payload.get("type") or "").strip().lower()
            node_ref = str(payload.get("node_id") or payload.get("id") or "").strip()
            if tmpl and not branch_marker and level not in ("branch", "leaf") and "/" not in node_ref:
                res = shadow_trees.create_tree_template(
                    con, tmpl, activity_path=SHADOW_ACTIVITY_FILE, actor="user")
                return {"ok": True, "trunk": res["trunk"], "branch": res["branch"],
                        "nodes": [res["trunk"], res["branch"]]}
            is_branch = bool(branch_marker) or level in ("branch", "leaf") or "/" in node_ref
            if is_branch:
                trunk = str(payload.get("trunk") or payload.get("trunk_slug") or "").strip()
                bslug = str(payload.get("branch_slug") or payload.get("branch")
                            or payload.get("new_branch") or "").strip()
                parent_id = payload.get("parent_id")
                if node_ref and "/" in node_ref:
                    tpart, bpart = node_ref.split("/", 1)
                    trunk = trunk or tpart
                    bslug = bslug or bpart
                if not trunk and parent_id and "/" in str(parent_id):
                    trunk = str(parent_id).split("/", 1)[0]
                label = str(payload.get("label") or payload.get("name") or bslug).strip()
                node = shadow_trees.create_branch(
                    con, trunk, bslug, label, parent_id=parent_id,
                    hypothesis=str(payload.get("hypothesis") or ""),
                    origin=str(payload.get("origin") or "user"),
                    status=str(payload.get("status") or "sandbox"),
                    activity_path=SHADOW_ACTIVITY_FILE, actor="user")
                return {"ok": True, "node": node, "branch": node}
            slug = str(payload.get("slug") or payload.get("trunk_slug") or payload.get("trunk")
                       or payload.get("id") or payload.get("name") or "").strip()
            label = str(payload.get("label") or payload.get("name") or slug).strip()
            node = shadow_trees.create_trunk(
                con, slug, label, hypothesis=str(payload.get("hypothesis") or ""),
                origin=str(payload.get("origin") or "user"),
                activity_path=SHADOW_ACTIVITY_FILE, actor="user")
            return {"ok": True, "node": node, "trunk": node}
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()


@app.post("/api/shadow/trees/{node_id:path}/promote")
def api_shadow_promote_node(node_id: str, payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            node = shadow_trees.promote_node(
                con, node_id, note=str(payload.get("note") or ""),
                activity_path=SHADOW_ACTIVITY_FILE, actor="user")
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "node": node}


@app.post("/api/shadow/trees/{node_id:path}/prune")
def api_shadow_prune_node(node_id: str, payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            node = shadow_trees.prune_node(
                con, node_id, reason=str(payload.get("reason") or payload.get("note") or ""),
                prune_type=str(payload.get("prune_type") or "pruned_niche"),
                activity_path=SHADOW_ACTIVITY_FILE, actor="user")
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "node": node}


@app.patch("/api/shadow/trees/{node_id:path}")
def api_shadow_patch_node(node_id: str, payload: dict = Body(...)):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    label = payload.get("label") if "label" in payload else payload.get("name")
    weight = payload.get("weight") if "weight" in payload else None
    hypothesis = payload.get("hypothesis") if "hypothesis" in payload else None
    if label is None and weight is None and hypothesis is None:
        raise HTTPException(400, detail="至少提供 label / weight / hypothesis 之一")
    con = _shadow_conn()
    try:
        try:
            node = shadow_trees.update_node(
                con, node_id, label=label, weight=weight, hypothesis=hypothesis,
                activity_path=SHADOW_ACTIVITY_FILE, actor="user")
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "node": node}


@app.get("/api/shadow/batches")
def api_shadow_batches(status: Optional[str] = None, tree_node_id: Optional[str] = None):
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            rows = shadow_trees.list_batches(con, status=status, tree_node_id=tree_node_id)
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"total": len(rows), "items": rows}


@app.get("/api/shadow/batches/{batch_id}")
def api_shadow_batch_detail(batch_id: int):
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            return shadow_trees.get_batch_detail(con, batch_id, main_db_path=DB)
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()


@app.post("/api/shadow/propose")
def api_shadow_propose(payload: dict = Body(...)):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    mode = str(payload.get("mode") or "").strip().lower()
    trunk = (payload.get("trunk") or payload.get("trunk_slug") or payload.get("slug")
             or payload.get("new_trunk"))
    branch_slug = (payload.get("branch_slug") or payload.get("branch")
                   or payload.get("new_branch"))
    label = payload.get("label") or payload.get("name")
    branch_label = payload.get("branch_label") or payload.get("branch_name")
    trunk_label = payload.get("trunk_label") or payload.get("trunk_name")
    con = _shadow_conn()
    try:
        try:
            ctx = shadow_trees.prepare_propose(
                con, mode=mode,
                target_tree_node_id=payload.get("target_tree_node_id"),
                parent_tree_node_id=payload.get("parent_tree_node_id"),
                trunk=trunk, branch_slug=branch_slug, label=label,
                branch_label=branch_label, trunk_label=trunk_label,
                template=payload.get("template"),
                bucket_hint=payload.get("bucket_hint") or "terminal",
                trigger_type=payload.get("trigger_type"),
                hypothesis=payload.get("hypothesis") or "",
                seed_candidate_ids=payload.get("seed_candidate_ids"),
                count=payload.get("count"), instruction=payload.get("instruction") or "",
                today=payload.get("today"), main_db_path=DB)
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    try:
        generated = shadow_trees.generate_propose_queries(ctx)
    except shadow_trees.ShadowTreeError as e:
        raise _shadow_http_err(e)
    except llm_client.LLMError as e:
        raise HTTPException(502, detail="影子活水生成失败：%s" % e)
    con = _shadow_conn()
    try:
        try:
            res = shadow_trees.shadow_save_proposed_batch(
                con, ctx, generated, actor="user", activity_path=SHADOW_ACTIVITY_FILE)
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "batch": res["batch"], "queries": res["queries"],
            "skipped_duplicates": res.get("skipped_duplicates", 0),
            "dropped_duplicates": res.get("dropped_duplicates", 0),
            "tree_nodes_created": res.get("tree_nodes_created", []),
            "schedule_note": SCHEDULE_NOTE}


@app.patch("/api/shadow/queries/{qid}")
def api_shadow_edit_query(qid: int, payload: dict = Body(...)):
    payload = _shadow_payload_dict(payload)
    if "query" not in payload:
        raise HTTPException(400, detail="必须提供 query")
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            res = shadow_trees.edit_query(
                con, qid, payload.get("query"), note=str(payload.get("note") or ""),
                actor="user", activity_path=SHADOW_ACTIVITY_FILE)
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "query": res["query"], "unchanged": res.get("unchanged", False)}


@app.delete("/api/shadow/queries/{qid}")
def api_shadow_delete_query(qid: int, payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            res = shadow_trees.delete_query(
                con, qid, note=str(payload.get("note") or ""), actor="user",
                activity_path=SHADOW_ACTIVITY_FILE)
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "deleted": True, "query_id": res["query_id"], "query": res["query"]}


@app.post("/api/shadow/batches/{batch_id}/approve")
def api_shadow_approve(batch_id: int, payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    job = None
    try:
        try:
            out = shadow_trees.shadow_approve_batch(
                con, batch_id, note=str(payload.get("note") or ""), actor="user",
                activity_path=SHADOW_ACTIVITY_FILE)
            run_now = payload.get("run_now")
            run_now = bool(run_now is True or run_now in (1, "1", "true", "True"))
            if run_now:
                job = shadow_worker.enqueue_job(con, "run_batch",
                                                {"batch_id": int(batch_id), "approved_via": "approve_run_now"})
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
        except shadow_worker.WorkerError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    out_resp = {"ok": True, "batch": out}
    if job is not None:
        out_resp.update({"job": job, "job_id": job.get("id"), "queued": True})
    else:
        out_resp.update({"job": None, "job_id": None, "queued": False})
    return out_resp


@app.post("/api/shadow/batches/{batch_id}/stop")
def api_shadow_stop(batch_id: int, payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        # 加速保留批次：旧停止入口统一进入加速取消流程（prune_node=False）
        try:
            if shadow_boost.batch_locked(con, batch_id):
                out_b = shadow_boost.stop_by_batch(
                    con, batch_id, reason=str(payload.get("note") or "legacy_stop"),
                    actor="user", activity_path=SHADOW_ACTIVITY_FILE)
                return {"ok": True, "boost": out_b, "batch": out_b.get("batches"), "pruned_node": None}
        except shadow_boost.BoostError as e:
            return _boost_http_err(e)
        try:
            out = shadow_trees.shadow_stop_batch(
                con, batch_id, note=str(payload.get("note") or ""),
                prune_node=bool(payload.get("prune_node") is True or payload.get("prune_node") in (1, "1", "true", "True")),
                prune_type=str(payload.get("prune_type") or "pruned_niche"),
                actor="user", activity_path=SHADOW_ACTIVITY_FILE)
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "batch": out, "pruned_node": out.get("pruned_node")}


@app.post("/api/shadow/batches/{batch_id}/promote")
def api_shadow_promote(batch_id: int, payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            out = shadow_trees.shadow_promote_batch(
                con, batch_id, note=str(payload.get("note") or ""), actor="user",
                activity_path=SHADOW_ACTIVITY_FILE)
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "batch": out, "promoted_node": out.get("promoted_node"),
            "trunk_promoted": out.get("trunk_promoted", False)}


@app.post("/api/shadow/batches/{batch_id}/evaluate")
def api_shadow_evaluate(batch_id: int, payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            ev = shadow_trees.evaluate_batch(
                con, batch_id, write_event=True, actor="user",
                note=str(payload.get("note") or ""), activity_path=SHADOW_ACTIVITY_FILE)
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "evaluation": ev, "schedule_note": SCHEDULE_NOTE}


# ─────────────────────────── v4.0-Shadow Phase 3（树谱增强 / 情报雷达 / 实时 Worker） ───────────────────────────
def _shadow_bool(value):
    return value is True or value in (1, "1", "true", "True", "TRUE", "yes", "on")
@app.post("/api/shadow/trees/{node_id:path}/graft")
def api_shadow_graft_bud(node_id: str, payload: dict = Body(...)):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            src_qid = payload.get("source_query_id")
            if src_qid in (None, ""):
                raise HTTPException(400, detail="必须提供 source_query_id")
            try:
                src_qid = int(src_qid)
            except (TypeError, ValueError):
                raise HTTPException(400, detail="source_query_id 必须是整数")
            if src_qid <= 0:
                raise HTTPException(400, detail="source_query_id 必须是正整数")
            node=None
            if "tree_nodes" in {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
                node = con.execute("SELECT * FROM tree_nodes WHERE id=?", (str(node_id),)).fetchone()
            target_trunk = str(payload.get("target_trunk") or payload.get("trunk") or "").strip()
            parent_id = payload.get("parent_id")
            if node is not None:
                nd = dict(node)
                if nd.get("level") == "trunk":
                    target_trunk = target_trunk or nd["id"]
                else:
                    target_trunk = target_trunk or (nd.get("trunk") or "")
                    if not parent_id:
                        parent_id = nd["id"]
            if not target_trunk and "/" in str(node_id):
                target_trunk = str(node_id).split("/", 1)[0]
                if not parent_id:
                    parent_id = str(node_id)
            bslug = str(payload.get("new_branch_slug") or payload.get("branch_slug")
                        or payload.get("slug") or "").strip()
            if not target_trunk or not bslug:
                raise HTTPException(400, detail="必须提供 target_trunk 与 new_branch_slug")
            label = str(payload.get("label") or payload.get("name") or bslug).strip()
            out = shadow_trees.graft_bud(
                con, src_qid, target_trunk, bslug, label, parent_id=parent_id,
                hypothesis=str(payload.get("hypothesis") or ""),
                activity_path=SHADOW_ACTIVITY_FILE, actor="user")
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "node": out, "source_query_id": out.get("source_query_id"),
            "seed_candidate_ids": out.get("seed_candidate_ids") or []}


@app.post("/api/shadow/trees/{node_id:path}/wake")
def api_shadow_wake_node(node_id: str, payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            node = shadow_trees.wake_node(
                con, node_id, signal_id=payload.get("signal_id"),
                reason=str(payload.get("reason") or payload.get("note") or ""),
                activity_path=SHADOW_ACTIVITY_FILE, actor="user")
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "node": node}


@app.get("/api/shadow/radar/signals")
def api_shadow_radar_signals(status: Optional[str] = None, source_type: Optional[str] = None,
                             limit: int = Query(100)):
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        rows = intel_radar.list_signals(con, status=status, source_type=source_type, limit=limit)
    finally:
        con.close()
    return {"total": len(rows), "items": rows}


@app.post("/api/shadow/radar/scan")
def api_shadow_radar_scan(payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            job = shadow_worker.enqueue_job(
                con, "radar_scan",
                {"dry_run": _shadow_bool(payload.get("dry_run")), "manual": True})
        except shadow_worker.WorkerError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "queued": True, "job": job, "job_id": job.get("id")}


@app.post("/api/shadow/radar/signals/{signal_id}/propose")
def api_shadow_radar_propose(signal_id: int, payload: dict = Body(default={})):
    _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            prep = intel_radar._prepare_signal_proposal(con, signal_id, main_db=DB)
        except intel_radar.IntelRadarError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    try:
        proposal = intel_radar.generate_signal_proposal(prep)
    except intel_radar.IntelRadarError as e:
        raise _shadow_http_err(e)
    except llm_client.LLMError as e:
        raise HTTPException(502, detail="情报提案生成失败：%s" % e)
    con2 = _shadow_conn()
    try:
        try:
            res = intel_radar.save_signal_proposal(
                con2, prep, proposal, activity_path=SHADOW_ACTIVITY_FILE, actor="user")
        except intel_radar.IntelRadarError as e:
            raise _shadow_http_err(e)
        except shadow_trees.ShadowTreeError as e:
            raise _shadow_http_err(e)
        except living_water.LivingWaterError as e:
            raise _shadow_http_err(e)
    finally:
        con2.close()
    return res


@app.post("/api/shadow/batches/{batch_id}/run")
def api_shadow_run_batch(batch_id: int, payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        row = con.execute("SELECT id, status FROM living_water_batches WHERE id=?",
                          (int(batch_id),)).fetchone()
        if not row:
            raise HTTPException(404, detail="影子活水批次不存在：id=%s" % batch_id)
        if str(row["status"] or "") not in ("approved", "running", "evaluated"):
            raise HTTPException(409, detail="仅 approved / running / evaluated 批次可执行（当前 %s）" % row["status"])
        if shadow_boost.batch_locked(con, batch_id):
            raise HTTPException(409, detail="该批次已被加速会话保留（batch_reserved），请使用加速控制停止/恢复")
        try:
            job = shadow_worker.enqueue_job(con, "run_batch",
                                            {"batch_id": int(batch_id), "manual": True})
        except shadow_worker.WorkerError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "queued": True, "job": job, "job_id": job.get("id")}


@app.get("/api/shadow/jobs")
def api_shadow_jobs(status: Optional[str] = None, job_type: Optional[str] = None,
                    limit: int = Query(100)):
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        rows = shadow_worker.list_jobs(con, status=status, job_type=job_type, limit=limit)
    finally:
        con.close()
    return {"total": len(rows), "items": rows}


@app.get("/api/shadow/jobs/{job_id}")
def api_shadow_job_detail(job_id: int):
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            job = shadow_worker.get_job(con, job_id)
        except shadow_worker.WorkerError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return job


@app.post("/api/shadow/verify-surplus")
def api_shadow_verify_surplus(payload: dict = Body(default={})):
    """v4.3 去 Reoon：影子抽验入口永久停用，保留兼容路由返回 409 + 稳定错误码。"""
    _ = payload
    return JSONResponse(
        status_code=409,
        content={"ok": False, "error": "SHADOW_VERIFY_DISABLED",
                 "code": "SHADOW_VERIFY_DISABLED",
                 "detail": "影子 Reoon 抽验已停用（SHADOW_VERIFY_DISABLED）；地址验证统一由主轨执行"})


@app.get("/api/shadow/status")
def api_shadow_status():
    _ensure_shadow_db()
    try:
        return shadow_worker.status_payload(db_path=SHADOW_DB, main_db_path=DB)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, detail="影子状态获取失败：%s" % e)


# ─────────────────────────── v4.0-Shadow Phase 4.2 Autopilot 设置 ───────────────────────────
@app.get("/api/shadow/autopilot")
def api_shadow_autopilot_get():
    _ensure_shadow_db()
    try:
        return shadow_worker.autopilot_payload(db_path=SHADOW_DB, main_db_path=DB)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, detail="Autopilot 状态获取失败：%s" % e)


@app.post("/api/shadow/autopilot")
def api_shadow_autopilot_set(payload: dict = Body(...)):
    payload = _shadow_payload_dict(payload)
    allowed = set(shadow_db.SHADOW_SETTING_DEFS.keys())
    updates = {k: v for k, v in payload.items() if k in allowed}
    if not updates:
        raise HTTPException(400, detail="至少提供一个 Autopilot 设置项：%s" % " / ".join(sorted(allowed)))
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            settings = shadow_db.set_shadow_settings(con, updates)
        except ValueError as e:
            raise HTTPException(400, detail=str(e))
    finally:
        con.close()
    out = shadow_worker.autopilot_payload(db_path=SHADOW_DB, main_db_path=DB)
    out["settings"] = settings
    return out


@app.post("/api/shadow/autopilot/run")
def api_shadow_autopilot_run(payload: dict = Body(default={})):
    """手动触发一次性 Autopilot 小预算链：radar_scan → propose → approve → run_batch → verify/prune。

    不修改 autopilot_enabled；只给本次 chain 带 autopilot_once 标记，worker 执行完自动接力。
    """
    payload = _shadow_payload_dict(payload)
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        if shadow_boost.active_run(con):
            raise HTTPException(409, detail="加速会话运行中（boost_active），暂停普通自动一次性链")
    finally:
        con.close()
    try:
        batches = int(payload.get("batches") or 1)
    except (TypeError, ValueError):
        batches = 1
    try:
        queries = int(payload.get("queries") or 4)
    except (TypeError, ValueError):
        queries = 4
    budget = {"batches": max(1, min(2, batches)), "queries": max(1, min(8, queries))}
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            job = shadow_worker.enqueue_job(con, "radar_scan", {
                "dry_run": False, "manual": True, "autopilot_once": True,
                "autopilot_budget": budget, "autopilot": True,
            })
        except shadow_worker.WorkerError as e:
            raise _shadow_http_err(e)
    finally:
        con.close()
    return {"ok": True, "queued": True, "job": job, "job_id": job.get("id"),
            "autopilot_once": True, "autopilot_budget": budget}


# ─────────────────────────── v4.3-S3 单批加速（trial） ───────────────────────────
@app.post("/api/shadow/boost/preview")
def api_shadow_boost_preview(payload: dict = Body(default={})):
    """纯只读预检（零副作用；不批准/不采集/不调用模型）。"""
    try:
        payload = _shadow_payload_dict(payload)
        con = _boost_existing_conn()
        try:
            return shadow_boost.preview_boost(con, payload, shadow_path=SHADOW_DB,
                                              main_db_path=DB)
        finally:
            con.close()
    except shadow_boost.BoostError as e:
        return _boost_http_err(e)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        return _boost_http_err(e)


@app.post("/api/shadow/boost/start")
def api_shadow_boost_start(payload: dict = Body(...)):
    """校验 confirm/manifest_version/request_id 幂等，原子预留+批准+首步入队；返回 202。"""
    try:
        payload = _shadow_payload_dict(payload)
        con = _boost_existing_conn()
        try:
            res = shadow_boost.start_boost(
                con, payload, shadow_path=SHADOW_DB, main_db_path=DB,
                activity_path=SHADOW_ACTIVITY_FILE)
            return JSONResponse(status_code=202, content=res)
        finally:
            con.close()
    except shadow_boost.BoostError as e:
        return _boost_http_err(e)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        return _boost_http_err(e)


@app.get("/api/shadow/boost/runs")
def api_shadow_boost_runs(state: Optional[str] = None, limit: int = Query(20, ge=1, le=100),
                          cursor: Optional[int] = Query(None, ge=1)):
    try:
        shadow_boost.validate_db_paths(SHADOW_DB, DB)
        sp = Path(SHADOW_DB)
        if not sp.is_file():
            worker = {"enabled": False, "running": False, "busy": False}
            return {
                "ok": True, "items": [], "runs": [], "has_more": False, "next_cursor": None,
                "switches": {"shadow_boost_enabled": False, "shadow_compare_enabled": False},
                "daily": {"batches": 0, "queries": 0, "search_requests": 0,
                          "model_requests": 0, "page_requests": 0},
                "limits": dict(shadow_boost.BOOST_DAILY_LIMITS),
                "remaining": dict(shadow_boost.BOOST_DAILY_LIMITS),
                "active_run_id": None, "active": None, "worker": worker,
                "observed_at": shadow_boost._now_iso(), "server_time": shadow_boost._now_iso(),
                "poll_interval_seconds": 30,
            }
        con = _boost_existing_conn()
        try:
            return shadow_boost.list_runs(con, state=state, limit=limit, cursor=cursor)
        finally:
            con.close()
    except shadow_boost.BoostError as e:
        return _boost_http_err(e)
    except Exception as e:  # noqa: BLE001
        return _boost_http_err(e)


@app.get("/api/shadow/boost/runs/{run_id}")
def api_shadow_boost_run_detail(run_id: int):
    try:
        con = _boost_existing_conn()
        try:
            return shadow_boost.get_run_detail(con, run_id)
        finally:
            con.close()
    except shadow_boost.BoostError as e:
        return _boost_http_err(e)
    except Exception as e:  # noqa: BLE001
        return _boost_http_err(e)


@app.post("/api/shadow/boost/runs/{run_id}/control")
def api_shadow_boost_control(run_id: int, payload: dict = Body(...)):
    try:
        payload = _shadow_payload_dict(payload)
        con = _boost_existing_conn()
        try:
            return shadow_boost.control_run(
                con, run_id, payload, activity_path=SHADOW_ACTIVITY_FILE, main_db_path=DB)
        finally:
            con.close()
    except shadow_boost.BoostError as e:
        return _boost_http_err(e)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        return _boost_http_err(e)


# ─────────────────────────── v4.0-Shadow Phase 4（模拟卡池 / 人工晋升 / 审计） ───────────────────────────
@app.get("/api/shadow/cards")
def api_shadow_cards(tree_node_id: Optional[str] = None, verified_only: Optional[str] = None,
                     promoted: str = "all", bucket: Optional[str] = None,
                     contact_kind: Optional[str] = None,
                     limit: int = Query(100)):
    _ensure_shadow_db()
    con = _shadow_conn()
    try:
        try:
            items = shadow_cards.list_shadow_cards(
                con, main_db_path=DB, tree_node_id=tree_node_id,
                verified_only=_shadow_bool(verified_only), promoted=promoted,
                bucket=bucket, contact_kind=contact_kind, limit=limit)
        except shadow_cards.CardError as e:
            raise HTTPException(e.status_code, detail=str(e))
    finally:
        con.close()
    return {"total": len(items), "items": items}


@app.post("/api/shadow/cards/{shadow_cid}/promote")
def api_shadow_promote_card(shadow_cid: str, payload: dict = Body(default={})):
    payload = _shadow_payload_dict(payload)
    try:
        cid = int(str(shadow_cid).strip())
    except (TypeError, ValueError):
        raise HTTPException(400, detail="shadow_cid 必须是正整数")
    if cid <= 0:
        raise HTTPException(400, detail="shadow_cid 必须是正整数")
    # 唯一写主库动作：必须显式 confirm===True（字符串 "true" 不算）
    if payload.get("confirm") is not True:
        raise HTTPException(400, detail="晋升主库必须显式传 confirm=true（人工二次确认）")
    _ensure_shadow_db()
    try:
        res = shadow_cards.promote_shadow_card_to_main(
            cid, main_db_path=DB, shadow_db_path=SHADOW_DB,
            activity_path=SHADOW_ACTIVITY_FILE,
            note=str(payload.get("note") or ""), actor="user")
    except shadow_cards.CardError as e:
        raise HTTPException(e.status_code, detail=str(e))
    except sqlite3.Error as e:
        raise HTTPException(500, detail="晋升主库失败：%s" % e)
    return res


@app.get("/api/shadow/activity")
def api_shadow_activity(limit: int = Query(50)):
    return shadow_cards.read_shadow_activity(activity_path=SHADOW_ACTIVITY_FILE, limit=limit)


# ─────────────────────────── 静态单页（M3） ───────────────────────────
@app.get("/", include_in_schema=False)
def index_page():
    if not STATIC_INDEX.is_file():
        raise HTTPException(404, detail="前端页面不存在：workbench/static/index.html")
    return FileResponse(str(STATIC_INDEX), media_type="text/html; charset=utf-8")
