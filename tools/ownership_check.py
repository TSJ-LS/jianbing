"""
归属检查：这家公司还是不是「自己说了算」的买家？

起因（2026-12-14）：Inertial Labs 已被 VIAVI Solutions（NASDAQ: VIAV）以 1.5 亿美元收购，
但它看起来还是家「美国小公司」。给这种已经并表的分公司投定制资源大概率白谈
——集团统一采购时，2-20 人的团队根本没有选供应商的权力。

做法：对已通过快筛、已背调的终端，搜「公司名 + acquired by / subsidiary of」，
命中母公司就写进备注并按集团规模压优先级。

用法：
    python tools/ownership_check.py --limit 10            # 草稿
    python tools/ownership_check.py --limit 10 --commit
    python tools/ownership_check.py --domain x.com --commit   # 定向核查

⚠️ 正则里禁用 \\b：工具链走 JSON 传送，\\b 会被当成退格符变成 0x08，
   正则编译通过但永远不命中（本项目已踩三次）。改用 (?:^|[^A-Za-z])。
"""
import argparse
import json
import re
import sqlite3
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import web_search_client as wsc  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
ENV = ROOT / ".env"

# 母公司名：最多 4 个首字母大写的词
PROPER = r"([A-Z][A-Za-z0-9&.\-]*(?:\s+[A-Z][A-Za-z0-9&.\-]*){0,3})"
# 明显是集团/公司的字眼（命中即可采信单次结果）
BIG_GROUP = re.compile(
    r"(?:Inc\.?|Corporation|Corp\.?|Group|Holdings|Solutions|Technologies|Systems|"
    r"Industries|International|plc|GmbH|Ltd|Limited|S\.A\.|N\.V\.)", re.I)
# 公司名里不该出现的虚词（防 "In 1989, it was" 这类噪声）
NOISE = re.compile(r"^(?:it|was|is|became|settled|has|have|the|and|for|with|from|this|that)$",
                   re.I)


def _norm(s):
    """去空白并小写：库里常存 'Inertiallabs'，正文写 'Inertial Labs'"""
    return re.sub(r"\s+", "", s or "").lower()


def _sentences(text):
    out = []
    for para in (text or "").splitlines():
        out += [x for x in re.split(r"(?<=[.!?])\s+", para) if x.strip()]
    return out


def parse_parent(text, company):
    """同一句里同时出现「本公司」与「收购/子公司」短语时，才抽母公司。
    空格无关比较；出现 2 次才采信，单次必须是明显集团名。
    """
    comp_n = _norm(company)
    if len(comp_n) < 4:
        return []
    head = r"(?:^|[^A-Za-z])"
    # 关键词用小写内联组 (?i:...) 做大小写无关；PROPER 必须**保持大小写敏感**，
    # 否则 [A-Z] 会吃到小写词，抽成 "VIAVI Solutions in December"（实测踩过）
    # (正则, 是否强证据)。强证据 = 句式本身足够特定，命中一次即可采信
    pats = [
        (head + r"(?i:acquired|bought)\s+(?i:by)\s+" + PROPER, True),
        (head + r"(?i:subsidiary)\s+(?i:of)\s+" + PROPER, True),
        (head + r"(?:(?i:now)\s+)?(?i:part)\s+(?i:of)\s+" + PROPER, False),
        # 官网标题常见写法：Inertial Labs, a VIAVI Solutions Company
        (head + r"(?i:a)\s+" + PROPER + r"\s+(?i:company|business|brand)", False),
        # 标题句式：VIAVI to acquire Inertial Labs
        (PROPER + r"\s+(?:(?i:to)\s+)?(?i:acquires?|acquired|completes?\s+(?:the\s+)?acquisition\s+of)\s+", True),
    ]
    hits = []
    for sent in _sentences(text):
        if comp_n not in _norm(sent):
            continue
        for pat, strong in pats:
            for m in re.finditer(pat, sent):
                name = m.group(1).strip(" .,'\"")
                name = re.sub(r"^(?:the|a|an)\s+", "", name, flags=re.I).strip()
                if not (3 <= len(name) <= 60):
                    continue
                if not name[0].isupper():
                    continue
                if comp_n in _norm(name) or _norm(name) in comp_n:
                    continue
                toks = name.split()
                if any(NOISE.fullmatch(t) for t in toks[1:]):
                    continue
                hits.append((name, strong))

    from collections import Counter
    cnt, strong_names = Counter(n for n, _ in hits), {n for n, s2 in hits if s2}
    out = [k for k, v in cnt.most_common() if v >= 2 or k in strong_names or BIG_GROUP.search(k)]
    return out[:3]


STATE_OWNED = re.compile(
    r"(?:(?i:government|state)[- ]owned|(?i:public\s+sector\s+undertaking)|"
    r"PSU|(?i:ministry\s+of\s+defence)|(?i:navratna)|(?i:wholly\s+owned\s+by\s+the\s+government)|"
    r"(?i:a\s+government\s+agency))", re.I)


def state_owned(text, anchors):
    """国有/政府持股：采购走集中招标，同样不该投定制资源。
    anchors 给多个候选写法（库名 / 域名根 / 连字符前段），因为库里常存
    'Bel-india' 而正文写 'BEL'。"""
    cands = [_norm(x) for x in anchors if x and len(_norm(x)) >= 3]
    for sent in _sentences(text):
        ns = _norm(sent)
        if any(c in ns for c in cands) and STATE_OWNED.search(sent):
            return True
    return False


def hunter_key():
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            if line.startswith("HUNTER_API_KEY"):
                parts = line.split("=", 1)
                if len(parts) == 2:
                    return parts[1].strip()
    return None


_HUNTER_RESTRICTED = False


def hunter_company(dom, hk):
    """Hunter Company Enrichment；遇 restricted_account 后本轮直接静默跳过。"""
    global _HUNTER_RESTRICTED
    if not hk or not dom or _HUNTER_RESTRICTED:
        return {}
    url = ("https://api.hunter.io/v2/companies/find?"
           + urllib.parse.urlencode({"domain": dom, "api_key": hk}))
    req = urllib.request.Request(url, headers={"User-Agent": "jianbing/1.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return (json.loads(r.read()).get("data") or {})
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    body = e.read()[:400].decode("utf-8", "ignore")
                except Exception:
                    body = ""
                if "restricted_account" in body:
                    _HUNTER_RESTRICTED = True
                    return {}
            if attempt == 2:
                return {}
        except Exception:
            if attempt == 2:
                return {}


def tavily_key():
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            if line.startswith("TAVILY_API_KEY"):
                return line.split("=", 1)[1].strip()
    cfg = Path.home() / "AppData/Local/hermes/config.yaml"
    if cfg.exists():
        m = re.search(r"tavily:\s*(tvly-\S+)", cfg.read_text(encoding="utf-8", errors="ignore"))
        if m:
            return m.group(1)
    return None


def tavily(q, key, n=6):
    """统一走 Tavily → DeepSeek Search 兜底；返回 {'results': [...]} 兼容旧调用。"""
    try:
        items, _backend = wsc.search_with_fallback(
            q, tavily_keys=([key] if key else None), limit=n, allow_fallback=True)
    except Exception:
        return {}
    return {"results": [{"title": x.get("title", ""), "content": x.get("content", ""),
                         "url": x.get("url", "")} for x in items]}


def ensure_cols(con):
    have = {row[1] for row in con.execute("PRAGMA table_info(candidates)")}
    for c in ("parent_co", "parent_evidence", "ownership_checked_on", "prio_override"):
        if c not in have:
            con.execute(f"ALTER TABLE candidates ADD COLUMN {c} TEXT")
    con.commit()


def check_one(r, key, hk=None):
    """返回母公司候选列表。顺序：Hunter 官方 parent 字段（精确）→ Tavily 搜索（模糊）"""
    nm = (r["name"] or r["domain"]).replace("www.", "")

    # ① 官方字段优先：parent.domain / ultimateParent.domain
    # ⚠️ 实测（2026-12-14）该字段几乎全空：inertiallabs（已知 VIAVI 收购）、
    #    advancedanimations（已知 Garner Holt）、bel-india、capture-sys、
    #    以及 youtube.com / github.com / anthropic.com 全部为空。
    #    也就是说 Hunter 有这个 schema 但基本不填。保留这一步只因为它 0 成本、
    #    且将来 Hunter 补上数据时自动生效；真正干活的是下面的 Tavily。
    info = hunter_company(r["domain"].replace("www.", ""), hk)
    pdom = (info.get("parent") or {}).get("domain") or ""
    udom = (info.get("ultimateParent") or {}).get("domain") or ""
    target = pdom or udom
    if target:
        pname = (hunter_company(target, hk) or {}).get("name") or target
        return [f"{pname}（Hunter parent={target}）"]

    dom_root = r["domain"].replace("www.", "").split(".")[0]
    queries = [f'"{nm}" acquired by OR "a subsidiary of" OR "now part of"',
               f'{dom_root} acquired by OR "a subsidiary of" OR "now part of"']
    got_any = False
    for q in queries:
        d = tavily(q, key)
        results = d.get("results", []) if isinstance(d, dict) else []
        if results:
            got_any = True
        text = " ".join((x.get("title", "") + " " + x.get("content", ""))
                        for x in results)
        for anchor in (nm, dom_root):
            got = parse_parent(text, anchor)
            if got:
                return list(dict.fromkeys(got))[:3]
        anchors = [nm, dom_root, dom_root.split("-")[0]]
        if state_owned(text, anchors):
            return ["国有/政府控股（集中招标）"]
    # 一次结果都没拿到 = 网络/接口失败，不能当「查过、没查到」写进库
    return [] if got_any else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--commit", action="store_true")
    ap.add_argument("--domain", nargs="+", help="只查这几家（定向核查用）")
    a = ap.parse_args()

    key = tavily_key()
    hk = hunter_key()
    if not key and not wsc.has_deepseek_key():
        sys.exit("❌ 没有 Tavily key，也未配置 DeepSeek Search（DEEPSEEK_API_KEY）")

    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure_cols(con)

    if a.domain:
        ph = ",".join("?" * len(a.domain))
        rows = con.execute(f"""
            SELECT id, domain, name, f_caution FROM candidates
            WHERE domain IN ({ph})
              AND COALESCE(ownership_checked_on,'')=''
              AND status NOT IN ('rejected','channel_parked','parked_qdd')
            """, a.domain).fetchall()
    else:
        rows = con.execute("""
            SELECT id, domain, name, f_caution FROM candidates
            WHERE bucket='terminal' AND COALESCE(domain,'')<>'' AND COALESCE(f_what,'')<>''
              AND COALESCE(ownership_checked_on,'')=''
              AND status NOT IN ('rejected','channel_parked','parked_qdd')
            ORDER BY COALESCE(servo_hits,0) DESC
            LIMIT ?""", (a.limit,)).fetchall()

    print(f"待查归属 {len(rows)} 家（每家最多 2 次 Tavily 查询）\n")
    found = 0
    for r in rows:
        parents = check_one(r, key, hk)
        if parents:
            found += 1
            # 国有/政府控股同样按「集团统采」处理
            big = any(BIG_GROUP.search(p) for p in parents) or any("国有" in p for p in parents)
            print(f"  {'★' if big else '?'} {r['domain'][:28]:<30}母公司可能：{' / '.join(parents)}")
            if a.commit:
                note = f" | 归属检查：疑似母公司 {' / '.join(parents)}（Tavily 检索）"
                con.execute("""UPDATE candidates SET parent_co=?, parent_evidence=?,
                    ownership_checked_on=date('now'),
                    f_caution=COALESCE(f_caution,'')||?
                    WHERE id=?""", (parents[0], " / ".join(parents), note, r["id"]))
                if big:
                    con.execute("UPDATE candidates SET prio_override=COALESCE(prio_override,'P3') "
                                "WHERE id=?", (r["id"],))
                con.commit()
        elif parents is None:
            print(f"  ? {r['domain'][:28]:<30}查询失败，标记留空下次重试")
        else:
            print(f"  · {r['domain'][:28]:<30}未见收购/并表信息")
            if a.commit:
                con.execute("UPDATE candidates SET ownership_checked_on=date('now') WHERE id=?",
                            (r["id"],))
                con.commit()

    con.close()
    print(f"\n命中 {found}/{len(rows)}" + ("" if a.commit else "（草稿模式，未写库）"))


if __name__ == "__main__":
    main()
