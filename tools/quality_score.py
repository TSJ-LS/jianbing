"""名单质量打分：按「高质量名单五条标准」给批次打分

五条标准（唐先生 2026-12-09 定职责边界后确立）：
  1 精准    —— 能说清他在用哪套方案（具体到型号或供应商名）
  2 具体    —— 痛点是有出处的可验证事实，不是「可能缺」
  3 可复制  —— 破冰句能直接粘进邮件第一段
  4 可触达  —— 有能发出去的邮箱（sales@ 也算）
  5 有时机  —— 知道他现在为什么是时候（融资/招聘/新品/参展）

用法：
  python tools/quality_score.py             # 默认第二批
  python tools/quality_score.py 第一批

口径说明（改阈值前先看这里，别凭感觉调）：
  · 可复制阈值 90 字：实测合格破冰句长度在 96–119 字之间，曾误设 120 导致 9 家误判为不合格
  · 精准要求命中具体舵机 SKU 或品牌名，而不是「他是某某的经销商」
  · 时机维度只认能指明「为什么现在」的信号词
"""
import pathlib
import re
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
BATCH = sys.argv[1] if len(sys.argv) > 1 else "第二批"

BRAND = re.compile(
    r"Feetech|FEETECH|STS\d|FS5\d{3}|Dynamixel|Waveshare|DFRobot|Tower Pro|SG\d{2}|"
    r"StepperOnline|Grove|PICAXE|Makeblock|SR-311|Micro Servo|Herkulex|BLDC|步进电机|CAN 总线",
    re.I)
SIGNAL = re.compile(r"融资|招聘|在招|发布|参展|新品|轮次|hiring|funding", re.I)
PLACEHOLDER = re.compile(r"待查|待挖|暂无|待补|需核实")


def val(s):
    s = (s or "").strip()
    return "" if (not s or PLACEHOLDER.search(s)) else s


con = sqlite3.connect(DB, timeout=30)
con.row_factory = sqlite3.Row
rows = list(con.execute("""
  SELECT l.*,
    -- 可触达只算真能投递的：valid（握手 250）+ catch_all（管理员配置收所有地址）。
    -- blocked 是对方拒收，算进来会造成「满分」假达标。
    (SELECT COUNT(*) FROM contacts c WHERE c.lead_id=l.id AND c.email<>''
       AND COALESCE(c.email_status,'') IN ('valid','catch_all')) AS mails
  FROM leads l
  WHERE l.batch=? AND l.stage='ready' AND l.priority IN ('P1','P2','P3','P4')
    AND COALESCE(l.send_part,'主发')<>'待补渠道'
  ORDER BY CASE l.priority WHEN 'P1' THEN 1 WHEN 'P2' THEN 2 WHEN 'P3' THEN 3 ELSE 4 END, l.company
""", (BATCH,)))

COLS = ["1精准", "2具体", "3可复制", "4可触达", "5时机"]
print(f"\n{BATCH} · 名单质量打分（五条标准）")
print("=" * 74)
print(f"{'公司':<22}" + "".join(f"{c:<9}" for c in COLS) + "分")
print("-" * 74)

tot = [0] * len(COLS)
full = 0
weak = []
for r in rows:
    sc = [
        bool(BRAND.search(val(r["existing_supplier"]))),
        len(val(r["pain_evidence"])) > 40,
        len(val(r["hook"])) > 90,
        r["mails"] > 0,
        # 时机：有 timing 字段且明确不是「时机弱」。弱信号如实标注、不算达标。
        bool(val(r["timing"]) and "【时机弱】" not in (r["timing"] or "")),
    ]
    tot = [a + b for a, b in zip(tot, sc)]
    if all(sc):
        full += 1
    else:
        weak.append((r["company"], [COLS[i] for i, x in enumerate(sc) if not x]))
    print(f"{(r['company'] or '')[:20]:<22}" + "".join(f"{'✓' if x else '✗':<9}" for x in sc) + str(sum(sc)))

n = len(rows)
print("-" * 74)
print(f"{'达标家数':<22}" + "".join(f"{t}/{n:<7}" for t in tot))
print(f"\n五条全过：{full}/{n}")

if weak:
    print("\n各自缺口：")
    for co, miss in weak:
        print(f"  {co[:26]:<28}{'、'.join(miss)}")

gaps = [(COLS[i], n - tot[i]) for i in range(len(COLS)) if tot[i] < n]
gaps.sort(key=lambda x: -x[1])
if full == n:
    print("\n结论：✅ 五条全过，可直接交付")
else:
    worst = "、".join(f"{name}（缺 {cnt} 家）" for name, cnt in gaps)
    print(f"\n结论：⚠️ {n - full} 家未全过；缺口排序：{worst}")
con.close()
