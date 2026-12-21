#!/usr/bin/env python
"""反馈回路：把销售的触达结果并回数据库

用法：
    python tools/feedback.py template               # 生成回填表给销售
    python tools/feedback.py template --out x.xlsx
    python tools/feedback.py import 回填表.xlsx      # 导入销售填好的结果
    python tools/feedback.py import x.xlsx --dry-run # 只看会改什么，不落库
    python tools/feedback.py report                 # 反馈统计（退信率/回复率）

设计原则：
- 退信是最便宜的真值标注，比 SMTP 验证还准 —— 必须回流
- 转介绍拿到的联系人质量最高（对方主动给的）—— 必须回流
- 明确拒绝/退订要能一键拉黑，不能再发
"""
import argparse
import datetime as dt
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "02-线索/leads.db"

RESULTS = ["未发送", "已发-待回", "退信", "回复-有兴趣", "回复-暂不需要",
           "转介绍", "明确拒绝", "停止联系"]


def connect(db=None):
    con = sqlite3.connect(pathlib.Path(db) if db else DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def ensure_schema(con):
    cols_c = {r[1] for r in con.execute("PRAGMA table_info(contacts)")}
    for c, t in (("outreach_status", "TEXT"), ("last_sent_at", "TEXT"),
                 ("bounce_count", "INTEGER DEFAULT 0"), ("reply_note", "TEXT")):
        if c not in cols_c:
            con.execute(f"ALTER TABLE contacts ADD COLUMN {c} {t}")
    cols_l = {r[1] for r in con.execute("PRAGMA table_info(leads)")}
    for c, t in (("last_contacted_at", "TEXT"), ("reply_count", "INTEGER DEFAULT 0"),
                 ("bounce_count", "INTEGER DEFAULT 0"), ("last_reply_note", "TEXT")):
        if c not in cols_l:
            con.execute(f"ALTER TABLE leads ADD COLUMN {c} {t}")
    con.execute("""CREATE TABLE IF NOT EXISTS feedback (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_id INTEGER, contact_id INTEGER,
        company TEXT, person TEXT, email TEXT,
        result TEXT, note TEXT,
        refer_name TEXT, refer_email TEXT,
        logged_at TEXT)""")
    con.commit()


# ---------------- 生成回填表 ----------------
def cmd_template(args):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    con = connect()
    rows = con.execute("""
        SELECT l.id AS lead_id, l.company, l.priority, l.country,
               c.id AS contact_id, c.name, c.email
        FROM leads l JOIN contacts c ON c.lead_id = l.id
        WHERE l.stage = 'ready' AND l.priority IN ('P1','P2','P3','P4') AND c.email <> ''
        ORDER BY CASE l.priority WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 WHEN 'P3' THEN 3 ELSE 4 END,
                 l.company, c.id
    """).fetchall()
    con.close()

    wb = Workbook(); sh = wb.active; sh.title = "回填表"
    sh.cell(row=1, column=1, value=f"客户触达记录 · 回填表（{dt.date.today().isoformat()}）").font = Font(bold=True, size=13)
    sh.cell(row=2, column=1, value=
            "用法：发完信把「结果」列选一下（下拉），有转介绍就填最后两列，然后发回给虎妞导入。"
            "「结果」为空表示还没发。 | "
            "为什么要求回填：退信能让系统删掉死地址，回复能让我们知道哪句话有回音，"
            "转介绍是质量最高的线索——这三样现在全在浪费。").font = Font(size=9, italic=True, color="8792A2")
    sh.merge_cells(start_row=2, start_column=1, end_row=2, end_column=9)
    sh.row_dimensions[2].height = 32
    sh.cell(row=2, column=1).alignment = Alignment(wrap_text=True, vertical="top")

    HDRS = ["公司", "优先级", "收件人", "邮箱", "发送日期", "结果", "备注 / 回复要点",
            "转介绍人姓名", "转介绍人邮箱"]
    W = [24, 7, 26, 34, 12, 15, 40, 16, 30]
    hf = PatternFill("solid", fgColor="101820")
    th = Side(style="thin", color="DDE3E8"); bd = Border(left=th, right=th, top=th, bottom=th)
    for i, h in enumerate(HDRS, start=1):
        c = sh.cell(row=4, column=i, value=h)
        c.fill = hf; c.font = Font(color="FFFFFF", bold=True, size=10)
        c.border = bd; c.alignment = Alignment(vertical="center", horizontal="center", wrap_text=True)
        sh.column_dimensions[get_column_letter(i)].width = W[i - 1]
    sh.row_dimensions[4].height = 30

    for i, r in enumerate(rows, start=5):
        vals = [r["company"], r["priority"], r["name"], r["email"], "", "", "", "", ""]
        for j, v in enumerate(vals, start=1):
            c = sh.cell(row=i, column=j, value=v)
            c.border = bd
            c.alignment = Alignment(vertical="top", wrap_text=True,
                                    horizontal="center" if j in (2, 5, 6) else "left")

    dv = DataValidation(type="list", formula1='"' + ",".join(RESULTS) + '"', allow_blank=True)
    dv.error = "请从下拉里选"
    dv.prompt = "选一个结果"
    sh.add_data_validation(dv)
    dv.add(f"F5:F{4 + len(rows)}")

    sh.freeze_panes = "C5"
    sh.auto_filter.ref = f"A4:I{4 + len(rows)}"
    out = pathlib.Path(args.out) if args.out else ROOT / "03-反馈" / f"回填表-{dt.date.today().isoformat()}.xlsx"
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    print(f"[OK] 回填表已生成：{out}（{len(rows)} 行）")
    print("     发给销售 → 填完后运行：python tools/feedback.py import <文件>")
    return 0


# ---------------- 导入回填 ----------------
def cmd_import(args):
    from openpyxl import load_workbook

    con = connect(getattr(args, "db", None))
    ensure_schema(con)

    wb = load_workbook(args.file, data_only=True)
    sh = wb.active
    hdr_row = None
    for r in range(1, 10):
        if sh.cell(row=r, column=1).value == "公司":
            hdr_row = r
            break
    if not hdr_row:
        print("找不到表头（第一列应为「公司」）"); return 1

    ix = {sh.cell(row=hdr_row, column=c).value: c for c in range(1, sh.max_column + 1)}
    changes = []
    for r in range(hdr_row + 1, sh.max_row + 1):
        company = sh.cell(row=r, column=ix["公司"]).value
        email = sh.cell(row=r, column=ix.get("邮箱", 4)).value
        result = (sh.cell(row=r, column=ix.get("结果", 6)).value or "").strip()
        note = sh.cell(row=r, column=ix.get("备注 / 回复要点", 7)).value or ""
        sent = sh.cell(row=r, column=ix.get("发送日期", 5)).value
        rn = sh.cell(row=r, column=ix.get("转介绍人姓名", 8)).value or ""
        re_ = sh.cell(row=r, column=ix.get("转介绍人邮箱", 9)).value or ""
        if not company or not result or result not in RESULTS or result == "未发送":
            continue

        lead = con.execute("SELECT id, priority FROM leads WHERE company=?", (company,)).fetchone()
        if not lead:
            changes.append(("SKIP", company, result, "库里找不到这家公司"))
            continue
        cnt = con.execute("SELECT id FROM contacts WHERE lead_id=? AND email=?",
                          (lead["id"], email)).fetchone()
        cid = cnt["id"] if cnt else None

        sent_iso = str(sent)[:10] if sent else dt.date.today().isoformat()
        changes.append(("APPLY", company, result, email or "", lead["priority"]))

        if result == "退信":
            if cid:
                con.execute("""UPDATE contacts SET email_status='bounce',
                               bounce_count=COALESCE(bounce_count,0)+1,
                               outreach_status='bounce' WHERE id=?""", (cid,))
            con.execute("UPDATE leads SET bounce_count=COALESCE(bounce_count,0)+1 WHERE id=?", (lead["id"],))

        elif result in ("回复-有兴趣", "回复-暂不需要"):
            if cid:
                con.execute("UPDATE contacts SET outreach_status=?, reply_note=?, last_sent_at=? WHERE id=?",
                            (result, note, sent_iso, cid))
            stamp = "【上次触达 " + sent_iso + " " + result + "】" + (note or "")
            con.execute("""UPDATE leads SET reply_count=COALESCE(reply_count,0)+1,
                           last_contacted_at=?, last_reply_note=? WHERE id=?""",
                        (sent_iso, stamp, lead["id"]))
            # 有兴趣的直接升到 P1——真需求比任何背调都硬
            if result == "回复-有兴趣":
                con.execute("UPDATE leads SET priority='P1' WHERE id=? AND priority<>'P1'", (lead["id"],))

        elif result == "转介绍" and rn:
            # 转介绍人：库里没有就新增，这是质量最高的线索
            exists = con.execute("SELECT id FROM contacts WHERE lead_id=? AND name=?",
                                 (lead["id"], rn)).fetchone()
            if exists:
                con.execute("""UPDATE contacts SET outreach_status='referred',
                               source=COALESCE(source,'')||' ｜ 销售转介绍', email=COALESCE(NULLIF(email,''),?)
                               WHERE id=?""", (str(re_).strip(), exists["id"]))
                changes[-1] = ("UPDATE", company, "转介绍（已存在该联系人，已标记）", rn, lead["priority"])
            else:
                con.execute("""INSERT INTO contacts (lead_id, name, title, email, source, verified, email_status)
                               VALUES (?,?,?,?,?,?,?)""",
                            (lead["id"], rn, "（销售转介绍）", str(re_).strip(),
                             f"销售转介绍（原联系人 {email}）", "验证", None))
            con.execute("UPDATE leads SET priority='P1' WHERE id=?", (lead["id"],))

        elif result == "明确拒绝":
            con.execute("UPDATE leads SET stage='rejected', cautions=COALESCE(cautions,'')||' | 客户明确拒绝（'||?||'）' WHERE id=?",
                        (sent_iso, lead["id"]))

        elif result == "停止联系":
            if cid:
                con.execute("UPDATE contacts SET outreach_status='dnc' WHERE id=?", (cid,))

        con.execute("""INSERT INTO feedback (lead_id, contact_id, company, person, email, result, note,
                       refer_name, refer_email, logged_at) VALUES (?,?,?,?,?,?,?,?,?,datetime('now'))""",
                    (lead["id"], cid, company, rn or "", email or "", result, note, rn, re_))

    if args.dry_run:
        con.rollback()
        print("=== 演练模式（未落库）===")
    else:
        con.commit()
        print("=== 已导入 ===")
    for ch in changes:
        print("  " + " ".join(str(x) for x in ch))
    print(f"\n共处理 {len(changes)} 条")
    con.close()
    return 0


# ---------------- 统计 ----------------
def cmd_report(args):
    con = connect(getattr(args, "db", None))
    ensure_schema(con)
    total = con.execute("SELECT COUNT(*) FROM feedback").fetchone()[0]
    print(f"反馈记录 {total} 条\n")
    if total:
        print("按结果：")
        for r in con.execute("SELECT result, COUNT(*) n FROM feedback GROUP BY result ORDER BY n DESC"):
            print(f"  {r['result']:<14}{r['n']}")
        print("\n退信最多的地址：")
        for r in con.execute("""SELECT email, COUNT(*) n FROM feedback WHERE result='退信'
                                GROUP BY email ORDER BY n DESC LIMIT 5"""):
            if r["email"]:
                print(f"  {r['email']:<40}x{r['n']}")
        print("\n回复了的公司：")
        for r in con.execute("""SELECT company, result, note FROM feedback
                                WHERE result LIKE '回复%' ORDER BY id DESC LIMIT 10"""):
            print(f"  {r['company'][:24]:<26}{r['result']:<14}{(r['note'] or '')[:40]}")
    print("\n当前库状态：")
    for r in con.execute("""SELECT email_status, COUNT(*) n FROM contacts
                            WHERE email<>'' GROUP BY email_status ORDER BY n DESC"""):
        print(f"  {str(r['email_status']):<12}{r['n']}")
    con.close()
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", help="指定数据库（默认 02-线索/leads.db）")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("template"); p.add_argument("--out"); p.set_defaults(fn=cmd_template)
    p = sub.add_parser("import"); p.add_argument("file"); p.add_argument("--dry-run", dest="dry_run", action="store_true"); p.set_defaults(fn=cmd_import)
    p = sub.add_parser("report"); p.set_defaults(fn=cmd_report)

    args = ap.parse_args()
    if not getattr(args, "fn", None):
        ap.print_help(); return 1
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
