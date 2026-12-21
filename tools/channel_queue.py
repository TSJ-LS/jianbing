"""渠道轻量快筛队列（geo/* 专线）

2026-12-14 定位：geo/* 77 家只推进 2 家，不是线索不行，是被「terminal 优先背调」饿死——
每天背调名额全给终端，channel_parked 永远排在第 87 位之后，永远跨不过 f_what 门禁。

所以单开一条轻量通道：每天固定 4–5 家渠道，Agent 只需核 3 件事就能写 f_what 放行。

用法：
    python tools/channel_queue.py --limit 5                 # 看今天该快筛谁
    python tools/channel_queue.py --apply <domain> --what "…"    # 快筛通过，写 f_what
    python tools/channel_queue.py --feetech <domain>        # 判定为飞特欧洲代理 → rejected
    python tools/channel_queue.py --reject <domain> --reason "…"  # 其他原因剔除

快筛只核 3 件事（30 秒）：
    ① 是否真的在售舵机 / 机器人套件（不是纯配件、不是内容站）
    ② 是否飞特 FEETECH 的欧洲经销商（命中即 rejected，不能抢上游下游）
    ③ 在售竞品品牌（Dynamixel / Savox / KST / Hiwonder / Futaba / Hitec …）
"""
import argparse
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "02-线索" / "leads.db"

# 优先挑「已有公开邮箱」的，因为它们能直接进 Reoon 免费验证，不占 Hunter 积分
SQL_LIST = """
SELECT id, name, domain, website, emails, tree_node_id, servo_hits, fetched
FROM candidates
WHERE tree_node_id LIKE 'geo/%'
  AND COALESCE(bucket,'')='channel_parked'
  AND COALESCE(f_what,'')=''
  AND status NOT IN ('rejected','parked_qdd')
  AND COALESCE(sent_on,'')=''
ORDER BY (COALESCE(emails,'')='') ASC, COALESCE(servo_hits,0) DESC, id
LIMIT ?
"""


def show(limit):
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    rows = list(con.execute(SQL_LIST, (limit,)))
    if not rows:
        print("渠道快筛队列已清空（没有待快筛的 channel_parked）")
        con.close()
        return
    print(f"今天该快筛的渠道 {len(rows)} 家（已有邮箱的排在前面）")
    print()
    for r in rows:
        mail = (r["emails"] or "").split(",")[0].strip() or "（无邮箱，需先挖）"
        print(f"  [{r['tree_node_id']}] {r['name'] or r['domain']}")
        print(f"      域名 {r['domain']}   邮箱 {mail}   舵机词 {r['servo_hits'] or 0}")
    print()
    print("每家只核 3 件事：① 确实在售舵机/机器人套件  ② 不是 FEETECH 欧洲代理  ③ 在售竞品品牌")
    print("通过 → --apply <domain> --what \"主营 + 在售竞品 + 一句话判断\"")
    con.close()


def apply_one(domain, what):
    con = sqlite3.connect(DB, timeout=30)
    n = con.execute("UPDATE candidates SET f_what=? WHERE domain=?", (what, domain)).rowcount
    con.commit()
    con.close()
    print(f"✓ {domain} 快筛通过，已写 f_what（{n} 行）" if n else f"✗ 没找到 {domain}")


def reject_one(domain, reason):
    con = sqlite3.connect(DB, timeout=30)
    n = con.execute(
        "UPDATE candidates SET status='rejected', note=COALESCE(note,'')||? WHERE domain=?",
        (f" | 渠道快筛剔除：{reason}", domain)).rowcount
    con.commit()
    con.close()
    print(f"✓ {domain} 已剔除：{reason}（{n} 行）" if n else f"✗ 没找到 {domain}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--apply", default="")
    ap.add_argument("--what", default="")
    ap.add_argument("--feetech", default="")
    ap.add_argument("--reject", default="")
    ap.add_argument("--reason", default="")
    a = ap.parse_args()

    if a.apply:
        if not a.what:
            print("✗ --apply 需要同时给 --what")
            return
        apply_one(a.apply, a.what)
    elif a.feetech:
        reject_one(a.feetech, "FEETECH 欧洲经销商，按渠道禁忌不打")
    elif a.reject:
        reject_one(a.reject, a.reason or "不符合条件")
    else:
        show(a.limit)


if __name__ == "__main__":
    main()
