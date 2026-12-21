"""
标记「这份卡已经真正发给销售了」

背景（2026-12-11）：
    出卡 ≠ 已发。之前 daily_card --commit 把出卡当成交付，结果：
      · 今天日更卡一家没发出去，却全被标 delivered → 明天不会再出，白丢 9 家
      · deliveries 里同 11 个 lead 被记两次（12-09 草稿导出 + 12-11 重导）
    现在语义分开：
      delivered_on = 出过卡（仅同日防重复，不影响跨天）
      sent_on      = 真正交给销售 —— 跨天去重只看这个

用法：
    python tools/mark_sent.py 02-线索/客户卡-第二批-2026-12-09.xlsx
    python tools/mark_sent.py 02-线索/客户卡-2026-12-11.xlsx --date 2026-12-11
    python tools/mark_sent.py --list          # 看谁还没发
"""
import argparse
import sqlite3
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"

COLS_CAND = ["公司", "企业", "客户", "company"]
COLS_LEAD = ["公司", "企业", "客户", "company"]


def read_names(path):
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True)
    names = set()
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            continue
        # 找包含「公司」的那一行当表头
        hdr_i, col = None, None
        for i, r in enumerate(rows[:5]):
            for j, v in enumerate(r):
                if v and str(v).strip() in COLS_CAND:
                    hdr_i, col = i, j
                    break
            if hdr_i is not None:
                break
        if col is None:
            continue
        for r in rows[hdr_i + 1:]:
            if len(r) > col and r[col] and str(r[col]).strip():
                names.add(str(r[col]).strip())
    wb.close()
    return names


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("card", nargs="?", help="发给销售的那份 xlsx")
    ap.add_argument("--date", default="", help="实际发送日期，默认今天")
    ap.add_argument("--list", action="store_true", help="列出未发送的候选")
    a = ap.parse_args()

    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row

    if a.list:
        rows = list(con.execute("""
            SELECT domain, company, COALESCE(verified_email,'') em, COALESCE(f_what,'')<>'' backed
            FROM candidates
            WHERE status NOT IN ('rejected','parked_qdd') AND COALESCE(sent_on,'')=''
              AND COALESCE(verified_email,'')<>''
            ORDER BY backed DESC, servo_hits DESC"""))
        print(f"未发送且已有验证邮箱：{len(rows)} 条\n")
        for r in rows:
            print(f"  {r['domain'][:32]:<34}{(r['company'] or '')[:20]:<22}{r['em']}")
        con.close()
        return 0

    if not a.card:
        print("用法：python tools/mark_sent.py <卡片文件> [--date YYYY-MM-DD]")
        con.close()
        return 2

    p = Path(a.card)
    if not p.is_absolute():
        p = ROOT / a.card
    if not p.exists():
        print(f"❌ 找不到 {p}")
        con.close()
        return 2

    names = read_names(p)
    sent_on = a.date or date.today().isoformat()
    print(f"卡内公司 {len(names)} 家，标记发送日 {sent_on}")

    hit = miss = 0
    for nm in sorted(names):
        # 候选表与 leads 表都试
        r = con.execute("SELECT id FROM candidates WHERE company=? OR name=? LIMIT 1",
                        (nm, nm)).fetchone()
        if r:
            con.execute("UPDATE candidates SET sent_on=?, status='delivered', "
                        "delivered_on=? WHERE id=?", (sent_on, sent_on, r["id"]))
            hit += 1
            continue
        l = con.execute("SELECT id FROM leads WHERE company=? LIMIT 1", (nm,)).fetchone()
        if l:
            # 幂等：同一个 lead 已记过交付就不再插（重跑 mark_sent 不该翻倍）
            dup = con.execute("SELECT COUNT(*) FROM deliveries WHERE lead_id=?",
                              (l["id"],)).fetchone()[0]
            if dup:
                con.execute("UPDATE deliveries SET delivered_on=?, card_version=? "
                            "WHERE lead_id=?", (sent_on, p.name, l["id"]))
            else:
                con.execute("""INSERT INTO deliveries (lead_id,delivered_to,delivered_on,
                                card_version,note) VALUES (?,?,?,?,?)""",
                            (l["id"], "销售", sent_on, p.name, "mark_sent 确认交付"))
            hit += 1
            continue
        miss += 1
        print(f"  ⚠ 库里找不到：{nm}")

    con.commit()
    print(f"\n✓ 标记 {hit} 家，未匹配 {miss} 家")
    left = con.execute("SELECT COUNT(*) FROM candidates WHERE status NOT IN ('rejected','parked_qdd') "
                       "AND COALESCE(sent_on,'')='' AND COALESCE(verified_email,'')<>''"
                       ).fetchone()[0]
    print(f"  仍有 {left} 条已验证候选未发送（会自动进入后续卡）")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
