"""按批次导出交付客户卡（单表，不加使用说明——销售不看）

用法：
  python tools/export_final.py                 # 默认导出「第二批」
  python tools/export_final.py 第一批           # 指定批次
  python tools/export_final.py 第二批 --all    # 含 P5

文件名自动带日期，不会覆盖历史交付版本。
"""
import datetime as dt
import pathlib
import sqlite3
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
batch = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else "第二批"
allp = "--all" in sys.argv

today = dt.date.today().isoformat()
OUT = ROOT / f"02-线索/交销售-客户卡-{batch}-{today}.xlsx"

cmd = [sys.executable, str(ROOT / "tools/leaddb.py"), "export",
       "--batch", batch, "--out", str(OUT)]
if allp:
    cmd.append("--all-priorities")
subprocess.run(cmd, check=True, cwd=str(ROOT), capture_output=True)
print(f"[OK] {OUT.name}")

con = sqlite3.connect(ROOT / "02-线索/leads.db")
n = con.execute("""SELECT COUNT(*) FROM leads WHERE stage='ready' AND batch=?
                   AND priority IN ('P1','P2','P3','P4')""", (batch,)).fetchone()[0]
m = con.execute("""SELECT COUNT(*) FROM contacts c JOIN leads l ON l.id=c.lead_id
                   WHERE l.stage='ready' AND l.batch=? AND c.email<>''
                   AND c.email_status='valid'""", (batch,)).fetchone()[0]
w = con.execute("""SELECT COUNT(*) FROM contacts c JOIN leads l ON l.id=c.lead_id
                   WHERE l.stage='ready' AND l.batch=? AND c.email<>''
                   AND c.email_status='catch_all'""", (batch,)).fetchone()[0]
print(f"     {batch}：{n} 家 ｜ 已验证个人邮箱 {m} 个 ｜ 通配推断 {w} 个")

# 交付快照：导出即记账，成为「防重发」的底线依据
dn = 0
for (lid,) in con.execute("""SELECT id FROM leads WHERE stage='ready' AND batch=?
                             AND priority IN ('P1','P2','P3','P4')
                             AND COALESCE(send_part,'主发')<>'待补渠道'""", (batch,)):
    if con.execute("SELECT 1 FROM deliveries WHERE lead_id=? AND card_version=?",
                   (lid, OUT.name)).fetchone():
        continue
    con.execute("""INSERT INTO deliveries (lead_id, delivered_to, delivered_on, card_version, note)
                   VALUES (?, '销售', date('now'), ?, ?)""",
                (lid, OUT.name, f"{batch} 客户卡导出快照"))
    dn += 1
con.commit()
print(f"     交付快照：新增 {dn} 条（表内合计 "
      f"{con.execute('SELECT COUNT(*) FROM deliveries').fetchone()[0]} 条）")
con.close()
