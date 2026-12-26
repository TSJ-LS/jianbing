"""
Reoon API 邮箱验证（接进候选库）

两条铁律（都是实测踩出来的）：
  ① 必须用 mode=power。quick 模式对 catch-all 域会把随机串也判 valid，
     实测 info@robot-italy.com 与 zz9x8q7w...@robot-italy.com 双双返回 valid。
  ② 每个域先跑一个随机串做对照。随机串也 valid → 该域 catch-all，
     此时任何猜测都无意义，直接标记跳过，不浪费额度。

用法：
    python tools/verify_api.py --phase a      # 验已抓到的邮箱真伪
    python tools/verify_api.py --phase b --guess   # 对无邮箱域名猜前缀 + 验（默认关闭）
    python tools/verify_api.py --phase all --budget 60
    python tools/verify_api.py --report
"""
import argparse
import json
import sys
import random
import re
import sqlite3
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
DB = ROOT / "02-线索" / "leads.db"
BASE = "https://emailverifier.reoon.com/api/v1/verify"
# Cloudflare 拦默认 "Python-urllib/x" UA：不带头会 SSL EOF / 拒绝连接 → 统一带浏览器 UA
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}


def _open(url, timeout):
    return urllib.request.urlopen(urllib.request.Request(url, headers=_UA), timeout=timeout)

# 验证结果是这些值才认为「能投进真人信箱」
GOOD = {"valid", "safe"}
ROLE = {"role_account"}          # 角色邮箱：能收到，但不是具体某个人
CATCHALL = {"catch_all", "catchall"}
BAD = {"invalid", "disposable", "spamtrap", "abuse", "do_not_mail"}

FREE_MAIL = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "qq.com",
             "163.com", "126.com", "gmx.de", "web.de", "free.fr", "libero.it"}

# ── 2026-12-17：精验升级（验前硬门禁 / 区域优先 / 精选最优 1 邮）────────────
BANNED_LOC_WORDS = ("中国", "伊朗", "朝鲜", "俄罗斯", "香港", "台湾", "澳门",
                    "China", "Iran", "Russia", "North Korea")
TIER1_LOC_WORDS = ("美国", "加拿大", "英国", "德国", "法国", "意大利", "西班牙", "荷兰",
                   "比利时", "奥地利", "瑞士", "瑞典", "挪威", "芬兰", "丹麦", "爱尔兰",
                   "波兰", "捷克", "葡萄牙", "希腊", "匈牙利", "罗马尼亚", "克罗地亚",
                   "澳大利亚", "新西兰", "日本", "韩国", "以色列", "新加坡",
                   "United States", "USA", "Canada", "United Kingdom", "UK", "Germany",
                   "France", "Italy", "Spain", "Netherlands", "Australia", "Japan",
                   "Korea", "Switzerland", "Sweden", "Denmark", "Norway", "Finland",
                   "Belgium", "Austria", "Ireland", "Poland", "Czech", "Portugal",
                   "Israel", "Singapore")
TIER3_LOC_WORDS = ("印度", "印度尼西亚", "越南", "泰国", "菲律宾", "马来西亚",
                   "巴西", "墨西哥", "土耳其", "阿根廷", "哥伦比亚", "秘鲁", "智利",
                   "India", "Vietnam", "Thailand", "Indonesia", "Philippines",
                   "Malaysia", "Brazil", "Mexico", "Turkey", "Argentina")
# 2026-12-18：后缀分层——HARD_DROP 一律丢；SOFT_DROP 有更好地址时剔除、唯一时保留供转介
HARD_DROP = {"processing", "press", "media", "pr", "hr", "jobs", "careers",
             "noreply", "no-reply", "no_reply", "legal", "privacy"}
SOFT_DROP = {
    "support", "marketing",
    "formazione", "formation", "formacion", "training",
    "buchhaltung", "bewerbung", "redaktion", "datenschutz", "kundenservice",
    "facturation", "recrutement", "comptabilite", "presse", "prensa",
    "contabilidad", "education", "events", "shipping", "returns", "warranty",
    "billing", "accounts", "finance",
}
# 兼容旧名（其他脚本/测试可能引用）
DROP_LOCAL = HARD_DROP
SOFT_DROP_LOCAL = SOFT_DROP
BUYER_FUNC = ("purchas", "procure", "buying", "buyer", "supply", "sourcing",
              "engineer", "engineering", "hardware", "r&d", "rd", "tech",
              "technical", "design", "development", "manufactur", "production")
GENERIC_LOCAL = {"info", "infodesk", "sales", "contact", "hello", "admin", "office", "mail",
                 "anfrage", "pedidos", "obchod", "sklep", "biuro", "kontakt",
                 "marketing", "team", "inquiry", "enquiry", "enquiries", "export",
                 "orders", "order", "service", "services", "help", "feedback",
                 "webmaster", "postmaster", "billing", "accounts", "finance",
                 "general", "customerservice", "customer.service", "sales.team"}


def is_banned_location(loc):
    """location 是否命中硬拦截国（中国含港澳台 / 伊朗 / 朝鲜 / 俄罗斯）"""
    s = loc or ""
    return any(w in s for w in BANNED_LOC_WORDS)


def _loc_has(s, words):
    low = (s or "").lower()
    for w in words:
        wl = str(w).lower()
        if re.search(r"[a-z]", wl):
            if re.search(r"(?<![a-z])" + re.escape(wl) + r"(?![a-z])", low):
                return True
        elif w in (s or ""):
            return True
    return False


def region_rank(loc):
    """0=欧美日澳英加瑞等高单价市场；2=印度等新兴市场；1=其余"""
    if _loc_has(loc, TIER3_LOC_WORDS):
        return 2
    if _loc_has(loc, TIER1_LOC_WORDS):
        return 0
    return 1


def _addr_local(a):
    return (a or "").split("@")[0].strip().lower()


def _valid_local(local):
    """合法 local：字母/数字开头结尾，仅含字母数字 . _ -；拒绝 -smith@ 这类脏地址。"""
    if not local or "@" not in local:
        return True  # 给裸 local 的调用方留余地
    loc = (local.split("@")[0] or "").strip().lower().split("+")[0]
    if ".." in loc or loc.startswith((".", "_", "-")) or loc.endswith((".", "_", "-")):
        return False
    return bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?", loc))


def rank_emails(addrs, named=()):
    """过滤垃圾/脏地址 + 排序（2026-12-18 分层定稿）：
    0 named 实名 或 合法点/下划线分隔个人邮（bob.smith@）
    1 采购/工程职能（BUYER_FUNC）
    2 sales / info / contact 核心业务邮
    3 未知纯字母单词前缀（不再压过 sales@）
    4 SOFT_DROP（marketing/support/外语部门词；有更好地址时剔除，唯一时保留供转介）
    HARD_DROP（press/hr/careers/...）一律丢。
    """
    if isinstance(named, str):
        named = [x.strip() for x in named.split(",") if x.strip()]
    named_set = {str(x).strip().lower() for x in (named or ()) if x}
    keep = []
    for a in addrs:
        a = (a or "").strip()
        if not a or "@" not in a:
            continue
        loc = _addr_local(a)
        base = loc.split("+")[0]
        if not _valid_local(a):
            continue
        if base in HARD_DROP:
            continue
        keep.append(a)
    non_soft = [a for a in keep if _addr_local(a).split("+")[0] not in SOFT_DROP]
    if non_soft:
        keep = non_soft

    def score(a):
        loc = _addr_local(a)
        base = loc.split("+")[0]
        if a.lower() in named_set:
            return (0, 0)
        if any(p in loc for p in BUYER_FUNC):
            return (1, 0)
        if base in SOFT_DROP:
            return (4, 0)
        if base in GENERIC_LOCAL or base in SOFT_DROP_LOCAL:
            if base.startswith("sales"):
                return (2, 0)
            if base.startswith("info"):
                return (2, 1)
            if base.startswith("contact"):
                return (2, 2)
            return (3, 0)
        # 合法点/下划线分隔疑似个人邮（排除通用词后）
        if re.search(r"[._]", loc):
            return (0, 1)
        return (3, 0)
    return sorted(keep, key=score)

# 两档策略（2026-12-11 按实测调）：
#   有网页公开邮箱的域 → 只验那 1 个地址（phase_a），不猜
#   纯表单域           → 1 条随机串对照 + 最多 2 个前缀（info/sales）
# 依据：MeArm(17)/IoT Design Shop(11)/OpenARM(5)/robocurve(3) 四个前缀全命中 0，
#       猜满 4 个等于把额度花在已知没结果的路径上。
GUESSES = ["info", "sales"]
GUESSES_FULL = ["info", "sales", "hello", "contact"]

DDL = """
ALTER TABLE candidates ADD COLUMN verify_status TEXT;
ALTER TABLE candidates ADD COLUMN verified_email TEXT;
ALTER TABLE candidates ADD COLUMN verify_note TEXT;
ALTER TABLE candidates ADD COLUMN verified_on TEXT;
ALTER TABLE candidates ADD COLUMN email_status TEXT;
ALTER TABLE candidates ADD COLUMN email_type TEXT;
ALTER TABLE candidates ADD COLUMN inferred_dm TEXT;
"""


def load_keys():
    """支持多个账号轮换：REOON_API_KEY / REOON_API_KEY_2 / _3 …
    每个免费账号每天 20 条，双号即 40 条/天。"""
    p = ROOT / ".env"
    if not p.exists():
        raise SystemExit("❌ 缺 .env")
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.startswith("REOON_API_KEY"):
            k = line.split("=", 1)[1].strip()
            if k and k not in out:
                out.append(k)
    if not out:
        raise SystemExit("❌ .env 里没有 REOON_API_KEY")
    return out


KEYS = load_keys()
DAILY_LEFT = {}         # key -> 当日剩余（本地记账，避免每验一条查一次余额）
INSTANT_LEFT = {}       # key -> 一次性余额（仅 --allow-instant 时并入可用池）
used = 0


RUN_BAD_KEYS = set()
NET_STATE = {"consec": 0, "cooldowns": 0, "open": False}
NET_COOLDOWN_AFTER = 2
NET_COOLDOWNS_MAX = 2


def reset_runtime_state():
    RUN_BAD_KEYS.clear()
    NET_STATE.update({"consec": 0, "cooldowns": 0, "open": False})


def _net_record_failure():
    """本轮连续网络异常计数：2 条 → 冷却 60s；累计 2 次冷却 → 熔断本批。"""
    if NET_STATE["open"]:
        return True
    NET_STATE["consec"] += 1
    if NET_STATE["consec"] >= NET_COOLDOWN_AFTER:
        NET_STATE["cooldowns"] += 1
        if NET_STATE["cooldowns"] >= NET_COOLDOWNS_MAX:
            NET_STATE["open"] = True
            print("  ⛔ 连续网络异常触发熔断，停止本批（避免整池空转）")
            return True
        print("  ⏸ 连续 2 条网络异常，冷却 60 秒")
        time.sleep(60)
        NET_STATE["consec"] = 0
    return False


def _net_record_success():
    NET_STATE["consec"] = 0


def pick_key(exclude=None):
    """取一个还有当日额度的 key；都没有则返回 None。exclude 用于本轮瞬时失败跳过。"""
    skip = set(exclude or ()) | set(RUN_BAD_KEYS)
    for k in KEYS:
        if k not in skip and DAILY_LEFT.get(k, 0) > 0:
            return k
    return None


def ensure(con):
    have = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    for line in DDL.strip().split(";"):
        line = line.strip()
        if not line:
            continue
        c = line.split("ADD COLUMN")[1].split()[0]
        if c not in have:
            con.execute(line)
    con.commit()


def rnd(dom):
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=18)) + "@" + dom


def verify(email, budget):
    """返回 (status, 原始 dict)；额度用完抛额度异常。

    预算口径（2026-12-21 业主拍板）：只有 Reoon 返回有效 JSON 响应才
    used += 1 并扣减 DAILY_LEFT；URLError/Timeout/5xx 重试不扣本地预算。
    瞬时失败不把 key 永久置 0，改用 exclude 集合在本次调用内切下一个 key；
    重试退避 5s → 15s → 30s（指数退避）。
    """
    global used
    last = ("error", {})
    tried_keys = 0
    skipped_keys = set()
    backoff = (5, 15, 30)
    while True:
        if used >= budget:
            raise Budget()
        k = pick_key(skipped_keys)
        if k is None:
            return last
        tried_keys += 1
        q = urllib.parse.urlencode({"email": email, "key": k, "mode": "power"})
        fatal_key = False
        for attempt in range(4):
            if used >= budget:
                raise Budget()
            try:
                with _open(f"{BASE}?{q}", timeout=45) as r:
                    raw_body = r.read()
                d = json.loads(raw_body)
            except urllib.error.HTTPError as e:
                body = e.read()[:160].decode("utf-8", "ignore")
                if e.code in (429, 503) and attempt < 3:
                    time.sleep(backoff[attempt])
                    continue
                last = ("http_error", {"http_error": e.code, "body": body})
                fatal_key = e.code in (401, 403)
                break
            except Exception as e:
                if attempt < 3:
                    time.sleep(backoff[attempt])
                    continue
                last = ("error", {"error": f"{type(e).__name__}"})
                break
            # 收到 Reoon 有效 JSON 响应才计费/扣本地额度
            used += 1
            DAILY_LEFT[k] = DAILY_LEFT.get(k, 0) - 1
            try:
                dom = email.split("@")[-1] if "@" in email else ""
                now = datetime.now()                 # 本地时间（北京时间）：显式写 ts/day，避免 UTC 跨日
                ts = now.strftime("%Y-%m-%d %H:%M:%S")
                day = now.strftime("%Y-%m-%d")
                _con = sqlite3.connect(DB, timeout=30)
                try:
                    _cols = {r[1] for r in _con.execute("PRAGMA table_info(usage_log)")}
                    _base = (email, dom, KEYS.index(k) + 1, d.get("status", "unknown"))
                    if "day" in _cols and "ts" in _cols:
                        _con.execute("INSERT INTO usage_log (email,domain,key_idx,status,day,ts) "
                                     "VALUES (?,?,?,?,?,?)", _base + (day, ts))
                    elif "day" in _cols:
                        _con.execute("INSERT INTO usage_log (email,domain,key_idx,status,day) "
                                     "VALUES (?,?,?,?,?)", _base + (day,))
                    elif "ts" in _cols:
                        _con.execute("INSERT INTO usage_log (email,domain,key_idx,status,ts) "
                                     "VALUES (?,?,?,?,?)", _base + (ts,))
                    else:
                        # 老测试表只有 4 列（email/domain/key_idx/status）
                        _con.execute("INSERT INTO usage_log (email,domain,key_idx,status) VALUES (?,?,?,?)",
                                     _base)
                    _con.commit()
                finally:
                    _con.close()
            except Exception as exc:                 # noqa: BLE001
                print(f"  ⚠ usage_log 记录失败：{exc}")
            return d.get("status", "unknown"), d
        if fatal_key:
            DAILY_LEFT[k] = 0
        else:
            skipped_keys.add(k)     # 瞬时失败：仅本次跳过，不把 key 永久饿死
        RUN_BAD_KEYS.add(k)         # 本轮运行级跳过：避免下一个邮箱重复踩坏 key
        if tried_keys >= len(KEYS) or pick_key(skipped_keys) is None:
            return last


class Budget(Exception):
    pass


def quota():
    """查所有 key 的余额并填 DAILY_LEFT：返回 (daily_left 合计, instant_left 合计)。
    2026-12-21：URLError/Timeout 退避重试 5/15/30 秒，不把瞬时失败当 0 额度。"""
    daily = instant = 0
    ok_all = True
    for i, k in enumerate(KEYS, 1):
        d = None
        err = None
        for attempt in range(4):
            try:
                q = urllib.parse.urlencode({"key": k})
                with _open(
                        f"https://emailverifier.reoon.com/api/v1/check-account-balance/?{q}",
                        timeout=25) as r:
                    d = json.loads(r.read())
                err = None
                break
            except Exception as e:               # noqa: BLE001
                err = e
                if attempt < 3:
                    time.sleep((5, 15, 30)[attempt])
        if d is None:
            print(f"  ⚠ key{i} 余额查询失败（{type(err).__name__}），按 0 条处理并跳过该 key")
            dl, il, ok_all = 0, 0, False
        else:
            dl = int(d.get("remaining_daily_credits", 0))
            il = int(d.get("remaining_instant_credits", 0))
        DAILY_LEFT[k] = dl
        INSTANT_LEFT[k] = il
        daily += dl
        instant += il
        print(f"  key{i}: daily={dl}  instant={il}")
    return daily, instant, ok_all


def rec(con, cid, status, email, note, verified=True):
    """落库时统一走 status_map.map_status，保证 email_status / email_type 口径一致

    verified=False：网络/接口瞬时失败（error / http_error）不写 verified_on，
    否则下一轮 `verified_on=''` 过滤会把这行永久跳过、永不重验。
    """
    from status_map import map_status
    es, et = map_status(status, email)
    vo = date.today().isoformat() if verified else None
    prev = con.execute("SELECT verify_status, verified_on, verify_note FROM candidates WHERE id=?",
                       (cid,)).fetchone()
    _recheck = bool(prev and prev[0] == "unknown" and prev[1]
                    and "[recheck]" not in (prev[2] or ""))
    if _recheck and verified:
        note = ((note or "").rstrip() + " [recheck]").strip()
    con.execute("""UPDATE candidates SET verify_status=?, verified_email=?,
                   verify_note=?, verified_on=?, email_status=?, email_type=?
                   WHERE id=?""",
                (status, email, note, vo, es, et or None, cid))
    con.commit()


def timing_strong(r):
    """有明确时机信号（f_timing 非空且不含「未见」）"""
    try:
        t = (r["f_timing"] or "").strip()
    except Exception:
        t = ""
    return bool(t) and "未见" not in t


def has_named(r):
    """有具名或已推导决策人（f_contact / hunter_name / inferred_dm 非空）"""
    for k in ("f_contact", "hunter_name", "inferred_dm"):
        try:
            v = r[k]
        except Exception:
            v = None
        if v and str(v).strip():
            return True
    return False


def _is_animatronics(r):
    """与 daily_card.is_animatronics 同口径（verify 侧轻量副本，不依赖 openpyxl）。"""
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


def phase_a_key(r):
    """2026-12-17 按含金量与时机插队（不是先进先出）：
    ① terminal + 具名/推导决策人 + 明确时机
    ② terminal + 欧美日澳英加瑞等高单价区（优先具名/推导人，其次公开业务邮）
    ③ 沉底：channel_parked / 印度等新兴终端 / 无时机纯 info@
    2026-12-21：鬼屋/特效类终端排普通终端之后、渠道之前。
    """
    b = (r["bucket"] or "").strip()
    reg = region_rank(r["location"])
    named = has_named(r)
    anim = _is_animatronics(r)
    if b == "terminal":
        if not anim and named and timing_strong(r):
            return (0, 0, 0)
        if not anim and reg == 0:
            return (1, 0 if named else 1, 0)
        if not anim:
            return (2, 0 if named else 1, reg)
        return (3, 0 if named else 1, reg)      # 鬼屋/特效终端：普通终端之后、渠道之前
    return (4, 0 if named else 1, reg)


def promote_inferred_dm(con, cid, final_email, final_status):
    """仅当最终 verified_email == inferred_dm.email 且状态 valid/safe 时，
    才把推导出的 name/title 写进 f_contact / f_contact_title（回退第 2 邮绝不写姓名）。"""
    if final_status not in GOOD or not final_email:
        return False
    row = con.execute("SELECT inferred_dm FROM candidates WHERE id=?", (cid,)).fetchone()
    raw = row[0] if row else None
    if not raw:
        return False
    try:
        dm = json.loads(raw)
    except Exception:
        return False
    _cands = [x.strip().lower() for x in (dm.get("emails") or []) if x]
    if (dm.get("email") or "").strip().lower() not in _cands:
        _cands.append((dm.get("email") or "").strip().lower())
    if final_email.strip().lower() not in _cands:
        return False
    name = (dm.get("name") or "").strip()
    if not name:
        return False
    con.execute("""UPDATE candidates SET
                     f_contact=CASE WHEN COALESCE(f_contact,'')='' THEN ? ELSE f_contact END,
                     f_contact_title=CASE WHEN COALESCE(f_contact_title,'')='' THEN ? ELSE f_contact_title END
                   WHERE id=?""", (name, (dm.get("title") or "").strip() or None, cid))
    con.commit()
    return True


def _balance_silent(k):
    try:
        q = urllib.parse.urlencode({"key": k})
        with _open(f"https://emailverifier.reoon.com/api/v1/check-account-balance/?{q}", timeout=20) as r:
            d = json.loads(r.read())
        return int(d.get("remaining_daily_credits", 0)), int(d.get("remaining_instant_credits", 0))
    except Exception:
        return None, None


def funnel_board(con, quota_pairs=None):
    """6 行漏斗水位看板（只认主表 candidates）。verify_api / gap_report 末尾共用。"""
    today = date.today().isoformat()
    if quota_pairs is None:
        quota_pairs = []
        for i, k in enumerate(KEYS, 1):
            if k in DAILY_LEFT:
                quota_pairs.append((i, DAILY_LEFT[k], INSTANT_LEFT.get(k, 0)))
            else:
                dl, il = _balance_silent(k)
                quota_pairs.append((i, dl, il))

    print()
    print("━━━━ 6 行漏斗水位看板（candidates）%s ━━━━" % today)

    # ① 今日新进池
    c1 = {r[0]: r[1] for r in con.execute(
        "SELECT COALESCE(bucket,''), COUNT(*) FROM candidates WHERE found_on=? GROUP BY 1", (today,))}
    n1 = sum(c1.values())
    print("① 今日新进池   %3d 家（终端向 %d / 渠道向 %d / 未定性 %d）"
          % (n1, c1.get("terminal", 0), c1.get("channel_parked", 0),
             n1 - c1.get("terminal", 0) - c1.get("channel_parked", 0)))

    # ② 未筛毛坯池
    c2 = {r[0]: r[1] for r in con.execute(
        "SELECT COALESCE(bucket,''), COUNT(*) FROM candidates "
        "WHERE COALESCE(f_what,'')='' AND status NOT IN ('rejected','parked_qdd') GROUP BY 1")}
    n2 = sum(c2.values())
    lab2 = "⚠ <60 需开采" if n2 < 60 else ("正常（60–100）" if n2 <= 100 else "⚠ ≥100 停采")
    print("② 未筛毛坯池   %3d 家（terminal %d / channel %d / unknown %d）｜%s"
          % (n2, c2.get("terminal", 0), c2.get("channel_parked", 0),
             n2 - c2.get("terminal", 0) - c2.get("channel_parked", 0), lab2))

    # ③ 干净待验池（过验前硬门禁、已写 f_what、未验活）
    rows3 = con.execute("""SELECT bucket, location FROM candidates
        WHERE COALESCE(emails,'')<>'' AND COALESCE(f_what,'')<>''
          AND COALESCE(verified_on,'')=''
          AND COALESCE(bucket,'') IN ('terminal','channel_parked')
          AND TRIM(COALESCE(location,''))<>''
          AND status NOT IN ('rejected','parked_qdd')""").fetchall()
    rows3 = [r for r in rows3 if not is_banned_location(r[1])]
    t3 = sum(1 for r in rows3 if r[0] == "terminal")
    h3 = sum(1 for r in rows3 if r[0] == "channel_parked")
    n3 = t3 + h3
    pct3 = (t3 * 100 // n3) if n3 else 0
    lab3 = ("⚠ 缺 %d 家 → 13:00 优先补快筛" % (40 - n3) if n3 < 40
            else ("正常（40–60 / 3 倍）" if n3 <= 60 else "≥60 充足"))
    print("③ 干净待验池   %3d 家（terminal %d / channel %d）｜目标 40–60，终端占比 %d%%（≥70%%）｜%s"
          % (n3, t3, h3, pct3, lab3))

    # ④ 今日验活产出 + Reoon 余额
    v4 = con.execute("""SELECT verify_status, email_type FROM candidates
                        WHERE verified_on=?""", (today,)).fetchall()
    named_good = sum(1 for s, et in v4 if s in GOOD and (et in ("person", "personal")))
    role4 = sum(1 for s, et in v4 if s == "role_account")
    ca4 = sum(1 for s, et in v4 if s in CATCHALL)
    bad4 = sum(1 for s, et in v4 if s in BAD or s == "no_guess_hit")
    other4 = len(v4) - named_good - role4 - ca4 - bad4
    qtxt = " / ".join("key%d %s" % (i, ("日额%d 即时%d" % (dl, il)) if dl is not None else "余额未查")
                      for i, dl, il in quota_pairs)
    print("④ 今日验活产出   %3d 条（valid/safe 具名 %d / role_account %d / catch_all %d / invalid %d / 其他 %d）"
          % (len(v4), named_good, role4, ca4, bad4, other4))
    print("                Reoon 余额：%s" % qtxt)

    # ⑤ 成品现货库存（三字段齐 + 已验活 + 未出卡）
    rows5 = con.execute("""SELECT bucket, COUNT(*) FROM candidates
        WHERE status NOT IN ('rejected','parked_qdd')
          AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>''
          AND COALESCE(verified_email,'')<>''
          AND verify_status IN ('valid','safe','role_account')
          AND COALESCE(sent_on,'')='' AND COALESCE(delivered_on,'')=''
          AND COALESCE(bucket,'') IN ('terminal','channel_parked')
        GROUP BY 1""").fetchall()
    c5 = {r[0]: r[1] for r in rows5}
    n5 = sum(c5.values())
    ca5 = con.execute("""SELECT COUNT(*) FROM candidates
        WHERE status NOT IN ('rejected','parked_qdd')
          AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>''
          AND COALESCE(verified_email,'')<>'' AND verify_status='catch_all'
          AND COALESCE(sent_on,'')='' AND COALESCE(delivered_on,'')=''
          AND COALESCE(bucket,'')='terminal'
          AND TRIM(COALESCE(location,''))<>''""").fetchone()[0]
    print("⑤ 成品现货库存 %3d 家（terminal %d / channel %d）｜catch_all 终端候补 %d"
          % (n5, c5.get("terminal", 0), c5.get("channel_parked", 0), ca5))

    # ⑥ 今日实际出卡
    rows6 = con.execute("""SELECT verified_email, f_contact, hunter_name FROM candidates
        WHERE delivered_on=? AND status NOT IN ('rejected','parked_qdd')""", (today,)).fetchall()
    mail6 = sum(1 for r in rows6 if (r[0] or "").strip())
    named6 = sum(1 for r in rows6 if (r[1] or "").strip() or (r[2] or "").strip())
    print("⑥ 今日实际出卡   %3d 家（有邮箱 %d / 其中具名决策人 %d）" % (len(rows6), mail6, named6))


def _source_order_sql(con):
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    except Exception:
        cols = set()
    if "source" in cols:
        return "CASE WHEN COALESCE(source,'')='mailbox_redirect' THEN 0 ELSE 1 END"
    return "NULL"


def _source_rank_row(r):
    try:
        return 0 if str(r["source"] or "").strip() == "mailbox_redirect" else 1
    except Exception:
        try:
            return 0 if str(r.get("source") or "").strip() == "mailbox_redirect" else 1
        except Exception:
            return 1


def _phase_a_pool(con, today=None):
    """phase_a 选池：未验过 + unknown 冷却 3 天后允许自动复验 1 次。

    unknown 仍写当日 verified_on（防当天反复死循环）；
    复验落库时 verify_note 追加 [recheck]，之后永不再进 phase_a（最多复验 1 次）。
    """
    cutoff = ((today or date.today()) - timedelta(days=3)).isoformat()
    _src = _source_order_sql(con)
    return con.execute(f"""SELECT * FROM candidates
                          WHERE COALESCE(emails,'')<>''
                          AND COALESCE(f_what,'')<>''   -- 先背调后验证：未背调不花额度
                            AND COALESCE(verify_note,'') NOT LIKE '%[recheck]%'
                            AND (
                                  COALESCE(verified_on,'')=''
                                  OR (verify_status='unknown'
                                      AND COALESCE(verified_on,'')<>''
                                      AND verified_on <= ?)
                            )
                            AND COALESCE(bucket,'') IN ('terminal','channel_parked')
                            AND TRIM(COALESCE(location,''))<>''
                            AND status NOT IN ('rejected','parked_qdd')
                          ORDER BY {_src},
                                   CASE COALESCE(bucket,'')
                                     WHEN 'terminal' THEN 0
                                     WHEN 'channel_parked' THEN 1
                                     ELSE 2 END,
                                   COALESCE(servo_hits,0) DESC""", (cutoff,)).fetchall()


def _upgrade_pool(con):
    """2026-12-21：仅筛非鬼屋、role_account、未交付/未发、未尝试过 [upgrade] 的优质终端。
    必须已有 inferred_dm（由 email_hunt.py --upgrade-role 写好候选）。"""
    rows = con.execute("""
        SELECT * FROM candidates
        WHERE bucket='terminal' AND status NOT IN ('rejected','parked_qdd')
          AND verify_status='role_account'
          AND COALESCE(sent_on,'')=''
          AND COALESCE(delivered_on,'')=''
          AND COALESCE(verify_note,'') NOT LIKE '%[upgrade]%'
          AND COALESCE(inferred_dm,'')<>''
          AND COALESCE(emails,'')<>''
          AND COALESCE(f_what,'')<>''
          AND TRIM(COALESCE(location,''))<>''
    """).fetchall()
    return [r for r in rows if not is_banned_location(r["location"]) and not _is_animatronics(r)]


def phase_upgrade(con, budget):
    """2026-12-21 独立升级闭环：只验证 inferred_dm 候选，safe/valid 命中才替换主邮箱/联系人。
    f_contact 直推候选最多验 16 条（2 人 × 2 域 × 4 格式），网页推导仍最多 4 条。"""
    rows = _upgrade_pool(con)
    rows.sort(key=lambda r: (_source_rank_row(r), phase_a_key(r), -(r["servo_hits"] or 0), r["id"]))
    print(f"【UPGRADE】role_account 决策人升级：{len(rows)} 条候选\n")
    for r in rows:
        if NET_STATE["open"]:
            break
        if pick_key() is None:
            print("  ⛔ 无可用 key（本轮已失效或额度耗尽），停止 upgrade")
            break
        try:
            dm = json.loads(r["inferred_dm"] or "{}")
        except Exception:
            dm = {}
        cands = [x.strip().lower() for x in (dm.get("emails") or []) if x]
        if dm.get("email"):
            e0 = str(dm["email"]).strip().lower()
            if e0 and e0 not in cands:
                cands.insert(0, e0)
        cap = 16 if dm.get("source") in ("f_contact", "hunter_name") else 4
        cands = list(dict.fromkeys(cands))[:cap]
        if not cands:
            continue

        def _try_round():
            log, best, best_status = [], "", ""
            for a in cands:
                try:
                    st, _ = verify(a, budget)
                except Budget:
                    raise
                log.append(f"{a}={st}")
                if st in GOOD:
                    best, best_status = a, st
                    break
            return log, best, best_status

        try:
            log, best, best_status = _try_round()
        except Budget:
            print("  ⛔ 额度用完，结束 upgrade")
            con.commit()
            return
        # 全部瞬时网络失败：延迟补验 1 次，不写 [upgrade]，避免误封
        _states = [x.split("=", 1)[-1] for x in log]
        if best_status not in GOOD and _states and all(s in ("error", "http_error") for s in _states):
            if _net_record_failure():
                break
            time.sleep(5)
            try:
                log, best, best_status = _try_round()
            except Budget:
                print("  ⛔ 额度用完，结束 upgrade")
                con.commit()
                return
            _states = [x.split("=", 1)[-1] for x in log]
        if best_status in GOOD and best:
            _net_record_success()
            note = (" / ".join(log)[:170] + " [upgrade]").strip()
            rec(con, r["id"], best_status, best, note)
            promote_inferred_dm(con, r["id"], best, best_status)
            print(f"  ✅ {r['name'][:22]:<24}{(r['domain'] or '')[:24]:<26}{best_status:<12}{best}")
        elif _states and all(s in ("error", "http_error") for s in _states):
            # 瞬时失败不写 [upgrade]；留给下次
            print(f"  ? {r['name'][:22]:<24}{(r['domain'] or '')[:24]:<26}{' / '.join(log)[:60]}（瞬时失败，下次重试）")
        else:
            # 不修改原 role_account @public 邮箱；只落 [upgrade] 防止重复烧额度
            con.execute("""UPDATE candidates SET
                           verify_note=COALESCE(verify_note,'')||? WHERE id=?""",
                        (" [upgrade]" if "[upgrade]" not in (r["verify_note"] or "") else "",
                         r["id"]))
            con.commit()
            print(f"  ✗ {r['name'][:22]:<24}{(r['domain'] or '')[:24]:<26}{' / '.join(log)[:60]}")

def phase_a(con, budget, only_ids=None, _allow_retry=True):
    # 防重验：已验过的（verified_on 非空）不再花额度；
    # 例外：unknown 满 3 天且未带 [recheck] 的可复验 1 次（见 _phase_a_pool）
    # 终端优先：terminal > channel_parked > unknown，同档内按舵机信号
    # 2026-12-17 验前硬门禁：只允许 terminal / channel_parked（禁 unknown 花额度）、
    # location 非空且不在硬拦截国、status 非 rejected / parked_qdd
    if only_ids is not None:
        ids = list(dict.fromkeys(only_ids))
        rows = con.execute("SELECT * FROM candidates WHERE id IN (%s)" % ",".join("?" * len(ids)), ids).fetchall() if ids else []
    else:
        rows = _phase_a_pool(con)
    rows = [r for r in rows if not is_banned_location(r["location"])]
    # 2026-12-17：按含金量与时机插队（有具名/推导人 + 明确时机 > 欧美高单价区 > 沉底缓冲垫）
    rows.sort(key=lambda r: (_source_rank_row(r), phase_a_key(r), -(r["servo_hits"] or 0), r["id"]))
    print(f"【A】验证已抓到的邮箱：{len(rows)} 条候选\n")
    retry_ids = []
    for r in rows:
        if NET_STATE["open"]:
            print("  ⛔ 网络熔断中，停止本批")
            break
        if pick_key() is None:
            print("  ⛔ 无可用 key（本轮已失效或额度耗尽），停止本批")
            break
        # 2026-12-18：把实名证据（hunter_email / inferred_dm）传给 rank_emails 排第 0 位
        _named = []
        for _k in ("hunter_email", "hunter_email2"):
            try:
                _v = r[_k]
            except Exception:
                _v = ""
            if _v:
                _named.append(_v)
        try:
            if r["inferred_dm"]:
                _idm0 = json.loads(r["inferred_dm"])
                _named += [x.strip().lower() for x in (_idm0.get("emails") or []) if x]
                if _idm0.get("email"):
                    _named.append(str(_idm0["email"]).strip().lower())
        except Exception:
            pass
        addrs = rank_emails([a.strip() for a in r["emails"].split(",") if a.strip()], named=_named)
        if not addrs:
            continue
        # 2026-12-17：inferred_dm 的候选（最多 3 格式）按序先验，全不中再回退第 1 个公开邮箱
        inf_list = []
        try:
            if r["inferred_dm"]:
                _idm = json.loads(r["inferred_dm"])
                inf_list = [x.strip().lower() for x in (_idm.get("emails") or []) if x]
                if not inf_list and _idm.get("email"):
                    inf_list = [str(_idm["email"]).strip().lower()]
        except Exception:
            inf_list = []
        if inf_list:
            ordered = []
            for e in inf_list:
                if e not in ordered:
                    ordered.append(e)
            for a in addrs:               # 回退公共邮箱（只取 1 个，非推导候选）
                if a.lower() not in inf_list:
                    ordered.append(a)
                    break
            try_addrs, n_inf = ordered, len(inf_list)
        else:
            try_addrs, n_inf = addrs[:2], 0
        best, best_status, log = "", "", []
        for idx, a in enumerate(try_addrs):
            try:
                st, d = verify(a, budget)
            except Budget:
                print("  ⛔ 额度用完，停止")
                return
            log.append(f"{a}={st}")
            if st in GOOD:
                best, best_status = a, st
                break                 # 命中 valid/safe 立刻停手
            if st in BAD or st == "no_guess_hit":
                if n_inf and idx < n_inf:
                    continue          # 推导候选全不中 → 继续下一个 / 回退公共邮箱
                if not n_inf and idx == 0:
                    continue          # 老口径：仅第 1 个 invalid 才顺延验第 2 个
                break                 # 第 2 个也坏 → 停手
            # role_account / unknown / catch_all / error：不当命中，立即停手（不烧额度）
            best, best_status = a, st
            break
        st_final = best_status or (log[-1].split("=")[-1] if log else "unknown")
        _transient = st_final in ("error", "http_error")
        rec(con, r["id"], st_final, best, " / ".join(log)[:180], verified=not _transient)
        if _transient:
            retry_ids.append(r["id"])
            if _net_record_failure():
                break
        else:
            _net_record_success()
        if best_status in GOOD and best:
            promote_inferred_dm(con, r["id"], best, best_status)
        mark = "✅" if best_status in GOOD else ("◐" if best_status in ROLE else "✗")
        print(f"  {mark} {r['name'][:22]:<24}{(r['domain'] or '')[:24]:<26}{st_final:<14}{' / '.join(log)[:60]}")

    if _allow_retry and retry_ids and not NET_STATE["open"]:
        time.sleep(5)
        ids = list(dict.fromkeys(retry_ids))
        print(f"  ↻ 瞬时失败延迟补验 {len(ids)} 家（不写 [recheck]）")
        phase_a(con, budget, only_ids=ids, _allow_retry=False)


def phase_b(con, budget):
    rows = con.execute("""SELECT * FROM candidates
                          WHERE domain<>'' AND COALESCE(emails,'')=''
                          AND COALESCE(f_what,'')<>''   -- 先背调后验证
                            AND COALESCE(verified_on,'')=''
                            AND COALESCE(bucket,'') IN ('terminal','channel_parked')
                            AND TRIM(COALESCE(location,''))<>''
                            AND status NOT IN ('rejected','parked_qdd')
                          ORDER BY CASE COALESCE(bucket,'')
                                     WHEN 'terminal' THEN 0
                                     WHEN 'channel_parked' THEN 1
                                     ELSE 2 END,
                                   COALESCE(servo_hits,0) DESC""").fetchall()
    per = 1 + len(GUESSES)
    print(f"【B】无邮箱域名，猜 + 验：{len(rows)} 个域"
          f"（每域上限 {per} 条 = 1 对照 + {len(GUESSES)} 前缀；"
          f"预计消耗 ≤{len(rows) * per}）\n")
    for r in rows:
        if NET_STATE["open"] or pick_key() is None:
            print("  ⛔ 网络熔断/无可用 key，停止 phase B")
            break
        if is_banned_location(r["location"]):
            continue
        dom = (r["domain"] or "").replace("https://", "").replace("http://", "").strip("/")
        if not dom or "." not in dom:
            continue
        if dom.lower() in FREE_MAIL:
            continue
        # ① 随机串对照
        try:
            st, _ = verify(rnd(dom), budget)
        except Budget:
            print("  ⛔ 额度用完，停止")
            return
        if st in GOOD or st in ROLE or st in CATCHALL:
            rec(con, r["id"], "catch_all", "",
                f"随机串对照返回 {st} → 该域 catch-all，猜测无意义")
            print(f"  ⊘ {r['name'][:22]:<24}{dom[:26]:<28}catch-all（随机串也 {st}），跳过")
            continue
        if st in ("error", "http_error", "unknown"):
            # 对照探针本身没结论 → 不猜、不落 verified_on（下次重试）
            print(f"  ? {r['name'][:22]:<24}{dom[:26]:<28}对照返回 {st}，跳过该域")
            continue
        # ② 猜
        found, flog = "", [f"对照={st}"]
        for g in GUESSES:
            addr = f"{g}@{dom}"
            try:
                st2, _ = verify(addr, budget)
            except Budget:
                print("  ⛔ 额度用完，停止")
                return
            flog.append(f"{g}={st2}")
            if st2 in GOOD or st2 in ROLE:
                found = addr
                break
        if found:
            rec(con, r["id"], "valid" if flog[-1].split("=")[1] in GOOD else "role_account",
                found, " / ".join(flog)[:180])
            print(f"  ✅ {r['name'][:22]:<24}{dom[:26]:<28}{found}")
        else:
            # 2026-12-18：猜前缀全部返回瞬时状态（error/http_error/unknown）→ 不落 no_guess_hit，
            # 避免写 verified_on 把域永久封死；本轮跳过、下次再试
            _g_states = [x.split("=", 1)[1] for x in flog[1:] if "=" in x]
            if _g_states and all(x in ("error", "http_error", "unknown") for x in _g_states):
                print(f"  ? {r['name'][:22]:<24}{dom[:26]:<28}猜测全为瞬时状态，跳过不落 verified_on")
                continue
            rec(con, r["id"], "no_guess_hit", "", " / ".join(flog)[:180])
            print(f"  ✗ {r['name'][:22]:<24}{dom[:26]:<28}{len(GUESSES)} 个常见前缀都没命中")


def effective_budget(daily, instant=0, allow_instant=False, reserve_daily=0, budget=0):
    """P1 影子库支持：全 Key 合计日额扣除底仓后的有效上限；--daily-only 时绝不并入 instant。"""
    daily_avail = max(0, int(daily or 0) - max(0, int(reserve_daily or 0)))
    cap = daily_avail + (max(0, int(instant or 0)) if allow_instant else 0)
    b = int(budget or 0)
    return min(b, cap) if b > 0 else cap


def report(con):
    print("=== 验证结果汇总 ===")
    for r in con.execute("""SELECT COALESCE(verify_status,'未验') s, COUNT(*) n
                            FROM candidates WHERE status NOT IN ('rejected','parked_qdd')
                            GROUP BY s ORDER BY n DESC"""):
        print(f"  {r['s']:<20}{r['n']}")
    print("\n=== 可用地址（valid / safe / role_account）===")
    for r in con.execute("""SELECT name,domain,verified_email,verify_status,servo_hits
                            FROM candidates
                            WHERE verify_status IN ('valid','safe','role_account')
                            ORDER BY servo_hits DESC"""):
        print(f"  {r['name'][:24]:<26}{(r['verified_email'] or '')[:34]:<36}"
              f"{r['verify_status']:<14}舵机词{r['servo_hits']}")
    funnel_board(con)


def _gap_mode_cfg(mode_name=None):
    """只读加载 mode.json 的某档配置（不写文件）。读取失败不静默用默认配额。"""
    try:
        d = json.loads((Path(__file__).resolve().parent / "mode.json").read_text(encoding="utf-8"))
    except Exception as e:
        print(f"⚠ mode.json 读取失败（{type(e).__name__}: {e}），缺口估算将使用内置默认配额",
              file=sys.stderr)
        return (mode_name or "fill"), {}
    name = mode_name or d.get("active_mode") or "fill"
    modes = d.get("modes") or {}
    if name not in modes:
        print(f"⚠ mode.json 没有档位 {name!r}，缺口估算将使用内置默认配额", file=sys.stderr)
        return name, {}
    return name, (modes.get(name) or {})


def _gap_preferred_email(r):
    """只读取该候选的一个最高可信公开地址（rank_emails 同口径，不猜、不验）。"""
    addrs = [a.strip() for a in (r["emails"] or "").split(",") if a.strip()]
    named = []
    for _k in ("hunter_email", "hunter_email2"):
        try:
            _v = r[_k]
        except Exception:
            _v = ""
        if _v:
            named.append(_v)
    try:
        if r["inferred_dm"]:
            _idm = json.loads(r["inferred_dm"])
            named += [x.strip().lower() for x in (_idm.get("emails") or []) if x]
            if _idm.get("email"):
                named.append(str(_idm["email"]).strip().lower())
    except Exception:
        pass
    ranked = rank_emails(addrs, named=named)
    return ranked[0] if ranked else ""


def recent_no_gain_rounds(con):
    """只读观察最近最多 2 个有验证流水的本地日：若都验过但无新增可出卡记录 → 返回 2。"""
    try:
        tables = {x[0] for x in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "usage_log" not in tables:
            return 0
        cols = {x[1] for x in con.execute("PRAGMA table_info(usage_log)")}
        day_col = "day" if "day" in cols else ("ts" if "ts" in cols else "")
        if not day_col:
            return 0
        days = [str(r[0])[:10] for r in con.execute(
            f"SELECT DISTINCT substr({day_col},1,10) d FROM usage_log "
            f"WHERE {day_col} IS NOT NULL AND TRIM({day_col})<>'' ORDER BY d DESC LIMIT 2")]
        if len(days) < 2:
            return 0
        no_gain = 0
        for d in days:
            try:
                n = con.execute("""
                    SELECT COUNT(*) FROM candidates
                    WHERE verified_on=?
                      AND verify_status IN ('valid','safe','role_account')
                      AND COALESCE(emails,'')<>'' AND COALESCE(domain,'')<>''
                      AND COALESCE(bucket,'') IN ('terminal','channel_parked')
                      AND status NOT IN ('rejected','parked_qdd')
                      AND COALESCE(sent_on,'')='' AND COALESCE(delivered_on,'')=''
                """, (d,)).fetchone()[0]
            except Exception as e:
                print(f"⚠ recent_no_gain 查询失败（{type(e).__name__}: {e}），按 0 处理",
                      file=sys.stderr)
                n = 0
            if n == 0:
                no_gain += 1
        return 2 if no_gain >= 2 else (1 if no_gain == 1 else 0)
    except Exception as e:
        print(f"⚠ recent_no_gain 读取失败（{type(e).__name__}: {e}），按无历史处理",
              file=sys.stderr)
        return 0


def gap_verify_plan(con, mode_name=None, mode_cfg=None, inventory=None, sim=None,
                    daily=0, instant=0, ok=True, reserve_daily=0,
                    max_domains=5, today=None, prior_no_gain=None):
    """P2 主轨缺口验证建议（默认 observe 只读，不调用 verify / 不写库 / 不猜邮）。

    返回 dict：policy/observe/gap 方向与缺口、优先候选（最多 max_domains 个主域，
    每域一个公开地址）、request_cap、stop_reason / stop_detail。
    """
    if con.row_factory is None:
        con.row_factory = sqlite3.Row
    md = 5 if max_domains is None else int(max_domains)
    if md < 0:
        raise ValueError("max_domains 不能为负数")
    if mode_cfg is None:
        mode_name, mode_cfg = _gap_mode_cfg(mode_name)
    mode_name = mode_name or "fill"
    try:
        import daily_card as _dc
    except Exception as e:  # pragma: no cover
        return {"policy": "observe", "observe": True, "mode": mode_name,
                "gap": {}, "candidates": [], "request_cap": 0,
                "stop_reason": "inventory_unavailable",
                "stop_detail": "库存函数不可用：%s" % type(e).__name__}
    card_cfg = mode_cfg.get("card", {}) if isinstance(mode_cfg, dict) else {}
    if inventory is None:
        inventory = _dc.eligible_inventory(con, min_score=0, card_date=today)
    if sim is None:
        sim = _dc.simulate_delivery_days(inventory, card_cfg, 5)
    non_anim_gap = max(0, int(sim.get("non_anim_gap_5d", 0) or 0))
    full_days = int(sim.get("full_days", 0) or 0)
    gap = {
        "direction": "terminal_non_anim" if non_anim_gap else "",
        "non_anim_gap_5d": non_anim_gap,
        "full_days": full_days,
        "inventory": inventory,
        "simulated": sim,
    }
    base = {
        "policy": "observe", "observe": True, "auto_verify": False,
        "mode": mode_name, "gap": gap, "candidates": [],
        "max_domains": md, "request_cap": 0,
        "daily": int(daily or 0), "reserve_daily": int(reserve_daily or 0),
        "observe_only": True, "allow_instant": False, "allow_guess": False,
        "stop_reason": "", "stop_detail": "",
        "prior_no_gain": int(prior_no_gain or 0),
    }
    if non_anim_gap <= 0:
        base.update(stop_reason="inventory_sufficient",
                    stop_detail="当前配额下未来 5 批无常规非特效终端缺口，停止追验")
        return base

    rows = []
    try:
        rows = list(_phase_a_pool(con, today=today))
    except Exception:
        rows = []
    try:
        from doms import root_domain as _root_domain
    except Exception:
        def _root_domain(d):
            d = (d or "").lower().strip().strip(".")
            return ".".join(d.split(".")[-2:]) if d else ""
    blocked_emails, blocked_domains = set(), set()
    try:
        _btables = {x[0] for x in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "unsubscribe_blacklist" in _btables:
            for _br in con.execute(
                    "SELECT COALESCE(email,''), COALESCE(root_domain,'') "
                    "FROM unsubscribe_blacklist"):
                if (_br[0] or "").strip():
                    blocked_emails.add(_br[0].strip().lower())
                if (_br[1] or "").strip():
                    blocked_domains.add(_br[1].strip().lower())
    except Exception:
        pass
    filtered = []
    for r in rows:
        try:
            if is_banned_location(r["location"] or ""):
                continue
            if (r["bucket"] or "") != "terminal":
                continue
            if _is_animatronics(r):
                continue
            if (r["verify_status"] or "") == "catch_all":
                continue
            if not (r["emails"] or "").strip():
                continue
            _emails_l = [x.strip().lower() for x in (r["emails"] or "").split(",") if x.strip()]
            _roots_l = {(str(r["root_domain"] or r["domain"] or "")).strip().lower()}
            if any(x in blocked_emails for x in _emails_l):
                continue
            if _roots_l & blocked_domains:
                continue
        except Exception:
            continue
        filtered.append(r)
    filtered.sort(key=lambda r: (_source_rank_row(r), phase_a_key(r),
                                 -(r["servo_hits"] or 0), r["id"]))
    seen_domains, picked = set(), []
    for r in filtered:
        if len(picked) >= md:
            break
        dom = _root_domain(r["root_domain"] or r["domain"] or "")
        if not dom or dom in seen_domains:
            continue
        email = _gap_preferred_email(r)
        if not email:
            continue
        seen_domains.add(dom)
        picked.append({
            "candidate_id": r["id"],
            "domain": r["domain"],
            "root_domain": dom,
            "name": r["name"],
            "bucket": r["bucket"],
            "location": r["location"],
            "servo_hits": int(r["servo_hits"] or 0),
            "priority_email": email,
            "reason": "补常规非特效终端缺口（5 批缺 %d 家）" % non_anim_gap,
        })
    base["candidates"] = picked
    base["gap"]["qualified_candidates_total"] = len(picked)
    if not picked:
        base.update(stop_reason="no_qualified_candidates",
                    stop_detail="缺口明确但无合格待验候选（需补采/补背调，不猜邮）")
        return base
    if prior_no_gain is None:
        prior_no_gain = recent_no_gain_rounds(con)
        base["prior_no_gain"] = prior_no_gain
    if int(prior_no_gain or 0) >= 2:
        base.update(stop_reason="two_rounds_no_gain",
                    stop_detail="连续两轮验证无新增可出卡记录，暂停追验等待人工排查")
        return base
    if not ok:
        base.update(stop_reason="quota_unreadable",
                    stop_detail="余额不可读，不发起验证；仅保留只读建议")
        return base
    remaining = effective_budget(daily, instant, False, reserve_daily, 0)
    base["remaining_budget"] = remaining
    if remaining <= 0:
        base.update(stop_reason="budget_unavailable",
                    stop_detail="可用日额扣除保留量后为 0，不发送验证请求")
        return base
    cap = min(md, remaining, len(picked))
    base["candidates"] = picked[:cap]
    base["request_cap"] = cap
    base.update(stop_reason="observe_only",
                stop_detail="observe 只读建议（最多 %d 个主域/请求）；未自动送验、不动 instant、不猜邮，待人工确认" % cap)
    return base


def format_gap_hint(g):
    """把 gap_verify_plan 压成一行，供 plan.py 第④行展示。"""
    if not g:
        return ""
    gap = g.get("gap") or {}
    n_gap = int(gap.get("non_anim_gap_5d", 0) or 0)
    cands = g.get("candidates") or []
    ctxt = "、".join("#%s %s" % (c.get("candidate_id"), c.get("domain")) for c in cands[:5]) or "无"
    return ("验证缺口建议(observe)：非特效终端缺口 %d 家｜优先候选 %s"
            "｜request_cap=%d｜停止原因=%s（%s）"
            % (n_gap, ctxt, int(g.get("request_cap", 0) or 0),
               g.get("stop_reason") or "unknown", g.get("stop_detail") or ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["a", "b", "all"], default="a",
                    help="默认只跑 a（验已抓到的公开邮箱）；b 是猜前缀，需显式开启")
    ap.add_argument("--budget", type=int, default=0,
                    help="0=自动吃满所有 key 汇总的当日免费额度（双 key 即 40）；"
                         ">0 则取 min(此值, 当日额度)")
    ap.add_argument("--allow-instant", action="store_true",
                    help="允许动用一次性 instant 余额（默认绝不动）")
    ap.add_argument("--guess", action="store_true",
                    help="开启 phase_b 猜前缀（评估结论：默认关闭，纯表单域不再猜）")
    ap.add_argument("--full", action="store_true",
                    help="猜满 4 个前缀（默认只猜 info/sales，省额度）")
    ap.add_argument("--upgrade-role", action="store_true",
                    help="2026-12-21 独立流程：只对 role_account + inferred_dm 的终端验证升级候选")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--gap-suggest", "--suggest-gap", "--observe-gap", dest="gap_suggest",
                    action="store_true",
                    help="P2 observe 只读：按库存缺口输出优先验证候选与停止原因（不发送验证/不猜邮/不动 instant）")
    ap.add_argument("--max-domains", type=int, default=5,
                    help="配合 --gap-suggest：最多建议的主域数（默认 5）")
    ap.add_argument("--db", default=None, help="指定 SQLite 库路径（默认主库 02-线索/leads.db）")
    ap.add_argument("--reserve-daily", type=int, default=0,
                    help="保留全 Key 合计 N 条日额底仓，cap=max(0,daily-N)；低于/等于底仓直接 0 消耗退出")
    ap.add_argument("--daily-only", action="store_true",
                    help="硬锁只用免费日额（与 --allow-instant 互斥）")
    a = ap.parse_args()
    if a.daily_only and a.allow_instant:
        ap.error("--daily-only 与 --allow-instant 互斥，不能同时使用")
    if a.reserve_daily < 0:
        ap.error("--reserve-daily 不能为负数")
    if a.max_domains < 0:
        ap.error("--max-domains 不能为负数")

    global DB
    if a.db is not None:
        if not str(a.db).strip():
            ap.error("--db 不能为空路径")
        DB = Path(a.db)
    if a.gap_suggest:
        if not DB.exists():
            print(f"❌ 数据库不存在：{DB}")
            return 2
        con_g = sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True)
        con_g.row_factory = sqlite3.Row
        try:
            daily_g, instant_g, ok_g = quota()
            g = gap_verify_plan(
                con_g, daily=daily_g, instant=instant_g, ok=ok_g,
                reserve_daily=a.reserve_daily, max_domains=a.max_domains)
            print("【验证缺口建议 · observe 只读模式】")
            print(format_gap_hint(g))
            for c in g.get("candidates") or []:
                print("  #%s %-28s %-22s 优先地址 %-34s %s"
                      % (c.get("candidate_id"), (c.get("name") or "")[:26],
                         c.get("domain") or "", c.get("priority_email") or "",
                         c.get("reason") or ""))
            print("policy=%s  auto_verify=%s  allow_instant=%s  allow_guess=%s"
                  % (g.get("policy"), g.get("auto_verify"),
                     g.get("allow_instant"), g.get("allow_guess")))
            if g.get("request_cap", 0) > 0:
                print("（仅建议：人工确认后可用 --phase a --budget %d，默认未执行）"
                      % int(g.get("request_cap") or 0))
        finally:
            con_g.close()
        return 0
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    ensure(con)
    reset_runtime_state()

    if a.report:
        report(con)
        con.close()
        return

    # 日额度硬熔断：免费额度每天重置，绝不拿 instant 垫日常
    daily, instant, ok = quota()
    if not ok:
        print("  ⚠ 有 key 余额查询失败，已按 0 条处理并跳过该 key")
    if a.allow_instant:
        # 把一次性额度并入各 key 的可用池，否则 pick_key() 只看 DAILY_LEFT 会立刻判"额度用完"
        for k in KEYS:
            DAILY_LEFT[k] = DAILY_LEFT.get(k, 0) + INSTANT_LEFT.get(k, 0)
    budget = effective_budget(daily, instant, a.allow_instant, a.reserve_daily, a.budget)
    print(f"Reoon 余额：今日免费剩 {daily}，instant 剩 {instant}"
          f"{'（--allow-instant 已允许动用）' if a.allow_instant else '（不会动用）'}")
    if a.reserve_daily:
        print(f"  （--reserve-daily {a.reserve_daily}：日额安全底仓保留，cap=max(0,{daily}-{a.reserve_daily})）")
    print(f"本次预算：{budget} 条\n")
    if budget <= 0:
        print("⛔ 今日免费额度已用完，明天再跑（不消耗 instant）")
        report(con)
        con.close()
        return

    try:
        if a.upgrade_role:
            phase_upgrade(con, budget)
        else:
            if a.phase in ("a", "all"):
                phase_a(con, budget)
            if a.guess:
                global GUESSES
                if a.full:
                    GUESSES = GUESSES_FULL
                    print("（--full：猜满 4 个前缀）")
                phase_b(con, budget)
            elif a.phase in ("b", "all"):
                print("⊘ phase_b（猜前缀）默认关闭；需要时加 --guess")
    except KeyboardInterrupt:
        print("\n中断")
    con.commit()
    print(f"\n本次消耗额度：约 {used} 条")
    report(con)
    con.close()


if __name__ == "__main__":
    main()
