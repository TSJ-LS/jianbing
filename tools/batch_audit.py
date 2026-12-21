#!/usr/bin/env python
"""批次准入检查：这批够不够格交销售

标准只管三件事：
  ① 每条线索本身够不够格（背调完整 / 有邮箱可发 / 有切入点）
  ② 这批够不够销售跑一轮（家数、样本量）
  ③ 客户值不值得开发（有没有采购能力、有没有查到现有供应商）

**不规定整机厂 / 分销商的比例。** 类型只决定「要补到哪一层细节」：
整机厂要三段岗位化破冰句，分销商单段即可（他们的 sales@ 就是入口）。
一条背调扎实、邮箱可发、切入点具体的分销商，和一条同样扎实的整机厂价值一样。
"""
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索/leads.db"
batch = sys.argv[1] if len(sys.argv) > 1 else "第二批"

con = sqlite3.connect(DB, timeout=30)
con.row_factory = sqlite3.Row

leads = list(con.execute("""SELECT * FROM leads
                            WHERE stage='ready' AND batch=?
                            AND priority IN ('P1','P2','P3','P4')""", (batch,)))
ct = {}
# 分两份：
#  ct_mail  只含有邮箱的联系人（判断「能不能发」）
#  ct_named 含所有具名联系人（判断「知不知道写给谁」—— 法人可能没有个人邮箱，但姓名是公开的）
ct, ct_named = {}, {}
for r in con.execute("SELECT lead_id, name, email, email_status FROM contacts"):
    if r["email"]:
        ct.setdefault(r["lead_id"], []).append(r)
    if not r["name"].startswith("（"):
        ct_named.setdefault(r["lead_id"], []).append(r)

n = len(leads)
sendable = sum(1 for l in leads if ct.get(l["id"]))
# 「知道写给谁」：有具名收件人即可（不管邮箱验没验过）。
# SMTP 验证受对方邮件设施限制——欧洲分销商 10/10 都拦我们的探测，
# 但他们的法人在 Impressum 上是公开的，销售完全可以写「Attn: Mr. Berger」。
# 比起「验没验过」，这个才真正决定销售能不能写好第一封信。
named = sum(1 for l in leads if ct_named.get(l["id"]))
sup = sum(1 for l in leads if (l["existing_supplier"] or "").strip()
          and "未公开" not in (l["existing_supplier"] or ""))
# 「真在做生意」的硬证据：有对外公开的商品目录/报价。
# 不再用 company_size 当代理——它惩罚小而真实的公司，而且我们拿不到可信的规模数据。
cat = sum(1 for l in leads if (l["catalog"] or "").startswith("有"))
makers = [l for l in leads if l["role"] in ("整机厂", "品牌方")]
hook3 = sum(1 for l in makers if (l["hook_procurement"] or "").strip())
hook_any = sum(1 for l in leads
               if (l["hook"] or "").strip() or (l["hook_procurement"] or "").strip())


def pct(x):
    return f"{x}/{n} ({x/n*100:.0f}%)" if n else f"{x}/0"


CHECKS = [
    ("家数 ≥ 15（销售一轮的样本量）", n, "≥15", n >= 15),
    ("每条都有可发邮箱", pct(sendable), "100%", n > 0 and sendable == n),
    ("有具名收件人的公司 ≥ 5 家", pct(named), "≥5", named >= 5),
    ("查到具体供应商（破冰素材）", pct(sup), "≥60%", n > 0 and sup / n >= 0.60),
    ("每条都有切入点", pct(hook_any), "100%", n > 0 and hook_any == n),
    ("整机厂三段破冰句", f"{hook3}/{len(makers)}" if makers else "本批无整机厂",
     "100%", hook3 == len(makers)),
    ("官网有公开产品目录/报价", pct(cat), "≥80%", n > 0 and cat / n >= 0.80),
]

print("=" * 78)
print(f"批次准入检查 · {batch}（{n} 家）")
print("=" * 78)
ok_n = 0
for label, actual, need, ok in CHECKS:
    print(f"  {'✅' if ok else '❌'}  {label:<32}实际 {actual}")
    ok_n += ok
print("-" * 78)
verdict = ("达标，可以交付" if ok_n == len(CHECKS) else f"不达标（{ok_n}/{len(CHECKS)}），继续补")
print(f"  结论：{verdict}")
print("=" * 78)
con.close()
sys.exit(0 if ok_n == len(CHECKS) else 1)
