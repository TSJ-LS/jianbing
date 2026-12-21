import pathlib
import sqlite3

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
con = sqlite3.connect(DB, timeout=30)
con.row_factory = sqlite3.Row

rows = list(con.execute("""
  SELECT l.*, 
    (SELECT COUNT(*) FROM contacts c WHERE c.lead_id=l.id AND c.name NOT LIKE '（%') AS named,
    (SELECT COUNT(*) FROM contacts c WHERE c.lead_id=l.id AND c.email<>'' AND c.email_status='valid') AS verified,
    (SELECT COUNT(*) FROM contacts c WHERE c.lead_id=l.id AND c.name NOT LIKE '（%' AND c.email<>'') AS named_mail
  FROM leads l WHERE l.batch='第二批' AND l.stage='ready'
  AND l.priority IN ('P1','P2','P3','P4')
  ORDER BY l.priority, l.company
"""))

GAPS = {
 "具名联系人": lambda r: r["named"] > 0,
 "具名+个人邮箱": lambda r: r["named_mail"] > 0,
 "规模已知": lambda r: r["company_size"] not in (None, "", "未知"),
 "痛点": lambda r: bool((r["pain_evidence"] or "").strip()) and "暂无" not in (r["pain_evidence"] or ""),
 "现有供应商": lambda r: bool((r["existing_supplier"] or "").strip()),
 "破冰句": lambda r: bool((r["hook"] or "").strip()),
 "官方地址/背景": lambda r: bool((r["background"] or "").strip()),
}

print("=" * 108)
print(f"{'公司':<24}{'级别':<6}" + "".join(f"{k:<10}" for k in GAPS))
print("=" * 108)
tot = {k: 0 for k in GAPS}
missing_list = []
for r in rows:
    line = f"{(r['company'] or '')[:22]:<24}{r['priority']:<6}"
    miss = []
    for k, fn in GAPS.items():
        ok = fn(r)
        line += f"{'✓' if ok else '✗':<10}"
        if ok:
            tot[k] += 1
        else:
            miss.append(k)
    print(line)
    if miss:
        missing_list.append((r["company"], miss))

n = len(rows)
print("=" * 108)
print("覆盖率：" + " ｜ ".join(f"{k} {v}/{n}" for k, v in tot.items()))
print(f"\n需要补的公司 {len(missing_list)} 家：")
for co, miss in missing_list:
    print(f"  {co[:26]:<28}{'、'.join(miss)}")
from verify_api import funnel_board
funnel_board(con)
con.close()
