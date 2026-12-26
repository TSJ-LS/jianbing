"""v4.3-S3 单批加速最小可交付版（trial only；compare / channel / Reoon / Hunter 锁定）。

边界：
- 复用既有单 Worker（.shadow_worker.lock + run_once 串行）；不新建第二个 Worker；
- 只写影子库，不写主库、不调用 Reoon/Hunter/SMTP；
- 默认开关 shadow_boost_enabled=false / shadow_compare_enabled=false；
- 所有外部调用前先原子登记用量；失败/超时/未知照计；
- 会话状态机：queued/running/waiting/stopping/interrupted + completed/partial/cancelled/failed。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from workbench import shadow_db as sdb
from workbench import shadow_trees as st
from workbench import shadow_websearch as sww

SHANGHAI = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
logger = logging.getLogger(__name__)

PROFILE_LIMITS = {
    "trial": {"batches": 1, "max_queries": 4, "minutes": 60},
    "compare": {"batches": 2, "max_queries": 8, "minutes": 120},
}
PER_BATCH_LIMITS = {
    "max_domains": 24,
    "deep_probe": 6,
    "email_hunt": 4,
    "model_companies": 4,
    "search_requests": 12,
    "model_requests": 6,
    "page_requests": 120,
    "first_round_per_query": 2,
    "first_round_max_domains": 8,
}
BOOST_DAILY_LIMITS = {
    "batches": 2,
    "queries": 8,
    "search_requests": 24,
    "model_requests": 12,
    "page_requests": 240,
}
SHADOW_REOON_REQUESTS = 0
TRIAL_STEPS = ("harvest", "enrich", "classify", "deep_probe", "email_hunt", "backfill", "finalize")
DEEP_PROBE_STEP_DOMAINS = 2
ACTIVE_STATES = tuple(sdb.BOOST_ACTIVE_STATES)
TERMINAL_STATES = tuple(sdb.BOOST_TERMINAL_STATES)
MIN_REMAINING_SECONDS = 15 * 60
HEARTBEAT_STALE_SECONDS = 90
DEFAULT_PROTECT_WINDOWS = "07:00-07:35,08:15-08:30,13:00-14:25"


class BoostError(ValueError):
    def __init__(self, message, status_code=400, code="boost_error", recoverable=True,
                 next_action="", extra=None):
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code or "boost_error")
        self.message = str(message)
        self.recoverable = bool(recoverable)
        self.next_action = str(next_action or "")
        self.extra = extra or {}

    def to_response(self):
        body = {"ok": False, "code": self.code, "message": self.message,
                "recoverable": self.recoverable, "next_action": self.next_action,
                "detail": self.message}
        if isinstance(self.extra, dict):
            for k, v in self.extra.items():
                if k not in body:
                    body[k] = v
        return body


def _now_dt(now=None):
    if isinstance(now, datetime):
        dt = now
    elif isinstance(now, str) and now.strip():
        try:
            dt = datetime.fromisoformat(now.strip().replace("Z", "+00:00"))
        except ValueError:
            dt = datetime.now()
    else:
        dt = datetime.now()
    if dt.tzinfo is not None:
        dt = dt.astimezone(SHANGHAI).replace(tzinfo=None)
    return dt.replace(microsecond=0)


def _iso(dt):
    return dt.replace(microsecond=0).isoformat()


def _parse_dt(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(SHANGHAI).replace(tzinfo=None)
    return dt.replace(microsecond=0)


def _now_iso(now=None):
    return _iso(_now_dt(now))


def _rowdict(row):
    return dict(row) if row is not None else {}


def _read_json_map(value):
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        out = json.loads(str(value))
        return out if isinstance(out, dict) else {}
    except (TypeError, ValueError):
        return {}


def _read_json_list(value):
    if isinstance(value, list):
        return value
    if not value:
        return []
    try:
        out = json.loads(str(value))
        return out if isinstance(out, list) else []
    except (TypeError, ValueError):
        return []


def _begin_immediate(con):
    if con.in_transaction:
        con.rollback()
    con.execute("BEGIN IMMEDIATE")


def _table_names(con):
    try:
        return {str(r[0]) for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    except sqlite3.Error:
        return set()


def _audit(activity_path, run_id, action, detail="", actor="shadow_boost"):
    if not activity_path:
        return
    try:
        from workbench import activity as wb_activity  # noqa: PLC0415
        wb_activity.log_activity("shadow", int(run_id or 0), action, company="",
                                 field="", old_val="", new_val=str(detail or "")[:500],
                                 actor=actor, path=Path(activity_path))
    except Exception:  # noqa: BLE001
        pass


def validate_db_paths(shadow_db_path, main_db_path):
    """B06 路径守卫：空路径/同一文件/主库不可读立即拒绝，绝不静默回退默认主库。"""
    if shadow_db_path is None or not str(shadow_db_path).strip():
        raise BoostError("影子库路径为空，拒绝执行", 400, "empty_db_path",
                         recoverable=True, next_action="检查影子库路径配置")
    if main_db_path is None or not str(main_db_path).strip():
        raise BoostError("主库路径为空，拒绝执行", 400, "empty_main_db_path",
                         recoverable=True, next_action="检查主库路径配置")
    sp = Path(str(shadow_db_path)).expanduser().resolve()
    mp = Path(str(main_db_path)).expanduser().resolve()
    if sp == mp:
        raise BoostError("影子库与主库指向同一文件，拒绝执行", 400, "combined_db_path",
                         recoverable=True, next_action="请使用独立影子库 shadow_leads.db")
    try:
        if sp.exists() and mp.exists() and os.path.samefile(str(sp), str(mp)):
            raise BoostError("影子库与主库指向同一文件，拒绝执行", 400, "combined_db_path",
                             recoverable=True, next_action="请使用独立影子库 shadow_leads.db")
    except OSError:
        pass
    if not mp.is_file():
        raise BoostError("主库不存在或不可读，拒绝执行", 400, "main_db_unavailable",
                         recoverable=True, next_action="确认主库 leads.db 可访问后重试")
    return sp, mp


def get_switches(con):
    return sdb.get_boost_settings(con)


def worker_available():
    try:
        from workbench import shadow_worker as sw  # noqa: PLC0415
        stt = sw.get_worker_state()
        return bool(sw.shadow_worker_enabled() or stt.get("running") or stt.get("enabled"))
    except Exception:  # noqa: BLE001
        return False


def active_run(con):
    try:
        tabs = _table_names(con)
        if "shadow_boost_runs" not in tabs:
            return None
        ph = ",".join("?" * len(ACTIVE_STATES))
        row = con.execute(
            "SELECT * FROM shadow_boost_runs WHERE state IN (%s) ORDER BY id DESC LIMIT 1" % ph,
            ACTIVE_STATES).fetchone()
        return _rowdict(row) if row else None
    except sqlite3.Error:
        return None


def batch_locked(con, batch_id):
    """批次已被加速控制表保留（任何活动/历史控制记录都占用该批次执行归属）。

    仅旧库缺表（no such table）时兼容放行；其余 sqlite3.Error / 非预期异常记录告警
    并按已保留处理（fail-closed），避免保留批次保护静默失效。
    """
    try:
        if "shadow_batch_control" not in _table_names(con):
            return False
        row = con.execute("SELECT run_id, state FROM shadow_batch_control WHERE batch_id=?",
                          (int(batch_id),)).fetchone()
        return row is not None
    except sqlite3.Error as exc:
        if "no such table" in str(exc).lower():
            logger.warning("加速保留校验跳过（旧库缺表）：%s", exc)
            return False
        logger.warning("加速保留状态读取失败，按已保留处理（fail-closed）：%s", exc)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("加速保留状态校验异常，按已保留处理（fail-closed）：%s: %s",
                       type(exc).__name__, exc)
        return True


def main_protection_window(now=None):
    """显式主轨保护窗口（默认 07:00–07:35 / 08:15–08:30 / 13:00–14:25）。"""
    raw = os.environ.get("JIANBING_BOOST_PROTECT_WINDOWS")
    spec = DEFAULT_PROTECT_WINDOWS if raw is None else str(raw).strip()
    if not spec or spec.lower() in ("off", "none", "0"):
        return None
    dt = _now_dt(now)
    cur = dt.time()
    for part in spec.split(","):
        part = part.strip()
        if not part or "-" not in part:
            continue
        a, b = [x.strip() for x in part.split("-", 1)]
        try:
            ah, am = [int(x) for x in a.split(":", 1)]
            bh, bm = [int(x) for x in b.split(":", 1)]
            start = dt.replace(hour=ah, minute=am, second=0, microsecond=0)
            end = dt.replace(hour=bh, minute=bm, second=0, microsecond=0)
        except (ValueError, TypeError):
            continue
        if end <= start:
            end = end + timedelta(days=1)
        if start <= dt < end:
            return {"label": part, "until": _iso(end)}
    return None


def deadline_for(now, profile="trial"):
    dt = _now_dt(now)
    minutes = int(PROFILE_LIMITS.get(profile, PROFILE_LIMITS["trial"])["minutes"])
    midnight = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return min(dt + timedelta(minutes=minutes), midnight)


def _validate_profile_batches(payload):
    if not isinstance(payload, dict):
        raise BoostError("请求体必须是 JSON 对象", 400, "bad_payload")
    profile = str(payload.get("profile") or "").strip()
    if profile not in PROFILE_LIMITS:
        raise BoostError("profile 仅支持 trial（单批）；compare 当前锁定", 400, "bad_profile",
                         next_action="改为 profile=trial")
    raw_ids = payload.get("batch_ids")
    if not isinstance(raw_ids, (list, tuple)) or not raw_ids:
        raise BoostError("batch_ids 必须为非空整数数组", 400, "bad_batch_ids")
    ids = []
    for x in raw_ids:
        if isinstance(x, bool) or not isinstance(x, int):
            raise BoostError("batch_ids 只能包含整数", 400, "bad_batch_ids")
        if x <= 0:
            raise BoostError("batch_ids 必须为正整数", 400, "bad_batch_ids")
        if x in ids:
            raise BoostError("batch_ids 不能重复", 400, "duplicate_batch_id")
        ids.append(x)
    if len(ids) > 2:
        raise BoostError("batch_ids 数量超出上限（最多 2 批）", 400, "too_many_batches")
    if profile == "trial" and len(ids) != 1:
        raise BoostError("trial 仅支持单批（batch_ids 恰好 1 个）", 400, "bad_batch_ids")
    if profile == "compare" and len(ids) != 2:
        raise BoostError("compare 必须选择 2 个不同批次", 400, "bad_batch_ids")
    return profile, ids


def evaluate_budget(profile, selected_queries_by_batch, normal_used=(0, 0),
                    boost_used=(0, 0), reservations=(0, 0)):
    """纯预算计算：B03 JSON 6 个案例全部覆盖。normal_used 不扣减独立加速额度。"""
    def _reject(code, message, **extra):
        out = {"allowed": False, "code": code, "message": message,
               "requested": {"batches": len(qlist), "queries": total_q},
               "limits": dict(BOOST_DAILY_LIMITS), "remaining": {
                   "batches": max(0, BOOST_DAILY_LIMITS["batches"] - used_b),
                   "queries": max(0, BOOST_DAILY_LIMITS["queries"] - used_q)}}
        out.update(extra)
        return out

    if profile not in PROFILE_LIMITS:
        qlist, total_q, used_b, used_q = [], 0, 0, 0
        return _reject("bad_profile", "未知 profile")
    try:
        qlist = [int(x) for x in (selected_queries_by_batch or [])]
    except (TypeError, ValueError):
        qlist = []
    total_q = sum(x for x in qlist if x > 0)
    try:
        used_b = int((boost_used or (0, 0))[0] or 0) + int((reservations or (0, 0))[0] or 0)
        used_q = int((boost_used or (0, 0))[1] or 0) + int((reservations or (0, 0))[1] or 0)
    except (TypeError, ValueError, IndexError):
        used_b, used_q = 0, 0
    batches = len(qlist)
    if batches < 1 or any(x <= 0 for x in qlist):
        return _reject("query_count_out_of_range", "所选批次必须至少包含 1 个查询词")
    if profile == "trial":
        if batches != 1:
            return _reject("trial_single_batch", "trial 只允许单批")
        if qlist[0] > 4:
            return _reject("query_limit_exceeded", "trial 每批最多 4 个查询词（不悄悄裁词）")
    else:
        if batches != 2:
            return _reject("compare_two_batches", "compare 必须两批")
        if qlist[0] != qlist[1]:
            return _reject("compare_query_mismatch", "compare 两批必须相同词数（不允许不等词数比较）")
        if qlist[0] > 4:
            return _reject("query_limit_exceeded", "compare 每批最多 4 个查询词")
    if used_b + batches > BOOST_DAILY_LIMITS["batches"]:
        return _reject("budget_exhausted", "加速当日批次额度不足",
                       resume_at="下一业务日", extra={"kind": "batches"})
    if used_q + total_q > BOOST_DAILY_LIMITS["queries"]:
        return _reject("budget_exhausted", "加速当日词数额度不足",
                       resume_at="下一业务日", extra={"kind": "queries"})
    return {
        "allowed": True, "code": "ok", "message": "",
        "requested": {"batches": batches, "queries": total_q},
        "limits": dict(BOOST_DAILY_LIMITS),
        "used": {"normal": {"batches": int((normal_used or (0, 0))[0] or 0),
                            "queries": int((normal_used or (0, 0))[1] or 0)},
                 "boost": {"batches": int((boost_used or (0, 0))[0] or 0),
                           "queries": int((boost_used or (0, 0))[1] or 0)},
                 "reservations": {"batches": int((reservations or (0, 0))[0] or 0),
                                  "queries": int((reservations or (0, 0))[1] or 0)}},
        "remaining": {"batches": max(0, BOOST_DAILY_LIMITS["batches"] - used_b - batches),
                      "queries": max(0, BOOST_DAILY_LIMITS["queries"] - used_q - total_q)},
    }


def daily_usage(con, date_str):
    out = {"date": date_str, "batches": 0, "queries": 0,
           "search_requests": 0, "model_requests": 0, "page_requests": 0}
    tabs = _table_names(con)
    if "shadow_boost_runs" in tabs:
        for r in con.execute(
                "SELECT config_json FROM shadow_boost_runs WHERE business_date=?", (date_str,)).fetchall():
            cfg = _read_json_map(r[0] if not hasattr(r, "keys") else r["config_json"])
            out["batches"] += len([x for x in (cfg.get("batch_ids") or []) if x])
            try:
                out["queries"] += int(cfg.get("query_count") or 0)
            except (TypeError, ValueError):
                pass
    if "shadow_boost_usage" in tabs:
        rows = con.execute(
            "SELECT kind, COALESCE(SUM(units),0) FROM shadow_boost_usage "
            "WHERE business_date=? AND state IN ('reserved','spent','unknown') "
            "GROUP BY kind", (date_str,)).fetchall()
        mapping = {"search": "search_requests", "model": "model_requests",
                   "page": "page_requests"}
        for r in rows:
            key = mapping.get(str(r[0] or ""))
            if key:
                out[key] = int(r[1] or 0)
    return out


def _manifest(con, batch_id):
    tabs = _table_names(con)
    if "living_water_batches" not in tabs:
        raise BoostError("影子库缺少批次表", 503, "shadow_db_unavailable", recoverable=False)
    row = con.execute("SELECT * FROM living_water_batches WHERE id=?", (int(batch_id),)).fetchone()
    if row is None:
        raise BoostError("批次不存在：id=%s" % batch_id, 404, "batch_not_found",
                         recoverable=False, next_action="刷新批次列表")
    b = _rowdict(row)
    try:
        qrows = [_rowdict(x) for x in con.execute(
            "SELECT id, query, tree_node_id, bucket_hint, status, "
            "COALESCE(approval_status,'approved') AS approval_status, "
            "COALESCE(found_cnt,0) AS found_cnt, used_on "
            "FROM query_queue WHERE batch_id=? ORDER BY id", (int(batch_id),)).fetchall()]
    except sqlite3.Error:
        qrows = []
    target = str(b.get("target_tree_node_id") or "")
    node_status = ""
    if "tree_nodes" in tabs and target:
        nrow = con.execute("SELECT status FROM tree_nodes WHERE id=?", (target,)).fetchone()
        node_status = str(nrow[0] or "") if nrow else ""
    version_material = {
        "batch_id": int(batch_id),
        "status": str(b.get("status") or ""),
        "mode": str(b.get("mode") or ""),
        "bucket_hint": str(b.get("bucket_hint") or ""),
        "target_tree_node_id": target,
        "node_status": node_status,
        "queries": [[int(q.get("id") or 0), str(q.get("query") or ""),
                     str(q.get("status") or ""), str(q.get("approval_status") or "")]
                    for q in qrows],
    }
    manifest_version = hashlib.sha256(
        json.dumps(version_material, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:24]
    master = 0
    if "candidates" in tabs:
        try:
            master = int(con.execute("SELECT COALESCE(MAX(id),0) FROM candidates").fetchone()[0] or 0)
        except sqlite3.Error:
            master = 0
    return {
        "batch": b, "batch_id": int(batch_id), "queries": qrows,
        "query_ids": [int(q["id"]) for q in qrows],
        "tree_node_status": node_status,
        "manifest_version": manifest_version,
        "pre_max_candidate_id": master,
    }


def _blocker(code, message, recoverable=True, next_action=""):
    return {"code": code, "message": message, "recoverable": bool(recoverable),
            "next_action": str(next_action or "")}


def preview_boost(con, payload, now=None, shadow_path=None, main_db_path=None,
                  worker_ok=None):
    """纯只读预检：零写库、零模型/采集/验活调用。"""
    profile, batch_ids = _validate_profile_batches(payload)
    dt = _now_dt(now)
    date_str = dt.date().isoformat()
    if shadow_path is not None or main_db_path is not None:
        # 路径守卫只读校验（空/同文件/主库不可读拒绝）
        validate_db_paths(shadow_path, main_db_path)
    sw = get_switches(con)
    blockers = []
    warnings = []
    if not sw.get("shadow_boost_enabled"):
        blockers.append(_blocker("boost_disabled", "加速跑默认关闭（shadow_boost_enabled=false）",
                                 True, "离线验收后由人工开启 shadow_boost_enabled"))
    if profile == "compare":
        blockers.append(_blocker("profile_locked", "S5 双批对照当前锁定（shadow_compare_enabled=false）",
                                 True, "仅开放单批 trial"))
    if worker_ok is None:
        worker_ok = worker_available()
    if not worker_ok:
        blockers.append(_blocker("worker_unavailable", "影子 Worker 未启用/未运行",
                                 True, "启动工作台并开启影子 Worker"))
    ar = active_run(con)
    if ar:
        blockers.append(_blocker("run_active", "已有活动加速会话 run_id=%s" % ar.get("id"),
                                 True, "等待当前加速会话结束后再启动"))
    # 旧 running 残留（不自动杀、不松锁）
    try:
        if "shadow_jobs" in _table_names(con):
            rows = con.execute(
                "SELECT id, job_type, payload_json FROM shadow_jobs WHERE status='running' "
                "ORDER BY id DESC LIMIT 5").fetchall()
            for r in rows:
                jtype = str(r[1] or "")
                payload_j = _read_json_map(r[2])
                if jtype == "boost_step" and ar and int(payload_j.get("run_id") or 0) == int(ar.get("id") or 0):
                    continue
                blockers.append(_blocker("stale_running_job",
                                         "存在运行中的历史任务 job #%s（%s），等待/人工核实" % (r[0], jtype),
                                         True, "确认旧任务结束后再启动；不自动杀进程"))
                break
    except sqlite3.Error:
        pass
    # 共享预算未知
    try:
        if "shadow_boost_usage" in _table_names(con):
            unk = int(con.execute(
                "SELECT COUNT(*) FROM shadow_boost_usage WHERE business_date=? AND state='unknown'",
                (date_str,)).fetchone()[0] or 0)
            if unk > 0:
                blockers.append(_blocker("shared_budget_unknown",
                                         "存在未核实的共享预算消耗（unknown=%d），人工对账前禁止启动" % unk,
                                         True, "核对 shadow_boost_usage 中 unknown 记录"))
    except sqlite3.Error:
        pass
    win = main_protection_window(dt)
    if win:
        blockers.append(_blocker("main_protection_window",
                                 "处于主轨保护窗口（%s），禁止发起新副作用" % win["label"],
                                 True, "等待 %s 后重试" % win["until"]))
    batch_summaries = []
    selected_qcounts = []
    manifest_version = ""
    target_batch = None
    for bid in batch_ids:
        m = _manifest(con, bid)
        b = m["batch"]
        qrows = m["queries"]
        if target_batch is None:
            target_batch = m
            manifest_version = m["manifest_version"]
        batch_summaries.append({
            "batch_id": bid, "code": b.get("code") or "", "status": b.get("status") or "",
            "mode": b.get("mode") or "", "bucket_hint": b.get("bucket_hint") or "",
            "target_tree_node_id": b.get("target_tree_node_id") or "",
            "hypothesis": str(b.get("hypothesis") or "")[:160],
            "query_count": len(qrows),
            "queries": [{"id": int(q["id"]), "query": q["query"],
                         "status": q["status"], "approval_status": q["approval_status"]}
                        for q in qrows],
            "manifest_version": m["manifest_version"],
        })
        selected_qcounts.append(len(qrows))
    # 单批 policy 检查（trial 已限制 1 批）
    tb = target_batch or {"batch": {}, "queries": [], "manifest_version": ""}
    b = tb["batch"]
    qrows = tb["queries"]
    if str(b.get("status") or "") != "proposed":
        blockers.append(_blocker("batch_not_proposed",
                                 "批次 #%s 状态为 %s，仅 proposed 终端批次可加速" % (target_batch["batch_id"], b.get("status")),
                                 True, "重新生成 proposed 批次"))
    if str(b.get("bucket_hint") or "").strip().lower() != "terminal" or any(
            str(q.get("bucket_hint") or "").strip().lower() == "channel" for q in qrows):
        blockers.append(_blocker("channel_locked", "渠道加速当前锁定，仅开放终端方向",
                                 True, "选择 terminal 批次"))
    if str(b.get("mode") or "") in st.ACTIVE_SANDBOX_MODES:
        try:
            if st._active_sandbox_count(con, exclude_batch_id=int(target_batch["batch_id"])) >= st.MAX_ACTIVE_SANDBOX:
                blockers.append(_blocker("sandbox_limit", "并行活跃沙盒已达上限（%d）" % st.MAX_ACTIVE_SANDBOX,
                                         True, "先转正/止损现有沙盒"))
        except Exception:  # noqa: BLE001
            pass
    if tb.get("tree_node_status") and st._is_pruned(tb.get("tree_node_status")):
        blockers.append(_blocker("target_node_pruned", "目标节点已剪枝/休眠，不能加速",
                                 True, "选择未剪枝终端方向"))
    if not (1 <= len(qrows) <= 4):
        blockers.append(_blocker("query_count_out_of_range",
                                 "trial 每批需要 1–4 个查询词（当前 %d，不悄悄裁词）" % len(qrows),
                                 True, "重新生成 1–4 词 proposed 批次"))
    if any(str(q.get("status") or "") != "pending" for q in qrows):
        blockers.append(_blocker("batch_queries_not_pending", "批次包含非 pending 查询词",
                                 True, "检查批次查询词状态"))
    if target_batch is not None:
        try:
            ctl = con.execute("SELECT run_id, state FROM shadow_batch_control WHERE batch_id=?",
                              (int(target_batch["batch_id"]),)).fetchone()
            if ctl is not None:
                blockers.append(_blocker("batch_reserved", "批次已被加速控制表保留",
                                         True, "使用原加速会话控制或释放批次"))
        except sqlite3.Error:
            pass
    # 预算（使用数据库当日用量；纯只读）
    try:
        du = daily_usage(con, date_str)
        boost_used = (du["batches"], du["queries"])
    except Exception:  # noqa: BLE001
        du = {"batches": 0, "queries": 0, "search_requests": 0, "model_requests": 0, "page_requests": 0}
        boost_used = (0, 0)
        blockers.append(_blocker("shared_budget_unknown", "无法读取加速当日预算账本",
                                 True, "检查影子库预算表"))
    budget = evaluate_budget(profile, selected_qcounts, normal_used=(0, 0),
                             boost_used=boost_used, reservations=(0, 0))
    if not budget.get("allowed"):
        code = str(budget.get("code") or "budget_exhausted")
        status = 429 if code == "budget_exhausted" else 400
        blockers.append(_blocker(code, str(budget.get("message") or "预算校验失败"),
                                 True, "检查预算/词数限制",
                                 ) | {"_http_status": status})
    deadline = deadline_for(dt, profile)
    remaining_sec = max(0, int((deadline - dt).total_seconds()))
    if remaining_sec < MIN_REMAINING_SECONDS:
        blockers.append(_blocker("window_too_short",
                                 "距当日截止不足 15 分钟（剩余 %d 秒），拒绝启动" % remaining_sec,
                                 True, "下一业务日再启动"))
    if not (1 <= len(qrows) <= 4):
        selected_qcounts = [len(qrows)]
    remaining_daily = {
        "batches": max(0, BOOST_DAILY_LIMITS["batches"] - int(du.get("batches") or 0)),
        "queries": max(0, BOOST_DAILY_LIMITS["queries"] - int(du.get("queries") or 0)),
        "search_requests": max(0, BOOST_DAILY_LIMITS["search_requests"] - int(du.get("search_requests") or 0)),
        "model_requests": max(0, BOOST_DAILY_LIMITS["model_requests"] - int(du.get("model_requests") or 0)),
        "page_requests": max(0, BOOST_DAILY_LIMITS["page_requests"] - int(du.get("page_requests") or 0)),
    }
    remaining = {
        "daily": remaining_daily,
        "profile": PROFILE_LIMITS[profile],
        "per_batch": dict(PER_BATCH_LIMITS),
        "remaining_seconds": remaining_sec,
        "worker_available": bool(worker_ok),
    }
    # 去掉内部 helper 键
    clean_blockers = [{k: v for k, v in x.items() if not str(k).startswith("_")} for x in blockers]
    out = {
        "ok": True, "eligible": len(clean_blockers) == 0,
        "blockers": clean_blockers, "warnings": warnings,
        "profile": profile, "batch_ids": batch_ids,
        "manifest_version": manifest_version,
        "batch_summary": batch_summaries,
        "estimated_limits": {
            "profile": PROFILE_LIMITS[profile],
            "per_batch": dict(PER_BATCH_LIMITS),
            "daily": dict(BOOST_DAILY_LIMITS),
            "shadow_reoon_requests": SHADOW_REOON_REQUESTS,
            "compare_enabled": bool(sw.get("shadow_compare_enabled")),
            "boost_enabled": bool(sw.get("shadow_boost_enabled")),
        },
        "remaining": remaining,
        "expires_at": _iso(deadline),
        "budget": budget,
        "switches": sw,
        "observed_at": _iso(dt),
        "readonly": True,
    }
    return out


def _request_fingerprint(profile, batch_ids, manifest_version):
    raw = json.dumps({"profile": profile, "batch_ids": list(batch_ids),
                      "manifest_version": str(manifest_version)}, sort_keys=True,
                     ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def _start_result_from_row(row, duplicate=False):
    r = _rowdict(row)
    cfg = _read_json_map(r.get("config_json"))
    summary = _read_json_map(r.get("summary_json"))
    out = {
        "ok": True, "run_id": int(r["id"]), "request_id": r.get("request_id"),
        "state": r.get("state"), "profile": r.get("profile"),
        "business_date": r.get("business_date"), "deadline_at": r.get("deadline_at"),
        "manifest_version": cfg.get("manifest_version") or summary.get("manifest_version"),
        "batch_ids": cfg.get("batch_ids") or [],
        "query_count": int(cfg.get("query_count") or 0),
        "version": int(r.get("version") or 1),
        "budget": summary.get("budget") or {},
        "duplicate": bool(duplicate),
    }
    return out


def start_boost(con, payload, now=None, shadow_path=None, main_db_path=None,
                worker_ok=None, activity_path=None):
    """校验 confirm/manifest/request_id 幂等，原子预留 + 按需批准 + 首步 boost_step 入队。"""
    profile, batch_ids = _validate_profile_batches(payload)
    if payload.get("confirm") is not True:
        raise BoostError("confirm 必须显式为 true", 400, "confirm_required",
                         next_action="在确认抽屉中勾选确认")
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
        raise BoostError("request_id 必须为非空字符串（≤128）", 400, "bad_request_id")
    request_id = request_id.strip()
    manifest_version = str(payload.get("manifest_version") or "").strip()
    if not manifest_version:
        raise BoostError("缺少 manifest_version（先预览再确认）", 400, "manifest_version_required")
    dt = _now_dt(now)
    date_str = dt.date().isoformat()
    if shadow_path is not None or main_db_path is not None:
        validate_db_paths(shadow_path, main_db_path)
    fp = _request_fingerprint(profile, batch_ids, manifest_version)
    # 幂等：同键同参返回原会话；同键异参 409
    try:
        existing = con.execute("SELECT * FROM shadow_boost_runs WHERE request_id=?",
                               (request_id,)).fetchone()
    except sqlite3.Error:
        existing = None
    if existing is not None:
        if str(existing["request_fingerprint"] or "") == fp:
            return _start_result_from_row(existing, duplicate=True)
        raise BoostError("同一 request_id 对应不同参数（batch_ids/profile/manifest 变更）",
                         409, "request_id_conflict", next_action="使用新的 request_id 重新预览")
    # B01：冻结清单版本先校验（改词/删词/先批准/剪枝均 409 manifest_changed）
    if profile == "trial":
        try:
            cur_m = _manifest(con, batch_ids[0])
        except BoostError:
            raise
        if str(cur_m.get("manifest_version") or "") != manifest_version:
            raise BoostError("批次清单已变化（词被编辑/删除/批准或剪枝），请重新预览",
                             409, "manifest_changed", next_action="重新预览预算与清单",
                             extra={"manifest_version": cur_m.get("manifest_version")})
    pv = preview_boost(con, payload, now=dt, shadow_path=shadow_path,
                       main_db_path=main_db_path, worker_ok=worker_ok)
    blockers = pv.get("blockers") or []
    if not pv.get("eligible"):
        b0 = blockers[0] if blockers else {"code": "blocked", "message": "预检未通过"}
        code = str(b0.get("code") or "blocked")
        if code in ("boost_disabled", "profile_locked", "batch_not_proposed", "batch_reserved",
                    "channel_locked", "target_node_pruned", "run_active", "stale_running_job",
                    "sandbox_limit", "main_protection_window", "window_too_short"):
            status = 409
        elif code == "worker_unavailable":
            status = 503
        elif code == "shared_budget_unknown":
            status = 503
        elif code == "budget_exhausted":
            status = 429
        else:
            status = 400
        raise BoostError(str(b0.get("message") or "预检未通过"), status, code,
                         recoverable=bool(b0.get("recoverable", True)),
                         next_action=str(b0.get("next_action") or ""),
                         extra={"blockers": blockers, "manifest_version": pv.get("manifest_version")})
    if str(pv.get("manifest_version") or "") != manifest_version:
        raise BoostError("批次清单已变化（词被编辑/删除/批准或剪枝），请重新预览",
                         409, "manifest_changed", next_action="重新预览预算与清单")
    deadline = deadline_for(dt, profile)
    remaining_sec = max(0, int((deadline - dt).total_seconds()))
    if remaining_sec < MIN_REMAINING_SECONDS:
        raise BoostError("距当日截止不足 15 分钟，拒绝启动", 409, "window_too_short",
                         next_action="下一业务日再启动")
    batch_summary = pv["batch_summary"][0]
    query_count = len(batch_summary.get("queries") or [])
    sw = pv.get("switches") or get_switches(con)
    now_iso = _iso(dt)
    cfg = {
        "profile": profile, "batch_ids": batch_ids, "query_count": query_count,
        "manifest_version": manifest_version, "batch_summary": batch_summary,
        "query_ids": [int(q["id"]) for q in batch_summary.get("queries") or []],
        "limits": {"profile": PROFILE_LIMITS[profile], "per_batch": dict(PER_BATCH_LIMITS),
                   "daily": dict(BOOST_DAILY_LIMITS),
                   "shadow_reoon_requests": SHADOW_REOON_REQUESTS},
        "switches_snapshot": sw,
        "deadline_at": _iso(deadline),
        "worker_mode": "single_worker",
    }
    try:
        _begin_immediate(con)
        # 事务内重查：同 request_id / 活动会话 / 批次控制 / manifest 版本 / 当日预算
        ex2 = con.execute("SELECT * FROM shadow_boost_runs WHERE request_id=?", (request_id,)).fetchone()
        if ex2 is not None:
            con.rollback()
            if str(ex2["request_fingerprint"] or "") == fp:
                return _start_result_from_row(ex2, duplicate=True)
            raise BoostError("同一 request_id 对应不同参数", 409, "request_id_conflict")
        ar = active_run(con)
        if ar:
            raise BoostError("已有活动加速会话 run_id=%s" % ar.get("id"), 409, "run_active",
                             next_action="等待当前加速结束或停止后重试")
        m2 = _manifest(con, batch_ids[0])
        if str(m2.get("manifest_version") or "") != manifest_version:
            raise BoostError("批次清单已变化，请重新预览", 409, "manifest_changed")
        b = m2["batch"]
        if str(b.get("status") or "") != "proposed":
            raise BoostError("批次状态不是 proposed", 409, "batch_not_proposed")
        if str(b.get("bucket_hint") or "").strip().lower() != "terminal":
            raise BoostError("渠道加速锁定，仅终端批次可加速", 409, "channel_locked")
        ctl0 = con.execute("SELECT batch_id FROM shadow_batch_control WHERE batch_id=?",
                           (batch_ids[0],)).fetchone()
        if ctl0 is not None:
            raise BoostError("批次已被加速控制表保留", 409, "batch_reserved")
        du = daily_usage(con, date_str)
        bud = evaluate_budget(profile, [len(m2["queries"])],
                              normal_used=(0, 0), boost_used=(du["batches"], du["queries"]))
        if not bud.get("allowed"):
            code = str(bud.get("code") or "budget_exhausted")
            status = 429 if code == "budget_exhausted" else 400
            raise BoostError(str(bud.get("message") or "预算校验失败"), status, code,
                             next_action="检查预算/词数限制")
        cur = con.execute(
            "INSERT INTO shadow_boost_runs (request_id, request_fingerprint, business_date, "
            "profile, state, deadline_at, config_json, created_at, last_heartbeat_at, reason, "
            "summary_json, version) VALUES (?,?,?,?, 'queued', ?, ?, ?, ?, '', ?, 1)",
            (request_id, fp, date_str, profile, _iso(deadline),
             json.dumps(cfg, ensure_ascii=False), now_iso, now_iso,
             json.dumps({"budget": bud, "manifest_version": manifest_version,
                         "batch_ids": batch_ids, "query_count": query_count}, ensure_ascii=False)))
        run_id = int(cur.lastrowid)
        # 原子批准所选批次（原 shadow_approve_batch 业务检查的事务内版本）
        if str(b.get("mode") or "") in st.ACTIVE_SANDBOX_MODES:
            if st._active_sandbox_count(con, exclude_batch_id=batch_ids[0]) >= st.MAX_ACTIVE_SANDBOX:
                raise BoostError("并行活跃沙盒已达上限（%d）" % st.MAX_ACTIVE_SANDBOX,
                                 409, "sandbox_limit")
        n_approved = int(con.execute(
            "UPDATE query_queue SET approval_status='approved' WHERE batch_id=? "
            "AND approval_status='pending_approval'", (batch_ids[0],)).rowcount or 0)
        con.execute(
            "UPDATE living_water_batches SET status='approved', approved_at=COALESCE(approved_at,?), "
            "decision_note=?, updated_at=? WHERE id=?",
            (now_iso, "shadow_boost run #%s" % run_id, now_iso, batch_ids[0]))
        wake_out = None
        if str(b.get("mode") or "") == "wake_dormant":
            target = b.get("target_tree_node_id") or ""
            if target and con.execute("SELECT 1 FROM tree_nodes WHERE id=?", (target,)).fetchone():
                con.execute("UPDATE tree_nodes SET status='sandbox', updated_at=? WHERE id=?",
                            (now_iso, target))
                wake_out = target
        try:
            import living_water as lw  # noqa: PLC0415
            lw._add_event(con, batch_ids[0], b.get("target_tree_node_id") or "", "approve", None,
                          {"approved_queries": n_approved, "query_ids": m2["query_ids"],
                           "wake_node": wake_out, "boost_run_id": run_id, "actor_policy": "shadow_boost"},
                          note="shadow_boost start", actor="shadow_boost", created_at=now_iso)
        except Exception:
            con.rollback()
            raise
        cursor = {
            "pre_max_candidate_id": m2["pre_max_candidate_id"],
            "queries": m2["queries"], "counters": {},
            "sampled_ids": [], "sampled_domains": [], "discovered_count": 0,
        }
        con.execute(
            "INSERT INTO shadow_batch_control (batch_id, approval_policy, run_id, revision, "
            "query_manifest_json, initial_state, step, cursor_json, version, state) "
            "VALUES (?, 'shadow_boost', ?, 1, ?, 'proposed', 'harvest', ?, 1, 'queued')",
            (batch_ids[0], run_id, json.dumps(m2["queries"], ensure_ascii=False),
             json.dumps(cursor, ensure_ascii=False)))
        from workbench import shadow_worker as swk  # noqa: PLC0415
        job = swk.enqueue_job_tx(con, "boost_step", {
            "run_id": run_id, "batch_id": batch_ids[0], "step": "harvest",
            "cursor_version": 1, "boost_run_id": run_id, "job_source": "shadow_boost",
        }, job_key="boost:%s:%s:harvest:1" % (run_id, batch_ids[0]))
        con.execute("UPDATE shadow_batch_control SET last_job_id=? WHERE batch_id=?",
                    (int(job["id"]), batch_ids[0]))
        con.commit()
    except BoostError:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        raise
    except sqlite3.IntegrityError as exc:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        ex3 = con.execute("SELECT * FROM shadow_boost_runs WHERE request_id=?", (request_id,)).fetchone()
        if ex3 is not None:
            if str(ex3["request_fingerprint"] or "") == fp:
                return _start_result_from_row(ex3, duplicate=True)
            raise BoostError("同一 request_id 对应不同参数", 409, "request_id_conflict")
        ar3 = active_run(con)
        raise BoostError("已有活动加速会话或并发启动冲突%s" % (
            "（run_id=%s）" % ar3.get("id") if ar3 else ""), 409, "run_active",
            next_action="刷新会话列表后重试")
    except Exception:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        raise
    _audit(activity_path, run_id, "boost_started",
           "profile=%s batch=%s queries=%d request=%s" % (profile, batch_ids[0], query_count, request_id))
    row = con.execute("SELECT * FROM shadow_boost_runs WHERE id=?", (run_id,)).fetchone()
    out = _start_result_from_row(row, duplicate=False)
    return out


# ─────────────────────────── 用量账本 ───────────────────────────
def _reserve_op(con, run_id, batch_id, date_str, kind, units, provider=""):
    op_id = "op_" + uuid.uuid4().hex[:20]
    now = _now_iso()
    _begin_immediate(con)
    try:
        con.execute(
            "INSERT INTO shadow_boost_usage (op_id, run_id, batch_id, business_date, kind, "
            "units, state, provider, attempt, created_at) VALUES (?,?,?,?,?,?, 'reserved', ?, 1, ?)",
            (op_id, int(run_id), int(batch_id), date_str, str(kind), int(units), str(provider), now))
        con.commit()
    except Exception:
        con.rollback()
        raise
    return op_id


def _settle_op(con, op_id, actual_by_kind=None, unknown=False, release=False):
    row = con.execute("SELECT * FROM shadow_boost_usage WHERE op_id=?", (op_id,)).fetchone()
    if row is None:
        return
    r = _rowdict(row)
    now = _now_iso()
    if release:
        con.execute("UPDATE shadow_boost_usage SET state='released', settled_at=? WHERE op_id=?",
                    (now, op_id))
        con.commit()
        return
    if unknown or actual_by_kind is None:
        con.execute("UPDATE shadow_boost_usage SET state='unknown', settled_at=? WHERE op_id=?",
                    (now, op_id))
        con.commit()
        return
    actual = {str(k): int(v or 0) for k, v in (actual_by_kind or {}).items()
              if int(v or 0) >= 0}
    primary_kind = str(r.get("kind") or "search")
    primary_actual = int(actual.get(primary_kind, 0) or 0)
    con.execute(
        "UPDATE shadow_boost_usage SET units=?, state=?, settled_at=? WHERE op_id=?",
        (primary_actual, "spent" if primary_actual > 0 else "released", now, op_id))
    for kind, units in actual.items():
        if kind == primary_kind or units <= 0:
            continue
        ex = con.execute(
            "SELECT op_id FROM shadow_boost_usage WHERE op_id=?",
            (op_id + "_" + kind,)).fetchone()
        if ex is None:
            con.execute(
                "INSERT INTO shadow_boost_usage (op_id, run_id, batch_id, business_date, kind, "
                "units, state, provider, attempt, created_at, settled_at) "
                "VALUES (?,?,?,?,?,?, 'spent', ?, 2, ?, ?)",
                (op_id + "_" + kind, r.get("run_id"), r.get("batch_id"),
                 r.get("business_date"), kind, int(units), r.get("provider") or "",
                 now, now))
    con.commit()


def _usage_totals(con, date_str, run_id=None, batch_id=None):
    out = {"search": 0, "model": 0, "page": 0}
    if "shadow_boost_usage" not in _table_names(con):
        return out
    sql = ("SELECT kind, COALESCE(SUM(units),0) FROM shadow_boost_usage "
           "WHERE business_date=? AND state IN ('reserved','spent','unknown')")
    args = [date_str]
    if run_id is not None:
        sql += " AND run_id=?"
        args.append(int(run_id))
    if batch_id is not None:
        sql += " AND batch_id=?"
        args.append(int(batch_id))
    sql += " GROUP BY kind"
    for r in con.execute(sql, tuple(args)).fetchall():
        k = str(r[0] or "")
        if k in out:
            out[k] = int(r[1] or 0)
    return out


def _close_open_ops(con, run_id, release=False):
    try:
        if release:
            con.execute(
                "UPDATE shadow_boost_usage SET state='released', settled_at=? "
                "WHERE run_id=? AND state='reserved'", (_now_iso(), int(run_id)))
        else:
            con.execute(
                "UPDATE shadow_boost_usage SET state='unknown', settled_at=? "
                "WHERE run_id=? AND state='reserved'", (_now_iso(), int(run_id)))
        con.commit()
    except sqlite3.Error:
        pass


def _read_usage_file(path):
    if not path:
        return None
    try:
        p = Path(path)
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        by = data.get("by_kind")
        if isinstance(by, dict):
            return {str(k): int(v or 0) for k, v in by.items()}
        total = int(data.get("total") or 0)
        return {"search": total} if total else {}
    except Exception:  # noqa: BLE001
        return None


# ─────────────────────────── 运行详情 / 进度 ───────────────────────────
def _run_row(con, run_id):
    row = con.execute("SELECT * FROM shadow_boost_runs WHERE id=?", (int(run_id),)).fetchone()
    return _rowdict(row) if row else None


def _control_row(con, batch_id):
    row = con.execute("SELECT * FROM shadow_batch_control WHERE batch_id=?",
                      (int(batch_id),)).fetchone()
    return _rowdict(row) if row else None


def _run_hits(con, run_id):
    try:
        return [_rowdict(x) for x in con.execute(
            "SELECT * FROM shadow_boost_hits WHERE run_id=? ORDER BY sample_rank DESC, id",
            (int(run_id),)).fetchall()]
    except sqlite3.Error:
        return []


_FORM_URL_RE = re.compile(r"(contact|kontakt|contacto|impressum|imprint|联系|get-in-touch|reach-us|support-contact)", re.I)
_BAD_FORM_URL_RE = re.compile(r"(\.pdf$|\.jpe?g$|\.png$|\.webp$|/blog|/news|/article|/press/|/post/|/docs/|/video/|indexlist|/company/|/firm/|/corp/)", re.I)


def _evidence_has_form(cand, stage):
    """只有已抽样且真完成 enrich/deep_probe 的行，才承认真实联系表单/表单 URL。"""
    if str(stage or "") != "sampled" or not cand:
        return False
    try:
        if int(cand.get("fetched") or 0) != 1:
            return False
    except (TypeError, ValueError):
        return False
    note = str(cand.get("note") or "")
    enrich_marker = (bool(str(cand.get("enriched_on") or "").strip())
                     or "deep_probe" in note.lower()
                     or any(str(cand.get(k) or "").strip() for k in ("f_what", "f_hook", "f_pain")))
    if not enrich_marker:
        return False
    for k in ("has_form", "contact_form"):
        v = cand.get(k)
        if v in (1, True, "1", "true", "True", "yes", "YES"):
            return True
    if str(cand.get("contact_kind") or "").strip().lower() == "form":
        return True
    for k in ("form_url", "contact_url"):
        u = str(cand.get(k) or "").strip()
        if u and _FORM_URL_RE.search(u) and not _BAD_FORM_URL_RE.search(u):
            return True
    return False


def _clean_reject_note(note):
    parts = []
    for p in str(note or "").split("|"):
        x = p.strip()
        if not x:
            continue
        if x.lower().startswith("deep_probe"):
            continue
        if x not in parts:
            parts.append(x)
    return "；".join(parts)


def _evidence_reject_reason(cand, h, stage):
    r = str((h or {}).get("reason") or "").strip()
    if r:
        return r
    if not cand:
        return "candidate_missing"
    status = str(cand.get("status") or "").strip().lower()
    bucket = str(cand.get("bucket") or "").strip().lower()
    note = _clean_reject_note(cand.get("note"))
    if status == "rejected" or bucket == "hard_reject":
        return note or ("hard_reject" if bucket == "hard_reject" else "rejected")
    if str(stage or "") != "sampled":
        try:
            fetched = int(cand.get("fetched") or 0) == 1
        except (TypeError, ValueError):
            fetched = False
        if fetched:
            return "discovered_not_sampled: 首轮抽样限额（每词≤2/整批≤8）"
        return "not_sampled: 首轮抽样限额（每词≤2/整批≤8）"
    try:
        fetched = int(cand.get("fetched") or 0) == 1
    except (TypeError, ValueError):
        fetched = False
    if not fetched:
        return "enrich_not_completed: 未抓站/未 enrich"
    if bucket not in ("terminal", "channel", "channel_parked"):
        if note:
            return "bucket_not_target:%s（%s）" % (bucket or "unknown", note)
        return "bucket_not_target:%s" % (bucket or "unknown")
    if not st._row_relevant(cand):
        noise = st._shadow_noise_reason(cand)
        if noise:
            return "noise_filtered:%s" % noise
        return "not_relevant: 缺少应用/需求证据"
    return ""


def progress_for_run(con, run_id):
    r = _run_row(con, run_id) or {}
    if not r:
        return {}
    cfg = _read_json_map(r.get("config_json"))
    batch_ids = [int(x) for x in (cfg.get("batch_ids") or [])]
    query_ids = []
    controls = []
    for bid in batch_ids:
        ctl = _control_row(con, bid)
        if ctl:
            controls.append(ctl)
            for q in _read_json_list(ctl.get("query_manifest_json")):
                try:
                    query_ids.append(int(q.get("id")))
                except (TypeError, ValueError):
                    pass
    if not query_ids:
        for rq in con.execute("SELECT id FROM query_queue WHERE batch_id=? ORDER BY id",
                              (batch_ids[0],)).fetchall() if batch_ids else []:
            query_ids.append(int(rq[0]))
    done_q = 0
    if query_ids:
        ph = ",".join("?" * len(query_ids))
        try:
            done_q = int(con.execute(
                "SELECT COUNT(*) FROM query_queue WHERE id IN (%s) AND status='done'" % ph,
                tuple(query_ids)).fetchone()[0] or 0)
        except sqlite3.Error:
            done_q = 0
    hits = _run_hits(con, run_id)
    domains = []
    hit_stage = {}
    for h in hits:
        rd = str(h.get("root_domain") or "").strip().lower()
        if rd and rd not in domains:
            domains.append(rd)
        if rd:
            if int(h.get("sample_rank") or 0) > 0 or str(h.get("stage") or "") == "sampled":
                hit_stage[rd] = "sampled"
            else:
                hit_stage.setdefault(rd, "discovered")
    # 读取候选事实（只读影子库）
    cand_by_domain = {}
    if domains:
        ph = ",".join("?" * len(domains))
        try:
            for row in con.execute(
                    "SELECT * FROM candidates WHERE LOWER(COALESCE(root_domain, domain, '')) IN (%s) "
                    "OR LOWER(COALESCE(domain,'')) IN (%s) ORDER BY id" % (ph, ph),
                    tuple(domains + domains)).fetchall():
                cd = _rowdict(row)
                rd = str(cd.get("root_domain") or st._canonical_domain(cd.get("domain") or "") or "").lower()
                if rd and rd not in cand_by_domain:
                    cand_by_domain[rd] = cd
        except sqlite3.Error:
            pass
    relevant = 0
    public_emails = 0
    forms = 0
    for rd in domains:
        cd = cand_by_domain.get(rd)
        if not cd:
            continue
        if st._row_relevant(cd):
            relevant += 1
        if st._row_credible_email(cd):
            public_emails += 1
        if _evidence_has_form(cd, hit_stage.get(rd)):
            forms += 1
    return {
        "queries_total": len(query_ids),
        "queries_done": done_q,
        "decided": done_q,
        "new_domains": len(domains),
        "discovered": len(hits),
        "sampled": len([h for h in hits if int(h.get("sample_rank") or 0) > 0]),
        "relevant": relevant,
        "public_emails": public_emails,
        "forms": forms,
        "hits": len(hits),
    }


def _allowed_actions(r, control=None, now=None):
    state = str((r or {}).get("state") or "")
    acts = []
    if state in ("queued", "running", "waiting"):
        acts.append("stop")
    elif state == "stopping":
        pass
    elif state == "interrupted":
        acts.append("stop")
        dl = _parse_dt((r or {}).get("deadline_at"))
        if dl and _now_dt(now) < dl:
            acts.append("resume")
    return acts


def _run_summary(con, row, now=None):
    r = _rowdict(row)
    dt = _now_dt(now)
    cfg = _read_json_map(r.get("config_json"))
    summary = _read_json_map(r.get("summary_json"))
    deadline = _parse_dt(r.get("deadline_at"))
    remaining = max(0, int((deadline - dt).total_seconds())) if deadline else 0
    prog = progress_for_run(con, int(r["id"]))
    ctl = None
    batch_ids = [int(x) for x in (cfg.get("batch_ids") or [])]
    if batch_ids:
        try:
            ctl = _control_row(con, batch_ids[0])
        except sqlite3.Error:
            ctl = None
    return {
        "run_id": int(r["id"]), "request_id": r.get("request_id"),
        "profile": r.get("profile") or "trial", "state": r.get("state") or "queued",
        "business_date": r.get("business_date"), "reason": r.get("reason") or "",
        "deadline_at": r.get("deadline_at"), "remaining_seconds": remaining,
        "created_at": r.get("created_at"), "started_at": r.get("started_at"),
        "finished_at": r.get("finished_at"), "cancel_requested_at": r.get("cancel_requested_at"),
        "last_heartbeat_at": r.get("last_heartbeat_at"),
        "version": int(r.get("version") or 1),
        "batch_ids": batch_ids, "query_count": int(cfg.get("query_count") or 0),
        "manifest_version": cfg.get("manifest_version") or summary.get("manifest_version") or "",
        "budget": summary.get("budget") or {},
        "limits": cfg.get("limits") or {},
        "progress": prog,
        "control": {"batch_id": int(ctl["batch_id"]), "step": ctl.get("step"),
                    "state": ctl.get("state"), "version": int(ctl.get("version") or 1)}
        if ctl else None,
        "allowed_actions": _allowed_actions(r, ctl, now=dt),
        "evidence": None,
    }


def _detail_evidence(con, run_id, batch_id):
    hits = _run_hits(con, run_id)
    out = []
    for h in hits[:200]:
        cid = h.get("candidate_id")
        cand = None
        if cid is not None:
            try:
                row = con.execute("SELECT * FROM candidates WHERE id=?", (int(cid),)).fetchone()
                cand = _rowdict(row) if row else None
            except sqlite3.Error:
                cand = None
        ev = _read_json_map(h.get("evidence_json"))
        stage = h.get("stage") or "discovered"
        out.append({
            "root_domain": h.get("root_domain"),
            "query_id": int(h.get("query_id") or 0),
            "candidate_id": cid,
            "attribution": h.get("attribution") or "primary",
            "sample_rank": int(h.get("sample_rank") or 0),
            "stage": stage,
            "reason": h.get("reason") or "",
            "reject_reason": _evidence_reject_reason(cand, h, stage),
            "evidence": ev,
            "company": (cand or {}).get("company") or (cand or {}).get("name") or "",
            "candidate_status": (cand or {}).get("status") or "",
            "bucket": (cand or {}).get("bucket") or "",
            "location": (cand or {}).get("location") or "",
            "relevant": bool(cand and st._row_relevant(cand)),
            "has_public_email": bool(cand and st._row_credible_email(cand)),
            "has_form": _evidence_has_form(cand, stage),
            "updated_at": h.get("updated_at"),
        })
    return out


def get_run_detail(con, run_id, now=None):
    r = _run_row(con, run_id)
    if not r:
        raise BoostError("加速会话不存在：run_id=%s" % run_id, 404, "run_not_found",
                         recoverable=False)
    out = _run_summary(con, r, now=now)
    cfg = _read_json_map(r.get("config_json"))
    batch_ids = [int(x) for x in (cfg.get("batch_ids") or [])]
    batches = []
    for bid in batch_ids:
        ctl = _control_row(con, bid)
        ctl = ctl or {}
        mq = _read_json_list(ctl.get("query_manifest_json"))
        qstatus = {}
        try:
            qrows = con.execute(
                "SELECT id, query, status, approval_status, found_cnt, used_on "
                "FROM query_queue WHERE batch_id=? ORDER BY id", (bid,)).fetchall()
            for qr in qrows:
                qd = _rowdict(qr)
                qstatus[int(qd["id"])] = qd
        except sqlite3.Error:
            pass
        queries = []
        for q in mq:
            qid = int(q.get("id") or 0)
            cur = qstatus.get(qid) or {}
            queries.append({
                "id": qid, "query": q.get("query") or cur.get("query") or "",
                "status": cur.get("status") or q.get("status") or "",
                "approval_status": cur.get("approval_status") or q.get("approval_status") or "",
                "found_cnt": int(cur.get("found_cnt") or 0),
                "used_on": cur.get("used_on") or "",
            })
        hit_count = int(con.execute(
            "SELECT COUNT(*) FROM shadow_boost_hits WHERE run_id=? AND batch_id=?",
            (int(run_id), bid)).fetchone()[0] or 0)
        batches.append({
            "batch_id": bid, "step": ctl.get("step") or "",
            "state": ctl.get("state") or "", "version": int(ctl.get("version") or 1),
            "approval_policy": ctl.get("approval_policy") or "",
            "initial_state": ctl.get("initial_state") or "",
            "queries": queries, "query_count": len(queries),
            "hits": hit_count,
            "cursor": _read_json_map(ctl.get("cursor_json")),
            "result": _read_json_map(ctl.get("result_json")),
        })
    detail_head = st.get_batch_detail(con, batch_ids[0]) if batch_ids else None
    try:
        batch_code = (detail_head or {}).get("batch", {}).get("code") if isinstance(detail_head, dict) else ""
    except Exception:  # noqa: BLE001
        batch_code = ""
    if not batch_code and batch_ids:
        b = con.execute("SELECT code FROM living_water_batches WHERE id=?", (batch_ids[0],)).fetchone()
        batch_code = b[0] if b else ""
    out["batches"] = batches
    out["batch_code"] = batch_code or ""
    out["evidence"] = _detail_evidence(con, int(run_id), batch_ids[0] if batch_ids else 0)
    out["reason"] = r.get("reason") or ""
    out["summary"] = _read_json_map(r.get("summary_json"))
    # 用量明细（按 kind/state）
    usage = {}
    try:
        for ur in con.execute(
                "SELECT kind, state, COALESCE(SUM(units),0) FROM shadow_boost_usage "
                "WHERE run_id=? GROUP BY kind, state", (int(run_id),)).fetchall():
            usage.setdefault(str(ur[0] or ""), {})[str(ur[1] or "")] = int(ur[2] or 0)
    except sqlite3.Error:
        pass
    out["usage"] = usage
    out["observed_at"] = _now_iso(now)
    return out


def list_runs(con, state=None, limit=20, cursor=None, now=None):
    dt = _now_dt(now)
    date_str = dt.date().isoformat()
    if limit is None:
        limit = 20
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise BoostError("limit 必须为整数", 422, "bad_limit")
    if limit < 1 or limit > 100:
        raise BoostError("limit 范围 1–100", 422, "bad_limit")
    if cursor is not None:
        try:
            cursor = int(cursor)
        except (TypeError, ValueError):
            raise BoostError("cursor 必须为整数", 422, "bad_cursor")
    sql = "SELECT * FROM shadow_boost_runs"
    args = []
    where = []
    if state:
        if state not in ACTIVE_STATES + TERMINAL_STATES:
            raise BoostError("未知 state 过滤", 422, "bad_state")
        where.append("state=?")
        args.append(str(state))
    if cursor is not None:
        where.append("id < ?")
        args.append(cursor)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit + 1)
    rows = [_rowdict(x) for x in con.execute(sql, tuple(args)).fetchall()]
    has_more = len(rows) > limit
    rows = rows[:limit]
    items = [_run_summary(con, r, now=dt) for r in rows]
    active = active_run(con)
    daily = daily_usage(con, date_str)
    limits = dict(BOOST_DAILY_LIMITS)
    remaining = {k: max(0, int(limits.get(k, 0)) - int(daily.get(k) or 0))
                 for k in ("batches", "queries", "search_requests", "model_requests", "page_requests")}
    try:
        from workbench import shadow_worker as sw  # noqa: PLC0415
        ws = sw.get_worker_state()
        worker = {"enabled": bool(ws.get("enabled")), "running": bool(ws.get("running")),
                  "busy": bool(ws.get("busy")), "last_run_at": ws.get("last_run_at"),
                  "last_error": bool(ws.get("last_error")), "pid": ws.get("pid")}
    except Exception:  # noqa: BLE001
        worker = {"enabled": False, "running": False, "busy": False}
    out = {
        "ok": True, "items": items, "runs": items, "has_more": has_more,
        "next_cursor": (int(items[-1]["run_id"]) if has_more and items else None),
        "switches": get_switches(con),
        "daily": daily, "limits": limits, "remaining": remaining,
        "active_run_id": int(active["id"]) if active else None,
        "active": _run_summary(con, active, now=dt) if active else None,
        "worker": worker,
        "observed_at": _iso(dt), "server_time": _iso(dt),
        "poll_interval_seconds": 4 if active else 30,
    }
    return out


# ─────────────────────────── 控制（stop / resume） ───────────────────────────
def _mark_jobs_for_run(con, run_id, from_states, to_status, reason):
    try:
        rows = con.execute(
            "SELECT id, payload_json FROM shadow_jobs WHERE job_type='boost_step' "
            "AND status IN (%s)" % ",".join("?" * len(from_states)),
            tuple(from_states)).fetchall()
    except sqlite3.Error:
        return 0
    n = 0
    now = _now_iso()
    for r in rows:
        p = _read_json_map(r[1])
        try:
            rid = int(p.get("run_id") or 0)
        except (TypeError, ValueError):
            rid = 0
        if rid != int(run_id):
            continue
        try:
            con.execute(
                "UPDATE shadow_jobs SET status=?, finished_at=?, result_json=? WHERE id=?",
                (to_status, now, json.dumps({"ok": to_status in ("skipped", "done"),
                                             "skipped": True, "reason": reason}, ensure_ascii=False),
                 int(r[0])))
            n += 1
        except sqlite3.Error:
            pass
    return n


def _stop_batch_soft(con, batch_id, note, activity_path=None, actor="shadow_boost"):
    """终止/中断/取消批次：prune_node=False（绝不剪枝，不把中断写成零产出）。"""
    try:
        row = con.execute("SELECT status FROM living_water_batches WHERE id=?", (int(batch_id),)).fetchone()
        if not row:
            return
        if str(row[0] or "") in ("stopped", "promoted"):
            return
        st.shadow_stop_batch(con, int(batch_id), note=str(note or "")[:500],
                             prune_node=False, actor=actor, activity_path=activity_path)
    except Exception:  # noqa: BLE001
        try:
            con.rollback()
        except sqlite3.Error:
            pass


def _finalize_terminal(con, run, state, reason, now=None, activity_path=None,
                       main_db_path=None, release_ops=False, extra_summary=None):
    r = _run_row(con, int(run["id"])) or _rowdict(run)
    if not r:
        return None
    if str(r.get("state") or "") in TERMINAL_STATES:
        return r
    dt = _now_dt(now)
    now_iso = _iso(dt)
    cfg = _read_json_map(r.get("config_json"))
    batch_ids = [int(x) for x in (cfg.get("batch_ids") or [])]
    prog = progress_for_run(con, int(r["id"]))
    summary = _read_json_map(r.get("summary_json"))
    summary.update({"progress": prog, "finished_at": now_iso, "terminal_reason": str(reason or "")})
    if extra_summary:
        summary.update(extra_summary)
    evaluation = None
    if state == "completed" and batch_ids:
        bid = batch_ids[0]
        try:
            # 先落 evaluated，让 evaluate_batch 看到完整终态（queries 全 done => complete）
            con.execute("UPDATE living_water_batches SET status='evaluated', updated_at=? "
                        "WHERE id=? AND status IN ('approved','running')", (now_iso, bid))
            con.commit()
            ev = st.evaluate_batch(con, bid, write_event=True, actor="shadow_boost",
                                   note="shadow_boost finalize", activity_path=activity_path,
                                   main_db_path=main_db_path)
            evaluation = {"metrics": ev.get("metrics"), "verdict": ev.get("verdict"),
                          "rule_version": ev.get("rule_version"),
                          "diagnostic_codes": ev.get("diagnostic_codes")}
        except Exception as exc:  # noqa: BLE001
            evaluation = {"error": "%s: %s" % (type(exc).__name__, exc)}
        summary["evaluation"] = evaluation
    elif batch_ids and state in ("cancelled", "partial", "failed", "interrupted"):
        _stop_batch_soft(con, batch_ids[0], "shadow_boost %s: %s" % (state, reason or ""),
                         activity_path=activity_path, actor="shadow_boost")
    # 关闭未结算用量：queued 取消可释放；其他保守记 unknown
    _close_open_ops(con, int(r["id"]), release=bool(release_ops))
    # 续跑标记/任务收口
    _begin_immediate(con)
    try:
        cur_run = _run_row(con, int(r["id"])) or {}
        if str(cur_run.get("state") or "") in TERMINAL_STATES:
            con.rollback()
            return cur_run
        _mark_jobs_for_run(con, int(r["id"]), ("queued",), "skipped",
                           "run_terminal:%s" % state)
        con.execute(
            "UPDATE shadow_boost_runs SET state=?, finished_at=?, reason=?, summary_json=?, "
            "version=COALESCE(version,1)+1, last_heartbeat_at=? WHERE id=?",
            (state, now_iso, str(reason or "")[:300], json.dumps(summary, ensure_ascii=False),
             now_iso, int(r["id"])))
        for bid in batch_ids:
            ctl = _control_row(con, bid)
            if ctl:
                ctl_result = _read_json_map(ctl.get("result_json"))
                ctl_result.update({"state": state, "reason": str(reason or ""),
                                   "finished_at": now_iso})
                if evaluation is not None:
                    ctl_result["evaluation"] = evaluation
                con.execute(
                    "UPDATE shadow_batch_control SET state=?, result_json=?, version=COALESCE(version,1)+1, "
                    "lease_owner='', lease_until=NULL WHERE batch_id=?",
                    (state, json.dumps(ctl_result, ensure_ascii=False), bid))
        con.commit()
    except Exception:
        con.rollback()
        raise
    _audit(activity_path, int(r["id"]), "boost_%s" % state,
           "reason=%s progress=%s" % (reason or "", json.dumps(prog, ensure_ascii=False)))
    return _run_row(con, int(r["id"]))


def _finalize_cancelled(con, run, now=None, activity_path=None, release_ops=False):
    return _finalize_terminal(con, run, "cancelled", "cancelled_by_user", now=now,
                              activity_path=activity_path, release_ops=release_ops)


def control_run(con, run_id, payload, now=None, activity_path=None, main_db_path=None):
    if not isinstance(payload, dict):
        raise BoostError("请求体必须是 JSON 对象", 400, "bad_payload")
    action = str(payload.get("action") or "").strip().lower()
    if action not in ("stop", "resume"):
        raise BoostError("action 仅支持 stop / resume", 400, "bad_action")
    req_id = payload.get("request_id")
    if not isinstance(req_id, str) or not req_id.strip():
        raise BoostError("缺少 request_id", 400, "bad_request_id")
    ev = payload.get("expected_version")
    if isinstance(ev, bool) or not isinstance(ev, int) or ev < 1:
        raise BoostError("expected_version 必须为正整数", 400, "bad_expected_version")
    reason = str(payload.get("reason") or "")[:200]
    dt = _now_dt(now)
    now_iso = _iso(dt)
    r = _run_row(con, run_id)
    if not r:
        raise BoostError("加速会话不存在：run_id=%s" % run_id, 404, "run_not_found", recoverable=False)
    if str(r.get("state") or "") in TERMINAL_STATES:
        if action == "stop":
            out = get_run_detail(con, run_id, now=dt)
            out["ok"] = True
            out["idempotent"] = True
            return out
        raise BoostError("已结束会话不可恢复", 409, "run_terminal", recoverable=False)
    if int(r.get("version") or 1) != ev:
        raise BoostError("会话版本已变化（expected_version=%s，当前=%s）" % (ev, r.get("version")),
                         409, "version_conflict", next_action="刷新会话详情后重试")
    cfg = _read_json_map(r.get("config_json"))
    batch_ids = [int(x) for x in (cfg.get("batch_ids") or [])]
    bid = batch_ids[0] if batch_ids else 0
    if action == "stop":
        if str(r.get("state") or "") == "stopping":
            return get_run_detail(con, run_id, now=dt)
        _begin_immediate(con)
        try:
            cur = _run_row(con, run_id)
            if str(cur.get("state") or "") in TERMINAL_STATES:
                con.rollback()
                out = get_run_detail(con, run_id, now=dt)
                out["idempotent"] = True
                return out
            if int(cur.get("version") or 1) != ev:
                raise BoostError("会话版本已变化", 409, "version_conflict")
            # 是否有在途 boost_step 正在运行？
            running_job = None
            for jr in con.execute(
                    "SELECT id, payload_json FROM shadow_jobs WHERE job_type='boost_step' "
                    "AND status='running'").fetchall():
                p = _read_json_map(jr[1])
                if int(p.get("run_id") or 0) == int(run_id):
                    running_job = int(jr[0])
                    break
            # queued 且未认领：直接取消并释放预留
            if str(cur.get("state") or "") == "queued" and running_job is None:
                _mark_jobs_for_run(con, int(run_id), ("queued",), "skipped", "cancelled_before_start")
                con.execute(
                    "UPDATE shadow_boost_runs SET state='cancelled', cancel_requested_at=?, "
                    "finished_at=?, reason=?, version=COALESCE(version,1)+1 WHERE id=?",
                    (now_iso, now_iso, "cancelled_before_start", int(run_id)))
                for b2 in batch_ids:
                    ctl = _control_row(con, b2)
                    if ctl:
                        con.execute("UPDATE shadow_batch_control SET state='cancelled', version=COALESCE(version,1)+1, "
                                    "lease_owner='', lease_until=NULL, result_json=? WHERE batch_id=?",
                                    (json.dumps({"state": "cancelled", "reason": "cancelled_before_start"},
                                                ensure_ascii=False), b2))
                con.commit()
                _close_open_ops(con, int(run_id), release=True)
                _stop_batch_soft(con, bid, "shadow_boost cancelled_before_start",
                                 activity_path=activity_path)
                out = get_run_detail(con, run_id, now=dt)
                out["idempotent"] = False
                return out
            con.execute(
                "UPDATE shadow_boost_runs SET state='stopping', cancel_requested_at=?, reason=?, "
                "version=COALESCE(version,1)+1, last_heartbeat_at=? WHERE id=?",
                (now_iso, reason or "stop_requested", now_iso, int(run_id)))
            for b2 in batch_ids:
                if _control_row(con, b2):
                    con.execute(
                        "UPDATE shadow_batch_control SET state='stopping', version=COALESCE(version,1)+1 "
                        "WHERE batch_id=?", (b2,))
            con.commit()
        except BoostError:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            raise
        except Exception:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            raise
        # waiting/interrupted 无在途任务：立即取消；有在途任务等待步骤收口
        if running_job is None and str(r.get("state") or "") in ("waiting", "interrupted"):
            _finalize_cancelled(con, _run_row(con, run_id), now=dt,
                                activity_path=activity_path, release_ops=False)
        elif running_job is None:
            # 没有 running job 但也不是 queued；检查是否仅 queued 下一步可取消
            queued_n = 0
            for jr in con.execute(
                    "SELECT payload_json FROM shadow_jobs WHERE job_type='boost_step' "
                    "AND status='queued'").fetchall():
                p = _read_json_map(jr[0])
                if int(p.get("run_id") or 0) == int(run_id):
                    queued_n += 1
            if queued_n == 0:
                _finalize_cancelled(con, _run_row(con, run_id), now=dt,
                                    activity_path=activity_path, release_ops=False)
        _audit(activity_path, int(run_id), "boost_stop_requested", reason or "stop_requested")
        return get_run_detail(con, run_id, now=dt)
    # resume
    if str(r.get("state") or "") != "interrupted":
        raise BoostError("resume 仅对 interrupted 会话开放（当前 %s）" % r.get("state"),
                         409, "not_interrupted", next_action="等待中断或人工对账")
    deadline = _parse_dt(r.get("deadline_at"))
    if not deadline or dt >= deadline:
        raise BoostError("原会话已超过截止时间，不能恢复（不重置时限）", 409, "deadline_expired",
                         recoverable=False)
    ctl = _control_row(con, bid)
    if not ctl or not str(ctl.get("step") or ""):
        raise BoostError("缺少批次控制游标，不能恢复", 409, "cursor_missing")
    # 未核实共享预算 unknown 时禁止 resume
    try:
        unk = int(con.execute(
            "SELECT COUNT(*) FROM shadow_boost_usage WHERE run_id=? AND state='unknown'",
            (int(run_id),)).fetchone()[0] or 0)
        if unk > 0:
            raise BoostError("存在 unknown 用量，人工对账前不能恢复", 409, "shared_budget_unknown")
    except sqlite3.Error:
        pass
    step = str(ctl.get("step") or "harvest")
    new_ver = int(ctl.get("version") or 1) + 1
    try:
        _begin_immediate(con)
        cur = _run_row(con, run_id)
        if str(cur.get("state") or "") != "interrupted":
            raise BoostError("会话状态已变化", 409, "not_interrupted")
        if int(cur.get("version") or 1) != ev:
            raise BoostError("会话版本已变化", 409, "version_conflict")
        # 重新批准批次（heartbeat 中断时为 failed；显式中断时为 stopped）
        # 并恢复被 _stop_batch_soft 置为 skipped/rejected 的未跑词，否则 resume 后无词可跑
        try:
            con.execute(
                "UPDATE living_water_batches SET status='approved', updated_at=? "
                "WHERE id=? AND status IN ('failed','stopped')", (now_iso, bid))
            con.execute(
                "UPDATE query_queue SET status='pending', approval_status='approved', used_on=NULL "
                "WHERE batch_id=? AND approval_status='rejected' AND status='skipped'", (bid,))
        except sqlite3.Error:
            pass
        con.execute(
            "UPDATE shadow_boost_runs SET state='queued', version=COALESCE(version,1)+1, "
            "last_heartbeat_at=?, reason='' WHERE id=?", (now_iso, int(run_id)))
        con.execute(
            "UPDATE shadow_batch_control SET state='queued', version=?, lease_owner='', "
            "lease_until=NULL WHERE batch_id=?", (new_ver, bid))
        from workbench import shadow_worker as swk  # noqa: PLC0415
        job = swk.enqueue_job_tx(con, "boost_step", {
            "run_id": int(run_id), "batch_id": int(bid), "step": step,
            "cursor_version": new_ver, "boost_run_id": int(run_id),
            "job_source": "shadow_boost", "resumed": True,
        }, job_key="boost:%s:%s:%s:%s" % (int(run_id), int(bid), step, new_ver))
        con.execute("UPDATE shadow_batch_control SET last_job_id=? WHERE batch_id=?",
                    (int(job["id"]), bid))
        con.commit()
    except BoostError:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        raise
    except Exception:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        raise
    _audit(activity_path, int(run_id), "boost_resumed", "step=%s" % step)
    out = get_run_detail(con, run_id, now=dt)
    return out


def stop_by_batch(con, batch_id, reason="", actor="user", now=None, activity_path=None):
    """旧批次 stop 接口委托：进入加速会话取消流程。"""
    ctl = _control_row(con, batch_id)
    if not ctl or not ctl.get("run_id"):
        raise BoostError("批次无加速会话控制记录", 404, "no_boost_control")
    run_id = int(ctl["run_id"])
    r = _run_row(con, run_id) or {}
    if str(r.get("state") or "") in TERMINAL_STATES:
        return get_run_detail(con, run_id, now=now)
    if str(r.get("state") or "") == "stopping":
        return get_run_detail(con, run_id, now=now)
    return control_run(con, run_id, {
        "action": "stop", "request_id": "legacy_stop_%s_%s" % (batch_id, uuid.uuid4().hex[:8]),
        "expected_version": int(r.get("version") or 1), "reason": reason or actor or "legacy_stop",
    }, now=now, activity_path=activity_path)


# ─────────────────────────── Worker 微批执行 ───────────────────────────
def _manifest_from_control(ctl):
    rows = _read_json_list(ctl.get("query_manifest_json"))
    out = []
    for q in rows:
        if isinstance(q, dict):
            out.append(q)
    return out


def _step_check_state(con, run_id):
    r = _run_row(con, run_id)
    if not r:
        return "missing", None
    if str(r.get("state") or "") in TERMINAL_STATES:
        return "terminal", r
    if str(r.get("state") or "") in ("stopping", "cancelled") or r.get("cancel_requested_at"):
        return "cancelled", r
    return "active", r


def _complete_step(con, run_id, batch_id, step, expected_version, now, cursor_updates=None,
                   result_summary=None, activity_path=None, next_step_override=None):
    dt = _now_dt(now)
    now_iso = _iso(dt)
    next_step = None
    if step in TRIAL_STEPS:
        idx = TRIAL_STEPS.index(step)
        next_step = TRIAL_STEPS[idx + 1] if idx + 1 < len(TRIAL_STEPS) else None
    if next_step_override is not None:
        next_step = next_step_override if next_step_override in TRIAL_STEPS else None
    _begin_immediate(con)
    try:
        run = _run_row(con, run_id)
        if not run:
            con.rollback()
            return {"ok": False, "error": "run_not_found"}
        if str(run.get("state") or "") in TERMINAL_STATES:
            con.rollback()
            return {"ok": True, "skipped": True, "reason": "run_terminal"}
        if str(run.get("state") or "") in ("stopping",) or run.get("cancel_requested_at"):
            con.rollback()
            _finalize_cancelled(con, run, now=dt, activity_path=activity_path, release_ops=False)
            return {"ok": True, "cancelled": True}
        ctl = _control_row(con, batch_id)
        if not ctl:
            con.rollback()
            return {"ok": False, "error": "control_missing"}
        if int(ctl.get("version") or 1) != int(expected_version) or str(ctl.get("step") or "") != step:
            con.rollback()
            return {"ok": True, "skipped": True, "reason": "stale_step"}
        cursor = _read_json_map(ctl.get("cursor_json"))
        if isinstance(cursor_updates, dict):
            for k, v in cursor_updates.items():
                if k == "counters" and isinstance(v, dict):
                    cur_cnt = cursor.get("counters") if isinstance(cursor.get("counters"), dict) else {}
                    cur_cnt.update(v)
                    cursor["counters"] = cur_cnt
                else:
                    cursor[k] = v
        new_version = int(ctl.get("version") or 1) + 1
        if next_step:
            from workbench import shadow_worker as swk  # noqa: PLC0415
            job = swk.enqueue_job_tx(con, "boost_step", {
                "run_id": int(run_id), "batch_id": int(batch_id), "step": next_step,
                "cursor_version": new_version, "boost_run_id": int(run_id),
                "job_source": "shadow_boost",
            }, job_key="boost:%s:%s:%s:%s" % (int(run_id), int(batch_id), next_step, new_version))
            con.execute(
                "UPDATE shadow_batch_control SET step=?, state='running', version=?, cursor_json=?, "
                "last_job_id=?, lease_owner='', lease_until=NULL WHERE batch_id=?",
                (next_step, new_version, json.dumps(cursor, ensure_ascii=False),
                 int(job["id"]), int(batch_id)))
            summary = _read_json_map(run.get("summary_json"))
            if result_summary:
                summary.setdefault("steps", {})[step] = result_summary
                if result_summary.get("deep_probe_partial_timeout"):
                    summary["deep_probe_partial_timeout"] = True
                    summary["deep_probe_warning"] = str(result_summary.get("deep_probe_warning") or "timeout")
            summary["last_step"] = step
            con.execute(
                "UPDATE shadow_boost_runs SET state='running', version=COALESCE(version,1)+1, "
                "last_heartbeat_at=?, summary_json=? WHERE id=?",
                (now_iso, json.dumps(summary, ensure_ascii=False), int(run_id)))
            con.commit()
            return {"ok": True, "next_step": next_step, "job_id": int(job["id"]),
                    "version": new_version}
        con.rollback()
        return {"ok": True, "next_step": None}
    except Exception:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        raise


def _block_waiting(con, run, control, reason, now, cursor_extra=None, next_retry_at=None):
    dt = _now_dt(now)
    now_iso = _iso(dt)
    _begin_immediate(con)
    try:
        cur = _run_row(con, int(run["id"]))
        if not cur or str(cur.get("state") or "") in TERMINAL_STATES:
            con.rollback()
            return
        if cur.get("cancel_requested_at") or str(cur.get("state") or "") == "stopping":
            con.rollback()
            _finalize_cancelled(con, cur, now=dt, activity_path=None)
            return
        cursor = _read_json_map((control or {}).get("cursor_json"))
        if isinstance(cursor_extra, dict):
            cursor.update(cursor_extra)
        if next_retry_at:
            cursor["next_retry_at"] = _iso(next_retry_at) if isinstance(next_retry_at, datetime) else str(next_retry_at)
        con.execute(
            "UPDATE shadow_boost_runs SET state='waiting', reason=?, version=COALESCE(version,1)+1, "
            "last_heartbeat_at=? WHERE id=?", (str(reason)[:300], now_iso, int(run["id"])))
        if control:
            con.execute(
                "UPDATE shadow_batch_control SET state='waiting', cursor_json=?, "
                "version=COALESCE(version,1)+1, lease_owner='', lease_until=NULL WHERE batch_id=?",
                (json.dumps(cursor, ensure_ascii=False), int(control["batch_id"])))
        con.commit()
    except Exception:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        raise


def _run_cmd(cmd, runner=None, timeout=90):
    if runner is not None:
        try:
            res = runner(cmd, cwd=str(ROOT), timeout=timeout)
        except TypeError:
            res = runner(cmd)
    else:
        try:
            res = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            return {"rc": 124, "stdout": str(getattr(exc, "stdout", "") or ""),
                    "stderr": "timeout", "elapsed_ms": int(timeout * 1000), "timeout": True}
    rc = getattr(res, "returncode", None)
    if isinstance(res, dict):
        rc = res.get("returncode", res.get("rc"))
    try:
        rc = int(rc) if rc is not None else -1
    except (TypeError, ValueError):
        rc = -1
    out = str(getattr(res, "stdout", "") if not isinstance(res, dict) else res.get("stdout", "") or "")
    err = str(getattr(res, "stderr", "") if not isinstance(res, dict) else res.get("stderr", "") or "")
    return {"rc": rc, "stdout": out, "stderr": err, "elapsed_ms": 0,
            "timeout": bool(isinstance(res, dict) and res.get("timeout"))}


def _rate_limited(text):
    t = str(text or "").lower()
    return any(k in t for k in ("429", "too many requests", "rate limit", "rate-limited",
                                "ratelimit", "throttl"))


def _reserve_for_step(con, run_row, batch_id, date_str, kind, max_units):
    du = daily_usage(con, date_str)
    tot = _usage_totals(con, date_str, batch_id=batch_id)
    daily_key = {"search": "search_requests", "model": "model_requests",
                 "page": "page_requests"}[kind]
    per_batch_key = {"search": "search_requests", "model": "model_requests",
                     "page": "page_requests"}[kind]
    rem_daily = int(BOOST_DAILY_LIMITS[daily_key]) - int(du.get(daily_key) or 0)
    rem_batch = int(PER_BATCH_LIMITS[per_batch_key]) - int(tot.get(kind) or 0)
    cap = min(int(max_units), max(0, rem_daily), max(0, rem_batch))
    if cap <= 0:
        return None, 0
    op_id = _reserve_op(con, run_row["id"], batch_id, date_str, kind, cap,
                        provider="shadow_boost_step")
    return op_id, cap


def _audit_step(activity_path, run_id, action, detail="", actor="shadow_boost"):
    _audit(activity_path, run_id, action, detail, actor=actor)


def _record_hits(con, run_id, batch_id, ctl, manifest_queries, pre_max, main_known,
                 now, activity_path=None):
    qrows = [q for q in manifest_queries if q.get("id") is not None]
    qids = [int(q["id"]) for q in qrows]
    if not qids:
        return {"sampled_ids": [], "sampled_domains": [], "discovered_count": 0,
                "done_counts": {}, "new_hits": 0,
                "filtered": {"cn_tld": 0, "domestic_b2b": 0, "chinese_signal": 0,
                             "invalid_host": 0, "total": 0}}
    ph = ",".join("?" * len(qids))
    rows = con.execute(
        "SELECT DISTINCT c.id AS cid, COALESCE(c.root_domain,'') AS rd, "
        "COALESCE(c.domain,'') AS dom, COALESCE(c.title,'') AS title, "
        "COALESCE(c.name,'') AS name, COALESCE(c.company,'') AS company, "
        "cn.query_id AS qid "
        "FROM candidate_nodes cn JOIN candidates c ON c.id=cn.candidate_id "
        "WHERE cn.query_id IN (%s) AND c.id > ? ORDER BY cn.query_id, c.id" % ph,
        tuple(qids + [int(pre_max or 0)])).fetchall()
    by_q = {qid: [] for qid in qids}
    filtered_counts = {"cn_tld": 0, "domestic_b2b": 0, "chinese_signal": 0, "invalid_host": 0, "total": 0}
    for row in rows:
        rd = sww.canonical_root_domain(row["rd"] or row["dom"] or "")
        if not rd:
            continue
        if rd in main_known:
            continue
        freason = sww.classify_overseas_domain(
            row["dom"] or row["rd"] or "",
            title=row["title"] or row["name"] or row["company"] or "",
            description="", site_name="")
        if freason:
            filtered_counts[freason] = int(filtered_counts.get(freason) or 0) + 1
            filtered_counts["total"] = int(filtered_counts.get("total") or 0) + 1
            continue
        qid = int(row["qid"])
        if qid in by_q:
            if rd not in [x[1] for x in by_q[qid]]:
                by_q[qid].append((int(row["cid"]), rd))
    sampled_ids = []
    sampled_domains = []
    seen_primary = set()
    discovered = []
    discovered_domains = set()
    per_q_limit = int(PER_BATCH_LIMITS["first_round_per_query"])
    global_sample_cap = int(PER_BATCH_LIMITS["first_round_max_domains"])
    max_domains = int(PER_BATCH_LIMITS["max_domains"])
    for q in qrows:
        qid = int(q["id"])
        q_count = 0
        for cid, rd in by_q.get(qid, []):
            if len(discovered_domains) >= max_domains:
                break
            if rd in discovered_domains:
                attribution = "auxiliary"
            else:
                attribution = "primary"
                seen_primary.add(rd)
                discovered_domains.add(rd)
            is_sampled = (q_count < per_q_limit and len(sampled_ids) < global_sample_cap
                          and rd not in sampled_domains)
            sample_rank = 0
            stage = "discovered"
            if is_sampled:
                sampled_ids.append(cid)
                sampled_domains.append(rd)
                sample_rank = len(sampled_ids)
                stage = "sampled"
                q_count += 1
            discovered.append((cid, rd, qid, attribution, sample_rank, stage))
            try:
                con.execute(
                    "INSERT INTO shadow_boost_hits (run_id, batch_id, query_id, candidate_id, "
                    "root_domain, attribution, sample_rank, stage, evidence_json, reason, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(run_id,batch_id,query_id,root_domain) DO UPDATE SET "
                    "candidate_id=excluded.candidate_id, attribution=excluded.attribution, "
                    "sample_rank=MAX(shadow_boost_hits.sample_rank, excluded.sample_rank), "
                    "stage=CASE WHEN excluded.sample_rank>0 THEN 'sampled' ELSE shadow_boost_hits.stage END, "
                    "updated_at=excluded.updated_at",
                    (int(run_id), int(batch_id), qid, cid, rd, attribution, sample_rank, stage,
                     json.dumps({"source": "harvest"}, ensure_ascii=False),
                     "main_duplicate" if rd in main_known else "", _iso(_now_dt(now))))
            except sqlite3.Error:
                pass
        if len(discovered_domains) >= max_domains:
            # 余下词标 done(0) 以防重复采集；超上限只保留已登记证据
            pass
    con.commit()
    # 标记清单内仍 pending 的词为 done（本次采集成功；空集成功跳过）
    done_counts = {}
    for qid in qids:
        cnt = len(by_q.get(qid, []))
        done_counts[qid] = cnt
        try:
            con.execute(
                "UPDATE query_queue SET status='done', used_on=?, found_cnt=? "
                "WHERE id=? AND status='pending'",
                (_now_dt(now).date().isoformat(), cnt, qid))
        except sqlite3.Error:
            pass
    con.commit()
    return {"sampled_ids": sampled_ids, "sampled_domains": sampled_domains,
            "discovered_count": len({x[1] for x in discovered}),
            "done_counts": done_counts, "new_hits": len(discovered),
            "filtered": filtered_counts}


def _pending_harvest_queries(con, manifest_queries):
    """结合 query_queue 实时 status 判断仍需采集的词（旧库缺表时回退 manifest 快照）。"""
    qrows = [q for q in (manifest_queries or []) if isinstance(q, dict) and q.get("id") is not None]
    if not qrows:
        return []
    qids = []
    for q in qrows:
        try:
            qids.append(int(q["id"]))
        except (TypeError, ValueError):
            pass
    live = {}
    if qids:
        try:
            ph = ",".join("?" * len(qids))
            for r in con.execute(
                    "SELECT id, COALESCE(status,'') FROM query_queue WHERE id IN (%s)" % ph,
                    tuple(qids)).fetchall():
                try:
                    live[int(r[0])] = str(r[1] or "").strip().lower()
                except (TypeError, ValueError):
                    pass
        except sqlite3.Error as exc:
            logger.warning("harvest 恢复读取 query_queue 实时状态失败，回退 manifest 快照：%s", exc)
    out = []
    for q in qrows:
        try:
            qid = int(q["id"])
        except (TypeError, ValueError):
            continue
        status = live.get(qid, str(q.get("status") or "").strip().lower())
        if status == "pending":
            out.append(q)
    return out


def _do_harvest(con, run, ctl, manifest_queries, cursor, now, runner=None,
                db_path=None, main_db_path=None, activity_path=None):
    date_str = _now_dt(now).date().isoformat()
    pending = _pending_harvest_queries(con, manifest_queries)
    if not pending:
        return {"ok": True, "skipped": True, "reason": "no_pending_queries",
                "cursor": cursor, "summary": {"step": "harvest", "skipped": "no_pending_queries"}}
    qids = [int(q["id"]) for q in pending]
    try:
        main_known = sdb.read_known_root_domains(main_db_path)
        # 额外确认主库可读（避免静默忽略去重）
        mcon = sdb.get_main_ro_conn(main_db_path)
        try:
            mcon.execute("SELECT COUNT(*) FROM candidates").fetchone()
        finally:
            mcon.close()
    except Exception as exc:  # noqa: BLE001
        _finalize_terminal(con, run, "interrupted", "main_dedup_unavailable: %s" % exc,
                           now=now, activity_path=activity_path, main_db_path=main_db_path)
        return {"ok": True, "interrupted": True, "reason": "main_dedup_unavailable"}
    op_id, cap = _reserve_for_step(con, run, int(ctl["batch_id"]), date_str, "search", 12)
    if cap <= 0:
        _finalize_terminal(con, run, "partial", "budget_exhausted:search",
                           now=now, activity_path=activity_path, main_db_path=main_db_path)
        return {"ok": True, "budget_exhausted": True}
    usage_path = None
    try:
        fd, usage_path = tempfile.mkstemp(prefix="boost_usage_", suffix=".json")
        os.close(fd)
        py = sys.executable or "python"
        cmd = [py, str(TOOLS / "harvest_tavily.py"), "--db", str(db_path),
               "--exclude-db", str(main_db_path), "--batch-id", str(int(ctl["batch_id"])),
               "--query-ids", ",".join(str(x) for x in qids), "--strict-scope",
               "--no-fallback", "--usage-json", usage_path]
        res = _run_cmd(cmd, runner=runner, timeout=90)
        actual = _read_usage_file(usage_path)
        _settle_op(con, op_id, actual_by_kind=actual, unknown=(actual is None))
        text = (res.get("stdout") or "") + "\n" + (res.get("stderr") or "")
        if res.get("rc") == 3:
            # 唯一决策者：harvest rc=3 → shadow_websearch（同一 scope/usage）
            op2, cap2 = _reserve_for_step(con, run, int(ctl["batch_id"]), date_str, "search", 12)
            if cap2 <= 0:
                _finalize_terminal(con, run, "partial", "budget_exhausted:search_fallback",
                                   now=now, activity_path=activity_path, main_db_path=main_db_path)
                return {"ok": True, "budget_exhausted": True}
            fd2, up2 = tempfile.mkstemp(prefix="boost_usage_", suffix=".json")
            os.close(fd2)
            try:
                fb_cmd = [py, str(ROOT / "workbench" / "shadow_websearch.py"),
                          "--db", str(db_path), "--exclude-db", str(main_db_path),
                          "--batch-id", str(int(ctl["batch_id"])),
                          "--query-ids", ",".join(str(x) for x in qids),
                          "--strict-scope", "--usage-json", up2]
                fb_res = _run_cmd(fb_cmd, runner=runner, timeout=90)
                factorial = _read_usage_file(up2)
                _settle_op(con, op2, actual_by_kind=factorial, unknown=(factorial is None))
                res = fb_res
                text += "\n" + (fb_res.get("stdout") or "") + "\n" + (fb_res.get("stderr") or "")
            finally:
                try:
                    os.unlink(up2)
                except OSError:
                    pass
        status, r = _step_check_state(con, int(run["id"]))
        if status == "cancelled":
            return {"ok": True, "cancelled": True}
        if res.get("rc") != 0:
            if _rate_limited(text):
                nxt = _now_dt(now) + timedelta(seconds=60)
                _block_waiting(con, run, ctl, "rate_limited", now,
                               cursor_extra={"next_retry_at": _iso(nxt)},
                               next_retry_at=nxt)
                return {"ok": True, "waiting": "rate_limited", "log": text[:600]}
            _finalize_terminal(con, run, "failed", "harvest_failed:rc=%s" % res.get("rc"),
                               now=now, activity_path=activity_path, main_db_path=main_db_path)
            return {"ok": True, "failed": "harvest_failed", "log": text[:600]}
        rec = _record_hits(con, int(run["id"]), int(ctl["batch_id"]), ctl,
                           manifest_queries, cursor.get("pre_max_candidate_id") or 0,
                           main_known, now, activity_path=activity_path)
        new_cursor = dict(cursor)
        new_cursor.update({"sampled_ids": rec["sampled_ids"],
                           "sampled_domains": rec["sampled_domains"],
                           "discovered_count": rec["discovered_count"],
                           "harvest_done": True})
        return {"ok": True, "cursor": new_cursor,
                "summary": {"step": "harvest", "queries": len(qids),
                            "new_domains": rec["discovered_count"],
                            "sampled": len(rec["sampled_ids"]),
                            "filtered": rec.get("filtered") or {}}}
    finally:
        if usage_path:
            try:
                os.unlink(usage_path)
            except OSError:
                pass


def _scoped_domains_for_step(con, run_id, step, cursor):
    ids = []
    for x in cursor.get("sampled_ids") or []:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            pass
    if not ids:
        # 也允许从 hits 表补取（断点恢复）
        try:
            for r in con.execute(
                    "SELECT DISTINCT candidate_id FROM shadow_boost_hits WHERE run_id=? "
                    "AND sample_rank>0 AND candidate_id IS NOT NULL ORDER BY sample_rank",
                    (int(run_id),)).fetchall():
                ids.append(int(r[0]))
        except sqlite3.Error:
            pass
    if step == "deep_probe":
        # §5.2 步骤5：仅探测非 rejected/hard_reject 且尚无公开邮箱的已抽样候选；
        # 已有可信公开邮箱直接跳过；每子进程最多 2 域，由游标分批推进避免 90s 强杀。
        done = set()
        for x in cursor.get("deep_probe_done_ids") or []:
            try:
                done.add(int(x))
            except (TypeError, ValueError):
                pass
        picked = []
        eligible_seen = 0
        cap_total = int(PER_BATCH_LIMITS["deep_probe"])
        for cid in ids:
            row = con.execute("SELECT * FROM candidates WHERE id=?", (int(cid),)).fetchone()
            if not row:
                continue
            cd = _rowdict(row)
            status = str(cd.get("status") or "").strip().lower()
            bucket = str(cd.get("bucket") or "").strip().lower()
            if status in ("rejected", "parked_qdd") or bucket == "hard_reject":
                continue
            if st._row_credible_email(cd):
                continue
            eligible_seen += 1
            if eligible_seen > cap_total:
                break
            if int(cid) in done:
                continue
            picked.append(int(cid))
            if len(picked) >= int(DEEP_PROBE_STEP_DOMAINS):
                break
        return picked
    if step == "email_hunt":
        # 仅对缺可信邮箱的相关公司补邮；低相关/已拒绝/已有可信地址/重复主域跳过
        picked = []
        for cid in ids:
            row = con.execute("SELECT * FROM candidates WHERE id=?", (int(cid),)).fetchone()
            if not row:
                continue
            cd = _rowdict(row)
            if not st._row_relevant(cd) or st._row_credible_email(cd):
                continue
            picked.append(int(cid))
            if len(picked) >= int(PER_BATCH_LIMITS["email_hunt"]):
                break
        return picked
    return ids


def _do_scoped_step(con, run, ctl, step, cursor, now, runner=None, llm_fn=None,
                    db_path=None, main_db_path=None, activity_path=None):
    date_str = _now_dt(now).date().isoformat()
    sampled_ids = _scoped_domains_for_step(con, int(run["id"]), step, cursor)
    if not sampled_ids:
        return {"ok": True, "skipped": True, "reason": "empty_scope",
                "cursor": cursor, "summary": {"step": step, "skipped": "empty_scope"}}
    py = sys.executable or "python"
    usage_path = None
    op_id = None
    if step in ("enrich", "deep_probe"):
        step_kind, max_units = "page", (60 if step == "enrich" else 40)
        op_id, cap = _reserve_for_step(con, run, int(ctl["batch_id"]), date_str, step_kind, max_units)
        if cap <= 0:
            _finalize_terminal(con, run, "partial", "budget_exhausted:%s" % step_kind,
                               now=now, activity_path=activity_path, main_db_path=main_db_path)
            return {"ok": True, "budget_exhausted": True}
    elif step == "email_hunt":
        step_kind, max_units = "search", 4
        op_id, cap = _reserve_for_step(con, run, int(ctl["batch_id"]), date_str, step_kind, max_units)
        if cap <= 0:
            _finalize_terminal(con, run, "partial", "budget_exhausted:search",
                               now=now, activity_path=activity_path, main_db_path=main_db_path)
            return {"ok": True, "budget_exhausted": True}
    else:
        step_kind, max_units = None, 0
    try:
        fd, usage_path = tempfile.mkstemp(prefix="boost_usage_", suffix=".json")
        os.close(fd)
        ids_arg = ",".join(str(x) for x in sampled_ids)
        if step == "enrich":
            cmd = [py, str(TOOLS / "enrich_candidates.py"), "--db", str(db_path),
                   "--only-ids", ids_arg, "--strict-scope", "--usage-json", usage_path]
        elif step == "classify":
            cmd = [py, str(TOOLS / "classify.py"), "--db", str(db_path), "--write",
                   "--only-ids", ids_arg, "--strict-scope", "--usage-json", usage_path]
        elif step == "deep_probe":
            doms = []
            for cid in sampled_ids:
                row = con.execute("SELECT COALESCE(domain,'') FROM candidates WHERE id=?",
                                  (int(cid),)).fetchone()
                if row and row[0]:
                    doms.append(str(row[0]))
            if not doms:
                if op_id:
                    _settle_op(con, op_id, actual_by_kind={}, release=True)
                return {"ok": True, "skipped": True, "reason": "empty_scope",
                        "cursor": cursor, "summary": {"step": step, "skipped": "empty_scope"}}
            cmd = [py, str(TOOLS / "deep_probe.py"), "--db", str(db_path), "--write",
                   "--domains", ",".join(doms), "--strict-scope", "--usage-json", usage_path]
        else:  # email_hunt --infer-dm（0 Hunter）
            doms = []
            for cid in sampled_ids:
                row = con.execute("SELECT COALESCE(domain,'') FROM candidates WHERE id=?",
                                  (int(cid),)).fetchone()
                if row and row[0]:
                    doms.append(str(row[0]))
            if not doms:
                if op_id:
                    _settle_op(con, op_id, actual_by_kind={}, release=True)
                return {"ok": True, "skipped": True, "reason": "empty_scope",
                        "cursor": cursor, "summary": {"step": step, "skipped": "empty_scope"}}
            cmd = [py, str(TOOLS / "email_hunt.py"), "--db", str(db_path), "--infer-dm",
                   "--domains", ",".join(doms), "--limit", str(PER_BATCH_LIMITS["email_hunt"]),
                   "--strict-scope", "--usage-json", usage_path]
        res = _run_cmd(cmd, runner=runner, timeout=90)
        actual = _read_usage_file(usage_path)
        text = (res.get("stdout") or "") + "\n" + (res.get("stderr") or "")
        try:
            rc = int(res.get("rc") or 0)
        except (TypeError, ValueError):
            rc = -1
        is_timeout = bool(res.get("timeout")) or rc == 124
        status, _ = _step_check_state(con, int(run["id"]))

        def _settle_once(actual_map=None, unknown=False):
            nonlocal op_id
            if op_id:
                _settle_op(con, op_id, actual_by_kind=actual_map, unknown=unknown)
                op_id = None

        if status == "cancelled":
            _settle_once(actual_map=actual, unknown=(actual is None))
            return {"ok": True, "cancelled": True}
        if rc == 0:
            _settle_once(actual_map=actual, unknown=(actual is None))
            counters = _read_json_map(cursor.get("counters"))
            counters[step] = int(counters.get(step) or 0) + 1
            new_cursor = dict(cursor)
            new_cursor["counters"] = counters
            summary = {"step": step, "scope": len(sampled_ids), "rc": 0}
            if step == "deep_probe":
                done_ids = []
                for x in cursor.get("deep_probe_done_ids") or []:
                    try:
                        done_ids.append(int(x))
                    except (TypeError, ValueError):
                        pass
                done_ids = sorted(set(done_ids) | {int(x) for x in sampled_ids})
                new_cursor["deep_probe_done_ids"] = done_ids
                remain_scope = _scoped_domains_for_step(
                    con, int(run["id"]), "deep_probe",
                    dict(new_cursor, deep_probe_done_ids=done_ids))
                summary["remaining"] = len(remain_scope)
                if remain_scope:
                    return {"ok": True, "cursor": new_cursor, "next_step": "deep_probe",
                            "summary": summary}
            return {"ok": True, "cursor": new_cursor, "summary": summary}
        if _rate_limited(text):
            _settle_once(actual_map=actual, unknown=(actual is None))
            nxt = _now_dt(now) + timedelta(seconds=60)
            _block_waiting(con, run, ctl, "rate_limited", now,
                           cursor_extra={"next_retry_at": _iso(nxt)}, next_retry_at=nxt)
            return {"ok": True, "waiting": "rate_limited", "log": text[:600]}
        if step == "deep_probe":
            # 单步抓站超时/非限流错误：已有真实 usage 用真实值，否则保守按本步预留页数
            # 记为 spent；不产生 unknown 阻塞，记录告警并继续 email_hunt→backfill→finalize。
            settle_map = actual if actual is not None else {step_kind: cap}
            _settle_once(actual_map=settle_map, unknown=False)
            done_ids = []
            for x in cursor.get("deep_probe_done_ids") or []:
                try:
                    done_ids.append(int(x))
                except (TypeError, ValueError):
                    pass
            done_ids = sorted(set(done_ids) | {int(x) for x in sampled_ids})
            new_cursor = dict(cursor)
            new_cursor["deep_probe_done_ids"] = done_ids
            new_cursor["deep_probe_partial_timeout"] = True
            warn = "timeout" if is_timeout else ("rc=%s" % rc)
            _audit_step(activity_path, int(run["id"]), "boost_step_partial_timeout",
                        "deep_probe step=%s scope=%d warning=%s" % (
                            ",".join(str(x) for x in sampled_ids), len(sampled_ids), warn))
            return {"ok": True, "cursor": new_cursor, "next_step": "email_hunt",
                    "summary": {"step": "deep_probe", "scope": len(sampled_ids), "rc": rc,
                                "timeout": is_timeout,
                                "deep_probe_partial_timeout": True,
                                "deep_probe_warning": warn,
                                "usage_settled": "spent"}}
        _settle_once(actual_map=actual, unknown=(actual is None))
        _finalize_terminal(con, run, "failed", "%s_failed:rc=%s" % (step, res.get("rc")),
                           now=now, activity_path=activity_path, main_db_path=main_db_path)
        return {"ok": True, "failed": step, "log": text[:600]}
    finally:
        if usage_path:
            try:
                os.unlink(usage_path)
            except OSError:
                pass


def _do_backfill(con, run, ctl, cursor, now, llm_fn=None, db_path=None,
                 main_db_path=None, activity_path=None):
    date_str = _now_dt(now).date().isoformat()
    sampled_ids = _scoped_domains_for_step(con, int(run["id"]), "backfill", cursor)
    # 只选缺失背调字段的未拒候选；优先 status='new' + bucket='unknown'（含多语种独立官网），
    # 让 LLM 背调补齐行业归类，同时避免 rejected/parked_qdd 占用 model_companies 名额。
    preferred, other = [], []
    for cid in sampled_ids:
        row = con.execute(
            "SELECT id, COALESCE(status,''), COALESCE(bucket,''), "
            "COALESCE(f_what,''), COALESCE(f_hook,''), COALESCE(f_pain,'') "
            "FROM candidates WHERE id=?", (int(cid),)).fetchone()
        if not row:
            continue
        stt = str(row[1] or "").strip().lower()
        bkt = str(row[2] or "").strip().lower()
        if stt in ("rejected", "parked_qdd") or bkt == "hard_reject":
            continue
        if str(row[3] or "").strip() and str(row[4] or "").strip() and str(row[5] or "").strip():
            continue
        (preferred if (stt == "new" and bkt == "unknown") else other).append(int(cid))
    targets = (preferred + other)[:int(PER_BATCH_LIMITS["model_companies"])]
    if not targets:
        return {"ok": True, "skipped": True, "reason": "empty_scope",
                "cursor": cursor, "summary": {"step": "backfill", "skipped": "empty_scope"}}
    op_id, cap = _reserve_for_step(con, run, int(ctl["batch_id"]), date_str, "model", 4)
    if cap <= 0:
        _finalize_terminal(con, run, "partial", "budget_exhausted:model",
                           now=now, activity_path=activity_path, main_db_path=main_db_path)
        return {"ok": True, "budget_exhausted": True}
    calls = {"n": 0}

    def _on_call(payload):
        calls["n"] += 1

    from workbench import shadow_worker as swk  # noqa: PLC0415
    try:
        res = swk._shadow_backfill(
            con, int(ctl["batch_id"]), llm_fn=llm_fn, limit=int(PER_BATCH_LIMITS["model_companies"]),
            strict_scope=True, candidate_ids=targets, on_call=_on_call)
    except Exception as exc:  # noqa: BLE001
        _settle_op(con, op_id, actual_by_kind={"model": calls["n"]}, unknown=(calls["n"] == 0))
        _finalize_terminal(con, run, "failed", "backfill_failed:%s" % type(exc).__name__,
                           now=now, activity_path=activity_path, main_db_path=main_db_path)
        return {"ok": True, "failed": "backfill", "error": str(exc)[:200]}
    _settle_op(con, op_id, actual_by_kind={"model": calls["n"]})
    status, _ = _step_check_state(con, int(run["id"]))
    if status == "cancelled":
        return {"ok": True, "cancelled": True}
    return {"ok": True, "cursor": cursor,
            "summary": {"step": "backfill", "attempted": res.get("attempted"),
                        "updated": res.get("updated"), "skipped": res.get("skipped"),
                        "model_calls": calls["n"]}}


def run_step_job(con, payload, runner=None, llm_fn=None, now=None, db_path=None,
                 main_db_path=None, activity_path=None):
    """消费一个 boost_step 微批作业；返回 {'result': {...}, 'log_text': '...'} 供 run_job 收纳。"""
    payload = payload if isinstance(payload, dict) else {}
    logs = []
    try:
        run_id = int(payload.get("run_id") or 0)
        batch_id = int(payload.get("batch_id") or 0)
        step = str(payload.get("step") or "").strip()
        cursor_version = int(payload.get("cursor_version") or payload.get("version") or 0)
    except (TypeError, ValueError):
        return {"result": {"ok": False, "error": "bad_boost_payload"}, "log_text": "bad payload"}
    if not run_id or not batch_id or step not in TRIAL_STEPS:
        return {"result": {"ok": False, "error": "bad_boost_payload"}, "log_text": "bad payload"}
    dt = _now_dt(now)
    now_iso = _iso(dt)
    r = _run_row(con, run_id)
    if not r:
        return {"result": {"ok": False, "error": "run_not_found"}, "log_text": "run not found"}
    if str(r.get("state") or "") in TERMINAL_STATES:
        return {"result": {"ok": True, "skipped": True, "reason": "run_terminal"},
                "log_text": "run terminal; skip"}
    ctl = _control_row(con, batch_id)
    if not ctl:
        return {"result": {"ok": False, "error": "control_missing"}, "log_text": "control missing"}
    if int(ctl.get("version") or 1) != cursor_version or str(ctl.get("step") or "") != step:
        return {"result": {"ok": True, "skipped": True, "reason": "stale_step"},
                "log_text": "stale step skip"}
    if str(r.get("state") or "") in ("stopping", "interrupted") or r.get("cancel_requested_at"):
        if r.get("cancel_requested_at") or str(r.get("state") or "") == "stopping":
            _finalize_cancelled(con, r, now=dt, activity_path=activity_path)
            return {"result": {"ok": True, "cancelled": True}, "log_text": "cancelled"}
        return {"result": {"ok": True, "skipped": True, "reason": "interrupted"},
                "log_text": "interrupted; manual resume required"}
    deadline = _parse_dt(r.get("deadline_at"))
    if deadline and dt >= deadline:
        _finalize_terminal(con, r, "partial", "deadline_exceeded", now=dt,
                           activity_path=activity_path, main_db_path=main_db_path)
        return {"result": {"ok": True, "reason": "deadline_exceeded"}, "log_text": "deadline exceeded"}
    sp = Path(db_path) if db_path else None
    mp = Path(main_db_path) if main_db_path else None
    try:
        # 路径守卫（worker 侧同样生效）
        if sp is None:
            raise BoostError("缺少影子库路径", 400, "empty_db_path")
        if mp is None:
            raise BoostError("缺少主库路径", 400, "empty_main_db_path")
        validate_db_paths(sp, mp)
    except BoostError as exc:
        _finalize_terminal(con, r, "interrupted", exc.code, now=dt,
                           activity_path=activity_path, main_db_path=main_db_path)
        return {"result": {"ok": True, "interrupted": exc.code}, "log_text": exc.code}
    # shared unknown 用量：不自动继续
    try:
        unk = int(con.execute(
            "SELECT COUNT(*) FROM shadow_boost_usage WHERE run_id=? AND state='unknown'",
            (run_id,)).fetchone()[0] or 0)
        if unk > 0:
            _block_waiting(con, r, ctl, "shared_budget_unknown", dt)
            return {"result": {"ok": True, "waiting": "shared_budget_unknown"},
                    "log_text": "shared_budget_unknown"}
    except sqlite3.Error:
        pass
    # 主轨保护窗口（除 finalize 外暂停发起新副作用；时限继续流逝）
    if step != "finalize":
        win = main_protection_window(dt)
        if win:
            _block_waiting(con, r, ctl, "main_protection_window", dt,
                           next_retry_at=win["until"])
            return {"result": {"ok": True, "waiting": "main_protection_window",
                               "until": win["until"]},
                    "log_text": "main_protection_window %s" % win["label"]}
    # 进入 running（短事务提交后再执行外部）
    try:
        _begin_immediate(con)
        cur = _run_row(con, run_id)
        if str(cur.get("state") or "") in TERMINAL_STATES:
            con.rollback()
            return {"result": {"ok": True, "skipped": True, "reason": "run_terminal"},
                    "log_text": "run terminal"}
        if cur.get("cancel_requested_at") or str(cur.get("state") or "") == "stopping":
            con.rollback()
            _finalize_cancelled(con, cur, now=dt, activity_path=activity_path)
            return {"result": {"ok": True, "cancelled": True}, "log_text": "cancelled"}
        lease_until = _iso(dt + timedelta(seconds=HEARTBEAT_STALE_SECONDS))
        con.execute(
            "UPDATE shadow_boost_runs SET state='running', started_at=COALESCE(started_at,?), "
            "last_heartbeat_at=?, reason='' WHERE id=?", (now_iso, now_iso, run_id))
        con.execute(
            "UPDATE shadow_batch_control SET state='running', lease_owner='shadow_worker', "
            "lease_until=? WHERE batch_id=?", (lease_until, batch_id))
        try:
            con.execute(
                "UPDATE living_water_batches SET status='running', updated_at=? "
                "WHERE id=? AND status='approved'", (now_iso, batch_id))
        except sqlite3.Error:
            pass
        con.commit()
    except Exception:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        raise
    _audit_step(activity_path, run_id, "boost_step_started", "%s v%s" % (step, cursor_version))
    cursor = _read_json_map(ctl.get("cursor_json"))
    manifest_queries = _manifest_from_control(ctl)
    # 更新 control 进程内变量（可能被步骤更新）
    if step == "finalize":
        prog = progress_for_run(con, run_id)
        _finalize_terminal(con, r, "completed", "", now=dt, activity_path=activity_path,
                           main_db_path=main_db_path,
                           extra_summary={"progress": prog, "final_step": "finalize"})
        out = _run_row(con, run_id)
        return {"result": {"ok": True, "state": out.get("state"), "progress": prog},
                "log_text": "finalize completed"}
    try:
        if step == "harvest":
            out = _do_harvest(con, r, ctl, manifest_queries, cursor, dt, runner=runner,
                              db_path=sp, main_db_path=mp, activity_path=activity_path)
        elif step in ("enrich", "classify", "deep_probe", "email_hunt"):
            out = _do_scoped_step(con, r, ctl, step, cursor, dt, runner=runner, llm_fn=llm_fn,
                                  db_path=sp, main_db_path=mp, activity_path=activity_path)
        elif step == "backfill":
            out = _do_backfill(con, r, ctl, cursor, dt, llm_fn=llm_fn, db_path=sp,
                               main_db_path=mp, activity_path=activity_path)
        else:
            out = {"ok": False, "error": "unknown_step"}
    except Exception as exc:  # noqa: BLE001
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        _finalize_terminal(con, r, "interrupted", "step_exception:%s:%s" % (
            type(exc).__name__, str(exc)[:120]), now=dt, activity_path=activity_path,
            main_db_path=main_db_path)
        return {"result": {"ok": False, "error": "step_exception", "detail": str(exc)[:200]},
                "log_text": "step exception: %s" % type(exc).__name__}
    if not out.get("ok"):
        return {"result": out, "log_text": "step not ok"}
    if out.get("cancelled") or out.get("failed") or out.get("waiting") or out.get("interrupted") \
            or out.get("budget_exhausted"):
        if out.get("cancelled"):
            cur = _run_row(con, run_id)
            if cur and str(cur.get("state") or "") not in TERMINAL_STATES:
                _finalize_cancelled(con, cur, now=dt, activity_path=activity_path)
        return {"result": {"ok": True, **{k: v for k, v in out.items() if k != "cursor"}},
                "log_text": "step -> %s" % ({k: out[k] for k in ("failed", "waiting", "interrupted",
                                                                "budget_exhausted", "cancelled") if k in out})}
    # 完成后原子推进步骤 + 入队下一步；若此时被 stop，则取消且不覆盖终态
    status, cur_run = _step_check_state(con, run_id)
    if status == "cancelled":
        _finalize_cancelled(con, cur_run, now=dt, activity_path=activity_path)
        return {"result": {"ok": True, "cancelled": True}, "log_text": "cancelled during step"}
    if status == "terminal":
        return {"result": {"ok": True, "skipped": True, "reason": "run_terminal"},
                "log_text": "run terminal during step"}
    done = _complete_step(con, run_id, batch_id, step, cursor_version, dt,
                          cursor_updates=out.get("cursor"), result_summary=out.get("summary"),
                          activity_path=activity_path, next_step_override=out.get("next_step"))
    if done.get("cancelled"):
        return {"result": {"ok": True, "cancelled": True}, "log_text": "cancelled at complete"}
    if done.get("skipped"):
        return {"result": {"ok": True, "skipped": True, "reason": done.get("reason")},
                "log_text": "stale at complete"}
    _audit_step(activity_path, run_id, "boost_step_done",
                "%s -> %s" % (step, done.get("next_step") or "finalize"))
    return {"result": {"ok": True, "step": step, "next_step": done.get("next_step"),
                       "job_id": done.get("job_id")},
            "log_text": "step %s ok -> %s" % (step, done.get("next_step"))}


def reconcile_boost_runs(con, now=None, activity_path=None):
    """心跳/租约对账：过期结算、中断标记；不自动杀旧进程、不自动重跑已停止批次。"""
    dt = _now_dt(now)
    now_iso = _iso(dt)
    actions = []
    active = active_run(con)
    if not active:
        return actions
    r = _run_row(con, int(active["id"])) or active
    deadline = _parse_dt(r.get("deadline_at"))
    if deadline and dt >= deadline and str(r.get("state") or "") not in TERMINAL_STATES:
        state = "partial" if progress_for_run(con, int(r["id"])).get("hits") else "failed"
        _finalize_terminal(con, r, state, "deadline_expired", now=dt,
                           activity_path=activity_path)
        actions.append({"run_id": int(r["id"]), "action": "expired", "state": state})
        return actions
    state = str(r.get("state") or "")
    if state == "stopping":
        # 无在途任务则立即收口 cancelled
        running = 0
        for jr in con.execute(
                "SELECT payload_json FROM shadow_jobs WHERE job_type='boost_step' AND status='running'").fetchall():
            if int((_read_json_map(jr[0]) or {}).get("run_id") or 0) == int(r["id"]):
                running += 1
        if running == 0:
            _finalize_terminal(con, r, "cancelled", "cancelled_by_user", now=dt,
                               activity_path=activity_path)
            actions.append({"run_id": int(r["id"]), "action": "cancelled"})
        return actions
    hb = _parse_dt(r.get("last_heartbeat_at"))
    if state in ("running", "waiting", "interrupted") and hb and \
            (dt - hb).total_seconds() > HEARTBEAT_STALE_SECONDS:
        if state != "interrupted":
            _begin_immediate(con)
            try:
                cur = _run_row(con, int(r["id"]))
                if str(cur.get("state") or "") in ("running", "waiting"):
                    con.execute(
                        "UPDATE shadow_boost_runs SET state='interrupted', reason=?, "
                        "version=COALESCE(version,1)+1, last_heartbeat_at=? WHERE id=?",
                        ("heartbeat_stale", now_iso, int(r["id"])))
                    for b2 in (_read_json_map(cur.get("config_json")).get("batch_ids") or []):
                        ctl = _control_row(con, b2)
                        if ctl:
                            con.execute(
                                "UPDATE shadow_batch_control SET state='interrupted', "
                                "version=COALESCE(version,1)+1, lease_owner='', lease_until=NULL "
                                "WHERE batch_id=?", (int(ctl["batch_id"]),))
                        # 不悬挂 approved/running 长期占用沙盒；不剪枝；resume 时恢复 approved
                        con.execute(
                            "UPDATE living_water_batches SET status='failed', updated_at=? "
                            "WHERE id=? AND status IN ('approved','running')", (now_iso, int(b2)))
                    _mark_jobs_for_run(con, int(r["id"]), ("running",), "failed", "heartbeat_stale")
                    con.commit()
                    actions.append({"run_id": int(r["id"]), "action": "interrupted",
                                    "reason": "heartbeat_stale"})
                else:
                    con.rollback()
            except Exception:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
        return actions
    # 心跳（每 ≥15 秒刷新）
    if state in ("running", "waiting", "stopping", "queued"):
        hb = _parse_dt(r.get("last_heartbeat_at"))
        if hb is None or (dt - hb).total_seconds() >= 15:
            try:
                con.execute("UPDATE shadow_boost_runs SET last_heartbeat_at=? WHERE id=?",
                            (now_iso, int(r["id"])))
                con.commit()
                actions.append({"run_id": int(r["id"]), "action": "heartbeat"})
            except sqlite3.Error:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
    return actions


def tick_boost(db_path=None, main_db_path=None, activity_path=None, now=None):
    """Worker 空闲 tick：对账 + 处理 waiting 会话（保护窗口/限流到期）再排队。"""
    sp = Path(db_path) if db_path else sdb.SHADOW_DB
    mp = Path(main_db_path) if main_db_path else sdb.MAIN_DB
    if not sp.is_file():
        return {"ok": True, "skipped": "no_shadow_db"}
    dt = _now_dt(now)
    con = sqlite3.connect(str(sp), timeout=10)
    con.row_factory = sqlite3.Row
    try:
        actions = reconcile_boost_runs(con, now=dt, activity_path=activity_path)
        r = active_run(con)
        if not r or str(r.get("state") or "") != "waiting":
            return {"ok": True, "actions": actions}
        cfg = _read_json_map(r.get("config_json"))
        batch_ids = [int(x) for x in (cfg.get("batch_ids") or [])]
        bid = batch_ids[0] if batch_ids else 0
        ctl = _control_row(con, bid) if bid else None
        if not ctl:
            return {"ok": True, "actions": actions}
        reason = str(r.get("reason") or "")
        cursor = _read_json_map(ctl.get("cursor_json"))
        retry_at = _parse_dt(cursor.get("next_retry_at"))
        if reason == "main_protection_window":
            if main_protection_window(dt):
                return {"ok": True, "actions": actions}
        elif reason in ("rate_limited",):
            if retry_at and dt < retry_at:
                return {"ok": True, "actions": actions}
        else:
            return {"ok": True, "actions": actions}
        deadline = _parse_dt(r.get("deadline_at"))
        if deadline and dt >= deadline:
            _finalize_terminal(con, r, "partial", "deadline_expired", now=dt,
                               activity_path=activity_path)
            return {"ok": True, "actions": actions + [{"action": "expired"}]}
        step = str(ctl.get("step") or "")
        new_ver = int(ctl.get("version") or 1) + 1
        _begin_immediate(con)
        try:
            cur_ctl = _control_row(con, bid)
            if not cur_ctl or int(cur_ctl.get("version") or 1) != int(ctl.get("version") or 1):
                con.rollback()
                return {"ok": True, "actions": actions}
            con.execute("UPDATE shadow_boost_runs SET state='queued', reason='', "
                        "version=COALESCE(version,1)+1, last_heartbeat_at=? WHERE id=?",
                        (_iso(dt), int(r["id"])))
            con.execute("UPDATE shadow_batch_control SET state='queued', version=?, "
                        "lease_owner='', lease_until=NULL WHERE batch_id=?", (new_ver, bid))
            from workbench import shadow_worker as swk  # noqa: PLC0415
            job = swk.enqueue_job_tx(con, "boost_step", {
                "run_id": int(r["id"]), "batch_id": int(bid), "step": step,
                "cursor_version": new_ver, "boost_run_id": int(r["id"]),
                "job_source": "shadow_boost", "retry_after_wait": reason,
            }, job_key="boost:%s:%s:%s:%s" % (int(r["id"]), int(bid), step, new_ver))
            con.execute("UPDATE shadow_batch_control SET last_job_id=? WHERE batch_id=?",
                        (int(job["id"]), bid))
            con.commit()
            actions.append({"run_id": int(r["id"]), "action": "waiting_requeued",
                            "step": step, "job_id": int(job["id"])})
        except Exception:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            raise
        return {"ok": True, "actions": actions}
    finally:
        con.close()
