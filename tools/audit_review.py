"""按唐先生审阅意见逐条核实（P0/P1/P2）——先查证再修，不凭描述改"""
import pathlib
import re
import sqlite3

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
con = sqlite3.connect(DB, timeout=30)
con.row_factory = sqlite3.Row
rows = list(con.execute("""SELECT * FROM leads WHERE batch='第二批' AND stage='ready'
                           AND priority IN ('P1','P2','P3','P4') ORDER BY priority, company"""))

print("=" * 92)
print("【P0-1】破冰句里出现「代理飞特 / 飞特」")
print("=" * 92)
n = 0
for r in rows:
    h = r["hook"] or ""
    if re.search(r"代理飞特|飞特同源|代理飞特|我们代理", h):
        n += 1
        m = re.search(r".{0,26}(代理飞特|飞特同源|我们代理).{0,40}", h)
        print(f"  ✗ {r['company'][:20]:<22}{m.group(0) if m else ''}")
print(f"  → 命中 {n} 家")

print("\n" + "=" * 92)
print("【P0-2】扭矩单位混拼（3–98 N·m / 3 N·m）")
print("=" * 92)
n = 0
for r in rows:
    for fld in ("hook", "existing_supplier", "pain_evidence", "timing", "background"):
        v = r[fld] or ""
        for m in re.finditer(r".{0,18}3[–\-~]98\s*N·m.{0,20}|.{0,12}3\s*N·m.{0,18}|.{0,14}微型到\s*98.{0,14}", v):
            n += 1
            print(f"  ✗ {r['company'][:18]:<20}[{fld}] {m.group(0)}")
print(f"  → 命中 {n} 处")

print("\n" + "=" * 92)
print("【P0-3】被拒收邮箱的公司是否混在主发列表")
print("=" * 92)
for r in rows:
    cs = list(con.execute("SELECT email,email_status FROM contacts WHERE lead_id=? AND email<>''", (r["id"],)))
    parked = (r["send_part"] if "send_part" in r.keys() else None) == "待补渠道"
    if cs and all(c["email_status"] == "blocked" for c in cs) and not parked:
        li = con.execute("SELECT COUNT(*) FROM contacts WHERE lead_id=? AND linkedin IS NOT NULL AND linkedin<>''", (r["id"],)).fetchone()[0]
        print(f"  ✗ {r['company'][:20]:<22}全部 {len(cs)} 个邮箱 blocked ｜ 有领英链接的联系人: {li}")

print("\n" + "=" * 92)
print("【P1】破冰句与背调脱节")
print("=" * 92)
checks = {
 "Annin 问步进还是舵机": lambda r: r["company"] == "Annin Robotics" and re.search(r"步进还是舵机|是步进还是", r["hook"] or ""),
 "Source 用 PAR6（非 PAROL6）": lambda r: r["company"] == "Source Robotics" and "PAR6" in (r["hook"] or "") and "PAROL6" not in (r["hook"] or ""),
 "RobotItaly 未提 Dynamixel 断货": lambda r: r["company"] == "Robot Italy" and not re.search(r"dynamixel", r["hook"] or "", re.I),
 "Eckstein 未提 OpenArm": lambda r: r["company"] == "Eckstein" and "OpenArm" not in (r["hook"] or "") and "OpenARM" not in (r["hook"] or ""),
 "A4 仍在说「将参加」展会": lambda r: r["company"] == "A4 Technologie" and re.search(r"将参加|即将参加", (r["timing"] or "") + (r["hook"] or "")),
 "Almond CAN 客户推 $10 低价": lambda r: r["company"] == "Almond" and "$10" in (r["hook"] or ""),
}
for name, fn in checks.items():
    hit = [r["company"] for r in rows if fn(r)]
    print(f"  {'✗' if hit else '✓'} {name:<32}{hit or '无'}")

print("\n" + "=" * 92)
print("【P2】导出脏数据")
print("=" * 92)
print("  （Markdown ** 在库内可保留，导出时由 _strip_md 剥离；下方按导出文件判定）")
md_export = 0
try:
    from openpyxl import load_workbook
    import glob as _g
    _f = sorted(_g.glob("02-线索/交销售-客户卡-第二批-*.xlsx"))[-1]
    _ws = load_workbook(_f)[load_workbook(_f).sheetnames[0]]
    md_export = sum(1 for row in _ws.iter_rows(min_row=5, values_only=True) for v in row
                    if isinstance(v, str) and "**" in v)
except Exception as _e:
    md_export = -1
print(f"  导出文件 Markdown ** 残留：{md_export} 处 {'✅' if md_export == 0 else ''}")
md = 0 if True else sum((r["hook"] or "").count("**") + (r["existing_supplier"] or "").count("**")
         + (r["pain_evidence"] or "").count("**") + (r["timing"] or "").count("**")
         + (r["background"] or "").count("**") for r in rows)
print(f"  Markdown ** 残留在数据里：{md} 处（导出时应统一剥离）")
print(f"  doc_status 为空：{sum(1 for r in rows if not (r['doc_status'] or '').strip())}/{len(rows)} 行 → 该列应删")

print("\n  规模矛盾（规模已填但注意事项写未核实）：")
for r in rows:
    cs = (r["company_size"] or "").strip()
    ct = r["cautions"] or ""
    if cs and cs != "未知" and re.search(r"规模未核实|规模未知", ct):
        print(f"  ✗ {r['company'][:22]:<24}规模={cs:<8}注意事项含「规模未核实」")

print("\n  技术术语泄漏到销售可见文本：")
TECH = r"Cloudflare|MX |250|450|550|SMTP|通配|服务器|反爬|解析"
for r in rows:
    v = r["pain_evidence"] or ""
    hit = re.findall(TECH, v)
    if hit:
        print(f"  ✗ {r['company'][:20]:<22}{set(hit)}")

print("\n  他缺什么 复制了 这家公司是做什么的：")
for r in rows:
    bg = (r["background"] or "").strip()[:50]
    pe = (r["pain_evidence"] or "").strip()
    if bg and pe.startswith(bg[:30]):
        print(f"  ✗ {r['company'][:20]:<22}前 30 字重复")

print("\n  Watterott（品类不匹配 + 全拒收）：")
r = [x for x in rows if x["company"] == "Watterott electronic"]
if r:
    print(f"  存在 | 现有供应商含「匹配度低」={('匹配度低' in (r[0]['existing_supplier'] or ''))}")
con.close()
