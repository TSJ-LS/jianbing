"""
每日候选挖掘（机械层）

只做确定性的事：从多个源抓「可能是客户的公司」写进 candidates 表。
不做判断、不写破冰句——那些交给 agent 富化阶段。

用法：
    python tools/harvest_daily.py              # 抓新候选
    python tools/harvest_daily.py --report     # 看待富化候选
    python tools/harvest_daily.py --stats      # 看漏斗

源（按 2026-12-09 实测可用性启用）：
    github_org   开源机器人生态的组织账号 → 公司官网/邮箱/公司名都能拿到
    github_user  star 较高的个人硬件作者（部分是独立卖家）
    （众筹 Kickstarter/Indiegogo/CrowdSupply 实测 403，暂不启用）
    （ATS 招聘需先有公司 slug，暂不启用）
"""
import argparse
import json
import os
import re
import sqlite3
import ssl
import sys
import time
import datetime
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
from doms import root_domain
DB = ROOT / "02-线索" / "leads.db"

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept": "application/vnd.github+json"}


def _load_github_token():
    """环境变量优先，其次读项目 .env 的 GITHUB_TOKEN；都没有则静默匿名。"""
    tok = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if tok:
        return tok
    envp = ROOT / ".env"
    try:
        for line in envp.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:].strip()
            if line.startswith("GITHUB_TOKEN="):
                v = line.split("=", 1)[1].strip().strip('"').strip("'")
                if v:
                    return v
    except Exception:
        pass
    return ""


GH_TOKEN = _load_github_token()


def _gh_headers():
    h = dict(UA)
    if GH_TOKEN:
        h["Authorization"] = f"Bearer {GH_TOKEN}"
    return h


class RateLimited(Exception):
    """GitHub 403/429 限流：带上 X-RateLimit-Reset，调用方直接退出不 sleep。"""
    def __init__(self, reset="", message=""):
        super().__init__(message or "github rate limit")
        self.reset = str(reset or "")
        self.message = message or "github rate limit"


def _fmt_reset(ts):
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ts or "未知"


def _is_rate_limited(e):
    """Remaining==0 / Retry-After / 403·429 响应体含 rate limit —— 三者之一即限流。"""
    h = getattr(e, "headers", None) or {}
    if (h.get("X-RateLimit-Remaining") or "").strip() == "0":
        return True
    if h.get("Retry-After"):
        return True
    if e.code in (403, 429):
        try:
            body = e.read().decode("utf-8", "ignore")[:800]
        except Exception:
            body = ""
        low = body.lower()
        return "rate limit" in low or "too many requests" in low
    return False


def gh(url, retries=3):
    for i in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=_gh_headers()),
                                        timeout=25, context=CTX) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if _is_rate_limited(e):
                reset = (e.headers.get("X-RateLimit-Reset") or "") if e.headers else ""
                raise RateLimited(reset, f"HTTP {e.code} rate limit") from e
            if e.code in (403, 429) and i < retries - 1:
                time.sleep(5)
                continue
            raise
        except Exception:
            if i < retries - 1:
                time.sleep(5)
                continue
            raise

# 生态词：都是「必用总线舵机」的设备形态
# 按生态/设备形态分组，每天轮换一组——避免天天跑同一批把 GitHub 池子抽干
QUERY_SETS = {
    "arm": ["SO-ARM100", "SO-ARM101", "lerobot arm", "koch robot arm",
            "aloha robot arm", "6-dof servo arm", "desktop robot arm", "so101 arm"],
    "legged": ["quadruped servo", "robot dog servo", "biped robot servo",
               "hexapod servo", "robot leg actuator", "boston dynamics servo diy"],
    "hand": ["dexterous hand servo", "robot gripper servo", "bionic hand servo",
             "prosthetic hand servo", "three finger gripper"],
    "vendor": ["feetech servo", "sts3215", "bus servo arm", "openarm",
               "servo controller pca9685", "robot arm kit"],
    "edu": ["educational robot kit servo", "stem robot arm", "humanoid robot kit",
            "animatronic servo", "camera gimbal servo"],
}
# 默认取当天轮换的一组；--set 可指定
DAY_ORDER = ["arm", "vendor", "legged", "hand", "edu"]
QUERIES = QUERY_SETS["arm"]

# 我们自己就是这几家生态的供给方/竞品，不挖
EXCLUDE = {
    "feetech", "robotis", "hiwonder", "waveshareteam", "seeed", "adafruit",
    "sparkfun", "pololu", "dfrobot", "unitreerobotics",  # Unitree 自研电机，不是舵机买家
    "leggedrobotics", "huggingface", "lerobot", "source-robotics", "roboninecom",
}

DDL = """
CREATE TABLE IF NOT EXISTS candidates (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  source     TEXT NOT NULL,
  handle     TEXT NOT NULL,
  repo       TEXT,
  name       TEXT,
  domain     TEXT,
  website    TEXT,
  company    TEXT,
  location   TEXT,
  gh_email   TEXT,
  bio        TEXT,
  stars      INTEGER,
  status     TEXT DEFAULT 'new',
  note       TEXT,
  found_on   TEXT,
  UNIQUE(source, handle)
);
"""


def domain_of(url):
    if not url:
        return ""
    u = url.strip().lower()
    u = re.sub(r"^https?://", "", u).split("/")[0].split("?")[0]
    return u if "." in u else ""


def ensure(con):
    con.executescript(DDL)
    con.commit()


def known(con):
    """已入库/已排除的域名与名称，用于去重"""
    doms, names = set(), set()
    for t in ("leads", "search_log"):
        try:
            for (d,) in con.execute(f"SELECT LOWER(COALESCE(domain,'')) FROM {t}"):
                if d:
                    doms.add(d.replace("www.", ""))
        except sqlite3.OperationalError:
            pass
    # 2026-12-14：原来只查 leads / search_log，**完全没查 candidates** ——
    # 等于 GitHub 源可以重复插入 Tavily 已抓过的公司。补上，并统一按主域归一。
    try:
        for (d,) in con.execute("SELECT COALESCE(root_domain,domain) FROM candidates"):
            if d:
                doms.add(root_domain(d))
    except sqlite3.OperationalError:
        pass
    doms = {root_domain(d) for d in doms if d}
    for (n,) in con.execute("SELECT LOWER(COALESCE(company,'')) FROM leads"):
        if n:
            names.add(n)
    return doms, names


def run(setname=None):
    global QUERIES
    if setname:
        QUERIES = QUERY_SETS[setname]
    else:
        # 周一到周五轮换，周末用 vendor 组补货
        import datetime
        wd = datetime.date.today().weekday()
        QUERIES = QUERY_SETS[DAY_ORDER[wd % len(DAY_ORDER)]]
    print(f"今日查询组：{[k for k,v in QUERY_SETS.items() if v is QUERIES][0]}  ({len(QUERIES)} 条)")
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure(con)
    today = date.today().isoformat()
    doms, names = known(con)

    added, skipped = 0, 0
    try:
        seen = {}
        for q in QUERIES:
            url = ("https://api.github.com/search/repositories?q="
                   + urllib.parse.quote(q) + "&sort=stars&per_page=25")
            try:
                d = gh(url)
            except RateLimited:
                raise
            except Exception as e:
                print(f"  ✗ {q:<20}{type(e).__name__}")
                time.sleep(8)
                continue
            items = d.get("items", [])
            for it in items:
                o = it["owner"]
                login = o["login"]
                if login.lower() in EXCLUDE:
                    continue
                prev = seen.get(login)
                if prev is None or it["stargazers_count"] > prev["stars"]:
                    seen[login] = {"login": login, "type": o["type"],
                                   "repo": it["full_name"],
                                   "stars": it["stargazers_count"],
                                   "desc": (it.get("description") or "")[:200]}
            print(f"  {q:<20}{len(items):>3} 仓，owner 累计 {len(seen)}")
            time.sleep(7)          # 搜索 API 未认证 10 次/分钟

        # 组织优先；个人只取 star≥100（低 star 基本是学生作业，不是采购方）
        picked = [v for v in seen.values()
                  if v["type"] == "Organization" or v["stars"] >= 100]
        print(f"\n候选 owner {len(picked)} 个（组织 "
              f"{sum(1 for v in picked if v['type']=='Organization')}）")

        for v in picked:
            if con.execute("SELECT 1 FROM candidates WHERE source=? AND handle=?",
                           ("github", v["login"])).fetchone():
                skipped += 1
                continue
            # 拉个人/组织资料：官网、公司名、邮箱、所在地都在这里
            try:
                prof = gh(f"https://api.github.com/users/{v['login']}")
                time.sleep(1.2)
            except RateLimited:
                raise
            except Exception as e:
                prof = {}
                print(f"     ⚠ profile {v['login']}: {type(e).__name__}")
            web = prof.get("blog") or ""
            dom = domain_of(web)
            if dom and dom.replace("www.", "") in doms:
                skipped += 1
                continue
            # OR IGNORE：root_domain 唯一索引挡住重复时静默跳过，不让 cron 崩
            cur = con.execute("""INSERT OR IGNORE INTO candidates
                (source,handle,repo,name,domain,website,company,location,gh_email,
                 bio,stars,status,found_on,root_domain,tree_node_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,'new',?,?,?)""",
                ("github", v["login"], v["repo"], prof.get("name") or v["login"],
                 dom, web, prof.get("company") or "", prof.get("location") or "",
                 prof.get("email") or "", (v["desc"] or prof.get("bio") or "")[:200],
                 v["stars"], today, root_domain(dom), "ecosystem/opensource-gh"))
            if cur.rowcount:
                added += 1
                # 2026-12-14 补：新行也要挂多树标签，否则 report 的跨树统计与剪枝会漏这个源
                con.execute("""INSERT OR IGNORE INTO candidate_nodes
                    (candidate_id, tree_node_id, hit_on) VALUES (?,?,?)""",
                            (cur.lastrowid, "ecosystem/opensource-gh", today))
    except RateLimited as e:
        # 2026-12-18：命中小时级限额直接保存已抓结果并退出，不 sleep 等 reset
        con.commit()
        print(f"\n⚠ GitHub 限流（{e.message}）：本次已入库 {added} 条、跳过 {skipped} 条；"
              f"配额 reset {_fmt_reset(e.reset)}（本地时间），不等待、优雅退出，稍后重跑即可续。")
        print(f"库内候选 {con.execute('SELECT COUNT(*) FROM candidates').fetchone()[0]} 条")
        con.close()
        return
    con.commit()

    total = con.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
    news = con.execute("SELECT COUNT(*) FROM candidates WHERE status='new'").fetchone()[0]
    print(f"\n新增 {added} 条，跳过（已存在）{skipped} 条")
    print(f"库内候选 {total} 条，其中待富化 {news} 条")

    print("\n本次新增里有官网的：")
    for r in con.execute("""SELECT name,domain,stars,substr(bio,1,56)
                            FROM candidates WHERE found_on=? ORDER BY stars DESC""", (today,)):
        print(f"  {'✓' if r[1] else '·'} {r[0][:26]:<28}{(r[1] or '无官网')[:28]:<30}★{r[2]:<5}{r[3] or ''}")
    con.close()


def report():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure(con)
    rows = con.execute("""SELECT * FROM candidates WHERE status='new'
                          ORDER BY (domain<>'') DESC, stars DESC""").fetchall()
    if not rows:
        print("没有待富化候选。先跑 python tools/harvest_daily.py")
        return
    print(f"=== 待富化 {len(rows)} 条 ===")
    ok = sum(1 for r in rows if r["domain"])
    print(f"其中有官网 {ok} 条（无官网的需人工判断是否值得挖）\n")
    for r in rows:
        print(f"[{r['id']}] {r['name'][:30]:<32}{r['domain'] or '—':<30}★{r['stars']}")
        if r["bio"]:
            print(f"      {r['bio'][:96]}")
        if r["location"]:
            print(f"      位置 {r['location']}")
    con.close()


def stats():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure(con)
    print("=== 候选漏斗 ===")
    for r in con.execute("SELECT status, COUNT(*) n FROM candidates GROUP BY status ORDER BY n DESC"):
        print(f"  {r['status']:<12}{r['n']}")
    print(f"\n合计 {con.execute('SELECT COUNT(*) FROM candidates').fetchone()[0]} 条")
    print("\n按日期：")
    for r in con.execute("""SELECT found_on, COUNT(*) n FROM candidates
                            GROUP BY found_on ORDER BY found_on DESC LIMIT 7"""):
        print(f"  {r['found_on']}  {r['n']} 条")
    con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--set", choices=list(QUERY_SETS), help="指定查询组")
    a = ap.parse_args()
    if a.report:
        report()
    elif a.stats:
        stats()
    else:
        run(a.set)
