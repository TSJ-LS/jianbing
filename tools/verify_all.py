#!/usr/bin/env python
"""把库里所有邮箱全验一遍：能送达 / 无效 / 通配 / 域名收不了信

结论会直接反映到客户卡——发不到的地址留在卡里，比没有地址更糟（白等回复）。
"""
import json
import pathlib
import sqlite3
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from verify_email import smtp_probe, is_catch_all, mx_hosts  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索/leads.db"

con = sqlite3.connect(DB, timeout=30)
con.row_factory = sqlite3.Row
rows = con.execute("""
    SELECT c.id, c.name, c.email, c.lead_id, l.company, l.priority
    FROM contacts c JOIN leads l ON l.id = c.lead_id
    WHERE c.email <> '' AND l.stage = 'ready' AND l.priority IN ('P1','P2','P3','P4')
    ORDER BY l.priority, l.company
""").fetchall()

# 每个域名只做一次 catch-all 判定
domains = sorted({r["email"].split("@")[-1].lower() for r in rows})
print("域名 " + str(len(domains)) + " 个，邮箱 " + str(len(rows)) + " 个\n")

ca = {}
for d in domains:
    if not mx_hosts(d):
        ca[d] = "NO_MX"
        print("  " + d.ljust(30) + "NO_MX（没有 MX，收不了信）")
        continue
    flag = is_catch_all(d)
    ca[d] = "CATCH_ALL" if flag else "STRICT"
    print("  " + d.ljust(30) + ("通配收信" if flag else "精确校验"))
    time.sleep(1.5)

print("\n" + "=" * 78)
print("逐个邮箱探测")
print("=" * 78)

results = []
for r in rows:
    em = r["email"]
    dom = em.split("@")[-1].lower()
    if ca[dom] == "NO_MX":
        st, msg = "NO_MX", "域名无 MX"
    elif ca[dom] == "CATCH_ALL":
        st, msg = "CATCH_ALL", "通配域，无法确认具体人（但能收下）"
    else:
        code, msg = smtp_probe(em, dom)
        st = "VALID" if code in ("250", "251") else ("INVALID" if code.startswith("55") else code)
        time.sleep(2)
    results.append({"company": r["company"], "priority": r["priority"], "name": r["name"],
                    "email": em, "status": st, "note": msg})
    mark = {"VALID": "OK  ", "INVALID": "BAD ", "NO_MX": "NOMX", "CATCH_ALL": "WILD"}.get(st, st[:5])
    print("  " + mark + " " + em.ljust(44) + r["company"][:22])

out = ROOT / "02-线索" / "_邮箱验证结果.json"
out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

print("\n" + "=" * 78)
print("汇总")
print("=" * 78)
from collections import Counter
c = Counter(x["status"] for x in results)
for k, v in c.most_common():
    print("  " + k.ljust(12) + str(v))

bad = [x for x in results if x["status"] in ("INVALID", "NO_MX")]
if bad:
    print("\n必须处理（发不到）：")
    for x in bad:
        print("  " + x["priority"] + " " + x["company"][:24].ljust(26) + x["email"])

con.close()
