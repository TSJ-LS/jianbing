#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
线索库（SQLite）—— 客户的唯一系统记录。

为什么用数据库而不是 xlsx：
  1. 记得住"查过但没成"的公司，避免重复搜索
  2. 记得住"已经交给销售"的公司，避免重复交付
  3. 缺的资料能挂成待补队列，后续有新渠道补上
  4. 去重靠 domain 唯一约束，不靠人眼看

用法：
  python tools/leaddb.py init                    建库
  python tools/leaddb.py import                  从台账 xlsx + 客户卡导入
  python tools/leaddb.py check --domain xx.com   查重（写库前必跑）
  python tools/leaddb.py add --company "X" --domain x.com --country 德国 ...
  python tools/leaddb.py deliver --id 12 --to 销售A
  python tools/leaddb.py ready                   列出可交付的
  python tools/leaddb.py gaps                    列出待补的
  python tools/leaddb.py report                  完整度统计
  python tools/leaddb.py log --company "X" --outcome rejected --reason "不是目标客户"
"""
import argparse
import datetime as dt
import pathlib
import re
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索/leads.db"

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS leads (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  company          TEXT NOT NULL,
  company_norm     TEXT NOT NULL,          -- 归一化名称，去重用
  domain           TEXT,                   -- 主去重键
  country          TEXT,
  industry         TEXT,
  role             TEXT,                   -- 品牌方/分销商/整机厂/零售电商/方案商
  priority         TEXT,                   -- P1..P5/不做/待定
  pain_tag         TEXT,
  value_pref       TEXT,
  company_size     TEXT,
  doc_status       TEXT,                   -- 未做/基础/全维
  source           TEXT,                   -- 发现渠道
  stage            TEXT DEFAULT 'draft',   -- draft/ready/delivered/closed/rejected
  -- 联系人（主联系人，多人另存 contacts 表）
  contact_name     TEXT,
  contact_title    TEXT,
  contact_email    TEXT,
  email_status     TEXT,                   -- 未验证/已验证/无效
  -- 交付用的叙述字段
  background       TEXT,                   -- 这公司做什么
  pain_evidence    TEXT,                   -- 他缺什么
  existing_supplier TEXT,                  -- 现有供应商/已锁定
  hook             TEXT,                   -- 建议切入点
  cautions         TEXT,                   -- 注意事项
  -- 质量与追踪
  missing          TEXT,                   -- 待补字段，逗号分隔
  completeness     INTEGER DEFAULT 0,      -- 0-100
  notes            TEXT,
  first_seen       TEXT,
  updated_at       TEXT,
  UNIQUE(domain)
);

CREATE TABLE IF NOT EXISTS contacts (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  lead_id   INTEGER NOT NULL REFERENCES leads(id),
  name      TEXT,
  title     TEXT,
  email     TEXT,
  source    TEXT,
  verified  TEXT
);

CREATE TABLE IF NOT EXISTS deliveries (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  lead_id     INTEGER NOT NULL REFERENCES leads(id),
  delivered_to TEXT,
  delivered_on TEXT,
  card_version TEXT,
  note        TEXT
);

-- 查过但没入库/不符合的，防止重复搜索
CREATE TABLE IF NOT EXISTS search_log (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  query        TEXT,
  company_guess TEXT,
  domain_guess TEXT,
  outcome      TEXT,   -- added/rejected/duplicate/dead_end
  reason       TEXT,
  searched_on  TEXT
);

CREATE INDEX IF NOT EXISTS idx_leads_norm  ON leads(company_norm);
CREATE INDEX IF NOT EXISTS idx_leads_stage ON leads(stage);
CREATE INDEX IF NOT EXISTS idx_search_norm ON search_log(domain_guess);

-- 可交付视图：阶段 ready + 有邮箱 + 完整度够
CREATE VIEW IF NOT EXISTS v_ready AS
  SELECT * FROM leads
  WHERE stage = 'ready' AND contact_email IS NOT NULL AND contact_email <> ''
  ORDER BY CASE priority WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 WHEN 'P3' THEN 3
                         WHEN 'P4' THEN 4 WHEN 'P5' THEN 5 ELSE 9 END, company;

CREATE VIEW IF NOT EXISTS v_gaps AS
  SELECT id, company, priority, missing, completeness
  FROM leads WHERE missing IS NOT NULL AND missing <> '' ORDER BY completeness ASC;
"""

# 完整度评分：交付前要求 >= 85
WEIGHTS = [
    ("company", 10), ("domain", 10), ("country", 10), ("background", 20),
    ("pain_tag", 10), ("contact_email", 20), ("contact_name", 10),
    ("existing_supplier", 10),
]
REQUIRED_FOR_READY = {"company", "domain", "country", "background", "pain_tag", "contact_email"}


def norm(s):
    if not s:
        return ""
    s = str(s).lower()
    s = re.sub(r"(gmbh|ag|ug|ltd|limited|inc|s\.r\.l|srl|bv|nv|ab|oy|corp|corporation|co\.?|company|"
               r"technologies|technology|robotics|robot|systems|holding|group|international)", "", s)
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", s)


def score(row):
    total = sum(w for f, w in WEIGHTS if (row.get(f) or "").strip())
    missing = [f for f, _ in WEIGHTS if not (row.get(f) or "").strip()]
    return total, missing


def connect():
    # 支持 LEADS_DB 环境变量指向别的库（演练 / 备份对比用）
    import os
    db_path = pathlib.Path(os.environ.get("LEADS_DB", str(DB)))
    if not db_path.exists():
        raise SystemExit("数据库不存在：" + str(db_path))
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    return con


# ---------------- 命令 ----------------
def cmd_init(args):
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB, timeout=30)
    con.executescript(SCHEMA)
    con.commit()
    print(f"[OK] 建库：{DB}")
    print("     表：leads / contacts / deliveries / search_log")
    print("     视图：v_ready（可交付）/ v_gaps（待补）")


def cmd_import(args):
    from openpyxl import load_workbook
    ledger_path = ROOT / "02-线索/线索台账.xlsx"
    cards = sorted((ROOT / "02-线索").glob("交销售-客户卡-v*.xlsx"))
    card_path = cards[-1] if cards else None

    # 读台账
    wb = load_workbook(ledger_path)
    ws = wb["线索主表"]
    hdr = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
    ix = {h: i + 1 for i, h in enumerate(hdr)}
    led = []
    for r in range(3, ws.max_row + 1):
        co = ws.cell(row=r, column=ix["company"]).value
        if not co:
            continue
        led.append({k: ws.cell(row=r, column=v).value for k, v in ix.items()})

    # 读客户卡（叙述字段在这里）
    card = {}
    if card_path:
        wb2 = load_workbook(card_path)
        sh = wb2["客户卡-交销售"] if "客户卡-交销售" in wb2.sheetnames else wb2.active
        hr = next((r for r in range(1, 12) if sh.cell(row=r, column=3).value == "公司"), None)
        if hr:
            ch = {sh.cell(row=hr, column=c).value: c for c in range(1, sh.max_column + 1)}
            for r in range(hr + 1, sh.max_row + 1):
                co = sh.cell(row=r, column=ch["公司"]).value
                if co:
                    card[co] = {k: sh.cell(row=r, column=v).value for k, v in ch.items() if k}

    con = connect()
    now = dt.datetime.now().isoformat(timespec="seconds")
    ins = dup = 0
    for L in led:
        co = L["company"]
        C = card.get(co, {})
        row = {
            "company": co,
            "company_norm": norm(co),
            "domain": (L.get("domain") or "").strip() or None,
            "country": L.get("country"),
            "industry": L.get("industry"),
            "role": L.get("role"),
            "priority": L.get("priority"),
            "pain_tag": L.get("pain_tag"),
            "value_pref": L.get("value_pref"),
            "company_size": L.get("company_size"),
            "doc_status": L.get("doc_status"),
            "source": L.get("source"),
            "contact_name": L.get("contact_name"),
            "contact_title": C.get("职位") or L.get("contact_title"),
            "contact_email": L.get("contact_email"),
            "email_status": L.get("email_status"),
            "background": C.get("这家公司是做什么的"),
            "pain_evidence": C.get("他缺什么（痛点/机会）"),
            "existing_supplier": C.get("现有供应商 / 已锁定"),
            "hook": C.get("建议切入点"),
            "cautions": C.get("注意事项"),
            "notes": L.get("notes"),
            "first_seen": now,
            "updated_at": now,
        }
        total, missing = score(row)
        row["completeness"] = total
        row["missing"] = ",".join(missing)
        ok = total >= 85 and all((row.get(f) or "").strip() for f in REQUIRED_FOR_READY)
        row["stage"] = "ready" if ok else "draft"
        if row["priority"] == "不做":
            row["stage"] = "rejected"
        cols = ",".join(row.keys())
        ph = ",".join("?" * len(row))
        try:
            con.execute(f"INSERT INTO leads ({cols}) VALUES ({ph})", list(row.values()))
            ins += 1
        except sqlite3.IntegrityError:
            dup += 1
    con.commit()
    print(f"[OK] 导入完成：新增 {ins} 条，跳过重复 {dup} 条")
    cmd_report(args)


def cmd_rescore(args):
    """重算完整度与 stage（含从 contacts 子表回填联系字段）

    为什么要它：新模型把联系人放 contacts 子表，而评分看的是 leads.contact_email。
    直接改 SQL 补联系人时，完整度和 stage 不会自动更新，永远升不到 ready。
    """
    con = connect()
    rows = con.execute("SELECT * FROM leads").fetchall()
    promoted, refreshed = [], 0
    for r in rows:
        d = dict(r)
        # 从 contacts 回填：优先具名个人邮箱，其次任意公司邮箱
        c = con.execute("""SELECT name, email FROM contacts
                           WHERE lead_id=? AND email<>'' AND name NOT LIKE '（%'
                           ORDER BY COALESCE(contact_rank, 7) LIMIT 1""", (r["id"],)).fetchone()
        if c:
            d["contact_name"] = (d.get("contact_name") or "").strip() or c["name"]
            d["contact_email"] = (d.get("contact_email") or "").strip() or c["email"]
        elif not (d.get("contact_email") or "").strip():
            ce = con.execute("""SELECT email FROM contacts WHERE lead_id=? AND email<>''
                                ORDER BY COALESCE(contact_rank, 7) LIMIT 1""", (r["id"],)).fetchone()
            if ce:
                d["contact_email"] = ce["email"]
        total, missing = score(d)
        ok = total >= 85 and all((d.get(f) or "").strip() for f in REQUIRED_FOR_READY)
        old_stage, old_score = r["stage"], r["completeness"]
        # 只升不降：已 ready / rejected / delivered 的不因重算被踢下去
        new_stage = "ready" if (ok and old_stage == "draft") else old_stage
        con.execute("""UPDATE leads SET completeness=?, missing=?, stage=?,
                       contact_name=?, contact_email=? WHERE id=?""",
                    (total, ",".join(missing), new_stage,
                     d.get("contact_name"), d.get("contact_email"), r["id"]))
        if new_stage != old_stage:
            promoted.append((r["company"], old_stage, new_stage, old_score, total))
        refreshed += 1
    con.commit()
    print(f"[OK] 重算 {refreshed} 条")
    for co, os_, ns, sc0, sc1 in promoted:
        print(f"  ↑ {co[:26]:<28}{os_} → {ns}   完整度 {sc0} → {sc1}")
    if not promoted:
        print("  （没有可升级的条目）")


def cmd_check(args):
    con = connect()
    hits = []
    if args.domain:
        d = args.domain.strip().lower().removeprefix("www.")
        hits += con.execute("SELECT id,company,domain,stage FROM leads WHERE lower(domain) LIKE ?",
                            (f"%{d}%",)).fetchall()
        hits += con.execute("SELECT id,query,outcome,reason FROM search_log WHERE lower(domain_guess) LIKE ?",
                            (f"%{d}%",)).fetchall()
    if args.company:
        n = norm(args.company)
        hits += con.execute("SELECT id,company,domain,stage FROM leads WHERE company_norm LIKE ?",
                            (f"%{n}%",)).fetchall()
    if not hits:
        print("未命中 —— 可以入库 ✅")
        return 0
    print(f"命中 {len(hits)} 条（先确认是不是同一个客户）：")
    for h in hits:
        print("  ", dict(h))
    return 1


def cmd_add(args):
    con = connect()
    if args.domain:
        d = args.domain.strip().lower().removeprefix("www.")
        got = con.execute("SELECT id,company FROM leads WHERE lower(domain)=?", (d,)).fetchone()
        if got:
            print(f"[跳过] 域名已存在：{got['company']} (id={got['id']})")
            return 1
    row = {k: getattr(args, k, None) for k in
           ("company", "domain", "country", "industry", "role", "priority", "pain_tag",
            "value_pref", "company_size", "doc_status", "source", "contact_name",
            "contact_title", "contact_email", "email_status", "background",
            "pain_evidence", "existing_supplier", "hook", "cautions", "notes")}
    row["company_norm"] = norm(row["company"])
    now = dt.datetime.now().isoformat(timespec="seconds")
    row["first_seen"] = row["updated_at"] = now
    total, missing = score(row)
    row["completeness"] = total
    row["missing"] = ",".join(missing)
    ok = total >= 85 and all((row.get(f) or "").strip() for f in REQUIRED_FOR_READY)
    row["stage"] = "ready" if ok else "draft"
    cols = ",".join(row.keys())
    ph = ",".join("?" * len(row))
    cur = con.execute(f"INSERT INTO leads ({cols}) VALUES ({ph})", list(row.values()))
    con.commit()
    print(f"[OK] 已入库 id={cur.lastrowid}  stage={row['stage']}  完整度={total}")
    if missing:
        print("     待补：", ", ".join(missing))


def cmd_deliver(args):
    con = connect()
    rows = con.execute("SELECT id,company,contact_email,stage FROM leads WHERE id IN (%s)"
                       % ",".join("?" * len(args.id)), args.id).fetchall()
    for r in rows:
        if not r["contact_email"]:
            print(f"[拒绝] {r['company']} 没有邮箱，不能交付")
            continue
        con.execute("INSERT INTO deliveries (lead_id,delivered_to,delivered_on,card_version,note) "
                    "VALUES (?,?,?,?,?)",
                    (r["id"], args.to, dt.date.today().isoformat(), args.version or "", args.note or ""))
        con.execute("UPDATE leads SET stage='delivered', updated_at=? WHERE id=?",
                    (dt.datetime.now().isoformat(timespec="seconds"), r["id"]))
        print(f"[OK] 已记录交付：{r['company']} → {args.to}")
    con.commit()


def cmd_ready(args):
    con = connect()
    rows = con.execute("SELECT id,priority,company,country,contact_email,completeness FROM v_ready").fetchall()
    print(f"可交付 {len(rows)} 家：")
    for r in rows:
        print(f"  {r['id']:>3}  {r['priority']:<4}{r['company'][:28]:<30}{r['country'] or '':<6}"
              f"{r['contact_email'] or '':<32}{r['completeness']}")


def cmd_gaps(args):
    con = connect()
    rows = con.execute("SELECT * FROM v_gaps").fetchall()
    print(f"待补 {len(rows)} 家：")
    for r in rows:
        print(f"  {r['id']:>3}  {r['priority'] or '':<4}{r['company'][:26]:<28}"
              f"完整度 {r['completeness']:>3}  缺：{r['missing']}")


def cmd_log(args):
    con = connect()
    con.execute("INSERT INTO search_log (query,company_guess,domain_guess,outcome,reason,searched_on) "
                "VALUES (?,?,?,?,?,?)",
                (args.company or "", args.company or "", (args.domain or "").lower(),
                 args.outcome, args.reason or "", dt.date.today().isoformat()))
    con.commit()
    print("[OK] 已记录搜索：" + f"{args.company} → {args.outcome}")


def cmd_channels(args):
    con = connect()
    kinds = [args.kind] if args.kind else ["发现渠道", "补全方法", "判断方法"]
    for kind in kinds:
        rows = con.execute("SELECT * FROM channels WHERE kind=? ORDER BY id", (kind,)).fetchall()
        print(f"\n【{kind}】{len(rows)} 条")
        for r in rows:
            print(f"  {r['id']:<7}{r['name']:<18}{r['status'] or '':<14}{r['output'] or '':<10}"
                  f"{r['owner'] or ''}")
            if args.verbose and r["pitfall"] and r["pitfall"] != "—":
                print(f"         坑：{r['pitfall']}")
    return 0


def build_hook(r):
    """有岗位分版就用三段；否则用原来的单段 hook"""
    pro = (r["hook_procurement"] or "").strip()
    eng = (r["hook_engineering"] or "").strip()
    qua = (r["hook_quality"] or "").strip()
    if not (pro or eng or qua):
        return r["hook"]
    parts = []
    if pro: parts.append("【采购 / 供应链】" + chr(10) + pro)
    if eng: parts.append("【工程 / 技术】" + chr(10) + eng)
    if qua: parts.append("【质量 / 合规】" + chr(10) + qua)
    return (chr(10) + chr(10)).join(parts)


def _strip_md(t):
    """剥掉 Markdown 残留 **...**（Excel 里不渲染，属导出脏数据）"""
    if not isinstance(t, str):
        return t
    return re.sub(r"\*\*", "", t)


def _strip_wild(t):
    """卡上不出现「通配」字样（唐先生要求），库里保留 email_status='catch_all'。
    把技术术语换成销售看得懂的说法，同时保持句子通顺。"""
    if not isinstance(t, str) or "通配" not in t:
        return t
    for a, b in (
        ("域名是通配收信（Google Workspace），个人邮箱无法验证，发出去能到但不保证进本人信箱。",
         "个人邮箱无法逐个验证，发出去能到但不保证进本人信箱。"),
        ("域名通配收信（Google Workspace），个人邮箱无法验证。", "个人邮箱无法逐个验证。"),
        ("通配域·格式推断（域名收下所有地址，能投递但不保证本人收件箱）", "个人邮箱不保证本人查收"),
        ("通配域，个人邮箱不保证本人收。", "个人邮箱不保证本人查收。"),
        ("通配域个人邮箱不保证本人收", "个人邮箱不保证本人查收"),
        ("通配域，个人邮箱不保证本人收", "个人邮箱不保证本人查收"),
        ("（域名通配收信）", ""),
        ("通配域", ""),
        ("通配", ""),
    ):
        t = t.replace(a, b)
    for a in ("；；", "，，", "。。", "；。", "，。"):
        while a in t:
            t = t.replace(a, a[0])
    return t.strip()


def cmd_export(args):
    """从数据库生成客户卡（交付物）。数据库是源，客户卡是产物。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    con = connect()
    prios = ("'P1','P2','P3','P4','P5'") if args.all_priorities else ("'P1','P2','P3','P4'")
    batch = getattr(args, "batch", None)
    extra, params = ("", [])
    if batch:
        extra, params = (" AND batch = ?", [batch])
    rows = con.execute(f"SELECT * FROM leads WHERE stage='ready' AND priority IN ({prios}){extra} "
                       "ORDER BY CASE priority WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 WHEN 'P3' THEN 3 "
                       "WHEN 'P4' THEN 4 WHEN 'P5' THEN 5 ELSE 9 END, company", params).fetchall()
    # 分区：send_part='待补渠道'（全邮箱拒收 / 品类不匹配）不进主发列表，单独一张表
    rows_park = [r for r in rows if (r["send_part"] if "send_part" in r.keys() else None) == "待补渠道"]
    rows = [r for r in rows if (r["send_part"] if "send_part" in r.keys() else None) != "待补渠道"]
    out = pathlib.Path(args.out) if args.out else ROOT / "02-线索/交销售-客户卡.xlsx"

    wb = Workbook(); sh = wb.active; sh.title = "客户卡-交销售"
    sh.cell(row=1, column=1, value=f"舵机获客 · 客户卡（{dt.date.today().isoformat()}）").font = Font(bold=True, size=14)
    sh.cell(row=2, column=1, value=
      "用法：P1–P3 主推（机器人终端）；P4 分销商；P5 RC 航道备用。"
      "「破冰句」可直接复制成邮件第一段（分采购/工程/质量三段，按收件人选段）；「现有供应商」看是否已被锁定；"
      "「注意事项」的付款条件先看。 | "
      "⚠️ 采购量、采购周期这两项没挖到（欧洲数据源拿不到），联系时顺口问："
      "「你们现在这条线用的哪家？」「一年大概走多少台这个型号？」「多久补一次货？」").font = Font(size=9, italic=True, color="8792A2")
    sh.cell(row=2, column=1).alignment = Alignment(wrap_text=True, vertical="top")
    sh.row_dimensions[2].height = 32

    # ---- 联系人：只留一个「收件人」列，多行显示 ----
    contacts = {}
    for r in con.execute("""SELECT c.* FROM contacts c JOIN leads l ON l.id=c.lead_id
                            ORDER BY c.lead_id, COALESCE(c.contact_rank, 7), c.id"""):
        contacts.setdefault(r["lead_id"], []).append(r)

    def fmt_recipients(cl, segs=frozenset()):
        """返回 (收件人单元格, 无邮箱人员说明)
        收件人：公司邮箱行=纯地址；有邮箱的人=（职位）姓名：邮箱 → 用【X】段
        无邮箱的人：不进收件人，交给「这家公司是做什么的」列当背景
        segs：这家公司实际有哪几段破冰句（采购/工程/质量），用于给销售标注该抄哪段
        """
        SEG_MAP = {"采购供应链": "采购", "商务市场": "采购", "高管": "采购",
                   "运营生产": "质量", "质量合规": "质量",
                   "硬件工程": "工程", "软件算法": "工程"}
        boxes, people, others = [], [], []
        for c in cl:
            name = (c["name"] or "").strip()
            mail = (c["email"] or "").strip()
            if name.startswith("（"):          # 公司邮箱（（通用邮箱…）/（媒体联络））
                if mail:
                    flag = ""
                    if str(c["email_status"] or "") == "blocked":
                        flag = " ⚠️拒收"
                    boxes.append(f"{mail} 【公司邮箱】{flag}")
                continue
            title = (c["title"] or "").split("｜")[0].strip()   # 只留岗位，竖线后的背景说明不进这列
            if mail:
                flag = ""
                if str(c["email_status"] or "") == "catch_all":
                    flag = ""          # 通配域只在库里标记，卡上不显示
                elif "推断" in str(c["verified"] or "") or "未验证" in str(c["verified"] or ""):
                    flag = " ⚠️未验证"
                elif str(c["email_status"] or "") == "blocked":
                    flag = " ⚠️拒收"
                # 名字为空时不拼标签——否则卡上出现「info@x.com 【名字：】」
                nm = (name or "").strip()
                if not nm:
                    idtag = ""
                elif title:
                    idtag = f" 【名字：{nm}；职位：{title}】"
                else:
                    idtag = f" 【名字：{nm}】"
                people.append(f"{mail}{idtag}{flag}")
            else:
                line = f"{name}（{title}）" if title else name
                li = (c["linkedin"] or "").strip()
                if li:
                    if "/in/" in li:
                        slug = li.rstrip("/").split("/in/")[-1]
                        line += chr(10) + "    领英档案：linkedin.com/in/" + slug
                    else:
                        import urllib.parse as _up
                        kw = _up.unquote(li.split("keywords=")[-1])
                        line += chr(10) + "    领英搜索：" + kw
                others.append(line)
        rec = (chr(10) + chr(10)).join(people + boxes)   # 决策人优先，公司邮箱垫底；条目间空一行
        extra = ""
        if others:
            extra = "关键人员（无公开邮箱，走领英触达）：" + chr(10) + chr(10).join(others)
        return rec, extra

    HDRS = ["#", "优先级", "公司", "国家", "网站", "公司规模", "邮箱",
            "这家公司是做什么的", "他缺什么（痛点/机会）", "现有供应商 / 已锁定",
            "破冰句（可直接复制）", "时机（为什么是现在）", "注意事项"]
    W = [4, 7, 24, 7, 20, 8, 54, 50, 40, 32, 40, 38, 42]
    NC = len(HDRS)
    sh.merge_cells(start_row=2, start_column=1, end_row=2, end_column=NC)

    hf = PatternFill("solid", fgColor="101820"); hfont = Font(color="FFFFFF", bold=True, size=10)
    th = Side(style="thin", color="DDE3E8"); bd = Border(left=th, right=th, top=th, bottom=th)
    for i, h in enumerate(HDRS, start=1):
        c = sh.cell(row=4, column=i, value=h); c.fill = hf; c.font = hfont; c.border = bd
        c.alignment = Alignment(vertical="center", horizontal="center", wrap_text=True)
        sh.column_dimensions[get_column_letter(i)].width = W[i - 1]
    sh.row_dimensions[4].height = 34

    COLOR = {"P1": "FDECEA", "P2": "FFF4E5", "P3": "EAF4FF", "P4": "F4F6F8", "P5": "F0F0F0", "不做": "EDEDED"}
    tail_keys = ["background", "pain_evidence", "existing_supplier", "hook", "timing", "cautions"]
    for i, r in enumerate(rows, start=1):
        rr = 4 + i
        cl = contacts.get(r["id"], [])
        segs = set()
        if (r["hook_procurement"] or "").strip(): segs.add("采购")
        if (r["hook_engineering"] or "").strip(): segs.add("工程")
        if (r["hook_quality"] or "").strip(): segs.add("质量")
        rec, extra = fmt_recipients(cl, segs)
        rec = rec or "—"
        bg = (r["background"] or "").strip()
        wn = (r["web_note"] or "").strip()
        if wn:
            bg = (bg + chr(10) + "【网站】" + wn) if bg else "【网站】" + wn
        if extra:
            # 背景里已经写过的人不重复列（MYBOTSHOP 的 Daniel Kottlarz 就撞过）
            kept = [ln for ln in extra.split(chr(10))[1:]
                    if ln.strip() and ln.split("（")[0].strip() not in bg]
            if kept:
                extra = extra.split(chr(10))[0] + chr(10) + chr(10).join(kept)
            else:
                extra = ""
            if extra:
                bg = (bg + chr(10) + chr(10) + extra).strip() if bg else extra
        hook_txt = build_hook(r)
        vals = [i, r["priority"], r["company"], r["country"], r["domain"], r["company_size"], rec,
                bg, r["pain_evidence"], r["existing_supplier"], hook_txt,
                r["timing"] if "timing" in r.keys() else "", r["cautions"]]
        # 「通配域」是内部术语，唐先生要求卡上不出现；库里保留（email_status='catch_all'）
        vals = [_strip_md(_strip_wild(v)) for v in vals]

        fill = PatternFill("solid", fgColor=COLOR.get(r["priority"], "FFFFFF"))
        for c2, v in enumerate(vals, start=1):
            cell = sh.cell(row=rr, column=c2, value=v)
            cell.border = bd
            cell.alignment = Alignment(vertical="top", wrap_text=True,
                                       horizontal="center" if c2 in (1, 2, 4, 6, NC) else "left")
            if c2 == 5 and v:       # 网站列转可点超链接
                url = str(v) if str(v).startswith("http") else "https://" + str(v)
                cell.value = str(v)
                cell.hyperlink = url
                cell.font = Font(color="0563C1", underline="single", size=10)
            if c2 == 2:            # 只有「优先级」上色；公司和邮箱保持白底
                cell.fill = fill
            elif c2 in (3, 7):
                cell.fill = PatternFill("solid", fgColor="FFFFFF")
        if cl and any("未验证" in str(x["verified"] or "") for x in cl):
            pass   # 保留标记位：未验证邮箱在下方文字里带 ⚠️

        def dwidth(t):
            """中文按 2 个字符宽算"""
            return sum(2 if ord(ch) > 127 else 1 for ch in str(t or ""))

        def nlines(text, col_w):
            return sum(max(1, -(-dwidth(seg) // col_w)) for seg in str(text or "").split(chr(10)))

        need = max(nlines(rec, 50), nlines(bg, 46),
                   nlines(r["pain_evidence"], 38), nlines(hook_txt, 38),
                   nlines(r.get("timing") if hasattr(r,"get") else "", 36),
                   nlines(r["cautions"], 40), nlines(r["existing_supplier"], 30))
        sh.row_dimensions[rr].height = min(260, max(58, need * 14 + 6))
    sh.freeze_panes = "D5"
    sh.auto_filter.ref = f"A4:{get_column_letter(NC)}{4+len(rows)}"

    # ---- 第二张表：待补渠道（全邮箱拒收 / 品类不匹配，不可直发）----
    if rows_park:
        sp = wb.create_sheet("待补渠道-不可直发")
        sp.cell(row=1, column=1, value="⚠️ 待补渠道：以下公司的邮箱全部不可直发，不要放进群发批次").font = Font(bold=True, size=13, color="C00000")
        sp.cell(row=2, column=1, value=(
            "为什么单列：批处理群发会集中产生硬退信，拉低发件域名信誉。"
            "这些公司请走「替换渠道」列的方式触达，或在换到可靠联系人后再挪回主表。")).font = Font(size=9, italic=True, color="8792A2")
        sp.cell(row=2, column=1).alignment = Alignment(wrap_text=True, vertical="top")
        sp.row_dimensions[2].height = 30

        PH = ["#", "优先级", "公司", "国家", "网站", "现有邮箱（不可直发）",
              "具名联系人（含领英）", "为什么不能直发", "建议替代渠道", "备注"]
        PW = [4, 7, 24, 7, 20, 34, 40, 34, 30, 40]
        for i, h in enumerate(PH, start=1):
            c = sp.cell(row=4, column=i, value=h); c.fill = hf; c.font = hfont; c.border = bd
            c.alignment = Alignment(vertical="center", horizontal="center", wrap_text=True)
            sp.column_dimensions[get_column_letter(i)].width = PW[i - 1]
        sp.row_dimensions[4].height = 30

        ALT = {"Lextronic": "销售用自有企业邮箱试发（对方按 IP 拒，非地址错）",
               "MCHobby": "销售用自有企业邮箱试发；或领英联系 Françoise Charlier",
               "Robot Italy": "官网表单 / 领英；对方 25 端口不可达",
               "Watterott electronic": "建议暂不开发（品类不匹配且不达）"}
        for i, r in enumerate(rows_park, start=1):
            rr = 4 + i
            cl = contacts.get(r["id"], [])
            mails = chr(10).join((c["email"] or "") for c in cl if (c["email"] or "").strip())
            why = _strip_md(_strip_wild(r["cautions"] or ""))
            rt = "Watterott electronic" if "Watterott" in (r["company"] or "") else (r["company"] or "")
            # 具名联系人 + 领英（全拒收的公司没有可发邮箱，人只能走领英）
            ppl = []
            li_urls = []
            for c in cl:
                nm = (c["name"] or "").strip()
                if not nm or nm.startswith("（"):
                    continue
                ttl = (c["title"] or "").split("｜")[0].strip()
                li = (c["linkedin"] or "").strip()
                line = f"{nm}（{ttl}）" if ttl else nm
                if li:
                    if "/in/" in li:
                        line += chr(10) + "  领英档案：linkedin.com/in/" + li.rstrip("/").split("/in/")[-1]
                        li_urls.append(li)
                    else:
                        # 关键词要解码，否则卡上是 Stephan%20Watterott...，销售读不懂
                        import urllib.parse as _up
                        kw = _up.unquote(li.split("keywords=")[-1]) if "keywords=" in li else li
                        line += chr(10) + "  领英检索：" + kw
                        li_urls.append(li)
                ppl.append(line)
            vals2 = [i, r["priority"], r["company"], r["country"], r["domain"],
                     mails, (chr(10)+chr(10)).join(ppl) or "—",
                     why, ALT.get(rt, "官网表单 / 领英"), _strip_md(r["background"] or "")]
            for c2, v in enumerate(vals2, start=1):
                cell = sp.cell(row=rr, column=c2, value=v)
                cell.border = bd
                cell.alignment = Alignment(vertical="top", wrap_text=True,
                                           horizontal="center" if c2 in (1, 2, 4) else "left")
                if c2 == 5 and v:
                    url = str(v) if str(v).startswith("http") else "https://" + str(v)
                    cell.value = str(v); cell.hyperlink = url
                    cell.font = Font(color="0563C1", underline="single", size=10)
                if c2 == 7 and li_urls:
                    cell.hyperlink = li_urls[0]
                    cell.font = Font(color="0563C1", underline="single", size=10)
            sp.row_dimensions[rr].height = 120
        sp.freeze_panes = "D5"

    wb.save(out)
    park_note = f"；另有 {len(rows_park)} 家在「待补渠道」表（不可直发）" if rows_park else ""
    print(f"[OK] 已从数据库生成客户卡：{out.name}（主发 {len(rows)} 家{park_note}）")
    return 0


def cmd_report(args=None):
    con = connect()
    print("\n职位分布：")
    for r in con.execute("SELECT stage, COUNT(*) n FROM leads GROUP BY stage ORDER BY n DESC"):
        print(f"  {r['stage']:<12}{r['n']}")
    print("\n按优先级：")
    for r in con.execute("SELECT priority, COUNT(*) n, AVG(completeness) avg_c FROM leads "
                         "GROUP BY priority ORDER BY priority"):
        print(f"  {r['priority'] or '?':<6}{r['n']:>3} 家   平均完整度 {r['avg_c']:.0f}")
    n = con.execute("SELECT COUNT(*) n FROM leads").fetchone()["n"]
    nm = con.execute("SELECT COUNT(*) n FROM leads WHERE contact_email IS NULL OR contact_email=''").fetchone()["n"]
    nd = con.execute("SELECT COUNT(*) n FROM deliveries").fetchone()["n"]
    ns = con.execute("SELECT COUNT(*) n FROM search_log").fetchone()["n"]
    print(f"\n合计 {n} 家 ｜ 无邮箱 {nm} ｜ 已交付记录 {nd} ｜ 搜索留痕 {ns}")


def main():
    ap = argparse.ArgumentParser(description="线索库")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(fn=cmd_init)
    sub.add_parser("import").set_defaults(fn=cmd_import)
    sub.add_parser("report").set_defaults(fn=cmd_report)
    sub.add_parser("ready").set_defaults(fn=cmd_ready)
    sub.add_parser("gaps").set_defaults(fn=cmd_gaps)
    sub.add_parser("rescore").set_defaults(fn=cmd_rescore)
    p = sub.add_parser("channels")
    p.add_argument("--kind", choices=["发现渠道", "补全方法", "判断方法"])
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(fn=cmd_channels)

    p = sub.add_parser("export"); p.add_argument("--out"); p.add_argument("--batch"); p.add_argument("--all-priorities", dest="all_priorities", action="store_true"); p.set_defaults(fn=cmd_export)

    p = sub.add_parser("check"); p.add_argument("--domain"); p.add_argument("--company"); p.set_defaults(fn=cmd_check)
    p = sub.add_parser("add")
    for f in ("company", "domain", "country", "industry", "role", "priority", "pain_tag",
              "value_pref", "company_size", "doc_status", "source", "contact_name",
              "contact_title", "contact_email", "email_status", "background",
              "pain_evidence", "existing_supplier", "hook", "cautions", "notes"):
        p.add_argument("--" + f.replace("_", "-"), dest=f)
    p.set_defaults(fn=cmd_add)
    p = sub.add_parser("deliver")
    p.add_argument("--id", nargs="+", type=int, required=True)
    p.add_argument("--to", required=True)
    p.add_argument("--version"); p.add_argument("--note")
    p.set_defaults(fn=cmd_deliver)
    p = sub.add_parser("log")
    p.add_argument("--company"); p.add_argument("--domain")
    p.add_argument("--outcome", required=True, choices=["added", "rejected", "duplicate", "dead_end"])
    p.add_argument("--reason")
    p.set_defaults(fn=cmd_log)

    args = ap.parse_args()
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
