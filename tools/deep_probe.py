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
import inspect
import json
import re
import ssl
import sqlite3
import sys
import threading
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


_NET_USAGE = {"total": 0, "by_kind": {}}
_NET_LOCK = threading.Lock()


def reset_net_usage():
    with _NET_LOCK:
        _NET_USAGE["total"] = 0
        _NET_USAGE["by_kind"] = {}


def _callback_arity(fn):
    """按签名决定回调参数个数，避免 TypeError 试错把回调内部异常误当签名不匹配。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return 1
    n = 0
    for p in sig.parameters.values():
        if p.kind == p.VAR_POSITIONAL:
            return 1
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
            n += 1
    return n


def _net_tick(usage, kind, provider="", on_request=None):
    payload = {"kind": kind, "provider": provider, "n": 1}
    with _NET_LOCK:
        target = usage if isinstance(usage, dict) else _NET_USAGE
        target["total"] = int(target.get("total", 0) or 0) + 1
        by = target.setdefault("by_kind", {})
        by[kind] = int(by.get(kind, 0) or 0) + 1
        if usage is not None and usage is not _NET_USAGE:
            _NET_USAGE["total"] = int(_NET_USAGE.get("total", 0) or 0) + 1
            nb = _NET_USAGE.setdefault("by_kind", {})
            nb[kind] = int(nb.get(kind, 0) or 0) + 1
    if on_request is not None:
        arity = _callback_arity(on_request)
        if arity == 0:
            on_request()
        elif arity == 1:
            on_request(payload)
        elif arity == 2:
            on_request(kind, provider)
        else:
            on_request(payload, kind, provider)


def _dump_usage(path, usage=None):
    if not path:
        return True
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(
            usage if isinstance(usage, dict) else _NET_USAGE,
            ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except Exception as e:
        print(f"⚠ --usage-json 写入失败：{type(e).__name__}: {e}", file=sys.stderr)
        return False


def get(url, timeout=10, on_request=None, usage=None):
    """先校验证书；证书有毛病的小站再降级重试一次（不全局关校验）。
    返回 "" = HTTP 错误或无正文；None = 网络/TLS 超时失败（供 probe 连续失败熔断）。"""
    for ctx in (CTX_VERIFIED, CTX):
        try:
            _net_tick(usage, "page", "http", on_request=on_request)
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


def pagelist(dom, on_request=None, usage=None):
    urls = []
    dom_l = (dom or "").lower().strip().rstrip("/")
    sm = (get(f"https://{dom}/sitemap.xml") if on_request is None and usage is None
          else get(f"https://{dom}/sitemap.xml", on_request=on_request, usage=usage)) or ""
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


def probe(dom, on_request=None, usage=None):
    res = {"domain": dom, "emails": set(), "context": {}, "pages": 0, "form": None, "tried": []}
    net_fail = 0
    for url in pagelist(dom, on_request=on_request, usage=usage):
        html = (get(url) if on_request is None and usage is None
                else get(url, on_request=on_request, usage=usage))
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


def _scope_ids_arg(v):
    if v is None:
        return None
    out = []
    for x in (v if isinstance(v, (list, tuple, set)) else str(v).split(",")):
        s = str(x).strip()
        if s:
            try:
                out.append(int(s))
            except ValueError:
                raise ValueError("非法候选 ID：%r（只接受逗号分隔整数）" % (s,))
    return list(dict.fromkeys(out))


def _scope_missing_schema(exc):
    msg = str(exc).lower()
    return "no such table" in msg or "no such column" in msg


def _resolve_scope_ids(con, only_ids=None, batch_id=None, query_ids=None, run_id=None):
    if only_ids is None and batch_id is None and query_ids is None and run_id is None:
        return None
    sets = []
    if only_ids is not None:
        sets.append(set(_scope_ids_arg(only_ids) or []))
    tables = {x[0] for x in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if batch_id is not None:
        ids = set()
        try:
            if "candidate_nodes" in tables and "query_queue" in tables:
                qcols = {x[1] for x in con.execute("PRAGMA table_info(query_queue)")}
                if "batch_id" in qcols:
                    ids |= {int(x[0]) for x in con.execute(
                        "SELECT DISTINCT cn.candidate_id FROM candidate_nodes cn "
                        "JOIN query_queue qq ON qq.id=cn.query_id "
                        "WHERE qq.batch_id=? AND cn.candidate_id IS NOT NULL",
                        (int(batch_id),))}
            if "shadow_boost_hits" in tables:
                hcols = {x[1] for x in con.execute("PRAGMA table_info(shadow_boost_hits)")}
                if {"batch_id", "candidate_id"} <= hcols:
                    if run_id is not None and "run_id" in hcols:
                        rows = con.execute(
                            "SELECT DISTINCT candidate_id FROM shadow_boost_hits "
                            "WHERE batch_id=? AND run_id=? AND candidate_id IS NOT NULL",
                            (int(batch_id), run_id))
                    else:
                        rows = con.execute(
                            "SELECT DISTINCT candidate_id FROM shadow_boost_hits "
                            "WHERE batch_id=? AND candidate_id IS NOT NULL", (int(batch_id),))
                    ids |= {int(x[0]) for x in rows}
        except sqlite3.DatabaseError as e:
            if not _scope_missing_schema(e):
                raise
        sets.append(ids)
    if query_ids is not None:
        qids = _scope_ids_arg(query_ids) or []
        ids = set()
        try:
            if qids and "candidate_nodes" in tables:
                ph = ",".join("?" * len(qids))
                ids = {int(x[0]) for x in con.execute(
                    f"SELECT DISTINCT candidate_id FROM candidate_nodes "
                    f"WHERE query_id IN ({ph}) AND candidate_id IS NOT NULL", tuple(qids))}
        except sqlite3.DatabaseError as e:
            if not _scope_missing_schema(e):
                raise
        sets.append(ids)
    if run_id is not None:
        ids = set()
        try:
            if "shadow_boost_hits" in tables:
                hcols = {x[1] for x in con.execute("PRAGMA table_info(shadow_boost_hits)")}
                if {"run_id", "candidate_id"} <= hcols:
                    ids = {int(x[0]) for x in con.execute(
                        "SELECT DISTINCT candidate_id FROM shadow_boost_hits "
                        "WHERE run_id=? AND candidate_id IS NOT NULL", (run_id,))}
        except sqlite3.DatabaseError as e:
            if not _scope_missing_schema(e):
                raise
        sets.append(ids)
    out = set(sets[0])
    for s in sets[1:]:
        out &= s
    return sorted(out)


def select_pool(con, limit=25, only_ids=None, domains=None):
    """捞邮箱候选池（2026-12-18）：以 bucket + f_what + 未验证为准入，terminal 优先。
    不再用 servo_hits>=1 当硬门禁（它只是发现信号，会挡掉已过筛但关键词少的真终端）。
    mailbox_redirect 最高优先插队。
    新增 only_ids/domains 范围：显式空集返回 []，绝不回退全库扫描。"""
    _src = _source_order_sql(con)
    if only_ids is not None:
        ids = _scope_ids_arg(only_ids) or []
        if not ids:
            return []
        ph = ",".join("?" * len(ids))
        ds = None
        if domains is not None:
            ds = {str(d).strip().lower().replace("www.", "") for d in domains if str(d).strip()}
            if not ds:
                return []
        limit_sql = "" if ds is not None else "\n            LIMIT ?"
        params = tuple(ids) if ds is not None else tuple(ids) + (limit,)
        rows = con.execute(f"""
            SELECT id, domain FROM candidates
            WHERE status NOT IN ('rejected','parked_qdd') AND COALESCE(emails,'')=''
              AND COALESCE(f_what,'')<>''
              AND COALESCE(bucket,'') IN ('terminal','channel_parked')
              AND COALESCE(verified_on,'')=''
              AND domain<>'' AND id IN ({ph})
            ORDER BY {_src}, CASE COALESCE(bucket,'') WHEN 'terminal' THEN 0 ELSE 1 END,
                     COALESCE(servo_hits,0) DESC, id{limit_sql}""", params).fetchall()
        out = [r["domain"] for r in rows]
        if ds is not None:
            out = [d for d in out if (d or "").lower().replace("www.", "") in ds]
            return out[:limit]
        return out
    if domains is not None:
        ds = [str(d).strip().lower().replace("www.", "") for d in domains if str(d).strip()]
        if not ds:
            return []
        ph = ",".join("?" * len(ds))
        rows = con.execute(f"""
            SELECT domain FROM candidates
            WHERE status NOT IN ('rejected','parked_qdd') AND COALESCE(emails,'')=''
              AND COALESCE(f_what,'')<>''
              AND COALESCE(bucket,'') IN ('terminal','channel_parked')
              AND COALESCE(verified_on,'')=''
              AND domain<>'' AND LOWER(REPLACE(domain,'www.','')) IN ({ph})
            ORDER BY {_src}, CASE COALESCE(bucket,'') WHEN 'terminal' THEN 0 ELSE 1 END,
                     COALESCE(servo_hits,0) DESC, id
            LIMIT ?""", tuple(ds) + (limit,)).fetchall()
        return [r["domain"] for r in rows]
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
    ap.add_argument("--domains", "--only-domains", "--scope-domains", dest="domains",
                    default=None)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--db", default=None, help="指定 SQLite 库路径（默认主库 02-线索/leads.db）")
    ap.add_argument("--only-ids", "--candidate-ids", "--scope-ids", dest="only_ids",
                    default=None, help="批内/指定候选 ID 白名单（逗号分隔；空集直接返回）")
    ap.add_argument("--batch-id", default=None, help="按批内命中集合限定候选范围")
    ap.add_argument("--query-ids", default=None, help="按查询词 ID 反查候选范围")
    ap.add_argument("--run-id", default=None, help="按加速 run_id 限定本场命中候选")
    ap.add_argument("--strict-scope", action="store_true",
                    help="加速路径必须传范围参数，否则报错退出")
    ap.add_argument("--usage-json", default=None, help="外部请求计数 JSON 输出路径")
    a = ap.parse_args()
    if a.db is not None and not str(a.db).strip():
        print("❌ --db 不能为空路径")
        return 2
    if a.usage_json is not None and not str(a.usage_json).strip():
        print("❌ --usage-json 不能为空路径")
        return 2
    if a.usage_json is not None:
        try:
            if Path(a.usage_json).resolve() == (Path(a.db) if a.db else DB).resolve():
                print("❌ --usage-json 不能与 --db 指向同一文件，拒绝执行（防止覆盖 SQLite）")
                return 2
        except OSError as e:
            print(f"❌ 路径解析失败：{type(e).__name__}: {e}", file=sys.stderr)
            return 2
    if a.strict_scope and all(x is None for x in
                              (a.domains, a.only_ids, a.batch_id, a.query_ids, a.run_id)):
        print("❌ --strict-scope 必须提供范围参数")
        return 2
    usage = {"total": 0, "by_kind": {}}
    reset_net_usage()

    con = sqlite3.connect(Path(a.db) if a.db else DB, timeout=30)
    con.row_factory = sqlite3.Row
    doms_explicit = None
    if a.domains is not None:
        doms_explicit = [d.strip().lower().replace("www.", "")
                         for d in a.domains.split(",") if d.strip()]
        if not doms_explicit:
            print("范围为空（domains 为空集），直接返回，不扫全库")
            con.close()
            _dump_usage(a.usage_json, usage)
            return 0
    try:
        scope_ids = _resolve_scope_ids(con, only_ids=a.only_ids, batch_id=a.batch_id,
                                       query_ids=a.query_ids, run_id=a.run_id)
    except (ValueError, sqlite3.DatabaseError) as e:
        print(f"❌ 范围解析失败：{type(e).__name__}: {e}", file=sys.stderr)
        con.close()
        _dump_usage(a.usage_json, usage)
        return 2
    if scope_ids is not None and not scope_ids:
        print("范围为空（批内/指定候选为空集），直接返回，不扫全库")
        con.close()
        _dump_usage(a.usage_json, usage)
        return 0
    targets = []          # list of (domain, candidate_id_or_None)
    if scope_ids is not None:
        ph = ",".join("?" * len(scope_ids))
        rows = con.execute(
            f"SELECT id, domain FROM candidates WHERE id IN ({ph}) "
            f"AND domain<>'' AND COALESCE(emails,'')='' "
            f"AND status NOT IN ('rejected','parked_qdd') ORDER BY id",
            tuple(scope_ids)).fetchall()
        targets = [(r["domain"], r["id"]) for r in rows]
        if doms_explicit is not None:
            ds = set(doms_explicit)
            targets = [(d, cid) for d, cid in targets
                       if (d or "").lower().replace("www.", "") in ds]
        if not targets:
            print("范围为空（批内候选均已补齐或为空），直接返回，不扫全库")
            con.close()
            _dump_usage(a.usage_json, usage)
            return 0
    elif doms_explicit is not None:
        targets = [(d, None) for d in doms_explicit]
    else:
        targets = [(d, None) for d in select_pool(con, limit=25)]

    got, formonly, dead = [], [], []
    for d, cid in targets:
        r = probe(d)
        if cid is not None:
            r["_candidate_id"] = cid
        tag = "📧" if r["emails"] else ("📝" if r["form"] else "·")
        em = ", ".join(sorted(r["emails"])[:3]) or "—"
        print(f"{tag} {d:<26}页{r['pages']:<3}{em[:52]}")
        if r["emails"]:
            got.append(r)
        elif r["form"]:
            formonly.append(r)
        else:
            dead.append(d)

    n = len(targets)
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
            if r.get("_candidate_id") is not None:
                cur = con.execute("""UPDATE candidates SET emails=?, fetched=1, status='enriched',
                               note=COALESCE(note,'')||?, email_context=? WHERE id=? AND domain=?""",
                            (",".join(sorted(r["emails"]))[:200],
                             f" | deep_probe {today}", ctx, r["_candidate_id"], r["domain"]))
                _ = cur.rowcount
            else:
                con.execute("""UPDATE candidates SET emails=?, fetched=1, status='enriched',
                               note=COALESCE(note,'')||?, email_context=? WHERE domain=?""",
                            (",".join(sorted(r["emails"]))[:200],
                             f" | deep_probe {today}", ctx, r["domain"]))
        con.commit()
        print(f"\n写回 {len(got)} 条邮箱")
    _dump_usage(a.usage_json, _NET_USAGE)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
