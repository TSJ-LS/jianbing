"""二阶段 · 开发信路由（确定性 5 级硬路由，10/10 全出信，不留人工拦截分支）

用法：
    python tools/outreach_route.py --date 2026-12-15
    python tools/outreach_route.py --date 2026-12-15 --json-only

输出：02-线索/_outreach_todo_YYYYMMDD.json

规则（2026-12-15 取消 manual_queue；2026-12-16 加公关指路转发分支）：
  bucket == channel_parked                      → channel 渠道商
  bucket 不是 terminal/channel_parked（含 unknown）或 location 为空 → 阻断（先定性再出信，2026-12-16）
  其余（bucket=terminal）按真实职位分：
    工程/研发/机械/设计/制作                    → mfr_eng 制造商-工程
    采购/供应链/Purchasing/Sourcing/Buyer       → mfr_buy 制造商-采购
    公关/媒体（press / PR / media relations /
      communications / spokesperson）            → pr_redirect 公关指路转发版（78 词）
    CEO/Founder/MD 且 company_size >= 51        → mfr_ceo_large 制造商-CEO(中大)
    其余所有情况（含规模未知 / 通用 info@）      → mfr_pragmatic 制造商-务实定制版

注意：绝不估算 company_size —— 查不到就留空，不许猜人数。
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from risk_guard import risk_hits

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
OUT_DIR = ROOT / "02-线索"

# ── 职位词表（按顺序裁决，命中即停）──────────────────────────────────
RE_ENG = re.compile(
    r"\bengineer|engineering|cto\b|chief technology|\br&d\b|"
    r"mechanical|production|fabricat|"
    r"(?:mechanical|industrial|product|structural|hardware)\s+design|design\s+engineer|"
    r"technical|\btech\b|"
    r"研发|技术|机械|制作|结构|设计|工程",
    re.I)
RE_BUY = re.compile(
    r"purchas|procure|sourcing|buyer|\bbuy\b|supply\s*chain|supplier|"
    r"import|logistic|采购|供应链|采买",
    re.I)
RE_EXEC = re.compile(
    r"\bceo\b|chief executive|founder|co-founder|(?<!product\s)(?<!account\s)\bowner\b|"
    r"managing director|\bmd\b|(?<!vice\s)president|"
    r"\bprincipal\b(?!\s+(?:engineer|scientist|architect|consultant|developer))|"
    r"general manager|董事|创始人|总裁",
    re.I)
RE_PR = re.compile(
    r"\bpress\b|public\s+relations|\bpr\b|media\s+relations|communications|"
    r"spokesperson|公关|媒体", re.I)

# 视角 → (中文标签, 角度, 字数上限)
PERSONA = {
    "channel":       ("渠道商",           "margin_and_range",    100),
    "mfr_eng":       ("制造商-工程",       "technical_fit",       100),
    "mfr_buy":       ("制造商-采购",       "supply_reliability",  100),
    "mfr_ceo_large": ("制造商-CEO(中大)",  "strategic_capacity",   75),
    "mfr_pragmatic": ("制造商-务实定制版",  "practical_custom",    100),
    "pr_redirect":   ("公关指路转发版",     "pr_referral",          78),
}

ROLE_LOCAL = re.compile(
    r"^(anfrage|pedidos|obchod|sklep|biuro|kontakt|infodesk|info|sales|service|support|contact|hello|admin|office|enquiry|"
    r"enquiries|openarm|team|mail|marketing|hr|careers?|orders|compras|billing|accounts|purchasing|procurement|"
    r"customercare|customer[-_.]?service|shop|store|help|reception|frontdesk|export|warranty|returns)", re.I)
FREEMAIL = ("gmail.com", "googlemail.com", "yahoo.com", "hotmail.com",
            "outlook.com", "live.com", "aol.com", "icloud.com", "qq.com",
            "163.com", "126.com")


def parse_size(company_size):
    """'1-10' → (1,10)；'51+' → (51,99999)；'未知'/'' → None（不猜）"""
    if not company_size:
        return None
    t = str(company_size).strip().lower().replace("人", "").strip()
    m = re.match(r"^(\d+)\s*[-~–—]\s*(\d+)$", t)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.match(r"^(\d+)\s*\+$", t)
    if m:
        return int(m.group(1)), 99999
    m = re.match(r"^(\d+)$", t)
    if m:
        return int(m.group(1)), int(m.group(1))
    return None


def is_generic_email(email):
    email = (email or "").strip().lower()
    if "@" not in email:
        return True
    local, _, dom = email.partition("@")
    return bool(ROLE_LOCAL.match(local)) or dom in FREEMAIL


def salutation_for(mail, orig_name=""):
    """v3.4：通用箱一律 team 称呼，原联系人留 known_dm_name；个人直邮才用 person。"""
    generic = is_generic_email(mail)
    orig = (orig_name or "").strip()
    return {
        "salutation_mode": "team" if generic else "person",
        "recipient_name": "" if generic else orig,
        "known_dm_name": orig if generic else "",
    }


def route_one(bucket, position, company_size):
    """返回 (route_persona, reason)。bucket 未定性（unknown/空）直接报错，不再默认终端。"""
    bucket = (bucket or "").strip()
    position = (position or "").strip()
    if bucket not in ("terminal", "channel_parked"):
        raise ValueError("bucket=%r 未定性：先判 terminal/channel_parked 再路由" % bucket)

    # ① 渠道商：先判
    if bucket == "channel_parked":
        return "channel", "bucket=channel_parked"

    # ② 工程 / 研发 / 机械 / 制作 / 设计
    if position and RE_ENG.search(position):
        return "mfr_eng", "职位命中工程族「%s」" % position

    # ③ 采购 / 供应链
    if position and RE_BUY.search(position):
        return "mfr_buy", "职位命中采购族「%s」" % position

    # ③b 公关 / 媒体联络 → 指路转发版（优先于务实定制兜底；别给公关发规格表）
    #   「Internal Communications」「Telecommunications」属内部/电信职能，不算公关
    if position and RE_PR.search(position) and not re.search(r"\binternal\b|telecom", position, re.I):
        return "pr_redirect", "职位命中公关/媒体族「%s」" % position

    # ④ CEO / Founder / MD 且真实查出规模 >= 51
    if position and RE_EXEC.search(position):
        rng = parse_size(company_size)
        if rng and rng[0] >= 51:               # 用下限：只有确定 >=51 才算中大（"5+" 不算）
            return "mfr_ceo_large", "高管位「%s」+ 规模 %s（51+）" % (position, company_size)

    # ⑤ 其余全部 → 制造商-务实定制版
    if not position:
        why = "无职位"
    elif RE_EXEC.search(position):
        rng = parse_size(company_size)
        why = (("高管位但规模未知（%s）" % (company_size or "空")) if rng is None
               else "高管位但规模下限<51（%s）" % company_size)
    else:
        why = "职位不属工程/采购/高管族「%s」" % position
    return "mfr_pragmatic", "务实定制版（%s）" % why


def ensure_schema(con):
    con.executescript("""
    CREATE TABLE IF NOT EXISTS outreach_drafts (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      candidate_id INTEGER,
      root_domain TEXT,
      recipient_email TEXT,
      route_persona TEXT,
      angle TEXT,
      hook_source TEXT,
      subject TEXT,
      body TEXT,
      qa_passed INTEGER DEFAULT 0,
      qa_errors TEXT DEFAULT '',
      card_date TEXT,
      imap_pushed_on TEXT,
      status TEXT DEFAULT 'draft',
      created_at TEXT DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(candidate_id, recipient_email)
    );
    CREATE TABLE IF NOT EXISTS unsubscribe_blacklist (
      email TEXT UNIQUE,
      root_domain TEXT,
      added_on TEXT,
      reason TEXT
    );
    """)
    con.commit()


def _card_rows(card_date):
    """读当日客户卡（销售看到的那份），返回 [(公司, 邮箱, 优先级, 网站, 国家)]"""
    p = OUT_DIR / ("客户卡-%s.xlsx" % card_date)
    if not p.exists():
        return None
    from openpyxl import load_workbook
    wb = load_workbook(p, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    hi = next((i for i, r in enumerate(rows)
               if r and any(isinstance(c, str) and c.strip() == "公司" for c in r if c)), None)
    if hi is None:
        wb.close()
        return None
    hdr = [str(c).strip() if c else "" for c in rows[hi]]
    ci = {n: hdr.index(n) for n in hdr if n}
    out = []
    for r in rows[hi + 1:]:
        if not any(c not in (None, "") for c in r):
            continue
        g = lambda k: (r[ci[k]] if k in ci and ci[k] < len(r) else None)
        mail = str(g("邮箱") or "")
        m = re.search(r"[\w.+-]+@[\w.-]+", mail)
        out.append((str(g("公司") or "").strip(),
                    m.group(0) if m else "",
                    str(g("优先级") or "").strip(),
                    str(g("网站") or "").strip(),
                    str(g("国家") or "").strip()))
    wb.close()
    return out


def load_targets(con, card_date):
    """当日出卡公司：优先读当日 xlsx；没有则回落 delivered_on"""
    rows = _card_rows(card_date)
    items = []
    if rows:                                    # 空表也要回落 DB（xlsx 存在但没数据行）
        for name, mail, prio, site, country in rows:
            r = None
            if mail:
                r = con.execute("SELECT * FROM candidates WHERE LOWER(verified_email)=LOWER(?)",
                                (mail,)).fetchone()
            if r is None and name:
                r = con.execute("SELECT * FROM candidates WHERE LOWER(name)=LOWER(?)",
                                (name,)).fetchone()
            items.append({"row": r, "card_name": name, "card_mail": mail,
                          "prio": prio, "site": site, "card_country": country})
    else:
        for r in con.execute("""SELECT * FROM candidates
                WHERE delivered_on LIKE ? ORDER BY prio_override, id""",
                             (card_date + "%",)):
            items.append({"row": r, "card_name": r["name"],
                          "card_mail": r["verified_email"] or "", "prio": "",
                          "site": r["domain"] or "", "card_country": ""})
    return items, ("xlsx" if rows else "db")


# ── 2026-12-18：允许 SKU 缩圈 + 转介 CTA 标记（从 Prompt 搬进代码）────────────
REFERRAL_LOCAL = {"marketing", "press", "pr", "formazione", "formation", "formacion", "training"}


def load_products():
    """读取站点产品目录（PRODUCTS_JSON 优先，其次 ../ds-servo-site/data/products.json）。
    文件缺失/损坏时优雅降级返回 []，不抛错。"""
    cands = []
    env = (os.environ.get("PRODUCTS_JSON") or "").strip()
    if env:
        p = Path(env).expanduser()
        cands.append(p if p.is_absolute() else ROOT / p)
    cands.append(ROOT.parent / "ds-servo-site" / "data" / "products.json")
    cands.append(ROOT / "ds-servo-site" / "data" / "products.json")
    for p in cands:
        try:
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                ps = data.get("products") if isinstance(data, dict) else data
                if isinstance(ps, list):
                    return ps
        except Exception:
            continue
    return []


def _row_text(row):
    parts = []
    for k in ("name", "company", "domain", "f_what", "f_pain", "f_hook",
              "f_timing", "f_caution", "f_supplier", "note"):
        try:
            v = row[k]
        except Exception:
            v = row.get(k, "") if isinstance(row, dict) else ""
        if v:
            parts.append(str(v))
    return " ".join(parts).lower()


def _product_weight(p):
    v = p.get("weight_g")
    if v is None:
        v = (p.get("specs") or {}).get("weight")
    m = re.search(r"\d+(?:\.\d+)?", str(v or ""))
    return float(m.group(0)) if m else None


def _product_comm(p):
    return str((p.get("specs") or {}).get("comm") or p.get("comm") or "").strip().upper()


def voltage_covers(vstr, target=12.0):
    """解析 12V / 6–12V / 6.0~7.4V DC / 6V-7.4V 等区间是否覆盖 target。"""
    txt = str(vstr or "").upper()
    for ch in ("–", "—", "~", "～", "−"):
        txt = txt.replace(ch, "-")
    if "V" not in txt:
        return False
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", txt)]
    if not nums:
        return False
    if len(nums) == 1:
        return abs(nums[0] - target) < 0.01
    return min(nums) - 0.01 <= target <= max(nums) + 0.01


def _product_waterproof(p):
    texts = []
    for k in ("highlight_zh", "highlight_en", "desc_zh", "desc_en", "name"):
        if p.get(k):
            texts.append(str(p[k]))
    for k in ("features_zh", "features_en"):
        v = p.get(k)
        if isinstance(v, list):
            texts.extend(str(x) for x in v)
        elif v:
            texts.append(str(v))
    t = " ".join(texts).lower()
    return any(w in t for w in ("waterproof", "防水", "o-ring", "conformal", "ipx", "ip65", "ip67", "ip68"))


def _product_ip_rating(p):
    """仅提取 products.json 明文的 IP65/IP67/IP68/IPX\\d，未标明返回空串。"""
    if not isinstance(p, dict):
        return ""
    blob = json.dumps(p, ensure_ascii=False)
    m = re.search(r"\bIP(?:65|67|68|X\d+)\b", blob, re.I)
    return m.group(0).upper() if m else ""


def _product_price_usd(p):
    tiers = (p.get("price") or {}).get("tiers_usd") or []
    for t in tiers:
        try:
            return float(t.get("price"))
        except Exception:
            continue
    return None


def format_price_tag(pid, price):
    """<= $5 保留两位小数（$2.35）；> $5 取整（与既有归因标签口径一致）。"""
    if price is None:
        return pid
    if price <= 5:
        return "%s|$%.2f" % (pid, price)
    return "%s|$%d" % (pid, int(price))


def _sku_summary(p):
    price = _product_price_usd(p)
    _wp = _product_waterproof(p)
    _ip = _product_ip_rating(p)
    return {
        "id": p.get("id"),
        "weight_g": _product_weight(p),
        "voltage": str((p.get("specs") or {}).get("voltage") or p.get("voltage") or ""),
        "torque": str((p.get("specs") or {}).get("stall_torque") or
                      (p.get("specs") or {}).get("rated_torque") or ""),
        "comm": _product_comm(p),
        "price_usd": round(price, 2) if price is not None else None,
        "price_tag": format_price_tag(p.get("id"), price),
        "waterproof": _wp,
        "ip_rating": _ip,
        "waterproof_wording": ((_ip + " waterproof") if _ip else ("waterproof" if _wp else "")),
    }


def suggest_skus(row, persona, products):
    """确定性 SKU 候选池（1–3 款）；CEO/pr_redirect 返回 []（禁推型号）。"""
    if not products or persona in ("mfr_ceo_large", "pr_redirect"):
        return []
    prods = [p for p in products if isinstance(p, dict) and p.get("id") and not p.get("hidden")]
    by_id = {p["id"]: p for p in prods}
    text = _row_text(row)

    def ordered(ids):
        out, seen = [], set()
        for pid in ids:
            if pid in by_id and pid not in seen:
                out.append(by_id[pid]); seen.add(pid)
        return out

    def extras(existing):
        return [p for p in prods if p["id"] not in {x["id"] for x in existing}]

    # 1) SO-101 / STS3215 / LeRobot → TTL 且电压覆盖 12V
    # 注意（2026-12-18 留档）：这里为覆盖 Studica 这类 12V 总线场景，把泛词 TTL / serial bus / 总线
    # 也一并锁进 12V。未来若遇到 6–7.4V 教育总线套件（如 Educabot / ROBOTIS 生态），不要硬套 12V 款；
    # 真遇到时再把非 12V 总线款（如 DS-SY15A）并入该分支，并同步放宽 qa_check 仅对 SO-101/STS3215 的 12V 硬校验。
    def _ttl_12v():
        picked = [p for p in ordered(["DS-R065A", "ST-3250-C001"])
                  if "TTL" in _product_comm(p) and voltage_covers((p.get("specs") or {}).get("voltage") or p.get("voltage"), 12.0)]
        return [_sku_summary(p) for p in picked[:3]]

    if re.search(r"so-?101|sts\s*3215|lerobot", text, re.I):
        return _ttl_12v()

    # 1b) 工业夹爪 / EoAT / 协作机器人末端（2026-12-21）：别默认兜底到 $6 RC 舵机
    if re.search(r"eoat|end[- ]of[- ]arm|industrial\s+gripper|electric\s+gripper|"
                 r"pneumatic\s+gripper|collaborative\s+robot|伺服电动夹爪|电动夹爪|气动夹爪|"
                 r"协作机器人末端|末端执行器", text, re.I):
        picked = ordered(["DS-R014"])
        if picked:
            return [_sku_summary(p) for p in picked[:2]]

    # 1c) 陪伴 / 桌面机器人（2026-12-21）
    if re.search(r"companion|desktop\s+robot|social\s+robot|pet\s+robot|tabletop\s+robot|"
                 r"陪伴|情感|桌面机器人|交互机器人", text, re.I):
        picked = ordered(["DS-S009K", "DS-R047A", "DS-S006L"])
        if picked:
            return [_sku_summary(p) for p in picked[:3]]

    # 1d) 温室 / 农业 / 阀门 / 实验室进样（2026-12-21）
    if re.search(r"greenhouse|agricultur|agri[- ]|valve|dosing|pipette|liquid\s+handling|"
                 r"lab(?:oratory)?\s+automation|sample\s+changer|温室|农业|阀门|实验室|进样|移液|"
                 r"球阀|夹管阀", text, re.I):
        picked = ordered(["DS-S020A-C", "DS-S015M", "DS-R014"])
        if picked:
            return [_sku_summary(p) for p in picked[:3]]

    # 2) 泛词 TTL / 总线（非 LeRobot 专属）→ 仍走 12V TTL
    if re.search(r"\bttl\b|serial\s*bus|总线", text, re.I):
        return _ttl_12v()

    # 3) 微舵（SG90/MG90/9g/micro:bit/18-joint/biped）→ weight_g <= 15
    is_micro = bool(re.search(r"sg-?90|mg-?90|(?<![0-9])(?:[5-9]|1\d|2[0-5])\s*g\b|micro\s*servo|微舵|微型舵机|micro:?bit|18[- ]?joint|biped|双足", text, re.I))
    is_std = bool(re.search(r"mg-?996|\bstandard\b|标准", text, re.I))
    if is_micro:
        micro = [p for p in ordered(["DS-S006L", "DS-S006M", "DS-R047A"])
                 if (_product_weight(p) is not None and _product_weight(p) <= 15)]
        for p in extras(micro):
            if len(micro) >= 3:
                break
            w = _product_weight(p)
            if w is not None and w <= 15:
                micro.append(p)
        if is_std:
            std = ordered(["DS-S014M"])
            if not std:
                for p in extras([]):
                    if "PWM" in _product_comm(p) and (_product_weight(p) or 0) >= 40:
                        std = [p]; break
            picked = micro[:1] + std[:1]
            return [_sku_summary(p) for p in picked[:3]]
        return [_sku_summary(p) for p in micro[:3]]

    # 3) 户外/主题公园/船模/无人机载荷/防水/rain → 优先防水
    if re.search(r"outdoor|\bpark\b|theme\s*park|boat|marine|\brain\b|payload|waterproof|船模|户外|防水", text, re.I):
        wp = [p for p in ordered(["DS-S020A-C", "DS-S015M", "DS-S014M"]) if _product_waterproof(p)]
        for p in extras(wp):
            if len(wp) >= 3:
                break
            if _product_waterproof(p):
                wp.append(p)
        if wp:
            return [_sku_summary(p) for p in wp[:3]]

    # 3b) 专业终端（v3.4）：广电/云台/影视/机器人/机电——默认先推中高扭矩，不落 $6 入门款
    _bucket = ""
    try:
        _bucket = (row["bucket"] or "").strip()
    except Exception:
        _bucket = (row.get("bucket") or "").strip() if isinstance(row, dict) else ""
    if _bucket == "terminal" and re.search(
            r"ptz|broadcast|cinema|gimbal|camera\s*head|pan[- ]?tilt|robotics|mechatronics|云台|广电|影视",
            text, re.I):
        picked = ordered(["DS-S020", "DS-S015M", "DS-S014M"])
        if picked:
            return [_sku_summary(p) for p in picked[:3]]

    # 4) 常规分层：低/中/中高（2–3 款）
    return [_sku_summary(p) for p in ordered(["DS-S014M", "DS-S015M", "DS-S020"])[:3]]


def is_referral_email(email):
    local = (email or "").split("@")[0].strip().lower().split("+")[0]
    if not local:
        return False
    tokens = [t for t in re.split(r"[._-]+", local) if t]
    return local in REFERRAL_LOCAL or any(t in REFERRAL_LOCAL for t in tokens)


def build_todo(con, card_date):
    ensure_schema(con)
    con.row_factory = sqlite3.Row
    items, src = load_targets(con, card_date)
    _products = load_products()
    sku_source_ok = bool(_products)

    black = set()
    for r in con.execute("SELECT email, root_domain FROM unsubscribe_blacklist"):
        if r["email"]:
            black.add(r["email"].lower())
        if r["root_domain"]:
            black.add(r["root_domain"].lower())

    drafts, blocked = [], []
    seen_mail = set()
    for it in items:
        r = it["row"]
        if r is None:
            blocked.append({"company": it["card_name"], "email": it["card_mail"],
                            "reason": "不在 candidates（无法路由）"})
            continue
        mail = (r["verified_email"] or r["hunter_email"] or it["card_mail"] or "").strip()
        if not mail:
            blocked.append({"company": r["name"], "email": "", "reason": "无可用邮箱"})
            continue
        if mail.lower() in seen_mail:
            continue
        seen_mail.add(mail.lower())
        if mail.lower() in black or (r["root_domain"] or "").lower() in black:
            blocked.append({"company": r["name"], "email": mail, "reason": "在退订黑名单"})
            continue

        bk = (r["bucket"] or "").strip()
        if bk not in ("terminal", "channel_parked"):
            blocked.append({"company": r["name"], "email": mail,
                            "reason": "bucket=%s 未定性（先判 terminal/channel_parked 再出信）" % (bk or "空")})
            continue
        if not (r["location"] or "").strip():
            blocked.append({"company": r["name"], "email": mail,
                            "reason": "location 为空（先补国家——VAT/国别校验要用）"})
            continue
        _risk = risk_hits(r)
        if _risk:
            blocked.append({"company": r["name"], "email": mail,
                            "reason": "技术未证实/风险词拦截（命中：%s）" % "/".join(_risk)})
            continue
        pos = (r["hunter_position"] or r["f_contact_title"] or "").strip()
        size = (r["company_size"] or "").strip()
        persona, reason = route_one(r["bucket"], pos, size)
        label, angle, wl = PERSONA[persona]

        # 审核留意标记：通用邮箱或缺少职位/规模 → 照常出信，只在 Excel 标注
        misses = []
        if not pos:
            misses.append("缺职位")
        if not size:
            misses.append("缺规模")
        if is_generic_email(mail):
            misses.append("通用邮箱")
        if persona == "pr_redirect":
            misses.append("公关/媒体联络，按转发话术写，优先级降一档")
        review_note = ("通过（%s，审核留意）" % "/".join(misses)) if misses else "通过"

        country = (it["card_country"] or r["location"] or "").strip()
        _orig_name = (r["hunter_name"] or r["f_contact"] or "").strip()
        _sal = salutation_for(mail, _orig_name)
        drafts.append({
            "candidate_id": r["id"], "company": r["name"],
            "root_domain": r["root_domain"] or "", "recipient_email": mail,
            "recipient_name": _sal["recipient_name"],
            "known_dm_name": _sal["known_dm_name"],
            "salutation_mode": _sal["salutation_mode"],
            "recipient_title": pos, "company_size": size,
            "country": country, "bucket": r["bucket"] or "",
            "priority": it["prio"],
            "review_flag": bool(misses), "review_note": review_note,
            "context": {
                "f_what": r["f_what"] or "", "f_pain": r["f_pain"] or "",
                "f_hook": r["f_hook"] or "", "f_timing": r["f_timing"] or "",
                "f_caution": r["f_caution"] or "", "f_supplier": r["f_supplier"] or "",
            },
            "route_persona": persona, "route_label": label,
            "angle": angle, "max_words": wl, "route_reason": reason,
            "needs_referral_cta": is_referral_email(mail),
            "allowed_skus": suggest_skus(r, persona, _products) if sku_source_ok else [],
            "sku_source_ok": sku_source_ok,
        })
    return {"card_date": card_date, "source": src, "targets": len(items),
            "sku_source_ok": sku_source_ok,
            "drafts": drafts, "blocked": blocked}


def main():
    ap = argparse.ArgumentParser(description="二阶段 · 开发信 5 级硬路由（10/10 全出信）")
    ap.add_argument("--date", default=date.today().isoformat(), help="出卡日期 YYYY-MM-DD")
    ap.add_argument("--json-only", action="store_true", help="只打印，不写文件")
    a = ap.parse_args()

    con = sqlite3.connect(str(DB), timeout=30)
    todo = build_todo(con, a.date)
    con.close()

    out = OUT_DIR / ("_outreach_todo_%s.json" % a.date.replace("-", ""))
    if not a.json_only:
        out.write_text(json.dumps(todo, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=== 开发信路由 %s（%s：%d 行）===" % (a.date, todo["source"], todo["targets"]))
    for d in todo["drafts"]:
        print("  ✓ %-22s %-30s %-18s %s" % (d["company"][:20], d["recipient_email"][:28],
                                            d["route_persona"], d["route_reason"]))
        if d["review_flag"]:
            print("        ⌂ %s" % d["review_note"])
    for m in todo["blocked"]:
        print("  ⛔ %-22s %-28s %s" % (str(m.get("company"))[:20],
                                       str(m.get("email") or "-")[:26], m["reason"]))
    print("\n可写草稿 %d 家 / 阻断 %d 家" % (len(todo["drafts"]), len(todo["blocked"])))
    if not a.json_only:
        print("→ %s" % out)
    _gate = [m for m in todo["blocked"]
             if ("未定性" in m.get("reason", "") or "location 为空" in m.get("reason", ""))]
    return 2 if _gate else 0


if __name__ == "__main__":
    sys.exit(main())
