"""
日更客户卡生成（机械层）

把富化过、达到质量门槛的候选拼成「客户卡-日更」Excel，格式与批次卡一致，
销售可以直接拿去用。

门槛（任一不满足就不出卡，不放水）：
  ① 有官网且可达
  ② 有舵机/关节信号（servo_hits >= 3）——证明它确实做关节设备
  ③ 有可用邮箱
  ④ 有标题或简介（能写清「这家公司是做什么的」）

用法：
    python tools/daily_card.py                 # 生成今天的卡
    python tools/daily_card.py --min-score 4   # 可选：按 score 过滤（默认 0 = 不过滤）
    python tools/daily_card.py --dry           # 只看会被选中谁
"""
import json
import argparse
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

from openpyxl import Workbook
from risk_guard import risk_hits
from doms import clean_brand_name, BRAND_SUBDOMAIN_PREFIXES
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
MODE_FILE = ROOT / "tools" / "mode.json"


def load_mode(path=None, active=None):
    """读 mode.json 的 active_mode（唯一策略真相）；返回 (mode_name, mode_cfg)。"""
    p = Path(path) if path else MODE_FILE
    data = json.loads(p.read_text(encoding="utf-8"))
    name = active or data.get("active_mode") or "fill"
    modes = data.get("modes") or {}
    if name not in modes:
        raise SystemExit(f"❌ mode.json 没有 active_mode={name!r}（有：{', '.join(modes)}）")
    return name, modes[name]

NL = chr(10) * 2   # 邮箱多行分隔符
COLS = ["#", "优先级", "公司", "国家", "网站", "公司规模", "邮箱",
        "这家公司是做什么的", "他缺什么（痛点/机会）", "现有供应商 / 已锁定",
        "破冰句（可直接复制）", "时机（为什么是现在）", "注意事项"]

PITCH = ("242 个型号覆盖 3 kgf·cm 到 1000 kgf·cm（0.3–98 N·m），"
         "RS485 / TTL / PWM / CAN 四种协议都有，支持改线长、改输出轴、贴你们的牌")


def cut(t, n):
    """按词边界截断，绝不切出半个单词（实测截出过 "is the substrat"）"""
    t = (t or "").strip()
    if len(t) <= n:
        return t
    part = t[:n]
    sp = part.rfind(" ")
    if sp > n * 0.6:
        part = part[:sp]
    return part.rstrip(" ,;:.-—") + "…"


def clean(t):
    if not t:
        return ""
    t = re.sub("&amp;", "&", t)
    t = re.sub("&#"+chr(92)+"d+;", "", t)
    t = re.sub("&quot;", chr(34), t)
    t = re.sub(chr(92)+"s+", " ", t)
    return t.strip()


def display_name(r):
    """展示公司名：DB name 为纯子域脏词时用 clean_brand_name 回退；正常公司名不覆盖。"""
    nm = clean(field(r, "name"))
    if nm and nm.strip().lower() not in BRAND_SUBDOMAIN_PREFIXES:
        return nm
    return clean_brand_name(field(r, "domain"), field(r, "root_domain")) or nm


def country_of(loc, dom):
    raw = (loc or "").strip()
    low = raw.lower()
    for k, v in (("china", "中国"), ("shenzhen", "中国"), ("hong kong", "中国香港"),
                 ("japan", "日本"), ("korea", "韩国"), ("germany", "德国"),
                 ("france", "法国"), ("italy", "意大利"), ("spain", "西班牙"),
                 ("netherlands", "荷兰"), ("belgium", "比利时"), ("poland", "波兰"),
                 ("czech", "捷克"), ("denmark", "丹麦"), ("sweden", "瑞典"),
                 ("vietnam", "越南"), ("thailand", "泰国"),
                 ("uk", "英国"), ("united kingdom", "英国"),
                 ("usa", "美国"), ("united states", "美国"),
                 ("canada", "加拿大"), ("australia", "澳大利亚"), ("india", "印度"),
                 ("israel", "以色列"), ("singapore", "新加坡")):
        # 词边界匹配：`"uk" in "ukraine"` 曾把乌克兰判成英国，
        # `"india" in "indiana"` 会把美国印第安纳州判成印度
        if re.search(r"(?:^|[^a-z])" + re.escape(k) + r"(?:[^a-z]|$)", low):
            return v
    tld = (dom or "").split(".")[-1].lower()
    m = {"cn": "中国", "hk": "中国香港", "de": "德国", "fr": "法国", "it": "意大利",
         "nl": "荷兰", "be": "比利时", "pl": "波兰", "cz": "捷克", "dk": "丹麦",
         "se": "瑞典", "vn": "越南", "uk": "英国", "jp": "日本", "kr": "韩国",
         "us": "美国", "ca": "加拿大", "au": "澳大利亚", "es": "西班牙",
         "il": "以色列", "sg": "新加坡", "tw": "中国台湾"}
    # 映射不到就把原始 location 原样给出，绝不留空（评估两次点名 CineMagic 国家列空）
    return m.get(tld) or raw

MARKETING = re.compile(
    r"(on the verge|routine part of daily life|as common as|revolution|"
    r"future of|we believe|trust by verification|putting .* to work)", re.I)


FILL_COLS = {
    "delivered_on": "TEXT",
    "f_what": "TEXT", "f_pain": "TEXT", "f_supplier": "TEXT", "f_hook": "TEXT",
    "f_caution": "TEXT", "f_contact": "TEXT", "f_contact_title": "TEXT",
    "f_timing": "TEXT",
}


def ensure_fill_cols(con):
    """agent 背调列可能还没建（首次跑）——在查询前保证存在"""
    have = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    for c, t in FILL_COLS.items():
        if c not in have:
            con.execute(f"ALTER TABLE candidates ADD COLUMN {c} {t}")
    con.commit()


def _probe(url, timeout=8):
    """这个 URL 真的是 200 吗——附表里的链接不能是拼出来的死链"""
    import ssl
    import urllib.error
    import urllib.request
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=ua),
                                    timeout=timeout, context=ctx) as resp:
            return resp.status == 200
    except urllib.error.HTTPError:
        return False
    except Exception:
        return False


CONTACT_PATHS = ["/contact", "/contact-us", "/pages/contact", "/contactez-nous",
                 "/kontakt", "/contatti", "/about", "/support"]


def best_contact_url(r):
    """返回 (可用URL, 是否真实联系页)。探不到就退回首页，绝不拼假链接。"""
    site = (r["website"] or f"https://{r['domain']}").strip()
    if not site.startswith("http"):
        site = "https://" + site
    site = site.rstrip("/")
    stored = field(r, "contact_url")
    # 实测坑：contact_url 存的是「发现该域时命中的第一个 URL」，
    # 可能是 PDF 规格书或博客文章，不能当联系页给销售点。
    CONTACTISH = re.compile(r"(contact|kontakt|contacto|impressum|imprint|"
                            r"about|support|legal|reach)", re.I)
    BADLINK = re.compile(r"(\.pdf$|\.jpe?g$|\.png$|\.webp$|/blog|/news|"
                         r"/article|/press|/post/|/docs/)", re.I)
    if stored and (BADLINK.search(stored) or not CONTACTISH.search(stored)):
        stored = ""
    cands = ([stored] if stored else []) + [site + p for p in CONTACT_PATHS]
    for u in cands:
        if u and _probe(u):
            is_form = u.rstrip("/") != site
            return u, is_form
    return site, False


def field(r, name):
    try:
        return (r[name] or "").strip()
    except (IndexError, KeyError):
        return ""


def _source_rank(r):
    return 0 if field(r, "source") == "mailbox_redirect" else 1


def _source_order_sql(con):
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(candidates)")}
    except Exception:
        cols = set()
    if "source" in cols:
        return "CASE WHEN COALESCE(source,'')='mailbox_redirect' THEN 0 ELSE 1 END"
    return "NULL"


def what_they_do(r):
    """用官网上抓到的文案——不是猜的。
    营销口号不是业务描述，标题里无实义时退回标题，两者都不行就留空（由上层判低质）。"""
    cands = []
    t = clean(r["title"])
    if t:
        t = re.sub(r"^[^|]*\|\s*", "", t)      # 去掉 "首页 | " 前缀
        for seg in re.split(r"[|—–]", t):
            seg = seg.strip()
            if seg and len(seg) > 6:
                cands.append(seg)
    sm = clean(r["summary"])
    if sm:
        for seg in re.split(r"[.|—–]", sm):
            seg = seg.strip()
            if seg and len(seg) > 8:
                cands.append(seg)
    for c in cands:
        if not MARKETING.search(c):
            return cut(c, 96)
    return cut(cands[0], 96) if cands else ""


def pain_of(r):
    sup = (r["suppliers"] or "").strip()
    hits = r["servo_hits"] or 0
    if sup:
        return (f"站上出现 {sup} 相关内容，说明关节用的是现成总线舵机；"
                f"这类团队普遍卡在「改线长/改输出轴/小批量起订」上，我们正好接这段")
    if hits >= 10:
        return ("全站大量关节/舵机内容，是舵机重度用户；"
                "但没有明显单一大牌供给，存在替换或双供应商的空间")
    return "做关节类设备，需要总线舵机与结构配合，可按其孔位与协议对接"


def hook_of(r):
    """破冰句：只用抓到的真实事实，不编造。
    官网简介是英文就原样引用（标点纪律：中文句子里的英文用引号包起来，不硬翻译）。"""
    what = what_they_do(r)
    sup = (r["suppliers"] or "").strip()
    if what and re.search(r"[a-zA-Z]{4}", what):
        head = f'你们官网写的是 "{cut(what, 64)}"，'
    elif what:
        head = f"看到你们在做{what}，"
    else:
        head = "看到你们在总线舵机这条线上，"
    mid = f"站上提到 {sup}，" if sup else ""
    return (f"{head}{mid}这类关节设备一般都用总线舵机。我们做同段位的数字/总线舵机：{PITCH}。"
            f"如果你们有型号在交期或成本上卡着，可以按你们的孔位和协议先对一版样，不改现有结构。")


def caution_of(r):
    out = []
    if not (r["emails"] or "").strip():
        out.append("无公开邮箱，需走官网表单或领英")
    if (r["score"] or 0) < 7:
        out.append("官网信息较少，破冰句基于标题/简介，首次回复后需补背调")
    if not (r["location"] or "").strip():
        out.append("所在地未公开")
    return "；".join(out) if out else "—"


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}$")


def is_email(x):
    """严格校验：TLD 必须至少 2 位字母。
    实测 deep_probe 会把版本号串当邮箱抓回来（intl-segmenter@11.7.10 / rspack@1.6.8）。"""
    return bool(x) and bool(EMAIL_RE.match(x.strip()))


def email_cell(r):
    """对齐第二批卡的邮箱列格式：
         nikita@robonine.com 【名字：Bragin Nikita；职位：Founder / 创始人】
         hello@robonine.com 【公司邮箱】
    我们在库里本来就有 email_type + f_contact/f_contact_title，之前没渲染出来。"""
    parts = []
    main = field(r, "verified_email")
    typ = (field(r, "email_type") or "").lower()
    # 姓名/职位按主邮箱归属统一来源，避免 Hunter 姓名 + 背调职位混拼成两个人
    _he = (field(r, "hunter_email") or "").strip().lower()
    if (main or "").strip().lower() and (main or "").strip().lower() == _he:
        nm = field(r, "hunter_name") or field(r, "f_contact")
        tt = field(r, "hunter_position") or field(r, "f_contact_title")
    else:
        nm = field(r, "f_contact") or field(r, "hunter_name")
        tt = field(r, "f_contact_title") or field(r, "hunter_position")

    def tag(addr):
        if addr != main:
            # 备选地址若是 Hunter 挖到的具名联系人，带上身份，销售才知道该找谁
            he = (field(r, "hunter_email") or "").lower()
            if he and addr.lower() == he and field(r, "hunter_name"):
                bits2 = ["姓名：" + field(r, "hunter_name")]
                if field(r, "hunter_position"):
                    bits2.append("职位：" + field(r, "hunter_position"))
                return "【备选地址 · " + "；".join(bits2) + "】"
            return "【备选地址】"
        if typ in ("person", "personal"):
            bits = []
            if nm:
                bits.append("姓名：" + nm)
            if tt:
                bits.append("职位：" + tt)
            return "【" + "；".join(bits) + "】" if bits else "【个人邮箱】"
        return "【公司邮箱】"

    seen = set()
    if main and is_email(main):
        seen.add(main.lower())
        parts.append(f"{main} {tag(main)}")

    # 第二联系人（Hunter 给的次选：职位最高/另一切入点）。用户 2026-12-14：
    # 决策人有多个时别只放一个 CEO，至少给两个邮箱。
    e2 = field(r, "hunter_email2")
    if is_email(e2) and e2.lower() not in seen:
        bits2 = []
        n2 = field(r, "hunter_name2")
        if n2:
            bits2.append("姓名：" + n2)
        p2 = field(r, "hunter_position2")
        if p2:
            bits2.append("职位：" + p2)
        st2 = (field(r, "hunter_verify2") or "").lower()
        tail = "；".join(bits2) if bits2 else "个人邮箱"
        if st2 and st2 not in ("valid",):
            tail += f"；（验证 {st2}）"
        seen.add(e2.lower())
        parts.append(f"{e2} 【第二联系人 · {tail}】")
    for x in (r["emails"] or "").split(","):
        x = x.strip()
        if not is_email(x):
            continue                       # 过滤版本号串 / 残缺地址
        if x.lower() in seen:
            continue                       # 大小写不同的重复只留第一个
        seen.add(x.lower())
        parts.append(f"{x} {tag(x)}")   # 交给 tag() 决定是否带身份
    return NL.join(parts) if parts else "—"


def _int_field(r, name):
    try:
        return int(r[name] or 0)
    except (IndexError, KeyError, TypeError, ValueError):
        return 0


def _region_rank_value(r):
    try:
        from verify_api import region_rank
        return region_rank(field(r, "location"))
    except (ImportError, AttributeError):
        return 1


def priority_of(r):
    """P0–P4 分级（2026-12-21 定向优化）。

    P0 只来自 prio_override（人工插队）；终端与渠道按背调/具名/区域/信号拉开：
      terminal：鬼屋最高 P3；非鬼屋已深背调 +（具名职位 或 personal+safe/valid）P1；
                已深背调 +（核心区或 servo_hits>=5）P2；其余 P3
      channel：核心区已深背调 P2；次核心区 P3；低价新兴市场 P4
    """
    ov = field(r, "prio_override").strip().upper()
    if ov:
        return ov
    bucket = (r["bucket"] if "bucket" in r.keys() else "") or ""
    backed = bool(field(r, "f_hook"))
    named_pos = bool((field(r, "hunter_name") and field(r, "hunter_position")) or
                     (field(r, "f_contact") and field(r, "f_contact_title")))
    h = _int_field(r, "servo_hits")
    vstat = field(r, "verify_status")
    etype = field(r, "email_type").lower()
    reg = _region_rank_value(r)

    if bucket == "channel_parked":
        if reg == 0 and backed:
            return "P2"
        if reg == 1:
            return "P3"
        if reg == 2:
            return "P4"
        return "P3" if reg == 0 else "P4"

    if is_animatronics(r):
        return "P3"
    if backed and (named_pos or (etype in ("personal", "person") and vstat in ("safe", "valid"))):
        return "P1"
    if backed and (reg == 0 or h >= 5):
        return "P2"
    return "P3"


def prio_rank(r):
    return {"P0": 0, "P1": 1, "P2": 2, "P3": 3, "P4": 4}.get(priority_of(r), 4)


def _named_rank(r):
    """0=具名+职位，1=只有具名，2=无具名。"""
    if ((field(r, "hunter_name") and field(r, "hunter_position")) or
            (field(r, "f_contact") and field(r, "f_contact_title"))):
        return 0
    if field(r, "hunter_name") or field(r, "f_contact"):
        return 1
    return 2


def terminal_sort_key(r):
    """终端/ catch_all 最终排序：mailbox_redirect 最高优先 → 非 P0 鬼屋沉底 → 优先级 → 具名 → 区域 → score。"""
    ov = field(r, "prio_override").strip().upper()
    anim_sink = 1 if (is_animatronics(r) and ov != "P0") else 0
    return (_source_rank(r), anim_sink, prio_rank(r), _named_rank(r), _region_rank_value(r),
            -_int_field(r, "score"))


def channel_sort_key(r):
    """渠道最终排序：mailbox_redirect 最高优先 → 优先级 → 区域 → servo_hits 降序。"""
    return (_source_rank(r), prio_rank(r), _region_rank_value(r), -_int_field(r, "servo_hits"))


def merge_catch_all_seats(term_pool, ca_seats):
    """把 catch_all 终端席位并入终端池，但 P0 终端永远排在普通 catch_all 之前。"""
    if not ca_seats:
        return list(term_pool)
    ca_term = [r for r in ca_seats if ((r["bucket"] if "bucket" in r.keys() else "") or "") == "terminal"]
    p0_term = [r for r in term_pool
               if ((r["bucket"] if "bucket" in r.keys() else "") or "") == "terminal"
               and field(r, "prio_override").strip().upper() == "P0"]
    mail_term = [r for r in term_pool
                 if ((r["bucket"] if "bucket" in r.keys() else "") or "") == "terminal"
                 and field(r, "source") == "mailbox_redirect"]
    out, seen = [], set()
    for r in mail_term + p0_term + ca_term + list(term_pool):
        rid = r["id"] if "id" in r.keys() else id(r)
        if rid in seen:
            continue
        seen.add(rid)
        out.append(r)
    return out


# ⚠ 我们做的是「海外」B2B 获客。中国大陆/香港的公司是本士同行或竞品
# （实测 Fashion Star 香港、Juxi 深圳前海，两家都自己卖总线舵机），不能当客户。
DOMESTIC = ("中国", "中国香港")

# 自述是舵机/执行器厂商的，是竞品不是买家
# 媒体/教程/社区站：发文章不采购，别当客户
MEDIA = re.compile(r"(circuitdigest|hackaday|instructables|howtomechatronics|"
                   r"electronics-lab|allaboutcircuits|makezine|blog\.|news\.)", re.I)

COMPETITOR = re.compile(
    r"(servo manufactur|we manufactur|our factory|servo supplier|wholesale servo|"
    r"oem servo|servo factory|we produce servo|actuator manufactur)", re.I)


def is_competitor(r):
    txt = " ".join(filter(None, [r["title"] or "", r["summary"] or "", r["bio"] or ""]))
    return bool(COMPETITOR.search(txt))


def usable(r):
    """能否当客户：排除本土、竞品、媒体站"""
    if country_of(r["location"], r["domain"]) in DOMESTIC:
        return False
    if MEDIA.search((r["domain"] or "") + " " + (r["title"] or "")):
        return False
    if re.search(r"\.(cn|hk)$", (r["domain"] or ""), re.I):
        return False
    if is_competitor(r):
        return False
    return True


def is_animatronics(r):
    """鬼屋 / 特效 / 人偶 / 展具类终端（2026-12-21 降级用，不删库）。"""
    tree = (r["tree_node_id"] if "tree_node_id" in r.keys() else "") or ""
    if tree == "industry/animatronics":
        return True
    txt = " ".join(str(r[k] or "") for k in
                   ("name", "company", "f_what", "f_hook", "f_pain", "industry_tags")
                   if k in r.keys())
    return bool(re.search(
        r"animatronic|\bhaunt(?:ed|s)?\b|鬼屋|人偶|creature|\bpuppet(?:s)?\b|"
        r"dark\s*ride|暗黑骑乘|橱窗|特效|道具|\bprop(?:s)?\b", txt, re.I))


def gate_unqualified(con, min_score, card_date=None):
    """出卡硬门禁（2026-12-16）：本可过其余全部条件，但 bucket 未定性（unknown/空）或 location 为空 → 拦下报错。
    必须先定性（classify 判 terminal/channel_parked + 补 location）才能出卡，不再默认塞进终端轨。"""
    card_date = card_date or date.today().isoformat()
    _src = _source_order_sql(con)
    return con.execute(f"""
        SELECT * FROM candidates
        WHERE COALESCE(fetched,0)=1 AND status NOT IN ('rejected','parked_qdd')
          AND domain<>'' AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>''
          AND COALESCE(f_pain,'')<>'' AND COALESCE(verified_email,'')<>''
          AND verify_status IN ('valid','safe','role_account')
          AND COALESCE(sent_on,'')=''
          AND (COALESCE(delivered_on,'')='' OR delivered_on=?)
          AND COALESCE(score,0) >= ?
          AND ( COALESCE(bucket,'') NOT IN ('terminal','channel_parked','hard_reject')
                OR TRIM(COALESCE(location,''))='' )
        ORDER BY {_src}, COALESCE(score,0) DESC""", (card_date, min_score)).fetchall()


def select(con, min_score, card_date=None):
    """主表：有邮箱，可直接发信

    ⚠️ min_score 默认 0（不过滤）：score 是 servo_hits 的弱代理，
    实测 Covvi / STEMpedia / Everaxis / Capture-Systems 这些**带具名决策人**的好公司
    score 只有 3-4，按 5 过滤会把它们全砍掉。真正的准入是「三字段背调 + 已验证邮箱」。
    """
    card_date = card_date or date.today().isoformat()
    _src = _source_order_sql(con)
    rows = con.execute(f"""
        SELECT * FROM candidates
        WHERE COALESCE(fetched,0)=1 AND status NOT IN ('rejected','parked_qdd')
          -- 已验证地址可以放宽舵机词门槛：实测 Enactic（OpenArm 创造者）官网是 JS 渲染，
          -- 只抓到 1 个舵机词，但它是这个生态的核心玩家。关键词计数只是弱代理。
          AND domain<>'' AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>''
          -- 只认验证过的地址：catch_all 域（随机串也 250）一律不进主表，
          -- 实测 Alpibru 的 alfonso@ 就是 catch_all，未验证时被当成有效地址。
          AND COALESCE(verified_email,'')<>''
          AND verify_status IN ('valid','safe','role_account')
          -- 主表硬门禁：必须做过 Agent 背调，不接受只靠抓取摘要凑进来
          AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>''
        -- 昨天已出过卡的域名不再重复给销售（同日重跑仍可见）
          AND COALESCE(sent_on,'')=''
          -- 跨天去重的第二道保险：已出过卡（delivered_on 非空且不是今天）不再重复，
          -- 即使没人跑过 mark_sent 也不会第二天重出同一批；同日重跑仍可见
          AND (COALESCE(delivered_on,'')='' OR delivered_on=?)
          -- 主表只收 bucket='terminal'：unknown 必须先判定（2026-12-16 审稿后收紧，
          -- 原来 <> 'channel_parked' 会把 unknown（如 Rc-diffusion）盲放进终端）
          AND COALESCE(bucket,'')='terminal'
          AND TRIM(COALESCE(location,''))<>''     -- 国家为空也拦（与 gate_unqualified 成对）
          AND COALESCE(score,0) >= ?
        ORDER BY {_src},
          -- 加权（2026-12-14）：有具名决策人（最好还带职位）+ 已深背调 → 排前面。
          -- 否则 score 高的 generic info@ 会把真正对口的具名联系人挤出 10 名外。
          (CASE WHEN COALESCE(hunter_name,'')<>'' AND COALESCE(hunter_position,'')<>'' THEN 3
                WHEN COALESCE(f_contact,'')<>''    AND COALESCE(f_contact_title,'')<>'' THEN 3
                WHEN COALESCE(hunter_name,'')<>'' OR COALESCE(f_contact,'')<>'' THEN 2
                ELSE 0 END) DESC,
          (CASE WHEN COALESCE(f_pain,'')<>'' AND COALESCE(f_timing,'')<>'' THEN 1 ELSE 0 END) DESC,
          score DESC, stars DESC""", (card_date, min_score)).fetchall()
    rows = [r for r in rows if not risk_hits(r)]
    # 2026-12-21：非 P0 鬼屋沉底 + P0–P4 分级 + 具名/区域/score 排序
    rows.sort(key=terminal_sort_key)
    return rows


def select_form(con, card_date=None):
    """附表：舵机信号强但无公开邮箱——走官网表单/领英，不混进群发。

    实测：小硬件公司普遍只放表单不放邮箱（iotdesignshop / mearm / openarm 全都没公开邮箱），
    这不是抓取失败，是它们的选择。所以单列一档，别让销售误发。
    """
    card_date = card_date or date.today().isoformat()
    _src = _source_order_sql(con)
    return con.execute(f"""
        SELECT * FROM candidates
        WHERE COALESCE(fetched,0)=1 AND status NOT IN ('rejected','parked_qdd')
          AND domain<>'' AND ( COALESCE(servo_hits,0)>=5
                               OR COALESCE(bucket,'')='channel_parked' )
          -- 两档都进附表：① 完全没邮箱 → 给表单/领英；② catch_all 但地址公开过 → 标注控量发
          AND ( COALESCE(verified_email,'')=''
                OR (verify_status='catch_all' AND COALESCE(verified_email,'')<>'')
                OR COALESCE(bucket,'')='channel_parked' )
          -- 评估要求：附表也必须过背调，或至少验证过公开地址；
          -- 只有「舵机词多但没人看过」的不许进卡（会带模板破冰句给销售）
          AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>''
          AND COALESCE(sent_on,'')=''
          -- 跨天去重的第二道保险：已出过卡（delivered_on 非空且不是今天）不再重复，
          -- 即使没人跑过 mark_sent 也不会第二天重出同一批；同日重跑仍可见
          AND (COALESCE(delivered_on,'')='' OR delivered_on=?)
        ORDER BY {_src}, servo_hits DESC, stars DESC""", (card_date,)).fetchall()


def select_channel_main(con, card_date=None):
    """真渠道补位池：验证过 + 背调过 + 不是租赁棚/不是待核技术路线。
    只用来补足主表渠道配额，不给影视租赁、二手经纪、成品整机。"""
    card_date = card_date or date.today().isoformat()
    _src = _source_order_sql(con)
    out = []
    for r in con.execute(f"""
        SELECT * FROM candidates
        WHERE bucket='channel_parked' AND status NOT IN ('rejected','parked_qdd')
          AND COALESCE(verified_email,'')<>''
          AND verify_status IN ('valid','safe','role_account','catch_all')
          AND TRIM(COALESCE(location,''))<>''     -- 国家为空也拦（渠道信要按国写 VAT）
          AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>''
          AND COALESCE(sent_on,'')=''
          -- 跨天去重的第二道保险：已出过卡（delivered_on 非空且不是今天）不再重复，
          -- 即使没人跑过 mark_sent 也不会第二天重出同一批；同日重跑仍可见
          AND (COALESCE(delivered_on,'')='' OR delivered_on=?)
        ORDER BY {_src}, servo_hits DESC, stars DESC""", (card_date,)):
        if risk_hits(r):
            continue
        if usable(r):
            out.append(r)
    # 2026-12-21：渠道最终排序 = prio_rank → region_rank → servo_hits DESC
    out.sort(key=channel_sort_key)
    return out


def select_catch_all_terminal(con, min_score, card_date=None):
    """catch_all 终端候选（2026-12-16 收口，单日全局 1 席优先给终端）。

    资格与 select() 相同（三字段齐 + 国家非空 + 有公开出处邮箱 + bucket=terminal），
    差别只在 verify_status='catch_all'（select() 禁 catch_all 是为了不让通配域泛滥）。
    排序沿用 select()：有具名/职位优先 → 有 timing 优先 → score 降序。
    调用方只取第 1 条，并在入卡后把渠道侧 catch_all 全部剔掉（全局 1 席）。
    """
    card_date = card_date or date.today().isoformat()
    _src = _source_order_sql(con)
    rows = con.execute(f"""
        SELECT * FROM candidates
        WHERE COALESCE(fetched,0)=1 AND status NOT IN ('rejected','parked_qdd')
          AND domain<>'' AND COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>''
          AND COALESCE(f_pain,'')<>'' AND COALESCE(verified_email,'')<>''
          AND verify_status='catch_all'
          AND COALESCE(sent_on,'')=''
          AND (COALESCE(delivered_on,'')='' OR delivered_on=?)
          AND COALESCE(bucket,'')='terminal'
          AND TRIM(COALESCE(location,''))<>''
          AND COALESCE(score,0) >= ?
        ORDER BY {_src},
          (CASE WHEN COALESCE(hunter_name,'')<>'' AND COALESCE(hunter_position,'')<>'' THEN 3
                WHEN COALESCE(f_contact,'')<>'' AND COALESCE(f_contact_title,'')<>'' THEN 3
                WHEN COALESCE(hunter_name,'')<>'' OR COALESCE(f_contact,'')<>'' THEN 2
                ELSE 0 END) DESC,
          (CASE WHEN COALESCE(f_pain,'')<>'' AND COALESCE(f_timing,'')<>'' THEN 1 ELSE 0 END) DESC,
          score DESC, stars DESC""", (card_date, min_score)).fetchall()
    rows = [r for r in rows if not risk_hits(r)]
    rows.sort(key=terminal_sort_key)
    return rows


def eligible_inventory(con, min_score=3, card_date=None):
    """只读库存口径（2026-12-25 统一）：daily_card 选卡同一套过滤 + 排序。

    返回常规（非 catch_all）终端拆非特效/特效、常规渠道、以及 catch_all 候补：
      terminal_regular_total = terminal_non_anim + terminal_anim
      terminal_catch_all / channel_catch_all 为通配候补（未并入常规）
    """
    if con.row_factory is None:
        con.row_factory = sqlite3.Row
    # 当前可出卡存量：已标 delivered_on（已出卡）的均剔除，避免同日重跑口径把历史产出混回存量
    term_pool = [r for r in select(con, min_score, card_date)
                 if usable(r) and not (r["delivered_on"] or "").strip()]
    ca_term = [r for r in select_catch_all_terminal(con, min_score, card_date)
               if usable(r) and not (r["delivered_on"] or "").strip()]
    chan_pool = [r for r in select_channel_main(con, card_date)
                 if not (r["delivered_on"] or "").strip()]
    term_anim = sum(1 for r in term_pool if is_animatronics(r))
    term_non_anim = len(term_pool) - term_anim
    chan_ca = sum(1 for r in chan_pool if (r["verify_status"] or "") == "catch_all")
    return {
        "terminal_regular_total": len(term_pool),
        "terminal_non_anim": term_non_anim,
        "terminal_anim": term_anim,
        "terminal_catch_all": len(ca_term),
        "channel_regular": len(chan_pool) - chan_ca,
        "channel_catch_all": chan_ca,
    }


def simulate_delivery_days(pools, card_cfg, max_batches=5):
    """按 mode.json card 配额做只读推演（不新增线索、不写库）。

    - full_days：从第 1 批起连续达到 cap 的批次数
    - non_anim_gap_5d：连续 max_batches 批满额还缺的常规非特效终端家数
    """
    pools = pools or {}
    card_cfg = card_cfg or {}
    nn = max(0, int(pools.get("terminal_non_anim", 0) or 0))
    na = max(0, int(pools.get("terminal_anim", 0) or 0))
    tca = max(0, int(pools.get("terminal_catch_all", 0) or 0))
    cr = max(0, int(pools.get("channel_regular", 0) or 0))
    cca = max(0, int(pools.get("channel_catch_all", 0) or 0))
    cap = max(0, int(card_cfg.get("cap", 10) or 0))
    chan_cap = max(0, int(card_cfg.get("channel_cap", 4) or 0))
    anim_cap = max(0, int(card_cfg.get("animatronics_cap", card_cfg.get("terminal", 6)) or 0))
    ca_cap = max(0, int(card_cfg.get("catch_all_cap", 1) or 0))
    n_batches = max(0, int(max_batches or 0))

    r_nn, r_na, r_tca, r_cr, r_cca = nn, na, tca, cr, cca
    batches = []
    full_days = 0
    still_full = True
    for b in range(1, n_batches + 1):
        # catch_all 席位：终端优先，剩余才给渠道（与 daily_card 主流程一致）
        ca_t = min(ca_cap, r_tca)
        ca_c = min(max(0, ca_cap - ca_t), r_cca)
        # 渠道：通配席位先占，再补常规渠道；硬上限 channel_cap
        ch_take = min(chan_cap, ca_c + r_cr)
        use_ca_c = min(ca_c, ch_take)
        use_cr = ch_take - use_ca_c
        # 终端：先吞 catch_all 席位，再吃常规非特效，最后特效（受 animatronics_cap）
        # 与真实 terminal_sort_key 顺序一致（非 P0 特效沉底）
        term_need = max(0, cap - ch_take)
        t_ca = min(ca_t, term_need)
        t_nn = min(r_nn, term_need - t_ca)
        t_anim = min(r_na, anim_cap, term_need - t_ca - t_nn)
        term_take = t_ca + t_anim + t_nn
        r_tca -= t_ca
        r_na -= t_anim
        r_nn -= t_nn
        r_cca -= use_ca_c
        r_cr -= use_cr
        total = term_take + ch_take
        shortfall = max(0, cap - total)
        batches.append({
            "batch": b, "terminal": term_take, "terminal_anim": t_anim,
            "terminal_non_anim": t_nn, "terminal_catch_all": t_ca,
            "channel": ch_take, "channel_catch_all": use_ca_c,
            "total": total, "shortfall": shortfall,
        })
        if total >= cap and still_full:
            full_days += 1
        else:
            still_full = False

    # 连续 max_batches 批满额所需的常规非特效终端缺口（容量口径，不模拟顺序浪费）
    # catch_all 席位终端优先，剩余才给渠道（与真实流程/main 一致）
    b5 = n_batches
    ch_reg_use = min(cr, b5 * chan_cap)
    ch_need = max(0, b5 * chan_cap - ch_reg_use)
    tca_use = min(tca, b5 * ca_cap)
    ch_ca_use = min(cca, max(0, b5 * ca_cap - tca_use), ch_need)
    ch_total = ch_reg_use + ch_ca_use
    term_need_total = max(0, b5 * cap - ch_total)
    anim_use = min(na, b5 * anim_cap)
    non_anim_gap_5d = max(0, term_need_total - anim_use - nn - tca_use)

    return {
        "full_days": full_days,
        "max_batches": n_batches,
        "non_anim_gap_5d": non_anim_gap_5d,
        "batches": batches,
        "batch_totals": [x["total"] for x in batches],
        "total_5d": sum(x["total"] for x in batches),
        "cap": cap,
    }


def simulate_actual_batches(con, card_cfg, max_batches=5, card_date=None, min_score=0):
    """无写入连续取样：逐批套用 daily_card.main 的真实选卡/pick 顺序，跨批剔除已选 id。

    只用于 C04 与汇总推演对账；绝不 UPDATE / 写 Excel。与 main 的差异仅是
    这里对每轮池子剔除已选 id（main 正常每天只跑一轮）。
    """
    if con.row_factory is None:
        con.row_factory = sqlite3.Row
    card_cfg = card_cfg or {}
    cfg_term = int(card_cfg.get("terminal", 6))
    cfg_chan = int(card_cfg.get("channel_cap", 4))
    ca_cap = max(0, int(card_cfg.get("catch_all_cap", 1)))
    anim_cap = max(0, int(card_cfg.get("animatronics_cap", cfg_term)))
    cap = int(card_cfg.get("cap", 10))
    n_batches = max(0, int(max_batches or 0))
    picked_ids = set()
    out = []
    for b in range(1, n_batches + 1):
        def _fresh(rows):
            return [r for r in rows
                    if r["id"] not in picked_ids and not (r["delivered_on"] or "").strip()]
        term_pool = [r for r in _fresh(select(con, min_score, card_date)) if usable(r)]
        ca_term = [r for r in _fresh(select_catch_all_terminal(con, min_score, card_date))
                   if usable(r)]
        chan_pool = _fresh(select_channel_main(con, card_date))
        ca_chan = [r for r in chan_pool if (r["verify_status"] or "") == "catch_all"]
        ca_seats = []
        if ca_cap > 0:
            ca_seats = ca_term[:ca_cap]
            remain = ca_cap - len(ca_seats)
            if remain > 0:
                ca_seats += ca_chan[:remain]
        if ca_seats:
            term_pool = merge_catch_all_seats(term_pool, ca_seats)
        chan_seats = [r for r in ca_seats if (r["bucket"] or "") != "terminal"]
        chan_pool = chan_seats + [r for r in chan_pool
                                   if (r["verify_status"] or "") != "catch_all"]
        _an_used = 0

        def _cap_anim(pool):
            nonlocal _an_used
            keep = []
            for r in pool:
                if is_animatronics(r):
                    if _an_used >= anim_cap:
                        continue
                    _an_used += 1
                keep.append(r)
            return keep
        term_pool = _cap_anim(term_pool)
        chan_pool = _cap_anim(chan_pool)
        main_rows, picked_t, picked_c = apply_ratio(
            term_pool, chan_pool, cfg_term, cfg_chan, cap)
        picked_ids |= {r["id"] for r in main_rows}
        out.append({
            "batch": b,
            "terminal": len(picked_t),
            "terminal_anim": sum(1 for r in picked_t if is_animatronics(r)),
            "terminal_non_anim": sum(1 for r in picked_t if not is_animatronics(r)),
            "terminal_catch_all": sum(1 for r in picked_t
                                      if (r["verify_status"] or "") == "catch_all"),
            "channel": len(picked_c),
            "channel_catch_all": sum(1 for r in picked_c
                                     if (r["verify_status"] or "") == "catch_all"),
            "total": len(main_rows),
            "shortfall": max(0, cap - len(main_rows)),
            "ids": [r["id"] for r in main_rows],
            "domains": [r["domain"] for r in main_rows],
        })
    full_days = 0
    for x in out:
        if x["total"] >= cap:
            full_days += 1
        else:
            break
    return {
        "batches": out,
        "batch_totals": [x["total"] for x in out],
        "full_days": full_days,
        "max_batches": n_batches,
        "cap": cap,
    }


def compare_delivery_simulation(con, card_cfg, max_batches=5, card_date=None,
                                min_score=0, pools=None):
    """C04：汇总推演 vs 真实选卡连续取样，差异逐批逐项列出。

    consistent=False 时 is_estimate=True；调用方只显示「估算」，
    不得用估算值自动阻止补货或触发自动送验。
    """
    if pools is None:
        pools = eligible_inventory(con, min_score, card_date)
    sim = simulate_delivery_days(pools, card_cfg, max_batches)
    act = simulate_actual_batches(con, card_cfg, max_batches, card_date, min_score)
    diffs = []
    keys = ("terminal", "terminal_anim", "terminal_non_anim", "terminal_catch_all",
            "channel", "channel_catch_all", "total")
    for sb, ab in zip(sim.get("batches", []), act.get("batches", [])):
        for k in keys:
            sv, av = int(sb.get(k, 0) or 0), int(ab.get(k, 0) or 0)
            if sv != av:
                diffs.append({"batch": sb.get("batch"), "field": k,
                              "simulated": sv, "actual": av})
    if sim.get("full_days") != act.get("full_days"):
        diffs.append({"batch": "summary", "field": "full_days",
                      "simulated": sim.get("full_days"),
                      "actual": act.get("full_days")})
    return {
        "consistent": not diffs,
        "is_estimate": bool(diffs),
        "diffs": diffs,
        "inventory": pools,
        "simulated": sim,
        "actual": act,
    }


def apply_ratio(term, chan, term_quota=6, chan_quota=4, cap=10):
    """终端为主、渠道硬封顶 chan_quota（默认 4），总数硬封顶 cap。

    2026-12-14 修（两个真 bug）：
      ① 原写法 `picked_t = term[:cap]` 让终端直接占满 10 格，
         终端 ≥10 家时 `room=0` → **渠道一条都进不来**（实测 10:0，
         被误认为「渠道池枯竭」，其实是配额没预留）。
      ② 一方不足时不会用另一方补满 —— 实测「终端3 + 渠道8」只出 7 条、
         「终端0 + 渠道8」只出 4 条，明明有货却交不满 10 条。

    2026-12-16 收口（渠道向渠道漂移纠偏）：
      - 渠道**单日硬上限** chan_quota（默认 4）：终端不足时**不再**用渠道超额补满；
        宁可 2 终端 + 4 渠道 = 6 条，也不让渠道反客为主。
      - 渠道不足时仍由终端补满 cap（终端不受 chan_quota 限制）。
    """
    _ = term_quota      # 目标值（只用于 dry 打印标签）；终端不受硬限（渠道不足时由终端补满 cap）
    picked_c = list(chan[:chan_quota])
    picked_t = list(term[:max(0, cap - len(picked_c))])
    return picked_t + picked_c, picked_t, picked_c


def build(con, rows, out_path, forms=None, card_date=None):
    card_date = card_date or date.today().isoformat()
    wb = Workbook()
    ws = wb.active
    ws.title = "客户卡-交销售"
    thin = Side(style="thin", color="D0D0D0")
    head_fill = PatternFill("solid", fgColor="F2F2F2")

    ws.append(COLS)
    for c in range(1, len(COLS) + 1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(bold=True, size=10)
        cell.fill = head_fill
        cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for i, r in enumerate(rows, 1):
        site = r["website"] or f"https://{r['domain']}"
        if not site.startswith("http"):
            site = "https://" + site
        ws.append([
            i, priority_of(r), display_name(r), country_of(r["location"], r["domain"]),
            site, (field(r, "company_size") or "未知") + (
                " 人" if (field(r, "company_size") or "").replace("-", "").isdigit() else ""),
            email_cell(r),
            (("（分销渠道）" if (r["bucket"] if "bucket" in r.keys() else "") == "channel_parked"
              else "") + (field(r, "f_what") or what_they_do(r))),
            field(r, "f_pain") or pain_of(r),
            field(r, "f_supplier") or (r["suppliers"] or "—"),
            field(r, "f_hook") or hook_of(r),
            field(r, "f_timing") or "已查、未见明确时机信号",
            field(r, "f_caution") or caution_of(r),
        ])
        row = ws.max_row
        # 网站超链接
        c = ws.cell(row=row, column=5)
        c.hyperlink = site
        c.value = site
        c.font = Font(color="0563C1", underline="single", size=9)
        for col in range(1, len(COLS) + 1):
            cell = ws.cell(row=row, column=col)
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
            cell.alignment = Alignment(wrap_text=True, vertical="top",
                                       horizontal="center" if col in (1, 2, 4, 6) else "left")
            if col != 5:
                cell.font = Font(size=9)

    if forms:
        ws2 = wb.create_sheet("内部-走表单或待核实")
        cols2 = ["#", "公司", "国家", "网站", "这家公司是做什么的", "现有供应商",
                 "联系表单直达", "领英检索", "破冰句（缩短版）"]
        ws2.append(cols2)
        for c in range(1, len(cols2) + 1):
            cell = ws2.cell(row=1, column=c)
            cell.font = Font(bold=True, size=10)
            cell.fill = head_fill
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for i, r in enumerate(forms, 1):
            site = r["website"] or f"https://{r['domain']}"
            if not site.startswith("http"):
                site = "https://" + site
            # 附表必须让销售「点一下就能投」；但链接必须实测可达，不能是拼出来的。
            form_url, is_form = best_contact_url(r)
            link_url = form_url.split("（")[0]
            if not is_form:
                form_url = form_url + "（未找到独立联系页，走首页表单或领英）"
            kw = display_name(r).replace(" ", "%20")
            li_url = (f"https://www.linkedin.com/search/results/people/?keywords={kw}")
            if (r["bucket"] or "") == "channel_parked" and (r["verified_email"] or ""):
                em = r["verified_email"].strip()
                note = r["note"] or ""
                if "待核实" in note or "待核" in note:
                    form_url = f"待核实技术路线（疑工业伺服）{em}｜{form_url}"
                else:
                    form_url = f"渠道（租赁/二手/分销）{em}｜{form_url}"
            elif (r["verify_status"] or "") == "catch_all":
                em = (r["verified_email"] or "").strip()
                note = r["note"] or ""
                # 有公开出处（官网/GitHub org/新闻稿/公司卡）的 catch_all 地址，
                # 真实送达率远高于靠猜前缀撞出来的通配域，销售更容易接受，单列标注。
                PUBLIC = ("公开地址", "GitHub org", "Facebook", "新闻稿", "datasheet",
                          "deep_probe", "/contact")
                if em and any(k in note for k in PUBLIC):
                    form_url = (f"官方公开邮箱 {em}（通配域，建议单发控量）｜{form_url}")
                elif em:
                    form_url = f"通配域猜想 {em}（未验真，控量发）｜{form_url}"
                else:
                    form_url = form_url + "（该域 catch-all 且无公开地址，优先表单）"
            ws2.append([
                i, display_name(r), country_of(r["location"], r["domain"]), site,
                field(r, "f_what") or what_they_do(r),
                field(r, "f_supplier") or (r["suppliers"] or "—"),
                form_url, li_url,
                (field(r, "f_hook") or "—（未做背调，不要套模板句）")[:150],
            ])
            row = ws2.max_row
            c = ws2.cell(row=row, column=4)
            c.hyperlink = site
            c.font = Font(color="0563C1", underline="single", size=9)
            for col_i, url in ((7, link_url), (8, li_url)):
                cc = ws2.cell(row=row, column=col_i)
                if url.startswith("http"):
                    cc.hyperlink = url
                    cc.font = Font(color="0563C1", underline="single", size=9)
            for col in range(1, len(cols2) + 1):
                cell = ws2.cell(row=row, column=col)
                cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
                cell.alignment = Alignment(wrap_text=True, vertical="top",
                                           horizontal="center" if col in (1, 3) else "left")
                if col != 4:
                    cell.font = Font(size=9)
        for i, w in enumerate([4, 22, 9, 24, 38, 14, 34, 30, 56], 1):
            ws2.column_dimensions[get_column_letter(i)].width = w

    widths = [4, 7, 20, 9, 24, 9, 30, 34, 40, 14, 58, 34, 26]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "C2"

    wb.save(out_path)

    # 出卡即记账：今天给出去的，明天不再重复（这是跨天去重的唯一依据）
    # 记账只在正式出卡时做（--commit）。草稿反复出卡不再锁死候选 ——
    # 2026-12-11 事故：收紧门禁前跑过几次草稿，27 条被标 delivered，卡里只有 13 条。
    ids = [r["id"] for r in list(rows) + list(forms or [])]
    if ids and COMMIT:
        con.executemany(
            "UPDATE candidates SET status='delivered', delivered_on=? WHERE id=?",
            [(card_date, i) for i in ids])
        con.commit()
    return out_path


COMMIT = False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-score", type=int, default=0)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD；默认今天（用于次日预览等）")
    ap.add_argument("--commit", action="store_true",
                    help="正式出卡并记账；不加则为草稿（只出 Excel，不改库状态）")
    ap.add_argument("--with-forms", action="store_true",
                    help="内部工作台：把走表单/待核实的列到第二张表。默认不出——销售只收能直发的")
    a = ap.parse_args()
    card_date = a.date or date.today().isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", card_date):
        ap.error("--date 必须为 YYYY-MM-DD")
    global COMMIT
    COMMIT = bool(a.commit)

    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    mode_name, mode_cfg = load_mode()
    card_cfg = mode_cfg.get("card", {})
    cfg_term = int(card_cfg.get("terminal", 6))
    cfg_chan = int(card_cfg.get("channel_cap", 4))
    ca_cap = max(0, int(card_cfg.get("catch_all_cap", 1)))
    anim_cap = max(0, int(card_cfg.get("animatronics_cap", cfg_term)))
    cap = int(card_cfg.get("cap", 10))
    ensure_fill_cols(con)
    _gate = gate_unqualified(con, a.min_score, card_date)
    if _gate:
        print("⛔ 出卡拦截：以下候选已背调+验活，但 bucket 未定性或 location 为空（先定性再出卡）：")
        for _r in _gate:
            print("   #%s %-26s bucket=%-14s location=%s" % (
                _r["id"], display_name(_r)[:24],
                _r["bucket"] or "空", _r["location"] or "空"))
        con.close()
        return 2
    term_pool = [r for r in select(con, a.min_score, card_date) if usable(r)]
    # catch_all 单日全局上限（mode.json card.catch_all_cap，支持 0/1/2）：
    # 优先 terminal，不足的席位才由 channel_parked 的 catch_all 补；入选者置顶保证不被配额截掉
    ca_term = [r for r in select_catch_all_terminal(con, a.min_score, card_date) if usable(r)]
    chan_pool = select_channel_main(con, card_date)
    ca_chan = [r for r in chan_pool if (r["verify_status"] or "") == "catch_all"]
    ca_seats = []
    if ca_cap > 0:
        ca_seats = ca_term[:ca_cap]
        remain = ca_cap - len(ca_seats)
        if remain > 0:
            ca_seats += ca_chan[:remain]
    if ca_seats:
        term_pool = merge_catch_all_seats(term_pool, ca_seats)
    chan_seats = [r for r in ca_seats if (r["bucket"] or "") != "terminal"]
    chan_pool = chan_seats + [r for r in chan_pool if (r["verify_status"] or "") != "catch_all"]
    # 鬼屋/特效/人偶类硬上限（2026-12-21）：按终端+渠道入选顺序计数；超出跳过，由非鬼屋补位
    _an_used = 0
    def _cap_anim(pool):
        nonlocal _an_used
        out = []
        for r in pool:
            if is_animatronics(r):
                if _an_used >= anim_cap:
                    continue
                _an_used += 1
            out.append(r)
        return out
    term_pool = _cap_anim(term_pool)
    chan_pool = _cap_anim(chan_pool)
    _keep_ids = {r["id"] for r in term_pool} | {r["id"] for r in chan_pool}
    ca_seats = [r for r in ca_seats if r["id"] in _keep_ids]
    main_rows, picked_t, picked_c = apply_ratio(
        term_pool, chan_pool, cfg_term, cfg_chan, cap)

    if a.dry:
        _inv = eligible_inventory(con, a.min_score, card_date)
        _inv_ca = _inv["terminal_catch_all"] + _inv["channel_catch_all"]
        print(f"=== 模拟提货（mode={mode_name}｜终端 {cfg_term} : 渠道 ≤{cfg_chan}，封顶 {cap}）===")
        print(f"实际可出卡常规池：非特效终端 {_inv['terminal_non_anim']} / 特效终端 {_inv['terminal_anim']} "
              f"/ 渠道 {_inv['channel_regular']}｜通配候补 {_inv_ca}")
        print(f"池子：终端 {len(term_pool)} 可用 / 真渠道 {len(chan_pool)} 可用")
        print(f"鬼屋/特效上限：{anim_cap} 席（实际入选 {sum(1 for r in main_rows if is_animatronics(r))} 家）")
        if ca_seats:
            print(f"catch_all 单日 {len(ca_seats)}/{ca_cap} 席：")
            for _ca in ca_seats:
                print(f"  #{_ca['id']} {display_name(_ca)}（{_ca['domain']}）")
        else:
            print(f"catch_all 单日上限 {ca_cap} 席：无")
        print(f"主表提货 {len(main_rows)} 条 = 终端 {len(picked_t)} + 渠道 {len(picked_c)}")
        for r in picked_t:
            print(f"  [终端]{priority_of(r)} {display_name(r)[:26]:<28}"
                  f"{(r['domain'] or '')[:22]:<24}{field(r,'verified_email') or ''}")
        for r in picked_c:
            print(f"  [渠道]{priority_of(r)} {display_name(r)[:26]:<28}"
                  f"{(r['domain'] or '')[:22]:<24}{field(r,'verified_email') or ''}")
        left = (len(term_pool) - len(picked_t)) + (len(chan_pool) - len(picked_c))
        print(f"留库安全垫：{left} 条（次日优先）")
        print(f"附表候选：{len([r for r in select_form(con, card_date) if usable(r)])} 条")
        con.close()
        return

    # 附表只在内部工作台出现；销售交付卡里一律没有
    forms = [r for r in select_form(con, card_date) if usable(r)] if a.with_forms else []
    rows = main_rows
    if not rows and not forms:
        print("今天没有达标候选。")
        con.close()
        return

    # 命名按客户要求：客户卡-YYYY-MM-DD.xlsx，每天一份新的
    out = ROOT / "02-线索" / f"客户卡-{card_date}.xlsx"
    build(con, rows, out, forms, card_date)
    print(f"生成 {out.name}")
    print(f"  主表（有邮箱，可直发）{len(rows)} 条")
    for r in rows:
        print(f"    {priority_of(r)}  {display_name(r)[:24]:<26}{(r['domain'] or ''):<22}"
              f"{clean(field(r, 'verified_email') or r['emails'])[:30]}")
    if forms:
        print(f"  附表（通配域公开地址 / 仅表单）{len(forms)} 条")
        for r in forms:
            print(f"    ·   {display_name(r)[:24]:<26}{(r['domain'] or ''):<22}舵机词{r['servo_hits']}")

    total = len(rows) + len(forms)
    short = max(0, cap - total)
    if short:
        print(f"\n⚠ 合计 {total} 条，距 {cap} 条还差 {short}")
        print("  结构原因：见 00-方案/14-日更管线.md「为什么到不了 10 条」")
    con.close()


if __name__ == "__main__":
    sys.exit(main())
