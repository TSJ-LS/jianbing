"""工作台 M0 + M1 回归测试。

只用 sqlite3.Connection.backup() 从生产库取临时副本（只读源），绝不写生产 leads.db / 真实草稿箱 / 真实 _outreach_* 文件。
用法：python workbench/test_workbench.py
"""
import contextlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
TOOLS_PATH = ROOT / "tools"
# ROOT 必须排在 TOOLS 前：tools/workbench.py 与 workbench/ 包同名
for _p in (str(ROOT), str(TOOLS_PATH)):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, str(TOOLS_PATH))
sys.path.insert(0, str(ROOT))

import ai_draft               # noqa: E402
import daily_card             # noqa: E402
import llm_client             # noqa: E402
import outreach_push          # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from workbench import activity as wbact     # noqa: E402
from workbench import app as wbapp          # noqa: E402
from workbench import mailbox as wbmailbox  # noqa: E402
from workbench import db as wdb             # noqa: E402

PROD_DB = ROOT / "02-线索" / "leads.db"
PROD_PRODUCTS = ROOT.parent / "ds-servo-site" / "data" / "products.json"
SRC_DIR = ROOT / "02-线索"
CARD_DATE = "2026-12-21"

PASSED = []
FAILED = []


def check(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name)
    print("  %s %-64s %s" % ("✅" if ok else "❌", name, detail))


def copy_db(tmp):
    """用 SQLite Backup API 从生产库只读复制临时库（禁止 shutil.copy）。"""
    dst = Path(tmp) / "leads.db"
    src = sqlite3.connect(PROD_DB.resolve().as_uri() + "?mode=ro", uri=True)
    dst_con = sqlite3.connect(str(dst))
    try:
        src.backup(dst_con)
    finally:
        dst_con.close()
        src.close()
    return dst


@contextlib.contextmanager
def ai_env(tmp, edit_batch=None, date_str=CARD_DATE):
    dst = copy_db(tmp)
    out = Path(tmp) / "out"
    out.mkdir(parents=True, exist_ok=True)
    compact = date_str.replace("-", "")
    for name in ("_outreach_todo_%s.json" % compact, "_outreach_drafts_%s.json" % compact):
        shutil.copy2(SRC_DIR / name, out / name)
    if edit_batch:
        p = out / ("_outreach_drafts_%s.json" % compact)
        data = json.loads(p.read_text(encoding="utf-8"))
        edit_batch(data)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    with patch.object(ai_draft, "OUT_DIR", out), \
            patch.dict(os.environ, {"PRODUCTS_JSON": str(PROD_PRODUCTS), "DEEPSEEK_API_KEY": "test-key"}):
        yield dst, out


def valid_response(cid, date_str=CARD_DATE, **over):
    compact = date_str.replace("-", "")
    data = json.loads((SRC_DIR / ("_outreach_drafts_%s.json" % compact)).read_text(encoding="utf-8"))
    d = [x for x in data if x["candidate_id"] == cid][0]
    out = {"subject": d["subject"], "body": d["body"], "hook_type": d["hook_type"],
           "sku_price_tag": d["sku_price_tag"], "gate_tag": d["gate_tag"], "rationale": "保持原意"}
    out.update(over)
    return out


# ─────────────────────────── M0 ───────────────────────────
def test_file_lock():
    print("\n[M0] file_lock")
    with tempfile.TemporaryDirectory(prefix="wb_lock_") as tmp:
        lock = Path(tmp) / "x.lock"
        with wdb.file_lock(lock, timeout=2):
            check("file_lock: 持锁时锁文件存在", lock.exists())
            got = []

            def other():
                try:
                    with wdb.file_lock(lock, timeout=0.3):
                        got.append("acquired")
                except TimeoutError:
                    got.append("timeout")

            th = threading.Thread(target=other)
            th.start()
            th.join()
            check("file_lock: 第二方争抢超时报错", got == ["timeout"], str(got))
        check("file_lock: 释放后清理锁文件", not lock.exists())
        with wdb.file_lock(lock, timeout=1):
            check("file_lock: 释放后可再次获取", True)
        lock.write_text("stale", encoding="ascii")
        old = time.time() - 1000
        os.utime(lock, (old, old))
        with wdb.file_lock(lock, timeout=1, stale_after=300):
            check("file_lock: 陈旧锁可被接管", True)
        check("file_lock: 陈旧锁退出后清理", not lock.exists())


def test_wal_concurrency():
    print("\n[M0] SQLite WAL 并发写")
    with tempfile.TemporaryDirectory(prefix="wb_wal_") as tmp:
        dst = copy_db(tmp)
        c1 = wdb.get_conn(dst)
        check("WAL: journal_mode=wal",
              c1.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal")
        check("WAL: busy_timeout=30000",
              c1.execute("PRAGMA busy_timeout").fetchone()[0] == 30000)
        c1.execute("CREATE TABLE _wb_lock_test (id INTEGER PRIMARY KEY AUTOINCREMENT, v TEXT)")
        c1.commit()
        result = {}

        def writer():
            c2 = wdb.get_conn(dst)
            try:
                c2.execute("BEGIN IMMEDIATE")
                c2.execute("INSERT INTO _wb_lock_test(v) VALUES ('from_c2')")
                c2.commit()
                result["ok"] = True
            except Exception as e:  # noqa: BLE001
                result["ok"] = False
                result["err"] = repr(e)
            finally:
                c2.close()

        c1.execute("BEGIN IMMEDIATE")
        c1.execute("INSERT INTO _wb_lock_test(v) VALUES ('from_c1')")
        th = threading.Thread(target=writer)
        th.start()
        time.sleep(0.4)
        check("WAL: 第二连接写事务在等锁（busy_timeout 生效）", th.is_alive())
        c1.commit()
        th.join(timeout=10)
        check("WAL: 并发写未报 database is locked", result.get("ok") is True, str(result))
        n = c1.execute("SELECT COUNT(*) FROM _wb_lock_test").fetchone()[0]
        check("WAL: 两连接写入都落盘", n == 2, "rows=%s" % n)
        c1.close()


def test_backup_db():
    print("\n[M0] backup_db（Connection.backup + 保留 20 份）")
    with tempfile.TemporaryDirectory(prefix="wb_bak_") as tmp:
        dst = copy_db(tmp)
        src_con = sqlite3.connect(str(dst))
        src_count = src_con.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
        src_con.close()
        bdir = Path(tmp) / "backups"
        bdir.mkdir()
        for i in range(25):
            (bdir / ("leads-20200101-000000-%06d-old.db" % i)).write_bytes(b"")
        out = wdb.backup_db("test-tag", db_path=dst, backup_dir=bdir)
        files = sorted(bdir.glob("leads-*.db"))
        check("backup_db: 文件名含 tag", "test-tag" in out.name, out.name)
        check("backup_db: 保留最近 20 份", len(files) == 20, "n=%d" % len(files))
        check("backup_db: 新备份在保留集里", out in files)
        check("backup_db: 最旧备份被清理", not (bdir / "leads-20200101-000000-000000-old.db").exists())
        con = sqlite3.connect(str(out))
        ok = (con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
              and con.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == src_count)
        con.close()
        check("backup_db: 快照可打开且数据完整", ok, "candidates=%s" % src_count)
        check("backup_db: 不残留锁文件", not (bdir / ".backup.lock").exists())


def test_feedback_migration():
    print("\n[M0] feedback 一次性迁移 + 历史回填 + fallback 归因")
    with tempfile.TemporaryDirectory(prefix="wb_fb_", ignore_cleanup_errors=True) as tmp:
        dst = copy_db(tmp)
        bdir = Path(tmp) / "backups"
        con = wdb.get_conn(dst)
        try:
            _feedback_migration_body(con, dst, bdir)
        finally:
            con.close()


def _feedback_migration_body(con, dst, bdir):
    con.execute("DROP TABLE feedback")
    con.execute("""CREATE TABLE feedback (
        id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id INTEGER, contact_id INTEGER,
        company TEXT, person TEXT, email TEXT, result TEXT, note TEXT,
        refer_name TEXT, refer_email TEXT, logged_at TEXT)""")
    # 旧行 1: email 命中草稿收件人（candidate 10, draft 581）
    con.execute("INSERT INTO feedback (email, company, result, logged_at) VALUES (?,?,?,?)",
                ("roberto@structis.ai", "Structis", "有回复", "2026-12-18"))
    # 旧行 2: email 命中候选人 verified_email（candidate 840, draft 583）
    con.execute("INSERT INTO feedback (email, company, result, logged_at) VALUES (?,?,?,?)",
                ("c.weiss@weiss-robotics.com", "Weiss-robotics", "索要样品", "2026-12-20"))
    # 旧行 3: 只有 company（candidate 10 唯一匹配）
    con.execute("INSERT INTO feedback (company, result, logged_at) VALUES (?,?,?)",
                ("Structis", "退信", "2026-12-19"))
    # 旧行 4: 匹配不到
    con.execute("INSERT INTO feedback (email, company, result, logged_at) VALUES (?,?,?,?)",
                ("nobody@nowhere.test", "Unknown Co", "退信", "2026-12-20"))
    # 旧行 5: 只有 lead_id → leads.contact_email → candidate 840
    con.execute("INSERT INTO leads (id, company, company_norm, domain, contact_email, stage) VALUES (?,?,?,?,?,?)",
                (90001, "Weiss Robotics legacy", "weiss robotics legacy",
                 "weiss-robotics.com", "c.weiss@weiss-robotics.com", "ready"))
    con.execute("INSERT INTO feedback (lead_id, result, logged_at) VALUES (?,?,?)",
                (90001, "已发-待回", "2026-12-20"))
    con.commit()

    res = wdb.migrate_feedback(con, db_path=dst, backup_dir=bdir)
    check("feedback 迁移: 迁移前先 backup（before-feedback-migration）",
          any("before-feedback-migration" in p.name for p in bdir.glob("leads-*.db")),
          [p.name for p in bdir.glob("leads-*.db")])
    check("feedback 迁移: 补齐 candidate_id / draft_id 两列",
          sorted(res["added_columns"]) == ["candidate_id", "draft_id"], str(res))
    check("feedback 迁移: 回填 4 行 candidate_id", res["backfilled_candidate"] == 4, str(res))
    check("feedback 迁移: 回填 4 行 draft_id", res["backfilled_draft"] == 4, str(res))
    rows = {r["id"]: dict(r) for r in con.execute(
        "SELECT id, candidate_id, draft_id, email, company FROM feedback")}
    check("feedback 回填: email→candidate 10 / draft 581",
          rows[1]["candidate_id"] == 10 and rows[1]["draft_id"] == 581, str(rows[1]))
    check("feedback 回填: email→candidate 840 / draft 583",
          rows[2]["candidate_id"] == 840 and rows[2]["draft_id"] == 583, str(rows[2]))
    check("feedback 回填: company→candidate 10 / draft 581",
          rows[3]["candidate_id"] == 10 and rows[3]["draft_id"] == 581, str(rows[3]))
    check("feedback 回填: 无法匹配的行保持 NULL",
          rows[4]["candidate_id"] is None and rows[4]["draft_id"] is None, str(rows[4]))
    check("feedback 回填: lead_id→leads→candidate 840 / draft 583",
          rows[5]["candidate_id"] == 840 and rows[5]["draft_id"] == 583, str(rows[5]))

    res2 = wdb.migrate_feedback(con, db_path=dst, backup_dir=bdir)
    check("feedback 迁移: 幂等（第二次不加列不重复回填）",
          res2["added_columns"] == [] and res2["backfilled_candidate"] == 0
          and res2["backfilled_draft"] == 0, str(res2))

    # 迁移后再模拟旧代码写入一行（candidate_id 为 NULL）→ fallback 读取仍能归因
    con.execute("INSERT INTO feedback (email, company, result, logged_at) VALUES (?,?,?,?)",
                ("roberto@structis.ai", "Structis", "有回复", "2026-12-21"))
    con.commit()
    attr = wdb.feedback_attribution(con)
    old_row = [a for a in attr if a["id"] == 4][0]
    legacy_row = attr[-1]
    check("fallback 归因: 旧行按 email 可归因到 candidate 10 / draft 581",
          legacy_row["resolved"] and legacy_row["candidate_id"] == 10 and legacy_row["draft_id"] == 581,
          str(legacy_row))
    check("fallback 归因: 带出 hook_type",
          legacy_row["hook_type"] == "fact_inference" and legacy_row["tree_node_id"] != "",
          "%s / %s" % (legacy_row["hook_type"], legacy_row["tree_node_id"]))
    check("fallback 归因: 无法归因的旧行不丢（resolved=False）",
          old_row["resolved"] is False and old_row["result"] == "退信", str(old_row))


# ─────────────────────────── M1 ───────────────────────────
def test_missing_key():
    print("\n[M1] 缺 DEEPSEEK_API_KEY 明确报错")
    with tempfile.TemporaryDirectory(prefix="wb_key_") as tmp:
        empty_env = Path(tmp) / ".env"
        empty_env.write_text("", encoding="utf-8")
        saved = {k: os.environ.pop(k, None) for k in ("DEEPSEEK_API_KEY", "LLM_API_KEY")}
        old_env_file = llm_client.ENV_FILE
        llm_client.ENV_FILE = empty_env
        try:
            try:
                llm_client.chat_json("sys", "user")
                ok, detail = False, "未抛错"
            except llm_client.LLMConfigError as e:
                ok = "未配置 DEEPSEEK_API_KEY" in str(e) and "不可用" in str(e)
                detail = str(e)
            check("llm_client: chat_json 缺 Key 抛 LLMConfigError", ok, detail)
            try:
                ai_draft.rewrite_one(840, CARD_DATE)
                ok2, detail2 = False, "未抛错"
            except llm_client.LLMConfigError as e:
                ok2 = "未配置 DEEPSEEK_API_KEY" in str(e)
                detail2 = str(e)
            check("ai_draft: 缺 Key 明确报错（不静默降级模板）", ok2, detail2)
        finally:
            llm_client.ENV_FILE = old_env_file
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v


def test_sku_validation_and_retry():
    print("\n[M1] SKU 目录外 / 白名单外 拦截 + 3 次内重试通过")
    with tempfile.TemporaryDirectory(prefix="wb_sku_") as tmp:
        base = valid_response(840)
        seq = [dict(base, sku_price_tag="DS-NOPE|$1"),
               dict(base, sku_price_tag="DS-S015M|$7"),
               dict(base)]
        calls = []

        def fake(sys_p, user_p, **kw):
            calls.append(user_p)
            return seq.pop(0)

        with ai_env(tmp) as (dst, out):
            with patch.object(llm_client, "chat_json", side_effect=fake):
                r = ai_draft.rewrite_one(840, CARD_DATE, "", db_path=dst)
        check("SKU: 目录外 SKU 被拦截（报错进第 2 轮）",
              len(calls) > 1 and "不在 products.json 产品目录" in calls[1])
        check("SKU: allowed_skus 白名单外被拦截（报错进第 3 轮）",
              len(calls) > 2 and "不在该卡 allowed_skus 白名单" in calls[2])
        check("SKU: 第 3 次合法 → 重试通过", r["qa_passed"] is True and r["attempts"] == 3,
              "attempts=%s qa_errors=%s" % (r["attempts"], r["qa_errors"]))
        check("SKU: 返回最终合法 tag", r["sku_price_tag"] == "DS-R014|$129", r["sku_price_tag"])
        check("SKU: 重试 prompt 带全部报错原文", "质检报错" in calls[1] and "## 上一版输出" in calls[1])


def test_price_tamper_and_retry():
    print("\n[M1] 改价拦截 + 重试通过")
    with tempfile.TemporaryDirectory(prefix="wb_price_") as tmp:
        base = valid_response(840)
        seq = [dict(base, sku_price_tag="DS-R014|$99"), dict(base)]
        calls = []

        def fake(sys_p, user_p, **kw):
            calls.append(user_p)
            return seq.pop(0)

        with ai_env(tmp) as (dst, out):
            with patch.object(llm_client, "chat_json", side_effect=fake):
                r = ai_draft.rewrite_one(840, CARD_DATE, "", db_path=dst)
        check("价格: 篡改价被拦截并给出目录价",
              len(calls) > 1 and "价格防篡改" in calls[1] and "DS-R014|$129" in calls[1])
        check("价格: 重试后通过（attempts=2）", r["qa_passed"] is True and r["attempts"] == 2,
              "attempts=%s errs=%s" % (r["attempts"], r["qa_errors"]))


def test_hook_enum_and_retry():
    print("\n[M1] hook_type 非法枚举拦截")
    with tempfile.TemporaryDirectory(prefix="wb_hook_") as tmp:
        base = valid_response(840)
        seq = [dict(base, hook_type="bogus_hook"), dict(base)]
        calls = []

        def fake(sys_p, user_p, **kw):
            calls.append(user_p)
            return seq.pop(0)

        with ai_env(tmp) as (dst, out):
            with patch.object(llm_client, "chat_json", side_effect=fake):
                r = ai_draft.rewrite_one(840, CARD_DATE, "", db_path=dst)
        check("hook_type: 非法枚举被拦截", len(calls) > 1 and "hook_type 不合法" in calls[1])
        check("hook_type: 修正后通过", r["qa_passed"] is True and r["attempts"] == 2)


def test_hook_quota_blocks():
    print("\n[M1] 同批 hook_type 配额超限拦截（3 轮不过 → qa_passed=False）")
    with tempfile.TemporaryDirectory(prefix="wb_hq_") as tmp:
        def edit(data):
            n = 0
            for d in data:
                if d["candidate_id"] != 840 and n < 3:
                    d["hook_type"] = "question"
                    n += 1

        resp = valid_response(840, hook_type="question")
        calls = []

        def fake(sys_p, user_p, **kw):
            calls.append(user_p)
            return dict(resp)

        with ai_env(tmp, edit_batch=edit) as (dst, out):
            with patch.object(llm_client, "chat_json", side_effect=fake):
                r = ai_draft.rewrite_one(840, CARD_DATE, "", db_path=dst)
        check("hook 配额: 超限被拦截",
              any("同批 hook_type=question 共 4 封 > 3 上限" in e for e in r["qa_errors"]),
              str(r["qa_errors"])[:120])
        check("hook 配额: 3 轮仍未过 → qa_passed=False / 禁止保存",
              r["attempts"] == 3 and r["qa_passed"] is False and r["qa_errors"])
        check("hook 配额: 每次重试都回传报错原文（共 3 次调用）",
              len(calls) == 3 and all("同批 hook_type=question" in c for c in calls[1:]))


def test_sku_quota_blocks():
    print("\n[M1] 同批单 SKU 配额超限拦截")
    with tempfile.TemporaryDirectory(prefix="wb_sq_") as tmp:
        def edit(data):
            n = 0
            for d in data:
                if d["candidate_id"] != 10 and n < 4:
                    d["sku_price_tag"] = "DS-S015M|$7"
                    n += 1

        resp = valid_response(10)
        with ai_env(tmp, edit_batch=edit) as (dst, out):
            edited = json.loads((out / "_outreach_drafts_20261221.json").read_text(encoding="utf-8"))
            expected_n = sum(1 for d in edited
                             if (d.get("sku_price_tag") or "").split("|")[0].strip() == "DS-S015M")
            with patch.object(llm_client, "chat_json", return_value=dict(resp)):
                r = ai_draft.rewrite_one(10, CARD_DATE, "", db_path=dst)
        check("SKU 配额: 超限被拦截",
              any("同批单一 SKU DS-S015M 共 %d 封 > 4 上限" % expected_n in e for e in r["qa_errors"]),
              str(r["qa_errors"])[:140])
        check("SKU 配额: 3 轮仍未过 → qa_passed=False", r["attempts"] == 3 and r["qa_passed"] is False)


def test_qa_check_full_args_today_card_date():
    print("\n[M1] qa_check 全参数 + today=card_date（卡片日期 2026-06-15 ≠ 今日）")
    with tempfile.TemporaryDirectory(prefix="wb_qa_") as tmp:
        base = valid_response(840)
        captured = {}
        real_qa = outreach_push.qa_check

        def spy(**kwargs):
            captured.update(kwargs)
            return real_qa(**kwargs)

        with ai_env(tmp) as (dst, out):
            # 用同一份卡片内容改名为历史日期，确保 today 与 date.today() 不同
            for kind in ("todo", "drafts"):
                os.replace(out / ("_outreach_%s_20261221.json" % kind),
                           out / ("_outreach_%s_20260615.json" % kind))
            with patch.object(llm_client, "chat_json", return_value=dict(base)), \
                    patch.object(outreach_push, "qa_check", side_effect=spy):
                r = ai_draft.rewrite_one(840, "2026-06-15", "", db_path=dst)
        keys = {"subject", "body", "persona", "today", "country", "require_private_label",
                "needs_referral_cta", "sku_price_tag", "context_text"}
        check("qa_check: 9 个参数全部按关键字传入", set(captured) == keys, str(sorted(captured)))
        check("qa_check: today=card_date（2026-06-15，非 date.today()）",
              captured.get("today") == date(2026, 6, 15) and date(2026, 6, 15) != date.today(),
              str(captured.get("today")))
        check("qa_check: persona/country/require_private_label 来自卡片",
              captured.get("persona") == "mfr_pragmatic"
              and captured.get("country") == "德国"
              and captured.get("require_private_label") is True,
              "%s / %s / %s" % (captured.get("persona"), captured.get("country"),
                                captured.get("require_private_label")))
        check("qa_check: context_text 含背调", "Weiss" in (captured.get("context_text") or ""),
              (captured.get("context_text") or "")[:60])
        check("qa_check: 该卡原稿在 today=card_date 下通过", r["qa_passed"] is True, str(r["qa_errors"]))


SHORT_BODY_840 = (
    "Hi Weiss Robotics team,\n\n"
    "I'm Suzhi Ou at Shenzhen BianJie Robotics - we supply full-metal CNC servos with custom leads and shafts, "
    "and small-batch repeat runs dispatch within 7 days.\n\n"
    "Your grippers and handling systems in Ludwigsburg need repeatable actuation, so consistency across small lots matters.\n\n"
    "For auxiliary axes, our 140 g DS-R014 delivers 40 kgf-cm at 10 to 14.8V PWM in a hollow-cup, CNC case.\n\n"
    "If a standard PWM servo fits your fixtures, would you take a closer look?\n\n"
    "Best,\nSuzhi Ou\nShenzhen BianJie Robotics Technology Co., Ltd. | robotreal.cn\n\n"
    "Not a fit? A one-word \"no\" is enough and I won't write again."
)


def test_instruction_word_limit():
    print("\n[M1] 指令词数目标硬校验（40–100 区间）")
    check("词数解析: 压缩到85词 → 85", ai_draft._instruction_word_limit("压缩到85词") == 85)
    check("词数解析: 80 words → 80", ai_draft._instruction_word_limit("Rewrite to 80 words") == 80)
    check("词数解析: 超区间 30/120 不生效",
          ai_draft._instruction_word_limit("压缩到30词") is None
          and ai_draft._instruction_word_limit("120 words") is None)
    check("词数解析: 空指令 → None", ai_draft._instruction_word_limit("") is None)

    with tempfile.TemporaryDirectory(prefix="wb_wl_") as tmp:
        base = valid_response(840)
        short = dict(base, body=SHORT_BODY_840)
        calls = []

        def fake(sys_p, user_p, **kw):
            calls.append(user_p)
            return [dict(base), dict(short)][len(calls) - 1]

        with ai_env(tmp) as (dst, out):
            with patch.object(llm_client, "chat_json", side_effect=fake):
                r = ai_draft.rewrite_one(840, CARD_DATE, "压缩到85词", db_path=dst)
        long_words = len(outreach_push.content_of(base["body"]).split())
        short_words = len(outreach_push.content_of(SHORT_BODY_840).split())
        check("词数目标: 原稿 %d 词 > 85 → 拦截并回传报错" % long_words,
              len(calls) > 1 and ("实际 %d 词，超出目标 85 词" % long_words) in calls[1],
              "long=%d short=%d" % (long_words, short_words))
        check("词数目标: 第 2 次 %d 词 → 通过（attempts=2）" % short_words,
              r["qa_passed"] is True and r["attempts"] == 2 and short_words <= 85,
              "attempts=%s errs=%s" % (r["attempts"], r["qa_errors"]))

    with tempfile.TemporaryDirectory(prefix="wb_wl2_") as tmp:
        base = valid_response(840)
        with ai_env(tmp) as (dst, out):
            with patch.object(llm_client, "chat_json", return_value=dict(base)):
                r = ai_draft.rewrite_one(840, CARD_DATE, "", db_path=dst)
        check("词数目标: 无词数指令时原稿正常通过", r["qa_passed"] is True and r["attempts"] == 1)


def test_preview_does_not_write():
    print("\n[M1] rewrite_one 只预览不写库 / 不改 JSON")
    with tempfile.TemporaryDirectory(prefix="wb_ro_") as tmp:
        with ai_env(tmp) as (dst, out):
            p = out / "_outreach_drafts_20261221.json"
            before_json = p.read_bytes()
            before_mtime = p.stat().st_mtime_ns
            con = wdb.get_conn(dst)
            before_rows = [dict(r) for r in con.execute("SELECT * FROM outreach_drafts ORDER BY id")]
            con.close()
            with patch.object(llm_client, "chat_json", return_value=valid_response(840)):
                r = ai_draft.rewrite_one(840, CARD_DATE, "", db_path=dst)
            after_json = p.read_bytes()
            after_mtime = p.stat().st_mtime_ns
            con = wdb.get_conn(dst)
            after_rows = [dict(r) for r in con.execute("SELECT * FROM outreach_drafts ORDER BY id")]
            con.close()
        check("预览: 改写成功", r["qa_passed"] is True and r["attempts"] == 1)
        check("预览: _outreach_drafts JSON 内容/mtime 未变",
              before_json == after_json and before_mtime == after_mtime)
        check("预览: outreach_drafts 表行未变", before_rows == after_rows)



# ─────────────────────────── M2：FastAPI + 审计 + 覆推 ───────────────────────────
NEW_SUBJECT_840 = "PWM servo for Weiss Robotics rigs"
REPUSH_PAYLOAD_840 = {"subject": NEW_SUBJECT_840, "body": SHORT_BODY_840, "hook_type": "contrast",
                      "sku_price_tag": "DS-R014|$129", "gate_tag": "industrial_gripper"}


class FakeImapSession:
    """Mock IMAP 草稿箱会话（不触网）。"""

    def __init__(self, drafts=None, fail_append=False, fail_readback=False, fail_delete=False,
                 on_append=None, on_delete=None, env=None):
        self.env = env or {"MAIL_USER": "suzhi@robotreal.cn", "MAIL_SENDER_NAME": "BianJie"}
        self.drafts = [dict(d) for d in (drafts or [])]
        self.next_uid = 900
        self.appended = []
        self.deleted = []
        self.fail_append = fail_append
        self.fail_readback = fail_readback
        self.fail_delete = fail_delete
        self.on_append = on_append
        self.on_delete = on_delete

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def find_old_drafts(self, recipient_email, old_subject=""):
        hits = []
        for d in self.drafts:
            if recipient_email and recipient_email.lower() not in (d.get("to") or "").lower():
                continue
            if old_subject and (d.get("subject") or "") != old_subject:
                continue
            hits.append(dict(d))
        return hits

    def append(self, raw):
        if self.fail_append:
            raise wbmailbox.MailboxError("模拟 APPEND 失败")
        import email as _email
        msg = _email.message_from_bytes(raw)
        mid = (msg.get("Message-ID") or "").strip()
        uid = str(self.next_uid)
        self.next_uid += 1
        subject = wbmailbox._decode_header_value(msg.get("Subject", "")).strip()
        self.drafts.append({"uid": uid, "message_id": mid, "subject": subject, "to": msg.get("To", "")})
        self.appended.append({"uid": uid, "message_id": mid, "subject": subject})
        if self.on_append:
            self.on_append(self)
        return True

    def find_by_message_id(self, message_id):
        if self.fail_readback:
            return None
        want = wbmailbox._norm_message_id(message_id)
        for d in self.drafts:
            if wbmailbox._norm_message_id(d.get("message_id")) == want:
                return dict(d)
        return None

    def delete(self, uids):
        if self.fail_delete:
            raise wbmailbox.MailboxError("模拟删除旧草稿失败")
        if self.on_delete:
            self.on_delete(self)
        uids = [str(u) for u in uids]
        self.deleted += uids
        self.drafts = [d for d in self.drafts if d["uid"] not in uids]
        return uids


def _old_840():
    return {"uid": "101", "message_id": "<old-840@robotreal.cn>",
            "subject": valid_response(840)["subject"],
            "to": "Karsten Weiss <c.weiss@weiss-robotics.com>"}


@contextlib.contextmanager
def api_env(tmp, edit_batch=None):
    dst = copy_db(tmp)
    out = Path(tmp) / "out"
    out.mkdir(parents=True, exist_ok=True)
    for name in ("_outreach_todo_20261221.json", "_outreach_drafts_20261221.json",
                 "客户卡-2026-12-21.xlsx", "balance_log.csv"):
        src = SRC_DIR / name
        if src.is_file():
            shutil.copy2(src, out / name)
    if edit_batch:
        pth = out / "_outreach_drafts_20261221.json"
        data = json.loads(pth.read_text(encoding="utf-8"))
        edit_batch(data)
        pth.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tools = Path(tmp) / "tools"
    tools.mkdir(exist_ok=True)
    shutil.copy2(ROOT / "tools" / "mode.json", tools / "mode.json")
    shutil.copy2(ROOT / "tools" / "sources.json", tools / "sources.json")
    rep = Path(tmp) / "reports"
    rep.mkdir(exist_ok=True)
    for f in (ROOT / "04-报告").glob("报告-*-近3天.md"):
        shutil.copy2(f, rep / f.name)
    envfile = Path(tmp) / ".env"
    envfile.write_text("# test env (empty)\n", encoding="utf-8")
    patches = [
        patch.object(wbapp, "DB", dst),
        patch.object(wbapp, "OUT_DIR", out),
        patch.object(wbapp, "BACKUP_DIR", Path(tmp) / "backups"),
        patch.object(wbapp, "MODE_FILE", tools / "mode.json"),
        patch.object(wbapp, "SOURCES_FILE", tools / "sources.json"),
        patch.object(wbapp, "REPORT_DIR", rep),
        patch.object(wbapp, "BALANCE_CSV", out / "balance_log.csv"),
        patch.object(wbapp, "ACTIVITY_FILE", out / "_activity.jsonl"),
        patch.object(wbapp, "ENV_FILE", envfile),
        patch.object(ai_draft, "OUT_DIR", out),
        patch.dict(os.environ, {"PRODUCTS_JSON": str(PROD_PRODUCTS)}),
    ]
    with contextlib.ExitStack() as stack:
        for pt in patches:
            stack.enter_context(pt)
        wbapp._QUOTA_CACHE["ts"] = 0.0
        wbapp._QUOTA_CACHE["data"] = None
        yield dst, out, tools, envfile


def _file_snap(paths):
    return {str(pth): (pth.stat().st_mtime_ns, pth.read_bytes()) for pth in paths if Path(pth).is_file()}


def _db_draft_row(dst, draft_id):
    con = sqlite3.connect(str(dst))
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM outreach_drafts WHERE id=?", (draft_id,)).fetchone()
    con.close()
    return dict(row) if row else None


def test_preview_card_readonly():
    print("\n[M2] preview-card 严格只读（DB/JSON/xlsx/mode mtime 不变）")
    with tempfile.TemporaryDirectory(prefix="wb_pv_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            watched = [dst, out / "_outreach_drafts_20261221.json", out / "_outreach_todo_20261221.json",
                       out / "客户卡-2026-12-21.xlsx", tools / "mode.json"]
            snap = {str(x): (x.stat().st_mtime_ns, x.stat().st_size) for x in watched}
            with TestClient(wbapp.app) as client:
                r = client.get("/api/preview-card", params={"date": "2026-12-22"})
                r2 = client.get("/api/preview-card")
            check("preview-card: 200", r.status_code == 200, r.text[:120])
            data = r.json()
            check("preview-card: 只读标记 + 日期", data.get("readonly") is True and data.get("date") == "2026-12-22")
            check("preview-card: selected/counts 结构", isinstance(data.get("selected"), list)
                  and isinstance(data.get("counts", {}).get("cap"), int), str(data.get("counts")))
            check("preview-card: 无 date 默认明天", r2.json().get("date") == (date.today() + timedelta(days=1)).isoformat(),
                  r2.json().get("date"))
            after = {str(x): (x.stat().st_mtime_ns, x.stat().st_size) for x in watched}
            check("preview-card: DB/JSON/xlsx/mode 前后 mtime 完全不变", snap == after,
                  str([k for k in snap if snap[k] != after.get(k)]))


def test_activity_direct():
    print("\n[M2] activity.log_activity：截断 ≤80 / 密钥脱敏 / 单行")
    with tempfile.TemporaryDirectory(prefix="wb_act_") as tmp:
        path = Path(tmp) / "_activity.jsonl"
        rec = wbact.log_activity("draft", 583, "saved", company="Weiss", field="body",
                                 old_val="a" * 200, new_val="sk-abc123 and more", path=path)
        check("activity: old_val 截断 ≤ 80", len(rec["old_val"]) <= 80, "len=%d" % len(rec["old_val"]))
        check("activity: 密钥脱敏（sk-* → ***）", "sk-abc123" not in rec["new_val"] and "***" in rec["new_val"], rec["new_val"])
        check("activity: new_val 截断 ≤ 80", len(rec["new_val"]) <= 80, "len=%d" % len(rec["new_val"]))
        line = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
        check("activity: 落盘单行 JSON 含 time/type/precision",
              line["type"] == "draft_saved" and line["precision"] == "second" and bool(line["time"]), str(line)[:100])
        rec2 = wbact.log_activity("candidate", 1, "updated", field="f_what", old_val="line1\nline2", new_val="x", path=path)
        check("activity: 换行折叠为单行字段", rec2["old_val"] == "line1 line2")


def test_activity_api_timeline():
    print("\n[M2] /api/activity 合并时间线（JSONL + 库事件，倒序，precision=day）")
    with tempfile.TemporaryDirectory(prefix="wb_tl_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            wbact.log_activity("mode", 0, "updated", field="active_mode", old_val="fill", new_val="steady",
                               path=out / "_activity.jsonl")
            with TestClient(wbapp.app) as client:
                r = client.get("/api/activity", params={"since": "2026-12-21", "limit": 500})
                items = r.json()
                check("activity API: 返回数组且非空", r.status_code == 200 and isinstance(items, list) and len(items) > 0,
                      "n=%s" % (len(items) if isinstance(items, list) else r.text[:80]))
                times = [i["time"] for i in items]
                check("activity API: 按时间倒序", times == sorted(times, reverse=True))
                check("activity API: 含 JSONL 事件 mode_updated", any(i["type"] == "mode_updated" for i in items))
                check("activity API: 含库内 draft_generated / candidate_sent",
                      any(i["type"] == "draft_generated" for i in items)
                      and any(i["type"] == "candidate_sent" for i in items))
                check("activity API: 纯日期事件补 T00:00:00 且 precision=day",
                      any(i["precision"] == "day" and i["time"].endswith("T00:00:00") for i in items)
                      and any(i["precision"] == "second" for i in items))
                keys = {"time", "precision", "type", "company", "entity_id", "detail", "actor", "group"}
                check("activity API: 事件字段齐全", all(keys <= set(i) for i in items))
                r2 = client.get("/api/activity", params={"since": "2026-12-21", "type": "config", "limit": 500})
                check("activity API: type=config 只返回配置组", bool(r2.json()) and all(i["group"] == "config" for i in r2.json()))
                r3 = client.get("/api/activity", params={"since": "2026-12-21", "limit": 2})
                check("activity API: limit 生效", len(r3.json()) <= 2)
                r4 = client.get("/api/activity", params={"since": "bad-date"})
                check("activity API: 非法 since → 400", r4.status_code == 400)


def test_overview_tree_and_no_secret_leak():
    print("\n[M2] overview / tree-and-sources / 全部路由不泄露密钥")
    secrets = {
        "REOON_API_KEY": "reoon-secret-aaaa1111",
        "REOON_API_KEY_2": "reoon-secret-bbbb2222",
        "HUNTER_API_KEY": "hunter-secret-cccc3333",
        "TAVILY_API_KEY": "tavily-secret-dddd4444",
        "DEEPSEEK_API_KEY": "deepseek-fake-key-eeee5555",
        "MAIL_PASS": "mail-secret-ffff6666",
    }
    clear = {k: "" for k in ("REOON_API_KEY", "REOON_API_KEY_2", "REOON_API_KEY_3", "HUNTER_API_KEY",
                             "HUNTER_API_KEY_2", "TAVILY_API_KEY", "TAVILY_API_KEY_2",
                             "DEEPSEEK_API_KEY", "LLM_API_KEY")}
    with tempfile.TemporaryDirectory(prefix="wb_ov_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            envfile.write_text("\n".join("%s=%s" % kv for kv in secrets.items()) + "\n", encoding="utf-8")
            calls = []

            def fake_quota():
                calls.append(1)
                return 20, 5, True, 3

            with patch.dict(os.environ, clear), patch.object(wbapp, "_fetch_quota", side_effect=fake_quota), \
                    TestClient(wbapp.app) as client:
                r = client.get("/api/overview")
                check("overview: 200", r.status_code == 200, r.text[:150])
                d = r.json()
                check("overview: 模式/水位/6 行计划", d["mode"]["name"] == "fill"
                      and isinstance(d["pools"]["raw"], int) and len(d["plan"]) == 6, str(d["plan"][:1]))
                check("overview: 实时额度调用一次", d["quota"]["ok"] is True and d["quota"]["daily"] == 20
                      and d["quota"]["cached"] is False)
                check("overview: 近 7 天 balance_log", isinstance(d["balance"]["days"], list)
                      and len(d["balance"]["days"]) >= 1, "n=%d" % len(d["balance"]["days"]))
                check("overview: 最新 3 天报告", bool(d.get("report")) and d["report"]["name"].endswith("近3天.md")
                      and len(d["report"]["content"]) > 100, d["report"]["name"] if d.get("report") else "")
                keys = {k["name"]: k for k in d["api_keys"]}
                check("overview: 密钥仅尾号（DEEPSEEK 尾号 5555）",
                      keys["DEEPSEEK_API_KEY"]["tail"] == "5555" and keys["DEEPSEEK_API_KEY"]["configured"] is True,
                      str(keys["DEEPSEEK_API_KEY"]))
                check("overview: 未配置密钥标 missing",
                      keys["REOON_API_KEY_3"]["configured"] is False and keys["REOON_API_KEY_3"]["status"] == "missing")
                check("overview: REOON 状态随额度 ok", keys["REOON_API_KEY"]["status"] == "quota_ok")
                r2 = client.get("/api/overview")
                check("overview: 60s 缓存命中", r2.json()["quota"]["cached"] is True and len(calls) == 1,
                      "calls=%d" % len(calls))
                r3 = client.get("/api/overview", params={"refresh": 1})
                check("overview: refresh=1 强刷", r3.json()["quota"]["cached"] is False and len(calls) == 2)
                rt = client.get("/api/tree-and-sources")
                td = rt.json()
                prefixes = [g["prefix"] for g in td.get("groups", [])]
                check("tree: 200", rt.status_code == 200, rt.text[:120])
                check("tree: 动态分组含 industry/ecosystem/geo", all(p2 in prefixes for p2 in ("industry", "ecosystem", "geo")),
                      str(prefixes))
                nodes = {n["tree_node_id"]: n for n in td["nodes"]}
                check("tree: 节点聚合（industry/animatronics total>0）",
                      nodes.get("industry/animatronics", {}).get("total", 0) > 0)
                check("tree: 待跑词来自 query_queue", any(n["queries_pending"] > 0 for n in td["nodes"]))
                check("tree: 携带 sources.json + channels 表", len(td["sources"].get("sources") or []) == 6
                      and len(td["channels"]) > 50, "sources=%d channels=%d" % (len(td["sources"].get("sources") or []), len(td["channels"])))
                texts = [r.text, r2.text, r3.text, rt.text]
                for path in ("/api/candidates?page_size=5", "/api/candidates/10", "/api/drafts?date=2026-12-21",
                             "/api/mode", "/api/queue", "/api/feedback", "/api/activity?limit=200",
                             "/api/preview-card?date=2026-12-22"):
                    rr = client.get(path)
                    check("routes: GET %s → 200" % path, rr.status_code == 200, "status=%s body=%s" % (rr.status_code, rr.text[:80]))
                    texts.append(rr.text)
                joined = "\n".join(texts)
                leaked = [k for k, v in secrets.items() if v in joined]
                check("routes: 全部响应不含任何 .env 密钥明文", not leaked, str(leaked))


def test_candidates_api():
    print("\n[M2] /api/candidates 筛选 / 详情 / PATCH 白名单")
    with tempfile.TemporaryDirectory(prefix="wb_cand_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            with TestClient(wbapp.app) as client:
                r = client.get("/api/candidates", params={"stage": "terminal_stock", "page_size": 5})
                d = r.json()
                check("candidates: stage=terminal_stock", r.status_code == 200 and d["total"] > 0
                      and all(x["bucket"] == "terminal" for x in d["items"]), "total=%d" % d["total"])
                r = client.get("/api/candidates", params={"q": "Structis"})
                check("candidates: q 命中 candidate 10", any(x["id"] == 10 for x in r.json()["items"]))
                r = client.get("/api/candidates", params={"tree_node_id": "industry/animatronics", "page_size": 3})
                dd = r.json()
                check("candidates: tree_node_id 筛选", dd["total"] > 0
                      and all(x["tree_node_id"] == "industry/animatronics" for x in dd["items"]))
                check("candidates: 未知 stage → 400", client.get("/api/candidates", params={"stage": "bogus"}).status_code == 400)
                before = client.get("/api/candidates/10").json()
                r = client.patch("/api/candidates/10", json={"note": "PATCH 测试备注"})
                check("PATCH candidate: 200 且 updated=[note]", r.status_code == 200
                      and r.json().get("updated") == ["note"], r.text[:120])
                after = client.get("/api/candidates/10").json()
                bc, ac = before["candidate"], after["candidate"]
                check("PATCH candidate: 只改 note，其他字段原样",
                      ac["note"] == "PATCH 测试备注"
                      and {k: v for k, v in ac.items() if k != "note"} == {k: v for k, v in bc.items() if k != "note"})
                check("PATCH candidate: 非白名单字段 → 400",
                      client.patch("/api/candidates/10", json={"hacked": "x"}).status_code == 400)
                check("candidates: 不存在 → 404", client.get("/api/candidates/999999").status_code == 404)


def test_drafts_api_and_qa():
    print("\n[M2] /api/drafts 与 /api/drafts/{id}/qa（today=card_date 全参数）")
    with tempfile.TemporaryDirectory(prefix="wb_dr_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            with TestClient(wbapp.app) as client:
                r = client.get("/api/drafts", params={"date": "2026-12-21"})
                d = r.json()
                check("drafts: 200 且 12-21 有 10 封", r.status_code == 200 and d["card_date"] == "2026-12-21"
                      and d["count"] == 10, "count=%s" % d.get("count"))
                check("drafts: dates 含 12-17/12-18/12-21",
                      all(x in d["dates"] for x in ("2026-12-17", "2026-12-18", "2026-12-21")), str(d["dates"]))
                item = [x for x in d["drafts"] if x["candidate_id"] == 840][0]
                check("drafts: 联表背调 + allowed_skus + sent_on",
                      item["id"] == 583 and [s["id"] for s in item["allowed_skus"]] == ["DS-R014"]
                      and item["f_what"].startswith("德国 WEISS") and item["sent_on"] == "2026-12-21"
                      and item["verify_status"] == "safe", "id=%s" % item["id"])
                valid = valid_response(840)
                rq = client.post("/api/drafts/583/qa", json=valid)
                qd = rq.json()
                check("qa: 原稿 5 项校验通过（words=99/limit=100）", rq.status_code == 200 and qd["passed"] is True
                      and qd["words"] == 99 and qd["word_limit"] == 100, str(qd)[:140])
                bad_body = dict(valid, body=valid["body"] + "\n\nFree samples available.")
                rq = client.post("/api/drafts/583/qa", json=bad_body)
                check("qa: 正文禁词 free → 拦截", rq.status_code == 200 and rq.json()["passed"] is False
                      and any("正文禁词：free" in e for e in rq.json()["qa_errors"]), str(rq.json().get("qa_errors"))[:100])
                rq = client.post("/api/drafts/583/qa", json=dict(valid, sku_price_tag="DS-R014|$99"))
                check("qa: 改价 → 拦截", rq.json()["passed"] is False
                      and any("价格防篡改" in e for e in rq.json()["qa_errors"]))
                rq = client.post("/api/drafts/583/qa", json=dict(valid, sku_price_tag="DS-S015M|$7"))
                check("qa: allowed_skus 外 SKU → 拦截", rq.json()["passed"] is False
                      and any("allowed_skus 白名单" in e for e in rq.json()["qa_errors"]))
                captured = {}
                real_qa = outreach_push.qa_check

                def spy(**kw):
                    captured.update(kw)
                    return real_qa(**kw)

                with patch.object(outreach_push, "qa_check", side_effect=spy):
                    rq = client.post("/api/drafts/583/qa", json=valid)
                check("qa: today=card_date(2026-12-21) 且 9 参传齐",
                      captured.get("today") == date(2026, 12, 21) and len(captured) == 9,
                      str(captured.get("today")))


def test_ai_rewrite_api():
    print("\n[M2] /api/drafts/{id}/ai-rewrite（同步 def 线程池 / 不写库 / 缺 Key）")
    check("ai-rewrite: 路由为同步 def（自动进线程池）", not inspect.iscoroutinefunction(wbapp.api_draft_ai_rewrite))
    with tempfile.TemporaryDirectory(prefix="wb_ai_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            before_row = _db_draft_row(dst, 583)
            js_before = (out / "_outreach_drafts_20261221.json").read_bytes()
            with patch.object(llm_client, "chat_json", return_value=valid_response(840)), \
                    TestClient(wbapp.app) as client:
                r = client.post("/api/drafts/583/ai-rewrite", json={"instruction": ""})
                d = r.json()
                check("ai-rewrite: 200 + 预览", r.status_code == 200 and d.get("qa_passed") is True
                      and d.get("attempts") == 1 and d.get("draft_id") == 583, r.text[:160])
                need = ("subject", "body", "hook_type", "sku_price_tag", "gate_tag", "qa_passed",
                        "qa_errors", "attempts", "rationale", "model", "draft_id")
                check("ai-rewrite: 返回字段齐全", all(k in d for k in need), str(sorted(d.keys())))
            check("ai-rewrite: 预览后 DB 草稿行未变", _db_draft_row(dst, 583) == before_row)
            check("ai-rewrite: 预览后草稿 JSON 未变", (out / "_outreach_drafts_20261221.json").read_bytes() == js_before)
            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "", "LLM_API_KEY": ""}), \
                    patch.object(llm_client, "ENV_FILE", envfile), TestClient(wbapp.app) as client:
                r = client.post("/api/drafts/583/ai-rewrite", json={"instruction": ""})
                check("ai-rewrite: 缺 Key → 400 明确报错", r.status_code == 400
                      and "未配置 DEEPSEEK_API_KEY" in r.text, r.text[:140])


def test_save_and_repush_success():
    print("\n[M2] save-and-repush 成功闭环（校验→备份→推新读回→落盘→删旧→activity）")
    with tempfile.TemporaryDirectory(prefix="wb_rp_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            observed = {}

            def on_append(session):
                observed["backup_before_push"] = len(list((Path(tmp) / "backups").glob("*before-repush*.db"))) == 1

            def on_delete(session):
                jd = json.loads((out / "_outreach_drafts_20261221.json").read_text(encoding="utf-8"))
                observed["json_updated_before_delete"] = any(x.get("subject") == NEW_SUBJECT_840 for x in jd)

            fake = FakeImapSession(drafts=[_old_840()], on_append=on_append, on_delete=on_delete)
            with patch.object(wbmailbox, "ImapSession", lambda mailbox_id="default": fake), \
                    TestClient(wbapp.app) as client:
                rs = client.put("/api/drafts/583", json=REPUSH_PAYLOAD_840)
                check("repush: 先「仅保存草稿」成功（JSON 已改，DB 仍为上次推送状态）", rs.status_code == 200
                      and _db_draft_row(dst, 583)["subject"] == valid_response(840)["subject"], rs.text[:120])
                r = client.post("/api/drafts/583/save-and-repush", json=REPUSH_PAYLOAD_840)
            check("repush: 200", r.status_code == 200, r.text[:300])
            d = r.json()
            check("repush: 记录旧 UID/Message-ID 并删除", d.get("old_drafts", [{}])[0].get("uid") == "101"
                  and d.get("deleted_old") == ["101"] and fake.deleted == ["101"], str(d.get("deleted_old")))
            check("repush: 新稿 APPEND + 按 Message-ID 读回确认", len(fake.appended) == 1
                  and d.get("message_id") == fake.appended[0]["message_id"], str(d.get("message_id")))
            check("repush: 草稿箱只剩新稿", len(fake.drafts) == 1 and fake.drafts[0]["subject"] == NEW_SUBJECT_840)
            check("repush: 顺序-推新前已 backup", observed.get("backup_before_push") is True)
            check("repush: 顺序-本地 JSON 落盘成功后才删旧", observed.get("json_updated_before_delete") is True)
            jd = json.loads((out / "_outreach_drafts_20261221.json").read_text(encoding="utf-8"))
            je = [x for x in jd if x["candidate_id"] == 840][0]
            check("repush: JSON 更新 subject/body/sku/hook",
                  je["subject"] == NEW_SUBJECT_840 and je["body"] == SHORT_BODY_840
                  and je["sku_price_tag"] == "DS-R014|$129" and je["hook_type"] == "contrast")
            after_row = _db_draft_row(dst, 583)
            check("repush: DB 更新 subject/qa_passed/imap_pushed_on/status",
                  after_row["subject"] == NEW_SUBJECT_840 and after_row["qa_passed"] == 1
                  and bool(after_row["imap_pushed_on"]) and after_row["status"] == "pushed")
            from openpyxl import load_workbook
            wb = load_workbook(out / "客户卡-2026-12-21.xlsx", read_only=True)
            sheet_subjects = [row[5] for row in wb["首封开发信"].iter_rows(min_row=2, values_only=True)]
            wb.close()
            check("repush: 客户卡 xlsx 第 2 表已重建", NEW_SUBJECT_840 in sheet_subjects
                  and valid_response(840)["subject"] not in sheet_subjects, "subjects=%d" % len(sheet_subjects))
            check("repush: 已生成 before-repush 备份",
                  len(list((Path(tmp) / "backups").glob("leads-*-before-repush.db"))) == 1)
            lines = [json.loads(x) for x in (out / "_activity.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
            check("repush: activity 记录 draft_repushed", any(x.get("type") == "draft_repushed" for x in lines),
                  str([x.get("type") for x in lines]))


def test_repush_failure_keeps_old():
    print("\n[M2] save-and-repush 失败：旧草稿绝不误删 / mtime 冲突拒写 / 删旧失败告警")
    # A) APPEND 失败
    with tempfile.TemporaryDirectory(prefix="wb_rpf1_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            fake = FakeImapSession(drafts=[_old_840()], fail_append=True)
            files = [out / "_outreach_drafts_20261221.json", out / "客户卡-2026-12-21.xlsx"]
            snap, row0 = _file_snap(files), _db_draft_row(dst, 583)
            with patch.object(wbmailbox, "ImapSession", lambda mailbox_id="default": fake), TestClient(wbapp.app) as client:
                r = client.post("/api/drafts/583/save-and-repush", json=REPUSH_PAYLOAD_840)
            check("repush A: 推新失败 → 502，旧草稿不删", r.status_code == 502 and fake.deleted == []
                  and len(fake.drafts) == 1, "status=%s deleted=%s" % (r.status_code, fake.deleted))
            check("repush A: 本地 JSON/xlsx 未变", _file_snap(files) == snap)
            check("repush A: DB 草稿行未变", _db_draft_row(dst, 583) == row0)
    # B) 读回确认失败
    with tempfile.TemporaryDirectory(prefix="wb_rpf2_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            fake = FakeImapSession(drafts=[_old_840()], fail_readback=True)
            files = [out / "_outreach_drafts_20261221.json", out / "客户卡-2026-12-21.xlsx"]
            snap, row0 = _file_snap(files), _db_draft_row(dst, 583)
            with patch.object(wbmailbox, "ImapSession", lambda mailbox_id="default": fake), TestClient(wbapp.app) as client:
                r = client.post("/api/drafts/583/save-and-repush", json=REPUSH_PAYLOAD_840)
            check("repush B: 读回失败 → 502，旧草稿不删", r.status_code == 502 and fake.deleted == []
                  and any(x["uid"] == "101" for x in fake.drafts), "status=%s" % r.status_code)
            check("repush B: 本地 JSON/xlsx/DB 未变", _file_snap(files) == snap and _db_draft_row(dst, 583) == row0)
    # C) 新稿推送成功但本地落盘失败
    with tempfile.TemporaryDirectory(prefix="wb_rpf3_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            fake = FakeImapSession(drafts=[_old_840()])
            files = [out / "_outreach_drafts_20261221.json", out / "客户卡-2026-12-21.xlsx"]
            snap, row0 = _file_snap(files), _db_draft_row(dst, 583)
            with patch.object(wbmailbox, "ImapSession", lambda mailbox_id="default": fake), \
                    patch.object(wbapp.outreach_push, "write_sheet", side_effect=RuntimeError("disk full")), \
                    TestClient(wbapp.app) as client:
                r = client.post("/api/drafts/583/save-and-repush", json=REPUSH_PAYLOAD_840)
            detail = r.json().get("detail") or {}
            check("repush C: 落盘失败 → 500 + new_draft_pushed，旧草稿不删", r.status_code == 500
                  and isinstance(detail, dict) and detail.get("new_draft_pushed") is True
                  and fake.deleted == [] and len(fake.drafts) == 2, "status=%s detail=%s" % (r.status_code, str(detail)[:120]))
            check("repush C: 本地 JSON/xlsx/DB 未变", _file_snap(files) == snap and _db_draft_row(dst, 583) == row0)
    # D) 推新后、写盘前目标文件被改 → mtime 冲突拒写
    with tempfile.TemporaryDirectory(prefix="wb_rpf4_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            def touch_json(session):
                pth = out / "_outreach_drafts_20261221.json"
                pth.write_bytes(pth.read_bytes() + b"\n")
                st = pth.stat()
                os.utime(pth, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

            fake = FakeImapSession(drafts=[_old_840()], on_append=touch_json)
            row0 = _db_draft_row(dst, 583)
            with patch.object(wbmailbox, "ImapSession", lambda mailbox_id="default": fake), TestClient(wbapp.app) as client:
                r = client.post("/api/drafts/583/save-and-repush", json=REPUSH_PAYLOAD_840)
            detail = r.json().get("detail") or {}
            check("repush D: mtime 冲突 → 409 拒绝写入", r.status_code == 409 and isinstance(detail, dict)
                  and detail.get("new_draft_pushed") is True, "status=%s" % r.status_code)
            check("repush D: 旧草稿不删、DB 行未变", fake.deleted == [] and _db_draft_row(dst, 583) == row0)
    # E) 删旧失败 → 200 + warning，新稿保留、旧稿仍在
    with tempfile.TemporaryDirectory(prefix="wb_rpf5_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            fake = FakeImapSession(drafts=[_old_840()], fail_delete=True)
            with patch.object(wbmailbox, "ImapSession", lambda mailbox_id="default": fake), TestClient(wbapp.app) as client:
                r = client.post("/api/drafts/583/save-and-repush", json=REPUSH_PAYLOAD_840)
            d = r.json()
            check("repush E: 删旧失败 → 200 + warning，新稿保留", r.status_code == 200
                  and "删除旧草稿失败" in (d.get("warning") or "") and d.get("deleted_old") == []
                  and len(fake.drafts) == 2, "status=%s warning=%s" % (r.status_code, str(d.get("warning"))[:80]))
            check("repush E: 本地已落盘（JSON/DB 为新稿）",
                  _db_draft_row(dst, 583)["subject"] == NEW_SUBJECT_840)


def test_mode_api():
    print("\n[M2] /api/mode 校验 + .bak + 原子写 + mtime 冲突")
    with tempfile.TemporaryDirectory(prefix="wb_md_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            mpath = tools / "mode.json"
            with TestClient(wbapp.app) as client:
                r = client.get("/api/mode")
                check("mode GET: 200 + active_mode=fill", r.status_code == 200 and r.json()["active_mode"] == "fill")
                orig_bytes = mpath.read_bytes()
                bad = r.json()
                bad["modes"]["fill"]["card"]["cap"] = 999
                rb = client.put("/api/mode", json=bad)
                check("mode PUT: 越界 cap=999 → 400", rb.status_code == 400
                      and any("cap" in e for e in rb.json()["detail"]["errors"]), rb.text[:120])
                bad2 = r.json()
                bad2["active_mode"] = "no_such_mode"
                check("mode PUT: active_mode 不在 modes → 400",
                      client.put("/api/mode", json=bad2).status_code == 400)
                bad3 = r.json()
                bad3["modes"]["fill"]["card"]["channel_cap"] = 20   # > cap=10
                check("mode PUT: channel_cap > cap → 400",
                      client.put("/api/mode", json=bad3).status_code == 400)
                check("mode PUT: 非法请求不改文件", mpath.read_bytes() == orig_bytes)
                good = r.json()
                good["modes"]["steady"]["harvest"]["term"] = 6
                rg = client.put("/api/mode", json=good)
                check("mode PUT: 合法 → 200 并原子替换", rg.status_code == 200
                      and json.loads(mpath.read_text(encoding="utf-8"))["modes"]["steady"]["harvest"]["term"] == 6, rg.text[:120])
                check("mode PUT: 先生成 .bak（旧内容）", (tools / "mode.json.bak").is_file()
                      and (tools / "mode.json.bak").read_bytes() == orig_bytes)
            # 直接测 _save_mode_payload 的 mtime 冲突
            cur = json.loads(mpath.read_text(encoding="utf-8"))
            expected = wbapp._mtime_ns(mpath)
            st = mpath.stat()
            os.utime(mpath, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
            refused = False
            try:
                wbapp._save_mode_payload(cur, expected)
            except wbapp.MtimeConflict:
                refused = True
            check("mode: 读后文件变动 → MtimeConflict 拒写", refused)


def test_queue_api():
    print("\n[M2] /api/queue 查看 / 批量 INSERT OR IGNORE / 删除·暂停（禁重置全表）")
    with tempfile.TemporaryDirectory(prefix="wb_q_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            with TestClient(wbapp.app) as client:
                r = client.get("/api/queue")
                check("queue GET: 200 且列出词库", r.status_code == 200 and r.json()["total"] >= 80, "total=%s" % r.json().get("total"))
                r = client.post("/api/queue", json={"items": [{"tree_node_id": "industry/x", "bucket_hint": "bogus", "query": "q"}]})
                check("queue POST: 非法 bucket_hint → 400", r.status_code == 400)
                items = [{"tree_node_id": "industry/wb-test", "bucket_hint": "terminal", "query": "wb m2 unique query 998877"}]
                r = client.post("/api/queue", json={"items": items})
                check("queue POST: 新增 1 条", r.status_code == 200 and r.json()["added"] == 1, r.text[:120])
                r = client.post("/api/queue", json={"items": items})
                check("queue POST: 重复 INSERT OR IGNORE → added=0 skipped=1", r.json()["added"] == 0 and r.json()["skipped"] == 1)
                r = client.get("/api/queue", params={"tree_node_id": "industry/wb-test"})
                new_id = r.json()["items"][0]["id"]
                check("queue DELETE: 不带 ids → 400（禁止重置全表）", client.delete("/api/queue").status_code == 400)
                r = client.request("DELETE", "/api/queue", json={"ids": [new_id], "pause": True})
                check("queue DELETE: 暂停 → status=paused", r.status_code == 200 and r.json()["action"] == "paused"
                      and r.json()["affected"] == 1)
                check("queue: 暂停后 DB status=paused",
                      client.get("/api/queue", params={"tree_node_id": "industry/wb-test"}).json()["items"][0]["status"] == "paused")
                r = client.request("DELETE", "/api/queue", json={"ids": [new_id]})
                check("queue DELETE: 删除 → deleted 1", r.status_code == 200 and r.json()["action"] == "deleted"
                      and r.json()["affected"] == 1)
                check("queue: 删除后查不到",
                      client.get("/api/queue", params={"tree_node_id": "industry/wb-test"}).json()["total"] == 0)


def test_feedback_api():
    print("\n[M2] /api/feedback 自动绑定 draft_id + 归因汇总")
    with tempfile.TemporaryDirectory(prefix="wb_fbapi_", ignore_cleanup_errors=True) as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            with TestClient(wbapp.app) as client:
                r = client.get("/api/feedback")
                g = r.json()
                check("feedback GET: 200 + 已发/已出卡客户列表", r.status_code == 200
                      and any(x["id"] == 840 for x in g["customers"]), "n=%d" % len(g.get("customers", [])))
                check("feedback GET: 归因汇总含 tree_node 与 hook_type",
                      isinstance(g["summary"].get("by_tree_node"), list) and isinstance(g["summary"].get("by_hook_type"), list))
                r = client.post("/api/feedback", json={"candidate_id": 840, "result": "有回复", "note": "测试回复"})
                fd = r.json()
                check("feedback POST: 自动绑定 candidate_id=840 / draft_id=583 / 邮箱",
                      r.status_code == 200 and fd["candidate_id"] == 840 and fd["draft_id"] == 583
                      and fd["email"] == "c.weiss@weiss-robotics.com", str(fd)[:160])
                r = client.post("/api/feedback", json={"candidate_id": 840, "draft_id": 581, "result": "退信"})
                check("feedback POST: draft_id 不属于该 candidate → 400", r.status_code == 400)
                client.post("/api/feedback", json={"candidate_id": 840, "result": "索要样品"})
                client.post("/api/feedback", json={"candidate_id": 840, "result": "成单"})
                g2 = client.get("/api/feedback").json()
                hook = {h["hook_type"]: h for h in g2["summary"]["by_hook_type"]}
                check("feedback summary: hook=contrast 回复/要样/成单 各 ≥1",
                      hook["contrast"]["replies"] >= 1 and hook["contrast"]["samples"] >= 1
                      and hook["contrast"]["orders"] >= 1, str(hook.get("contrast")))
                tree = {t["tree_node_id"]: t for t in g2["summary"]["by_tree_node"]}
                check("feedback summary: tree=industry/hands-grippers 回复 ≥1",
                      tree.get("industry/hands-grippers", {}).get("replies", 0) >= 1, str(tree.get("industry/hands-grippers")))
                con = sqlite3.connect(str(dst))
                cur = con.execute(
                    "INSERT INTO outreach_drafts (candidate_id, recipient_email, route_persona, angle, hook_source, "
                    "hook_type, sku_price_tag, gate_tag, subject, body, qa_passed, card_date, status) "
                    "VALUES (10, 'roberto2@structis.ai', 'mfr_pragmatic', 'practical_custom', 'x', 'gap', "
                    "'DS-S020|$12', 'x', 's2', 'b2', 1, '2026-12-23', 'draft')")
                new_id = cur.lastrowid
                con.commit()
                con.close()
                r = client.post("/api/feedback", json={"candidate_id": 10, "result": "无需求"})
                check("feedback POST: 多草稿时自动绑定最新 card_date 的 draft",
                      r.json().get("draft_id") == new_id, "%s vs %s" % (r.json().get("draft_id"), new_id))
                lines = [json.loads(x) for x in (out / "_activity.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
                check("feedback: activity 记录 feedback_added", any(x.get("type") == "feedback_added" for x in lines))


def test_write_endpoints_log_activity():
    print("\n[M2] 7 类写接口全部落 _activity.jsonl，/api/activity 倒序可取")
    with tempfile.TemporaryDirectory(prefix="wb_w7_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            con = sqlite3.connect(str(dst))
            row = con.execute("SELECT c.id FROM candidates c JOIN outreach_drafts d ON d.candidate_id=c.id "
                              "WHERE COALESCE(c.sent_on,'')='' LIMIT 1").fetchone()
            con.close()
            sync_target = row[0] if row else 10
            fake = FakeImapSession(drafts=[_old_840()])

            def fake_sync(con_, mailbox_id="default"):
                con_.execute("UPDATE candidates SET sent_on=? WHERE id=?", ("2026-12-22", sync_target))
                con_.commit()
                return 0

            with patch.object(wbmailbox, "ImapSession", lambda mailbox_id="default": fake), \
                    patch.object(wbmailbox, "sync_sent", side_effect=fake_sync), \
                    TestClient(wbapp.app) as client:
                r1 = client.patch("/api/candidates/10", json={"note": "7类写-候选人"})
                r2 = client.put("/api/drafts/581", json=valid_response(10))
                r3 = client.post("/api/drafts/583/save-and-repush", json=REPUSH_PAYLOAD_840)
                r4 = client.post("/api/drafts/sync-sent")
                mode = client.get("/api/mode").json()
                mode["modes"]["steady"]["harvest"]["term"] = 7
                r5 = client.put("/api/mode", json=mode)
                r6 = client.post("/api/queue", json={"items": [{"tree_node_id": "industry/wb-7", "bucket_hint": "channel", "query": "wb 7-class unique query"}]})
                qid = client.get("/api/queue", params={"tree_node_id": "industry/wb-7"}).json()["items"][0]["id"]
                r7 = client.request("DELETE", "/api/queue", json={"ids": [qid]})
                r8 = client.post("/api/feedback", json={"candidate_id": 840, "result": "已发"})
                check("7类写: 全部 200", all(x.status_code == 200 for x in (r1, r2, r3, r4, r5, r6, r7, r8)),
                      str([(x.request.url.path, x.status_code) for x in (r1, r2, r3, r4, r5, r6, r7, r8)]))
                synced_ids = [x["candidate_id"] for x in r4.json().get("synced", [])]
                check("sync-sent: 返回本次新同步明细", sync_target in synced_ids, str(synced_ids))
                lines = [json.loads(x) for x in (out / "_activity.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
                types = [x.get("type") for x in lines]
                need = ["candidate_updated", "draft_saved", "draft_repushed", "draft_sync_sent",
                        "mode_updated", "queue_added", "queue_deleted", "feedback_added"]
                missing = [t for t in need if t not in types]
                check("7类写: _activity.jsonl 覆盖 8 种事件类型", not missing, "missing=%s types=%s" % (missing, types))
                ra = client.get("/api/activity", params={"since": "2026-12-21", "limit": 500})
                items = ra.json()
                it_types = [i["type"] for i in items]
                missing2 = [t for t in need if t not in it_types]
                times = [i["time"] for i in items]
                check("activity API: 7 类事件均可取 + 时间倒序", not missing2 and times == sorted(times, reverse=True),
                      "missing=%s" % missing2)
                check("activity: 无正文落盘（不带 body 字段）", all("body" not in x for x in lines))



# ─────────────────────────── M3 + M4：前端与启动入口 ───────────────────────────
def test_drafts_has_local_edits():
    print("\n[补] GET /api/drafts：优先 JSON 工作副本 + has_local_edits 徽章")
    with tempfile.TemporaryDirectory(prefix="wb_le_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            with TestClient(wbapp.app) as client:
                d0 = client.get("/api/drafts", params={"date": "2026-12-21"}).json()
                it0 = [x for x in d0["drafts"] if x["id"] == 583][0]
                check("has_local_edits: 初始为 False", it0["has_local_edits"] is False)
                r = client.put("/api/drafts/583", json=REPUSH_PAYLOAD_840)
                check("PUT 仅保存草稿: 200", r.status_code == 200, r.text[:120])
                d1 = client.get("/api/drafts", params={"date": "2026-12-21"}).json()
                it1 = [x for x in d1["drafts"] if x["id"] == 583][0]
                check("has_local_edits: 保存后 True 且展示 JSON 新主题/正文", it1["has_local_edits"] is True
                      and it1["subject"] == NEW_SUBJECT_840 and it1["body"] == SHORT_BODY_840)
                check("has_local_edits: DB 仍为上次推送态（旧主题）",
                      _db_draft_row(dst, 583)["subject"] == valid_response(840)["subject"])
                fake = FakeImapSession(drafts=[_old_840()])
                with patch.object(wbmailbox, "ImapSession", lambda mailbox_id="default": fake):
                    r2 = client.post("/api/drafts/583/save-and-repush", json=REPUSH_PAYLOAD_840)
                d2 = client.get("/api/drafts", params={"date": "2026-12-21"}).json()
                it2 = [x for x in d2["drafts"] if x["id"] == 583][0]
                check("has_local_edits: 覆推成功后归为 False", r2.status_code == 200
                      and it2["has_local_edits"] is False, r2.text[:120])


def test_priority_override_and_name():
    print("\n[M2+] P0 插队置顶 / 非法优先级 400 / PATCH name 生效并入审计")
    with tempfile.TemporaryDirectory(prefix="wb_p0_") as tmp:
        with api_env(tmp) as (dst, out, tools, envfile):
            with TestClient(wbapp.app) as client:
                # 列表 + 详情：返回 priority 与 prio_override
                r = client.get("/api/candidates", params={"page_size": 5})
                items = r.json()["items"]
                check("candidates list: 每行返回 priority + prio_override",
                      r.status_code == 200 and len(items) > 0
                      and all("priority" in x and "prio_override" in x for x in items),
                      str({k: items[0].get(k) for k in ("id", "priority", "prio_override")}))
                det0 = client.get("/api/candidates/%d" % items[0]["id"]).json()["candidate"]
                check("candidate detail: priority/prio_override 与列表一致",
                      det0["priority"] == items[0]["priority"]
                      and det0["prio_override"] == items[0]["prio_override"],
                      "%s vs %s" % (det0["priority"], items[0]["priority"]))

                # 2026-12-22 预览：找一条当前未入选的终端候选作为插队样本
                pv0 = client.get("/api/preview-card", params={"date": "2026-12-22"}).json()
                sel0 = [x["id"] for x in pv0["selected"]]
                check("preview 2026-12-22: 初始已选 ≥ 2", len(sel0) >= 2, str(sel0))
                con = sqlite3.connect(str(dst))
                con.row_factory = sqlite3.Row
                try:
                    pool = [x for x in daily_card.select(con, 0, "2026-12-22") if daily_card.usable(x)]
                finally:
                    con.close()
                cand = next((x for x in pool if x["id"] not in sel0), None)
                target = cand["id"] if cand is not None else sel0[1]
                check("preview: 插队样本就绪（优先取未入选终端候选）", True,
                      "id=%s in_old=%s" % (target, target in sel0))

                # PATCH prio_override='P0' → 预览置顶
                r = client.patch("/api/candidates/%d" % target, json={"prio_override": "P0"})
                check("PATCH prio_override='P0': 200 且 updated=[prio_override]",
                      r.status_code == 200 and r.json().get("updated") == ["prio_override"], r.text[:120])
                det = client.get("/api/candidates/%d" % target).json()["candidate"]
                check("PATCH prio_override='P0': 详情 priority=P0",
                      det["prio_override"] == "P0" and det["priority"] == "P0",
                      "%s / %s" % (det["prio_override"], det["priority"]))
                pv1 = client.get("/api/preview-card", params={"date": "2026-12-22"}).json()
                sel1 = [x["id"] for x in pv1["selected"]]
                check("preview-card: P0 置顶（selected[0]）",
                      sel1[0] == target and pv1["selected"][0]["priority"] == "P0"
                      and pv1["selected"][0].get("prio_override") == "P0",
                      "first=%s priority=%s" % (sel1[0], pv1["selected"][0]["priority"]))
                check("preview-card: 入选数量不变", len(sel1) == len(sel0), "%d -> %d" % (len(sel0), len(sel1)))

                # 非法优先级 → 400，且不落库
                bad = []
                for v in ("P9", "p0", "P5", "P00", "P"):
                    rb = client.patch("/api/candidates/%d" % target, json={"prio_override": v})
                    bad.append((v, rb.status_code))
                check("PATCH prio_override 非法值 → 400", all(st == 400 for _, st in bad), str(bad))
                det_bad = client.get("/api/candidates/%d" % target).json()["candidate"]
                check("非法 prio_override 未落库（仍为 P0）", det_bad["prio_override"] == "P0", det_bad["prio_override"])

                # 空串清回自动计算 → 预览恢复原顺序
                r = client.patch("/api/candidates/%d" % target, json={"prio_override": ""})
                det_clr = client.get("/api/candidates/%d" % target).json()["candidate"]
                check("PATCH prio_override='' 清回自动计算",
                      r.status_code == 200 and det_clr["prio_override"] == ""
                      and det_clr["priority"] in ("P1", "P2", "P3", "P4"),
                      "auto=%s" % det_clr["priority"])
                pv2 = client.get("/api/preview-card", params={"date": "2026-12-22"}).json()
                sel2 = [x["id"] for x in pv2["selected"]]
                check("清回自动后 preview 与初始完全一致", sel2 == sel0, "first3=%s vs %s" % (sel2[:3], sel0[:3]))

                # PATCH name：去首尾空格生效；空白/非字符串 → 400；写入 _activity.jsonl
                old_name = det_clr["name"]
                new_name = (old_name + " Renamed") if len(old_name) < 40 else (old_name[:30] + " Renamed")
                r = client.patch("/api/candidates/%d" % target, json={"name": "  " + new_name + "  "})
                det_name = client.get("/api/candidates/%d" % target).json()["candidate"]
                check("PATCH name: 200 且去首尾空格后生效",
                      r.status_code == 200 and det_name["name"] == new_name,
                      "%r -> %r" % (old_name, det_name.get("name")))
                r_empty = client.patch("/api/candidates/%d" % target, json={"name": "   "})
                check("PATCH name 空白 → 400", r_empty.status_code == 400, r_empty.text[:100])
                check("PATCH name 非字符串 → 400",
                      client.patch("/api/candidates/%d" % target, json={"name": 123}).status_code == 400)
                lines = [json.loads(x) for x in (out / "_activity.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
                name_ev = [x for x in lines if x.get("type") == "candidate_updated"
                           and x.get("entity_id") == target and x.get("field") == "name"]
                prio_ev = [x for x in lines if x.get("type") == "candidate_updated"
                           and x.get("entity_id") == target and x.get("field") == "prio_override"]
                check("_activity.jsonl: PATCH name 记审计（old/new 原文）",
                      bool(name_ev) and name_ev[-1].get("new_val") == new_name
                      and name_ev[-1].get("old_val") == old_name,
                      str(name_ev[-1])[:150] if name_ev else "missing")
                check("_activity.jsonl: prio_override 变更留痕（P0 + 清空）",
                      len(prio_ev) >= 2 and any(x.get("new_val") == "P0" for x in prio_ev)
                      and any(x.get("new_val") == "" for x in prio_ev),
                      str([(x.get("old_val"), x.get("new_val")) for x in prio_ev]))
                ra = client.get("/api/activity", params={"since": "2026-12-21", "limit": 500}).json()
                check("GET /api/activity: 可取到 name 变更事件（detail 含 name）",
                      any(i.get("type") == "candidate_updated" and i.get("entity_id") == target
                          and "name:" in (i.get("detail") or "") for i in ra), "n=%d" % len(ra))
                # 与 daily_card.main() 对齐：P0 终端 → 普通 catch_all 席位 → 其余
                fake_pool = [{"id": 1, "bucket": "terminal", "prio_override": ""},
                             {"id": 2, "bucket": "terminal", "prio_override": "P0"}]
                fake_ca = [{"id": 3, "bucket": "terminal", "prio_override": ""}]
                order = [r["id"] for r in daily_card.merge_catch_all_seats(fake_pool, fake_ca)]
                check("merge_catch_all_seats: P0 终端 → catch_all 席位 → 其余",
                      order == [2, 3, 1], str(order))
                src_app = (ROOT / "workbench" / "app.py").read_text(encoding="utf-8")
                check("preview-card 选池与 main() 对齐（用 merge_catch_all_seats，不自定义排序）",
                      "daily_card.merge_catch_all_seats(term_pool, ca_seats)" in src_app
                      and "_p0_first" not in src_app)


def test_static_page_and_api_alignment():
    print("\n[M3/M4] 单页前端冒烟：GET / 200 · HTML 闭合 · JS 语法 · API 对齐")
    html = (ROOT / "workbench" / "static" / "index.html").read_text(encoding="utf-8")
    check("index.html: 存在且非空壳", len(html) > 20000, "len=%d" % len(html))
    check("index.html: 5 个 Tab 齐全", all(x in html for x in (
        "总控驾驶舱", "线索与背调池", "开发信审稿台", "获客树、渠道方法与策略配置", "销售反馈回填")))
    check("index.html: 5 个 tab 容器 + 导航",
          all(('data-tab="%s"' % t) in html and ('id="view-%s"' % t) in html
              for t in ("overview", "leads", "drafts", "tree", "feedback")))
    check("index.html: Slate & Cobalt 设计 token + 品牌内联 SVG",
          "--bg-sidebar: #0F172A" in html and "--accent: #2563EB" in html
          and 'fill="#1E293B"' in html and "--font-mono" in html)
    check("index.html: 无外部 CDN/外链资源",
          not re.search(r'(?:src|href)\s*=\s*["\']https?://', html) and "cdn." not in html.lower()
          and "@import" not in html)
    check("index.html: 纯 SVG 图表 + 无图片标签", "chartSvg" in html and "<img" not in html)

    void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
            "meta", "param", "source", "track", "wbr"}

    class _TagValidator(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.stack, self.err = [], []

        def handle_starttag(self, tag, attrs):
            if tag in void:
                return
            self.stack.append((tag, self.getpos()))

        def handle_startendtag(self, tag, attrs):
            return

        def handle_endtag(self, tag):
            if tag in void:
                return
            if not self.stack:
                self.err.append(("extra-close", tag, self.getpos()))
                return
            if self.stack[-1][0] == tag:
                self.stack.pop()
                return
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i][0] == tag:
                    self.err.append(("implicit-close", [x[0] for x in self.stack[i + 1:]], self.getpos()))
                    del self.stack[i:]
                    return
            self.err.append(("unmatched-close", tag, self.getpos()))

    v = _TagValidator()
    v.feed(html)
    check("index.html: HTML 标签全部闭合/无错配", not v.stack and not v.err,
          "unclosed=%s err=%s" % ([x[0] for x in v.stack[:3]], v.err[:2]))

    m = re.search(r"<script>(.*?)</script>", html, re.S)
    check("index.html: 内联 script 存在", bool(m))
    js = m.group(1) if m else ""
    node = shutil.which("node")
    if node:
        with tempfile.TemporaryDirectory(prefix="wb_js_") as jtmp:
            jsp = Path(jtmp) / "index_check.js"
            jsp.write_text(js, encoding="utf-8")
            p = subprocess.run([node, "--check", str(jsp)], capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
        check("index.html: JS 语法通过 node --check", p.returncode == 0, (p.stderr or "")[:200])
    else:
        check("index.html: JS 括号配对（无 node 环境）",
              js.count("{") == js.count("}") and js.count("(") == js.count(")"))

    with TestClient(wbapp.app) as client:
        r = client.get("/")
        check("GET /: 200 且 text/html", r.status_code == 200
              and "text/html" in (r.headers.get("content-type") or ""), r.headers.get("content-type"))
        check("GET /: 返回完整单页", "尖兵工作台" in r.text and 'id="nav"' in r.text)
    routes = {(tuple(sorted(r.methods - {"HEAD", "OPTIONS"})), r.path)
              for r in wbapp.app.routes if getattr(r, "methods", None) and r.path.startswith("/api")}
    expected = [("GET", "/api/overview"), ("GET", "/api/activity"), ("GET", "/api/preview-card"),
                ("GET", "/api/tree-and-sources"), ("GET", "/api/candidates"),
                ("GET", "/api/candidates/{candidate_id}"), ("PATCH", "/api/candidates/{candidate_id}"),
                ("GET", "/api/drafts"), ("PUT", "/api/drafts/{draft_id}"),
                ("POST", "/api/drafts/{draft_id}/qa"), ("POST", "/api/drafts/{draft_id}/ai-rewrite"),
                ("POST", "/api/drafts/{draft_id}/save-and-repush"), ("POST", "/api/drafts/sync-sent"),
                ("GET", "/api/mode"), ("PUT", "/api/mode"), ("GET", "/api/queue"), ("POST", "/api/queue"),
                ("DELETE", "/api/queue"), ("GET", "/api/feedback"), ("POST", "/api/feedback")]
    missing = [x for x in expected if (tuple(sorted([x[0]])), x[1]) not in routes]
    check("API 对齐: app.py 提供前端用到的全部 20 条路由", not missing, str(missing))
    needles = ["/api/overview", "/api/activity", "/api/preview-card", "/api/tree-and-sources",
               "/api/candidates", "/api/candidates/' + id", "/api/drafts", "/api/drafts?date=",
               "/api/drafts/sync-sent", "/api/drafts/' + d.id + '/qa'",
               "/api/drafts/' + d.id + '/ai-rewrite'", "/api/drafts/' + d.id + '/save-and-repush'",
               "/api/drafts/' + d.id", "/api/mode", "/api/queue", "/api/feedback"]
    miss2 = [n for n in needles if n not in html]
    check("API 对齐: index.html 调用路径与 app.py 一一对应", not miss2, str(miss2))
    check("index.html: 无直接代发 / 重置全表入口", "/send" not in html and "0.0.0.0" not in html)
    check("index.html: 显式标注只推草稿箱 + 定时窗口",
          "v1 只推草稿箱、不代发" in html and "07:00 / 08:15 / 13:00" in html)


def test_launcher_m4():
    print("\n[M4] tools/workbench.py：仅 127.0.0.1 · 只读体检 · --help")
    src = (ROOT / "tools" / "workbench.py").read_text(encoding="utf-8")
    check("launcher: HOST 固定 127.0.0.1，无 0.0.0.0 绑定",
          'HOST = "127.0.0.1"' in src and 'host="0.0.0.0"' not in src and "HOST = \"0.0.0.0\"" not in src
          and "uvicorn.run(app, host=HOST" in src)
    check("launcher: 默认端口 8787、只提供 --port", "DEFAULT_PORT = 8787" in src
          and '"--port"' in src and '"--host"' not in src)
    hp = subprocess.run([sys.executable, str(ROOT / "tools" / "workbench.py"), "--help"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace")
    check("launcher: --help exit 0 且无 --host 选项",
          hp.returncode == 0 and "--port" in (hp.stdout or "") and "--host" not in (hp.stdout or ""),
          (hp.stdout or hp.stderr or "")[:160])
    spec = importlib.util.spec_from_file_location("wb_launcher_mod", str(ROOT / "tools" / "workbench.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ok, lines = mod.startup_health()
    joined = "\n".join(lines)
    check("launcher: 只读体检通过（WAL + candidates 可读）",
          ok is True and "WAL 模式：wal" in joined and "只读体检" in joined, joined[:180])
    check("launcher: DeepSeek 状态只输出尾号/未配置",
          ("尾号" in joined) or ("未配置 DEEPSEEK_API_KEY" in joined), joined[-140:])


def main():
    print("=== 工作台 M0 + M1 回归测试（临时库） ===")
    for fn in (test_file_lock, test_wal_concurrency, test_backup_db, test_feedback_migration,
               test_missing_key, test_sku_validation_and_retry, test_price_tamper_and_retry,
               test_hook_enum_and_retry, test_hook_quota_blocks, test_sku_quota_blocks,
               test_qa_check_full_args_today_card_date, test_instruction_word_limit, test_preview_does_not_write,
               test_preview_card_readonly, test_activity_direct, test_activity_api_timeline,
               test_overview_tree_and_no_secret_leak, test_candidates_api, test_drafts_api_and_qa,
               test_ai_rewrite_api, test_save_and_repush_success, test_repush_failure_keeps_old,
               test_mode_api, test_queue_api, test_feedback_api, test_write_endpoints_log_activity,
               test_drafts_has_local_edits, test_priority_override_and_name,
               test_static_page_and_api_alignment, test_launcher_m4):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            FAILED.append("%s (exception: %r)" % (fn.__name__, e))
    print("\n汇总：%d 通过 / %d 失败" % (len(PASSED), len(FAILED)))
    if FAILED:
        for name in FAILED:
            print("  ❌ %s" % name)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
