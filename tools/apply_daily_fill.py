"""
把 agent 背调结果合并进候选库（agent → 脚本 的接口）

agent 在日更任务里对候选做完背调后，把结论写成 JSON：

    [
      {
        "id": 16,
        "what": "香港/深圳的串行总线舵机与 6 自由度机械臂厂商",   ← 诚实写，别抄口号
        "pain": "…",
        "supplier": "自研/在售 FEETECH 兼容品",
        "hook": "…",
        "caution": "…",
        "contact_name": "James",
        "contact_title": "Sales",
        "verdict": "exclude"      ← exclude 表示「查实是竞品/本土，剔除」
      }
    ]

用法：
    python tools/apply_daily_fill.py 02-线索/_daily_fill.json
"""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"

sys.path.insert(0, str(Path(__file__).resolve().parent))
from country_norm import normalize_country  # noqa: E402  2026-12-17

COLS = {
    "what": "f_what", "pain": "f_pain", "supplier": "f_supplier",
    "hook": "f_hook", "caution": "f_caution",
    "contact_name": "f_contact", "contact_title": "f_contact_title",
    "location": "location",
}

DDL = """
ALTER TABLE candidates ADD COLUMN f_what TEXT;
ALTER TABLE candidates ADD COLUMN f_pain TEXT;
ALTER TABLE candidates ADD COLUMN f_supplier TEXT;
ALTER TABLE candidates ADD COLUMN f_hook TEXT;
ALTER TABLE candidates ADD COLUMN f_caution TEXT;
ALTER TABLE candidates ADD COLUMN f_contact TEXT;
ALTER TABLE candidates ADD COLUMN f_contact_title TEXT;
"""


def ensure(con):
    have = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    for line in DDL.strip().split(";"):
        line = line.strip()
        if not line:
            continue
        col = line.split("ADD COLUMN")[1].split()[0]
        if col not in have:
            con.execute(line)
    con.commit()


def main():
    if len(sys.argv) < 2:
        print("用法: python tools/apply_daily_fill.py <fill.json>")
        return
    path = Path(sys.argv[1])
    if not path.exists():
        print(f"找不到 {path}")
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    con = sqlite3.connect(DB, timeout=30)
    ensure(con)

    done = excl = 0
    for item in data:
        cid = item.get("id")
        if cid is None and item.get("_company"):
            # 允许 agent 只写公司名，由这里解析 id——手写 id 容易指错行
            # 公司名常带后缀（Enactic vs Enactic, Inc.），用前缀匹配
            _pat = (item["_company"].replace("\\", "\\\\")
                    .replace("%", "\\%").replace("_", "\\_"))
            row = con.execute("SELECT id FROM candidates WHERE name LIKE ? ESCAPE '\\' "
                              "ORDER BY id LIMIT 1", (_pat + "%",)).fetchone()
            cid = row[0] if row else None
        if cid is None:
            print(f"  ⚠ 找不到候选：{item.get('_company') or item.get('id')}")
            continue
        verdict = (item.get("verdict") or "").strip().lower()
        if verdict == "channel":
            # 渠道/租赁/二手商：不是终端买家，但也不是竞品 —— 进渠道池，不硬剔
            con.execute("UPDATE candidates SET status='channel_parked', bucket='channel_parked' "
                        "WHERE id=?", (cid,))
            continue
        if verdict == "exclude":
            con.execute("UPDATE candidates SET status='rejected', bucket='hard_reject', "
                        "note=? WHERE id=?",
                        (item.get("caution") or "背调判定剔除", cid))
            excl += 1
            continue
        sets, vals = [], []
        for k, col in COLS.items():
            if item.get(k):
                sets.append(f"{col}=?")
                vals.append(normalize_country(item[k]) if k == "location" else item[k])
        if sets:
            vals.append(cid)
            con.execute(f"UPDATE candidates SET {','.join(sets)}, status='enriched' WHERE id=?",
                        vals)
            done += 1
    con.commit()

    n = con.execute("SELECT COUNT(*) FROM candidates WHERE status='enriched'").fetchone()[0]
    print(f"合并 {done} 条背调，剔除 {excl} 条；库里 enriched 共 {n} 条")
    con.close()


if __name__ == "__main__":
    main()
