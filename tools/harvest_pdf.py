"""
D 轨道：搜索 API + PDF 规格书反查（找「用舵机的设备商」，不是「卖舵机的厂」）

搜索后端优先级：
    1) .env 里的 TAVILY_API_KEY / SERPER_API_KEY
    2) Hermes 配置里现成的 tavily key（零额外成本）
    都没有 → 明确报错退出，不静默空跑

⚠️ 实测（2026-12-11）：
    Google 系跑 `filetype:pdf "stall torque" servo` 命中的是**舵机厂自己的 datasheet**、
    学术论文、中国厂商 —— 方向反了。
    Tavily 同样查询返回 **PTZ 云台 / 相机摇臂 / 机械臂设备商的手册**
    （j-systems / sekidorc / movicom / telemetrics / phase），这才是买家。

用法：
    python tools/harvest_pdf.py --test        # 只跑查询看良率，不写库
    python tools/harvest_pdf.py               # 跑全部查询组，写 candidates
    python tools/harvest_pdf.py --set gimbal
"""
import argparse
import io
import json
import re
import sqlite3
import ssl
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
from doms import root_domain
import web_search_client as wsc

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}

# 实测污染源：说明书聚合站、论文库、电商、以及「卖舵机/卖零件的」本身
EXCLUDE_DOMAINS = [
    "manualslib.com", "pdf-manuals.com", "manualsonline.com", "manuals.plus",
    "datasheetcafe.com", "alldatasheet.com", "scribd.com", "cults3d.com",
    "arxiv.org", "researchgate.net", "ieee.org", "mdpi.com", "ijirset.com",
    "arjonline.org", "asee.org", "sciencedirect.com",
    "aliexpress.com", "amazon.com", "ebay.com", "alibaba.com", "made-in-china.com",
    "servocity.com", "pololu.com", "robotis.com", "waveshare.com", "vxb.com",
    "hobbyking.com", "robotshop.com",
    # 2026-12-11 实测新增：论文站 / CDN / 零件商漏网
    "ijert.org", "ijcrt.org", "ijirt.org", "escholarship.org", "semanticscholar.org",
    "s3waas.gov.in", "djicdn.com", "av-iq.com", "uctronics.com", "freenove.com",
    "axis.com", "equinor.com", "squarespace.com",
]
BLOCK = re.compile("|".join(d.replace(".", r"\.") for d in EXCLUDE_DOMAINS), re.I)

# 反向设计：先锁设备类型（会用到舵机的东西），而不是搜「舵机」
QUERY_SETS = {
    "gimbal": [
        'filetype:pdf camera gimbal OR pan tilt head user manual servo specifications',
        'filetype:pdf PTZ head OR pan and tilt servo motor installation manual',
    ],
    "prosthetic": [
        'filetype:pdf prosthetic hand OR bionic hand OR orthosis servo user manual',
        'filetype:pdf exoskeleton hand actuator servo technical specification',
    ],
    "animatronic": [
        'filetype:pdf animatronic figure OR show control servo user manual',
        'filetype:pdf stage motion OR puppet mechanism servo datasheet',
    ],
    "fixture": [
        'filetype:pdf test fixture OR inspection jig servo positioning user manual',
    ],
    "arm": [
        'filetype:pdf desktop robot arm OR educational arm servo user manual',
    ],
}

EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
BAD_MAIL = re.compile(r"(noreply|no-reply|example\.|sentry|wixpress|@2x|\.png|\.jpg|it-recht-kanzlei\.de|haendlerbund\.de|e-recht24\.de|trustedshops\.de)", re.I)
TORQUE = re.compile(r"(\d+(?:\.\d+)?)\s*(kgf?[·.]?cm|kg[\s·.]?cm|N[·.]?m)", re.I)


def load_key():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            for nm in ("TAVILY_API_KEY", "SERPER_API_KEY"):
                if line.startswith(nm + "=") and line.split("=", 1)[1].strip():
                    return nm.split("_")[0].lower(), line.split("=", 1)[1].strip()
    cfg = Path.home() / "AppData/Local/hermes/config.yaml"
    if cfg.exists():
        m = re.search(r"tavily:\s*(tvly-\S+)",
                      cfg.read_text(encoding="utf-8", errors="ignore"))
        if m:
            return "tavily", m.group(1)
    return "", ""


def tavily(q, key, n=10):
    body = json.dumps({"query": q, "max_results": n, "search_depth": "advanced",
                       "exclude_domains": EXCLUDE_DOMAINS}).encode()
    req = urllib.request.Request("https://api.tavily.com/search", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer " + key}, method="POST")
    with urllib.request.urlopen(req, timeout=45) as r:
        return [x.get("url", "") for x in json.loads(r.read()).get("results", [])]


def serper(q, key, n=10):
    body = json.dumps({"q": q, "num": n}).encode()
    req = urllib.request.Request("https://google.serper.dev/search", data=body,
                                 headers={"X-API-KEY": key,
                                          "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return [x.get("link", "") for x in json.loads(r.read()).get("organic", [])]


def dom_of(url):
    u = re.sub(r"^https?://", "", url).split("/")[0].lower()
    return u[4:] if u.startswith("www.") else u


def pdf_text(url, max_pages=4):
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=40, context=CTX) as r:
            raw = r.read()
        if not raw.startswith(b"%PDF"):
            return "", 0
        from pypdf import PdfReader
        rd = PdfReader(io.BytesIO(raw))
        n = len(rd.pages)
        chunks = []
        for i in list(range(min(max_pages, n))) + list(range(max(0, n - 2), n)):
            try:
                chunks.append(rd.pages[i].extract_text() or "")
            except Exception:
                continue
        return " ".join(chunks), n
    except Exception:
        return "", 0


def run(test_only=False, only_set=None):
    backend, key = load_key()
    if not key and not wsc.has_deepseek_key():
        print("❌ 没有可用的搜索 key（Tavily 与 DeepSeek Search 均未配置）")
        print("   优先在 .env 写 TAVILY_API_KEY=<key>（Hermes 已配的那个也能用）")
        print("   或配置 DEEPSEEK_API_KEY 走 DeepSeek Search")
        return 2
    if key:
        print("搜索后端：" + backend + "（Tavily 失败自动降级 DeepSeek Search）")
    else:
        print("搜索后端：deepseek_search（未配置 Tavily key）")

    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    # enrich 才会建这些列；本模块可能先跑，先补上避免 no such column
    cols = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    for c, t in (("contact_url", "TEXT"), ("emails", "TEXT"), ("fetched", "INTEGER DEFAULT 0")):
        if c not in cols:
            con.execute("ALTER TABLE candidates ADD COLUMN %s %s" % (c, t))
    con.commit()
    have = {r[0].lower() for r in con.execute(
        "SELECT LOWER(COALESCE(domain,'')) FROM leads")}
    have |= {r[0].lower() for r in con.execute(
        "SELECT LOWER(COALESCE(domain,'')) FROM candidates")}

    sets = [only_set] if only_set else list(QUERY_SETS)
    st = {"q": 0, "res": 0, "blocked": 0, "known": 0, "pdf": 0, "mail": 0, "added": 0}
    found = {}

    for sn in sets:
        for q in QUERY_SETS[sn]:
            try:
                if backend == "serper":
                    urls = serper(q, key)
                else:
                    items, _used = wsc.search_with_fallback(
                        q, tavily_keys=([key] if key else []), limit=10, allow_fallback=True)
                    urls = [x.get("url", "") for x in items or []]
            except Exception as e:
                print(f"  ✗ {sn}: {type(e).__name__} {str(e)[:60]}")
                continue
            st["q"] += 1
            for url in urls:
                if not url:
                    continue
                st["res"] += 1
                dom = dom_of(url)
                if not dom or BLOCK.search(dom):
                    st["blocked"] += 1
                    continue
                if dom in have:
                    st["known"] += 1
                    continue
                rec = found.setdefault(dom, {"urls": [], "emails": set(),
                                             "torque": set(), "pages": 0, "set": sn})
                rec["urls"].append(url)
            time.sleep(1.2)

    print("\n查询 %d 次 → 结果 %d 条 → 排除污染源 %d → 已知 %d → 新域名 %d"
          % (st["q"], st["res"], st["blocked"], st["known"], len(found)))

    for dom, rec in list(found.items())[:25]:
        for u in [x for x in rec["urls"] if x.lower().endswith(".pdf")][:2]:
            txt, n = pdf_text(u)
            if not txt:
                continue
            st["pdf"] += 1
            rec["pages"] = max(rec["pages"], n)
            for e in EMAIL.findall(txt):
                if not BAD_MAIL.search(e) and dom.split(".")[0][:6] in e.lower():
                    rec["emails"].add(e)
            for m in TORQUE.finditer(txt):
                rec["torque"].add(m.group(0)[:16])
        if rec["emails"]:
            st["mail"] += 1

    usable = sum(1 for r in found.values() if r["emails"] or r["torque"])
    print("解析成功 PDF %d 份 → 有邮箱的域名 %d 个 → 有邮箱或扭矩 %d 个"
          % (st["pdf"], st["mail"], usable))
    if found:
        print("\n有效良率：%d/%d = %.0f%%（口径：新域名中 PDF 抽到邮箱或扭矩的比例）"
              % (usable, len(found), usable / len(found) * 100))
    print()
    for dom, rec in list(found.items())[:15]:
        print("  %-32s页%-4s%-36s%s" % (
            dom[:30], rec["pages"],
            ",".join(sorted(rec["emails"]))[:34] or "—",
            "/".join(sorted(rec["torque"]))[:22]))

    if test_only:
        print("\n（--test：不写库）")
        con.close()
        return 0

    today = date.today().isoformat()
    for dom, rec in found.items():
        # PDF 只负责「证明这家确实做这类设备」；邮箱由 enrich_candidates 去官网抓。
        # 实测：设备手册里印邮箱的只有约 10%，但域名本身大多是对口公司。
        if rec["pages"] < 1:
            continue
        # 2026-12-14 补：root_domain 必填，否则部分唯一索引拦不住主域重复；
        # 同时补写 candidate_nodes 标签，多树统计才不漏这个源。
        cur = con.execute("""INSERT OR IGNORE INTO candidates
            (source,handle,repo,name,domain,website,company,location,gh_email,
             bio,stars,status,found_on,fetched,emails,contact_url,
             tree_node_id,root_domain)
            VALUES ('pdf',?,'',?,?,?,'','','',?,0,'enriched',?,1,?,?,?,?)""",
                    (dom, dom.split(".")[0].capitalize(), dom, "https://" + dom,
                     "PDF 规格书反查（%s）扭矩 %s" % (rec["set"],
                                                  "/".join(sorted(rec["torque"]))[:60]),
                     today, ",".join(sorted(rec["emails"]))[:120], rec["urls"][0],
                     "ecosystem/pdf-manual", root_domain(dom)))
        if cur.rowcount and cur.lastrowid:
            st["added"] += 1
            con.execute("""INSERT OR IGNORE INTO candidate_nodes
                (candidate_id, tree_node_id, hit_on) VALUES (?,?,?)""",
                        (cur.lastrowid, "ecosystem/pdf-manual", today))
    con.commit()
    print("\n入库 %d 条（source=pdf）" % st["added"])
    con.close()
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--set", choices=list(QUERY_SETS))
    a = ap.parse_args()
    sys.exit(run(a.test, a.set))
