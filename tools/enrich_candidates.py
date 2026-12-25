"""
候选富化（机械层）

对 candidates 里有官网的条目做确定性取证：公司做什么、有没有舵机信号、
有没有公开邮箱、在用什么供应商。产出 facts 供上层写破冰句。

不写破冰句、不做判断——那是 agent 的活。

用法：
    python tools/enrich_candidates.py            # 富化全部 new 候选
    python tools/enrich_candidates.py --limit 20 # 只跑前 N 个
    python tools/enrich_candidates.py --report   # 看富化结果与评分
"""
import argparse
import re
import sqlite3
import ssl
import sys
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from country_norm import normalize_country  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}

DEFAULT_TIMEOUT = 10   # 单次请求超时：死站首页失败即熔断，子页不拖满 11×12s

# 不可能是客户的域名（代码托管、视频、学术页、社交）
JUNK_DOMAIN = re.compile(
    r"(github\.io|gitlab\.io|youtube\.com|youtu\.be|t\.me|linkedin\.com|"
    r"twitter\.com|x\.com|facebook\.com|instagram\.com|medium\.com|"
    r"blogspot\.|wordpress\.com|notion\.site|hackaday\.io|arxiv\.org|"
    r"google\.com|docs\.google|forms\.gle)", re.I)

# 舵机/关节信号词（出现说明确实在做关节设备）
SERVO_SIGNAL = re.compile(
    r"\b(servo|actuator|joint|gripper|robot arm|robotic arm|manipulator|"
    r"quadruped|biped|exoskeleton|gimbal|bionic|prosthe|animatronic)\b", re.I)

# 现用供应商信号
SUPPLIER_SIGNAL = {
    "FEETECH": r"feetech|sts3215|sts3032|st3020|scs?15",
    "DYNAMIXEL": r"dynamixel|robotis|\bxl-?320\b|\bxl-?430\b|\bax-?12",
    "HIWONDER": r"hiwonder|lx-?16a|\blx-?224\b",
    "HERKULEX": r"herkulex",
    "Savox": r"savox",
    "TowerPro": r"tower ?pro|sg90|mg996",
    "Waveshare": r"waveshare|st3215|sc09",
    "LeRobot": r"lerobot|so-?arm",
}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
BAD_EMAIL = re.compile(r"(noreply|no-reply|example\.|sentry|wixpress|\.png|\.jpg|"
                       r"yourdomain|@domain\.com|@email\.com|@2x|u003e|it-recht-kanzlei\.de|haendlerbund\.de|e-recht24\.de|trustedshops\.de)", re.I)
_PLACEHOLDER_LOCALS = {
    "first.last", "firstname.lastname", "john.doe", "jane.doe",
    "yourname", "user", "name", "test", "sample", "raspberry.pi",
}
_VALID_TLDS = set("""
com net org edu gov mil int info biz name pro aero coop museum jobs mobi travel tel asia cat post xxx
online site shop store tech ai io app dev cloud digital agency studio design solutions systems robotics
hardware parts tools electronics group global world company center support services network academy
engineering industries events finance capital energy medical health care food home auto cars bike
gmbh rocks bot test
us uk de fr it es nl be ch at pl cz sk hu ro bg gr se no dk fi ie pt lu lt lv ee si hr rs ua ru su
tr il ae sa qa kw bh om eg za ng ke gh in pk bd lk cn hk tw jp kr sg my th vn id ph au nz ca mx br
ar cl pe ec uy ve co tv me eu
""".split())


def _email_ok(email):
    """拦截占位假名 local 与非法/粘连 TLD（如 .commost/.comresponse/.en）。"""
    e = (email or "").strip().lower()
    if "@" not in e:
        return False
    local, _, dom = e.rpartition("@")
    base = local.split("+")[0]
    if not base or base in _PLACEHOLDER_LOCALS:
        return False
    if "." not in dom or dom.startswith(".") or dom.endswith(".") or ".." in dom:
        return False
    labels = dom.split(".")
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", lab) for lab in labels):
        return False
    return labels[-1] in _VALID_TLDS

ENRICH_COLS = """
ALTER TABLE candidates ADD COLUMN fetched INTEGER DEFAULT 0;
ALTER TABLE candidates ADD COLUMN title TEXT;
ALTER TABLE candidates ADD COLUMN summary TEXT;
ALTER TABLE candidates ADD COLUMN servo_hits INTEGER DEFAULT 0;
ALTER TABLE candidates ADD COLUMN suppliers TEXT;
ALTER TABLE candidates ADD COLUMN emails TEXT;
ALTER TABLE candidates ADD COLUMN score INTEGER DEFAULT 0;
ALTER TABLE candidates ADD COLUMN enriched_on TEXT;
"""


def ensure_cols(con):
    have = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    for line in ENRICH_COLS.strip().split(";"):
        line = line.strip()
        if not line:
            continue
        col = line.split("ADD COLUMN")[1].split()[0]
        if col not in have:
            con.execute(line)
    con.commit()


# ccTLD → 中文标准国名（2026-12-17：0 成本补空 location，仅当 location 为空时写入）
CCTLD_MAP = {
    ".de": "德国", ".fr": "法国", ".uk": "英国", ".it": "意大利", ".nl": "荷兰",
    ".pl": "波兰", ".jp": "日本", ".au": "澳大利亚", ".ca": "加拿大", ".ch": "瑞士",
    ".se": "瑞典", ".dk": "丹麦", ".es": "西班牙",
    ".cn": "中国", ".hk": "中国香港", ".tw": "中国台湾",
    ".ru": "俄罗斯", ".su": "俄罗斯", ".ir": "伊朗", ".in": "印度",
}


def cctld_country(domain):
    """按 ccTLD 推国家（.co.uk 命中 .uk）；认不出返回 ''"""
    d = (domain or "").strip().lower().rstrip(".")
    if not d or "." not in d:
        return ""
    for suf in sorted(CCTLD_MAP, key=len, reverse=True):
        if d == suf[1:] or d.endswith(suf):
            return normalize_country(CCTLD_MAP[suf])
    return ""


def connect(db_path=None):
    """短连接：WAL 模式保持原样，所有语句级等待统一 30s，避免并发写立刻 locked。
    --db 传影子库路径时所有读写都落该库；不传保持默认主库。"""
    con = sqlite3.connect(Path(db_path) if db_path else DB, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")
    return con


def fill_cc_tld(con):
    """只给 location 为空的候选补国别（已有值一律不动）"""
    rows = con.execute("""SELECT id, domain FROM candidates
                          WHERE TRIM(COALESCE(location,''))='' AND COALESCE(domain,'')<>''""").fetchall()
    n = 0
    for r in rows:
        cn = cctld_country(r["domain"])
        if cn:
            cur = con.execute("""UPDATE candidates SET location=? WHERE id=?
                                 AND TRIM(COALESCE(location,''))=''""", (cn, r["id"]))
            n += cur.rowcount
    con.commit()
    return n


def fetch(url, timeout=DEFAULT_TIMEOUT):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return r.read().decode("utf-8", "ignore")


def text_of(html):
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))


def deobfuscate(text):
    """常见的反爬写法还原：info [at] domain.com / info(at)domain.com"""
    t = re.sub(r"\s*[\[（(]\s*(at|@)\s*[\]）)]\s*", "@", text, flags=re.I)
    t = re.sub(r"\s+(at)\s+", "@", t, flags=re.I) if "@" not in t else t
    t = re.sub(r"\s*[\[（(]\s*(dot|\.)\s*[\]）)]\s*", ".", t, flags=re.I)
    return t


def pick_emails(html, text):
    text = deobfuscate(text)
    cand = set(EMAIL_RE.findall(html))
    cand |= set(EMAIL_RE.findall(text))
    out = []
    for e in cand:
        e = e.strip(".,;:()<>\"'")
        if BAD_EMAIL.search(e) or len(e) > 64 or not _email_ok(e):
            continue
        dom = e.split("@")[1].lower()
        out.append((e, dom))
    return out


def enrich_one(rec):
    dom = (rec["domain"] or "").strip().lower()
    if not dom:
        return None
    if JUNK_DOMAIN.search(dom):
        return {"junk": True}
    base = dom if dom.startswith("http") else "https://" + dom
    # 实测：单看 homepage 漏邮箱严重，contact/imprint/imprint 类页面命中率高得多
    pages = [base]
    for path in ("/contact", "/contact-us", "/about", "/about-us",
                 "/impressum", "/legal", "/legal-notice", "/team",
                 "/company", "/support"):
        pages.append(base.rstrip("/") + path)
    html_all, text_all, ok = "", "", 0
    for idx, u in enumerate(pages):
        try:
            h = fetch(u, timeout=DEFAULT_TIMEOUT)
            html_all += h
            text_all += text_of(h) + " "
            ok += 1
            # 已有本域邮箱就不再往后翻，省时间
            if ok >= 2 and re.search(r"[A-Za-z0-9._%+\-]+@" + re.escape(dom.split(".")[-2]), html_all):
                break
        except urllib.error.HTTPError:
            # 主机在线（403/404/405 等反爬或重定向异常）：保留原行为，继续试子页
            continue
        except Exception:
            # 首页非 HTTP 的网络级失败（DNS/连接被拒/超时/SSL/URLError）→ 立即熔断
            if idx == 0:
                return {"error": "站点不可达"}
            continue
        time.sleep(0.6)
    if ok == 0:
        return {"error": "站点不可达"}

    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html_all, re.S | re.I)
    if m:
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1))).strip()[:120]
    desc = ""
    m = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)',
                  html_all, re.I) or \
        re.search(r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)',
                  html_all, re.I)
    if m:
        desc = re.sub(r"\s+", " ", m.group(1)).strip()[:260]

    servo_hits = len(SERVO_SIGNAL.findall(text_all))
    sups = [k for k, pat in SUPPLIER_SIGNAL.items() if re.search(pat, text_all, re.I)]
    mails = [e for e, d in pick_emails(html_all, text_all)
             if dom.split(".")[-2] in d or dom in d]      # 只留本域邮箱
    if not mails:
        mails = [e for e, d in pick_emails(html_all, text_all)][:3]

    score = 0
    score += 3 if servo_hits >= 5 else (2 if servo_hits >= 1 else 0)
    score += 2 if mails else 0
    score += 1 if title else 0
    score += 1 if sups else 0

    return {"title": title, "summary": desc, "servo_hits": servo_hits,
            "suppliers": ",".join(sups), "emails": ",".join(sorted(set(mails))[:4]),
            "score": score, "ok_pages": ok}


def _source_order_sql(con):
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    except Exception:
        cols = set()
    if "source" in cols:
        return "CASE WHEN COALESCE(source,'')='mailbox_redirect' THEN 0 ELSE 1 END"
    return "NULL"


def run(limit=200, domains=None, db_path=None, workers=5):
    """并发抓不同域名（网络层），数据库 UPDATE/commit 只在主线程逐行完成。
    workers=1 时退化为串行；enrich_one 保持纯网络函数，不碰 SQLite。"""
    try:
        workers = max(1, int(workers))
    except (TypeError, ValueError):
        workers = 5
    con = connect(db_path)
    ensure_cols(con)
    _src = _source_order_sql(con)
    if domains:
        ph = ",".join("?" * len(domains))
        rows = con.execute(f"""SELECT * FROM candidates
                               WHERE domain IN ({ph})
                               ORDER BY {_src}, COALESCE(servo_hits,0) DESC""",
                           tuple(domains)).fetchall()
    else:
        rows = con.execute(f"""SELECT * FROM candidates
                              WHERE status='new' AND COALESCE(fetched,0)=0
                              ORDER BY {_src}, (domain<>'') DESC, stars DESC LIMIT ?""",
                           (limit,)).fetchall()
    rows = [dict(r) for r in rows]
    n_cc = fill_cc_tld(con)
    if n_cc:
        print(f"ccTLD 自动补国家：{n_cc} 条（仅补空 location）")
    print(f"待富化 {len(rows)} 条（workers={workers}）\n")
    done = junk = err = 0

    def _apply(r, res):
        """主线程调用：逐行短事务落盘，绝不跨线程共用连接。"""
        nonlocal done, junk, err
        if res is None:
            return
        if res.get("junk"):
            con.execute("UPDATE candidates SET status='rejected',note=? ,fetched=1 WHERE id=?",
                        ("非公司域名（代码托管/视频/学术/社交）", r["id"]))
            con.commit()          # 单行短事务：立刻释放写锁
            junk += 1
            print(f"  ✗ {r['name'][:26]:<28}{r['domain']:<26}非公司域名")
            return
        if res.get("error"):
            con.execute("UPDATE candidates SET note=?,fetched=1 WHERE id=?",
                        (res["error"], r["id"]))
            con.commit()          # 单行短事务：立刻释放写锁
            err += 1
            print(f"  ⚠ {r['name'][:26]:<28}{r['domain']:<26}{res['error']}")
            return
        con.execute("""UPDATE candidates SET fetched=1,title=?,summary=?,servo_hits=?,
                       suppliers=?,emails=?,score=?,enriched_on=date('now') WHERE id=?""",
                    (res["title"], res["summary"], res["servo_hits"],
                     res["suppliers"], res["emails"], res["score"], r["id"]))
        if not (r["location"] or "").strip():
            _cn = cctld_country(r["domain"])
            if _cn:
                con.execute("""UPDATE candidates SET location=? WHERE id=?
                               AND TRIM(COALESCE(location,''))=''""", (_cn, r["id"]))
        con.commit()              # 单家成功立刻提交，不把整批写事务挂着
        done += 1
        flag = "✅" if res["servo_hits"] >= 5 and res["emails"] else ("△" if res["servo_hits"] else "·")
        print(f"  {flag} {r['name'][:26]:<28}{(r['domain'] or '')[:26]:<28}"
              f"舵机词{res['servo_hits']:<3}分{res['score']:<2}"
              f"{('邮箱:' + res['emails'][:34]) if res['emails'] else '无邮箱'}")

    if workers <= 1 or len(rows) <= 1:
        for r in rows:
            try:
                res = enrich_one(r)
            except Exception:
                res = {"error": "站点不可达"}
            _apply(r, res)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(enrich_one, r): r for r in rows}
            for fut in as_completed(futs):
                r = futs[fut]
                try:
                    res = fut.result()
                except Exception:
                    res = {"error": "站点不可达"}
                _apply(r, res)
    con.commit()
    print(f"\n富化 {done} 条，判非公司 {junk} 条，不可达 {err} 条")
    con.close()


def report(db_path=None):
    con = connect(db_path)
    ensure_cols(con)
    print("=== 富化结果（按分数）===")
    for r in con.execute("""SELECT * FROM candidates WHERE COALESCE(fetched,0)=1
                            AND status NOT IN ('rejected','parked_qdd') ORDER BY score DESC, stars DESC LIMIT 25"""):
        print(f"\n[{r['id']}] {r['name'][:34]}  ({r['domain']})  分{r['score']}")
        if r["title"]:
            print(f"     标题 {r['title'][:88]}")
        if r["summary"]:
            print(f"     简介 {r['summary'][:88]}")
        print(f"     信号 舵机词{r['servo_hits']}  供应商[{r['suppliers'] or '—'}]"
              f"  邮箱[{r['emails'] or '—'}]")
    print("\n=== 未富化 ===")
    for r in con.execute("""SELECT id,name,domain,note FROM candidates
                            WHERE COALESCE(fetched,0)=0 OR status='rejected' LIMIT 12"""):
        print(f"  [{r['id']}] {r['name'][:30]:<32}{(r['domain'] or '—'):<26}{r['note'] or ''}")
    con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--domains", default="", help="只跑指定域名（逗号分隔）")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--cc-tld", action="store_true", help="只做 ccTLD 免费补国家（location 为空才填）")
    ap.add_argument("--db", default="", help="指定 SQLite 库路径（默认主库 02-线索/leads.db）")
    ap.add_argument("--workers", type=int, default=5, help="域名级并发数（默认 5；1=纯串行便于排查）")
    a = ap.parse_args()
    db_path = Path(a.db) if a.db else None
    if a.cc_tld:
        con = connect(db_path)
        ensure_cols(con)
        n = fill_cc_tld(con)
        print(f"ccTLD 自动补国家：{n} 条")
        con.close()
    elif a.report:
        report(db_path)
    else:
        doms = [d.strip() for d in a.domains.split(",") if d.strip()] if a.domains else None
        run(a.limit, domains=doms, db_path=db_path, workers=a.workers)
