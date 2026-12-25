"""v4.0-Shadow Phase 3：工作台内置实时 Worker（A 线新增文件）。

- 单任务串行 + 独立文件锁 02-线索/.shadow_worker.lock 消费 shadow_jobs（queued → running → done/failed）；
- 仅子进程调用 B 线脚本并强制 --db 影子库；绝不写主库 / 不调用 daily_card / outreach_push / 发信；
- 3 类 Job：run_batch / verify_surplus / radar_scan；审计写独立 _shadow_activity.jsonl。
"""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, time as dtime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
for _p in (str(ROOT), str(TOOLS)):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT))

import intel_radar  # noqa: E402
import llm_client  # noqa: E402
import verify_api  # noqa: E402
from workbench import activity as wb_activity  # noqa: E402
from workbench import db as wdb  # noqa: E402
from workbench import shadow_db as sdb  # noqa: E402
from workbench import shadow_trees as st  # noqa: E402

SHADOW_DB = sdb.SHADOW_DB
MAIN_DB = sdb.MAIN_DB
SHADOW_ACTIVITY_FILE = ROOT / "02-线索" / "_shadow_activity.jsonl"
SHADOW_LOCK_FILE = ROOT / "02-线索" / ".shadow_worker.lock"
WORKER_ENV = "JIANBING_SHADOW_WORKER"
RESERVE_DAILY = 10
VERIFY_BUDGET = 12
MAX_BACKFILL = 15
JOB_TYPES = ("run_batch", "verify_surplus", "radar_scan", "boost_step")
VERIFY_WINDOW_START = dtime(15, 0)
VERIFY_WINDOW_END = dtime(23, 30)
VERIFY_SCHEDULE_HOUR, VERIFY_SCHEDULE_MINUTE = 15, 30
RADAR_SCHEDULE_HOUR, RADAR_SCHEDULE_MINUTE = 10, 30
VERIFY_SCHEDULE_START = dtime(VERIFY_SCHEDULE_HOUR, VERIFY_SCHEDULE_MINUTE)
VERIFY_SCHEDULE_END = dtime(23, 0)
RADAR_SCHEDULE_START = dtime(RADAR_SCHEDULE_HOUR, RADAR_SCHEDULE_MINUTE)
RADAR_WEEKDAYS = tuple(range(7))  # 默认每日一次；可用 JIANBING_RADAR_WEEKDAYS=0,3 配置
AUTOPILOT_ACTOR = "autopilot"
AUTOPILOT_MAX_PROPOSAL_QUERIES = 4

_WORKER_STATE = {
    "enabled": False, "running": False, "busy": False, "last_run_at": None,
    "last_error": None, "started_at": None, "pid": None, "thread": "shadow-worker",
}
_WORKER_STATE_LOCK = threading.Lock()


class WorkerError(ValueError):
    def __init__(self, message, status_code=400, reason=""):
        super().__init__(message)
        self.status_code = int(status_code)
        self.reason = reason or ""


def _now_iso():
    return datetime.now().isoformat(timespec="seconds")


def _parse_now(now=None):
    if now is None:
        return datetime.now()
    if isinstance(now, datetime):
        return now
    try:
        return datetime.fromisoformat(str(now).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return datetime.now()


def _paths(db_path=None, main_db_path=None, activity_path=None, lock_path=None):
    return (Path(db_path) if db_path else Path(SHADOW_DB),
            Path(main_db_path) if main_db_path else Path(MAIN_DB),
            Path(activity_path) if activity_path else Path(SHADOW_ACTIVITY_FILE),
            Path(lock_path) if lock_path else Path(SHADOW_LOCK_FILE))


def _shadow_conn(db_path=None):
    return wdb.get_conn(db_path or SHADOW_DB)


def shadow_worker_enabled():
    return str(os.environ.get(WORKER_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


def _set_worker_state(**kw):
    with _WORKER_STATE_LOCK:
        _WORKER_STATE.update(kw)


def get_worker_state():
    with _WORKER_STATE_LOCK:
        return dict(_WORKER_STATE)


def _audit(path, job_id, action, detail="", actor="worker"):
    try:
        wb_activity.log_activity("shadow", job_id, action, company="",
                                 field="", old_val="", new_val=str(detail or "")[:500],
                                 actor=actor, path=Path(path))
    except Exception:  # noqa: BLE001
        pass


# ─────────────────────────── 时间门禁 / Reoon 日额 ───────────────────────────
def time_window_gate(now=None):
    t = _parse_now(now)
    tt = t.time()
    in_window = VERIFY_WINDOW_START <= tt <= VERIFY_WINDOW_END
    return {
        "allowed": bool(in_window), "in_window": bool(in_window), "now": t.isoformat(timespec="seconds"),
        "window": "%02d:%02d-%02d:%02d" % (VERIFY_WINDOW_START.hour, VERIFY_WINDOW_START.minute,
                                           VERIFY_WINDOW_END.hour, VERIFY_WINDOW_END.minute),
        "reason": "" if in_window else "outside_window",
    }


def reoon_balance(balance_fn=None):
    """实时读取 3 把 Reoon Key 的日额/instant 余量（只读余额接口，不消耗验证额度）。"""
    keys = list(getattr(verify_api, "KEYS", []) or [])
    fn = balance_fn or getattr(verify_api, "_balance_silent", None)
    out_keys = []
    daily_total = 0
    instant_total = 0
    ok_all = True
    for idx, key in enumerate(keys, 1):
        d = inst = None
        err = ""
        try:
            res = fn(key) if fn else (None, None)
            if isinstance(res, dict):
                d = res.get("remaining_daily_credits", res.get("daily"))
                inst = res.get("remaining_instant_credits", res.get("instant"))
            elif isinstance(res, (tuple, list)) and len(res) >= 2:
                d, inst = res[0], res[1]
        except Exception as e:  # noqa: BLE001
            err = "%s: %s" % (type(e).__name__, e)
        if d is None:
            daily_total += 0
            ok_all = False
            d = 0
        else:
            daily_total += int(d or 0)
        try:
            inst_i = int(inst or 0) if inst is not None else 0
        except (TypeError, ValueError):
            inst_i = 0
        instant_total += inst_i
        out_keys.append({"key_idx": idx, "daily_remaining": int(d or 0),
                         "instant_remaining": inst_i, "ok": not err, "error": err})
    return {"keys": out_keys, "key_count": len(keys), "daily_total": daily_total,
            "instant_total": instant_total, "reserve_daily": RESERVE_DAILY,
            "floor": RESERVE_DAILY, "ok": bool(ok_all)}


def verify_surplus_gate(now=None, balance_fn=None):
    """v4.3 去 Reoon：影子抽验门禁永久关闭（不查余额、不调用任何外部函数）。"""
    _ = (now, balance_fn)
    return {"ok": True, "allowed": False, "in_window": False, "can_run": False,
            "skipped": True, "reason": "policy_disabled",
            "verification_policy": "main_only", "reoon_applicable": False,
            "daily_total": None, "reserve_daily": None, "window": "disabled"}


# ─────────────────────────── shadow_jobs 队列 ───────────────────────────
def _job_dict(row):
    if row is None:
        return None
    d = dict(row)
    for key in ("payload_json", "result_json"):
        try:
            d[key[:-5] if key.endswith("_json") else key] = json.loads(d.get(key) or "{}")
        except (TypeError, ValueError):
            d[key[:-5] if key.endswith("_json") else key] = {}
    return d


def enqueue_job_tx(con, job_type, payload=None, job_key=None):
    """事务内入队（不 commit）：供 shadow_boost 原子批准+首步入队复用。"""
    job_type = str(job_type or "").strip()
    if job_type not in JOB_TYPES:
        raise WorkerError("未知 job_type：%s（可选 %s）" % (job_type, " / ".join(JOB_TYPES)),
                          400, "bad_job_type")
    tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "shadow_jobs" not in tabs:
        raise WorkerError("shadow_jobs 表不存在", 500, "no_table")
    cols = {r[1] for r in con.execute("PRAGMA table_info(shadow_jobs)")}
    now = _now_iso()
    if job_key is not None and "job_key" in cols:
        existing = con.execute("SELECT id FROM shadow_jobs WHERE job_key=?", (str(job_key),)).fetchone()
        if existing:
            return get_job(con, int(existing[0]))
        cur = con.execute(
            "INSERT INTO shadow_jobs (job_type, payload_json, status, log_text, result_json, created_at, job_key) "
            "VALUES (?,?,'queued','','{}',?,?)",
            (job_type, json.dumps(payload or {}, ensure_ascii=False), now, str(job_key)))
    else:
        cur = con.execute(
            "INSERT INTO shadow_jobs (job_type, payload_json, status, log_text, result_json, created_at) "
            "VALUES (?,?,'queued','','{}',?)",
            (job_type, json.dumps(payload or {}, ensure_ascii=False), now))
    jid = int(cur.lastrowid)
    return get_job(con, jid)


def enqueue_job(con, job_type, payload=None, job_key=None):
    job = enqueue_job_tx(con, job_type, payload or {}, job_key=job_key)
    con.commit()
    return job


def get_job(con, job_id):
    row = con.execute("SELECT * FROM shadow_jobs WHERE id=?", (int(job_id),)).fetchone()
    if not row:
        raise WorkerError("shadow job 不存在：id=%s" % job_id, 404, "job_not_found")
    return _job_dict(row)


def list_jobs(con, status=None, job_type=None, limit=100):
    tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "shadow_jobs" not in tabs:
        return []
    where, args = [], []
    if status:
        where.append("status=?")
        args.append(str(status))
    if job_type:
        where.append("job_type=?")
        args.append(str(job_type))
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    lim = max(1, min(int(limit or 100), 500))
    rows = con.execute("SELECT * FROM shadow_jobs" + clause + " ORDER BY id DESC LIMIT ?",
                       tuple(args + [lim])).fetchall()
    return [_job_dict(r) for r in rows]


def job_counts(con):
    tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    out = {"queued": 0, "running": 0, "done": 0, "failed": 0, "total": 0}
    if "shadow_jobs" not in tabs:
        return out
    for r in con.execute("SELECT status, COUNT(*) FROM shadow_jobs GROUP BY status").fetchall():
        out[str(r[0] or "")] = int(r[1] or 0)
        out["total"] += int(r[1] or 0)
    return out


def _job_update(con, job_id, **fields):
    if not fields:
        return
    cols, args = [], []
    for k, v in fields.items():
        if k in ("payload", "result"):
            k = k + "_json"
            v = json.dumps(v if v is not None else {}, ensure_ascii=False)
        cols.append("%s=?" % k)
        args.append(v)
    con.execute("UPDATE shadow_jobs SET %s WHERE id=?" % ", ".join(cols), tuple(args + [int(job_id)]))
    con.commit()


def _has_job_for_date(con, job_type, date_str):
    try:
        rows = con.execute("SELECT payload_json, created_at FROM shadow_jobs WHERE job_type=? "
                           "ORDER BY id DESC LIMIT 200", (job_type,)).fetchall()
    except sqlite3.Error:
        return False
    for r in rows:
        try:
            p = json.loads(r[0] or "{}")
        except (TypeError, ValueError):
            p = {}
        if str(p.get("date") or "") == date_str:
            return True
        if not p.get("date") and str(r[1] or "")[:10] == date_str:
            return True
    return False


def _radar_weekdays():
    """雷达工作日：默认每日（tuple(range(7))）；可用 env JIANBING_RADAR_WEEKDAYS=0,3 覆盖。"""
    raw = str(os.environ.get("JIANBING_RADAR_WEEKDAYS", "") or "").strip()
    if raw:
        try:
            vals = tuple(sorted({int(x.strip()) for x in raw.split(",") if x.strip() != ""}))
        except (TypeError, ValueError):
            vals = ()
        if vals and all(0 <= x <= 6 for x in vals):
            return vals
    return RADAR_WEEKDAYS


def maybe_enqueue_scheduled_jobs(now=None, con=None, db_path=None, main_db_path=None):
    """定时入队（窗口补跑，同日幂等）。v4.3 起影子不再自动入队 verify_surplus，仅保留雷达巡检。"""
    t = _parse_now(now)
    date_str = t.date().isoformat()
    tt = t.time()
    own = con is None
    if own:
        sp, mp, _ap, _lp = _paths(db_path=db_path, main_db_path=main_db_path)
        sdb.init_shadow_db(db_path=sp, main_db_path=mp)
        con = _shadow_conn(sp)
    enqueued = []
    try:
        # 加速会话运行中：暂停普通定时雷达入队（到期不额外补扫、不占用共享资源）
        try:
            from workbench import shadow_boost as _sb  # noqa: PLC0415
            if _sb.active_run(con):
                return {"ok": True, "date": date_str, "enqueued": [],
                        "paused": "boost_active"}
        except Exception:  # noqa: BLE001
            pass
        if t.weekday() in _radar_weekdays() and tt >= RADAR_SCHEDULE_START:
            if not _has_job_for_date(con, "radar_scan", date_str):
                job = enqueue_job(con, "radar_scan", {"date": date_str, "scheduled": True})
                enqueued.append({"job_type": "radar_scan", "job_id": job["id"], "date": date_str})
        return {"ok": True, "date": date_str, "enqueued": enqueued}
    finally:
        if own and con is not None:
            con.close()


enqueue_scheduled_jobs = maybe_enqueue_scheduled_jobs


# ─────────────────────────── 子进程 / 各 Job 执行 ───────────────────────────
def _run_cmd(cmd, runner=None, timeout=900):
    if runner is not None:
        try:
            return runner(cmd, cwd=str(ROOT), timeout=timeout)
        except TypeError:
            return runner(cmd)
    return subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def _res_get(res, name, default=""):
    if isinstance(res, dict):
        return res.get(name, default)
    return getattr(res, name, default)


def _run_step(cmd, runner=None, timeout=900):
    t0 = time.time()
    try:
        res = _run_cmd(cmd, runner=runner, timeout=timeout)
        raw_rc = _res_get(res, "returncode", None)
        if raw_rc is None:
            rc = -1
        else:
            try:
                rc = int(raw_rc)
            except (TypeError, ValueError):
                rc = -1
        out = str(_res_get(res, "stdout", "") or "")
        err = str(_res_get(res, "stderr", "") or "")
    except Exception as e:  # noqa: BLE001
        rc, out, err = 1, "", "%s: %s" % (type(e).__name__, e)
    return {"rc": rc, "stdout": out, "stderr": err,
            "elapsed_ms": int((time.time() - t0) * 1000)}


def _shadow_backfill(con, batch_id, llm_fn=None, limit=MAX_BACKFILL,
                     strict_scope=False, candidate_ids=None, on_call=None):
    """影子库轻量 DeepSeek 背调：补齐 f_what/f_hook/f_pain。

    strict_scope=True 时只处理 candidate_ids 明确范围；空集/无命中直接跳过，绝不回退全库。
    on_call 在每次模型调用发出前触发（加速预算记账）。
    """
    tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "candidates" not in tabs:
        return {"attempted": 0, "updated": 0, "skipped": "no_candidates_table"}
    rows = []
    if strict_scope:
        ids = []
        for x in (candidate_ids or []):
            try:
                ids.append(int(x))
            except (TypeError, ValueError):
                continue
        ids = sorted(set(ids))
        if not ids:
            return {"attempted": 0, "updated": 0, "skipped": "empty_scope", "errors": []}
        ph = ",".join("?" * len(ids))
        try:
            rows = con.execute(
                "SELECT id, name, company, domain, website, bio, "
                "COALESCE(f_what,'') AS f_what, COALESCE(f_hook,'') AS f_hook, "
                "COALESCE(f_pain,'') AS f_pain FROM candidates WHERE id IN (%s) "
                "AND COALESCE(status,'') NOT IN ('rejected','parked_qdd') "
                "ORDER BY id LIMIT ?" % ph, tuple(ids + [int(limit)])).fetchall()
        except sqlite3.Error:
            rows = []
        if not rows:
            return {"attempted": 0, "updated": 0, "skipped": "no_scoped_candidates", "errors": []}
    else:
        try:
            if "candidate_nodes" in tabs and "query_queue" in tabs:
                rows = con.execute(
                    "SELECT DISTINCT c.id, c.name, c.company, c.domain, c.website, c.bio, "
                    "COALESCE(c.f_what,'') AS f_what, COALESCE(c.f_hook,'') AS f_hook, "
                    "COALESCE(c.f_pain,'') AS f_pain "
                    "FROM candidates c JOIN candidate_nodes cn ON cn.candidate_id=c.id "
                    "JOIN query_queue q ON q.id=cn.query_id WHERE q.batch_id=? "
                    "AND (COALESCE(c.f_what,'')='' OR COALESCE(c.f_hook,'')='' OR COALESCE(c.f_pain,'')='') "
                    "ORDER BY c.id LIMIT ?", (int(batch_id), int(limit))).fetchall()
        except sqlite3.Error:
            rows = []
        if not rows:
            try:
                rows = con.execute(
                    "SELECT id, name, company, domain, website, bio, "
                    "COALESCE(f_what,'') AS f_what, COALESCE(f_hook,'') AS f_hook, "
                    "COALESCE(f_pain,'') AS f_pain FROM candidates "
                    "WHERE (COALESCE(f_what,'')='' OR COALESCE(f_hook,'')='' "
                    "OR COALESCE(f_pain,'')='') AND COALESCE(status,'') NOT IN ('rejected','parked_qdd') "
                    "ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
            except sqlite3.Error:
                rows = []
    raw_fn = llm_fn or llm_client.chat_json

    def _call_llm(system, user):
        if callable(on_call):
            try:
                on_call({"kind": "model", "provider": "deepseek"})
            except Exception:  # noqa: BLE001
                pass
        return raw_fn(system, user)
    fn = _call_llm
    attempted = updated = 0
    errors = []
    for row in rows[:int(limit)]:
        r = dict(row) if not isinstance(row, dict) else row
        attempted += 1
        try:
            payload = {"id": r.get("id"), "name": r.get("name") or "", "company": r.get("company") or "",
                       "domain": r.get("domain") or "", "website": r.get("website") or "",
                       "bio": r.get("bio") or "", "f_what": r.get("f_what") or "",
                       "f_hook": r.get("f_hook") or "", "f_pain": r.get("f_pain") or ""}
            data = fn(
                "你是尖兵影子库轻量背调器。只输出严格 JSON：{\"f_what\":\"\",\"f_hook\":\"\",\"f_pain\":\"\"}，"
                "每项一句话、中文、≤120字，不要 markdown。",
                json.dumps(payload, ensure_ascii=False))
            if not isinstance(data, dict):
                continue
            what = str(data.get("f_what") or "").strip()[:1000]
            hook = str(data.get("f_hook") or "").strip()[:1000]
            pain = str(data.get("f_pain") or "").strip()[:1000]
            new_what = r.get("f_what") or what
            new_hook = r.get("f_hook") or hook
            new_pain = r.get("f_pain") or pain
            if (new_what, new_hook, new_pain) != (r.get("f_what"), r.get("f_hook"), r.get("f_pain")):
                con.execute("UPDATE candidates SET f_what=?, f_hook=?, f_pain=? WHERE id=?",
                            (new_what, new_hook, new_pain, int(r["id"])))
                con.commit()
                updated += 1
        except Exception as e:  # noqa: BLE001
            errors.append("%s: %s" % (type(e).__name__, e))
    return {"attempted": attempted, "updated": updated,
            "skipped": "" if attempted else "no_missing_candidates",
            "errors": errors[:3]}


def _refresh_batch_funnels(con, batch_ids=None, limit=10, activity_path=None):
    refreshed = []
    try:
        if batch_ids:
            rows = [int(x) for x in batch_ids]
        else:
            rows = [int(r[0]) for r in con.execute(
                "SELECT id FROM living_water_batches WHERE status IN ('approved','running','evaluated') "
                "ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()]
    except sqlite3.Error:
        rows = []
    for bid in rows:
        try:
            ev = st.evaluate_batch(con, bid, write_event=True, actor="worker",
                                   note="phase3 refresh", activity_path=activity_path)
            refreshed.append({"batch_id": bid, "metrics": ev.get("metrics"),
                              "lone_star_buds": len(ev.get("lone_star_buds") or [])})
        except Exception as e:  # noqa: BLE001
            refreshed.append({"batch_id": bid, "error": "%s: %s" % (type(e).__name__, e)})
    return refreshed


def run_batch_job(con, payload, runner=None, llm_fn=None, db_path=None, main_db_path=None,
                  activity_path=None):
    batch_id = payload.get("batch_id")
    if batch_id in (None, ""):
        raise WorkerError("run_batch 缺少 batch_id", 400, "missing_batch_id")
    batch_id = int(batch_id)
    try:
        from workbench import shadow_boost as _sb  # noqa: PLC0415
        if _sb.batch_locked(con, batch_id):
            raise WorkerError("该批次已被加速会话保留（batch_reserved），请通过加速停止/恢复控制",
                              409, "batch_reserved")
    except WorkerError:
        raise
    except Exception:  # noqa: BLE001
        pass
    sp, mp, ap, _lp = _paths(db_path=db_path, main_db_path=main_db_path, activity_path=activity_path)
    now = _now_iso()
    try:
        con.execute("UPDATE living_water_batches SET status='running', updated_at=? "
                    "WHERE id=? AND status IN ('approved','running')", (now, batch_id))
        con.commit()
    except sqlite3.Error:
        pass
    py = sys.executable or "python"
    tools = ROOT / "tools"
    steps = [
        ("harvest_tavily", [py, str(tools / "harvest_tavily.py"), "--db", str(sp),
                            "--exclude-db", str(mp), "--batch-id", str(batch_id)]),
        ("enrich_candidates", [py, str(tools / "enrich_candidates.py"), "--db", str(sp), "--limit", "60"]),
        ("classify", [py, str(tools / "classify.py"), "--db", str(sp), "--write"]),
        ("deep_probe", [py, str(tools / "deep_probe.py"), "--db", str(sp), "--write"]),
        ("email_hunt", [py, str(tools / "email_hunt.py"), "--db", str(sp), "--limit", "30"]),
    ]
    logs = ["[%s] start run_batch batch=%s" % (now, batch_id)]
    # 失败重试时若本批查询词已被采集消费（pending=0），跳过 harvest_tavily 继续 enrich/评估，
    # 避免重试卡在"队列里没有 pending 查询"rc=1。
    pending_for_batch = None
    try:
        row = con.execute(
            "SELECT COUNT(*) FROM query_queue WHERE batch_id=? AND status='pending' "
            "AND COALESCE(approval_status,'approved')='approved'", (batch_id,)).fetchone()
        pending_for_batch = int(row[0] or 0) if row else 0
    except sqlite3.Error as e:
        pending_for_batch = None
        logs.append("[%s] pending count check failed: %s" % (_now_iso(), e))
    if pending_for_batch == 0:
        logs.append("[%s] harvest_tavily skipped: no pending approved queries for batch=%s" % (
            _now_iso(), batch_id))
    step_results = []
    harvest_fallback = {"used": False, "rc": None, "elapsed_ms": 0}
    ok = True
    failed_step = ""
    run_steps = [s for s in steps if not (pending_for_batch == 0 and s[0] == "harvest_tavily")]
    for idx, (name, cmd) in enumerate(run_steps, 1):
        logs.append("[%s] step %d/%d %s: %s" % (
            _now_iso(), idx, len(run_steps), name, " ".join(str(x) for x in cmd)))
        # enrich_candidates 逐站抓取可能 >15 分钟（websearch 一次补入几十个域名，遇到慢站每站可达 90s），
        # 单独放宽超时到 3600s；其余步骤保持 900s，避免长尾误杀已成功的批次。
        step_timeout = 3600 if name == "enrich_candidates" else 900
        r = _run_step(cmd, runner=runner, timeout=step_timeout)
        step_results.append({"step": name, "rc": r["rc"], "elapsed_ms": r["elapsed_ms"]})
        logs.append("[%s] step %d/%d %s rc=%s elapsed=%dms" % (
            _now_iso(), idx, len(run_steps), name, r["rc"], r["elapsed_ms"]))
        if r["stderr"]:
            logs.append("  stderr: " + r["stderr"].strip()[:1500])
        if r["stdout"]:
            logs.append("  stdout: " + r["stdout"].strip()[-1500:])
        if r["rc"] != 0:
            if name == "harvest_tavily" and r["rc"] == 3:
                # Tavily 432/key 受限：harvest_tavily 干净退出 rc=3，自动切 DeepSeek Search API 兜底。
                fb_cmd = [
                    sys.executable or "python", str(ROOT / "workbench" / "shadow_websearch.py"),
                    "--db", str(sp), "--exclude-db", str(mp), "--batch-id", str(batch_id),
                ]
                logs.append("[%s] harvest_tavily rc=3 → websearch fallback: %s" % (
                    _now_iso(), " ".join(str(x) for x in fb_cmd)))
                fbr = _run_step(fb_cmd, runner=runner)
                step_results.append({"step": "websearch_fallback", "rc": fbr["rc"],
                                     "elapsed_ms": fbr["elapsed_ms"]})
                harvest_fallback = {"used": True, "rc": fbr["rc"],
                                    "elapsed_ms": fbr["elapsed_ms"]}
                logs.append("[%s] fallback websearch_fallback rc=%s elapsed=%dms" % (
                    _now_iso(), fbr["rc"], fbr["elapsed_ms"]))
                if fbr["stderr"]:
                    logs.append("  stderr: " + fbr["stderr"].strip()[:1500])
                if fbr["stdout"]:
                    logs.append("  stdout: " + fbr["stdout"].strip()[-2500:])
                if fbr["rc"] == 0:
                    continue
                ok = False
                failed_step = "websearch_fallback"
                break
            ok = False
            failed_step = name
            break
    backfill = {"attempted": 0, "updated": 0, "skipped": "not_run"}
    evaluation = {}
    if ok:
        logs.append("[%s] shadow backfill (DeepSeek ≤%d 家)" % (_now_iso(), MAX_BACKFILL))
        backfill = _shadow_backfill(con, batch_id, llm_fn=llm_fn, limit=MAX_BACKFILL)
        logs.append("[%s] backfill attempted=%s updated=%s skipped=%s" % (
            _now_iso(), backfill.get("attempted"), backfill.get("updated"), backfill.get("skipped")))
        try:
            evaluation = st.evaluate_batch(con, batch_id, write_event=True, actor="worker",
                                           note="run_batch", activity_path=ap,
                                           main_db_path=mp)
            logs.append("[%s] evaluate batch=%s diagnostics=%s lone_star_buds=%s" % (
                _now_iso(), batch_id, ",".join(evaluation.get("diagnostic_codes") or []) or "无",
                len(evaluation.get("lone_star_buds") or [])))
            con.execute("UPDATE living_water_batches SET status='evaluated', updated_at=? "
                        "WHERE id=? AND status='running'", (_now_iso(), batch_id))
            con.commit()
        except Exception as e:  # noqa: BLE001
            ok = False
            failed_step = failed_step or "evaluate"
            logs.append("[%s] evaluate failed: %s: %s" % (_now_iso(), type(e).__name__, e))
    if not ok:
        try:
            con.execute("UPDATE living_water_batches SET status='failed', updated_at=? "
                        "WHERE id=? AND status='running'", (_now_iso(), batch_id))
            con.commit()
        except sqlite3.Error as e:
            logs.append("[%s] failed-status update failed: %s" % (_now_iso(), e))
    logs.append("[%s] %s run_batch batch=%s" % (_now_iso(), "done" if ok else "failed", batch_id))
    result = {"ok": ok, "skipped": False, "batch_id": batch_id, "failed_step": failed_step,
              "steps": step_results, "backfill": backfill, "websearch_fallback": harvest_fallback,
              "evaluation": {k: evaluation.get(k) for k in (
                  "batch_id", "metrics", "diagnostic_codes", "lone_star_buds", "evaluated_at")}}
    return {"result": result, "log_text": "\n".join(logs)}


def verify_surplus_job(con, payload, runner=None, balance_fn=None, now=None,
                       db_path=None, main_db_path=None, activity_path=None):
    """v4.3 去 Reoon 兼容处理器：旧 queued 抽验一律 skipped(policy_disabled)，零外部调用。"""
    _ = (con, payload, runner, balance_fn, now, db_path, main_db_path, activity_path)
    logs = ["[%s] verify_surplus skipped: reason=policy_disabled (shadow Reoon disabled; main_only)" % _now_iso()]
    return {"result": {"ok": True, "skipped": True, "reason": "policy_disabled",
                       "verification_policy": "main_only", "refreshed": []},
            "log_text": "\n".join(logs)}


def radar_scan_job(con, payload, runner=None, llm_fn=None, db_path=None, main_db_path=None,
                   activity_path=None):
    sp, mp, ap, _lp = _paths(db_path=db_path, main_db_path=main_db_path, activity_path=activity_path)
    logs = ["[%s] start radar_scan shadow=%s main=%s" % (_now_iso(), sp, mp)]
    dry_run = bool(payload.get("dry_run")) if isinstance(payload, dict) else False
    res = intel_radar.run_radar_scan(shadow_db=sp, main_db=mp, dry_run=dry_run)
    logs.append("[%s] radar_scan generated=%s inserted=%s tavily_calls=%s" % (
        _now_iso(), res.get("generated"), res.get("inserted"), res.get("tavily_calls")))
    logs.append("[%s] done radar_scan" % _now_iso())
    out = {k: v for k, v in res.items() if k != "signals"}
    out["ok"] = True
    out["skipped"] = False
    return {"result": out, "log_text": "\n".join(logs)}


def run_job(con, job, runner=None, llm_fn=None, balance_fn=None, now=None,
            db_path=None, main_db_path=None, activity_path=None):
    if isinstance(job, (int, str)):
        job = get_job(con, int(job))
    if isinstance(job, sqlite3.Row):
        job = dict(job)
    job_id = int(job["id"])
    job_type = str(job.get("job_type") or "")
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else None
    if payload is None:
        raw_payload = job.get("payload_json")
        try:
            payload = json.loads(raw_payload) if isinstance(raw_payload, str) and raw_payload.strip() else {}
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
    sp, mp, ap, _lp = _paths(db_path=db_path, main_db_path=main_db_path, activity_path=activity_path)
    started = _now_iso()
    _job_update(con, job_id, status="running", started_at=started, log_text="[%s] claimed %s\n" % (started, job_type))
    _audit(ap, job_id, "job_started", "%s payload=%s" % (job_type, json.dumps(payload, ensure_ascii=False)[:300]))
    summary = ""
    try:
        if job_type == "run_batch":
            out = run_batch_job(con, payload, runner=runner, llm_fn=llm_fn,
                                db_path=sp, main_db_path=mp, activity_path=ap)
        elif job_type == "verify_surplus":
            out = verify_surplus_job(con, payload, runner=runner, balance_fn=balance_fn, now=now,
                                     db_path=sp, main_db_path=mp, activity_path=ap)
        elif job_type == "radar_scan":
            out = radar_scan_job(con, payload, runner=runner, llm_fn=llm_fn,
                                 db_path=sp, main_db_path=mp, activity_path=ap)
        elif job_type == "boost_step":
            from workbench import shadow_boost as _sb  # noqa: PLC0415
            out = _sb.run_step_job(con, payload, runner=runner, llm_fn=llm_fn, now=now,
                                   db_path=sp, main_db_path=mp, activity_path=ap)
        else:
            raise WorkerError("未知 job_type：%s" % job_type, 400, "bad_job_type")
        result = out.get("result") or {}
        log_text = out.get("log_text") or ""
        ok = bool(result.get("ok", True))
        if result.get("skipped") and result.get("reason") == "policy_disabled":
            status = "skipped"
            summary = "skipped: policy_disabled"
        else:
            status = "done" if ok else "failed"
            if result.get("skipped"):
                summary = "skipped: %s" % result.get("reason")
            elif ok:
                summary = "ok"
            else:
                summary = "failed: %s" % (result.get("failed_step") or result.get("error") or "unknown")
        _job_update(con, job_id, status=status, finished_at=_now_iso(), log_text=log_text,
                    result=result)
        _audit(ap, job_id, "job_skipped" if status == "skipped" else ("job_done" if ok else "job_failed"),
               "%s %s" % (job_type, summary))
        return {"ok": ok, "status": status, "job_id": job_id, "result": result, "summary": summary}
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        err = "%s: %s" % (type(e).__name__, e)
        try:
            _job_update(con, job_id, status="failed", finished_at=_now_iso(),
                        log_text=(job.get("log_text") or "") + "\n[%s] ERROR %s" % (_now_iso(), tb),
                        result={"ok": False, "error": err})
        except Exception:  # noqa: BLE001
            pass
        _audit(ap, job_id, "job_failed", "%s %s" % (job_type, err))
        return {"ok": False, "status": "failed", "job_id": job_id,
                "result": {"ok": False, "error": err}, "summary": "failed: " + err}


# ─────────────────────────── Phase 4.2 Autopilot 全自动闭环 ───────────────────────────
def _autopilot_usage(con, date_str=None):
    """当日 autopilot 自动消耗：按 actor='autopilot' 的 approve 事件统计批次数与词数。"""
    date_str = str(date_str or datetime.now().date().isoformat())
    tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    batch_ids = set()
    if "living_water_events" in tabs:
        cols = {r[1] for r in con.execute("PRAGMA table_info(living_water_events)")}
        if {"batch_id", "stage", "actor", "created_at"} <= cols:
            rows = con.execute(
                "SELECT DISTINCT batch_id FROM living_water_events "
                "WHERE stage='approve' AND actor=? AND substr(COALESCE(created_at,''),1,10)=?",
                (AUTOPILOT_ACTOR, date_str)).fetchall()
            batch_ids = {int(r[0]) for r in rows if r[0] is not None}
    queries = 0
    if batch_ids and "query_queue" in tabs:
        ph = ",".join("?" * len(batch_ids))
        queries = int(con.execute(
            "SELECT COUNT(*) FROM query_queue WHERE batch_id IN (%s)" % ph,
            tuple(sorted(batch_ids))).fetchone()[0] or 0)
    return {"date": date_str, "batches": len(batch_ids), "queries": queries,
            "batch_ids": sorted(batch_ids)}


def _autopilot_all_batch_ids(con):
    tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "living_water_events" not in tabs:
        return []
    rows = con.execute(
        "SELECT DISTINCT batch_id FROM living_water_events WHERE stage='approve' AND actor=? "
        "ORDER BY batch_id", (AUTOPILOT_ACTOR,)).fetchall()
    return [int(r[0]) for r in rows if r[0] is not None]


def _autopilot_budget(settings, budget_override=None):
    """生效日预算：普通模式取 shadow_settings；手动一次性链用 budget_override（如 1 批 / 4 词）。"""
    max_b = int((settings or {}).get("max_auto_batches_per_day", 2) or 0)
    max_q = int((settings or {}).get("max_auto_queries_per_day", 8) or 0)
    if isinstance(budget_override, dict):
        try:
            if budget_override.get("batches") is not None:
                max_b = int(budget_override.get("batches"))
            elif budget_override.get("max_batches") is not None:
                max_b = int(budget_override.get("max_batches"))
            if budget_override.get("queries") is not None:
                max_q = int(budget_override.get("queries"))
            elif budget_override.get("max_queries") is not None:
                max_q = int(budget_override.get("max_queries"))
        except (TypeError, ValueError):
            pass
    return max(0, min(10, max_b)), max(0, min(100, max_q))


def _autopilot_top_signal(con):
    tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "intel_signals" not in tabs:
        return None
    row = con.execute(
        "SELECT * FROM intel_signals WHERE status='new' ORDER BY "
        "CASE source_type WHEN 'stock_out' THEN 0 WHEN 'policy' THEN 1 WHEN 'expo' THEN 1 "
        "WHEN 'winner_review' THEN 2 ELSE 3 END, id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def _autopilot_job_payload(extra=None, force=False, budget_override=None):
    out = dict(extra or {})
    out["autopilot"] = True
    if force:
        out["autopilot_once"] = True
        if isinstance(budget_override, dict):
            out["autopilot_budget"] = dict(budget_override)
    return out


def _autopilot_prune_zero_live(con, settings, activity_path, actions, main_db_path=None):
    if not settings.get("auto_prune_zero_live", True):
        return
    for bid in _autopilot_all_batch_ids(con):
        try:
            from workbench import shadow_boost as _sb  # noqa: PLC0415
            if _sb.batch_locked(con, bid):
                actions.append({"action": "prune_skipped", "batch_id": bid,
                                "reason": "batch_reserved_by_boost"})
                continue
        except Exception:  # noqa: BLE001
            pass
        row = con.execute("SELECT * FROM living_water_batches WHERE id=?", (bid,)).fetchone()
        if not row or str(row["status"] or "") != "evaluated":
            continue
        try:
            ev = st.evaluate_batch(con, bid, write_event=False, main_db_path=main_db_path)
        except Exception as e:  # noqa: BLE001
            actions.append({"action": "prune_skipped", "batch_id": bid,
                            "error": "%s: %s" % (type(e).__name__, e)})
            continue
        m = ev.get("metrics") or {}
        qdone, lt = int(m.get("queries_done") or 0), int(m.get("live_terminal") or 0)
        # v4.3 护栏：仅 exploration_v2 完整终态 + 终端桶 + 明确 red（低产出）才允许止损；
        # 超时/限流/预算耗尽/人工停止/无关联候选/渠道批次一律不进入自动剪枝。
        if ev.get("rule_version") != st.EXPLORATION_RULE_VERSION:
            actions.append({"action": "prune_skipped", "batch_id": bid,
                            "reason": "rule_version_not_exploration_v2"})
            continue
        if ev.get("phase") != "complete":
            actions.append({"action": "prune_skipped", "batch_id": bid,
                            "reason": "phase_%s" % ev.get("phase")})
            continue
        if ev.get("bucket") != "terminal" or ev.get("verdict") != "red":
            actions.append({"action": "prune_skipped", "batch_id": bid,
                            "reason": "verdict_%s_bucket_%s" % (ev.get("verdict"), ev.get("bucket"))})
            continue
        counts = ev.get("counts") or {}
        if int(counts.get("R") or 0) != 0:
            actions.append({"action": "prune_skipped", "batch_id": bid, "reason": "related_gt_0"})
            continue
        if qdone < 3 or lt != 0:
            continue
        qrows = st._batch_queries(con, bid)
        words = [str(q.get("query") or "").strip() for q in qrows if str(q.get("query") or "").strip()]
        note = ("autopilot 0存活纯噪音止损 queries_done=%d live_terminal=0 避坑词：%s" % (
            qdone, "; ".join(words[:6]) or "(无)"))[:500]
        try:
            out = st.shadow_stop_batch(
                con, bid, note=note, prune_node=True, prune_type="pruned_query",
                actor=AUTOPILOT_ACTOR, activity_path=activity_path)
        except Exception as e:  # noqa: BLE001
            actions.append({"action": "prune_failed", "batch_id": bid,
                            "error": "%s: %s" % (type(e).__name__, e)})
            continue
        actions.append({"action": "pruned_zero_live", "batch_id": bid,
                        "pruned_node": (out.get("pruned_node") or {}).get("id") or "",
                        "skipped_queries": out.get("skipped_queries", 0)})


def _autopilot_has_verify_job(con, batch_id):
    try:
        rows = con.execute(
            "SELECT payload_json FROM shadow_jobs WHERE job_type='verify_surplus' ORDER BY id DESC LIMIT 200"
        ).fetchall()
    except sqlite3.Error:
        return False
    for r in rows:
        try:
            p = json.loads(r[0] or "{}")
        except (TypeError, ValueError):
            continue
        try:
            if int(p.get("auto_verify_batch_id") or 0) == int(batch_id):
                return True
        except (TypeError, ValueError):
            continue
    return False


def _autopilot_verify_after_batch(con, now, balance_fn, activity_path, force, budget_override, actions):
    """v4.3 去 Reoon：兼容桩，永不入队抽验、永不查余额。"""
    _ = (con, now, balance_fn, activity_path, force, budget_override, actions)
    return


def _autopilot_approve_proposed(con, max_batches, max_queries, usage, now_iso, activity_path,
                                force, budget_override, actions):
    try:
        rows = con.execute(
            "SELECT id FROM living_water_batches WHERE status='proposed' ORDER BY id").fetchall()
    except sqlite3.Error:
        return
    for r in rows:
        bid = int(r[0])
        try:
            from workbench import shadow_boost as _sb  # noqa: PLC0415
            if _sb.batch_locked(con, bid):
                actions.append({"action": "approve_skipped_reserved", "batch_id": bid,
                                "reason": "batch_reserved_by_boost"})
                continue
        except Exception:  # noqa: BLE001
            pass
        if usage["batches"] >= max_batches:
            actions.append({"action": "approve_skipped_quota", "batch_id": bid,
                            "reason": "max_batches", "limit": max_batches})
            break
        try:
            qcnt = int(con.execute(
                "SELECT COUNT(*) FROM query_queue WHERE batch_id=?", (bid,)).fetchone()[0] or 0)
        except sqlite3.Error:
            qcnt = 0
        if qcnt <= 0:
            actions.append({"action": "approve_skipped_empty", "batch_id": bid})
            continue
        if usage["queries"] + qcnt > max_queries:
            actions.append({"action": "approve_skipped_quota", "batch_id": bid,
                            "reason": "max_queries", "limit": max_queries})
            continue
        try:
            st.shadow_approve_batch(
                con, bid, note="autopilot auto approve", actor=AUTOPILOT_ACTOR,
                activity_path=activity_path, now=now_iso)
        except Exception as e:  # noqa: BLE001
            actions.append({"action": "approve_failed", "batch_id": bid,
                            "error": "%s: %s" % (type(e).__name__, e)})
            continue
        try:
            job = enqueue_job(con, "run_batch", _autopilot_job_payload(
                {"batch_id": bid, "approved_via": "autopilot"},
                force=force, budget_override=budget_override))
        except Exception as e:  # noqa: BLE001
            actions.append({"action": "run_batch_enqueue_failed", "batch_id": bid,
                            "error": "%s: %s" % (type(e).__name__, e)})
            continue
        usage["batches"] += 1
        usage["queries"] += qcnt
        _audit(activity_path, job["id"], "autopilot_run_batch_queued",
               "batch=%s job=%s queries=%d" % (bid, job["id"], qcnt), actor=AUTOPILOT_ACTOR)
        actions.append({"action": "approved", "batch_id": bid, "job_id": job["id"],
                        "queries": qcnt})


def _autopilot_safe_slug(value, fallback):
    # 下游 _validate_slug 只接受 ASCII [a-z0-9_-]；中文等非 ASCII 一律替换为 '-'
    s = "".join(c if ((c.isascii() and c.isalnum()) or c in "-_") else "-"
                for c in str(value or "").lower())
    s = s.strip("-_")
    return (s or fallback)[:56]


def _autopilot_propose_signal(con, signal_row, max_queries, main_db_path, activity_path, llm_fn=None):
    sig_id = int(signal_row["id"])
    prep = intel_radar._prepare_signal_proposal(con, sig_id, main_db=main_db_path)
    proposal = intel_radar.generate_signal_proposal(prep, llm_fn=llm_fn)
    qs = [str(x or "").strip() for x in (proposal.get("queries") or []) if str(x or "").strip()]
    qs = qs[:max(1, int(max_queries))]
    if not qs:
        raise intel_radar.IntelRadarError("LLM 未生成可用查询词", 409, "no_new_queries")
    proposal["queries"] = qs
    ptype = str(proposal.get("proposal_type") or "new_tree").strip().lower()
    if ptype not in ("new_tree", "new_branch", "wake_dormant"):
        ptype = "new_tree"
    proposal["proposal_type"] = ptype
    if ptype in ("new_tree", "new_branch"):
        trunk = str(proposal.get("trunk") or signal_row.get("suggested_trunk") or "").strip()
        if not trunk:
            trunk = _autopilot_safe_slug(signal_row.get("suggested_trunk"), "auto_probe")
        proposal["trunk"] = _autopilot_safe_slug(trunk, "auto_probe")
        proposal["branch_slug"] = _autopilot_safe_slug(
            proposal.get("branch_slug") or ("auto-%s" % sig_id), "auto-%s" % sig_id)
    # 自动起草防撞：LLM 提议 new_tree 但树干已存在 → 降级 new_branch；分支已存在 → 加唯一后缀重试
    for attempt in range(4):
        try:
            return intel_radar.save_signal_proposal(
                con, prep, proposal, activity_path=activity_path, actor=AUTOPILOT_ACTOR)
        except st.ShadowTreeError as e:
            reason = getattr(e, "reason", "")
            if reason == "trunk_exists" and proposal.get("proposal_type") == "new_tree":
                proposal["proposal_type"] = "new_branch"
                if not proposal.get("branch_slug"):
                    proposal["branch_slug"] = "auto-%s" % sig_id
                continue
            if reason == "node_exists":
                base = str(proposal.get("branch_slug") or "auto")
                proposal["branch_slug"] = _autopilot_safe_slug(
                    "%s-auto%s%d" % (base[:28], sig_id, attempt + 1), "auto-%s-%d" % (sig_id, attempt + 1))
                continue
            raise
    raise st.ShadowTreeError("自动起草分支名多次冲突（signal=%s）" % sig_id, 409, "node_exists")


def autopilot_tick(con, now=None, force=False, budget_override=None,
                   db_path=None, main_db_path=None, activity_path=None,
                   runner=None, llm_fn=None, balance_fn=None):
    """Autopilot 单次接力：废枝止损 → 窗口内抽验 → 自动审批拟批 → 自动起草 top 信号提案。

    - 默认仅在 shadow_settings.autopilot_enabled=true 时工作；
    - force=True（手动「立即巡检并自动种树」一次性链）不受开关影响，但受 budget_override 小预算约束；
    - 所有动作 actor='autopilot'，只写影子库，不自动晋升。
    """
    _ = runner
    sp, mp, ap, _lp = _paths(db_path=db_path, main_db_path=main_db_path, activity_path=activity_path)
    # 加速会话运行中：暂停普通自动新提案/新批准（不改永久额度，不接管保留批次）
    try:
        from workbench import shadow_boost as _sb  # noqa: PLC0415
        _active_boost = _sb.active_run(con)
        if _active_boost:
            return {"ok": True, "paused": "boost_active", "enabled": False,
                    "forced": bool(force), "actions": [], "max_batches": 0, "max_queries": 0,
                    "active_boost_run_id": _active_boost.get("id")}
    except Exception:  # noqa: BLE001
        pass
    settings = sdb.get_shadow_settings(con)
    enabled = bool(settings.get("autopilot_enabled"))
    tnow = _parse_now(now)
    date_str = tnow.date().isoformat()
    now_iso = tnow.isoformat(timespec="seconds")
    usage = _autopilot_usage(con, date_str)
    result = {"ok": True, "enabled": enabled, "forced": bool(force), "date": date_str,
              "actions": [], "max_batches": 0, "max_queries": 0,
              "active_sandbox": st._active_sandbox_count(con), "settings": settings}
    if not force and not enabled:
        result["usage"] = usage
        return result
    max_b, max_q = _autopilot_budget(settings, budget_override)
    actions = result["actions"]
    result.update({"max_batches": max_b, "max_queries": max_q})
    try:
        _autopilot_prune_zero_live(con, settings, ap, actions, main_db_path=main_db_path)
    except Exception as e:  # noqa: BLE001
        actions.append({"action": "prune_error", "error": "%s: %s" % (type(e).__name__, e)})
    # v4.3 去 Reoon：autopilot_tick 不再调用 _autopilot_verify_after_batch / 查 Reoon 余额
    usage = _autopilot_usage(con, date_str)
    _autopilot_approve_proposed(con, max_b, max_q, usage, now_iso, ap,
                                force, budget_override, actions)
    # 情报 → 自动起草提案（Top1 高优先未处理信号；每次 ≤4 词；受日预算与沙盒上限约束）
    usage = _autopilot_usage(con, date_str)
    remaining_q = max_q - usage["queries"]
    if (usage["batches"] < max_b and remaining_q >= 1
            and st._active_sandbox_count(con) < st.MAX_ACTIVE_SANDBOX):
        sig = _autopilot_top_signal(con)
        if sig:
            try:
                res = _autopilot_propose_signal(
                    con, sig, min(AUTOPILOT_MAX_PROPOSAL_QUERIES, remaining_q),
                    mp, ap, llm_fn=llm_fn)
                batch_id = int(((res.get("batch") or {}).get("id")) or 0)
                actions.append({"action": "proposed", "batch_id": batch_id,
                                "signal_id": sig.get("id"), "source_type": sig.get("source_type"),
                                "queries": len(res.get("queries") or [])})
                # 提案 → 自动审批并秒跑（仅当本批在预算与沙盒上限内）
                usage = _autopilot_usage(con, date_str)
                _autopilot_approve_proposed(con, max_b, max_q, usage, now_iso, ap,
                                            force, budget_override, actions)
            except Exception as e:  # noqa: BLE001
                _audit(ap, sig.get("id") or 0, "autopilot_propose_failed",
                       "%s: %s" % (type(e).__name__, e), actor=AUTOPILOT_ACTOR)
                actions.append({"action": "propose_failed", "signal_id": sig.get("id"),
                                "error": "%s: %s" % (type(e).__name__, e)})
    result["usage"] = _autopilot_usage(con, date_str)
    result["active_sandbox"] = st._active_sandbox_count(con)
    return result


def autopilot_payload(con=None, db_path=None, main_db_path=None, now=None):
    """GET /api/shadow/autopilot 返回：settings + 今日自动配额使用 + 活跃沙盒/待审批信号。"""
    sp, _mp, _ap, _lp = _paths(db_path=db_path, main_db_path=main_db_path)
    own = con is None
    if own:
        if not sp.is_file():
            sdb.init_shadow_db(db_path=sp, main_db_path=_mp)
        con = _shadow_conn(sp)
    try:
        settings = sdb.get_shadow_settings(con)
        tnow = _parse_now(now)
        date_str = tnow.date().isoformat()
        usage = _autopilot_usage(con, date_str)
        max_b = int(settings.get("max_auto_batches_per_day", 2) or 0)
        max_q = int(settings.get("max_auto_queries_per_day", 8) or 0)
        tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        new_signals = proposed = 0
        if "intel_signals" in tabs:
            new_signals = int(con.execute(
                "SELECT COUNT(*) FROM intel_signals WHERE status='new'").fetchone()[0] or 0)
        if "living_water_batches" in tabs:
            proposed = int(con.execute(
                "SELECT COUNT(*) FROM living_water_batches WHERE status='proposed'").fetchone()[0] or 0)
        return {
            "ok": True, "generated_at": _now_iso(), "date": date_str,
            "settings": settings, "autopilot_enabled": bool(settings.get("autopilot_enabled")),
            "usage": {"date": date_str, "batches": usage["batches"], "queries": usage["queries"],
                      "max_batches": max_b, "max_queries": max_q,
                      "remaining_batches": max(0, max_b - usage["batches"]),
                      "remaining_queries": max(0, max_q - usage["queries"]),
                      "batch_ids": usage["batch_ids"]},
            "active_sandbox": st._active_sandbox_count(con),
            "max_active_sandbox": st.MAX_ACTIVE_SANDBOX,
            "new_signals": new_signals, "proposed_batches": proposed,
            "queue": job_counts(con),
        }
    finally:
        if own and con is not None:
            con.close()


def _autopilot_after_job_safe(con, job_payload=None, now=None, runner=None, llm_fn=None,
                              balance_fn=None, db_path=None, main_db_path=None, activity_path=None):
    payload = job_payload if isinstance(job_payload, dict) else {}
    # 加速步骤完成后绝不连带触发普通自动审批/提案/剪枝
    if payload.get("boost_run_id") is not None or payload.get("job_source") == "shadow_boost":
        return {"ok": True, "skipped": "boost_step"}
    force = bool(payload.get("autopilot_once"))
    budget = payload.get("autopilot_budget") if isinstance(payload.get("autopilot_budget"), dict) else None
    try:
        return autopilot_tick(con, now=now, force=force, budget_override=budget,
                              db_path=db_path, main_db_path=main_db_path,
                              activity_path=activity_path, runner=runner,
                              llm_fn=llm_fn, balance_fn=balance_fn)
    except Exception as e:  # noqa: BLE001
        _audit(activity_path or SHADOW_ACTIVITY_FILE, 0, "autopilot_error",
               "%s: %s" % (type(e).__name__, e), actor=AUTOPILOT_ACTOR)
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def run_once(db_path=None, main_db_path=None, activity_path=None, lock_path=None,
             runner=None, llm_fn=None, balance_fn=None, now=None):
    """在独立锁下认领并串行执行一个 queued shadow_job。"""
    sp, mp, ap, lp = _paths(db_path=db_path, main_db_path=main_db_path,
                            activity_path=activity_path, lock_path=lock_path)
    try:
        lock_cm = wdb.file_lock(lp, timeout=0.5)
        lock_cm.__enter__()
    except TimeoutError:
        return {"ok": False, "skipped": "lock_busy"}
    try:
        _set_worker_state(busy=True, last_run_at=None, last_error=None)
        con = _shadow_conn(sp)
        try:
            try:
                tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "shadow_jobs" not in tabs:
                    return {"ok": False, "skipped": "no_jobs_table"}
                if con.in_transaction:
                    con.rollback()
                con.execute("BEGIN IMMEDIATE")
                row = con.execute("SELECT * FROM shadow_jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
                if not row:
                    con.commit()
                    _autopilot_after_job_safe(
                        con, job_payload=None, now=now, runner=runner, llm_fn=llm_fn,
                        balance_fn=balance_fn, db_path=sp, main_db_path=mp, activity_path=ap)
                    _set_worker_state(busy=False)
                    return {"ok": True, "job": None}
                jid = int(row["id"])
                started = _now_iso()
                con.execute("UPDATE shadow_jobs SET status='running', started_at=? WHERE id=?", (started, jid))
                con.commit()
                job = get_job(con, jid)
            except Exception as e:  # noqa: BLE001
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
                _set_worker_state(busy=False, last_error="%s: %s" % (type(e).__name__, e))
                return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            res = run_job(con, job, runner=runner, llm_fn=llm_fn, balance_fn=balance_fn,
                          now=now, db_path=sp, main_db_path=mp, activity_path=ap)
            if str(job.get("job_type") or "") != "boost_step":
                _autopilot_after_job_safe(
                    con, job_payload=job.get("payload") if isinstance(job.get("payload"), dict) else None,
                    now=now, runner=runner, llm_fn=llm_fn, balance_fn=balance_fn,
                    db_path=sp, main_db_path=mp, activity_path=ap)
            _set_worker_state(busy=False, last_run_at=_now_iso(),
                              last_error=None if res.get("ok") else res.get("summary"))
            return res
        finally:
            con.close()
    finally:
        try:
            lock_cm.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            pass
        _set_worker_state(busy=False)


def run_worker_loop(stop_event, interval=5.0, db_path=None, main_db_path=None,
                    activity_path=None, lock_path=None, runner=None, llm_fn=None,
                    balance_fn=None, now_fn=None):
    sp, mp, ap, lp = _paths(db_path=db_path, main_db_path=main_db_path,
                            activity_path=activity_path, lock_path=lock_path)
    _set_worker_state(enabled=True, running=True, busy=False, started_at=_now_iso(),
                      pid=os.getpid(), last_error=None)
    try:
        try:
            if sp.is_file() or mp.is_file():
                sdb.init_shadow_db(db_path=sp, main_db_path=mp)
        except Exception:  # noqa: BLE001
            pass
        while not stop_event.is_set():
            try:
                now = now_fn() if now_fn else datetime.now()
                con = _shadow_conn(sp)
                try:
                    try:
                        maybe_enqueue_scheduled_jobs(now=now, con=con)
                    except Exception:  # noqa: BLE001
                        pass
                finally:
                    con.close()
                run_once(db_path=sp, main_db_path=mp, activity_path=ap, lock_path=lp,
                         runner=runner, llm_fn=llm_fn, balance_fn=balance_fn,
                         now=now_fn() if now_fn else None)
                try:
                    from workbench import shadow_boost as _sb  # noqa: PLC0415
                    _sb.tick_boost(db_path=sp, main_db_path=mp, activity_path=ap,
                                   now=now_fn() if now_fn else None)
                except Exception:  # noqa: BLE001
                    pass
            except Exception as e:  # noqa: BLE001  # 单轮异常绝不杀线程
                _set_worker_state(last_error="%s: %s" % (type(e).__name__, e), busy=False)
            if stop_event.wait(max(0.05, float(interval))):
                break
    finally:
        _set_worker_state(enabled=False, running=False, busy=False)


def worker_status(db_path=None):
    sp, _mp, _ap, _lp = _paths(db_path=db_path)
    stt = get_worker_state()
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0, "total": 0}
    try:
        if sp.is_file():
            con = sqlite3.connect(str(sp), timeout=5)
            con.row_factory = sqlite3.Row
            try:
                counts = job_counts(con)
            finally:
                con.close()
    except sqlite3.Error:
        pass
    return {"enabled": bool(stt.get("enabled")) or shadow_worker_enabled(),
            "running": bool(stt.get("running")), "busy": bool(stt.get("busy")),
            "last_run_at": stt.get("last_run_at"), "last_error": stt.get("last_error"),
            "started_at": stt.get("started_at"), "pid": stt.get("pid"),
            "thread": stt.get("thread"), "queue": counts, "jobs": counts}


def status_payload(db_path=None, main_db_path=None, balance_fn=None, now=None):
    """GET /api/shadow/status：Worker 运行态 + 队列数；v4.3 起不查 Reoon 余额（余额 null/不适用）。"""
    _ = (balance_fn, now)
    sp, mp, _ap, _lp = _paths(db_path=db_path, main_db_path=main_db_path)
    ws = worker_status(sp)
    return {
        "ok": True, "generated_at": _now_iso(), "worker": ws,
        "queue": ws.get("queue") or {}, "jobs": ws.get("jobs") or ws.get("queue") or {},
        "reoon": None, "reserve_daily": None, "daily_total": None,
        "verification_policy": "main_only", "reoon_applicable": False,
        "verify_surplus_disabled": True,
        "verify_surplus_error_code": "SHADOW_VERIFY_DISABLED",
        "verify_surplus_window": {"allowed": False, "in_window": False,
                                  "reason": "policy_disabled", "window": "disabled",
                                  "now": _now_iso()},
        "verify_surplus_can_run": False,
        "worker_running": ws.get("running"), "worker_enabled": ws.get("enabled"),
        "queue_queued": (ws.get("queue") or {}).get("queued", 0),
        "queue_running": (ws.get("queue") or {}).get("running", 0),
    }


# 兼容便捷别名
process_one_job = run_once
run_one = run_once
enqueue_daily_jobs = maybe_enqueue_scheduled_jobs
schedule_due_jobs = maybe_enqueue_scheduled_jobs


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="v4.0-Shadow Phase 3 工作台实时 Worker（串行消费 shadow_jobs）")
    ap.add_argument("--once", action="store_true", help="只执行一个 queued job 后退出")
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--db", default=str(SHADOW_DB))
    ap.add_argument("--main-db", default=str(MAIN_DB))
    a = ap.parse_args(argv)
    sdb.init_shadow_db(db_path=Path(a.db), main_db_path=Path(a.main_db))
    if a.once:
        print(json.dumps(run_once(db_path=a.db, main_db_path=a.main_db), ensure_ascii=False, indent=2))
        return 0
    ev = threading.Event()
    th = threading.Thread(target=run_worker_loop, args=(ev,),
                          kwargs={"interval": a.interval, "db_path": a.db, "main_db_path": a.main_db},
                          name="shadow-worker", daemon=True)
    th.start()
    try:
        while th.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        ev.set()
        th.join(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
