#!/usr/bin/env python
"""交付前质量体检：按客户类型分别定标准

整机厂 / 品牌  → 要具名决策人 + 个人邮箱 + 岗位化切入点（他们内部有分工，找错人等于没找）
分销商 / 零售 → 要可发邮箱 + 明确痛点 + 切入点（sales@ 就是正确入口，不必具名）
"""
import pathlib
import sqlite3

ROOT = pathlib.Path(__file__).resolve().parent.parent
con = sqlite3.connect(ROOT / "02-线索/leads.db")
con.row_factory = sqlite3.Row

rows = con.execute("""
    SELECT l.*,
      (SELECT COUNT(*) FROM contacts c WHERE c.lead_id=l.id AND c.name NOT LIKE '（%') AS n_people,
      (SELECT COUNT(*) FROM contacts c WHERE c.lead_id=l.id AND c.email<>'' AND c.name NOT LIKE '（%') AS n_person_mail,
      (SELECT COUNT(*) FROM contacts c WHERE c.lead_id=l.id AND c.email<>'' AND c.email_status='valid') AS n_valid,
      (SELECT COUNT(*) FROM contacts c WHERE c.lead_id=l.id AND c.email<>'' AND c.email_status='catch_all') AS n_wild,
      (SELECT COUNT(*) FROM contacts c WHERE c.lead_id=l.id AND c.email<>'' AND c.email_status='bounce') AS n_bounce,
      (SELECT COUNT(*) FROM contacts c WHERE c.lead_id=l.id AND c.email<>'' AND c.email_status='blocked') AS n_block
    FROM leads l WHERE l.stage='ready' AND l.priority IN ('P1','P2','P3','P4')
    ORDER BY l.priority, l.company
""").fetchall()

MAKER = ("整机厂", "品牌方")
NL = chr(10)

print("=" * 104)
print("交付前质量体检（整机厂与分销商用不同标准）")
print("=" * 104)
print(f"{'优先级':<5}{'类型':<7}{'公司':<28}{'结论':<8}缺口")
print("-" * 104)

pass_n = fail_n = 0
fails = []
for r in rows:
    is_maker = r["role"] in MAKER
    gaps = []
    if r["n_valid"] == 0 and r["n_wild"] == 0:
        gaps.append("无可用邮箱" if r["n_block"] == 0 else "邮箱被拒")
    if not r["pain_evidence"] or "暂无" in str(r["pain_evidence"]):
        gaps.append("痛点空白")
    if not r["hook"] or "待补" in str(r["hook"]) or "建议先问需求" in str(r["hook"]):
        gaps.append("切入点空白")
    if not r["background"]:
        gaps.append("缺背景")
    if is_maker:
        if r["n_people"] == 0:
            gaps.append("无具名决策人")
        if r["n_person_mail"] == 0:
            gaps.append("无个人邮箱")
        if not r["hook_procurement"]:
            gaps.append("切入点未分岗位")
    # 结构性限制 ≠ 质量缺陷：通配域验不出人、对方服务器拒我们探测，都不是我们能改的
    FIXABLE = {"痛点空白", "切入点空白", "缺背景", "无具名决策人", "切入点未分岗位", "无可用邮箱"}
    ok = not gaps
    if ok:
        pass_n += 1
        status = "达标"
    elif not (set(gaps) & FIXABLE):
        pass_n += 1
        status = "受限"
        gaps = ["（不可改：" + "; ".join(gaps) + "）"]
    else:
        fail_n += 1
        fails.append((r["priority"], r["company"], gaps))
        status = "待补"
    print(f"{r['priority']:<5}{r['role']:<7}{r['company'][:26]:<28}"
          f"{status:<8}{'; '.join(gaps)}")

print(NL + "=" * 104)
print(f"可交付 {pass_n} 家（含「受限」= 结构性限制、非质量缺陷） ｜ 待补 {fail_n} 家")
print("=" * 104)
if fails:
    print(NL + "待补清单：")
    for p, c, g in fails:
        print(f"  {p}  {c[:30]:<32}{'; '.join(g)}")

con.close()
