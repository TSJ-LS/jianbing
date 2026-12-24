"""
Hunter.io 决策人邮箱补全

解决的是**当前最大漏点**：官网只留 info@/表单、Reoon 验不出 valid 的公司，
Hunter 的 Domain Search 能直接给出「具名 + 职位 + 个人邮箱」。

额度（Free 计划，2026-12 实测）：
    Domain-Search  1 search / 10 封返回邮箱（向上取整）
    Email-Finder   1 search / 找到 1 封
    Email-Verifier 0.5 / 次  ← 不用它，验活交给 Reoon（每天免费 40 条）

用法：
    python tools/hunter.py account            # 查额度
    python tools/hunter.py domain enactic.ai  # 看单个域（消耗额度）
    python tools/hunter.py fill --limit 6     # 给待补公司找决策人（草稿）
    python tools/hunter.py fill --limit 6 --commit
"""
import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
ENV = ROOT / ".env"

# 决策人职位（英文官网常见写法）


def load_keys():
    """HUNTER_API_KEY / HUNTER_API_KEY2 / ... 全部收集，用于额度轮换"""
    keys = []
    if not ENV.exists():
        sys.exit("❌ 缺 .env（里面要有 HUNTER_API_KEY）")
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if line.startswith("HUNTER_API_KEY"):
            parts = line.split("=", 1)
            if len(parts) < 2:
                continue
            v = parts[1].strip()
            if v and v not in keys:
                keys.append(v)
    if not keys:
        sys.exit("❌ .env 缺 HUNTER_API_KEY")
    return keys


KEYS = load_keys()
# 每把 key 的剩余额度，由 refresh_quota() 填
LEFT = {}


# 不消耗 search 池的端点：额度耗尽时也必须能调（否则免费预检一起挂）
FREE_ENDPOINTS = ("email-count", "companies/find", "account")
VERIFY_ENDPOINTS = ("email-verifier",)


def api(path, key=None, **params):
    """不指定 key 时按端点实际消耗的池子挑 key"""
    if key is None:
        if path in FREE_ENDPOINTS:
            key = KEYS[0]                       # 免费，随便用一把
        elif path in VERIFY_ENDPOINTS:
            key = pick_key(pool="verify")       # 走 verify 池，不受 search 耗尽影响
        else:
            key = pick_key(pool="search")
    # 重试：实测 SSL EOF / 连接重置会偶发（2026-12-11 连 Reoon 一起抖），
    # 不重试的话 8:30 定时任务会因为一次握手失败整步崩掉
    pool_field = "verify_left" if path in VERIFY_ENDPOINTS else "search_left"
    for attempt in range(3):
        params["api_key"] = key
        url = f"https://api.hunter.io/v2/{path}?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "jianbing/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "ignore")
            if e.code == 429 and "restricted_account" in body:
                print("⛔ Hunter 账号受限（restricted_account），已中止本轮；"
                      "请登录 Hunter 解除限制后再跑", file=sys.stderr)
                raise SystemExit(2)
            if e.code == 429:
                if path in FREE_ENDPOINTS:
                    # 免费端点 429 = 限流（≠额度尽）：直接返回错误，别清零/别 sys.exit 杀整轮；
                    # 不在这里睡眠重试（count_domains 会对 40 个域逐个调用，重试会拖成长时间挂起）
                    return {"errors": [{"code": 429, "details": body}]}
                # 429 可能是限流也可能是该 key 额度尽：本地把该 key 的对应池标 0，
                # 换下一把 key 继续；全部 key 都不行才退出（不再单 key 一撞就杀整轮）
                if key in KEYS:
                    ki = KEYS.index(key) + 1
                    if ki in LEFT:
                        LEFT[ki][pool_field] = 0
                others = [k for k in KEYS
                          if k != key and LEFT.get(KEYS.index(k) + 1, {}).get(pool_field, 0) > 0]
                if others:
                    key = others[0]
                    continue
                sys.exit("⛔ Hunter 额度用尽（quota_exceeded），等下个计费周期")
            if e.code >= 500 and attempt < 2:
                time.sleep(3 * (attempt + 1)); continue
            return {"errors": [{"code": e.code, "details": body}]}
        except Exception as e:
            if attempt < 2:
                time.sleep(3 * (attempt + 1)); continue
            return {"errors": [{"code": 0, "details": f"{type(e).__name__}: {e}"[:160]}]}
    return {"errors": [{"code": 0, "details": "retries exhausted"}]}


def ensure_log(con):
    con.execute("""CREATE TABLE IF NOT EXISTS hunter_usage (
        id     INTEGER PRIMARY KEY AUTOINCREMENT,
        day    TEXT DEFAULT (date('now')),
        domain TEXT,
        calls  INTEGER,
        found  INTEGER,
        note   TEXT
    )""")
    con.commit()


def account_of(key):
    d = api("account", key=key)
    if "errors" in d:
        return None
    rq = d["data"].get("requests", {})
    s_, v_ = rq.get("searches", {}), rq.get("verifications", {})
    return {
        "search_used": s_.get("used") or 0,
        "search_total": s_.get("available") or 0,
        "search_left": (s_.get("available") or 0) - (s_.get("used") or 0),
        "verify_used": v_.get("used") or 0,
        "verify_total": v_.get("available") or 0,
        "verify_left": (v_.get("available") or 0) - (v_.get("used") or 0),
    }


def refresh_quota():
    global LEFT
    LEFT = {}
    for i, k in enumerate(KEYS, 1):
        a = account_of(k)
        if a:
            LEFT[i] = a
    return LEFT


def pick_key(pool="search"):
    """挑该池剩余最多的那把；选完立刻扣减，保证轮换真的发生"""
    if not LEFT:
        refresh_quota()
    if not LEFT:
        sys.exit("⛔ Hunter 全部 key 均不可用")
    field_name = "search_left" if pool == "search" else "verify_left"
    idx = max(LEFT, key=lambda i: LEFT[i].get(field_name, 0))
    if LEFT[idx].get(field_name, 0) < 1:
        # 本地镜像按调用次数扣（空结果其实不扣）→ 可能提前扣空；
        # 判死前回源重查一次，别在还有真额度时退出
        refresh_quota()
        if not LEFT:
            sys.exit("⛔ Hunter 全部 key 均不可用")
        idx = max(LEFT, key=lambda i: LEFT[i].get(field_name, 0))
        if LEFT[idx].get(field_name, 0) < 1:
            sys.exit(f"⛔ Hunter 所有 key 的 {pool} 额度已用完")
    LEFT[idx][field_name] -= 1          # 本地扣减，避免反复选中同一把
    return KEYS[idx - 1]


def account():
    """汇总所有 key 的额度"""
    refresh_quota()
    if not LEFT:
        return {"errors": [{"details": "所有 key 均不可用"}]}
    tot = {
        "search_used": sum(x["search_used"] for x in LEFT.values()),
        "search_total": sum(x["search_total"] for x in LEFT.values()),
        "verify_used": sum(x["verify_used"] for x in LEFT.values()),
        "verify_total": sum(x["verify_total"] for x in LEFT.values()),
    }
    tot["search_left"] = tot["search_total"] - tot["search_used"]
    tot["keys"] = len(LEFT)
    tot["per_key"] = {f"key{i}": v for i, v in LEFT.items()}
    return tot


def _norm(d):
    """把 Hunter 返回的一条 email 记录标准化"""
    pos = (d.get("position") or "").strip()
    return {
        "email": (d.get("value") or "").strip(),
        "type": d.get("type") or "",
        "position": pos,
        "department": d.get("department") or "",
        "seniority": d.get("seniority") or "",
        "first": (d.get("first_name") or "").strip(),
        "last": (d.get("last_name") or "").strip(),
        "confidence": d.get("confidence") or 0,
        "sources": len(d.get("sources") or []),
        "tier": "",
    }


def _fetch(dom, **extra):
    d = api("domain-search", domain=dom, type="personal", limit=10, **extra)
    if "errors" in d:
        return []
    return [_norm(x) for x in (d.get("data", {}).get("emails") or [])]


def domain_search(dom, max_searches=None):
    """先把决策人名单**全量拉下来**，再本地按职位挑（2026-12-14 用户思路）。

    为什么不能只查一个部门：实测 everaxis 查 decision_maker=true 返回 10 条全是
    HR/IT/Lab/Quality Manager（CEO 与采购被 limit 截掉）；查 department=procurement
    才拿到真正的 Buyer。反过来 covvi 查 decision_maker 就一次到位。
    所以：先拉决策人 → 本地判断是否「够用」→ 不够才追加一次采购部门查询。
    """
    rows = _fetch(dom, decision_maker="true")
    for x in rows:
        x["tier"] = "决策人"

    # 计数：有返回邮箱的查询才真正扣 search（空结果 0 消耗）。
    # 2026-12-14 修：原来只在最后记 1 次，本函数实际会发 3 次（决策人 + 采购 + 工程），
    # fill 的 MAX_SEARCHES 熔断就会按 1/家 算 —— 6 家预算能打出 18 次查询。
    used = 1 if rows else 0

    # 成本不是约束（用户 2026-12-14：好用就充钱）→ 每次都合并采购/工程线，
    # 保证「先拿到全部决策人再挑」而不是被 limit=10 截断漏掉关键人
    for dept, tag in (("procurement", "采购线"), ("engineering,research", "工程线")):
        if max_searches is not None and used >= max_searches:
            break                      # 2026-12-17：单家公司内部也受查询次数熔断约束
        extra = _fetch(dom, department=dept)
        if extra:
            used += 1                      # 该次查询返回了邮箱，真实扣 1 次 search
        for x in extra:
            x["tier"] = tag
        seen = {x["email"].lower() for x in rows if x["email"]}
        rows += [x for x in extra if x["email"].lower() not in seen]

    good = [x for x in rows
            if x["email"] and not WRONG_WORDS.search(x.get("position") or "")]
    if good:
        return good, [], used

    # 兜底：可能只有通用邮箱
    if max_searches is not None and used >= max_searches:
        return [], [], used
    d = api("domain-search", domain=dom, limit=10)
    if "errors" in d:
        return [], [], used
    allx = [_norm(x) for x in (d["data"].get("emails") or [])]
    people = [x for x in allx
              if (x["type"] == "personal" or x.get("position"))
              and (not (x.get("position") or "") or not WRONG_WORDS.search(x["position"]))]
    generic = [x for x in allx if x["type"] != "personal"]
    for x in people:
        x["tier"] = "兜底"
    if allx:
        used += 1
    return people, generic, used


def verify_email(addr, key=None):
    """用 Hunter 自己的验证器（消耗 verify 池，与 search 池分开）。
    返回 (status, score)。status: valid / accept_all / invalid / unknown / webmail...
    """
    d = api("email-verifier", key=key, email=addr)
    if "errors" in d:
        return "unknown", None
    x = d.get("data") or {}
    return (x.get("status") or "unknown"), x.get("score")


def email_count(dom):
    """免费预检：不消耗任何积分。返回 (total, personal, generic)"""
    d = api("email-count", domain=dom)
    if "errors" in d:
        return None
    x = d.get("data") or {}
    return {
        "total": x.get("total") or 0,
        "personal": x.get("personal_emails") or 0,
        "generic": x.get("generic_emails") or 0,
    }


def count_domains(limit):
    """第一遍：全免费。把所有待补域过一遍，只标出「有个人邮箱」的"""
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure_log(con)
    rows = con.execute("""
        SELECT id, domain, name FROM candidates
        WHERE COALESCE(domain,'')<>'' AND COALESCE(hunter_counted_on,'')=''
          AND COALESCE(bucket,'') IN ('terminal','channel_parked')
          AND status <> 'rejected'                   -- delivered 也计数：pick_candidates 已放行它，预检要跟上
        ORDER BY CASE bucket WHEN 'terminal' THEN 0 ELSE 1 END,
                 COALESCE(servo_hits,0) DESC
        LIMIT ?""", (limit,)).fetchall()

    hot = 0
    for r in rows:
        c = email_count(r["domain"])
        time.sleep(0.9)
        if c is None:
            print(f"  ? {r['domain']:<30}查询失败")
            continue
        con.execute("""UPDATE candidates SET hunter_total=?, hunter_personal=?,
            hunter_generic=?, hunter_counted_on=date('now') WHERE id=?""",
                    (c["total"], c["personal"], c["generic"], r["id"]))
        con.commit()
        flag = "★" if c["personal"] else " "
        print(f" {flag}{r['domain']:<30}total={c['total']:<4}personal={c['personal']:<4}generic={c['generic']}")
        if c["personal"]:
            hot += 1
    con.close()
    print()
    print("预检 %d 个域，其中 %d 个有个人邮箱（本次 0 积分消耗）" % (len(rows), hot))


def pick_candidates(con, limit, include_channel=False):
    """待补：终端优先，且没有可用的个人邮箱。

    2026-12-14 军师定：Hunter 积分 100% 留给高毛利终端，渠道只吃免费的 Reoon。
    分销商发 info@ / contact@ 本身转化不差，不值得花 search 积分去挖具名决策人。
    真要给渠道花积分，显式加 --include-channel。

    2026-12-16 解冻放宽（Dixie 公关邮箱穿透暴露的漏洞）：
    终端即使已有 verified_email 也放行，只要任一成立：
      · verify_status = role_account（info@ / automation@ / contact@）
      · 无真实职位（hunter_position 与 f_contact_title 都空）
      · 跨域名企业邮箱（邮箱主域 ≠ 官网 root_domain，且不是免费邮箱）
    并放开 delivered 状态（已交付的老客户也可能只留了 info@，需要补决策人）。
    只拦 rejected；仍要求 f_what 非空 + hunter_personal>0 + hunter_email 为空。
    """
    chan_clause = "" if include_channel else "AND COALESCE(bucket,'')='terminal'"
    return con.execute(f"""
        SELECT id, domain, name, COALESCE(verified_email,'') ve,
               COALESCE(verify_status,'') vs, COALESCE(bucket,'') b
        FROM candidates
        WHERE COALESCE(domain,'')<>''
          AND COALESCE(bucket,'') IN ('terminal','channel_parked')
          {chan_clause}
          AND status <> 'rejected'
          AND COALESCE(f_what,'')<>''          -- 先背调，再花 Hunter 积分
          AND COALESCE(hunter_personal,0) > 0        -- 只吃免费预检已确认有个人邮箱的
          AND COALESCE(hunter_email,'') = ''
          AND (
                COALESCE(verified_email,'')=''
             OR COALESCE(verify_status,'') IN ('catch_all','unknown','invalid')
             OR COALESCE(verify_status,'')='role_account'
             OR (COALESCE(hunter_position,'')='' AND COALESCE(f_contact_title,'')='')
             OR (
                  COALESCE(verified_email,'')<>''
                  AND COALESCE(root_domain,'')<>''
                  AND LOWER(SUBSTR(verified_email, INSTR(verified_email,'@')+1))
                      <> LOWER(root_domain)
                  AND LOWER(SUBSTR(verified_email, INSTR(verified_email,'@')+1))
                      NOT IN ('gmail.com','googlemail.com','yahoo.com','hotmail.com',
                              'outlook.com','live.com','icloud.com','qq.com',
                              '163.com','126.com')
                )
          )
        ORDER BY COALESCE(hunter_personal,0) DESC, COALESCE(servo_hits,0) DESC
        LIMIT ?""", (limit,)).fetchall()


def preview_pick(limit, include_channel=False):
    """只打印待补候选，不调 Hunter API、不扣积分（--dry-run）"""
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    rows = pick_candidates(con, limit, include_channel)
    print("待补候选 %d 家（dry-run，未调 API、未扣积分）" % len(rows))
    for r in rows:
        print("  #%-5s %-24s %-34s %-13s %s" % (r["id"], str(r["name"] or "")[:22],
                                                str(r["ve"])[:32], str(r["vs"])[:12], r["b"]))
    con.close()



# ── 角色分组（2026-12-14）：一家公司尽量给两个联系人 ────────────
BUYER = re.compile(r"(supply\s*chain|procure|purchas|buyer|sourcing|inventory|"
                   r"logistics|operations\s+manager|供应链|采购)", re.I)
EXEC = re.compile(r"(ceo|cto|coo|cfo|founder|co-?founder|owner|president|managing\s+director|"
                  r"chief|director)", re.I)
TECHR = re.compile(r"(engineer|mechanical|electrical|hardware|r&d|research|design)", re.I)

# 明显不对口的职能（2026-12-14 补）：domain_search 用它把 HR/市场/法务这类
# 从「决策人」里剔掉，pick_two 的族归并不用它。
# ⚠️ 曾经漏定义过：209/219 行直接引用，任何一次返回邮箱都会 NameError，
#    而 fill / repick / domain 三条命令全走这个函数 —— py_compile 查不出来。
WRONG_WORDS = re.compile(
    r"(?<![A-Za-z])hr(?![A-Za-z])"
    r"|(?<![A-Za-z])it[ ]+(?:manager|director|support|admin)"
    r"|human[ ]*resource|recruit|talent|marketing|communications?"
    r"|public[ ]+relations|media[ ]+relations|social[ ]+media"
    r"|press[ ]+contact|media[ ]+contact|(?<![A-Za-z])press(?![A-Za-z])"
    r"|sales|business[ ]+development|finance|financial|accounting|payroll"
    r"|legal|counsel|compliance|customer[ ]+service|customer[ ]+support"
    r"|helpdesk|administrat|office[ ]+manager"
    r"|人力资源|招聘|市场|公关|销售|财务|会计|法务|行政|客服", re.I)


# 高管内部级别（2026-12-14）：同是 executive，CEO 必须排在 CRO 前面
EXEC_RANK = [
    (0, re.compile(r"(ceo|chief\s+executive|founder|co-?founder|owner|president|"
                   r"managing\s+director)", re.I)),
    (1, re.compile(r"(cto|coo|cfo|cio|chief\s+(?:technology|operating|financial|technical))", re.I)),
    (2, re.compile(r"(director|vp|vice\s+president|head\s+of)", re.I)),
    (3, re.compile(r"chief", re.I)),
]


def exec_rank(pos):
    pos = pos or ""
    for r, pat in EXEC_RANK:
        if pat.search(pos):
            return r
    return 9


# 采购组内部级别：真正管供应的排前，运营/仓储在后
BUYER_RANK = [
    (0, re.compile(r"(supply\s*chain|procure|purchas|sourcing|buyer)", re.I)),
    (1, re.compile(r"(inventory|logistics|warehouse|materials)", re.I)),
    (2, re.compile(r"operations", re.I)),
]


def buyer_rank(pos):
    pos = pos or ""
    for r, pat in BUYER_RANK:
        if pat.search(pos):
            return r
    return 9


def _family(pos):
    """把职位归到 采购 / 高管 / 技术 / 其他"""
    pos = pos or ""
    if BUYER.search(pos):
        return "buyer"
    if EXEC.search(pos):
        return "exec"
    if TECHR.search(pos):
        return "tech"
    return "other"


def pick_two(people):
    """主联系人 = 最对口（采购/供应链），次联系人 = 职位最高（CEO 等）。
    用户 2026-12-14 要求：决策人有多个时至少给两个，别只放一个 CEO。
    """
    pool = [x for x in people if x.get("email")]
    if not pool:
        return None, None
    buckets = {"buyer": [], "exec": [], "tech": [], "other": []}
    for x in pool:
        buckets[_family(x.get("position"))].append(x)

    def rank(lst):
        return sorted(lst, key=lambda x: (
            0 if x.get("seniority") == "executive" else 1 if x.get("seniority") == "senior" else 2,
            min(exec_rank(x.get("position")), buyer_rank(x.get("position"))),  # CEO < 其他高管；供应/采购 < 运营
            -x.get("confidence", 0)))

    for k in buckets:
        buckets[k] = rank(buckets[k])

    primary = (buckets["buyer"] or buckets["exec"] or buckets["tech"] or buckets["other"])[0]
    # 次选只在「采购 / 高管 / 技术」里找；不拿 HR、市场、行政凑数。
    # 用户 2026-12-14：决策人只有一个、或第二个并不合适时，宁可不给，别硬凑两个。
    secondary = None
    for fam in ("exec", "tech", "buyer"):
        for cand in buckets[fam]:
            if cand["email"].lower() != primary["email"].lower():
                secondary = cand
                break
        if secondary:
            break
    return primary, secondary


def repick(domains, commit):
    """对已选过联系人的公司重新挑（用于选错部门：HR/市场/销售 → 采购/工程）"""
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure_log(con)
    for dom in domains:
        people, _, tier = domain_search(dom)
        time.sleep(1.2)
        best, second = pick_two(people)
        if not best:
            print(f"  ✗ {dom:<30}未找到采购/工程线联系人")
            continue
        pos = best["position"] or "（未标职位）"
        print(f"  ✅ {dom:<28}[{best.get('tier','')}] {best['email']:<34}{pos[:24]}")
        if second:
            print(f"  └ 次选：{second['email']:<34}{(second['position'] or '（未标职位）')[:24]}")
        if not commit:
            continue
        if second:
            st2, sc2 = verify_email(second["email"])
            con.execute("""UPDATE candidates SET hunter_email2=?, hunter_name2=?,
                hunter_position2=?, hunter_verify2=? WHERE domain=?""",
                        (second["email"],
                         ((second.get("first") or "") + " " + (second.get("last") or "")).strip() or None,
                         second["position"], st2, dom))
            con.commit()
            print(f"      └ 次选验证 {st2} score={sc2}")
        st, sc = verify_email(best["email"])
        print(f"      └ 验证 {st} score={sc}")
        full = ((best.get("first") or "") + " " + (best.get("last") or "")).strip()
        if st == "valid":
            # 只有验真了才允许覆盖原有联系人，避免把 valid 的联系人降级成 catch_all
            con.execute("""UPDATE candidates SET verified_email=?, verify_status='valid',
                email_status='valid', email_type='person', hunter_email=?, hunter_position=?,
                hunter_name=?, hunter_verify=?, verified_on=date('now'),
                f_contact=?, f_contact_title=?
                WHERE domain=?""",
                        (best["email"], best["email"], best["position"],
                         full or None, st, full or None, best["position"], dom))
        else:
            con.execute("""UPDATE candidates SET hunter_email=?, hunter_position=?,
                hunter_name=?, hunter_verify=?, verified_on=date('now') WHERE domain=?""",
                        (best["email"], best["position"], full or None, st, dom))
        con.execute("INSERT INTO hunter_usage (domain,calls,found,note) VALUES (?,?,?,?)",
                    (dom, tier or 1, 1 if st in ("valid","accept_all") else 0, "repick"))
        con.commit()
    con.close()
    if not commit:
        print("（草稿模式，未写库；加 --commit 落库）")


def fill(limit, commit, include_channel=False):
    acc = account()
    if "errors" in acc:
        # 降级：Hunter 不可达不该拖死整条日更（其余步骤照跑）
        print(f"⚠ Hunter 不可用，跳过决策人补全：{acc['errors'][0].get('details','')[:80]}")
        return
    left = acc.get("search_left") or 0
    print(f"Hunter 额度：剩 {left} 次 search（{acc.get('search_used')}/{acc.get('search_total')}）")
    if left < 1:
        sys.exit("⛔ 本月额度用完")

    # 预留 2 次做尾巴，防止月中烧光卡死（用户 2026-12-11 定：不用预留太多）
    RESERVE = 2
    usable = max(0, left - RESERVE)
    if usable < 1:
        sys.exit(f"⛔ 仅剩 {left} 次 search（预留 {RESERVE}），本月不再花，等下个计费周期")
    # ⚠️ 每家公司最多发 3 次查询（决策人 + 采购 + 工程），
    # 所以额度要按「查询次数」熔断，不能按公司数。默认 2 家份 = 6 次。
    MAX_SEARCHES = min(6, usable)        # 查询次数上限不得超可用额度，否则会吃进预留
    budget = min(limit, usable)          # 候选抓取上限（家）
    print(f"月度预留 {RESERVE} 次，本次可用 {usable}，本次查询上限 {MAX_SEARCHES}（候选最多 {budget} 家）")
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure_log(con)
    rows = pick_candidates(con, budget, include_channel)
    print(f"待补 {len(rows)} 家，本次最多花 {budget} 次 search\n")

    hit = 0
    spent = 0                      # 实际花掉的 search 次数（按查询计，不按公司计）
    for r in rows:
        if spent >= MAX_SEARCHES:
            print(f"  ⏸ 已达单次上限 {MAX_SEARCHES} 次 search，剩下的留到明天")
            break
        dom = r["domain"]
        people, generic, org = domain_search(dom, max_searches=MAX_SEARCHES - spent)
        spent += org or 0
        time.sleep(1.2)
        if not people and not generic:
            print(f"  ✗ {dom:<30}无结果")
            con.execute("INSERT INTO hunter_usage (domain,calls,found) VALUES (?,?,0)",
                        (dom, org or 1))
            con.commit()
            continue

        # 主=最对口（采购/供应链），次=职位最高（用户要求至少两个联系人）
        best, second = pick_two(people)
        ef_calls = 0                     # email-finder 消耗并进下面唯一一条 usage，避免重复记账
        if not best:
            # 有名字没邮箱 → Email Finder（再花 1 次）
            named = next((p for p in people if p["first"] and p["last"]), None)
            if named and spent < MAX_SEARCHES:
                d = api("email-finder", domain=dom,
                        first_name=named["first"], last_name=named["last"])
                time.sleep(1.2)
                ef_calls = 1
                val = ((d.get("data") or {}).get("email") or "").strip()
                if val:
                    spent += 1                      # email-finder 命中消耗 1 次 search
                    named["email"] = val
                    named["type"] = "personal"
                    best = named

        if not best:
            g = generic[0] if generic else None
            print(f"  ○ {dom:<30}只有通用邮箱 {g['email'] if g else '—'}")
            con.execute("INSERT INTO hunter_usage (domain,calls,found) VALUES (?,?,0)",
                        (dom, (org or 1) + ef_calls))
            con.commit()
            continue

        pos = best["position"] or "（未标职位）"
        print(f"  ✅ {dom:<30}{best['email']:<34}{pos[:26]:<28}conf={best['confidence']}")
        if second:
            print(f"  └ 次选：{second['email']:<34}{(second['position'] or '（未标职位）')[:24]}")
        hit += 1
        if commit:
            full = ((best.get("first") or "") + " " + (best.get("last") or "")).strip()
            con.execute("""UPDATE candidates
                SET hunter_email=?, hunter_position=?, hunter_conf=?,
                    hunter_name=?, hunter_on=date('now'),
                    note=COALESCE(note,'')||' | Hunter 决策人：'||?
                WHERE id=?""",
                        (best["email"], best["position"], best["confidence"],
                         full or None, pos[:40], r["id"]))
            # 自动验证闭环：否则 hunter_email 永远进不了验证流程（verify_api 只看 emails 列）
            st, sc = verify_email(best["email"])
            if st == "valid":
                con.execute("""UPDATE candidates SET verified_email=?, verify_status='valid',
                    email_status='valid', email_type='person', verified_on=date('now')
                    WHERE id=?""", (best["email"], r["id"]))
            elif st == "accept_all":
                con.execute("""UPDATE candidates SET verified_email=?, verify_status='catch_all',
                    email_status='catch_all', verified_on=date('now') WHERE id=?""",
                            (best["email"], r["id"]))
            else:
                con.execute("UPDATE candidates SET verify_status=?, verified_on=date('now') WHERE id=?",
                            (st, r["id"]))
            print(f"      └ 验证 {st} score={sc}")

            # 次联系人：落库 + 验证（拿不到 valid 也保留，销售可以试第二封）
            if second:
                sfull = ((second.get("first") or "") + " " + (second.get("last") or "")).strip()
                st2, sc2 = verify_email(second["email"])
                con.execute("""UPDATE candidates SET hunter_email2=?, hunter_name2=?,
                    hunter_position2=?, hunter_verify2=? WHERE id=?""",
                            (second["email"], sfull or None, second["position"], st2, r["id"]))
                print(f"      └ 次选验证 {st2} score={sc2}")
            con.execute("INSERT INTO hunter_usage (domain,calls,found,note) VALUES (?,?,1,?)",
                        (dom, (org or 1) + ef_calls, "verified:" + st))
            con.commit()

    con.close()
    print(f"拿到决策人 {hit}；本次实际消耗约 {spent} 次 search")
    if not commit:
        print("（草稿模式，未写库；加 --commit 落库）")


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}$")


def _is_email(x):
    return bool(x) and bool(EMAIL_RE.match(x.strip()))


def verify_pending(limit, commit):
    """Reoon 额度干涸时的兜底：用 Hunter 的 verify 池验候选邮箱。

    Reoon 每天 20/40 条，2026-12-12~14 连续三天归零，交付会直接断供。
    Hunter 的 verify 池是独立计数，可以顶上。
    """
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure_log(con)
    rows = con.execute("""
        SELECT id, domain, emails FROM candidates
        WHERE COALESCE(emails,'')<>'' AND COALESCE(verified_on,'')=''
          AND COALESCE(f_what,'')<>'' AND status NOT IN ('rejected','delivered','parked_qdd')
        ORDER BY CASE bucket WHEN 'terminal' THEN 0 ELSE 1 END,
                 COALESCE(servo_hits,0) DESC
        LIMIT ?""", (limit,)).fetchall()
    print(f"待验 {len(rows)} 家（吃 Hunter verify 池）")
    print()
    ok = 0
    for r in rows:
        addr = next((x.strip() for x in (r["emails"] or "").split(",") if _is_email(x.strip())), None)
        if not addr:
            continue
        st, sc = verify_email(addr)
        mark = {"valid": "OK", "accept_all": "WARN"}.get(st, "X")
        print(f"  {mark} {r['domain'][:28]:<30}{addr:<36}{st} score={sc}")
        if commit:
            if st == "valid":
                con.execute("""UPDATE candidates SET verified_email=?, verify_status='valid',
                    email_status='valid', verified_on=date('now') WHERE id=?""", (addr, r["id"]))
            elif st == "accept_all":
                con.execute("""UPDATE candidates SET verified_email=?, verify_status='catch_all',
                    email_status='catch_all', verified_on=date('now') WHERE id=?""", (addr, r["id"]))
            else:
                con.execute("UPDATE candidates SET verify_status=?, verified_on=date('now') "
                            "WHERE id=?", (st, r["id"]))
            con.commit()
        if st in ("valid", "accept_all"):
            ok += 1
    con.close()
    print()
    print(f"可用 {ok}/{len(rows)}" + ("" if commit else "（草稿模式）"))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("account")
    p = sub.add_parser("domain")
    p.add_argument("domain")
    v = sub.add_parser("verify")
    v.add_argument("--limit", type=int, default=10)
    v.add_argument("--commit", action="store_true")
    c = sub.add_parser("count")
    c.add_argument("--limit", type=int, default=40)
    r = sub.add_parser("repick")
    r.add_argument("domains", nargs="+")
    r.add_argument("--commit", action="store_true")
    f = sub.add_parser("fill")
    f.add_argument("--limit", type=int, default=6)
    f.add_argument("--commit", action="store_true")
    f.add_argument("--include-channel", action="store_true",
                   help="允许给渠道花 Hunter 积分（默认只给终端）")
    f.add_argument("--dry-run", action="store_true",
                   help="只列待补候选，不调 API、不扣积分")
    a = ap.parse_args()

    if a.cmd == "account":
        print(json.dumps(account(), ensure_ascii=False, indent=2))
    elif a.cmd == "repick":
        repick(a.domains, a.commit)
    elif a.cmd == "verify":
        verify_pending(a.limit, a.commit)
    elif a.cmd == "count":
        count_domains(a.limit)
    elif a.cmd == "domain":
        people, generic, used = domain_search(a.domain)
        print(f"本次消耗 search = {used}（空结果的查询不扣）")
        for p in people:
            print(f"  ★ {p['email'] or '(无名邮箱)':<34}{p['position'][:30]:<32}conf={p['confidence']}")
        for g in generic:
            print(f"  · {g['email']:<34}{g['position'][:20] or 'generic'}")
    elif a.cmd == "fill":
        if getattr(a, "dry_run", False):
            preview_pick(a.limit, a.include_channel)
        else:
            fill(a.limit, a.commit, a.include_channel)


if __name__ == "__main__":
    main()
