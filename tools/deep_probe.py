"""
深度探针：验证「拿不到邮箱」到底是行业现实，还是我们只爬了首页

对每个域名：
  1. 读 sitemap.xml / robots.txt 找 contact/about/imprint/support 类页面
  2. 追加常见路径（含德语 Impressum、欧盟隐私页——法律要求必须列邮箱）
  3. 每页抽 mailto: / 正文邮箱 / JSON-LD email
  4. 同时识别联系表单（action + 字段名），供「我们替销售投表单」使用

用法：
    python tools/deep_probe.py                  # 探全部高信号缺邮箱的
    python tools/deep_probe.py --domains a.com,b.com
    python tools/deep_probe.py --write          # 结果写回 candidates
"""
import argparse
import json
import re
import ssl
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
CTX_VERIFIED = ssl.create_default_context()     # 首选：正常校验证书
CTX = ssl.create_default_context()              # 兜底：证书有毛病的小站（很多小店主站证书过期）
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}

PATHS = [
    "/contact", "/contact-us", "/contacts", "/contact.html", "/contact-us.html",
    "/about", "/about-us", "/company", "/team", "/support", "/help",
    "/impressum", "/imprint", "/legal", "/legal-notice", "/privacy", "/privacy-policy",
    "/en/contact", "/en/about", "/pages/contact", "/pages/contact-us",
    "/contacto", "/nous-contacter", "/kontakt",
]
KEY = re.compile(r"(contact|about|imprint|impressum|support|legal|privacy|team|"
                 r"company|ueber|kontakt|reach|touch|help|service)", re.I)
EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,12}\b")
BAD = re.compile(r"(\.png|\.jpg|\.jpeg|\.gif|\.webp|\.svg|example\.|sentry|wixpress|"
                 r"@2x|@3x|@domain\.com|@email\.com|yourdomain|yourstore\.|yoursite\.|yourcompany\.|"
                 r"noreply|no-reply|u003e|u003c|\.js$|\.css$|it-recht-kanzlei\.de|"
                 r"haendlerbund\.de|e-recht24\.de|trustedshops\.de)", re.I)
FORM = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.I | re.S)
NAME = re.compile(r'name=["\']([^"\']+)["\']', re.I)


def get(url, timeout=10):
    """先校验证书；证书有毛病的小站再降级重试一次（不全局关校验）。
    返回 "" = HTTP 错误或无正文；None = 网络/TLS 超时失败（供 probe 连续失败熔断）。"""
    for ctx in (CTX_VERIFIED, CTX):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                        timeout=timeout, context=ctx) as r:
                ct = r.headers.get("Content-Type", "").lower()
                if "text" not in ct and "xml" not in ct and "json" not in ct:
                    return ""
                raw = r.read(600_000)
            return raw.decode("utf-8", "ignore")
        except urllib.error.HTTPError:
            return ""                      # 404 之类很常见，不刷日志
        except urllib.error.URLError as e:
            if isinstance(getattr(e, "reason", None), ssl.SSLError):
                continue                   # 证书问题 → 用不校验的 ctx 再试
            print(f"deep_probe get failed: {url} ({e})", file=sys.stderr)
            return None
        except Exception as exc:
            print(f"deep_probe get failed: {url} ({exc})", file=sys.stderr)
            return None
    print(f"deep_probe get failed: {url} (TLS verify failed)", file=sys.stderr)
    return None


def clean(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def email_context(text, email, width=60):
    """截取邮箱在纯文本中前后各 width 字符作为上下文摘要（压掉多余空白）。

    背调时一眼看出邮箱旁边写的是 Press Contact / CEO / Impressum，
    不再把裸邮箱当技术联系人猜。
    """
    t = re.sub(r"\s+", " ", text or "").strip()
    e = (email or "").strip().lower()
    if not t or not e:
        return ""
    i = t.lower().find(e)
    if i < 0:
        return ""
    return t[max(0, i - width):i + len(e) + width].strip()


def pagelist(dom):
    urls = []
    dom_l = (dom or "").lower().strip().rstrip("/")
    sm = get(f"https://{dom}/sitemap.xml") or ""
    for loc in re.findall(r"<loc>\s*([^<]+?)\s*</loc>", sm):
        u = urlparse(loc.strip())
        host = (u.hostname or "").lower()
        if u.scheme.lower() not in ("http", "https"):
            continue
        if not (host == dom_l or host.endswith("." + dom_l)):
            continue
        if KEY.search(loc) and not loc.lower().endswith((".jpg", ".png", ".pdf")):
            urls.append(loc)
    urls += [f"https://{dom}{p}" for p in PATHS]
    seen, out = set(), []
    for u in urls:
        k = u.rstrip("/").lower()
        if k not in seen:
            seen.add(k)
            out.append(u)
    return out[:16]


def probe(dom):
    res = {"domain": dom, "emails": set(), "context": {}, "pages": 0, "form": None, "tried": []}
    net_fail = 0
    for url in pagelist(dom):
        html = get(url)
        if html is None:
            net_fail += 1
            if net_fail >= 2:
                print(f"deep_probe 熔断: {dom} 连续 {net_fail} 次网络/TLS 失败", file=sys.stderr)
                break
            continue
        net_fail = 0
        if not html:
            continue
        res["pages"] += 1
        res["tried"].append(url)
        # mailto 优先（最可信）
        for m in re.findall(r'mailto:([^"\'>\s?&]+)', html):
            e = re.sub(r"\s+", "", urllib.parse.unquote(m)).strip()
            if "@" in e and not BAD.search(e):
                res["emails"].add(e.lower())
        text = clean(html)
        for e in EMAIL.findall(text):
            if not BAD.search(e) and len(e) < 60:
                res["emails"].add(e.lower())
        for e in re.findall(r'"email"\s*:\s*"([^"]+@[^"]+)"', html):
            e = e.strip().lower()
            if e.startswith("mailto:"):
                e = e[7:]
            e = e.split("?", 1)[0].split("#", 1)[0].strip()
            if "@" in e and not BAD.search(e):
                res["emails"].add(e)
        for e in list(res["emails"]):
            if e not in res["context"]:
                ctx = email_context(text, e)
                if ctx:
                    res["context"][e] = ctx
        if not res["form"]:
            for attrs, body in FORM.findall(html):
                names = NAME.findall(body)
                if any(re.search(r"mail|email|message|msg|name|subject", n, re.I)
                       for n in names):
                    act = re.search(r'action=["\']([^"\']*)["\']', attrs, re.I)
                    res["form"] = {
                        "url": url,
                        "action": urljoin(url, act.group(1)) if act else url,
                        "fields": [n for n in names if not n.startswith("_")][:12],
                    }
                    break
        if len(res["emails"]) >= 2:
            break
        time.sleep(0.5)
    return res


def _source_order_sql(con):
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    except Exception:
        cols = set()
    if "source" in cols:
        return "CASE WHEN COALESCE(source,'')='mailbox_redirect' THEN 0 ELSE 1 END"
    return "NULL"


def select_pool(con, limit=25):
    """捞邮箱候选池（2026-12-18）：以 bucket + f_what + 未验证为准入，terminal 优先。
    不再用 servo_hits>=1 当硬门禁（它只是发现信号，会挡掉已过筛但关键词少的真终端）。
    mailbox_redirect 最高优先插队。"""
    _src = _source_order_sql(con)
    return [r["domain"] for r in con.execute(f"""
        SELECT domain FROM candidates
        WHERE status NOT IN ('rejected','parked_qdd') AND COALESCE(emails,'')=''
          AND COALESCE(f_what,'')<>''            -- 先背调后挖邮箱
          AND COALESCE(bucket,'') IN ('terminal','channel_parked')
          AND COALESCE(verified_on,'')=''
          AND domain<>''
        ORDER BY {_src}, CASE COALESCE(bucket,'') WHEN 'terminal' THEN 0 ELSE 1 END,
                 COALESCE(servo_hits,0) DESC, id
        LIMIT ?""", (limit,))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--domains", default="")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--db", default="", help="指定 SQLite 库路径（默认主库 02-线索/leads.db）")
    a = ap.parse_args()

    con = sqlite3.connect(Path(a.db) if a.db else DB, timeout=30)
    con.row_factory = sqlite3.Row
    if a.domains:
        doms = [d.strip() for d in a.domains.split(",") if d.strip()]
    else:
        doms = select_pool(con, limit=25)

    got, formonly, dead = [], [], []
    for d in doms:
        r = probe(d)
        tag = "📧" if r["emails"] else ("📝" if r["form"] else "·")
        em = ",".join(sorted(r["emails"])[:3]) or "—"
        print(f"{tag} {d:<26}页{r['pages']:<3}{em[:52]}")
        if r["emails"]:
            got.append(r)
        elif r["form"]:
            formonly.append(r)
        else:
            dead.append(d)

    n = len(doms)
    print(f"\n探了 {n} 个域：拿到邮箱 {len(got)}、只有表单 {len(formonly)}、两者皆无 {len(dead)}")
    if n:
        print(f"邮箱到手率：{len(got)}/{n} = {len(got) / n * 100:.0f}%"
              f"（此前首页浅爬是 0%）")

    if formonly:
        print("\n=== 可直接投递的表单 ===")
        for r in formonly:
            f = r["form"]
            print(f"  {r['domain']:<26}{f['url'][:56]}")
            print(f"  {'':26}字段: {','.join(f['fields'])[:90]}")

    if a.write:
        cols = {x[1] for x in con.execute("PRAGMA table_info(candidates)")}
        if "email_context" not in cols:
            con.execute("ALTER TABLE candidates ADD COLUMN email_context TEXT")
            con.commit()
        today = time.strftime("%Y-%m-%d")
        for r in got:
            ctx = json.dumps(r.get("context") or {}, ensure_ascii=False)[:4000]
            con.execute("""UPDATE candidates SET emails=?, fetched=1, status='enriched',
                           note=COALESCE(note,'')||?, email_context=? WHERE domain=?""",
                        (",".join(sorted(r["emails"]))[:200],
                         f" | deep_probe {today}", ctx, r["domain"]))
        con.commit()
        print(f"\n写回 {len(got)} 条邮箱")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
