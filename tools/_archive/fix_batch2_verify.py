"""把 Reoon 验证结果写回第二批 4 家（原被本机 IP 误判 blocked）

有则更新、无则插入——MCHobby 库里只有 hello@/sav@，info@ 是验证后才确定要用的。
"""
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "02-线索" / "leads.db"
con = sqlite3.connect(DB, timeout=30)
con.row_factory = sqlite3.Row

# (公司, 选定地址, 状态, 恢复后归属, 说明)
PLAN = [
    ("Lextronic", "lextronic@lextronic.fr", "safe",
     "主发", "Reoon power: safe（本机实测曾因无 rDNS 回 450，属误判）"),
    ("MCHobby", "info@mchobby.be", "role_account",
     "主发", "Reoon power: role_account；sav@ 也 safe 但那是售后，对外用 info@"),
    ("Robot Italy", "info@robot-italy.com", "role_account",
     "主发", "Reoon power: role_account（orders@ 同样可用）"),
    ("Watterott electronic", "info@watterott.com", "role_account",
     "待补渠道", "邮箱已通，但舵机非主营、品类匹配度低，仍不并入主发批次"),
]


def contacts_of(lid):
    return con.execute("SELECT email, email_status FROM contacts WHERE lead_id=?",
                       (lid,)).fetchall()


print("=== 改前 ===")
for co, *_ in PLAN:
    l = con.execute("SELECT id, send_part FROM leads WHERE company=?", (co,)).fetchone()
    print(f"  {co:<22}{(l['send_part'] or '主发'):<8}"
          f"{[(c['email'], c['email_status']) for c in contacts_of(l['id'])]}")

for co, addr, st, part, note in PLAN:
    lead = con.execute("SELECT id FROM leads WHERE company=?", (co,)).fetchone()
    assert lead, f"找不到 {co}"
    lid = lead["id"]

    hit = con.execute("SELECT id FROM contacts WHERE lead_id=? AND email=?",
                      (lid, addr)).fetchone()
    if hit:
        con.execute("""UPDATE contacts SET email_status='valid', verified=1
                       WHERE id=?""", (hit["id"],))
    else:
        con.execute("""INSERT INTO contacts (lead_id, name, email, email_status,
                       verified, source, contact_rank)
                       VALUES (?, ?, ?, 'valid', 1, 'reoon验证后确定', 'general')""",
                    (lid, "通用邮箱", addr))

    # 其余仍标 blocked 的地址降为 invalid，防销售误用
    con.execute("""UPDATE contacts SET email_status='invalid'
                   WHERE lead_id=? AND email<>? AND COALESCE(email,'')<>''
                     AND email_status='blocked'""", (lid, addr))

    con.execute("""UPDATE leads SET send_part=?, email_type=?,
                   notes=COALESCE(notes,'')||? WHERE id=?""",
                (part, ("role" if st != "safe" else "personal"),
                 f"\n[2026-12-11 Reoon] {note}", lid))

con.commit()
print("\n=== 改后 ===")
for co, *_ in PLAN:
    l = con.execute("SELECT id, send_part, email_type FROM leads WHERE company=?",
                    (co,)).fetchone()
    print(f"  {co:<22}{(l['send_part'] or '主发'):<8}{l['email_type']:<10}"
          f"{[(c['email'], c['email_status']) for c in contacts_of(l['id'])]}")

print("\n=== 第二批分区统计 ===")
for r in con.execute("""SELECT COALESCE(send_part,'主发') p, COUNT(*) n FROM leads
                        WHERE batch='第二批' AND stage='ready' GROUP BY p"""):
    print(f"  {r['p']:<10}{r['n']}")
con.close()
