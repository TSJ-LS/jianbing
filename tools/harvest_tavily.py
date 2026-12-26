"""
源扩引擎 v2：从 query_queue 消费查询（防重复、防断流）

每次默认取 6 条 pending：3 条终端垂类 + 3 条渠道（按 bucket_hint）。
跑完立刻标 done + used_on + found_cnt，**老词绝不重复跑**。
pending 剩不到 12 条时日志告警，提醒补词（`python tools/seed_queue.py` 重置，
或手工 INSERT 新词）。

用法：
    python tools/harvest_tavily.py                 # 消费 6 条（3 终端 + 3 渠道）
    python tools/harvest_tavily.py --dry-run       # 只跑不记账（自测用）
    python tools/harvest_tavily.py --term 5 --chan 1
    python tools/harvest_tavily.py --queue-status  # 只看队列状态
    python tools/harvest_tavily.py --source kit_shop   # 旧接口（不走队列）
"""
import argparse
import inspect
import json
import re
import sqlite3
import sys
import threading
import time
import urllib.request
from datetime import date
from pathlib import Path

from doms import clean_brand_name
import web_search_client as wsc

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
CFG = ROOT / "tools" / "sources.json"
MODE_FILE = ROOT / "tools" / "mode.json"
LOW_WATERMARK = 12

NET_USAGE = {"total": 0, "by_kind": {}}
_USAGE_LOCK = threading.Lock()


def reset_usage():
    with _USAGE_LOCK:
        NET_USAGE["total"] = 0
        NET_USAGE["by_kind"] = {}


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


def _usage_tick(usage, kind, provider="", on_request=None, meta=None):
    """外部请求发出前记账（B04）：全局 NET_USAGE + 可选 usage dict + on_request 回调。"""
    payload = {"kind": kind, "provider": provider, "n": 1}
    if meta:
        payload.update(meta)
    with _USAGE_LOCK:
        target = usage if isinstance(usage, dict) else NET_USAGE
        target["total"] = int(target.get("total", 0) or 0) + 1
        by = target.setdefault("by_kind", {})
        by[kind] = int(by.get(kind, 0) or 0) + 1
        if usage is not None and usage is not NET_USAGE:
            NET_USAGE["total"] = int(NET_USAGE.get("total", 0) or 0) + 1
            nb = NET_USAGE.setdefault("by_kind", {})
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
    return payload


def _dump_usage(path, usage=None):
    if not path:
        return True
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(usage if isinstance(usage, dict) else NET_USAGE,
                                ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except Exception as e:
        print(f"⚠ --usage-json 写入失败：{type(e).__name__}: {e}", file=sys.stderr)
        return False


def load_mode(path=None, active=None):
    """读 mode.json 的 active_mode；harvest 参数从 mode.json 取（命令行传参仍覆盖）。"""
    p = Path(path) if path else MODE_FILE
    d = json.loads(p.read_text(encoding="utf-8"))
    name = active or d.get("active_mode") or "fill"
    modes = d.get("modes") or {}
    if name not in modes:
        raise SystemExit(f"❌ mode.json 没有 active_mode={name!r}")
    return name, modes[name]


_HARVEST0 = load_mode()[1].get("harvest", {})
LOW_WATERMARK = int(_HARVEST0.get("low_watermark", LOW_WATERMARK))


def keys():
    """Tavily keys：config.yaml 的 tavily 主 key + .env 里 TAVILY_API_KEY / _2 / _3 …
    （2026-12-16 晚：新增两把 Researcher 1000 credits/月 的 key，撞额度自动换下一把）"""
    out = []
    cfg = Path.home() / "AppData/Local/hermes/config.yaml"
    if cfg.exists():
        m = re.search(r"tavily:\s*(tvly-\S+)",
                      cfg.read_text(encoding="utf-8", errors="ignore"))
        if m and m.group(1) not in out:
            out.append(m.group(1))
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("TAVILY_API_KEY"):
                k = line.split("=", 1)[1].strip()
                if k and k not in out:
                    out.append(k)
    return out


def tv(q, k, n=15, on_request=None, usage=None):
    _usage_tick(usage, "search", "tavily", on_request=on_request, meta={"n_results": n})
    body = json.dumps({"query": q, "max_results": n,
                       "search_depth": "advanced"}).encode()
    req = urllib.request.Request("https://api.tavily.com/search", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer " + k}, method="POST")
    with urllib.request.urlopen(req, timeout=45) as r:
        return json.loads(r.read()).get("results", [])


import sys as _sys
import os as _os
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
from doms import root_domain


def dom_of(u):
    d = re.sub(r"^https?://", "", u or "").split("/")[0].lower()
    d = d.split("?")[0].split("#")[0]
    return d[4:] if d.startswith("www.") else d


def make_blocker(global_ex, extra):
    pats = list(global_ex) + list(extra)

    def blocked(d):
        if not d or "." not in d:
            return True
        if re.search(r"\.(gov|edu|mil)$", d):
            return True
        if re.search(r"(myshopify|wixsite|squarespace|webflow\.io|godaddysites)", d):
            return True
        if re.search(r"(wiki|directory|market|research|report|insight|statista|"
                     r"limbmatch|dataintelo|verif)", d):
            return True
        if re.search(r"(cnet|bbc\.|cnn\.|forbes|makezine|baike\.|backerkit|backerrock|"
                     r"forum|mikekalil|iijiij|bluebird-electric|3dprint|all3dp|"
                     r"robohub|thingiverse|open-electronics|massrobotics|hackster)", d):
            return True
        parts = d.split(".")
        base = parts[-2] if len(parts) >= 2 else d
        return any(x in d or x == base for x in pats)
    return blocked


def _approved_sql(con):
    """query_queue 有 approval_status 列时，只消费已审批（或 NULL=默认 approved）的查询。"""
    cols = {r[1] for r in con.execute("PRAGMA table_info(query_queue)")}
    if "approval_status" in cols:
        return " AND COALESCE(approval_status,'approved')='approved'"
    return ""


def queue_status(con):
    _ap = _approved_sql(con)
    for r in con.execute("SELECT bucket_hint,status,COUNT(*) FROM query_queue WHERE 1=1"
                         + _ap + " GROUP BY bucket_hint,status ORDER BY 1,2"):
        print(f"  {r[0]:<10}{r[1]:<10}{r[2]}")
    n = con.execute("SELECT COUNT(*) FROM query_queue WHERE status='pending'" + _ap).fetchone()[0]
    days = n / 12
    tail = ("  ⚠ 低于水位 " + str(LOW_WATERMARK) + "，请补词" if n < LOW_WATERMARK else "")
    print(f"  pending 合计：{n} 条 → 约 {days:.1f} 天（每天 12 条）{tail}")


def _query_id_list(v):
    if v is None:
        return None
    out = []
    for x in (v if isinstance(v, (list, tuple, set)) else str(v).split(",")):
        s = str(x).strip()
        if s:
            try:
                out.append(int(s))
            except ValueError:
                pass
    return list(dict.fromkeys(out))


def take(con, n_term, n_chan, batch_id=None, query_ids=None):
    _ap = _approved_sql(con)
    if query_ids is not None:
        ids = _query_id_list(query_ids) or []
        if not ids:
            return []
        ph = ",".join("?" * len(ids))
        sql = "SELECT * FROM query_queue WHERE status='pending' AND id IN (%s)" % ph + _ap
        params = list(ids)
        if batch_id is not None:
            cols = {r[1] for r in con.execute("PRAGMA table_info(query_queue)")}
            if "batch_id" not in cols:
                return []
            sql += " AND batch_id=?"
            params.append(int(batch_id))
        return list(con.execute(sql + " ORDER BY id", tuple(params)))
    if batch_id is not None:
        cols = {r[1] for r in con.execute("PRAGMA table_info(query_queue)")}
        if "batch_id" not in cols:
            return []
        return list(con.execute(
            "SELECT * FROM query_queue WHERE status='pending' AND batch_id=?"
            + _ap + " ORDER BY id", (batch_id,)))
    term = list(con.execute(
        "SELECT * FROM query_queue WHERE status='pending' AND bucket_hint='terminal'"
        + _ap + " ORDER BY id LIMIT ?", (n_term,)))
    chan = list(con.execute(
        "SELECT * FROM query_queue WHERE status='pending' AND bucket_hint='channel'"
        + _ap + " ORDER BY id LIMIT ?", (n_chan,)))
    return term + chan


def _sqlite_ro_uri(path):
    """只读 SQLite URI（Windows 也按 file:C:/...?mode=ro 处理）。"""
    return "file:" + Path(path).resolve().as_posix() + "?mode=ro"


def load_exclude_known(path):
    """从独立影子/主库只读提取 candidates/leads 主域集合，用于跨库去重。
    只 SELECT + PRAGMA，绝不写入；返回 root_domain 集合。
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(str(p))
    xcon = sqlite3.connect(_sqlite_ro_uri(p), uri=True, timeout=30)
    known = set()
    try:
        for table in ("candidates", "leads"):
            cols = {r[1] for r in xcon.execute(f"PRAGMA table_info({table})")}
            if not cols:
                continue
            if "root_domain" in cols:
                q = f"SELECT COALESCE(root_domain,''), COALESCE(domain,'') FROM {table}"
            elif "domain" in cols:
                q = f"SELECT '', COALESCE(domain,'') FROM {table}"
            else:
                continue
            for rd, dom in xcon.execute(q):
                r = (str(rd or "").strip().lower()) or root_domain(dom)
                if r:
                    known.add(r)
    finally:
        xcon.close()
    return known


def main():
    global LOW_WATERMARK
    _mode_name, _mode = load_mode()
    _harvest = _mode.get("harvest", {})
    LOW_WATERMARK = int(_harvest.get("low_watermark", 12))
    ap = argparse.ArgumentParser()
    ap.add_argument("--term", type=int, default=int(_harvest.get("term", 3)), help="本次消费的终端查询数")
    ap.add_argument("--chan", type=int, default=int(_harvest.get("chan", 3)), help="本次消费的渠道查询数")
    ap.add_argument("--dry-run", action="store_true", help="不写库、不标记队列")
    ap.add_argument("--queue-status", action="store_true")
    ap.add_argument("--source", default="", help="旧接口：直接跑 sources.json 里的源")
    ap.add_argument("--db", default=None, help="指定 SQLite 库路径（默认主库 02-线索/leads.db）")
    ap.add_argument("--exclude-db", default=None,
                    help="只读参考库：其 candidates/leads 的 root_domain 并入 known 去重集")
    ap.add_argument("--batch-id", type=int, default=None,
                    help="只消费该 batch_id 的 pending 且已审批查询词（空批直接返回，不扫全库）")
    ap.add_argument("--query-ids", "--only-query-ids", dest="query_ids", default=None,
                    help="批内精确选词：只消费这些 query_queue id（逗号分隔；空集直接返回）")
    ap.add_argument("--strict-scope", action="store_true",
                    help="加速路径强校验：必须传 --batch-id 或 --query-ids，否则报错退出")
    ap.add_argument("--usage-json", default=None,
                    help="把本次外部请求计数写到指定 JSON 文件（发出前记账）")
    ap.add_argument("--no-fallback", action="store_true",
                    help="Tavily 失败时不降级 DeepSeek Search（保持原 rc=3 外部 relay 链路）")
    a = ap.parse_args()

    if a.db is not None and not str(a.db).strip():
        print("❌ --db 不能为空路径")
        return 2
    if a.exclude_db is not None and not str(a.exclude_db).strip():
        print("❌ --exclude-db 不能为空路径")
        return 2
    if a.usage_json is not None and not str(a.usage_json).strip():
        print("❌ --usage-json 不能为空路径")
        return 2
    db_path = Path(a.db) if a.db else DB
    try:
        db_res = db_path.resolve()
        if a.exclude_db is not None and Path(a.exclude_db).resolve() == db_res:
            print("❌ --db 与 --exclude-db 指向同一文件，拒绝执行（防止影子/主库混写）")
            return 2
        if a.usage_json is not None:
            u_res = Path(a.usage_json).resolve()
            if u_res == db_res or (a.exclude_db is not None
                                   and u_res == Path(a.exclude_db).resolve()):
                print("❌ --usage-json 不能与 --db/--exclude-db 指向同一文件，拒绝执行（防止覆盖 SQLite）")
                return 2
    except OSError as e:
        print(f"❌ 路径解析失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if a.strict_scope and a.batch_id is None and a.query_ids is None:
        print("❌ --strict-scope 必须提供 --batch-id 或 --query-ids")
        return 2

    cfg = json.loads(CFG.read_text(encoding="utf-8"))
    con = sqlite3.connect(db_path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS query_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tree_node_id TEXT NOT NULL, bucket_hint TEXT NOT NULL,
        query TEXT NOT NULL UNIQUE, status TEXT DEFAULT 'pending',
        used_on TEXT, found_cnt INTEGER DEFAULT 0,
        created_on TEXT DEFAULT (date('now')))""")

    if a.queue_status:
        print("query_queue 状态：")
        queue_status(con)
        con.close()
        return 0

    ks = keys()
    if not ks and a.no_fallback:
        print("❌ 缺 Tavily key")
        con.close()
        return 2
    ki = 0
    reset_usage()
    usage = NET_USAGE

    # 取查询：query-ids 精确选词 / batch-id / 旧 --source / 队列默认模式
    if a.query_ids is not None:
        tasks = [{"id": r["id"], "query": r["query"],
                  "tree_node_id": r["tree_node_id"],
                  "bucket_hint": r["bucket_hint"], "exclude_extra": []}
                 for r in take(con, a.term, a.chan, batch_id=a.batch_id,
                               query_ids=a.query_ids)]
    elif a.batch_id is not None:
        tasks = [{"id": r["id"], "query": r["query"],
                  "tree_node_id": r["tree_node_id"],
                  "bucket_hint": r["bucket_hint"], "exclude_extra": []}
                 for r in take(con, a.term, a.chan, batch_id=a.batch_id)]
    elif a.source:
        src = next((s for s in cfg["sources"] if s["id"] == a.source), None)
        if not src:
            print(f"❌ 未知 source：{a.source}")
            con.close()
            return 1
        tasks = [{"id": None, "query": q,
                  "tree_node_id": f"{src['tree']}/{src['node']}",
                  "bucket_hint": "channel" if src["tree"] == "geo" else "terminal",
                  "exclude_extra": src.get("exclude_extra", [])}
                 for q in src["queries"]]
    else:
        tasks = [{"id": r["id"], "query": r["query"],
                  "tree_node_id": r["tree_node_id"],
                  "bucket_hint": r["bucket_hint"], "exclude_extra": []}
                 for r in take(con, a.term, a.chan)]

    if not tasks:
        if a.batch_id is not None or a.query_ids is not None:
            print("范围为空（本批无 pending/已审批查询词），直接返回，不扫全库")
            _dump_usage(a.usage_json, usage)
            con.close()
            return 0
        print("⛔ 队列里没有 pending 查询，请补词（python tools/seed_queue.py 重置）")
        _dump_usage(a.usage_json, usage)
        con.close()
        return 1

    # 2026-12-14：改为**主域归一**查重（原来按原始字符串比，www./shop./en. 变体漏网）
    known = set()
    root2id = {}
    for cid, rd, dom in con.execute(
            "SELECT id, COALESCE(root_domain,''), COALESCE(domain,'') FROM candidates"):
        r = rd or root_domain(dom)
        if r:
            known.add(r)
            root2id.setdefault(r, cid)
    try:
        for (d,) in con.execute("SELECT LOWER(COALESCE(domain,'')) FROM leads"):
            if d:
                known.add(root_domain(d))
    except sqlite3.OperationalError:
        pass                       # 影子库只需 candidates/leads 之一也可跑

    if a.exclude_db:
        try:
            known |= load_exclude_known(a.exclude_db)
        except Exception as e:
            print(f"❌ --exclude-db 读取失败：{type(e).__name__}: {e}")
            con.close()
            return 1

    print(f"本次消费 {len(tasks)} 条查询（终端 {sum(t['bucket_hint']=='terminal' for t in tasks)}"
          f" + 渠道 {sum(t['bucket_hint']=='channel' for t in tasks)}）\n")

    total_new = 0
    cross = 0            # 跨树双命中（补打标签）计数
    consecutive_fail = 0
    aborted = False
    using_fallback = False
    if not ks:
        using_fallback = True
        print("  ⚠ 未配置 Tavily key，直接使用 DeepSeek Search 兜底")
    for t in tasks:
        blocked = make_blocker(cfg["global_exclude"], t.get("exclude_extra") or [])
        tag = f"[{t['bucket_hint'][:4]}]{t['tree_node_id']}"
        res = None
        last_code = None
        source_val = "tavily"
        if using_fallback:
            try:
                _usage_tick(usage, "search", "search_with_fallback",
                            meta={"query": t["query"][:80]})
                res, _backend = wsc.search_with_fallback(
                    t["query"], tavily_keys=[], limit=15, allow_fallback=True)
                source_val = "websearch"
            except Exception as e:
                print("⚠ Tavily 连续失败/432，停止本次采集；请切 Agent web_search 兜底补采")
                print(f"  （DeepSeek Search 兜底失败：{type(e).__name__}: {e}）")
                aborted = True
                break
        else:
            for _try in range(len(ks)):
                k = ks[(ki + _try) % len(ks)]
                for attempt in range(4):
                    try:
                        res = tv(t["query"], k)
                        break
                    except Exception as e:
                        code = getattr(e, "code", None)
                        last_code = code
                        if code in (401, 403, 429, 432, 433):
                            print(f"  ⚠ key 受限（HTTP {code}），换下一把重试")
                            break
                        if attempt < 3:
                            time.sleep((5, 15, 30)[attempt])
                            continue
                        print(f"  ✗ {tag} {t['query'][:44]} → {type(e).__name__}")
                if res is not None:
                    ki = (ki + _try) % len(ks)
                    break
            if res is None:
                consecutive_fail += 1
                hard_fail = (last_code == 432 or consecutive_fail >= 2)
                auth_fail = last_code in (401, 403, 429, 433)
                if hard_fail or (not a.no_fallback and auth_fail):
                    if a.no_fallback:
                        print("⚠ Tavily 连续失败/432，停止本次采集；请切 Agent web_search 兜底补采")
                        aborted = True
                        break
                    try:
                        _usage_tick(usage, "search", "search_with_fallback",
                                    meta={"query": t["query"][:80], "fallback": True})
                        res, _backend = wsc.search_with_fallback(
                            t["query"], tavily_keys=[], limit=15, allow_fallback=True)
                        using_fallback = True
                        source_val = "websearch"
                        print(f"  ↪ Tavily 不可用，已切 DeepSeek Search 兜底（{t['query'][:34]}）")
                    except Exception as e:
                        print("⚠ Tavily 连续失败/432，停止本次采集；请切 Agent web_search 兜底补采")
                        print(f"  （DeepSeek Search 兜底失败：{type(e).__name__}: {e}）")
                        aborted = True
                        break
                else:
                    continue
        consecutive_fail = 0
        found = {}
        hit = blk = kn = 0
        for r in res:
            d = dom_of(r.get("url"))
            hit += 1
            if blocked(d):
                blk += 1
                continue
            rd = root_domain(d)
            if rd in known:
                # 不再直接丢弃：同一家公司被另一棵树搜到，是「双命中」强信号，
                # 记进 candidate_nodes，避免后跑的树枝在剪枝统计里被冤枉成 0 贡献。
                kn += 1
                cid = root2id.get(rd)
                if cid and not a.dry_run:
                    con.execute("""INSERT OR IGNORE INTO candidate_nodes
                        (candidate_id, tree_node_id, query_id, hit_on)
                        VALUES (?,?,?,?)""",
                                (cid, t["tree_node_id"], t["id"], date.today().isoformat()))
                    cross += 1
                continue
            rec = found.setdefault(d, {"urls": [], "title": ""})
            rec["urls"].append(r.get("url"))
            if not rec["title"]:
                rec["title"] = (r.get("title") or "")[:70]
        print(f"  {tag:<28}命中{hit:<3}拦{blk:<3}旧{kn:<3}→ 新域名 {len(found)}"
              f"（跨树补标 {cross}）"
              f"   {t['query'][:34]}")
        for d, v in list(found.items())[:5]:
            print(f"      {d:<34}{v['title'][:44]}")

        total_new += len(found)

        if not a.dry_run:
            for d, v in found.items():
                cur = con.execute("""INSERT OR IGNORE INTO candidates
                    (source,handle,repo,name,domain,website,company,location,gh_email,
                     bio,stars,status,found_on,fetched,emails,servo_hits,
                     contact_url,tree_node_id,bucket,root_domain)
                    VALUES (?,?,'',?,?,?,'','','',?,0,'new',?,0,'',0,?,?, 'unknown',?)""",
                            (source_val, d, clean_brand_name(d, root_domain(d)), d, "https://" + d,
                             f"queue:{t['tree_node_id']}", date.today().isoformat(),
                             v["urls"][0], t["tree_node_id"], root_domain(d)))
                if cur.rowcount and cur.lastrowid:
                    root2id[root_domain(d)] = cur.lastrowid
                    con.execute("""INSERT OR IGNORE INTO candidate_nodes
                        (candidate_id, tree_node_id, query_id, hit_on)
                        VALUES (?,?,?,?)""",
                                (cur.lastrowid, t["tree_node_id"], t["id"],
                                 date.today().isoformat()))
            if t["id"]:
                con.execute("UPDATE query_queue SET status='done', used_on=?, found_cnt=? "
                            "WHERE id=?", (date.today().isoformat(), len(found), t["id"]))
            con.commit()
            known |= {root_domain(d) for d in found}
        time.sleep(1.2)

    print(f"\n合计新域名 {total_new}" + ("（dry-run，未写库）" if a.dry_run else "，已入库"))

    if not a.dry_run:
        left = con.execute("SELECT COUNT(*) FROM query_queue WHERE status='pending'"
                           + _approved_sql(con)).fetchone()[0]
        print(f"队列剩余 pending：{left}")
        days = left / 12
        if left < LOW_WATERMARK:
            print(f"⚠ 队列水位告警：pending 仅剩 {left} 条（约 {days:.1f} 天）"
                  f" < 水位线 {LOW_WATERMARK}，请补词！")
            print("   补词方式：python tools/seed_queue.py（重置 60 条）或手工 INSERT 新查询")
        else:
            print(f"   续航估算：约 {days:.1f} 天（按每天 12 条）")
    _dump_usage(a.usage_json, usage)
    con.close()
    return 3 if aborted else 0


if __name__ == "__main__":
    sys.exit(main())
