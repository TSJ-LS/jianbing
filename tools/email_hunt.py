"""
邮箱搜寻器：用搜索引擎旁证补「官网只留表单」的洞 + 免费定人推导（--infer-dm）

三条实测有效的免费路径（2026-12-11 验证，从 11 家卡死公司里救回 5 家）：

  ① 深度子页      /contact /impressum /support /privacy —— 见 tools/deep_probe.py
  ② 搜索引擎旁证  公司名/域名 + email → 命中 PDF 尾页、新闻稿、公司卡、展会名录
                 实例：j-systems 的 kyle@j-systems.com 来自新闻稿 PDF 尾页（safe）
  ③ 邮箱格式库    LeadIQ/Hunter 的公开格式页（"most common format is FLast@"）
                 有了格式 + 官网团队页的真名，可推出个人邮箱（仍需 Reoon 验）
    —— BAD 仍过滤德国律所模板域 it-recht-kanzlei / haendlerbund

2026-12-17 升级：
  · Tavily 三把 key 自动轮换（复用 harvest_tavily.keys()）
  · 旁证检索追加 "@domain" (purchasing OR procurement OR engineering OR hardware OR founder)
  · 新增 --infer-dm：0 Hunter 积分定决策人（Tavily site:linkedin.com/in + 官网 /about /team
    /leadership /impressum；source='github' 先看公开 commit 作者同域邮箱）
    Step B 欧洲姓名转写 + 只推 1 邮（有同域员工邮箱样本 → 反推格式；无样本 → <20 人 first@，其余 first.last@）
    Step C 写 inferred_dm JSON 并把该邮置顶进 emails（保留原 sales@/info@ 在第 2 位；暂不写 f_contact）
    —— 联动 verify_api：只有该邮最终 verified==valid/safe 才升级写 f_contact/f_contact_title

用法：
    python tools/email_hunt.py                    # 所有缺邮箱的高信号候选
    python tools/email_hunt.py --domains a.com,b.com
    python tools/email_hunt.py --list             # 只看已挖到的
    python tools/email_hunt.py --infer-dm [--dry-run] [--domains ...]
"""
import argparse
import inspect
import json
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import harvest_tavily as ht          # noqa: E402  （keys() 三把 key 轮换）
import web_search_client as wsc       # noqa: E402  （Tavily → DeepSeek Search 兜底）
from country_norm import is_banned_location  # noqa: E402
from doms import BRAND_SUBDOMAIN_PREFIXES, root_domain as _root_domain  # noqa: E402

EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
BAD = re.compile(r"(\.png|\.jpg|\.jpeg|\.gif|\.webp|\.svg|example\.|sentry|wixpress|"
                 r"@2x|@domain\.com|yourdomain|noreply|no-reply|\.js$|\.css$|"
                 r"@sentry|@wix|godaddy|cloudflare|it-recht-kanzlei\.de|haendlerbund\.de|e-recht24\.de|trustedshops\.de)", re.I)
FORMAT = re.compile(r"(?:most common (?:email )?format is|email format)[^.]{0,60}?"
                    r"([A-Za-z\[\]{}]{2,10}@[A-Za-z0-9\-]+\.[a-z]{2,})", re.I)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}
GENERIC_LOCAL = {"info", "infodesk", "sales", "contact", "hello", "admin", "office", "mail", "support",
                 "anfrage", "pedidos", "obchod", "sklep", "biuro", "kontakt",
                 "enquiries", "enquiry", "service", "services", "team", "marketing", "hr",
                 "press", "media", "billing", "accounts", "export", "orders", "jobs", "careers",
                 "noreply", "no-reply", "postmaster", "webmaster", "processing", "usa", "uk",
                 "us", "eu", "reception", "frontdesk", "legal", "privacy", "dpo", "compliance",
                 "news", "events", "partners", "partnership", "distributors", "dealer", "warranty",
                 "returns", "technical", "engineering", "purchasing", "procurement", "sales.team",
                 "compras", "customercare", "customer.service", "customer_service", "customer-service",
                 "shop", "store", "help", "store.team"}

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


def _net_tick(usage, kind, provider="", on_request=None, meta=None):
    payload = {"kind": kind, "provider": provider, "n": 1}
    if meta:
        payload.update(meta)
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


def load_keys():
    """Tavily keys（复用 harvest_tavily.keys() 的 config.yaml + .env 轮换源）"""
    return ht.keys()


def tv(q, key, n=6, on_request=None, usage=None):
    _net_tick(usage, "search", "tavily", on_request=on_request, meta={"n_results": n})
    body = json.dumps({"query": q, "max_results": n, "search_depth": "basic",
                       "include_answer": False}).encode()
    req = urllib.request.Request("https://api.tavily.com/search", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer " + key}, method="POST")
    with urllib.request.urlopen(req, timeout=45) as r:
        d = json.loads(r.read())
    chunks = []
    for x in d.get("results", []):
        chunks.append(x.get("content", "") or "")
        chunks.append(x.get("title", "") or "")
        chunks.append(x.get("url", "") or "")
    return "\n".join(chunks)


def tv_rot(q, keys, n=6, on_request=None, usage=None):
    """Tavily 多 key 轮询，全部受限/异常时由 web_search_client 降级 DeepSeek Search。"""
    _net_tick(usage, "search", "search_with_fallback", on_request=on_request,
              meta={"query": str(q)[:80]})
    items, _backend = wsc.search_with_fallback(
        q,
        tavily_keys=(None if keys is None else list(keys)),
        limit=n,
        allow_fallback=True,
    )
    chunks = []
    for x in items or []:
        chunks.append(x.get("content", "") or "")
        chunks.append(x.get("title", "") or "")
        chunks.append(x.get("url", "") or "")
    return "\n".join(chunks)


def fetch(url, timeout=15, on_request=None, usage=None):
    _net_tick(usage, "page", "http", on_request=on_request)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


# ── v3.4：应用商店 / 开源合规页公开旁证（Tavily 1 条聚合查询）──────────────
REGISTRY_SITE_FILTER = "(site:play.google.com OR site:apps.apple.com OR site:github.com OR site:pypi.org)"


def _registry_base(dom):
    """公司域名主体：去掉 docs./shop./www. 等纯子域前缀（docs.phospho.ai → phospho.ai）。"""
    d = str(dom or "").strip().lower()
    for pre in ("https://", "http://"):
        if d.startswith(pre):
            d = d[len(pre):]
    d = d.strip("/").rstrip(".")
    labels = [x for x in d.split(".") if x]
    while len(labels) > 1 and labels[0] in BRAND_SUBDOMAIN_PREFIXES:
        labels.pop(0)
    return ".".join(labels)


def _registry_same_domain(edom, base):
    """P1-7：只认精确同域 / 合法子域 / root_domain 严格相等。
    拒绝父域与公共后缀污染（foo.github.com 不接受 john@github.com；acme.co.uk 不接受 john@co.uk）。
    """
    if not edom or not base:
        return False
    if edom == base or edom.endswith("." + base):
        return True
    rb = _root_domain(base)
    re_ = _root_domain(edom)
    return bool(rb and re_ and rb == re_)


def _source_order_sql(con):
    """mailbox_redirect 最高优先；旧测试库无 source 列时降级为无排序（不报错）。"""
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    except Exception:
        cols = set()
    if "source" in cols:
        return "CASE WHEN COALESCE(source,'')='mailbox_redirect' THEN 0 ELSE 1 END"
    return "NULL"


def extract_registry_emails(text, dom):
    """从公开页片段提取同域非通用个人邮箱（过 BAD + 欧洲通用前缀 GENERIC_LOCAL）。"""
    base = _registry_base(dom)
    if not base:
        return []
    out = []
    for em in EMAIL.findall(text or ""):
        em_l = em.strip().lower()
        if BAD.search(em_l) or "@" not in em_l:
            continue
        local, _, edom = em_l.partition("@")
        local = local.split("+")[0]
        if not local or local in GENERIC_LOCAL:
            continue
        if not _registry_same_domain(edom, base):
            continue
        if em_l not in out:
            out.append(em_l)
    return out


def hunt_registry_emails(dom, keys, on_request=None, usage=None):
    """聚合查 app store / GitHub / PyPI 公开页；命中同域非通用邮返回带 source_proof 的 dict。"""
    base = _registry_base(dom)
    if not base:
        return None
    q = '("@{base}" OR "{base}") {sites}'.format(base=base, sites=REGISTRY_SITE_FILTER)
    try:
        txt = (tv_rot(q, keys) if on_request is None and usage is None
               else tv_rot(q, keys, on_request=on_request, usage=usage))
    except Exception:                  # noqa: BLE001
        return None
    found = extract_registry_emails(txt, base)
    if not found:
        return None
    em = found[0]
    return {"email": em, "emails": [em], "name": "", "title": "",
            "source": "app_store_registry", "source_proof": "app_store_registry"}


def text_of(html):
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", "\n", t)
    t = t.replace("&nbsp;", " ").replace("&amp;", "&")
    return "\n".join(x.strip() for x in t.splitlines() if x.strip())


def hunt(dom, name, keys, on_request=None, usage=None):
    base = dom.replace("www.", "")
    queries = [
        f'"@{base}" email contact',
        f'"{name}" contact email {base}',
        f'"@{base}" (purchasing OR procurement OR engineering OR hardware OR founder)',
        f'"{name}" (exhibitor OR "press release" OR media) "@{base}"',
    ]
    found, fmt = set(), ""
    for q in queries:
        try:
            txt = (tv_rot(q, keys) if on_request is None and usage is None
                   else tv_rot(q, keys, on_request=on_request, usage=usage))
        except Exception as e:          # noqa: BLE001
            print(f"     查询失败 {type(e).__name__}")
            continue
        for e in EMAIL.findall(txt):
            e = e.strip(".,;:()[]<>'\"")
            if BAD.search(e):
                continue
            # 必须是该域自己的邮箱，不能靠前缀撞（实测 hauntbuy.com 撞出 hauntpay.com）
            el = e.lower()
            if not _email_ok(el):
                continue
            if el.endswith("@" + base) or el.endswith("." + base):
                found.add(el)
        m = FORMAT.search(txt)
        if m and not fmt:
            fmt = m.group(1)
        time.sleep(1.0)
    return sorted(found)[:6], fmt


# ─────────────────────── 免费定人（--infer-dm）───────────────────────
_GERMAN = {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue"}
_SPECIAL = {"ł": "l", "Ł": "l", "ø": "o", "Ø": "o", "đ": "d", "Đ": "d",
            "æ": "ae", "Æ": "ae", "œ": "oe", "Œ": "oe", "þ": "th", "ð": "d"}


def translit_parts(name):
    """姓名转写：Paweł→pawel、François→francois、O'Brien→obrien、Müller→mueller"""
    s = (name or "").strip()
    for a, b in {**_GERMAN, **_SPECIAL}.items():
        s = s.replace(a, b)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("’", "").replace("'", "")
    s = re.sub(r"[^A-Za-z\s\-]", " ", s)
    return [p.lower() for p in re.split(r"[\s\-]+", s) if p.strip(" -")]


def pattern_from_sample(sample_emails):
    """从同域员工邮箱样本反推格式（看两段式分隔符；单段 alpha = first；f.last = 首字母.姓）"""
    for se in sample_emails or []:
        if "@" not in se:
            continue
        loc = se.split("@")[0].strip().lower()
        if not loc or loc in GENERIC_LOCAL:
            continue
        if re.fullmatch(r"[a-z]\.[a-z]+", loc):
            return "{f}.{last}"
        if re.fullmatch(r"[a-z]+\.[a-z]+", loc):
            return "{first}.{last}"
        if re.fullmatch(r"[a-z]+_[a-z]+", loc):
            return "{first}_{last}"
        if re.fullmatch(r"[a-z]+-[a-z]+", loc):
            return "{first}-{last}"
        if re.fullmatch(r"[a-z]+", loc) and len(loc) >= 3:
            return "{first}"
    return None


def under_20(company_size, employees_count=None):
    """是否 20 人以下（未知按否 → 默认 first.last@）"""
    try:
        if employees_count not in (None, ""):
            return int(str(employees_count).strip()) < 20
    except Exception:                   # noqa: BLE001
        pass
    s = str(company_size or "").strip().lower().replace("人", "")
    m = re.fullmatch(r"(\d+)\s*[-~–—]\s*(\d+)", s)
    if m:
        return int(m.group(2)) < 20
    m = re.fullmatch(r"(\d+)\s*\+", s)
    if m:
        return int(m.group(1)) < 20
    m = re.fullmatch(r"(\d+)", s)
    if m:
        return int(m.group(1)) < 20
    return False


def guess_emails(name, domain, sample_emails=None, company_size=None, employees_count=None,
                 allow_multi=False):
    """推邮箱候选（有序、去重）。

    · 有同域样本 → 反推格式，只推 1 个；
    · 无样本 + allow_multi=True（key3 专撬具名决策人）→ 最多 3 种常见格式，
      顺序：<20 人 first@ 先行，其余 first.last@ 先行，再 first@ / firstlast@；
    · 无样本 + allow_multi=False → 只推 1 个（老口径）。
    """
    parts = translit_parts(name)
    if not parts:
        return []
    first, last = parts[0], (parts[-1] if len(parts) > 1 else "")
    fmt = pattern_from_sample(sample_emails)
    fmts = []
    if not last:
        fmts = ["{first}"]          # 单字名：只出 first@，绝不拼 first.first@
    elif fmt:
        fmts = [fmt]
    else:
        if under_20(company_size, employees_count):
            fmts = ["{first}", "{first}.{last}", "{f}.{last}", "{f}{last}"]
        else:
            fmts = ["{first}.{last}", "{first}", "{f}.{last}", "{f}{last}"]
        if not allow_multi:
            fmts = fmts[:1]
    out = []
    for f in fmts:
        loc = f.format(first=first, last=last, f=first[:1])
        addr = f"{loc}@{domain}" if loc else ""
        if addr and addr not in out:
            out.append(addr)
    return out[:4]


ROLE_RE = re.compile(
    r"(purchasing|procurement|supply[\s-]?chain|hardware|mechatronic|founder|co-founder|"
    r"chief technology|\bcto\b|chief executive|\bceo\b|owner|\bvp\b|head of engineering|"
    r"engineering manager|technical director|operations director|\bdirector\b|\bhead of\b|"
    # 欧陆法定公示头衔（2026-12-21）
    r"gesch(?:ä|ae)ftsf(?:ü|ue)hrer|inhaber|vorstand|prokurist|"
    r"pr(?:é|e)sident(?:e)?|g(?:é|e)rant(?:e)?|directeur\s+g(?:é|e)n(?:é|e)ral|"
    r"amministratore(?:\s+delegato)?|titolare|legale\s+rappresentante|"
    r"prezes|w(?:ł|l)a(?:ś|s)ciciel|cz(?:ł|l)onek\s+zarz(?:ą|a)du|"
    r"dyrektor\s+zarz(?:ą|a)dzaj(?:ą|a)cy|representant\s+l(?:é|e)gal|gerente)", re.I)
NAME_PART = r"[A-ZÀ-ÖØ-ÞĀ-ſ][^\W\d_’'.\-]+"
NAME_RE = re.compile(r"%s(?:[\s\-]+%s){1,3}" % (NAME_PART, NAME_PART))
BAD_NAME = re.compile(r"\b(privacy|policy|cookie|terms|contact|about|team|company|"
                      r"linkedin|log in|sign up|learn more|read more|recent|activity|shared|"
                      r"likes|comments|repost|posts|follow|followers|notifications|direct|definition|"
                      r"procurement|purchasing|goods|materials|services|glossary|guide|tips|"
                      r"examples|best|top|how|what|why|headline|profile|connections|message|send|view|meet|our|directors|board|management|leadership|executives|staff|senior|founder|co|cto|ceo|owner|seniority|liked|promoted|excited|share|software|developer|designer|partner|sales|marketing|operations|head|lead|leader|people|jobs|articles|experience|education|skills|engineer|engineers)\b", re.I)
BAD_TITLE = re.compile(r"(recent|activity|shared|→|\U0001F4A1|\bvs\b|@|http|<|>)", re.I)


def company_core(co):
    """公司名核心词（去掉 Inc/LLC/Ltd/Co/Company 等法律后缀后取最长 token）"""
    legal = {"inc", "llc", "ltd", "co", "company", "gmbh", "srl", "sas", "bv", "plc",
             "corp", "corporation", "limited", "the"}
    words = [w for w in re.split(r"[^A-Za-z0-9]+", co or "") if w and w.lower() not in legal]
    return max(words, key=len) if words else ""


def _clean_title(t, company=""):
    t = re.split(r"\s+[|–—]\s+|\s+-\s+", t.strip())[0].strip(" -–—|,")
    if company and company.lower() in t.lower():
        t = re.sub(re.escape(company), "", t, flags=re.I).strip(" -–—|,")
    return t[:80]


def extract_dm_from_text(text, company="", strict_company=False):
    """从网页/LinkedIn 摘要文本提取 1 位决策人（name, title）；提不到返回 None

    strict_company=True（Tavily 搜索结果用）：命中姓名/职位附近的窗口里必须出现公司核心词，
    避免把无关公司的 LinkedIn 人物（如 Frencken）拼到目标公司头上。
    """
    if not text:
        return None
    core = company_core(company) if strict_company else ""

    def _win_ok(start, end):
        if not core:
            return True
        w = text[max(0, start - 100): end + 120].lower()
        return core.lower() in w

    cands = []
    # ① Name - Title（同行）
    for m in re.finditer(r"(%s)\s*[|–—\-:]\s*([^\n|]{3,90})" % NAME_RE.pattern, text):
        nm = re.sub(r"\s+", " ", m.group(1)).strip()
        title = m.group(2).strip()
        if ROLE_RE.search(title) and not BAD_NAME.search(nm) and not BAD_TITLE.search(title) \
                and _win_ok(m.start(), m.end()):
            cands.append((nm, _clean_title(title, company)))
    # ② Title - Name（同行，如 LinkedIn 标题 "Purchasing Manager - Jane Doe"）
    for m in re.finditer(r"([A-Za-z/& ]{4,45})\s*[|–—\-]\s*(%s)(?:\s*[-–—|]|$|\n)" % NAME_RE.pattern, text):
        title = m.group(1).strip()
        nm = re.sub(r"\s+", " ", m.group(2)).strip()
        if ROLE_RE.search(title) and not BAD_NAME.search(nm) and not BAD_TITLE.search(title) \
                and _win_ok(m.start(), m.end()):
            cands.append((nm, _clean_title(title, company)))
    # ③ 相邻两行：Name \n Title
    lines = [re.sub(r"\s+", " ", x).strip() for x in text.splitlines() if x.strip()]
    for idx, (a, b) in enumerate(zip(lines, lines[1:])):
        if NAME_RE.fullmatch(a) and ROLE_RE.search(b) and len(b) <= 90 and not BAD_NAME.search(a) and not BAD_TITLE.search(b):
            if core:
                blk = " ".join(lines[max(0, idx - 2): idx + 3]).lower()
                if core.lower() not in blk:
                    continue
            cands.append((a, _clean_title(b, company)))
        # ④ Title \n Name（官网团队页常见：「Managing Director」「Stephen Mckay」）
        if ROLE_RE.search(a) and len(a) <= 90 and NAME_RE.fullmatch(b) \
                and not BAD_NAME.search(b) and not BAD_TITLE.search(a):
            if core:
                blk = " ".join(lines[max(0, idx - 2): idx + 3]).lower()
                if core.lower() not in blk:
                    continue
            cands.append((b, _clean_title(a, company)))
    if not cands:
        return None
    # 去重 + 优先级：purchasing/procurement/supply chain/hardware/mechatronics/founder/cto 优先
    seen, pick = set(), None
    for nm, title in cands:
        key = nm.lower()
        if key in seen:
            continue
        seen.add(key)
        cur = {"name": nm, "title": title}
        if pick is None:
            pick = cur
        if re.search(r"(purchasing|procurement|supply[\s-]?chain|hardware|mechatronic|"
                     r"founder|chief technology|\bcto\b)", title, re.I):
            pick = cur
            break
    return pick


_GITHUB_LINK_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.I)


def _extract_github_repo(row):
    """repo 字段优先；其次 contact_url / f_what / bio 里的 github.com/<org>/<repo> 链接。"""
    try:
        repo = (row["repo"] or "").strip()
    except Exception:
        repo = (row.get("repo") or "").strip() if isinstance(row, dict) else ""
    if not repo:
        for k in ("contact_url", "f_what", "bio"):
            try:
                v = str(row[k] or "")
            except Exception:
                v = str(row.get(k) or "") if isinstance(row, dict) else ""
            m = _GITHUB_LINK_RE.search(v)
            if m:
                repo = m.group(1)
                break
    repo = re.sub(r"\.git$", "", (repo or "").strip().strip("/"))
    return repo


def github_dm(row, on_request=None, usage=None):
    """公开 commit 作者同域邮箱：不限 source='github'；仅高优非鬼屋终端有 GitHub 链接才查。"""
    try:
        _bucket = (row["bucket"] or "").strip()
    except Exception:
        _bucket = (row.get("bucket") or "").strip() if isinstance(row, dict) else ""
    if _bucket != "terminal":          # P2-14：空 bucket 也直接拒绝
        return None
    try:
        if _is_animatronics_row(row):
            return None
    except Exception:
        pass
    repo = _extract_github_repo(row)
    dom = (row["domain"] or "").strip().lower()
    if not repo or not dom:
        return None
    url = f"https://api.github.com/repos/{repo}/commits?per_page=50"
    try:
        _net_tick(usage, "page", "github_api", on_request=on_request, meta={"repo": repo})
        req = urllib.request.Request(url, headers={**UA, "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            arr = json.loads(r.read())
    except Exception:                   # noqa: BLE001
        return None
    for c in arr if isinstance(arr, list) else []:
        au = ((c.get("commit") or {}).get("author") or {})
        em = (au.get("email") or "").strip().lower()
        nm = (au.get("name") or "").strip()
        local = em.split("@")[0]
        if em.endswith("@" + dom) and nm and not BAD.search(em) \
                and local not in GENERIC_LOCAL \
                and not re.search(r"(project|committee|team|bot|github|postmaster)", nm + " " + local, re.I):
            return {"email": em, "name": nm, "title": "Contributor"}
    return None


def join_emails_fit(emails, limit):
    """按完整地址拼接 CSV，保证不超过 limit 字符（绝不截断半个邮箱）。"""
    kept = []
    joined = ""
    for raw in emails or []:
        m = (raw or "").strip()
        if not m:
            continue
        cand = (joined + "," + m) if joined else m
        if len(cand) > limit:
            break
        kept.append(m)
        joined = cand
    return joined


def _norm_company(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    for x in ("gmbh", "sas", "sarl", "srl", "ltd", "inc", "llc", "co", "company", "limited"):
        s = re.sub(r"\b%s\b" % re.escape(x), " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def french_company_dm(dom, company, on_request=None, usage=None):
    """法国政府免 Key 开放 API（2026-12-21）：按公司名查 dirigeants。
    只做确认匹配的 fallback；超时/无结果/公司名不匹配一律返回 None（不抛错）。"""
    co = (company or "").strip()
    if not co or len(co) < 3:
        return None
    try:
        url = "https://recherche-entreprises.api.gouv.fr/search?" + urllib.parse.urlencode(
            {"q": co, "page": 1, "per_page": 5})
        raw = (fetch(url, timeout=12) if on_request is None and usage is None
               else fetch(url, timeout=12, on_request=on_request, usage=usage))
        data = json.loads(raw)
    except Exception as e:               # noqa: BLE001
        print(f"  · 法国 API 查询失败：{type(e).__name__}", file=sys.stderr)
        return None
    target = _norm_company(co)
    for res in (data.get("results") or [])[:5]:
        nm = _norm_company(res.get("nom") or res.get("nom_complet")
                           or res.get("nom_raison_sociale") or "")
        if not nm or (target and target not in nm and nm not in target):
            continue
        for p in (res.get("dirigeants") or []):
            nom = (p.get("nom") or "").strip()
            pre = (p.get("prenoms") or "").strip()
            if not nom and not pre:
                continue
            name = ("%s %s" % (pre, nom)).strip()
            title = (p.get("qualite") or "").strip() or "Dirigeant"
            return {"name": name, "title": title}
    return None


def infer_dm_one(row, keys, on_request=None, usage=None):
    """Step A：0 Hunter 积分找 1 位决策人（返回 dict{name,title,email?} 或 None）"""
    dom = (row["domain"] or "").strip().lower().replace("www.", "")
    co = (row["name"] or row["company"] or dom.split(".")[0]).strip()
    if dom.endswith(".fr") or "法国" in (row["location"] if "location" in row.keys() else ""):
        dm = (french_company_dm(dom, co) if on_request is None and usage is None
              else french_company_dm(dom, co, on_request=on_request, usage=usage))
        if dm:
            return dm
    dm = (github_dm(row) if on_request is None and usage is None
          else github_dm(row, on_request=on_request, usage=usage))
    if dm:
        return dm
    if _needs_registry_hunt(row):
        dm = (hunt_registry_emails(dom, keys) if on_request is None and usage is None
              else hunt_registry_emails(dom, keys, on_request=on_request, usage=usage))
        if dm:
            return dm
    best = None
    for path in ("/about", "/about-us", "/team", "/leadership", "/impressum",
                 "/company", "/ueber-uns", "/kontakt", "/mentions-legales",
                 "/qui-sommes-nous", "/chi-siamo", "/o-nas",
                 "/staff", "/contact", "/contact-us", "/people"):
        try:
            _u = "https://" + dom.rstrip("/") + path
            html = (fetch(_u, timeout=12) if on_request is None and usage is None
                    else fetch(_u, timeout=12, on_request=on_request, usage=usage))
        except Exception:               # noqa: BLE001
            continue
        dm = extract_dm_from_text(text_of(html), co)
        if dm:
            best = dm
            if re.search(r"(purchasing|procurement|supply[\s-]?chain|founder|cto)", dm["title"], re.I):
                break
    if best:
        return best
    # Tavily 定向 LinkedIn
    q = (f'site:linkedin.com/in "{co}" (purchasing OR procurement OR "supply chain" '
         f'OR hardware OR mechatronics OR founder OR CTO)')
    try:
        txt = (tv_rot(q, keys) if on_request is None and usage is None
               else tv_rot(q, keys, on_request=on_request, usage=usage))
    except Exception:                   # noqa: BLE001
        return None
    dm = extract_dm_from_text(txt, co, strict_company=True)
    if dm:
        return dm
    return None


def _row_val(row, key, default=""):
    try:
        return row[key] or default
    except Exception:
        return (row.get(key) or default) if isinstance(row, dict) else default


def _has_personal_direct(row):
    addrs = []
    for k in ("verified_email", "hunter_email"):
        v = str(_row_val(row, k) or "").strip()
        if v:
            addrs.append(v)
    for e in str(_row_val(row, "emails") or "").split(","):
        if e.strip():
            addrs.append(e.strip())
    for e in addrs:
        local = e.split("@")[0].strip().lower().split("+")[0]
        if local and local not in GENERIC_LOCAL:
            return True
    return False


def _needs_registry_hunt(row):
    """v3.4：非鬼屋 terminal + 无个人直邮（只有通用箱/纯表单/catch_all）才值得 1 条聚合旁证。"""
    if str(_row_val(row, "bucket")).strip() != "terminal":
        return False
    if str(_row_val(row, "status")).strip() in ("rejected", "parked_qdd", "delivered"):
        return False
    if str(_row_val(row, "sent_on")).strip() or str(_row_val(row, "delivered_on")).strip():
        return False
    if not str(_row_val(row, "domain")).strip():
        return False
    try:
        if _is_animatronics_row(row):
            return False
    except Exception:
        pass
    vs = str(_row_val(row, "verify_status")).strip().lower()
    if vs in ("catch_all", "catch_all_domain"):
        return True
    return not _has_personal_direct(row)


def select_registry_targets(con, limit=20):
    _src = _source_order_sql(con)
    rows = con.execute(f"""
        SELECT * FROM candidates
        WHERE bucket='terminal' AND status NOT IN ('rejected','parked_qdd','delivered')
          AND COALESCE(f_what,'')<>'' AND TRIM(COALESCE(location,''))<>''
          AND COALESCE(domain,'')<>''
          AND COALESCE(sent_on,'')='' AND COALESCE(delivered_on,'')=''
          AND COALESCE(inferred_dm,'')=''
        ORDER BY {_src}, COALESCE(servo_hits,0) DESC, id
    """).fetchall()
    out = []
    for r in rows:
        loc = _row_val(r, "location")
        if is_banned_location(loc) or _is_animatronics_row(r):
            continue
        if _needs_registry_hunt(r):
            out.append(r)
    return out[:limit] if limit else out


def select_pool(con, limit=20):
    """email_hunt 默认候选池（2026-12-18）：bucket + f_what + 无邮箱 + 未验证为准入，
    terminal 优先；不再用 servo_hits>=1 挡已过筛终端。mailbox_redirect 最高优先。"""
    _src = _source_order_sql(con)
    return con.execute(f"""
        SELECT domain,company,name,verify_status FROM candidates
        WHERE status NOT IN ('rejected','parked_qdd') AND domain<>''
          AND COALESCE(bucket,'') IN ('terminal','channel_parked')
          AND COALESCE(f_what,'')<>''           -- 先背调后挖邮箱
          AND COALESCE(emails,'')=''
          AND COALESCE(verified_on,'')=''
        ORDER BY {_src}, CASE COALESCE(bucket,'') WHEN 'terminal' THEN 0 ELSE 1 END,
                 COALESCE(servo_hits,0) DESC, id
        LIMIT ?""", (limit,)).fetchall()


def _source_rank_row(r):
    return 0 if str(_row_val(r, "source")).strip() == "mailbox_redirect" else 1


def merge_infer_targets(regular, registry, limit=0):
    """P2-13：registry 目标预留配额 + 交替合并，避免 regular>=limit 时 registry 被 rows[:limit] 饿死。
    同时保持 mailbox_redirect 最高优先（稳定排序）。
    """
    def _rid(r):
        try:
            return r["id"]
        except Exception:
            return r.get("id") if isinstance(r, dict) else id(r)
    reg, seen_reg = [], set()
    for r in registry:
        rid = _rid(r)
        if rid not in seen_reg:
            seen_reg.add(rid); reg.append(r)
    regular_u, seen_regular = [], set()
    for r in regular:
        rid = _rid(r)
        if rid not in seen_regular:
            seen_regular.add(rid); regular_u.append(r)
    regular_u.sort(key=_source_rank_row)
    reg_only = sorted([r for r in reg if _rid(r) not in seen_regular], key=_source_rank_row)
    if not limit or limit <= 0:
        return regular_u + reg_only
    if not reg_only:
        return regular_u[:limit]
    q = max(1, limit // 2)
    reg_take, reg_rest = reg_only[:q], reg_only[q:]
    regular_take = regular_u[:max(0, limit - len(reg_take))]
    out, i, j = [], 0, 0
    while len(out) < limit and (i < len(regular_take) or j < len(reg_take)):
        if i < len(regular_take):
            out.append(regular_take[i]); i += 1
        if len(out) < limit and j < len(reg_take):
            out.append(reg_take[j]); j += 1
    for r in reg_rest:
        if len(out) >= limit:
            break
        out.append(r)
    return sorted(out[:limit], key=_source_rank_row)


def ensure_inferred_col(con):
    cols = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    if "inferred_dm" not in cols:
        con.execute("ALTER TABLE candidates ADD COLUMN inferred_dm TEXT")
        con.commit()


def _is_animatronics_row(r):
    tree = ""
    try:
        tree = r["tree_node_id"] or ""
    except Exception:
        pass
    if tree == "industry/animatronics":
        return True
    txt = " ".join(str(r[k] or "") for k in
                   ("name", "company", "f_what", "f_hook", "f_pain", "industry_tags")
                   if k in r.keys())
    return bool(re.search(
        r"animatronic|\bhaunt(?:ed|s)?\b|鬼屋|人偶|creature|\bpuppet(?:s)?\b|"
        r"dark\s*ride|暗黑骑乘|橱窗|特效|道具|\bprop(?:s)?\b", txt, re.I))


_CONTACT_SPLIT_RE = re.compile(r"\s*(?:/|、|;|,|&|\band\b)\s*", re.I)
_CONTACT_TITLE_RE = re.compile(
    r"^(?:(?:Prof|Dr|Dipl|Ing|Mr|Mrs|Ms|Mx)\.?(?:\s*[-–]\s*(?:Ing|Dr|Prof)\.?)?\s*)+", re.I)


def extract_contact_names(contact):
    """从 f_contact 提取真人姓名（支持 /、/;/,/& 多人与 Dr. 等头衔）。"""
    out = []
    for part in _CONTACT_SPLIT_RE.split(contact or ""):
        nm = _CONTACT_TITLE_RE.sub("", part.strip()).strip(" .-")
        if len(nm) < 3 or not re.search(r"[A-Za-zÀ-ÿ]", nm):
            continue
        if nm.lower() not in {x.lower() for x in out}:
            out.append(nm)
    return out


def direct_upgrade_dm(row, extra_domains=None):
    """已核实 f_contact / hunter_name 的终端：不请求 Tavily，直接生成 4 种常见邮箱格式。

    f_contact 为空但 hunter_name 非空时用 Hunter 姓名直推，不覆盖 Hunter 原有姓名。
    """
    names = extract_contact_names(row["f_contact"] if "f_contact" in row.keys() else "")
    source = "f_contact"
    title = (row["f_contact_title"] if "f_contact_title" in row.keys() else "") or ""
    if not names:
        names = extract_contact_names(row["hunter_name"] if "hunter_name" in row.keys() else "")
        source = "hunter_name"
        title = (row["hunter_position"] if "hunter_position" in row.keys() else "") or ""
    if not names:
        return None
    root = (row["root_domain"] if "root_domain" in row.keys() else "") or ""
    dom = (row["domain"] if "domain" in row.keys() else "") or ""
    base = (root or dom).strip().lower().replace("https://", "").replace("http://", "").strip("/")
    if base.startswith("www."):
        base = base[4:]
    doms = []
    for d in [base] + list(extra_domains or []):
        d = (d or "").strip().lower().replace("https://", "").replace("http://", "").strip("/").rstrip(".")
        if d.startswith("www."):
            d = d[4:]
        if d and "." in d and d not in doms:
            doms.append(d)
    cands = []
    for d in doms:
        for nm in names:
            # 直推不使用公开样本反推格式：role_account 的 shop@/info@ 不能代表个人前缀
            for e in guess_emails(nm, d, None, row["company_size"] if "company_size" in row.keys() else None,
                                  row["employees_count"] if "employees_count" in row.keys() else None,
                                  allow_multi=True):
                if e not in cands:
                    cands.append(e)
    if not cands:
        return None
    return {"email": cands[0], "emails": cands, "name": " / ".join(names),
            "title": title, "source": source}


def select_infer_targets(con, upgrade=False):
    _src = _source_order_sql(con)
    if upgrade:
        rows = con.execute(f"""
            SELECT * FROM candidates
            WHERE bucket='terminal' AND status NOT IN ('rejected','parked_qdd')
              AND COALESCE(f_what,'')<>'' AND TRIM(COALESCE(location,''))<>''
              AND COALESCE(domain,'')<>''
              AND COALESCE(verify_status,'')='role_account'
              AND COALESCE(sent_on,'')='' AND COALESCE(delivered_on,'')=''
              AND COALESCE(verify_note,'') NOT LIKE '%[upgrade]%'
            ORDER BY {_src}, COALESCE(servo_hits,0) DESC, id""").fetchall()
    else:
        rows = con.execute(f"""
            SELECT * FROM candidates
            WHERE bucket='terminal' AND status NOT IN ('rejected','parked_qdd')
              AND COALESCE(f_what,'')<>'' AND TRIM(COALESCE(location,''))<>''
              AND COALESCE(f_contact,'')='' AND COALESCE(hunter_name,'')=''
              AND COALESCE(verify_status,'') NOT IN ('catch_all','catch_all_domain')
              AND COALESCE(verified_on,'')=''
              AND COALESCE(domain,'')<>''
            ORDER BY {_src}, COALESCE(servo_hits,0) DESC, id""").fetchall()
    out = []
    for r in rows:
        loc = r["location"] or ""
        if "加拿大" in loc or is_banned_location(loc):
            continue
        if upgrade and _is_animatronics_row(r):
            continue
        out.append(r)
    return out


def merge_learned_emails(old_emails, cand_list, source):
    """把推导出的候选写回 emails 时的收口规则。

    f_contact / hunter_name 直推只是姓名推导：候选邮箱留在 inferred_dm 供验证，
    不能把 4~16 条未验证猜想灌进 emails（会污染客户卡【备选地址】）。
    普通 --infer-dm 仍沿用原行为（候选 + 原有公开邮箱）。
    """
    old = [x.strip() for x in (old_emails or "").split(",") if x.strip()]
    if source in ("f_contact", "hunter_name"):
        return old
    seen = {c.lower() for c in cand_list}
    return list(cand_list) + [m for m in old if m.lower() not in seen]


def run_infer_dm(domains=None, dry_run=False, limit=20, upgrade=False, extra_domains=None,
                 db_path=None, only_ids=None, batch_id=None, query_ids=None,
                 run_id=None, strict_scope=False, on_request=None, usage=None):
    if db_path is not None and not str(db_path).strip():
        print("❌ db_path 不能为空路径")
        return 2
    if strict_scope and all(x is None for x in (domains, only_ids, batch_id, query_ids, run_id)):
        print("❌ --strict-scope 必须提供范围参数")
        return 2
    if domains is not None:
        if isinstance(domains, str):
            domains = [d.strip().lower().replace("www.", "")
                       for d in domains.split(",") if d.strip()]
        else:
            domains = [str(d).strip().lower().replace("www.", "")
                       for d in domains if str(d).strip()]
        if not domains:
            print("范围为空（domains 为空集），直接返回，不扫全库")
            return 0
    con = sqlite3.connect(Path(db_path) if db_path else DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure_inferred_col(con)
    try:
        scope_ids = _resolve_scope_ids(con, only_ids=only_ids, batch_id=batch_id,
                                       query_ids=query_ids, run_id=run_id)
    except (ValueError, sqlite3.DatabaseError) as e:
        print(f"❌ 范围解析失败：{type(e).__name__}: {e}", file=sys.stderr)
        con.close()
        return 2
    if scope_ids is not None and not scope_ids:
        print("范围为空（批内/指定候选为空集），直接返回，不扫全库")
        con.close()
        return 0
    keys = load_keys()
    rows = select_infer_targets(con, upgrade=upgrade)
    _reg_rows = [] if upgrade else select_registry_targets(con, limit=limit or 0)
    if scope_ids is not None:
        _sid = set(scope_ids)
        rows = [r for r in rows if r["id"] in _sid]
        _reg_rows = [r for r in _reg_rows if r["id"] in _sid]
    if domains is not None:
        ds = {d.lower().replace("www.", "") for d in domains}
        def _dom_ok(r):
            return any((r[k] or "").lower().replace("www.", "") in ds
                       for k in ("domain", "root_domain") if k in r.keys())
        rows = [r for r in rows if _dom_ok(r)]
        _reg_rows = [r for r in _reg_rows if _dom_ok(r)]
    rows = merge_infer_targets(rows, _reg_rows, limit if limit else 0)
    if not keys and not upgrade and not wsc.has_deepseek_key():
        print("❌ 没有 Tavily key，也没有 DeepSeek Search 配置")
        con.close()
        return 2
    print(f"【--{'upgrade-role' if upgrade else 'infer-dm'}】目标 {len(rows)} 家（dry-run={dry_run}）\n")
    hit = 0
    _kw = {}
    if on_request is not None or usage is not None:
        _kw = {"on_request": on_request, "usage": usage}
    for r in rows:
        dm = None
        if upgrade:
            dm = direct_upgrade_dm(r, extra_domains=extra_domains)
        if dm is None:
            dm = infer_dm_one(r, keys, **_kw) if _kw else infer_dm_one(r, keys)
        if not dm:
            print(f"  · {r['name'][:24]:<26}{(r['domain'] or '')[:26]:<28}未找到决策人")
            continue
        name, title = (dm.get("name") or "").strip(), (dm.get("title") or "").strip()
        dom = (r["domain"] or "").strip().lower()
        email = (dm.get("email") or "").strip().lower()
        _is_registry = (dm.get("source") == "app_store_registry")
        if dm.get("source") in ("f_contact", "hunter_name"):
            cand_list = [x.strip().lower() for x in (dm.get("emails") or []) if x]
        else:
            cand_list = [email] if email else []
            if not cand_list:
                sample = [x.strip() for x in (r["emails"] or "").split(",") if x.strip()]
                # 已拿到真名 + 非 catch_all 优质终端（trigger 已保证）→ 允许最多 4 种常见格式
                cand_list = guess_emails(name, dom, sample, r["company_size"],
                                         r["employees_count"], allow_multi=True)
        if not cand_list or (not name and not _is_registry):
            print(f"  · {r['name'][:24]:<26}{dom:<28}信息不全（name={name!r}）")
            continue
        hit += 1
        email = cand_list[0]
        payload = {"email": email, "emails": cand_list, "name": name, "title": title}
        if dm.get("source"):
            payload["source"] = dm["source"]
        if dm.get("source_proof"):
            payload["source_proof"] = dm["source_proof"]
        new_mails = merge_learned_emails(r["emails"], cand_list, dm.get("source"))
        print(f"  ✅ {r['name'][:24]:<26}{dom:<28}{name or '(registry)'} / {title or '—'} → {' | '.join(cand_list)}")
        if not dry_run:
            con.execute("UPDATE candidates SET inferred_dm=?, emails=? WHERE id=?",
                        (json.dumps(payload, ensure_ascii=False),
                         join_emails_fit(new_mails, 250), r["id"]))
            con.commit()          # 每家立刻落盘，防 560s 超时整趟白跑
    print(f"\n命中 {hit}/{len(rows)} 家{'（dry-run 未写库）' if dry_run else ''}")
    con.close()
    return 0

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--domains", "--only-domains", "--scope-domains", dest="domains",
                    default=None)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--infer-dm", action="store_true", help="免费定人（0 Hunter 积分）")
    ap.add_argument("--upgrade-role", action="store_true",
                    help="2026-12-21：对 role_account 的优质终端二次定人（写 inferred_dm，交给 verify_api --upgrade-role）")
    ap.add_argument("--dry-run", action="store_true", help="配合 --infer-dm/--upgrade-role：只打印不写库")
    ap.add_argument("--limit", type=int, default=20,
                    help="默认 20 家；显式 --limit 0 全量")
    ap.add_argument("--db", default=None, help="指定 SQLite 库路径（默认主库 02-线索/leads.db）")
    ap.add_argument("--extra-domains", default="",
                    help="配合 --upgrade-role：额外推导域名（逗号分隔，如 isento.de）")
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
    if a.strict_scope and all(x is None for x in
                              (a.domains, a.only_ids, a.batch_id, a.query_ids, a.run_id)):
        print("❌ --strict-scope 必须提供范围参数")
        return 2
    db_path = Path(a.db) if a.db else DB
    if a.usage_json is not None:
        try:
            if Path(a.usage_json).resolve() == db_path.resolve():
                print("❌ --usage-json 不能与 --db 指向同一文件，拒绝执行（防止覆盖 SQLite）")
                return 2
        except OSError as e:
            print(f"❌ 路径解析失败：{type(e).__name__}: {e}", file=sys.stderr)
            return 2
    reset_net_usage()
    if a.infer_dm or a.upgrade_role:
        if a.domains is not None:
            doms = [d.strip() for d in a.domains.split(",") if d.strip()]
            if not doms:
                print("范围为空（domains 为空集），直接返回，不扫全库")
                _dump_usage(a.usage_json, _NET_USAGE)
                return 0
        else:
            doms = None
        extra = [x.strip() for x in a.extra_domains.split(",") if x.strip()]
        rc = run_infer_dm(domains=doms, dry_run=a.dry_run, limit=a.limit,
                          upgrade=a.upgrade_role, extra_domains=extra,
                          db_path=db_path, only_ids=a.only_ids, batch_id=a.batch_id,
                          query_ids=a.query_ids, run_id=a.run_id,
                          strict_scope=a.strict_scope)
        _dump_usage(a.usage_json, _NET_USAGE)
        return rc

    con = sqlite3.connect(db_path, timeout=30)
    con.row_factory = sqlite3.Row

    if a.list:
        rows = list(con.execute("""SELECT domain,company,emails
                                   FROM candidates WHERE COALESCE(emails,'')<>''"""))
        print(f"已挖到地址 {len(rows)} 家\n")
        for r in rows:
            print(f"  {r['domain']:<26}{(r['company'] or '')[:22]:<24}{r['emails']}")
        con.close()
        return 0

    doms_explicit = None
    if a.domains is not None:
        doms_explicit = [d.strip().lower().replace("www.", "")
                         for d in a.domains.split(",") if d.strip()]
        if not doms_explicit:
            print("范围为空（domains 为空集），直接返回，不扫全库")
            con.close()
            _dump_usage(a.usage_json, _NET_USAGE)
            return 0
    try:
        scope_ids = _resolve_scope_ids(con, only_ids=a.only_ids, batch_id=a.batch_id,
                                       query_ids=a.query_ids, run_id=a.run_id)
    except (ValueError, sqlite3.DatabaseError) as e:
        print(f"❌ 范围解析失败：{type(e).__name__}: {e}", file=sys.stderr)
        con.close()
        _dump_usage(a.usage_json, _NET_USAGE)
        return 2
    if scope_ids is not None and not scope_ids:
        print("范围为空（批内/指定候选为空集），直接返回，不扫全库")
        con.close()
        _dump_usage(a.usage_json, _NET_USAGE)
        return 0
    cols = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    if "email_format" not in cols:
        con.execute("ALTER TABLE candidates ADD COLUMN email_format TEXT")
        con.commit()

    targets = []          # (domain, name, candidate_id_or_None)
    if scope_ids is not None:
        ph = ",".join("?" * len(scope_ids))
        rows = con.execute(
            f"SELECT id,domain,company,name FROM candidates WHERE id IN ({ph}) "
            f"AND domain<>'' AND COALESCE(emails,'')='' "
            f"AND status NOT IN ('rejected','parked_qdd') ORDER BY id",
            tuple(scope_ids)).fetchall()
        targets = [(r["domain"], r["company"] or r["name"] or "", r["id"]) for r in rows]
        if doms_explicit is not None:
            ds = set(doms_explicit)
            targets = [(d, n, cid) for d, n, cid in targets
                       if (d or "").lower().replace("www.", "") in ds]
        if not targets:
            print("范围为空（批内候选均已补齐或为空），直接返回，不扫全库")
            con.close()
            _dump_usage(a.usage_json, _NET_USAGE)
            return 0
    elif doms_explicit is not None:
        targets = [(d, "", None) for d in doms_explicit]
    else:
        # 按需触发（2026-12-11 加）：只有 L1 首页 + L2 子页都没拿回
        # 主表级邮箱（safe/valid/role_account）的高分域，才值得花 Tavily 配额。
        # 否则每域 2 次查询 × 20+ 家/天 = 40+ 次/天，免费额度很快打穿。
        targets = [(r["domain"], r["company"] or r["name"] or "", None)
                   for r in select_pool(con, limit=20)]

    keys = load_keys()
    if not keys and not wsc.has_deepseek_key():
        print("❌ 没有 Tavily key，也没有 DeepSeek Search 配置")
        con.close()
        _dump_usage(a.usage_json, _NET_USAGE)
        return 2

    hit = 0
    for dom, name, cid in targets:
        em, fmt = hunt(dom, name or dom.split(".")[0], keys)
        if em:
            hit += 1
            # 格式库只在「非 catch_all 域」才有推断价值：通配域上按格式拼出来的
            # 个人邮箱 Reoon 验不了真，盲发退信率高于官方公开的通用地址。
            if cid is not None:
                row = con.execute("SELECT COALESCE(verify_status,'') FROM candidates WHERE id=?",
                                  (cid,)).fetchone()
            else:
                row = con.execute("SELECT COALESCE(verify_status,'') FROM candidates "
                                  "WHERE domain=?", (dom,)).fetchone()
            vs = row[0] if row else ""
            fmt_use = "" if vs == "catch_all" else fmt[:40]
            if vs == "catch_all" and fmt:
                print(f"     ⚠ {dom} 是 catch_all 域，格式「{fmt}」不作推断依据")
            if cid is not None:
                con.execute("UPDATE candidates SET emails=?, email_format=?, "
                            "note=COALESCE(note,'')||' | email_hunt' WHERE id=? AND domain=?",
                            (join_emails_fit(em, 200), fmt_use, cid, dom))
            else:
                con.execute("UPDATE candidates SET emails=?, email_format=?, "
                            "note=COALESCE(note,'')||' | email_hunt' WHERE domain=?",
                            (join_emails_fit(em, 200), fmt_use, dom))
            print(f"  ✅ {dom:<26}{','.join(em)[:60]}")
            if fmt:
                print(f"     {'':26}格式: {fmt}")
        else:
            print(f"  · {dom:<26}未找到")
    con.commit()
    print(f"\n{hit}/{len(targets)} 个域挖到地址（需再走 verify_api 验证）")
    _dump_usage(a.usage_json, _NET_USAGE)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
