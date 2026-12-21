#!/usr/bin/env python
"""用 archive.org 时光机判断：网站何时上线、现在是否还活跃

为什么有用：
- 最早快照 ≈ 公司开始对外经营的年份，可交叉验证"成立时间"是否属实
- 最后快照距今天很久 → 网站停更 → 大概率公司也停了（配合 J-7 存活核验）
- 归档月份密度 → 这家公司在网上有多活跃
"""
import json
import pathlib
import sqlite3
import time
import urllib.request
from datetime import datetime

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索/leads.db"
UA = {"User-Agent": "curl/8"}


def fetch_months(domain):
    """一次拿全部按月折叠的快照时间戳"""
    url = (f"http://web.archive.org/cdx/search/cdx?url={domain}&output=json"
           f"&fl=timestamp&collapse=timestamp:6&limit=2000")
    for _ in range(3):
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30)
            data = json.loads(r.read() or b"[]")
            if not data:
                return []
            rows = data[1:] if data[0][0] == "timestamp" else data
            return [x[0] for x in rows if x and len(x[0]) >= 8]
        except Exception:
            time.sleep(2)
    return None


con = sqlite3.connect(DB, timeout=30)
con.row_factory = sqlite3.Row
for col in ("web_first", "web_last", "web_months", "web_note"):
    if col not in {r[1] for r in con.execute("PRAGMA table_info(leads)")}:
        con.execute(f"ALTER TABLE leads ADD COLUMN {col} TEXT")

rows = con.execute("""SELECT id, company, domain, priority, stage FROM leads
                      WHERE stage='ready' AND priority IN ('P1','P2','P3','P4')
                      ORDER BY priority, company""").fetchall()

today = datetime.now()
print("=" * 100)
print("archive.org 网站年龄与活跃度")
print("=" * 100)
print(f"{'优先级':<5}{'公司':<30}{'首个快照':<12}{'最后快照':<12}{'月档':>5}  判断")
print("-" * 100)

for r in rows:
    dom = (r["domain"] or "").replace("https://", "").replace("http://", "").strip("/").split("/")[0]
    if not dom:
        print(f"{r['priority']:<5}{r['company'][:28]:<30}{'—':<12}{'—':<12}{0:>5}  无域名")
        continue
    ts = fetch_months(dom)
    if not ts:
        note = "无归档（很新的站，或从未被爬）"
        print(f"{r['priority']:<5}{r['company'][:28]:<30}{'—':<12}{'—':<12}{0:>5}  {note}")
        con.execute("UPDATE leads SET web_note=? WHERE id=?", (note, r["id"]))
        con.commit()
        time.sleep(1)
        continue

    first, last = ts[0], ts[-1]
    f_dt = datetime.strptime(first[:8], "%Y%m%d")
    l_dt = datetime.strptime(last[:8], "%Y%m%d")
    months_gap = (today.year - l_dt.year) * 12 + (today.month - l_dt.month)
    age_y = round((today - f_dt).days / 365.25, 1)

    flags = []
    if age_y < 2:
        flags.append("新站")
    if months_gap > 12:
        flags.append(f"⚠️停更 {months_gap} 个月")
    elif months_gap > 6:
        flags.append(f"近 {months_gap} 月未更新")
    if len(ts) < 12:
        flags.append("归档稀疏")

    print(f"{r['priority']:<5}{r['company'][:28]:<30}{first[:8]:<12}{last[:8]:<12}{len(ts):>5}  "
          f"年龄 {age_y} 年 ｜ {'; '.join(flags) if flags else '活跃'}")
    con.execute("""UPDATE leads SET web_first=?, web_last=?, web_months=?, web_note=? WHERE id=?""",
                (first[:8], last[:8], str(len(ts)),
                 f"2009-今 首档 {first[:8]}｜末档 {last[:8]}｜{len(ts)} 个月档"
                 + ("｜" + ";".join(flags) if flags else ""), r["id"]))
    con.commit()
    time.sleep(1)

con.close()
print("\n[OK] 已写入 leads.web_first / web_last / web_months / web_note")
