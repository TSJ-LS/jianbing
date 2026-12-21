"""
CH-A19 竞品缺货监控（时机雷达）

每周跑一次，盯分销商站内的 DYNAMIXEL / HerkuleX / Hiwonder / FEETECH 等竞品舵机是否断货。
断货 = 客户眼前有刚需，此刻递替代方案的成功率远高于盲发。

用法：
    python tools/stock_watch.py              # 巡检 + 落库
    python tools/stock_watch.py --report     # 只看本次新增的缺货（销售可用）
    python tools/stock_watch.py --status     # 看监控清单覆盖情况

设计原则：
  1. 能用结构化接口就不用 HTML（Shopify products.json / Woo Store API）
  2. 解析不出状态就记 error，不猜、不默认「有货」
  3. 只在「上次有 → 这次没有」时报警（避免每次都刷同一条）
"""
import argparse
import json
import os
import re
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
CONF = Path(__file__).resolve().parent / "stock_watch.json"

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept": "application/json,text/html,*/*",
      "Accept-Language": "en-US,en;q=0.9"}


def fetch(url, timeout=30, retries=5, accept=None):
    """带重试：Shopify / Cloudflare 会返 429/503，退避后重试。
    实测一次性打 6 个集合页必被 429，必须放慢 + 重试。"""
    last = None
    for i in range(retries):
        try:
            hdrs = dict(UA)
            if accept:
                # 实测：给 PrestaShop 发 Accept: application/json 会返回另一种
                # 页面变体（142KB、无 schema 标记），HTTP 200 但内容不对。
                hdrs["Accept"] = accept
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
                return r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 502, 503) and i < retries - 1:
                ra = e.headers.get("Retry-After")
                wait = int(ra) + 3 if (ra or "").isdigit() else 30 * (i + 1)
                print(f"      ⏳ HTTP {e.code}，{wait}s 后重试（{i+1}/{retries}）")
                time.sleep(wait)
                continue
            raise
        except Exception as e:
            last = e
            if i < retries - 1:
                time.sleep(5)
                continue
            raise
    raise last


def fetch_checked(url, must_contain, min_kb=100, timeout=30, tries=3, accept=None):
    """HTTP 200 也可能是限流残页——内容不达标就等一会儿重取。
    实测 MCHobby 会返 142KB 的无 schema 残页（正常 157KB）。"""
    for i in range(tries):
        body = fetch(url, timeout=timeout, accept=accept)
        if must_contain in body and len(body) // 1024 >= min_kb:
            return body
        if i < tries - 1:
            wait = 20 * (i + 1)
            print(f"      ⏳ 疑似残页（{len(body)//1024}KB，缺标记），{wait}s 后重取")
            time.sleep(wait)
    raise RuntimeError(f"连续 {tries} 次拿到残页（最后 {len(body)//1024}KB），放弃")


def is_servo(title):
    """只留「舵机本体」，滤掉驱动板/支架/轮毂/稳压模块这类配件。
    实测：Woo 站搜 'servo' 会返回 Servo Driver / Servo pHAT / 稳压模块。"""
    import html as htmllib
    t = htmllib.unescape(title or "").lower()
    if not re.search(r"servo|dynamixel|herkulex|actuator", t):
        return False
    if re.search(r"driver|shield|hat\b|bracket|wheel|horn|regulator|header|"
                 r"\bboard\b|cable|adapter|mount|screw|breakout|module|tester|"
                 r"power supply|rail|sdk|frame|case|screw|kit for", t):
        return False
    return True


def clean(title):
    import html as htmllib
    return re.sub(r"\s+", " ", htmllib.unescape(title or "")).strip()


# ─────────────────────────── 适配器 ───────────────────────────

def adapter_shopify(store):
    """Shopify：/products.json 有 available 布尔值，最可靠。

    两种模式：
      collections: [...]  → /collections/<h>/products.json（实测部分站会 429）
      all: true           → /products.json 分页后本地过滤（robotis.us 集合接口 429，
                            但根接口 200，退而用这个）
    """
    out = []
    if store.get("all"):
        for page in range(1, store.get("max_pages", 5) + 1):
            url = f"https://{store['domain']}/products.json?limit=250&page={page}"
            prods = json.loads(fetch(url)).get("products", [])
            if not prods:
                break
            for p in prods:
                if not is_servo(p.get("title", "")):
                    continue
                variants = p.get("variants") or [{}]
                avail = any(v.get("available") for v in variants)
                pivot = variants[0]
                out.append({
                    "external_id": p.get("handle") or str(p.get("id")),
                    "title": clean(p.get("title", "")),
                    "sku": pivot.get("sku") or "",
                    "available": 1 if avail else 0,
                    "stock_text": "in stock" if avail else "sold out",
                    "price": pivot.get("price") or "",
                    "url": f"https://{store['domain']}/products/{p.get('handle','')}",
                })
            print(f"      page {page}: 累计命中 {len(out)} 件舵机")
            if len(prods) < 250:
                break
            time.sleep(8)
        return out

    for col in store.get("collections", []):
        for page in range(1, store.get("max_pages", 3) + 1):
            url = f"https://{store['domain']}/collections/{col}/products.json?limit=250&page={page}"
            try:
                prods = json.loads(fetch(url)).get("products", [])
            except Exception as e:
                if page == 1:
                    raise e
                break
            if not prods:
                break
            for p in prods:
                if not is_servo(p.get("title", "")):
                    continue
                variants = p.get("variants") or [{}]
                avail = any(v.get("available") for v in variants)
                pivot = variants[0]
                out.append({
                    "external_id": p.get("handle") or str(p.get("id")),
                    "title": clean(p.get("title", "")),
                    "sku": pivot.get("sku") or "",
                    "available": 1 if avail else 0,
                    "stock_text": "in stock" if avail else "sold out",
                    "price": pivot.get("price") or "",
                    "url": f"https://{store['domain']}/products/{p.get('handle','')}",
                })
            time.sleep(8)          # 集合之间放慢，否则必被 429（实测 3s 不够）
            if len(prods) < 250:
                break
    return out


def adapter_woo(store):
    """WooCommerce Store API：is_in_stock + stock_availability"""
    out = []
    for kw in store.get("search", []):
        for page in range(1, store.get("max_pages", 3) + 1):
            url = (f"https://{store['domain']}/wp-json/wc/store/v1/products"
                   f"?per_page=100&page={page}&search={kw}")
            try:
                items = json.loads(fetch(url))
            except Exception as e:
                if page == 1:
                    raise e
                break
            if not items:
                break
            for it in items:
                if not is_servo(it.get("name", "")):
                    continue
                sa = it.get("stock_availability") or {}
                out.append({
                    "external_id": str(it.get("id")),
                    "title": clean(it.get("name", "")),
                    "sku": it.get("sku") or "",
                    "available": 1 if it.get("is_in_stock") else 0,
                    "stock_text": (sa.get("text") or "").strip()[:40],
                    "price": (it.get("prices") or {}).get("price", ""),
                    "url": it.get("permalink", ""),
                })
            if len(items) < 100:
                break
    return out


PS_BLOCK = re.compile(
    r'itemprop="availability"[^>]*content="[^"]*/schema\.org/(\w+)"'
    r'|itemprop="url"[^>]*href="([^"]+)"', re.S)


def adapter_prestashop(store):
    """PrestaShop：类目页每件商品带
       <meta itemprop="availability" content=".../InStock"> + <link itemprop="url">"""
    out = []
    for path in store.get("paths", []):
        html = fetch_checked(f"https://{store['domain']}{path}", 'itemprop="offers"',
                             accept="text/html,application/xhtml+xml,*/*;q=0.8")
        # 按 offers 块切，块内取 availability + url，二者成对
        blocks = re.split(r'itemprop="offers"', html)[1:]
        if not blocks:
            # 实测会拿到限流残页（142KB vs 正常 157KB），此时绝不能当「0 件有货」
            raise RuntimeError(
                f"{path} 页面无 schema 标记（{len(html)//1024}KB，疑似限流残页）")
        for b in blocks:
            b = b[:1200]
            av = re.search(r'itemprop="availability"[^>]*content="[^"]*/(\w+)"', b)
            u = re.search(r'itemprop="url"[^>]*href="([^"]+)"', b)
            if not av or not u:
                continue
            url = u.group(1)
            slug = url.rstrip("/").split("/")[-1]
            slug = re.sub(r"^(\d+)-", "", slug)
            slug = re.sub(r"-\d{8,}\.html$", "", slug).replace(".html", "")
            title = clean(slug.replace("-", " "))
            state = av.group(1).lower()
            avail = 1 if state in ("instock", "limitedavailability", "onlineonly",
                                   "instoreonly", "presale") else 0
            out.append({
                "external_id": url.rstrip("/").split("/")[-1],
                "title": title,
                "sku": "",
                "available": avail,
                "stock_text": state,
                "price": "",
                "url": url,
            })
    # 同页可能重复（列表 + 推荐位），按 external_id 去重
    seen, uniq = set(), []
    for r in out:
        if r["external_id"] in seen:
            continue
        seen.add(r["external_id"])
        uniq.append(r)
    return uniq


ADAPTERS = {"shopify": adapter_shopify, "woo": adapter_woo,
            "prestashop": adapter_prestashop}


# ─────────────────────────── 库表 ───────────────────────────

DDL = """
CREATE TABLE IF NOT EXISTS stock_watch (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  store       TEXT NOT NULL,
  domain      TEXT NOT NULL,
  external_id TEXT NOT NULL,
  title       TEXT,
  sku         TEXT,
  available   INTEGER,              -- 1 有货 / 0 缺货
  stock_text  TEXT,
  price       TEXT,
  url         TEXT,
  checked_on  TEXT NOT NULL,
  UNIQUE(store, external_id)
);
CREATE TABLE IF NOT EXISTS stock_events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  store       TEXT, title TEXT, sku TEXT, url TEXT,
  from_avail  INTEGER, to_avail INTEGER,
  detected_on TEXT NOT NULL,
  note        TEXT
);
CREATE TABLE IF NOT EXISTS stock_runs (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  run_on     TEXT NOT NULL,
  stores_ok  INTEGER, stores_err INTEGER,
  items      INTEGER, flips INTEGER, errors TEXT
);
"""


def ensure_db(con):
    con.executescript(DDL)
    con.commit()


# ───────────────────── 把商品名对到我们的扭矩段 ─────────────────────

TORQUE_PATTERNS = [
    (r"(\d+(?:\.\d+)?)\s*kg[\s·.]*cm", 1.0),
    (r"(\d+(?:\.\d+)?)\s*kg\b(?!\s*[·.]?\s*cm)", 1.0),
    (r"(\d+(?:\.\d+)?)\s*N[\s·.]*m", 10.197),
    (r"(\d+(?:\.\d+)?)\s*oz[\s·.]*in", 0.072),
]


def guess_torque(title):
    """从商品名里抠扭矩，统一成 kgf·cm"""
    for pat, mul in TORQUE_PATTERNS:
        m = re.search(pat, title, re.I)
        if m:
            try:
                return round(float(m.group(1)) * mul, 1)
            except ValueError:
                pass
    return None


def guess_protocol(title):
    """协议直接从标题读：分销商标题普遍写成「Dynamixel MX28R (RS485)」。
    这不是推断，是站上明写的字段。"""
    t = (title or "").upper()
    if re.search(r"RS[- ]?485", t):
        return "RS485"
    if re.search(r"\bTTL\b", t):
        return "TTL"
    if re.search(r"PWM", t):
        return "PWM"
    if re.search(r"CAN", t):
        return "CAN"
    return ""


def suggest_band(torque):
    if torque is None:
        return "未识别扭矩"
    if torque < 1:
        return "微型段（<1 kgf·cm）→ 我们的 S/FS 系列"
    if torque < 10:
        return "小扭矩段（1–10）→ S/FT 系列"
    if torque < 40:
        return "中扭矩段（10–40）→ R/W/ST 系列"
    return "大扭矩段（≥40）→ FT-450B/600B/750B/1000"


def advice(title):
    """给销售看的行动建议：扭矩 + 协议，缺哪项就明说缺"""
    tq = guess_torque(title)
    proto = guess_protocol(title)
    parts = []
    parts.append(f"{tq:g} kgf·cm" if tq else "扭矩未标注")
    if proto:
        parts.append(f"{proto} 协议")
    if tq:
        parts.append(suggest_band(tq).split("→")[-1].strip())
    else:
        parts.append("按同协议对位我们的对应段（缺货站未标扭矩）")
    return " · ".join(parts)


# ─────────────────────────── 主流程 ───────────────────────────

def run(report_only=False):
    conf = json.loads(CONF.read_text(encoding="utf-8"))
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure_db(con)
    today = date.today().isoformat()

    ok, err, total, flips = 0, 0, 0, []
    errors = {}

    only = (os.environ.get("SW_ONLY") or "").strip().lower()
    for st in conf["stores"]:
        if not st.get("enabled", True):
            continue
        if only and only not in st["name"].lower():
            continue
        fn = ADAPTERS.get(st["adapter"])
        if not fn:
            errors[st["name"]] = f"未知适配器 {st['adapter']}"
            err += 1
            continue
        try:
            rows = fn(st)
        except Exception as e:
            errors[st["name"]] = f"{type(e).__name__}: {str(e)[:70]}"
            err += 1
            print(f"  ✗ {st['name']:<18}{errors[st['name']]}")
            continue

        ok += 1
        total += len(rows)
        for r in rows:
            old = con.execute(
                "SELECT available FROM stock_watch WHERE store=? AND external_id=?",
                (st["name"], r["external_id"])).fetchone()
            if old is not None and old["available"] == 1 and r["available"] == 0:
                flips.append({**r, "store": st["name"]})
            con.execute("""INSERT INTO stock_watch
                (store,domain,external_id,title,sku,available,stock_text,price,url,checked_on)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(store,external_id) DO UPDATE SET
                  title=excluded.title, sku=excluded.sku, available=excluded.available,
                  stock_text=excluded.stock_text, price=excluded.price,
                  url=excluded.url, checked_on=excluded.checked_on""",
                (st["name"], st["domain"], r["external_id"], r["title"], r["sku"],
                 r["available"], r["stock_text"], r["price"], r["url"], today))
        n_out = sum(1 for r in rows if r["available"] == 0)
        print(f"  ✓ {st['name']:<18}{len(rows):>4} 件，缺货 {n_out}")
        time.sleep(15)     # 实测：不间隔时后一店会被前一店打满额度，直接 429

    for f in flips:
        con.execute("""INSERT INTO stock_events
            (store,title,sku,url,from_avail,to_avail,detected_on,note)
            VALUES (?,?,?,?,1,0,?,?)""",
            (f["store"], f["title"], f["sku"], f["url"], today,
             advice(f["title"])))
    con.execute("""INSERT INTO stock_runs (run_on,stores_ok,stores_err,items,flips,errors)
                   VALUES (?,?,?,?,?,?)""",
                (today, ok, err, total, len(flips),
                 json.dumps(errors, ensure_ascii=False)))
    con.commit()

    print(f"\n巡检完成：{ok} 站成功 / {err} 站失败，共 {total} 件商品，"
          f"新增缺货 {len(flips)} 条")
    for k, v in errors.items():
        print(f"   ⚠ {k}：{v}")

    # 当前缺货全貌（首次跑没有 flip，靠这个看）
    cur = con.execute("""SELECT store,title,url FROM stock_watch
                         WHERE available=0 AND checked_on=?""", (today,)).fetchall()
    if cur:
        print(f"\n当前缺货清单（{len(cur)} 条）：")
        for r in cur[:25]:
            print(f"   [{r['store']}] {r['title'][:52]:<54}{advice(r['title'])}")
    con.close()


def show_report():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("""SELECT * FROM stock_events ORDER BY id DESC LIMIT 40""").fetchall()
    except sqlite3.OperationalError:
        print("还没跑过巡检。先执行 python tools/stock_watch.py")
        return
    if not rows:
        print("暂无缺货翻转记录（首轮只建基线，第二轮起才会报警）")
        return
    print(f"=== 缺货翻转记录（最近 {len(rows)} 条）===\n")
    for r in rows:
        print(f"{r['detected_on']}  [{r['store']}] {r['title'][:60]}")
        print(f"   {r['note']}")
        print(f"   {r['url']}\n")
    con.close()


def show_status():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure_db(con)
    print("=== 监控覆盖 ===")
    for r in con.execute("""SELECT store, COUNT(*) n, SUM(available=0) out,
                                   MAX(checked_on) last
                            FROM stock_watch GROUP BY store ORDER BY n DESC"""):
        print(f"  {r['store']:<20}{r['n']:>5} 件   缺货 {r['out']:>3}   上次 {r['last']}")
    print("\n=== 最近 5 次巡检 ===")
    for r in con.execute("SELECT * FROM stock_runs ORDER BY id DESC LIMIT 5"):
        print(f"  {r['run_on']}  成功 {r['stores_ok']} / 失败 {r['stores_err']}  "
              f"商品 {r['items']}  翻转 {r['flips']}")
    con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", action="store_true", help="只看新增缺货")
    ap.add_argument("--status", action="store_true", help="看监控覆盖情况")
    a = ap.parse_args()
    if a.report:
        show_report()
    elif a.status:
        show_status()
    else:
        run()
