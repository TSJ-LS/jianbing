"""H1 只读任务中心数据层（无 FastAPI / 无文件副作用）。

导出：
  UnknownTaskError
  list_tasks(*, hermes_root, project_root, now) -> dict
  list_runs(task_id, *, hermes_root, project_root, now, limit=20, offset=0) -> dict

约束：
  * 模块导入时不读任何文件、不启线程、不注册路由；
  * 只读解析 hermes_root/cron/jobs.json、executions.db、ticker_last_success
    以及 project_root 下的固定业务证据；
  * SQLite 一律 URI mode=ro + PRAGMA query_only=ON + 短超时，不建库、不迁移、不写入；
  * jobs.json 半写时只用进程内（按 resolved hermes_root 隔离）的快照，不落盘缓存；
  * 所有对外文案均为本地固定模板 / 白名单，不透传 prompt、命令、密钥、邮箱或原始错误。
"""
from __future__ import annotations

import csv
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class UnknownTaskError(Exception):
    """任务 ID 不在尖兵 6 项白名单内。不携带其他任务元数据。"""


__all__ = ["UnknownTaskError", "list_tasks", "list_runs"]


TASK_IDS: Tuple[str, ...] = (
    "b23aa7028c58",  # 外贸日更线索
    "ac4229ead977",  # 尖兵开发信草稿
    "97c0d3eaa287",  # 尖兵下午加工蓄水班
    "c24f01d2e7fe",  # 尖兵三日复盘报告
    "9adcdfca5a4c",  # 外贸每周缺货巡检
    "4803197790f2",  # Reoon额度采样
)

TASK_DEFAULT_NAMES: Dict[str, str] = {
    "b23aa7028c58": "外贸日更线索",
    "ac4229ead977": "尖兵开发信草稿",
    "97c0d3eaa287": "尖兵下午加工蓄水班",
    "c24f01d2e7fe": "尖兵三日复盘报告",
    "9adcdfca5a4c": "外贸每周缺货巡检",
    "4803197790f2": "Reoon额度采样",
}

SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
HEARTBEAT_STALE_SECONDS = 300.0
SQLITE_TIMEOUT = 1.0
_MAX_TEXT = 80

# 进程内快照：仅用于 jobs.json 半写/不可读时回退，按 resolved hermes_root 隔离。
_MEMORY_SNAPSHOTS: Dict[str, Dict[str, Any]] = {}

_REQUIRED_EXEC_COLUMNS = {
    "id", "job_id", "source", "status", "scheduled_instant",
    "started_at", "finished_at", "delivery_outcome", "error",
}

_TRIM_JOB_FIELDS = (
    "id", "name", "enabled", "state", "schedule", "timezone",
    "next_run_at", "last_status", "last_run_at",
)

_SAFE_SOURCES = {"builtin", "manual", "cli", "cron", "web", "api", "unknown"}
_SAFE_DELIVERY = {"delivered", "suppressed", "failed", "pending", "not_requested", "unknown"}
_SAFE_STATUSES = {
    "queued", "pending", "claimed", "running", "completed", "failed",
    "error", "timeout", "interrupted", "cancelled", "skipped", "unknown",
}
_SKIP_PHRASE_RE = re.compile(r"(未满\s*\d+\s*天|本次跳过|距上次报告|SKIPPED\b)", re.I)
_email_re = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_key_re = re.compile(r"(?i)\b(?:sk|key|token|secret|password)[-_][A-Za-z0-9_\-]{6,}\b")
_control_re = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _as_now(now: Any) -> datetime:
    if not isinstance(now, datetime):
        raise ValueError("now must be a timezone-aware datetime")
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc).astimezone(SHANGHAI)
    return now.astimezone(SHANGHAI)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(SHANGHAI).replace(microsecond=0).isoformat()


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        if not s:
            return None
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
        except Exception:
            try:
                # 容忍 Unix 时间戳形式的旧字段
                dt = datetime.fromtimestamp(float(s), tz=timezone.utc)
            except Exception:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(SHANGHAI)


def _safe_text(value: Any, limit: int = _MAX_TEXT) -> Optional[str]:
    if value is None:
        return None
    text = _control_re.sub(" ", str(value))
    text = _email_re.sub("[redacted]", text)
    text = _key_re.sub("[redacted]", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    return text[:limit]


def _resolved(path: Any) -> Path:
    return Path(path).expanduser().resolve()


def _dedupe(items: List[str]) -> List[str]:
    out: List[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return out


def _read_timezone(hermes_root: Path) -> str:
    cfg = hermes_root / "config.yaml"
    try:
        if cfg.is_file():
            for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = re.match(r"^\s*timezone\s*:\s*['\"]?([^'\"#\s]+)['\"]?\s*(?:#.*)?$", line)
                if m:
                    return _safe_text(m.group(1), 64) or "Asia/Shanghai"
    except Exception:
        pass
    return "Asia/Shanghai"


def _trim_job(job: Dict[str, Any]) -> Dict[str, Any]:
    return {k: job.get(k) for k in _TRIM_JOB_FIELDS}


def _read_registry(hermes_root: Path, now: datetime) -> Dict[str, Any]:
    resolved = str(hermes_root)
    path = hermes_root / "cron" / "jobs.json"
    warnings: List[str] = []
    jobs: Optional[List[Dict[str, Any]]] = None
    updated_raw: Any = None
    from_snapshot = False
    snapshot = _MEMORY_SNAPSHOTS.get(resolved)

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("jobs"), list):
            raise ValueError("invalid registry shape")
        parsed_jobs = [j for j in raw["jobs"] if isinstance(j, dict)]
        if raw["jobs"] and not parsed_jobs:
            raise ValueError("invalid jobs entries")
        jobs = parsed_jobs
        updated_raw = raw.get("updated_at")
        _MEMORY_SNAPSHOTS[resolved] = {
            "jobs": [_trim_job(j) for j in parsed_jobs],
            "updated_at": updated_raw,
        }
    except Exception:
        if snapshot is not None:
            jobs = [dict(j) for j in snapshot.get("jobs") or []]
            updated_raw = snapshot.get("updated_at")
            from_snapshot = True
            warnings.extend(["registry_unavailable", "registry_snapshot_used"])
        else:
            jobs = None
            warnings.append("registry_unavailable")

    # 按 ID 去重；重复来源只告警，且只保留一个属主/一条任务项。
    source_conflict = False
    unique_jobs: List[Dict[str, Any]] = []
    if jobs is not None:
        seen = set()
        for j in jobs:
            jid = _safe_text(j.get("id"), 64)
            if not jid:
                continue
            if jid in seen:
                source_conflict = True
                continue
            seen.add(jid)
            unique_jobs.append(j)
    if source_conflict:
        warnings.append("source_conflict")

    # 心跳独立读取：绝不拿 jobs.json mtime 推断在线状态。
    hb_ts: Optional[float] = None
    hb_path = hermes_root / "cron" / "ticker_last_success"
    try:
        if hb_path.is_file():
            raw_hb = hb_path.read_text(encoding="utf-8", errors="ignore").strip()
            if raw_hb:
                try:
                    hb_ts = float(raw_hb.split()[0])
                except Exception:
                    dt_hb = _parse_dt(raw_hb.split()[0])
                    if dt_hb is not None:
                        hb_ts = dt_hb.timestamp()
    except Exception:
        hb_ts = None

    freshness = "fresh"
    if jobs is None:
        freshness = "unknown"
    elif from_snapshot:
        freshness = "stale"

    if hb_ts is None:
        warnings.append("heartbeat_unavailable")
        if freshness == "fresh":
            freshness = "unknown"
    else:
        age = now.timestamp() - hb_ts
        if age > HEARTBEAT_STALE_SECONDS:
            warnings.append("heartbeat_stale")
            freshness = "stale"

    return {
        "jobs": unique_jobs if jobs is not None else [],
        "has_registry": jobs is not None,
        "updated_at": _iso(_parse_dt(updated_raw)),
        "freshness": freshness,
        "warnings": _dedupe(warnings),
        "timezone": _read_timezone(hermes_root),
    }


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    # 强制 URI mode=ro + query_only + 短超时；调用前必须先确认文件存在，避免建库。
    uri = db_path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    con.execute("PRAGMA busy_timeout=500")
    return con


def _read_executions(hermes_root: Path) -> Tuple[Optional[List[Dict[str, Any]]], bool]:
    db_path = hermes_root / "cron" / "executions.db"
    if not db_path.is_file():
        return None, False
    con: Optional[sqlite3.Connection] = None
    try:
        con = _connect_ro(db_path)
        cols = {r[1] for r in con.execute("PRAGMA table_info(executions)")}
        if not _REQUIRED_EXEC_COLUMNS.issubset(cols):
            return None, False
        rows = con.execute(
            "SELECT id, job_id, source, status, scheduled_instant, started_at, "
            "finished_at, delivery_outcome, error FROM executions"
        ).fetchall()
        return [dict(r) for r in rows], True
    except Exception:
        return None, False
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def _read_stock_run(project_root: Path, run_on: str) -> Optional[Dict[str, Any]]:
    db_path = project_root / "02-线索" / "leads.db"
    if not db_path.is_file():
        return None
    con: Optional[sqlite3.Connection] = None
    try:
        con = _connect_ro(db_path)
        cols = {r[1] for r in con.execute("PRAGMA table_info(stock_runs)")}
        if not {"run_on", "stores_ok", "stores_err"}.issubset(cols):
            return None
        row = con.execute(
            "SELECT run_on, stores_ok, stores_err FROM stock_runs "
            "WHERE run_on=? ORDER BY id DESC LIMIT 1", (run_on,)
        ).fetchone()
        return dict(row) if row is not None else None
    except Exception:
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def _read_balance_row(project_root: Path, minute: str) -> Optional[List[str]]:
    path = project_root / "02-线索" / "balance_log.csv"
    if not path.is_file():
        return None
    found: Optional[List[str]] = None
    try:
        with path.open("r", encoding="utf-8-sig", errors="ignore", newline="") as fh:
            reader = csv.reader(fh)
            for row in reader:
                if not row:
                    continue
                ts = (row[0] or "").strip()
                if ts == minute or ts.startswith(minute + ":"):
                    found = [str(x).strip() for x in row[1:]]
    except Exception:
        return None
    return found


def _read_output_skip(hermes_root: Path, task_id: str, local_date: str) -> bool:
    out_dir = hermes_root / "cron" / "output" / task_id
    if not out_dir.is_dir():
        return False
    try:
        candidates = []
        for p in out_dir.iterdir():
            if p.is_file() and p.name.startswith(local_date) and p.suffix.lower() == ".md":
                candidates.append(p)
        candidates.sort(key=lambda p: p.name, reverse=True)
        for p in candidates:
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if _SKIP_PHRASE_RE.search(txt):
                return True
    except Exception:
        return False
    return False


def _report_date_files(project_root: Path, date_str: str) -> List[Path]:
    report_dir = project_root / "04-报告"
    if not report_dir.is_dir():
        return []
    out: List[Path] = []
    try:
        for p in report_dir.iterdir():
            if not p.is_file() or p.suffix.lower() != ".md":
                continue
            if date_str in p.name:
                out.append(p)
    except Exception:
        return []
    return out


def _nonempty_report(project_root: Path, date_str: str) -> bool:
    for p in _report_date_files(project_root, date_str):
        try:
            if p.stat().st_size > 0:
                return True
        except Exception:
            continue
    return False


def _report_evidence(task_id: str, execution: Dict[str, Any], hermes_root: Path,
                     project_root: Path) -> Tuple[str, str, Optional[str]]:
    details, _ = _execution_times(execution)
    local_date = details["local_date"]
    if details["error_code"]:
        return "failed", "执行失败", details["error_code"]
    if details["status"] not in ("completed",):
        if details["status"] in ("running", "queued", "pending", "claimed"):
            return "unknown", "正在执行", None
        return "unknown", "待核实", None
    # 先匹配本次明确的跳过信息（只读白名单状态，不输出原文）。
    if _read_output_skip(hermes_root, task_id, local_date):
        return "skipped", "按规则跳过（本次未生成报告）", None
    same_day = _nonempty_report(project_root, local_date)
    if same_day:
        return "completed", "复盘报告已生成", None
    marker = project_root / "04-报告" / ".last_report"
    marker_date: Optional[str] = None
    if marker.is_file():
        try:
            raw_m = marker.read_text(encoding="utf-8", errors="ignore").strip()
            if raw_m:
                ts = float(raw_m.split()[0])
                marker_date = datetime.fromtimestamp(ts, SHANGHAI).date().isoformat()
        except Exception:
            marker_date = None
    if marker_date:
        if _nonempty_report(project_root, marker_date):
            # 标记对应的报告存在，但本次没有生成同日报告 → 按规则跳过
            return "skipped", "按规则跳过（未满 3 天，本次未生成报告）", None
        return "unknown", "待核实：报告标记存在但对应报告缺失", "report_marker_orphan"
    return "unknown", "待核实：缺少报告证据", "evidence_missing"


def _stock_evidence(execution: Dict[str, Any], project_root: Path) -> Tuple[str, str, Optional[str]]:
    details, _ = _execution_times(execution)
    if details["error_code"]:
        return "failed", "执行失败", details["error_code"]
    if details["status"] != "completed":
        if details["status"] in ("running", "queued", "pending", "claimed"):
            return "unknown", "正在执行", None
        return "unknown", "待核实", None
    row = _read_stock_run(project_root, details["local_date"])
    if not row:
        return "unknown", "待核实：无对应巡检记录", "evidence_missing"
    try:
        ok = int(row.get("stores_ok") or 0)
        err = int(row.get("stores_err") or 0)
    except Exception:
        return "unknown", "待核实：巡检记录格式异常", "evidence_missing"
    if ok > 0 and err > 0:
        return "partial", "巡检部分完成：成功 %d 站 / 失败 %d 站" % (ok, err), None
    if err > 0 and ok == 0:
        return "failed", "巡检失败：成功 0 站 / 失败 %d 站" % err, None
    if ok > 0:
        return "completed", "巡检完成：成功 %d 站 / 失败 0 站" % ok, None
    return "unknown", "待核实：巡检计数为空", "evidence_missing"


def _balance_evidence(execution: Dict[str, Any], project_root: Path) -> Tuple[str, str, Optional[str]]:
    details, _ = _execution_times(execution)
    if details["error_code"]:
        return "failed", "执行失败", details["error_code"]
    if details["status"] != "completed":
        if details["status"] in ("running", "queued", "pending", "claimed"):
            return "unknown", "正在执行", None
        return "unknown", "待核实", None
    minute = details["local_minute"]
    row = _read_balance_row(project_root, minute) if minute else None
    if not row and details["scheduled_local_minute"]:
        row = _read_balance_row(project_root, details["scheduled_local_minute"])
    if row is None:
        return "unknown", "待核实：该时段无采样记录", "evidence_missing"
    vals = [x.strip() for x in row]
    if not vals or all(v == "" for v in vals):
        return "unknown", "待核实：采样记录为空", "evidence_missing"
    if any(v.upper() == "NA" for v in vals):
        return "partial", "采样部分不可用（存在 NA）", None
    return "completed", "采样完成", None


def _sanitize_status(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text == "ok":
        return "completed"
    if text in ("failure", "failed"):
        return "failed"
    return text if text in _SAFE_STATUSES else "unknown"


def _sanitize_source(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in _SAFE_SOURCES else "unknown"


def _sanitize_delivery(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    text = str(value).strip().lower()
    return text if text in _SAFE_DELIVERY else "unknown"


def _map_error_code(error: Any, status: str) -> Optional[str]:
    if status in ("failed", "error", "interrupted", "timeout"):
        text = str(error or "").lower()
        if "interrupted" in text:
            return "interrupted"
        if "timeout" in text or "timed out" in text:
            return "timeout"
        if "429" in text or "too many requests" in text or "rate limit" in text:
            return "rate_limited"
        if "402" in text or "insufficient" in text:
            return "insufficient_balance"
        if "401" in text or "403" in text or "unauthorized" in text or "forbidden" in text:
            return "auth_error"
        if "400" in text or "bad request" in text:
            return "bad_request"
        return "execution_error"
    if error:
        text = str(error).lower()
        if "timeout" in text or "timed out" in text:
            return "timeout"
        if "429" in text or "rate limit" in text:
            return "rate_limited"
        return "execution_error"
    return None


def _execution_times(row: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[float]]:
    scheduled = _parse_dt(row.get("scheduled_instant"))
    started = _parse_dt(row.get("started_at"))
    finished = _parse_dt(row.get("finished_at"))
    status = _sanitize_status(row.get("status"))
    error_code = _map_error_code(row.get("error"), status)
    duration: Optional[float] = None
    if started is not None and finished is not None:
        delta = (finished - started).total_seconds()
        if delta >= 0:
            duration = round(delta, 3)
    local_date = (started or scheduled or finished)
    local_date_str = local_date.date().isoformat() if local_date else ""
    local_minute = started.strftime("%Y-%m-%d %H:%M") if started else ""
    scheduled_minute = scheduled.strftime("%Y-%m-%d %H:%M") if scheduled else ""
    return {
        "scheduled": scheduled,
        "started": started,
        "finished": finished,
        "status": status,
        "error_code": error_code,
        "duration": duration,
        "local_date": local_date_str,
        "local_minute": local_minute,
        "scheduled_local_minute": scheduled_minute,
    }, duration


def _business_for(task_id: str, execution: Dict[str, Any], hermes_root: Path,
                  project_root: Path) -> Tuple[str, str, Optional[str]]:
    if task_id == "c24f01d2e7fe":
        return _report_evidence(task_id, execution, hermes_root, project_root)
    if task_id == "9adcdfca5a4c":
        return _stock_evidence(execution, project_root)
    if task_id == "4803197790f2":
        return _balance_evidence(execution, project_root)
    details, _ = _execution_times(execution)
    if details["error_code"]:
        return "failed", "执行失败", details["error_code"]
    if details["status"] in ("running", "queued", "pending", "claimed"):
        return "unknown", "正在执行", None
    if details["status"] == "completed":
        return "completed", "执行完成", None
    if details["status"] == "skipped":
        return "skipped", "按规则跳过", None
    if details["status"] in ("failed", "error", "timeout", "interrupted"):
        return "failed", "执行失败", details["error_code"] or "execution_error"
    return "unknown", "待核实", None


def _build_run(task_id: str, row: Dict[str, Any], hermes_root: Path,
               project_root: Path, overlap: bool = False) -> Dict[str, Any]:
    details, duration = _execution_times(row)
    status = details["status"]
    business_status, summary, error_code = _business_for(
        task_id, row, hermes_root, project_root)
    if overlap:
        summary = (summary + "；与关联任务执行区间重叠，仅提示")[:160]
    return {
        "run_id": _safe_text(row.get("id"), 128),
        "source": _sanitize_source(row.get("source")),
        "scheduled_at": _iso(details["scheduled"]),
        "started_at": _iso(details["started"]),
        "finished_at": _iso(details["finished"]),
        "duration_seconds": duration,
        "status": status,
        "business_status": business_status,
        "delivery_outcome": _sanitize_delivery(row.get("delivery_outcome")),
        "summary": summary,
        "error_code": error_code,
    }


def _run_sort_key(row: Dict[str, Any]) -> Tuple[float, str]:
    dt = (_parse_dt(row.get("scheduled_instant"))
          or _parse_dt(row.get("started_at"))
          or _parse_dt(row.get("finished_at")))
    return (dt.timestamp() if dt else float("-inf"), str(row.get("id") or ""))


def _runs_for_task(task_id: str, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    filtered = [r for r in rows if str(r.get("job_id") or "") == task_id]
    filtered.sort(key=_run_sort_key, reverse=True)
    return filtered


def _compute_overlap_ids(rows: List[Dict[str, Any]]) -> set:
    pairs = [r for r in rows if str(r.get("job_id") or "") in ("b23aa7028c58", "ac4229ead977")]
    out = set()
    for i, a in enumerate(pairs):
        if str(a.get("job_id") or "") != "b23aa7028c58":
            continue
        ad, _ = _execution_times(a)
        if not (ad["started"] and ad["finished"]):
            continue
        for b in pairs[i + 1:]:
            if str(b.get("job_id") or "") != "ac4229ead977":
                continue
            bd, _ = _execution_times(b)
            if not (bd["started"] and bd["finished"]):
                continue
            if ad["started"].date() != bd["started"].date():
                continue
            overlap_start = max(ad["started"], bd["started"])
            overlap_end = min(ad["finished"], bd["finished"])
            if overlap_end > overlap_start:
                out.add(_safe_text(a.get("id"), 128))
                out.add(_safe_text(b.get("id"), 128))
    return out


def _synthetic_registry_run(job: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    last_run = _parse_dt(job.get("last_run_at"))
    last_status = job.get("last_status")
    if last_run is None and not last_status:
        return None
    status = _sanitize_status(last_status)
    if status == "completed":
        summary = "注册表最近状态：成功（缺少执行历史）"
    elif status == "failed":
        summary = "注册表最近状态：失败（缺少执行历史）"
    else:
        summary = "注册表最近状态：待核实（缺少执行历史）"
    return {
        "run_id": None,
        "source": "registry",
        "scheduled_at": None,
        "started_at": None,
        "finished_at": _iso(last_run),
        "duration_seconds": None,
        "status": status,
        "business_status": "unknown",
        "delivery_outcome": None,
        "summary": summary,
        "error_code": None,
    }


def _schedule(value: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {"kind": "unknown", "expr": None, "minutes": None, "display": None}
    if not isinstance(value, dict):
        return base
    kind = str(value.get("kind") or "").strip().lower()
    if kind not in ("cron", "interval"):
        kind = "unknown"
    expr = None
    minutes = None
    display = _safe_text(value.get("display"), _MAX_TEXT)
    if kind == "cron":
        expr = _safe_text(value.get("expr"), 64)
        if display is None:
            display = expr
    elif kind == "interval":
        try:
            minutes = int(value.get("minutes"))
            if minutes < 0:
                minutes = None
        except Exception:
            minutes = None
        if display is None and minutes is not None:
            display = "every %dm" % minutes
    base.update({"kind": kind, "expr": expr, "minutes": minutes, "display": display})
    return base


def list_tasks(*, hermes_root, project_root, now) -> Dict[str, Any]:
    now_dt = _as_now(now)
    h_root = _resolved(hermes_root)
    p_root = _resolved(project_root)
    reg = _read_registry(h_root, now_dt)
    rows, hist_ok = _read_executions(h_root)
    warnings = list(reg["warnings"])
    if not hist_ok:
        warnings.append("history_unavailable")
    overlap_ids = _compute_overlap_ids(rows or []) if hist_ok else set()
    items: List[Dict[str, Any]] = []
    by_id: Dict[str, Dict[str, Any]] = {}
    for j in reg["jobs"]:
        jid = _safe_text(j.get("id"), 64)
        if jid in TASK_IDS and jid not in by_id:
            by_id[jid] = j
    for task_id in TASK_IDS:
        job = by_id.get(task_id)
        if job is None:
            continue
        task_runs = _runs_for_task(task_id, rows or []) if hist_ok else []
        if hist_ok:
            last_run = (_build_run(task_id, task_runs[0], h_root, p_root,
                                   overlap=_safe_text(task_runs[0].get("id"), 128) in overlap_ids)
                        if task_runs else None)
            if last_run and _safe_text(task_runs[0].get("id"), 128) in overlap_ids:
                warnings.append("run_overlap")
        else:
            last_run = _synthetic_registry_run(job)
        name = _safe_text(job.get("name"), _MAX_TEXT) or TASK_DEFAULT_NAMES.get(task_id)
        enabled = bool(job.get("enabled"))
        state_raw = str(job.get("state") or "").strip().lower()
        state = state_raw if state_raw in ("scheduled", "paused", "running", "disabled", "unknown") else "unknown"
        if not enabled and state == "scheduled":
            state = "paused"
        item = {
            "task_id": task_id,
            "name": name,
            "owner": "hermes",
            "enabled": enabled,
            "state": state,
            "schedule": _schedule(job.get("schedule")),
            "timezone": _safe_text(job.get("timezone"), 64) or reg["timezone"],
            "next_run_at": _iso(_parse_dt(job.get("next_run_at"))),
            "last_run": last_run,
            "access": "readonly",
            "source": "hermes_cron",
        }
        items.append(item)
    return {
        "items": items,
        "observed_at": _iso(now_dt),
        "source_updated_at": reg["updated_at"],
        "freshness": reg["freshness"],
        "warnings": _dedupe(warnings),
    }


def list_runs(task_id, *, hermes_root, project_root, now, limit=20, offset=0) -> Dict[str, Any]:
    if task_id not in TASK_IDS:
        raise UnknownTaskError("unknown task_id")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 50:
        raise ValueError("limit must be an integer in 1..50")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    now_dt = _as_now(now)
    h_root = _resolved(hermes_root)
    p_root = _resolved(project_root)
    reg = _read_registry(h_root, now_dt)
    rows, hist_ok = _read_executions(h_root)
    warnings = list(reg["warnings"])
    if not hist_ok:
        warnings.append("history_unavailable")
        return {
            "task_id": task_id,
            "items": [],
            "has_more": False,
            "observed_at": _iso(now_dt),
            "source_updated_at": reg["updated_at"],
            "freshness": "unknown",
            "warnings": _dedupe(warnings),
        }
    all_rows = rows or []
    task_rows = _runs_for_task(task_id, all_rows)
    overlap_ids = _compute_overlap_ids(all_rows)
    page_rows = task_rows[offset:offset + limit]
    items = []
    for r in page_rows:
        rid = _safe_text(r.get("id"), 128)
        items.append(_build_run(task_id, r, h_root, p_root, overlap=rid in overlap_ids))
    if any(_safe_text(r.get("id"), 128) in overlap_ids for r in page_rows):
        warnings.append("run_overlap")
    has_more = (offset + limit) < len(task_rows)
    return {
        "task_id": task_id,
        "items": items,
        "has_more": has_more,
        "observed_at": _iso(now_dt),
        "source_updated_at": reg["updated_at"],
        "freshness": reg["freshness"],
        "warnings": _dedupe(warnings),
    }
