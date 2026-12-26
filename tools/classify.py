"""

三桶分流器：把候选分成「终端高潜 / 渠道挂起 / 硬剔除」



设计原则（2026-12-11 两轮评审后定）：

  - 禁止裸词匹配。`closed` 会误杀 "closed-loop servo"、`distributor` 会误杀

    "Find a Distributor" 页面上的真实制造厂。一律用短语级规则。

  - 三桶而不是两桶：真分销商有价值（渠道池），不能和「中国同行」「已停业」混一起删掉。

  - 影视租赁棚 / 二手器材经纪**不进渠道池**：它们买成品拍片子，不采购舵机零部件。



用法：

    python tools/classify.py                # 全库重算，只打印统计

    python tools/classify.py --write        # 落库（bucket / status）

    python tools/classify.py --show channel_parked

"""

import argparse
import json
import re

import sqlite3

import sys

from pathlib import Path



ROOT = Path(__file__).resolve().parent.parent

DB = ROOT / "02-线索" / "leads.db"

sys.path.insert(0, str(Path(__file__).resolve().parent))

from country_norm import is_banned_location  # noqa: E402  2026-12-17



# ── 硬剔除：不会成为客户，且永远不该回到池子 ─────────────────────────

HARD = [

    (r"officially\s+closed|ceased\s+operations|shut(?:ting)?\s+down|"

     r"no\s+longer\s+in\s+operation|out\s+of\s+business|closed\s+as\s+of|"

     r"company\s+(?:has\s+)?dissolved", "已停业"),

    # 只拦「舵机原厂」。卖舵机的分销/零售属于渠道池 —— 2026-12-11 评估修正：

    # 原规则会把 geo/* 37 家欧洲真分销商全部误杀成同行

    (r"servo\s+(?:manufacturer|factory|maker)|(?:manufacturer|factory)\s+of\s+servos?|"

     r"we\s+(?:manufacture|produce|make)\s+servos?", "舵机原厂（同行）"),

    # ITAR / 军警执法敏感（合规风险）+ 产品原理常不匹配（大型陀螺稳定云台=直驱力矩电机，不是舵机）—— 2026-12-16
    (r"\bitar\b|gyro[\s-]?stabiliz|law\s+enforcement", "ITAR/军警执法敏感（合规风险）"),

    # 2026-12-21：工业电动夹爪/工业总线/丝杠方案 — 裸 BLDC+导轨或 IO-Link/EtherCAT 不是舵机终端
    (r"servo[-\s]?electric\s+gripper|cobot\s+gripper|\bio[-\s]?link\b|profinet|"
     r"ethercat|ball\s*screw", "工业夹爪/工业总线方案（非舵机）"),

    (r"(?:alibaba|alibaba\.com|1688\.com|made-in-china)", "中国 B2B 平台"),

    (r"(?:magazine|newsletter|publication|media\s+outlet)", "媒体/杂志"),

    # .com 绕过 cn/hk 后缀过滤的中国厂商：城市名（拼音与中文都抓）

    (r"(shijiazhuang|shenzhen|dongguan|guangzhou|ningbo|suzhou|hangzhou|"

     r"changzhou|wenzhou|yiwu|xiamen|qingdao|tianjin|kunshan|zigong|foshan|"

     r"石家庄|深圳|东莞|广州|宁波|苏州|杭州|常州|温州|义乌|厦门|青岛|天津|昆山|自贡|佛山)",

     "中国厂商（城市名）"),

    (r"china[\s\S]{0,60}?(?:manufacturer|factory|supplier|exporter|co\.,?\s*ltd)",

     "中国原厂（自述 China Manufacturer）"),

    (r"(xiaoman\.cn|@sen\.xiaoman|chinainfo|topeasychina|trade-?manager|"

     r"@qq\.com|@163\.com|@126\.com|@sina\.com)", "中国外贸 CRM 线索池"),

    # 展会/论坛/专利库/加工服务商：都不是买家（实测 engineeringdesignshow / patsnap / yijin）
    (r"(trade\s*show|exhibition|design\s*show|expo(?![a-z])|conference\s+and\s+exhibition|"
     r"patent\s+(?:data|database|search)|intellectual\s+property\s+platform)",
     "展会/专利库"),
    (r"(cnc\s+machining|machining\s+service|sheet\s+metal\s+fabrication|"
     r"injection\s+molding\s+service|rapid\s+prototyping\s+service|contract\s+manufactur)",
     "加工服务商"),
    # 影视租赁棚 / 二手器材经纪：买成品拍片子，不采购舵机零部件

    (r"camera\s+rental|motion\s+control\s+(?:hire|rental)|rent\s+a\s+motion\s+control|"

     r"used\s+broadcast|buying\s+and\s+selling\s+new\s+and\s+used|"

     r"equipment\s+broker|studio\s+rental", "影视租赁/二手器材经纪"),

    # 2026-12-22：工业机器人系统集成商（FANUC/ABB/KUKA 等）不是舵机渠道，也不是终端
    (r"(?:fanuc|kuka|yaskawa|motoman|(?<![A-Za-z])abb(?![A-Za-z])|universal\s+robots?|industrial\s+robot)"
     r"[\s\S]{0,160}?(?:system\s+integrator|systems?\s+integrat(?:or|ion)|系统集成|集成商)"
     r"|(?:system\s+integrator|systems?\s+integrat(?:or|ion)|系统集成|集成商)"
     r"[\s\S]{0,160}?(?:fanuc|kuka|yaskawa|motoman|(?<![A-Za-z])abb(?![A-Za-z])|universal\s+robots?|industrial\s+robot)",
     "工业机器人系统集成商（非舵机渠道/终端）"),
    # 2026-12-21：综合商城/比价站短语兜底（域名级在 classify() 先拦）
    (r"department\s+store|price\s+comparison\s+(?:site|website)|"
     r"online\s+marketplace\s+for\s+(?:electronics|appliances|consumer)|"
     r"consumer\s+electronics\s+(?:retailer|store)", "大型综合电商/比价平台"),

]



# 中国大陆/香港：按域名后缀

CN_TLD = re.compile(r"\.(cn|hk|tw|com\.cn|net\.cn)$", re.I)

# 2026-12-17：硬拦截国（中国含港澳台同行 / 伊朗 / 朝鲜 / 俄罗斯）—— 域名后缀

BANNED_TLD = re.compile(r"\.(ir|kp|ru|su)$", re.I)

# 2026-12-21：欧美日大型综合 3C/百货/比价平台 —— 域名级硬拦截（垂类机器人/RC/创客店不拦）
BIG_RETAIL_DOMAINS = (
    "digitec.ch", "galaxus.ch", "galaxus.de", "bol.com", "coolblue.nl", "coolblue.be",
    "fnac.com", "fnac.fr", "cdiscount.com", "ldlc.com", "mediamarkt.de", "mediamarkt.at",
    "saturn.de", "otto.de", "kaufland.de", "manomano.fr", "bestbuy.com", "target.com",
    "rakuten.co.jp", "rakuten.com", "yodobashi.com", "biccamera.com", "monotaro.com",
    "idealo.de", "geizhals.de", "geizhals.at",
)

def is_big_retail_domain(dom):
    d = (dom or "").lower().strip().rstrip(".")
    return any(d == x or d.endswith("." + x) for x in BIG_RETAIL_DOMAINS)



# ── 渠道挂起：可做，但不是终端买家（真分销商才进这里）────────────────

CHANNEL = [

    # 工业机器人整机/备件电商（实测 inRobots：ABB/FANUC 备件 4.5 万件）
    (r"(robot\s+(?:spare\s*)?parts|spare\s+parts\s+for|teach\s+pendant|"
     r"industrial\s+robot\s+parts)", "工业机器人备件渠道"),
    # 卖舵机/机器人件的分销与零售 —— 渠道池成员，不硬剔

    (r"(?:retailer|reseller|distributor)\s+of\s+servos?|"

     r"we\s+(?:sell|stock|distribute)\s+servos?|servo\s+(?:category|shop|store)|"

     r"servomoteurs?|servi\s+savox", "舵机/件分销零售"),

    # 分销身份（多语言）。不含 "find a distributor" / "become a dealer"：

    # 那是制造厂招代理的话术，会把真终端误划进渠道

    (r"distributor|dealer|reseller|retail|distributeur|distributore|"

     r"händler|haendler|rivenditore|concessionnaire|分销|零售|代理|模型店|概念店", "分销/零售"),

    # 本地模型/创客店（德法意本地词，实测 geo/* 抓到的就是这类）

    (r"modellbau|bausatz|modellismo|modélisme|modellismo dinamico|"

     r"hobby shop|rc shop|robot kit shop", "本地模型/创客店"),

    (r"consultanc|consulting|integrator", "咨询/集成商"),

]

# 强渠道信号（2026-12-17）：先于 TERMINAL 判 —— 否则「distributor of servo motors」
# 会命中 TERMINAL 的 servo motor/drive 而被误放进终端池。
CHANNEL_STRONG = re.compile(
    r"(?:authorized|official|licensed|exclusive)\s+(?:distributor|dealer|reseller|partner)|"
    r"(?:distributor|dealer|reseller|retailer)\s+of\s+(?:servos?|robots?|r/?c|hobby)|"
    r"we\s+(?:are|sell|stock|distribute)\s+(?:an?\s+)?(?:distributor|dealer|servos?)\b|"
    r"servo\s+(?:category|shop|store)|"
    r"hobby\s+shop|rc\s+shop|robot\s+kit\s+(?:shop|store)", re.I)

# 招代理话术（"Find a Distributor" / "Become a Dealer"）不是分销身份 —— 匹配 CHANNEL 前先剥掉
RECRUIT_RE = re.compile(
    r"\b(?:find|locate|become|search\s+for|looking\s+for|join|apply)\s+"
    r"(?:an?\s+|your\s+|our\s+)?(?:nearest\s+|local\s+|new\s+|official\s+)?"
    r"(?:distributor|dealer|reseller)s?\b", re.I)



# ── 终端高潜：真的在造带舵机的东西 ────────────────────────────────

TERMINAL = [

    (r"robot\s+arm|robotic\s+arm|manipulator", "机械臂"),

    (r"humanoid", "人形机器人"),

    (r"quadruped|hexapod|legged|biped", "足式机器人"),

    (r"gimbal|pan[\s-]?tilt|ptz", "云台/PTZ"),

    (r"prosthetic|bionic|exoskeleton|orthosis", "假肢/外骨骼"),

    (r"animatronic", "仿生展具"),

    (r"(?:robot|rc|stem|steam|arduino|maker|diy|electronics)\s+kit|steam\s+education", "教育套件"),

    (r"servo\s+(?:motor|drive)", "伺服电机"),
    (r"制造商|仿生|套件商|自研", "终端（中文背调词）"),

]





def text_of(r):

    parts = []

    for k in ("name", "company", "title", "summary", "bio", "f_what",

              "f_supplier", "note", "suppliers", "emails", "verified_email"):

        v = r[k] if k in r.keys() else None

        if v:
            if k == "note":
                v = re.sub(r"\s*\|\s*分流:[^|]*", "", str(v))
            parts.append(str(v))

    return " ".join(parts)





def classify(r):

    """返回 (bucket, status, reason)"""

    dom = (r["domain"] or "").lower()
    if is_big_retail_domain(dom):
        return "hard_reject", "rejected", "大型综合电商/比价平台"

    txt = text_of(r)

    loc = (r["location"] if "location" in r.keys() else "") or ""

    if is_banned_location(loc):

        return "hard_reject", "rejected", f"硬拦截国（{loc}）"

    if BANNED_TLD.search(dom):

        return "hard_reject", "rejected", "硬拦截国域名（国家后缀）"

    if re.search(r"伊朗|朝鲜|俄罗斯", txt):

        return "hard_reject", "rejected", "硬拦截国（正文自述）"

    if re.search(r"\b(?:based in|located in|headquarter(?:ed)? in)\s+"

                 r"(?:iran|russia|north korea|china)\b", txt, re.I):

        return "hard_reject", "rejected", "硬拦截国（正文自述）"



    for pat, why in HARD:

        if re.search(pat, txt, re.I):

            return "hard_reject", "rejected", why

    if CN_TLD.search(dom):

        return "hard_reject", "rejected", "中国大陆/香港域名"

    # 标题/正文里大写 CHINA 自报（区分大小写，避免误伤普通提及）：

    # 实测 "Animatronic dinosaur AMODINO CHINA" 靠这条才拦得住

    if re.search(r"(?<![A-Za-z])CHINA(?![A-Za-z])", txt):

        return "hard_reject", "rejected", "中国厂商（大写 CHINA 自报）"



    txt_ch = RECRUIT_RE.sub(" ", txt)

    if CHANNEL_STRONG.search(txt_ch):

        return "channel_parked", "channel_parked", "强渠道信号（授权经销/分销）"

    for pat, why in TERMINAL:

        if re.search(pat, txt, re.I):

            return "terminal", "new", why

    for pat, why in CHANNEL:

        if re.search(pat, txt_ch, re.I):

            return "channel_parked", "channel_parked", why

    return "unknown", "new", ""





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


def _dump_usage(path, usage=None):
    if not path:
        return True
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(
            json.dumps(usage if isinstance(usage, dict) else {"total": 0, "by_kind": {}},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except Exception as e:
        print(f"⚠ --usage-json 写入失败：{type(e).__name__}: {e}", file=sys.stderr)
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--show", default="")
    ap.add_argument("--db", default=None, help="指定 SQLite 库路径（默认主库 02-线索/leads.db）")
    ap.add_argument("--only-ids", "--candidate-ids", "--scope-ids", dest="only_ids",
                    default=None, help="只处理指定候选 ID（逗号分隔；空集直接返回）")
    ap.add_argument("--batch-id", default=None, help="按批内命中集合限定候选范围")
    ap.add_argument("--query-ids", default=None, help="按查询词 ID 反查候选范围")
    ap.add_argument("--run-id", default=None, help="按加速 run_id 限定本场命中候选")
    ap.add_argument("--domains", "--only-domains", dest="domains", default=None,
                    help="只处理指定域名（逗号分隔；显式空串=空集直接返回）")
    ap.add_argument("--strict-scope", action="store_true",
                    help="加速路径必须传范围参数，否则报错退出")
    ap.add_argument("--usage-json", default=None, help="兼容共享工具参数（分类无外部请求，写 0）")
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
                              (a.only_ids, a.batch_id, a.query_ids, a.run_id, a.domains)):
        print("❌ --strict-scope 必须提供范围参数")
        return 2
    con = sqlite3.connect(Path(a.db) if a.db else DB, timeout=30)
    con.row_factory = sqlite3.Row

    if a.show:
        rows = list(con.execute(
            "SELECT name,domain,bucket,tree_node_id,servo_hits,emails "
            "FROM candidates WHERE bucket=? ORDER BY servo_hits DESC", (a.show,)))
        print(f"bucket={a.show} 共 {len(rows)} 条\n")
        for r in rows:
            print(f"  {(r['domain'] or '')[:30]:<32}{(r['tree_node_id'] or '')[:22]:<24}"
                  f"词{r['servo_hits']:<3}{(r['emails'] or '—')[:28]}")
        con.close()
        _dump_usage(a.usage_json)
        return 0

    doms = None
    if a.domains is not None:
        doms = [d.strip().lower().replace("www.", "") for d in a.domains.split(",") if d.strip()]
        if not doms:
            print("范围为空（domains 为空集），直接返回，不扫全库")
            con.close()
            _dump_usage(a.usage_json)
            return 0
    try:
        scope_ids = _resolve_scope_ids(con, only_ids=a.only_ids, batch_id=a.batch_id,
                                       query_ids=a.query_ids, run_id=a.run_id)
    except (ValueError, sqlite3.DatabaseError) as e:
        print(f"❌ 范围解析失败：{type(e).__name__}: {e}", file=sys.stderr)
        con.close()
        _dump_usage(a.usage_json)
        return 2
    if scope_ids is not None and not scope_ids:
        print("范围为空（批内/指定候选为空集），直接返回，不扫全库")
        con.close()
        _dump_usage(a.usage_json)
        return 0
    where, params = [], []
    if scope_ids is not None:
        where.append("id IN (%s)" % ",".join("?" * len(scope_ids)))
        params.extend(scope_ids)
    if doms is not None:
        where.append("LOWER(REPLACE(COALESCE(domain,''),'www.','')) IN (%s)" % ",".join("?" * len(doms)))
        params.extend(doms)
    _sql = "SELECT * FROM candidates" + (" WHERE " + " AND ".join(where) if where else "")
    stats, updates = {}, []
    for r in con.execute(_sql, tuple(params)):
        if (r["status"] or "") == "parked_qdd":
            continue          # 2026-12-17：手动隔离区（待关节电机）不参与硬拦截 / 不刷 bucket
        bucket, status, why = classify(r)
        stats[bucket] = stats.get(bucket, 0) + 1
        need = (r["bucket"] or "") != bucket
        # 2026-12-17：hard_reject 原本强制同步 status='rejected'；
        # 2026-12-22 保护历史事实：已交付/已发单（delivered_on/sent_on/status=delivered）
        # 只改 bucket + note，不覆盖 status（否则今日实出 10 家会被抹成 9 家）。
        _delivered_fact = bool((r["delivered_on"] or "").strip()
                               or (r["sent_on"] or "").strip()
                               or (r["status"] or "") == "delivered")
        if bucket == "hard_reject" and (r["status"] or "") != "rejected" and not _delivered_fact:
            need = True
        if need:
            updates.append((bucket, status, why, r["id"]))



    print("三桶分布：")

    for k, v in sorted(stats.items(), key=lambda x: -x[1]):

        print(f"  {k:<16}{v}")



    if a.write:

        n = 0

        LOCKED = ("delivered", "rejected", "channel_parked")

        for bucket, status, why, rid in updates:

            cur = con.execute("SELECT status,bucket,note,f_what,delivered_on,sent_on FROM candidates WHERE id=?",
                              (rid,)).fetchone()

            if not cur:

                continue

            locked = (cur["status"] in LOCKED
                      or bool((cur["f_what"] or "").strip()))  # 已有手工背调/快筛结果的 f_what 行，不覆盖 bucket

            _delivered_fact = bool((cur["delivered_on"] or "").strip()
                                   or (cur["sent_on"] or "").strip()
                                   or (cur["status"] or "") == "delivered")
            if bucket == "hard_reject" and not _delivered_fact:

                # 2026-12-17：硬剔除强制 rejected（含 locked 行），不留漏网行

                new_status = "rejected"

            elif bucket == "hard_reject" and _delivered_fact:

                # 2026-12-22：已交付/已发单是历史事实，只更新 bucket + note，status 保持
                new_status = cur["status"] or "delivered"

            else:

                new_status = cur["status"] if locked else status

            # 人工锁定的行，bucket 也不许被重跑刷掉（硬剔除外，它必须覆盖）

            new_bucket = (cur["bucket"] or bucket) if (locked and bucket != "hard_reject") else bucket

            if new_bucket == (cur["bucket"] or "") and new_status == (cur["status"] or ""):

                continue      # 锁住的行写不进去 → 不刷 note、不计数（否则每次 --write note 无限变长）

            con.execute("UPDATE candidates SET bucket=?, status=? WHERE id=?", 

                        (new_bucket, new_status, rid))

            suffix = f"分流:{why}" if why else ""

            if suffix and suffix not in (cur["note"] or ""):

                con.execute("UPDATE candidates SET note=COALESCE(note,'')||? WHERE id=?", 

                            (f" | {suffix}", rid))

            n += 1

        con.commit()

        print(f"\n落库 {n} 条")

        for r in con.execute("SELECT bucket,COUNT(*) c FROM candidates GROUP BY bucket"):

            print(f"  {r[0]:<16}{r[1]}")

    else:

        print("\n（未写库，加 --write 落库）")

    _dump_usage(a.usage_json)
    con.close()

    return 0





if __name__ == "__main__":

    sys.exit(main())

