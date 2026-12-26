"""H1 只读任务中心数据层回归测试（标准库 unittest）。

覆盖：H1-01 范围 / H1-02 时间 / H1-03 业务状态 / H1-04 降级 / H1-05 零副作用。
全部使用临时目录、合成数据与固定时钟；不访问真实 Hermes 数据或外部网络。
运行：python -B -m unittest workbench.test_task_center -v
"""
import hashlib
import importlib
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from workbench import task_center as tc

SH = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 25, 21, 43, 29, tzinfo=SH)
PROJECT = Path(__file__).resolve().parent.parent
FAKE_SECRETS = [
    "sk-FAKE-SECRET-9988",
    "secret@example.com",
    "RAW_ERROR_SECRET_TEXT",
    "PROMPT_SECRET_TEXT",
    "COMMAND_SECRET_TEXT",
    "OTHERPROJECTNAME",
]


def _job(job_id, name, schedule, *, enabled=True, state="scheduled",
         next_run="2026-12-26T07:00:00+08:00", last_status="ok",
         last_run="2026-12-25T07:28:36+08:00", **extra):
    d = {
        "id": job_id,
        "name": name,
        "enabled": enabled,
        "state": state,
        "schedule": schedule,
        "next_run_at": next_run,
        "last_status": last_status,
        "last_run_at": last_run,
        "prompt": "PROMPT_SECRET_TEXT",
        "last_error": "RAW_ERROR_SECRET_TEXT",
        "command": "COMMAND_SECRET_TEXT",
    }
    d.update(extra)
    return d


def _base_jobs():
    return [
        _job("b23aa7028c58", "外贸日更线索", {"kind": "cron", "expr": "0 7 * * *", "display": "0 7 * * *"},
             next_run="2026-12-26T07:00:00+08:00"),
        _job("ac4229ead977", "尖兵开发信草稿", {"kind": "cron", "expr": "15 8 * * 1-5", "display": "15 8 * * 1-5"},
             next_run="2026-12-28T08:15:00+08:00"),
        _job("97c0d3eaa287", "尖兵下午加工蓄水班", {"kind": "cron", "expr": "0 13 * * *", "display": "every day at 1:00pm"},
             next_run="2026-12-26T13:00:00+08:00"),
        _job("c24f01d2e7fe", "尖兵三日复盘报告", {"kind": "cron", "expr": "0 20 * * *", "display": "every day at 8:00pm"},
             next_run="2026-12-26T20:00:00+08:00"),
        _job("9adcdfca5a4c", "外贸每周缺货巡检", {"kind": "cron", "expr": "0 9 * * 1", "display": "every monday 9am"},
             next_run="2026-12-28T09:00:00+08:00"),
        _job("4803197790f2", "Reoon额度采样", {"kind": "interval", "minutes": 60, "display": "every 60m"},
             next_run="2026-12-25T22:43:45+08:00", last_run="2026-12-25T20:42:50+08:00"),
    ]


def _other_jobs():
    out = []
    for i in range(10):
        out.append({
            "id": "otherjob%02d" % i,
            "name": "OTHERPROJECTNAME %d %s %s" % (i, "sk-FAKE-SECRET-9988", "secret@example.com"),
            "enabled": True,
            "state": "scheduled",
            "schedule": {"kind": "cron", "expr": "0 1 * * *", "display": "0 1 * * *"},
            "next_run_at": "2026-12-26T01:00:00+08:00",
            "last_status": "error",
            "last_run_at": "2026-12-25T01:00:05+08:00",
            "prompt": "PROMPT_SECRET_TEXT sk-FAKE-SECRET-9988",
            "last_error": "RAW_ERROR_SECRET_TEXT secret@example.com",
            "command": "COMMAND_SECRET_TEXT",
        })
    return out


class BaseCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="h1tc_")
        self.tmp = Path(self._td.name)
        self.hermes = self.tmp / "hermes"
        self.project = self.tmp / "project"
        (self.hermes / "cron").mkdir(parents=True)
        (self.project / "04-报告").mkdir(parents=True)
        (self.project / "02-线索").mkdir(parents=True)
        self.write_ticker(NOW.timestamp() - 10)

    def tearDown(self):
        self._td.cleanup()

    def write_jobs(self, jobs, updated_at="2026-12-25T21:43:25+08:00"):
        (self.hermes / "cron" / "jobs.json").write_text(
            json.dumps({"jobs": jobs, "updated_at": updated_at}, ensure_ascii=False),
            encoding="utf-8")

    def write_ticker(self, ts):
        (self.hermes / "cron" / "ticker_last_success").write_text(str(ts), encoding="utf-8")

    def write_executions(self, rows, schema=None):
        dbp = self.hermes / "cron" / "executions.db"
        if dbp.exists():
            dbp.unlink()
        con = sqlite3.connect(str(dbp))
        con.execute(schema or """
            CREATE TABLE executions (
              id TEXT, job_id TEXT, source TEXT, process_id TEXT, pid INTEGER,
              process_started_at INTEGER, status TEXT, claimed_at TEXT,
              started_at TEXT, finished_at TEXT, error TEXT,
              handoff_pending INTEGER, handoff_started_at TEXT,
              delivery_outcome TEXT, scheduled_instant TEXT, progress_at TEXT)""")
        if schema is None:
            for r in rows:
                con.execute(
                    "INSERT INTO executions (id,job_id,source,status,scheduled_instant,"
                    "started_at,finished_at,delivery_outcome,error) VALUES (?,?,?,?,?,?,?,?,?)",
                    (r["id"], r["job_id"], r.get("source", "builtin"), r.get("status", "completed"),
                     r.get("scheduled_instant"), r.get("started_at"), r.get("finished_at"),
                     r.get("delivery_outcome"), r.get("error")))
        con.commit()
        con.close()

    def write_stock_runs(self, rows):
        dbp = self.project / "02-线索" / "leads.db"
        if dbp.exists():
            dbp.unlink()
        con = sqlite3.connect(str(dbp))
        con.execute("""CREATE TABLE stock_runs (
            id INTEGER PRIMARY KEY, run_on TEXT, stores_ok INTEGER,
            stores_err INTEGER, items INTEGER, flips INTEGER, errors TEXT)""")
        for r in rows:
            con.execute(
                "INSERT INTO stock_runs (run_on,stores_ok,stores_err,items,flips,errors) "
                "VALUES (?,?,?,?,?,?)",
                (r["run_on"], r["stores_ok"], r["stores_err"], r.get("items", 0),
                 r.get("flips", 0), r.get("errors", "{}")))
        con.commit()
        con.close()

    def write_balance_log(self, rows):
        lines = ["ts,daily_key1,instant_key1,daily_key2,instant_key2,daily_key3,instant_key3"]
        lines.extend(rows)
        (self.project / "02-线索" / "balance_log.csv").write_text(
            "\n".join(lines) + "\n", encoding="utf-8")

    def write_output(self, task_id, filename, text):
        d = self.hermes / "cron" / "output" / task_id
        d.mkdir(parents=True, exist_ok=True)
        (d / filename).write_text(text, encoding="utf-8")

    def write_report(self, date_str, content="报告正文 ok 非空"):
        p = self.project / "04-报告" / ("报告-%s-近3天.md" % date_str)
        p.write_text(content, encoding="utf-8")
        return p

    def write_marker(self, date_str):
        ts = datetime.strptime(date_str, "%Y-%m-%d").replace(
            hour=20, minute=0, tzinfo=SH).timestamp()
        (self.project / "04-报告" / ".last_report").write_text(str(int(ts)), encoding="utf-8")

    def snapshot_files(self):
        out = {}
        for p in sorted(self.tmp.rglob("*")):
            if p.is_file():
                st = p.stat()
                out[str(p.relative_to(self.tmp))] = (
                    st.st_size, st.st_mtime_ns,
                    hashlib.sha256(p.read_bytes()).hexdigest())
        return out


class TestTaskCenter(BaseCase):
    # ── H1-01 范围 ────────────────────────────────────────────────
    def test_h1_01_scope_whitelist_and_paused(self):
        jobs = _base_jobs() + _other_jobs()
        for j in jobs:
            if j["id"] == "4803197790f2":
                j["enabled"] = False
                j["state"] = "paused"
        self.write_jobs(jobs)
        self.write_executions([])
        res = tc.list_tasks(hermes_root=self.hermes, project_root=self.project, now=NOW)
        ids = [x["task_id"] for x in res["items"]]
        self.assertEqual(ids, list(tc.TASK_IDS))
        self.assertEqual(len(res["items"]), 6)
        self.assertTrue(all(x["owner"] == "hermes" for x in res["items"]))
        self.assertTrue(all(x["access"] == "readonly" for x in res["items"]))
        paused = next(x for x in res["items"] if x["task_id"] == "4803197790f2")
        self.assertFalse(paused["enabled"])
        self.assertEqual(paused["state"], "paused")
        serialized = json.dumps(res, ensure_ascii=False)
        for token in FAKE_SECRETS + ["otherjob00", "145a088aebec"]:
            self.assertNotIn(token, serialized)
        self.assertNotIn("prompt", serialized.lower())

        for other in ("145a088aebec", "2ea74ab8b3df", "cc127d7cd089", "otherjob00"):
            with self.assertRaises(tc.UnknownTaskError):
                tc.list_runs(other, hermes_root=self.hermes,
                             project_root=self.project, now=NOW)
        for bad_kwargs in ({"limit": 0}, {"limit": 51}, {"limit": -1},
                           {"limit": "20"}, {"limit": True},
                           {"offset": -1}, {"offset": "0"}, {"offset": False}):
            with self.assertRaises(ValueError):
                tc.list_runs("b23aa7028c58", hermes_root=self.hermes,
                             project_root=self.project, now=NOW, **bad_kwargs)

    # ── H1-02 时间 ────────────────────────────────────────────────
    def test_h1_02_timezone_duration_missing_start_and_interval(self):
        self.write_jobs(_base_jobs())
        self.write_executions([
            {"id": "run-b23-a", "job_id": "b23aa7028c58", "status": "completed",
             "scheduled_instant": "2026-12-24T23:00:00+00:00",
             "started_at": "2026-12-25T07:00:06.420705+08:00",
             "finished_at": "2026-12-25T07:28:36.309422+08:00",
             "delivery_outcome": "delivered"},
            {"id": "run-b23-b", "job_id": "b23aa7028c58", "status": "completed",
             "scheduled_instant": "2026-12-23T23:00:00+00:00",
             "started_at": None,
             "finished_at": "2026-12-24T07:05:00+08:00",
             "delivery_outcome": "suppressed"},
            {"id": "run-reoon", "job_id": "4803197790f2", "status": "completed",
             "scheduled_instant": "2026-12-24T23:42:00+00:00",
             "started_at": "2026-12-25T07:42:03+08:00",
             "finished_at": "2026-12-25T07:42:08+08:00",
             "delivery_outcome": "suppressed"},
        ])
        runs = tc.list_runs("b23aa7028c58", hermes_root=self.hermes,
                            project_root=self.project, now=NOW, limit=20, offset=0)
        self.assertEqual(runs["freshness"], "fresh")
        a = next(x for x in runs["items"] if x["run_id"] == "run-b23-a")
        b = next(x for x in runs["items"] if x["run_id"] == "run-b23-b")
        self.assertEqual(a["scheduled_at"], "2026-12-25T07:00:00+08:00")
        self.assertEqual(a["started_at"], "2026-12-25T07:00:06+08:00")
        self.assertEqual(a["finished_at"], "2026-12-25T07:28:36+08:00")
        self.assertAlmostEqual(a["duration_seconds"], 1709.889, places=3)
        self.assertIsNone(b["started_at"])
        self.assertIsNone(b["duration_seconds"])
        self.assertEqual(b["finished_at"], "2026-12-24T07:05:00+08:00")
        self.assertEqual(b["scheduled_at"], "2026-12-24T07:00:00+08:00")

        tasks = tc.list_tasks(hermes_root=self.hermes, project_root=self.project, now=NOW)
        b23 = next(x for x in tasks["items"] if x["task_id"] == "b23aa7028c58")
        self.assertEqual(b23["schedule"]["kind"], "cron")
        self.assertEqual(b23["schedule"]["expr"], "0 7 * * *")
        self.assertIsNone(b23["schedule"]["minutes"])
        reoon = next(x for x in tasks["items"] if x["task_id"] == "4803197790f2")
        self.assertEqual(reoon["schedule"]["kind"], "interval")
        self.assertEqual(reoon["schedule"]["minutes"], 60)
        self.assertIsNone(reoon["schedule"]["expr"])
        self.assertIn("60", reoon["schedule"]["display"])
        self.assertEqual(b23["timezone"], "Asia/Shanghai")

        # 分页：最近优先 + has_more
        p1 = tc.list_runs("b23aa7028c58", hermes_root=self.hermes,
                          project_root=self.project, now=NOW, limit=1, offset=0)
        self.assertEqual(p1["items"][0]["run_id"], "run-b23-a")
        self.assertTrue(p1["has_more"])
        p2 = tc.list_runs("b23aa7028c58", hermes_root=self.hermes,
                          project_root=self.project, now=NOW, limit=1, offset=1)
        self.assertEqual(p2["items"][0]["run_id"], "run-b23-b")
        self.assertFalse(p2["has_more"])

    def test_h1_02_weekend_tasks_still_listed_but_weekday_schedule_not_saturday(self):
        jobs = _base_jobs()
        for j in jobs:
            if j["id"] == "b23aa7028c58":
                j["next_run_at"] = "2026-12-26T07:00:00+08:00"
            if j["id"] == "ac4229ead977":
                j["next_run_at"] = "2026-12-28T08:15:00+08:00"
            if j["id"] == "97c0d3eaa287":
                j["next_run_at"] = "2026-12-26T13:00:00+08:00"
        self.write_jobs(jobs)
        self.write_executions([])
        sat = datetime(2026, 12, 26, 10, 0, 0, tzinfo=SH)
        self.write_ticker(sat.timestamp() - 5)
        res = tc.list_tasks(hermes_root=self.hermes, project_root=self.project, now=sat)
        ids = {x["task_id"] for x in res["items"]}
        self.assertIn("b23aa7028c58", ids)
        self.assertIn("97c0d3eaa287", ids)
        self.assertIn("ac4229ead977", ids)
        ac = next(x for x in res["items"] if x["task_id"] == "ac4229ead977")
        self.assertEqual(ac["next_run_at"], "2026-12-28T08:15:00+08:00")

    # ── H1-03 业务状态 ────────────────────────────────────────────
    def test_h1_03_business_statuses_skip_partial_unknown_orphan_overlap(self):
        self.write_jobs(_base_jobs())
        self.write_executions([
            {"id": "run-overlap-b23", "job_id": "b23aa7028c58", "status": "completed",
             "scheduled_instant": "2026-12-22T23:00:00+00:00",
             "started_at": "2026-12-23T07:00:57+08:00",
             "finished_at": "2026-12-23T08:21:43+08:00",
             "delivery_outcome": "delivered"},
            {"id": "run-overlap-ac", "job_id": "ac4229ead977", "status": "completed",
             "scheduled_instant": "2026-12-23T00:15:00+00:00",
             "started_at": "2026-12-23T08:15:57+08:00",
             "finished_at": "2026-12-23T08:28:53+08:00",
             "delivery_outcome": "delivered"},
            {"id": "run-c24f-skip", "job_id": "c24f01d2e7fe", "status": "completed",
             "scheduled_instant": "2026-12-25T12:00:00+00:00",
             "started_at": "2026-12-25T20:00:45+08:00",
             "finished_at": "2026-12-25T20:00:46+08:00",
             "delivery_outcome": "suppressed"},
            {"id": "run-c24f-orphan", "job_id": "c24f01d2e7fe", "status": "completed",
             "scheduled_instant": "2026-12-24T12:00:00+00:00",
             "started_at": "2026-12-24T20:00:06+08:00",
             "finished_at": "2026-12-24T20:00:07+08:00",
             "delivery_outcome": "suppressed"},
            {"id": "run-c24f-done", "job_id": "c24f01d2e7fe", "status": "completed",
             "scheduled_instant": "2026-12-23T12:00:00+00:00",
             "started_at": "2026-12-23T20:00:58+08:00",
             "finished_at": "2026-12-23T20:01:00+08:00",
             "delivery_outcome": "delivered"},
            {"id": "run-stock", "job_id": "9adcdfca5a4c", "status": "completed",
             "scheduled_instant": "2026-12-21T01:00:00+00:00",
             "started_at": "2026-12-21T09:00:54+08:00",
             "finished_at": "2026-12-21T09:08:01+08:00",
             "delivery_outcome": "delivered"},
            {"id": "run-reoon-na", "job_id": "4803197790f2", "status": "completed",
             "scheduled_instant": "2026-12-25T12:41:50+00:00",
             "started_at": "2026-12-25T20:42:45+08:00",
             "finished_at": "2026-12-25T20:42:50+08:00",
             "delivery_outcome": "suppressed"},
            {"id": "run-reoon-missing", "job_id": "4803197790f2", "status": "completed",
             "scheduled_instant": "2026-12-25T10:00:00+00:00",
             "started_at": "2026-12-25T18:00:00+08:00",
             "finished_at": "2026-12-25T18:00:05+08:00",
             "delivery_outcome": "suppressed"},
            {"id": "run-fail-secret", "job_id": "97c0d3eaa287", "status": "failed",
             "scheduled_instant": "2026-12-25T05:00:00+00:00",
             "started_at": "2026-12-25T13:00:00+08:00",
             "finished_at": "2026-12-25T13:00:03+08:00",
             "delivery_outcome": "failed",
             "error": "RuntimeError: sk-FAKE-SECRET-9988 secret@example.com RAW_ERROR_SECRET_TEXT"},
        ])
        self.write_output("c24f01d2e7fe", "2026-12-25_20-00-46.md",
                          "距上次报告 1 天，未满 3 天，本次跳过。PROMPT_SECRET_TEXT")
        self.write_report("2026-12-23", "复盘报告正文；secret@example.com")
        self.write_marker("2026-12-20")  # 12-20 报告缺失 → 12-24 标记孤立
        self.write_stock_runs([{
            "run_on": "2026-12-21", "stores_ok": 3, "stores_err": 2,
            "errors": json.dumps({"Robot Italy": "429 SECRET_RAW secret@example.com"}),
        }])
        self.write_balance_log(["2026-12-25 20:42,0,2,NA,95,20,100"])

        c24f = tc.list_runs("c24f01d2e7fe", hermes_root=self.hermes,
                            project_root=self.project, now=NOW, limit=20)
        by = {x["run_id"]: x for x in c24f["items"]}
        self.assertEqual(by["run-c24f-skip"]["status"], "completed")
        self.assertEqual(by["run-c24f-skip"]["business_status"], "skipped")
        self.assertIn("跳过", by["run-c24f-skip"]["summary"])
        self.assertEqual(by["run-c24f-done"]["business_status"], "completed")
        self.assertIn("报告已生成", by["run-c24f-done"]["summary"])
        self.assertEqual(by["run-c24f-orphan"]["business_status"], "unknown")
        self.assertEqual(by["run-c24f-orphan"]["error_code"], "report_marker_orphan")
        self.assertIn("标记", by["run-c24f-orphan"]["summary"])

        stock = tc.list_runs("9adcdfca5a4c", hermes_root=self.hermes,
                             project_root=self.project, now=NOW)
        s = stock["items"][0]
        self.assertEqual(s["business_status"], "partial")
        self.assertIn("成功 3", s["summary"])
        self.assertIn("失败 2", s["summary"])
        self.assertNotIn("Robot Italy", json.dumps(stock, ensure_ascii=False))
        self.assertNotIn("secret@example.com", json.dumps(stock, ensure_ascii=False))

        reoon = tc.list_runs("4803197790f2", hermes_root=self.hermes,
                             project_root=self.project, now=NOW)
        rby = {x["run_id"]: x for x in reoon["items"]}
        na = rby["run-reoon-na"]
        self.assertEqual(na["business_status"], "partial")
        self.assertEqual(na["delivery_outcome"], "suppressed")
        self.assertIn("NA", na["summary"])
        miss = rby["run-reoon-missing"]
        self.assertEqual(miss["business_status"], "unknown")
        self.assertIn("无采样记录", miss["summary"])

        # 12-23 重叠：b23 与 ac422 互相告警，仅提示，不改完成状态
        ac = tc.list_runs("ac4229ead977", hermes_root=self.hermes,
                          project_root=self.project, now=NOW)
        self.assertIn("run_overlap", ac["warnings"])
        ac_overlap = next(x for x in ac["items"] if x["run_id"] == "run-overlap-ac")
        self.assertEqual(ac_overlap["business_status"], "completed")
        self.assertIn("重叠", ac_overlap["summary"])
        b23 = tc.list_runs("b23aa7028c58", hermes_root=self.hermes,
                           project_root=self.project, now=NOW)
        self.assertIn("run_overlap", b23["warnings"])

        failed = tc.list_runs("97c0d3eaa287", hermes_root=self.hermes,
                              project_root=self.project, now=NOW)
        f = failed["items"][0]
        self.assertEqual(f["business_status"], "failed")
        self.assertEqual(f["error_code"], "execution_error")
        dumped = json.dumps(failed, ensure_ascii=False)
        for token in FAKE_SECRETS:
            self.assertNotIn(token, dumped)
        self.assertNotIn("RAW_ERROR", dumped)

    # ── H1-04 降级 ────────────────────────────────────────────────
    def test_h1_04_degrade_snapshot_isolation_history_heartbeat_duplicate(self):
        self.write_jobs(_base_jobs() + _other_jobs())
        self.write_executions([
            {"id": "r1", "job_id": "b23aa7028c58", "status": "completed",
             "scheduled_instant": "2026-12-24T23:00:00+00:00",
             "started_at": "2026-12-25T07:00:06+08:00",
             "finished_at": "2026-12-25T07:28:36+08:00",
             "delivery_outcome": "delivered"},
        ])
        first = tc.list_tasks(hermes_root=self.hermes, project_root=self.project, now=NOW)
        self.assertEqual(first["freshness"], "fresh")
        self.assertEqual(len(first["items"]), 6)
        self.assertNotIn("registry_snapshot_used", first["warnings"])

        # 半写（截断 JSON）→ 用本 root 的进程内快照，标旧并告警
        (self.hermes / "cron" / "jobs.json").write_text('{"jobs": [', encoding="utf-8")
        degraded = tc.list_tasks(hermes_root=self.hermes, project_root=self.project, now=NOW)
        self.assertEqual(len(degraded["items"]), 6)
        self.assertEqual(degraded["freshness"], "stale")
        self.assertIn("registry_unavailable", degraded["warnings"])
        self.assertIn("registry_snapshot_used", degraded["warnings"])
        self.assertEqual(degraded["source_updated_at"], first["source_updated_at"])

        # 另一个 resolved root 不得复用上一个 root 的快照
        other_root = self.tmp / "hermes_other"
        (other_root / "cron").mkdir(parents=True)
        (other_root / "cron" / "jobs.json").write_text("{bad", encoding="utf-8")
        (other_root / "cron" / "ticker_last_success").write_text(
            str(NOW.timestamp() - 5), encoding="utf-8")
        isolated = tc.list_tasks(hermes_root=other_root,
                                 project_root=self.project, now=NOW)
        self.assertEqual(isolated["items"], [])
        self.assertEqual(isolated["freshness"], "unknown")
        self.assertIn("registry_unavailable", isolated["warnings"])
        self.assertNotIn("registry_snapshot_used", isolated["warnings"])

        # 历史库缺失：注册表仍展示，last_run 用注册表最近状态，不拿 last_run_at 当开始时间
        nohist = self.tmp / "hermes_nohist"
        (nohist / "cron").mkdir(parents=True)
        (nohist / "cron" / "jobs.json").write_text(
            json.dumps({"jobs": _base_jobs(), "updated_at": "2026-12-25T21:43:25+08:00"},
                       ensure_ascii=False), encoding="utf-8")
        (nohist / "cron" / "ticker_last_success").write_text(
            str(NOW.timestamp() - 5), encoding="utf-8")
        nt = tc.list_tasks(hermes_root=nohist, project_root=self.project, now=NOW)
        self.assertEqual(len(nt["items"]), 6)
        self.assertIn("history_unavailable", nt["warnings"])
        self.assertEqual(nt["freshness"], "fresh")
        lr = nt["items"][0]["last_run"]
        self.assertIsNotNone(lr)
        self.assertEqual(lr["source"], "registry")
        self.assertIsNone(lr["started_at"])
        self.assertIsNone(lr["duration_seconds"])
        self.assertEqual(lr["business_status"], "unknown")
        self.assertEqual(lr["finished_at"], "2026-12-25T07:28:36+08:00")
        nr = tc.list_runs("b23aa7028c58", hermes_root=nohist,
                          project_root=self.project, now=NOW)
        self.assertEqual(nr["items"], [])
        self.assertFalse(nr["has_more"])
        self.assertIn("history_unavailable", nr["warnings"])
        self.assertEqual(nr["freshness"], "unknown")

        # 执行库缺列：不抛异常、不写库，降级为历史不可用
        badcol = self.tmp / "hermes_badcol"
        (badcol / "cron").mkdir(parents=True)
        (badcol / "cron" / "jobs.json").write_text(
            json.dumps({"jobs": _base_jobs(), "updated_at": "2026-12-25T21:43:25+08:00"},
                       ensure_ascii=False), encoding="utf-8")
        (badcol / "cron" / "ticker_last_success").write_text(
            str(NOW.timestamp() - 5), encoding="utf-8")
        con = sqlite3.connect(str(badcol / "cron" / "executions.db"))
        con.execute("CREATE TABLE executions (id TEXT, job_id TEXT, status TEXT)")
        con.commit(); con.close()
        bt = tc.list_tasks(hermes_root=badcol, project_root=self.project, now=NOW)
        self.assertEqual(len(bt["items"]), 6)
        self.assertIn("history_unavailable", bt["warnings"])
        br = tc.list_runs("b23aa7028c58", hermes_root=badcol,
                          project_root=self.project, now=NOW)
        self.assertEqual(br["items"], [])
        self.assertIn("history_unavailable", br["warnings"])

        # 心跳过旧 / 缺失：独立于 jobs.json update time
        oldhb = self.tmp / "hermes_oldhb"
        (oldhb / "cron").mkdir(parents=True)
        (oldhb / "cron" / "jobs.json").write_text(
            json.dumps({"jobs": _base_jobs(), "updated_at": "2026-12-25T21:43:25+08:00"},
                       ensure_ascii=False), encoding="utf-8")
        (oldhb / "cron" / "ticker_last_success").write_text(
            str(NOW.timestamp() - 3600), encoding="utf-8")
        ot = tc.list_tasks(hermes_root=oldhb, project_root=self.project, now=NOW)
        self.assertEqual(ot["freshness"], "stale")
        self.assertIn("heartbeat_stale", ot["warnings"])
        (oldhb / "cron" / "ticker_last_success").unlink()
        mt = tc.list_tasks(hermes_root=oldhb, project_root=self.project, now=NOW)
        self.assertEqual(mt["freshness"], "unknown")
        self.assertIn("heartbeat_unavailable", mt["warnings"])

        # 来源重复：只告警、一名属主/一条任务项
        dup_root = self.tmp / "hermes_dup"
        (dup_root / "cron").mkdir(parents=True)
        dup_jobs = _base_jobs()
        dup_jobs.append(_job("b23aa7028c58", "DUP_SECRET_NAME",
                             {"kind": "cron", "expr": "0 0 * * *"}, enabled=False,
                             state="paused"))
        (dup_root / "cron" / "jobs.json").write_text(
            json.dumps({"jobs": dup_jobs, "updated_at": "2026-12-25T21:43:25+08:00"},
                       ensure_ascii=False), encoding="utf-8")
        (dup_root / "cron" / "ticker_last_success").write_text(
            str(NOW.timestamp() - 5), encoding="utf-8")
        dt = tc.list_tasks(hermes_root=dup_root, project_root=self.project, now=NOW)
        self.assertEqual(len(dt["items"]), 6)
        self.assertEqual(len([x for x in dt["items"] if x["task_id"] == "b23aa7028c58"]), 1)
        self.assertIn("source_conflict", dt["warnings"])
        self.assertNotIn("DUP_SECRET_NAME", json.dumps(dt, ensure_ascii=False))

    # ── H1-05 零副作用 + 脱敏 ────────────────────────────────────
    def test_h1_05_zero_side_effects_and_redaction(self):
        self.write_jobs(_base_jobs() + _other_jobs())
        self.write_executions([
            {"id": "r1", "job_id": "b23aa7028c58", "status": "completed",
             "scheduled_instant": "2026-12-24T23:00:00+00:00",
             "started_at": "2026-12-25T07:00:06+08:00",
             "finished_at": "2026-12-25T07:28:36+08:00",
             "delivery_outcome": "delivered"},
            {"id": "r2", "job_id": "9adcdfca5a4c", "status": "completed",
             "scheduled_instant": "2026-12-21T01:00:00+00:00",
             "started_at": "2026-12-21T09:00:54+08:00",
             "finished_at": "2026-12-21T09:08:01+08:00",
             "delivery_outcome": "delivered"},
            {"id": "r3", "job_id": "97c0d3eaa287", "status": "failed",
             "scheduled_instant": "2026-12-25T05:00:00+00:00",
             "started_at": "2026-12-25T13:00:00+08:00",
             "finished_at": "2026-12-25T13:00:03+08:00",
             "delivery_outcome": "failed",
             "error": "RAW_ERROR_SECRET_TEXT sk-FAKE-SECRET-9988 secret@example.com"},
        ])
        self.write_stock_runs([{
            "run_on": "2026-12-21", "stores_ok": 3, "stores_err": 2,
            "errors": "RAW_ERROR_SECRET_TEXT secret@example.com"}])
        self.write_balance_log(["2026-12-25 20:42,0,2,20,95,20,100"])
        self.write_report("2026-12-23", "secret@example.com RAW_ERROR_SECRET_TEXT")
        self.write_marker("2026-12-20")
        self.write_output("c24f01d2e7fe", "2026-12-25_20-00-45.md",
                          "本次跳过 PROMPT_SECRET_TEXT sk-FAKE-SECRET-9988")

        before = self.snapshot_files()

        def _forbidden(*a, **k):
            raise AssertionError("side-effect call forbidden in task_center")

        with patch("subprocess.Popen", side_effect=_forbidden), \
                patch("subprocess.run", side_effect=_forbidden), \
                patch("socket.socket", side_effect=_forbidden), \
                patch("urllib.request.urlopen", side_effect=_forbidden):
            snapshots = []
            for _ in range(3):
                t = tc.list_tasks(hermes_root=self.hermes,
                                  project_root=self.project, now=NOW)
                r = tc.list_runs("b23aa7028c58", hermes_root=self.hermes,
                                 project_root=self.project, now=NOW)
                snapshots.append((t, r))
            self.assertEqual(snapshots[0], snapshots[1])
            self.assertEqual(snapshots[1], snapshots[2])
            dumped = json.dumps(snapshots, ensure_ascii=False)
            for token in FAKE_SECRETS:
                self.assertNotIn(token, dumped)
            self.assertNotIn("prompt", dumped.lower())
            self.assertNotIn("otherjob", dumped)
            # 异常路径同样零写
            with self.assertRaises(tc.UnknownTaskError):
                tc.list_runs("145a088aebec", hermes_root=self.hermes,
                             project_root=self.project, now=NOW)
            with self.assertRaises(ValueError):
                tc.list_runs("b23aa7028c58", hermes_root=self.hermes,
                             project_root=self.project, now=NOW, limit=0)
            # 半写回退（内存快照）不改磁盘
            (self.hermes / "cron" / "jobs.json").write_text('{"jobs":[', encoding="utf-8")
            before_corrupt = self.snapshot_files()
            t2 = tc.list_tasks(hermes_root=self.hermes,
                               project_root=self.project, now=NOW)
            self.assertEqual(len(t2["items"]), 6)
            self.assertEqual(before_corrupt, self.snapshot_files())
            # 恢复原文件用于最后快照比较
            (self.hermes / "cron" / "jobs.json").write_text(
                json.dumps({"jobs": _base_jobs() + _other_jobs(),
                            "updated_at": "2026-12-25T21:43:25+08:00"},
                           ensure_ascii=False), encoding="utf-8")

        # 除我们显式改写的 jobs.json 外，其余文件（DB/日志/报告/输出）完全未变且无新文件
        after = self.snapshot_files()
        self.assertEqual(set(after.keys()), set(before.keys()))
        for k in before:
            if k != str(Path("hermes") / "cron" / "jobs.json"):
                self.assertEqual(before[k], after[k], k)
        self.assertFalse((self.project / "02-线索" / "shadow_leads.db").exists())

        # 导入时不读文件 / 不启线程 / 不注册路由
        import_events = []
        active = [True]

        def _audit(event, args):
            if not active[0] or event != "open":
                return
            try:
                p = str(args[0])
            except Exception:
                return
            if str(self.tmp) in p or p.endswith(("jobs.json", "executions.db",
                                                   "ticker_last_success", "balance_log.csv")):
                import_events.append(p)

        sys.addaudithook(_audit)
        threads_before = {t.ident for t in threading.enumerate()}
        try:
            importlib.reload(tc)
            threads_after = {t.ident for t in threading.enumerate()}
            self.assertEqual(threads_before, threads_after)
            self.assertEqual(import_events, [])
            self.assertFalse(hasattr(tc, "router"))
            self.assertFalse(hasattr(tc, "app"))
        finally:
            active[0] = False
        # reload 后读仍正常，且文件无变化
        t3 = tc.list_tasks(hermes_root=self.hermes,
                           project_root=self.project, now=NOW)
        self.assertEqual(len(t3["items"]), 6)
        self.assertEqual(after, self.snapshot_files())

    def test_review_overlap_detection_order_independent(self):
        """ac42 行排在 b23 行前面时也必须检出 overlap（不依赖 SELECT 行序）。"""
        self.write_jobs(_base_jobs())
        self.write_executions([
            {"id": "run-overlap-ac", "job_id": "ac4229ead977", "status": "completed",
             "scheduled_instant": "2026-12-23T00:15:00+00:00",
             "started_at": "2026-12-23T08:15:57+08:00",
             "finished_at": "2026-12-23T08:28:53+08:00"},
            {"id": "run-overlap-b23", "job_id": "b23aa7028c58", "status": "completed",
             "scheduled_instant": "2026-12-22T23:00:00+00:00",
             "started_at": "2026-12-23T07:00:57+08:00",
             "finished_at": "2026-12-23T08:21:43+08:00"},
        ])
        ac = tc.list_runs("ac4229ead977", hermes_root=self.hermes,
                          project_root=self.project, now=NOW)
        b23 = tc.list_runs("b23aa7028c58", hermes_root=self.hermes,
                           project_root=self.project, now=NOW)
        self.assertIn("run_overlap", ac["warnings"])
        self.assertIn("run_overlap", b23["warnings"])
        self.assertIn("重叠", b23["items"][0]["summary"])

    def test_review_report_missing_times_does_not_match_history(self):
        """完成态但时间戳全缺失时，不得用空日期扫描历史报告/输出误判。"""
        self.write_jobs(_base_jobs())
        self.write_executions([
            {"id": "run-c24f-no-time", "job_id": "c24f01d2e7fe", "status": "completed",
             "scheduled_instant": None, "started_at": None, "finished_at": None},
        ])
        self.write_report("2026-12-24")
        self.write_output("c24f01d2e7fe", "2026-12-24_20-00-46.md",
                          "距上次报告 1 天，未满 3 天，本次跳过。")
        runs = tc.list_runs("c24f01d2e7fe", hermes_root=self.hermes,
                            project_root=self.project, now=NOW)
        item = runs["items"][0]
        self.assertEqual(item["business_status"], "unknown")
        self.assertEqual(item["error_code"], "evidence_missing")
        self.assertIn("缺少执行时间", item["summary"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
