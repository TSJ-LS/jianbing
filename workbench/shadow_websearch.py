"""v4.0-Shadow A 线：WebSearch 兜底采集（Tavily 432/key 受限时接 Handoff）。

B 线 `tools/harvest_tavily.py` 遇到 432 会干净退出 rc=3，只打印“请切 Agent
web_search 兜底补采”，它自己不能调用 web_search。影子 Worker 是固定 CLI 子进程
链，因此这里新增 A 线兜底脚本：

- 复用 B 线 harvest_tavily 的队列取词 / 主域归一 / 过滤 / 写库字段口径（只 import，不改 B 线）；
- 搜索能力改走工作台同一套 DeepSeek API：`POST {LLM_BASE_URL}/v1/tools/search`
  （`llm_client.get_config()` 读取 DEEPSEEK_API_KEY / LLM_BASE_URL；DeepSeek 官方
  Web Search API，按成功请求计费，单次 count≤50；不依赖 Hermes web_search 工具）；
- 只写 `--db` 指定的影子库；`--exclude-db` 只读并入 known 主域集合，绝不写主库。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"


class WebSearchError(RuntimeError):
    pass


def _atomic_write_json(path, data):
    """请求发出前原子写 usage JSON：临时文件 + 原子替换。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp.%d" % int(time.time() * 1000000))
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def validate_db_paths(db_path, exclude_db=None):
    """B06 路径守卫：空路径/同文件一律拒绝，绝不回退默认主库。"""
    if db_path is None or not str(db_path).strip():
        raise WebSearchError("empty_db_path")
    if exclude_db is not None and not str(exclude_db).strip():
        raise WebSearchError("empty_exclude_db")
    sp = Path(db_path).expanduser().resolve()
    if exclude_db is not None:
        mp = Path(exclude_db).expanduser().resolve()
        if sp == mp:
            raise WebSearchError("same_db_path")
        try:
            if sp.exists() and mp.exists() and sp.samefile(mp):
                raise WebSearchError("same_db_path")
        except OSError:
            pass


DOMESTIC_B2B_BASES = (
    "b2b168.com", "qcc.com", "qizhidao.com", "zhongshang114.com", "changjiawang.cn",
    "tianyancha.com", "qicha360.com", "jdzj.com", "trustexporter.com", "1688.com",
    "alibaba.com", "made-in-china.com", "globalsources.com", "tradekey.com", "hc360.com",
    "makepolo.com", "qq.com", "weixin.qq.com", "sina.com.cn", "sohu.com", "163.com",
    "zhihu.com", "baidu.com", "taobao.com", "tmall.com", "jd.com", "douyin.com",
    "xiaohongshu.com", "bilibili.com", "csdn.net", "cnblogs.com", "juejin.cn",
    "zol.com.cn", "pconline.com.cn", "chinaz.com", "51job.com", "liepin.com", "58.com",
    "ganji.com",
)
DOMESTIC_SIGNAL_KEYWORDS = (
    "ICP备", "ICP证", "备案号", "营业执照", "微信公众号", "微信小程序", "阿里巴巴", "慧聪",
    "中国制造网", "黄页", "企业库", "企业名录", "厂家网", "顺企网", "搜了网", "一呼百应",
    "马可波罗", "世界工厂", "中国供应商", "中华网", "域名交易", "站长之家", "中关村在线",
    "太平洋电脑", "太平洋汽车", "新浪", "搜狐", "网易", "腾讯", "百度", "知乎", "微博",
    "抖音", "小红书", "哔哩哔哩", "CSDN", "博客园", "掘金", "开源中国", "什么值得买",
    "大众点评", "企查查", "天眼查", "爱企查", "启信宝", "招商加盟", "工厂货源",
)
OVERSEAS_SEARCH_PROMPT = (
    "Only return official websites of real manufacturers/integrators in overseas target markets "
    "(North America, Europe, Japan, Australia, etc.). Exclude Chinese domestic manufacturers, "
    "Chinese trade-show/expo sites and B2B/yellow-pages directories. "
    "仅返回海外目标市场（北美/欧洲/日澳等）真实制造商/集成商独立官网；排除中国本土厂商、展会站及 B2B 黄页/企业库。"
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_STRIP_HOST_PREFIXES = ("www.", "m.", "wap.", "mobile.", "touch.", "h5.")


def _strip_host(host):
    d = str(host or "").strip().lower().rstrip(".")
    d = d.split("://")[-1].split("/")[0].split("?")[0].split("#")[0]
    if ":" in d and d.count(":") == 1:
        d = d.split(":", 1)[0]
    changed = True
    while changed and d.count(".") >= 2:
        changed = False
        for pre in _STRIP_HOST_PREFIXES:
            if d.startswith(pre):
                d = d[len(pre):]
                changed = True
                break
    return d


def canonical_root_domain(host_or_url):
    """A 线主域归一：剥离 m./www. 与 b2b168/qcc 等二级 B2B 前缀，再走 B 线 root_domain。"""
    d = _strip_host(host_or_url)
    if not d:
        return ""
    for base in DOMESTIC_B2B_BASES:
        if d == base or d.endswith("." + base):
            return base
    ht = _load_harvest()
    return str(ht.root_domain(d) or d).strip().lower().rstrip(".")


def classify_overseas_domain(host, title="", description="", site_name=""):
    """海外真实官网硬过滤；返回原因码（cn_tld/domestic_b2b/chinese_signal）或 None。"""
    d = _strip_host(host)
    if not d or "." not in d:
        return "invalid_host"
    if d == "cn" or d.endswith(".cn"):
        return "cn_tld"
    for base in DOMESTIC_B2B_BASES:
        if d == base or d.endswith("." + base):
            return "domestic_b2b"
    tt = str(title or "")
    ss = str(site_name or "")
    dd = str(description or "")
    text = " ".join((tt, ss, dd))
    low = text.lower()
    for kw in DOMESTIC_SIGNAL_KEYWORDS:
        if kw.lower() in low:
            return "chinese_signal"
    if len(_CJK_RE.findall(tt)) >= 2 or len(_CJK_RE.findall(ss)) >= 2:
        return "chinese_signal"
    if len(_CJK_RE.findall(dd)) >= 8:
        return "chinese_signal"
    return None


def _parse_query_ids(value):
    if value is None:
        return None
    out = []
    for x in (value if isinstance(value, (list, tuple, set)) else str(value).split(",")):
        s = str(x).strip()
        if not s:
            continue
        try:
            out.append(int(s))
        except ValueError:
            continue
    return list(dict.fromkeys(out))


def _load_harvest():
    """延迟加载 B 线 harvest_tavily，仅复用其 helper，不改其文件。"""
    tools_dir = str(TOOLS)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import harvest_tavily as ht  # noqa: PLC0415

    return ht


def _deepseek_search(query, limit=15, on_request=None):
    """调用工程工作台同一 DeepSeek API 的 Search 接口（/v1/tools/search）。

    文档：https://api-docs.deepseek.com/zh-cn/guides/search/
    返回 {"results": [{title,url,description,...}], "meta": {"served_by": "deepseek_search", ...}}。
    on_request 在每次真实 HTTP 请求发出前调用（用于 B04 记账；失败/超时照计）。
    """
    tools_dir = str(TOOLS)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    try:
        import llm_client  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        raise WebSearchError("加载 llm_client 失败：%s: %s" % (type(exc).__name__, exc))
    try:
        cfg = llm_client.get_config()
    except Exception as exc:  # noqa: BLE001
        raise WebSearchError("DeepSeek 配置不可用：%s: %s" % (type(exc).__name__, exc))
    base = str(cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
    url = (base + "/tools/search") if base.endswith("/v1") else (base + "/v1/tools/search")
    try:
        count = int(limit)
    except (TypeError, ValueError):
        count = 15
    count = max(1, min(50, count))
    prompted_query = str(query).strip() + "\n\n" + OVERSEAS_SEARCH_PROMPT
    body = json.dumps({
        "query": prompted_query,
        "count": count,
        "need_content": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + str(cfg.get("api_key") or "")},
    )
    timeout = 45
    try:
        timeout = max(10, int(cfg.get("timeout") or 45))
    except (TypeError, ValueError):
        pass
    last_err = None
    for attempt in range(3):
        # 每次实际请求发出前记账（重试也计；失败/超时照计）
        if callable(on_request):
            try:
                on_request({"kind": "search", "provider": "deepseek_search", "attempt": attempt + 1})
            except Exception:  # noqa: BLE001
                pass
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read().decode("utf-8", "replace")
            data = json.loads(raw_body)
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list):
                raise WebSearchError("DeepSeek Search 响应缺少 results")
            mapped = []
            for r in results:
                if not isinstance(r, dict):
                    continue
                mapped.append({
                    "title": str(r.get("title") or ""),
                    "url": str(r.get("url") or ""),
                    "description": str(r.get("snippet") or r.get("summary") or ""),
                    "snippet": str(r.get("snippet") or ""),
                    "summary": str(r.get("summary") or ""),
                    "date": r.get("date"),
                    "site_name": r.get("site_name"),
                    "rerank_score": r.get("rerank_score"),
                    "authority": r.get("authority"),
                })
            meta = {"served_by": "deepseek_search", "endpoint": url, "count": len(mapped)}
            return {"results": mapped, "meta": meta}
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                detail = ""
            last_err = "DeepSeek Search HTTP %s：%s" % (exc.code, detail or getattr(exc, "reason", ""))
            retryable = exc.code in (408, 429) or 500 <= int(exc.code) < 600
            if not retryable or attempt >= 2:
                break
            time.sleep((1, 3)[attempt])
        except WebSearchError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = "DeepSeek Search 请求失败：%s: %s" % (type(exc).__name__, exc)
            if attempt >= 2:
                break
            time.sleep((1, 3)[attempt])
    raise WebSearchError(last_err or "DeepSeek Search 请求失败")


def _normalize_search_result(raw):
    """兼容 fake 返回 list / {"results":[...]} / {"web":[...]} 与 Hermes dict。"""
    if isinstance(raw, dict) and isinstance(raw.get("results"), list):
        return raw.get("results") or [], (raw.get("meta") or {})
    if isinstance(raw, dict) and isinstance(raw.get("web"), list):
        return raw.get("web") or [], (raw.get("meta") or {})
    if isinstance(raw, list):
        return raw, {}
    raise WebSearchError("web_search 返回格式不可识别")


def _take_batch_queries(con, ht, batch_id, query_ids=None):
    if query_ids is not None:
        rows = ht.take(con, 0, 0, batch_id=batch_id, query_ids=query_ids)
    elif batch_id is not None:
        rows = ht.take(con, 0, 0, batch_id=batch_id)
    else:
        rows = ht.take(con, 3, 3)
    out = []
    for r in rows:
        out.append({
            "id": r["id"], "query": r["query"],
            "tree_node_id": r["tree_node_id"],
            "bucket_hint": r["bucket_hint"],
            "exclude_extra": [],
        })
    return out


def run_websearch_batch(db_path, exclude_db=None, batch_id=None, search_fn=None,
                        limit=15, dry_run=False, delay=0.0, today=None, log_fn=print,
                        query_ids=None, strict_scope=False, usage_json=None):
    """消费 batch / query_ids 的 pending 查询词并用 web_search 采集；只写 db_path 指定影子库。

    search_fn(query, limit) 可注入用于单测；默认调用 DeepSeek API Search 接口。
    query_ids 显式空集返回 empty_scope=True，不退回全库；strict_scope 缺范围参数拒绝。
    usage_json 在每次真实请求发出前原子写计数；失败/超时照计；DeepSeek 备用搜索同时记 search+model。
    返回 summary dict；失败查询保持 pending（不标记 done），便于后续重试。
    """
    ht = _load_harvest()
    summary = {
        "ok": True, "batch_id": batch_id, "queries": 0, "processed": 0,
        "failed": 0, "new_domains": 0, "cross": 0, "errors": [],
        "empty_scope": False, "refused": False, "usage": {"total": 0, "by_kind": {}},
        "filtered": {"cn_tld": 0, "domestic_b2b": 0, "chinese_signal": 0, "invalid_host": 0, "total": 0},
    }
    usage = summary["usage"]
    usage_lock = threading.Lock()

    def _write_usage():
        if not usage_json:
            return
        try:
            with usage_lock:
                _atomic_write_json(usage_json, usage)
        except Exception:  # noqa: BLE001
            pass

    def _on_request(payload):
        kind = str((payload or {}).get("kind") or "search")
        provider = str((payload or {}).get("provider") or "")
        with usage_lock:
            usage["total"] = int(usage.get("total") or 0) + 1
            by = usage.setdefault("by_kind", {})
            by[kind] = int(by.get(kind) or 0) + 1
            # 备用搜索（DeepSeek Search）同时占用搜索与模型预算
            if provider == "deepseek_search" and kind == "search":
                by["model"] = int(by.get("model") or 0) + 1
        _write_usage()

    # B06 路径守卫：任何打开/联网/写入之前先校验
    try:
        validate_db_paths(db_path, exclude_db)
    except WebSearchError as exc:
        code = str(exc)
        summary.update(ok=False, refused=True, error=code)
        log_fn("❌ websearch fallback 拒绝执行：%s（零联网零写库）" % code)
        return summary
    if strict_scope and batch_id is None and query_ids is None:
        summary.update(ok=False, refused=True, error="strict_scope_required")
        log_fn("❌ websearch fallback --strict-scope 必须提供 --batch-id 或 --query-ids")
        return summary
    if query_ids is not None:
        query_ids = _parse_query_ids(query_ids)
        if not query_ids:
            summary["empty_scope"] = True
            _write_usage()
            log_fn("websearch fallback：query_ids 为空集，直接返回，不扫全库")
            return summary

    db_path = Path(db_path)
    cfg = json.loads((ROOT / "tools" / "sources.json").read_text(encoding="utf-8"))
    global_ex = cfg.get("global_exclude", [])
    today_s = str(today or date.today().isoformat())
    _write_usage()

    con = sqlite3.connect(str(db_path), timeout=30)
    con.row_factory = sqlite3.Row
    try:
        try:
            tasks = _take_batch_queries(con, ht, batch_id, query_ids=query_ids)
        except sqlite3.Error as exc:
            summary.update(ok=False, error="query_queue: %s: %s" % (type(exc).__name__, exc))
            log_fn("❌ websearch fallback 读取 query_queue 失败：%s: %s" % (type(exc).__name__, exc))
            return summary
        summary["queries"] = len(tasks)
        if not tasks:
            if batch_id is not None or query_ids is not None:
                summary["empty_scope"] = True
                log_fn("⛔ websearch fallback：范围为空（本批/选词无 pending 查询），不扫全库")
            else:
                log_fn("⛔ websearch fallback：没有待采集的 pending 查询词")
            return summary

        known = set()
        root2id = {}
        for cid, rd, dom in con.execute(
                "SELECT id, COALESCE(root_domain,''), COALESCE(domain,'') FROM candidates"):
            r = canonical_root_domain(rd or dom)
            if r:
                known.add(r)
                root2id.setdefault(r, cid)
        try:
            for (d,) in con.execute("SELECT LOWER(COALESCE(domain,'')) FROM leads"):
                if d:
                    known.add(canonical_root_domain(d))
        except sqlite3.OperationalError:
            pass
        if exclude_db:
            try:
                known |= ht.load_exclude_known(exclude_db)
            except Exception as exc:  # noqa: BLE001
                summary.update(ok=False, error="exclude_db: %s: %s" % (type(exc).__name__, exc))
                log_fn("❌ websearch fallback 读取 --exclude-db 失败：%s: %s" % (type(exc).__name__, exc))
                return summary

        if search_fn is None:
            def _search_call(q, n):
                return _deepseek_search(q, n, on_request=_on_request)
            search_fn = _search_call
        else:
            _raw_search = search_fn

            def _search_call(q, n):
                _on_request({"kind": "search", "provider": "custom"})
                return _raw_search(q, n)
            search_fn = _search_call

        log_fn("websearch fallback (DeepSeek Search API): batch=%s pending=%d count=%d" % (
            batch_id, len(tasks), int(limit)))
        for t in tasks:
            blocked = ht.make_blocker(global_ex, t.get("exclude_extra") or [])
            tag = "[%s]%s" % (str(t["bucket_hint"])[:4], t["tree_node_id"])
            try:
                raw = search_fn(t["query"], int(limit))
                results, meta = _normalize_search_result(raw)
            except Exception as exc:  # noqa: BLE001
                summary["failed"] += 1
                msg = "%s: %s" % (type(exc).__name__, exc)
                summary["errors"].append("query #%s: %s" % (t["id"], msg))
                log_fn("  ✗ %s q#%s %s → %s（保留 pending）" % (tag, t["id"], str(t["query"])[:50], msg[:200]))
                continue

            found = {}
            hit = blk = kn = filt = 0
            q_filtered = {}
            for r in results:
                if not isinstance(r, dict):
                    continue
                url = str(r.get("url") or "").strip()
                if not url:
                    continue
                d = _strip_host(ht.dom_of(url))
                if not d:
                    continue
                hit += 1
                if blocked(d):
                    blk += 1
                    continue
                title = str(r.get("title") or "")
                desc = str(r.get("description") or r.get("snippet") or "")
                site_name = str(r.get("site_name") or "")
                freason = classify_overseas_domain(d, title=title, description=desc, site_name=site_name)
                if freason:
                    filt += 1
                    q_filtered[freason] = q_filtered.get(freason, 0) + 1
                    continue
                rd = canonical_root_domain(d)
                if not rd:
                    filt += 1
                    q_filtered["invalid_host"] = q_filtered.get("invalid_host", 0) + 1
                    continue
                if rd in known:
                    kn += 1
                    cid = root2id.get(rd)
                    if cid and not dry_run:
                        con.execute(
                            "INSERT OR IGNORE INTO candidate_nodes "
                            "(candidate_id, tree_node_id, query_id, hit_on) VALUES (?,?,?,?)",
                            (cid, t["tree_node_id"], t["id"], today_s))
                        summary["cross"] += 1
                    continue
                rec = found.setdefault(rd, {"urls": [], "title": "", "host": d})
                rec["urls"].append(url)
                if not rec["title"]:
                    rec["title"] = title[:70]
            for k, v in q_filtered.items():
                summary["filtered"][k] = int(summary["filtered"].get(k) or 0) + int(v)
                summary["filtered"]["total"] = int(summary["filtered"].get("total") or 0) + int(v)

            if not dry_run:
                for rd, v in found.items():
                    host = v.get("host") or rd
                    cur = con.execute(
                        """INSERT OR IGNORE INTO candidates
                           (source,handle,repo,name,domain,website,company,location,gh_email,
                            bio,stars,status,found_on,fetched,emails,servo_hits,
                            contact_url,tree_node_id,bucket,root_domain)
                           VALUES ('websearch',?,'',?,?,?,'','','',?,0,'new',?,0,'',0,?,?, 'unknown',?)""",
                        (host, ht.clean_brand_name(host, rd), host, "https://" + host,
                         "queue:%s" % t["tree_node_id"], today_s, v["urls"][0],
                         t["tree_node_id"], rd))
                    if cur.rowcount and cur.lastrowid:
                        root2id[rd] = cur.lastrowid
                        con.execute(
                            "INSERT OR IGNORE INTO candidate_nodes "
                            "(candidate_id, tree_node_id, query_id, hit_on) VALUES (?,?,?,?)",
                            (cur.lastrowid, t["tree_node_id"], t["id"], today_s))
                if t["id"]:
                    con.execute(
                        "UPDATE query_queue SET status='done', used_on=?, found_cnt=? WHERE id=?",
                        (today_s, len(found), t["id"]))
                con.commit()
                known |= set(found.keys())

            summary["processed"] += 1
            summary["new_domains"] += len(found)
            meta_s = ""
            if meta.get("served_by") or meta.get("rescued_from"):
                meta_s = " served_by=%s" % (meta.get("served_by") or "-")
                if meta.get("rescued_from"):
                    meta_s += " rescued_from=%s" % meta.get("rescued_from")
            log_fn("  %s命中%d 拦%d 滤%d 旧%d → 新域名%d%s   q#%s %s" % (
                tag, hit, blk, filt, kn, len(found), meta_s, t["id"], str(t["query"])[:42]))
            if delay:
                time.sleep(float(delay))
    finally:
        _write_usage()
        con.close()

    if summary["failed"]:
        summary["ok"] = False
        summary["error"] = "websearch_failed_queries"
    log_fn("websearch fallback 合计：processed=%s/%s failed=%s 新域名=%s 硬过滤=%s 跨树补标=%s" % (
        summary["processed"], summary["queries"], summary["failed"],
        summary["new_domains"], summary["filtered"].get("total", 0), summary["cross"]))
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="v4.0-Shadow A 线 WebSearch 兜底采集")
    ap.add_argument("--db", required=True, help="影子 SQLite 库路径")
    ap.add_argument("--exclude-db", default=None, help="只读参考库（主库）")
    ap.add_argument("--batch-id", type=int, default=None, help="只消费该 batch_id 的 pending 查询词")
    ap.add_argument("--query-ids", "--only-query-ids", dest="query_ids", default=None,
                    help="批内精确选词：只消费这些 query_queue id（逗号分隔；空集直接返回）")
    ap.add_argument("--strict-scope", action="store_true",
                    help="加速路径强校验：必须传 --batch-id 或 --query-ids")
    ap.add_argument("--usage-json", default=None,
                    help="外部请求记账 JSON（发出前原子写入；失败/超时照计）")
    ap.add_argument("--limit", type=int, default=15, help="每条查询取结果数")
    ap.add_argument("--delay", type=float, default=1.0, help="查询间隔秒（默认 1.0）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    # B06 路径守卫：CLI 层早拒绝
    try:
        validate_db_paths(a.db, a.exclude_db)
    except WebSearchError as exc:
        print("❌ websearch fallback 拒绝执行：%s（零联网零写库）" % exc)
        return 2
    if a.strict_scope and a.batch_id is None and a.query_ids is None:
        print("❌ --strict-scope 必须提供 --batch-id 或 --query-ids")
        return 2
    try:
        summary = run_websearch_batch(
            a.db, exclude_db=a.exclude_db, batch_id=a.batch_id,
            query_ids=a.query_ids, strict_scope=a.strict_scope,
            usage_json=a.usage_json, limit=a.limit, dry_run=a.dry_run, delay=a.delay)
    except Exception as exc:  # noqa: BLE001
        print("❌ websearch fallback 异常：%s: %s" % (type(exc).__name__, exc))
        return 2
    if summary.get("refused") or (summary.get("ok") is False and not summary.get("failed")):
        print("⚠ websearch fallback 拒绝/失败：%s" % (summary.get("error") or "unknown"))
        return 2
    if summary.get("ok") is False:
        print("⚠ websearch fallback 未全部完成：%s" % (summary.get("error") or summary.get("errors")))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
