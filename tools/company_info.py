"""
公司信息补全（Hunter Company Enrichment，实测 0 额度消耗）

补三样东西：
1. 公司规模 metrics.employees（如 "11-50"）→ 卡上「公司规模」列
2. 国家 geo.country → 卡上「国家」列（比从域名猜准）
3. parent.domain / ultimateParent.domain → **归属核查的官方字段**
   （比 Tavily 搜公司名可靠：Inertial Labs 的母公司 VIAVI 就是这么查出来的）

用法：
    python tools/company_info.py --limit 15
    python tools/company_info.py --limit 15 --commit
    python tools/company_info.py --domain capture-sys.com
"""
import argparse
import json
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
ENV = ROOT / ".env"

sys.path.insert(0, str(Path(__file__).resolve().parent))
from country_norm import normalize_country  # noqa: E402  2026-12-17 国家名归一化

def keys():
    ks = []
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if line.startswith("HUNTER_API_KEY"):
            v = line.split("=", 1)[1].strip()
            if v and v not in ks:
                ks.append(v)
    if not ks:
        sys.exit("❌ .env 缺 HUNTER_API_KEY")
    return ks


def api(path, **params):
    params["api_key"] = keys()[0]
    url = f"https://api.hunter.io/v2/{path}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "jianbing/1.0"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read()[:400].decode("utf-8", "ignore")
            except Exception:
                pass
            if e.code == 429 and "restricted_account" in body:
                print("⛔ Hunter 账号受限（restricted_account），已中止本轮；"
                      "请登录 Hunter 解除限制后再跑", file=sys.stderr)
                raise SystemExit(2)
            if e.code == 429 and attempt < 3:
                time.sleep(20 * (attempt + 1))   # 2026-12-17：限流退避，别当成「无数据」
                continue
            if e.code >= 500 and attempt < 3:
                time.sleep(3)
                continue
            return {"errors": [{"code": e.code}]}
        except Exception:
            if attempt < 3:
                time.sleep(3)
                continue
            return {}
    return {}


def ensure_cols(con):
    # parent_co / parent_evidence 本来由 ownership_check 建，但这里也会写它们，
    # 而 cron 里 company_info 跑在 ownership_check **之前** —— 新库上会直接崩。
    have = {row[1] for row in con.execute("PRAGMA table_info(candidates)")}
    for c in ("company_size", "employees_count", "founded_year",
              "industry_tags", "info_checked_on", "parent_co", "parent_evidence"):
        if c not in have:
            con.execute(f"ALTER TABLE candidates ADD COLUMN {c} TEXT")
    con.commit()


def _source_order_sql(con):
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    except Exception:
        cols = set()
    if "source" in cols:
        return "CASE WHEN COALESCE(source,'')='mailbox_redirect' THEN 0 ELSE 1 END"
    return "NULL"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--commit", action="store_true")
    ap.add_argument("--domain", nargs="+")
    a = ap.parse_args()

    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure_cols(con)

    if a.domain:
        ph = ",".join("?" * len(a.domain))
        rows = con.execute(f"SELECT id,domain,name,location FROM candidates WHERE domain IN ({ph})",
                           a.domain).fetchall()
    else:
        _src = _source_order_sql(con)
        rows = con.execute(f"""
            SELECT id,domain,name,location FROM candidates
            WHERE COALESCE(bucket,'') IN ('terminal','unknown') AND domain<>''
              AND COALESCE(info_checked_on,'')=''
              AND status NOT IN ('rejected','channel_parked','parked_qdd')
            ORDER BY {_src}, COALESCE(servo_hits,0) DESC LIMIT ?""", (a.limit,)).fetchall()

    print(f"待查公司信息 {len(rows)} 家（**0 额度**）\n")
    ok = 0
    for r in rows:
        d = api("companies/find", domain=r["domain"])
        time.sleep(3.0)          # 2026-12-17：放慢到 ~20 次/分，避免 429
        x = d.get("data") or {}
        if not d or d.get("errors"):
            # 接口层失败（网络/限流/额度）→ 不写 info_checked_on，下次重试
            code = (d.get("errors") or [{}])[0].get("code", "") if isinstance(d, dict) else ""
            print(f"  ? {r['domain'][:28]:<30}接口失败{('（HTTP %s）' % code) if code else ''}，留待重试")
            continue
        if not x:
            print(f"  · {r['domain'][:28]:<30}无数据")
            if a.commit:
                con.execute("UPDATE candidates SET info_checked_on=date('now') WHERE id=?", (r["id"],))
                con.commit()
            continue

        metrics = x.get("metrics") or {}
        size = metrics.get("employees") or ""
        cnt = metrics.get("employeesCount")
        country = (x.get("geo") or {}).get("country") or x.get("location") or ""
        parent = (x.get("parent") or {}).get("domain") or ""
        ultimate = (x.get("ultimateParent") or {}).get("domain") or ""
        tags = ",".join((x.get("tags") or [])[:5])
        founded = x.get("foundedYear")

        bits = []
        if size:
            bits.append(f"规模 {size}")
        if country:
            bits.append(f"国家 {country}")
        if parent or ultimate:
            bits.append(f"母公司域名 {parent or ultimate}")
        print(f"  ✓ {r['domain'][:28]:<30}" + (" | ".join(bits) or "（无规模/国家）"))
        ok += 1

        if a.commit:
            sets, vals = [], []
            if size:
                sets.append("company_size=?")
                vals.append(size)
            if cnt:
                sets.append("employees_count=?")
                vals.append(str(cnt))
            if country and not (r["location"] or "").strip():
                sets.append("location=?")
                vals.append(normalize_country(country))
            if tags:
                sets.append("industry_tags=?")
                vals.append(tags)
            if founded:
                sets.append("founded_year=?")
                vals.append(str(founded))
            sets.append("info_checked_on=date('now')")
            vals.append(r["id"])
            con.execute(f"UPDATE candidates SET {', '.join(sets)} WHERE id=?", vals)

            # 母公司：只记录，不擅自降级（降级由 ownership_check / 人工判断）
            if parent or ultimate:
                con.execute("""UPDATE candidates SET parent_co=COALESCE(parent_co, ?),
                    parent_evidence=COALESCE(parent_evidence,'')||
                      CASE WHEN COALESCE(parent_evidence,'')='' THEN '' ELSE ' | ' END
                      ||'Hunter company.parent='||?||' ultimateParent='||? WHERE id=?""",
                            (parent or ultimate, parent, ultimate, r["id"]))
            con.commit()

    con.close()
    print(f"\n拿到信息 {ok}/{len(rows)}" + ("" if a.commit else "（草稿模式，未写库）"))


if __name__ == "__main__":
    main()
