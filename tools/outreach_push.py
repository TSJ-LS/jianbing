"""二阶段 · 开发信硬质检 + 写入卡内 Sheet + IMAP 推草稿箱

用法：
    python tools/outreach_push.py --date 2026-12-15 --dry-run      # 只质检 + 写 Excel，不碰邮箱
    python tools/outreach_push.py --date 2026-12-15                # 质检通过 → 推草稿箱 + 写 Excel
    python tools/outreach_push.py --push-test you@example.com      # 单推 1 封测试草稿到自己邮箱
    python tools/outreach_push.py --sync-sent                      # 扫 Sent 近 7 天，回填 sent_on

质量红线（不通过直接拦，绝不推）：
  - 纯文本：不许 HTML 标签、不许 http(s):// 链接
  - 主题禁词：sourcing / inquiry / RFQ / quote / order
  - 正文禁词：factory / manufacturer / best price / cheap / free sample / guarantee / feetech / dspower / 德晟 / 飞特 / whatsapp
  - 禁编造：具体大货 pcs 数、% 降本承诺、± 公差
  - 词数 ≤105（ceo_large / pr_redirect ≤78）；问号恰好 1 个（不含退订句）
  - kgf/kg 必须与 V 同句
  - 10 月后正文不得出现当年年份（如 2026）
  - 必含 BianJie、robotreal.cn、Reply "no" 退订句与固定落款
"""
import argparse
import imaplib
import json
import re
import sqlite3
import ssl
import sys
import time
from datetime import date, datetime, timedelta
from email import message_from_bytes
from email.header import Header, decode_header, make_header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
OUT_DIR = ROOT / "02-线索"
ENV = ROOT / ".env"

BANNED_SUBJECT = ["sourcing", "inquiry", "rfq", "quote", "order"]
BANNED_BODY = ["factory", "manufacturer", "best price", "cheap", "free sample",
               "guarantee", "feetech", "dspower", "德晟", "飞特", "whatsapp",
               "we make", "we manufacture", "we produce",
               "free", "discount", "lowest price", "special offer", "promotion",
               "limited time", "act now", "risk-free", "no obligation", "100%",
               "wholesale price", "unsubscribe", "opt-out", "opt out",
               "click here", "buy now"]
SUBJECT_CAPS_WHITELIST = {"RS485", "DAP", "VAT", "EORI", "PTZ", "HV", "RC", "OEM",
                          "PWM", "TTL", "MOQ", "B2B"}
SIG_MARK = "\nBest,"
SIGNATURE = "Shenzhen BianJie Robotics Technology Co., Ltd. | robotreal.cn"
UNSUB_VARIANTS = [
    'Not relevant? Reply "no" and I won\'t follow up.',
    'If this isn\'t on your radar, a quick "no" stops any follow-up.',
    'Not a fit? A one-word "no" is enough and I won\'t write again.',
    'If you would rather not hear from me, a short "no" is all it takes.',
]

# 欧盟标准 VAT（按国别关键字，小写匹配）—— 渠道信写「reclaim the XX% VAT」必须对得上
VAT_BY_COUNTRY = {
    "germany": 19, "deutschland": 19, "德国": 19,
    "france": 20, "法国": 20,
    "italy": 22, "italia": 22, "意大利": 22,
    "spain": 21, "西班牙": 21,
    "netherlands": 21, "荷兰": 21,
    "belgium": 21, "belgique": 21, "比利时": 21,
    "austria": 20, "奥地利": 20,
    "poland": 23, "波兰": 23,
    "portugal": 23, "葡萄牙": 23,
    "sweden": 25, "瑞典": 25,
    "denmark": 25, "丹麦": 25,
    "finland": 24, "芬兰": 24,
    "ireland": 23, "爱尔兰": 23,
    "czech": 21, "捷克": 21,
    "greece": 24, "希腊": 24,
    "hungary": 27, "匈牙利": 27,
    "romania": 19, "罗马尼亚": 19,
    "croatia": 25, "克罗地亚": 25,
    "slovakia": 20, "斯洛伐克": 20,
    "slovenia": 22, "斯洛文尼亚": 22,
    "lithuania": 21, "立陶宛": 21,
    "latvia": 21, "拉脱维亚": 21,
    "estonia": 22, "爱沙尼亚": 22,
    "luxembourg": 17, "卢森堡": 17,
}


def vat_rate(country):
    c = (country or "").lower()
    for k, v in VAT_BY_COUNTRY.items():
        if k in c:
            return v
    return None


QA_DEFAULT_MAX_WORDS = 105
QA_CEO_LARGE_MAX_WORDS = 78


# ─────────────────────────── 工具 ───────────────────────────
def load_env():
    env = {}
    for line in ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip()
    return env


def content_of(body):
    """正文（剔除签名与退订句）"""
    text = body.split(SIG_MARK)[0]
    for v in UNSUB_VARIANTS:
        text = text.replace(v, "")
    return text.strip()


def sentences(text):
    t = re.sub(r"^\s*Hi[^,\n]*,\s*", "", text, flags=re.M)
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", t) if s.strip()]


# ─────────────────────────── 硬质检 ───────────────────────────
def qa_check(subject, body, persona="", today=None, country="", require_private_label=True,
             needs_referral_cta=False, sku_price_tag="", context_text=""):
    today = today or date.today()
    err = []
    content = content_of(body)
    low = body.lower()

    if re.search(r"<[^>]+>", body):
        err.append("含 HTML 标签")
    if re.search(r"https?://", body):
        err.append("含 http(s) 链接")

    for w in BANNED_SUBJECT:
        if re.search(r"\b" + w + r"\b", subject, re.I):
            err.append("主题禁词：%s" % w)
    if re.search(r"[!$%]", subject):
        err.append("主题含 ! $ %")
    if re.match(r"^\s*(re|fwd)\s*:", subject, re.I):
        err.append("主题伪造回复前缀 (re:/fwd:)")
    for tok in re.findall(r"\b[A-Z]{4,}\b", subject):
        if tok not in SUBJECT_CAPS_WHITELIST:
            err.append("主题全大写词：%s" % tok)
    for w in BANNED_BODY:
        if w in low:
            err.append("正文禁词：%s" % w)
    if not body.isascii():
        bad = sorted({c for c in body if ord(c) > 127})[:5]
        err.append("含非 ASCII 字符：%s（须纯 ASCII，kgf·cm→kgf-cm）" % "".join(bad))
    if not subject.isascii():
        err.append("主题含非 ASCII 字符")
    dom_n = body.lower().count("robotreal.cn")
    if dom_n != 1:
        err.append("robotreal.cn 出现 %d 次（须仅落款 1 次）" % dom_n)

    if re.search(r"\b(50|100|200|500)\s*pcs\b", body, re.I):
        err.append("编造大货 pcs 数")
    if re.search(r"%\s*(below|under|cheaper|off)", body, re.I):
        err.append("百分比降本承诺")
    if "±" in body:
        err.append("未实测公差 ±")
    if re.search(r"\b1000\s*kgf", body, re.I):
        err.append("未确认参数 1000 kgf·cm")
    if re.search(r"\b20\s*kg", body, re.I):
        if re.search(r"\b28\s*kgf", body, re.I) or not re.search(r"\b22\s*kgf", body, re.I):
            err.append("20kg 级须按独立站 specs 写 22 kgf-cm at 6.0V / 24 kgf-cm at 7.4V（非 24/28）")
    if re.search(r"arriv\w*\s+in\s+7\s+days", body, re.I):
        err.append("时效写 arrive in 7 days → 改 ship/dispatch within 7 days")
    if re.search(r"\b250\s+times\b|\bthousand\s+servo\b|\d+\s+servo\s+results|mentions[^.]*\d+",
                 body, re.I):
        err.append("网页词频话术")
    if re.search(r"^\s*Hi,\s*$", body, re.M):
        err.append("无具名收件人须写 Hi [Company] team,")

    limit = QA_CEO_LARGE_MAX_WORDS if persona in ("mfr_ceo_large", "pr_redirect") else QA_DEFAULT_MAX_WORDS
    words = len(content.split())
    if words > limit:
        err.append("词数 %d > %d" % (words, limit))
    q = content.count("?")
    if q != 1:
        err.append("问号必须恰好 1 个（实际 %d）" % q)
    n_send = content.count("I can send")
    if n_send > 1:
        err.append("I can send 出现 %d 次（最多 1）" % n_send)

    for s in sentences(content):
        if re.search(r"kgf|\bkg\b", s, re.I) and not re.search(r"\d\s*V\b|Volt", s, re.I):
            err.append("kgf/kg 未同句带电压：%s" % s[:40])

    if today.month >= 10 and str(today.year) in content:
        err.append("正文出现当年年份 %d" % today.year)

    if "BianJie" not in content:
        err.append("缺 BianJie")
    if not any(v in body for v in UNSUB_VARIANTS):
        err.append("缺退订句（须为 4 组变体之一）")
    if SIGNATURE not in body:
        err.append("缺固定落款")
    # 2026-12-16 晚：结尾问号焊死 —— 正文最后一句必须是 CTA 问句（I can send 不能绕过）
    if not content.rstrip().endswith("?"):
        err.append("缺 CTA：正文最后须是问句（以 ? 结尾；I can send 不能绕过）")

    # 双轨话术不串台：渠道商只写 mixed-model restocks，终端只写 small-batch repeat runs
    if persona == "channel":
        if "small-batch repeat runs" in low:
            err.append("渠道商不写 small-batch repeat runs（用 mixed-model restocks）")
    else:
        if "mixed-model restocks" in low:
            err.append("终端不写 mixed-model restocks（用 small-batch repeat runs）")

    # 发货时效（2026-12-17 统一口径：全批只用 dispatch within 7 days）
    if not re.search(r"\bdispatch(?:es|ed)?\b[^.]*within\s+7\s+days", content, re.I):
        err.append("缺发货时效 dispatch within 7 days（统一用 dispatch，不用 ship）")
    if re.search(r"\b(ship|ships|shipped|shipping)\b(?:\s+[A-Za-z0-9\-]+){0,2}\s+within\s+7\s+days", content, re.I):
        err.append("发货措辞不统一：请写 dispatch within 7 days（不用 ship）")

    # VAT：税率必须等于该国标准税率（德 19 / 法 20 / 意 22 / 比 21 …）；国别未知或非欧盟不许写 VAT
    _rate = vat_rate(country)
    for _m in re.finditer(r"(\d+)\s*%\s*vat", low):
        _got = int(_m.group(1))
        if _rate is None:
            err.append("国别未知/非欧盟（%s）却写 %d%% VAT" % (country or "空", _got))
        elif _got != _rate:
            err.append("%d%% VAT 与国别不符（%s 应为 %d%%）" % (_got, country or "空", _rate))

    # 渠道商三件套（2026-12-16 审稿）：必须带「具体扭矩+电压规格」+「private label」+ 欧盟「DAP + EORI + 国别 VAT」
    if persona == "channel":
        # 2026-12-16 微调：只要「同句含 kgf-cm + 电压」的独立站规格（任一型号即可），
        # 不写死 22/24（避免误拦 TTL 总线机器人分销商）；只有正文提 "20 kg" 时才由上方条件规则要求 22/24
        _spec_ok = any(
            re.search(r"\b\d+(?:\.\d+)?\s*kgf(?:-|\u00b7|\s)?cm", _s, re.I)
            and re.search(r"\d+(?:\.\d+)?\s*v\b", _s, re.I)
            for _s in sentences(content)
        )
        if not _spec_ok:
            err.append("渠道商缺独立站规格（同句含 kgf-cm + 电压，如 22 kgf-cm at 6.0V）")
        if require_private_label and not re.search(r"private[\s-]?label|own\s+(?:brand|label)", low):
            err.append("渠道商缺 private label（贴牌）")
        if _rate is not None:
            if not re.search(r"\bdap\b", low):
                err.append("欧盟渠道商缺 DAP")
            if not re.search(r"\beori\b", low):
                err.append("欧盟渠道商缺 EORI")

    first2 = " ".join(sentences(content)[:2])
    if "BianJie" not in first2:
        err.append("身份未在第 2 句内亮明")

    # ── 2026-12-18 代码固化：4 道硬交叉校验（从 08:15 Prompt 搬到代码）──
    # 1) SO-101 / STS3215 / LeRobot：所选 SKU 必须是 TTL 且电压覆盖 12V
    _ctx_all = ("%s %s %s" % (context_text or "", subject or "", body or "")).lower()
    if re.search(r"so-?101|sts\s*3215|lerobot", _ctx_all):
        _pid = (sku_price_tag or "").split("|")[0].strip()
        if not _pid:
            _m = re.search(r"\b(?:DS|ST)-[A-Za-z0-9-]+\b", body or "")
            _pid = _m.group(0) if _m else ""
        if _pid:
            try:
                import outreach_route as _or
                _prod = next((p for p in _or.load_products() if p.get("id") == _pid), None)
            except Exception:
                _prod = None
            if _prod is None:
                err.append("SO-101 12V/TTL 校验：找不到型号 %s" % _pid)
            else:
                _sp = _prod.get("specs") or {}
                _comm = str(_sp.get("comm") or _prod.get("comm") or "").upper()
                _volt = _sp.get("voltage") or _prod.get("voltage") or ""
                if "TTL" not in _comm:
                    err.append("SO-101 12V/TTL 校验：%s 协议为 %s（须 TTL）" % (_pid, _comm or "空"))
                try:
                    import outreach_route as _or2
                    _okv = _or2.voltage_covers(_volt, 12.0)
                except Exception:
                    _okv = ("12V" in str(_volt).upper())
                if not _okv:
                    err.append("SO-101 12V/TTL 校验：%s 电压不覆盖 12V（%s）" % (_pid, _volt))

    # 2) mfr_ceo_large / pr_redirect：正文 + sku_price_tag 双检，禁推具体型号
    if persona in ("mfr_ceo_large", "pr_redirect"):
        _sku_m = re.search(r"\b(?:DS-[A-Z0-9][A-Z0-9-]*|ST-[0-9][A-Z0-9-]*|FS[0-9]+[A-Z0-9-]*)\b", body or "", re.I)
        if _sku_m:
            err.append("%s 禁推具体型号：正文出现 %s" % (persona, _sku_m.group(0)))
        if (sku_price_tag or "").strip():
            err.append("%s 禁推具体型号：sku_price_tag=%s" % (persona, sku_price_tag))

    # 3) 非采购邮（marketing/press/pr/formazione/formation/training）强制转介 CTA
    if needs_referral_cta:
        _sents = sentences(content)
        _lastq = _sents[-1] if _sents else ""
        if not re.search(r"\b(forward|pass|point|right person|who handles|connect|direct)\b", _lastq, re.I):
            err.append("非采购邮缺转介 CTA（结尾问句须含 forward/pass/point/right person/who handles/connect/direct）")

    # 4) 自述语病：仅允许 I'm Suzhi Ou at / Suzhi Ou here at（拦 Suzhi Ou at/with）
    for _line in (body or "").splitlines():
        if re.search(r"\bSuzhi Ou (?:at|with)\b", _line, re.I):
            if not re.search(r"\bI'm Suzhi Ou at\b|\bSuzhi Ou here at\b", _line, re.I):
                err.append("自述语病：仅可用 I'm Suzhi Ou at 或 Suzhi Ou here at（勿写 Suzhi Ou at/with）")
                break

    # 5) 防水/IP 等级交叉校验：官方未标明 IP 等级时不得写 IP65/IP67/IP68/IPX\\d
    _ip_claims = sorted({m.group(0).upper() for m in re.finditer(r"\bIP(?:65|67|68|X\d+)\b", body or "", re.I)})
    if _ip_claims:
        _pid = (sku_price_tag or "").split("|")[0].strip()
        _sku_ids = [_pid] if _pid else []
        if not _sku_ids:
            _sku_ids = list(dict.fromkeys(
                m.group(0) for m in re.finditer(r"\b(?:DS|ST|FS)[A-Za-z0-9][A-Za-z0-9-]*", body or "", re.I)))
        _sku_blobs = []
        try:
            import outreach_route as _or_ip
            _by_id = {p.get("id"): p for p in _or_ip.load_products() if isinstance(p, dict)}
            for _sid in _sku_ids:
                _pr = _by_id.get(_sid) or _by_id.get(_sid.upper())
                if _pr is not None:
                    _sku_blobs.append(json.dumps(_pr, ensure_ascii=False).upper())
        except Exception:
            _sku_blobs = []
        if not any(all(_cl in _blob for _cl in _ip_claims) for _blob in _sku_blobs):
            err.append("所选型号未标明该 IP 防护等级（官方无等级时统一写 waterproof）")

    return err


_QA_WARNING_PATTERNS = (
    (r"not a (?:\d+\s*g\s+)?drop-in", "not a drop-in"),
    (r"not a direct replacement", "not a direct replacement"),
    (r"doesn'?t fit", "doesn't fit"),
    (r"won'?t fit", "won't fit"),
    (r"not compatible with", "not compatible with"),
)


def qa_warnings(subject, body, sku_price_tag="", context_text="", caution_text=""):
    """v3.4：独立软提醒（不改变 qa_check 签名/通过逻辑）。
    包含：型号错配自我否定措辞、1/5 大比例转向尺度、驱动路线存疑。"""
    text = "%s\n%s" % (subject or "", body or "")
    out = []
    for pat, label in _QA_WARNING_PATTERNS:
        if re.search(pat, text, re.I):
            out.append("疑似型号错配：%s" % label)

    # 1/5 大比例 RC 车转向：小扭矩/轻量标准舵机不适合转向位
    if re.search(r"\b1\s*/\s*5\b", text, re.I) and re.search(r"\bsteering\b", body or "", re.I):
        _pid = (sku_price_tag or "").split("|")[0].strip()
        if not _pid:
            _m = re.search(r"\b(?:DS|ST|FS)[A-Za-z0-9][A-Za-z0-9-]*", body or "", re.I)
            _pid = _m.group(0) if _m else ""
        if _pid:
            try:
                import outreach_route as _or_w
                _prod = next((p for p in _or_w.load_products() if p.get("id") == _pid), None)
                if _prod is not None:
                    _tr = str((_prod.get("specs") or {}).get("stall_torque") or
                              (_prod.get("specs") or {}).get("rated_torque") or "")
                    _nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", _tr)]
                    _torque = max(_nums) if _nums else None
                    _weight = _or_w._product_weight(_prod)
                    if ((_torque is not None and _torque < 40.0)
                            or (_weight is not None and _weight < 100.0)):
                        out.append("1/5 大比例车转向需巨型高扭舵机，64g 标准舵机建议改切油门/刹车位")
            except Exception:
                pass

    # 驱动路线存疑（无刷/步进/液压/未必换小型舵机）：未用条件句或转介问句则提醒先核实
    _caution = caution_text or context_text or ""
    if re.search(r"无刷|步进|液压|未必换小型舵机", _caution):
        _conditional = re.search(r"\bif\b[^.\n?]{0,160}\buses?\b", body or "", re.I)
        _referral = re.search(
            r"\b(?:who\s+handles|point\s+me|right\s+person|forward|pass\s+this|connect\s+me|"
            r"direct\s+me|refer(?:ral)?)\b", body or "", re.I)
        if not _conditional and not _referral:
            out.append("驱动路线存疑，建议先核实是否使用舵机或改转介话术")
    return out


def _qa_status_with_warnings(base_status, warns):
    """P2-11：Excel qa_status 保留具体命中短语，与工作台透传明细对齐。"""
    details = []
    has_mismatch = False
    for w in warns or []:
        if "疑似型号错配" in str(w):
            has_mismatch = True
        d = w.split("：", 1)[1] if "：" in w else str(w)
        if d and d not in details:
            details.append(d)
    if not details:
        return base_status
    if has_mismatch:
        tag = "疑似型号错配：%s，人工复核" % "、".join(details)
    else:
        tag = "%s，人工复核" % "、".join(details)
    if base_status == "通过":
        return "通过（%s）" % tag
    return "%s；%s" % (base_status, tag)


# ─────────────────────────── 数据库 ───────────────────────────
def ensure_schema(con):
    con.executescript("""
    CREATE TABLE IF NOT EXISTS outreach_drafts (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      candidate_id INTEGER, root_domain TEXT, recipient_email TEXT,
      route_persona TEXT, angle TEXT, hook_source TEXT,
      hook_type TEXT DEFAULT '', sku_price_tag TEXT DEFAULT '', gate_tag TEXT DEFAULT '',
      subject TEXT, body TEXT, qa_passed INTEGER DEFAULT 0, qa_errors TEXT DEFAULT '',
      card_date TEXT, imap_pushed_on TEXT, status TEXT DEFAULT 'draft',
      created_at TEXT DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(candidate_id, recipient_email));
    CREATE TABLE IF NOT EXISTS unsubscribe_blacklist (
      email TEXT UNIQUE, root_domain TEXT, added_on TEXT, reason TEXT);
    """)
    # 2026-12-16 晚：出口归因 3 标签（旧库自动补列）
    have = {r[1] for r in con.execute("PRAGMA table_info(outreach_drafts)")}
    for col in ("hook_type", "sku_price_tag", "gate_tag"):
        if col not in have:
            con.execute("ALTER TABLE outreach_drafts ADD COLUMN %s TEXT DEFAULT ''" % col)
    con.commit()


def upsert_draft(con, d):
    con.execute("""
      INSERT INTO outreach_drafts
        (candidate_id, root_domain, recipient_email, route_persona, angle, hook_source,
         hook_type, sku_price_tag, gate_tag,
         subject, body, qa_passed, qa_errors, card_date, status)
      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(candidate_id, recipient_email) DO UPDATE SET
        route_persona=excluded.route_persona, angle=excluded.angle,
        hook_source=excluded.hook_source, subject=excluded.subject, body=excluded.body,
        hook_type=excluded.hook_type, sku_price_tag=excluded.sku_price_tag,
        gate_tag=excluded.gate_tag,
        qa_passed=excluded.qa_passed, qa_errors=excluded.qa_errors, card_date=excluded.card_date,
        status=CASE WHEN outreach_drafts.imap_pushed_on IS NOT NULL
                    THEN outreach_drafts.status ELSE excluded.status END
    """, (d["candidate_id"], d.get("root_domain", ""), d["recipient_email"],
          d.get("route_persona"), d.get("angle"), d.get("hook_source"),
          d.get("hook_type") or "", d.get("sku_price_tag") or "", d.get("gate_tag") or "",
          d["subject"], d["body"], 1 if not d["qa_errors"] else 0,
          "; ".join(d["qa_errors"]), d["card_date"],
          "qa_failed" if d["qa_errors"] else "draft"))
    con.commit()


# ─────────────────────────── Excel ───────────────────────────
def write_sheet(card_path, rows):
    from openpyxl import load_workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = load_workbook(card_path)
    if "首封开发信" in wb.sheetnames:
        del wb["首封开发信"]
    ws = wb.create_sheet("首封开发信")
    cols = ["#", "公司", "收件人", "邮箱", "路由视角", "邮件主题", "开发信正文", "质检状态", "草稿箱状态", "归因标签"]
    thin = Side(style="thin", color="D0D0D0")
    fill = PatternFill("solid", fgColor="F2F2F2")
    ws.append(cols)
    for c in range(1, len(cols) + 1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(bold=True, size=10)
        cell.fill = fill
        cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    widths = [4, 22, 16, 30, 16, 30, 78, 22, 14, 30]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w

    for i, r in enumerate(rows, 1):
        ws.append([i, r["company"], r.get("recipient_name") or "", r["email"],
                   r["persona_label"], r.get("subject") or "", r.get("body") or "",
                   r["qa_status"], r["draft_status"], r.get("attr_tags") or ""])
        row = ws.max_row
        est = max(1, len((r.get("body") or "").splitlines())
                  + (len(r.get("body") or "") // 78))
        ws.row_dimensions[row].height = min(300, max(30, est * 14))
        for col in range(1, len(cols) + 1):
            cell = ws.cell(row=row, column=col)
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
            cell.alignment = Alignment(wrap_text=True, vertical="top",
                                       horizontal="center" if col in (1, 5, 8, 9) else "left")
            if col == 7:
                cell.font = Font(size=9)
        if r.get("qa_warning"):
            c8 = ws.cell(row=row, column=8)
            c8.fill = PatternFill("solid", fgColor="FFF2CC")
            c8.font = Font(size=10, bold=True, color="9C6500")
    wb.save(card_path)


# ─────────────────────────── IMAP ───────────────────────────
def imap_connect(env):
    M = imaplib.IMAP4_SSL(env["MAIL_IMAP_HOST"], int(env.get("MAIL_IMAP_PORT", "993")),
                          ssl_context=ssl.create_default_context(), timeout=30)
    M.login(env["MAIL_USER"], env["MAIL_PASS"])
    return M


def find_folder(M, flag, hint_words=()):
    """按 IMAP 标志（\\Drafts / \\Sent）或名字找文件夹，返回 modified-UTF7 原始名"""
    typ, data = M.list()
    for raw in data or []:
        line = raw.decode(errors="ignore")
        m = re.match(r'\((?P<flags>[^)]*)\)\s+"?[^"]*"?\s+"?(?P<name>.+?)"?\s*$', line)
        if not m:
            continue
        flags, name = m.group("flags"), m.group("name")
        if flag.lower() in flags.lower():
            return name
    for raw in data or []:
        line = raw.decode(errors="ignore")
        if any(w in line.lower() for w in hint_words):
            m = re.search(r'"([^"]+)"\s*$', line)
            if m:
                return m.group(1)
    return None


def build_msg(env, to_addr, subject, body):
    msg = MIMEText(body, "plain", "utf-8")
    from_email = env["MAIL_USER"]
    sender_name = env.get("MAIL_SENDER_NAME") or "BianJie"
    msg["From"] = formataddr((str(Header(sender_name, "utf-8")), from_email))
    msg["To"] = to_addr
    msg["Subject"] = Header(subject, "utf-8")
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=from_email.split("@")[-1])
    msg["MIME-Version"] = "1.0"
    return msg.as_bytes()


def append_draft(M, folder, raw):
    typ, data = M.append('"' + folder + '"', "\\Draft",
                         imaplib.Time2Internaldate(time.time()), raw)
    return typ


def find_existing(M, folder, needle):
    """草稿箱里是否已有同一主题

    阿里云 IMAP 的 SEARCH HEADER 对非 ASCII 主题返回 BAD，
    所以拉全部草稿头到本地解码比对（草稿箱量很小，代价可忽略）。
    """
    import email as _email
    from email.header import decode_header, make_header

    M.select('"' + folder + '"', readonly=True)
    typ, data = M.search(None, "ALL")
    if typ != "OK" or not data or not data[0]:
        return []
    hits = []
    for mid in data[0].split():
        t, msg = M.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
        if t != "OK" or not msg or not msg[0]:
            continue
        h = _email.message_from_bytes(msg[0][1])
        try:
            subj = str(make_header(decode_header(h.get("Subject", ""))))
        except Exception:
            subj = str(h.get("Subject", ""))
        if needle.strip().lower() in subj.strip().lower():
            hits.append(mid)
    return hits


# ─────────────────────────── 推送 ───────────────────────────
def attr_tags_of(d):
    """出口归因 3 标签（2026-12-16 晚）：开场骨架类型 / 所推 SKU 与美元价位档 / 切入的行业门槛"""
    parts = []
    if d.get("hook_type"):
        parts.append("hook=%s" % d["hook_type"])
    if d.get("sku_price_tag"):
        parts.append("sku=%s" % d["sku_price_tag"])
    if d.get("gate_tag"):
        parts.append("gate=%s" % d["gate_tag"])
    return " | ".join(parts)


def hook_quota_errors(dr, max_each=3, batch_max=10):
    """同批 hook_type 配额硬锁：批次 ≤10 封时任意单一 hook_type ≤3 封；返回 {candidate_id: [err]}"""
    out = {}
    if len(dr) > batch_max:
        return out
    counts = {}
    for d in dr:
        ht = (d.get("hook_type") or "").strip()
        if ht:
            counts[ht] = counts.get(ht, 0) + 1
    for ht, n in counts.items():
        if n > max_each:
            for d in dr:
                if (d.get("hook_type") or "").strip() == ht:
                    out.setdefault(d["candidate_id"], []).append(
                        "同批 hook_type=%s 共 %d 封 > %d 上限" % (ht, n, max_each))
    return out


def sku_quota_errors(dr, max_each=4, batch_max=10):
    """单 SKU 集中度硬锁（2026-12-17 晚）：批次 ≤10 封时同一型号（sku_price_tag 的 | 前半段）
    最多出现 4 封，防再出现 7/10 全堆 DS-S015M 的偷懒现象。"""
    out = {}
    if len(dr) > batch_max:
        return out
    counts = {}
    for d in dr:
        sku = (d.get("sku_price_tag") or "").split("|")[0].strip()
        if sku:
            counts[sku] = counts.get(sku, 0) + 1
    for sku, n in counts.items():
        if n > max_each:
            for d in dr:
                if (d.get("sku_price_tag") or "").split("|")[0].strip() == sku:
                    out.setdefault(d["candidate_id"], []).append(
                        "同批单一 SKU %s 共 %d 封 > %d 上限" % (sku, n, max_each))
    return out


def push_all(con, env, todo_date, drafts_json, dry_run=False):
    todo = json.loads((OUT_DIR / ("_outreach_todo_%s.json" % todo_date.replace("-", ""))).read_text(encoding="utf-8"))
    dr = json.loads(Path(drafts_json).read_text(encoding="utf-8"))
    by_cid = {d["candidate_id"]: d for d in dr}
    today = date.fromisoformat(todo_date)

    # 同批次相似度门禁：两两正文（剔除签名）difflib 相似度必须 < 40%
    import difflib
    sim_err = {}
    names = {t["candidate_id"]: t["company"] for t in todo["drafts"]}
    for i in range(len(dr)):
        for j in range(i + 1, len(dr)):
            a = content_of(dr[i]["body"]).lower()
            b = content_of(dr[j]["body"]).lower()
            ratio = difflib.SequenceMatcher(None, a, b).ratio()
            if ratio >= 0.40:
                sim_err.setdefault(dr[i]["candidate_id"], []).append(
                    "与 %s 相似度 %.0f%% >= 40%%" % (names.get(dr[j]["candidate_id"], "?"), ratio * 100))
                sim_err.setdefault(dr[j]["candidate_id"], []).append(
                    "与 %s 相似度 %.0f%% >= 40%%" % (names.get(dr[i]["candidate_id"], "?"), ratio * 100))

    # 同批 hook_type 配额硬锁 + 单 SKU 集中度硬锁（2026-12-17）
    hook_err = hook_quota_errors(dr)
    sku_err = sku_quota_errors(dr)

    rows = []
    M = None
    folder = None
    if not dry_run:
        M = imap_connect(env)
        folder = find_folder(M, "\\Drafts", ("drafts",))
        if not folder:
            raise SystemExit("找不到草稿箱（\\Drafts）")

    for t in todo["drafts"]:
        cid = t["candidate_id"]
        d = by_cid.get(cid)
        if not d:
            rows.append(dict(company=t["company"], email=t["recipient_email"],
                             recipient_name=t.get("recipient_name") or "", persona_label=t["route_label"],
                             subject="", body="", qa_status="未生成草稿", draft_status="-", attr_tags=""))
            continue
        _ctx_text = " ".join(str(x) for x in (
            t.get("company", ""), t.get("recipient_title", ""),
            t.get("route_label", ""),
            json.dumps(t.get("context") or {}, ensure_ascii=False),
        ) if x)
        errs = qa_check(d["subject"], d["body"], t["route_persona"], today=today,
                        country=t.get("country", ""),
                        require_private_label=d.get("require_private_label", True),
                        needs_referral_cta=bool(t.get("needs_referral_cta")),
                        sku_price_tag=d.get("sku_price_tag") or "",
                        context_text=_ctx_text)
        errs = list(errs) + sim_err.get(cid, []) + hook_err.get(cid, []) + sku_err.get(cid, [])
        _warns = qa_warnings(d["subject"], d["body"], sku_price_tag=d.get("sku_price_tag") or "",
                             context_text=_ctx_text,
                             caution_text=(t.get("context") or {}).get("f_caution") or "") if not errs else []
        rec = {**d, "candidate_id": cid, "route_persona": t["route_persona"],
               "angle": t.get("angle") or d.get("angle")}
        rec["qa_errors"] = errs
        rec["card_date"] = todo_date
        rec["root_domain"] = t.get("root_domain", "")
        upsert_draft(con, rec)

        pushed = con.execute("""SELECT imap_pushed_on FROM outreach_drafts
             WHERE candidate_id=? AND recipient_email=?""", (cid, d["recipient_email"])).fetchone()
        already = bool(pushed and pushed[0])

        status = "质检通过"
        if errs:
            status = "质检未通过：%s" % "; ".join(errs)
        elif dry_run:
            status = "质检通过（dry-run 未推）"
        elif already:
            status = "已推草稿箱（幂等跳过）"
        else:
            raw = build_msg(env, d["recipient_email"], d["subject"], d["body"])
            typ = append_draft(M, folder, raw)
            if typ == "OK":
                con.execute("""UPDATE outreach_drafts SET imap_pushed_on=?, status='pushed'
                     WHERE candidate_id=? AND recipient_email=?""",
                            (datetime.now().isoformat(timespec="seconds"), cid, d["recipient_email"]))
                con.commit()
                status = "已推草稿箱"
            else:
                status = "推送失败 typ=%s" % typ

        _qa_status = status if errs else (t.get("review_note") or "通过")
        if not errs and _warns:
            _qa_status = _qa_status_with_warnings(_qa_status, _warns)
        rows.append(dict(company=t["company"], email=d["recipient_email"],
                         recipient_name=t.get("recipient_name") or "",
                         persona_label=t["route_label"], subject=d["subject"], body=d["body"],
                         qa_status=_qa_status, qa_warning=bool(_warns),
                         draft_status=status, attr_tags=attr_tags_of(d)))

    for m in todo.get("blocked", []):
        rows.append(dict(company=m.get("company"), email=m.get("recipient_email") or m.get("email") or "",
                         recipient_name="", persona_label="阻断（blocked）",
                         subject="", body="", qa_status="blocked：%s" % m.get("reason", ""),
                         draft_status="未推", attr_tags=""))

    if M:
        M.logout()
    card = OUT_DIR / ("客户卡-%s.xlsx" % todo_date)
    if card.exists():
        write_sheet(card, rows)
    else:
        print("⚠ 找不到卡 %s，跳过写 Sheet" % card)
    return rows


def push_test(env, to_addr, drafts_json):
    """单推 1 封测试草稿（主题加 [TEST]，只推到自己邮箱）"""
    dr = json.loads(Path(drafts_json).read_text(encoding="utf-8"))
    if not dr:
        print("没有可用的测试草稿（drafts JSON 为空）")
        return 1
    d = dr[0]
    M = imap_connect(env)
    folder = find_folder(M, "\\Drafts", ("drafts",))
    if not folder:
        print("找不到草稿箱（\\Drafts）")
        M.logout()
        return 1
    subj = "[TEST] " + d["subject"]
    if find_existing(M, folder, subj):
        print("✓ 草稿箱里已有同一 [TEST] 主题，幂等跳过（不重复推）")
        M.logout()
        return 0
    raw = build_msg(env, to_addr, subj, d["body"])
    typ = append_draft(M, folder, raw)
    print("append →", typ, "| folder:", folder)
    if typ != "OK":
        print("推送测试草稿失败：typ=%s" % typ)
        M.logout()
        return 1
    ids = find_existing(M, folder, subj)
    print("草稿箱里匹配到 %d 封（应 =1）" % len(ids))
    if ids:
        typ, msg_data = M.fetch(ids[-1], "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE)])")
        if typ != "OK" or not msg_data or not msg_data[0]:
            print("读取已推草稿失败：typ=%s" % typ)
            M.logout()
            return 1
        hdr = msg_data[0][1].decode("utf-8", "replace")
        for line in hdr.splitlines():
            if line.strip():
                print("   ", line.strip()[:140])
    M.logout()
    return 0


def _ensure_sent_cols(con):
    """幂等补列：outreach_drafts.sent_message_id / sent_at（sync_sent 回填用；迁移备份由 workbench.db 负责）。"""
    have = {r[1] for r in con.execute("PRAGMA table_info(outreach_drafts)")}
    changed = False
    for col, ddl in (("sent_message_id", "TEXT DEFAULT ''"), ("sent_at", "TEXT DEFAULT ''")):
        if col not in have:
            con.execute("ALTER TABLE outreach_drafts ADD COLUMN %s %s" % (col, ddl))
            changed = True
    if changed:
        con.commit()


def _hdr(msg, name):
    v = msg.get(name)
    if v is None:
        return ""
    try:
        return str(make_header(decode_header(v))).strip()
    except Exception:
        return str(v).strip()


def _norm_subject(s):
    return re.sub(r"\s+", " ", s or "").strip().lower()


_SENT_REPLY_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|aw|sv|vs|fwd?|tr|wg)\s*(?:\[\d+\])?\s*[:：]|回复|答复|转发|回复全部|自動回覆)", re.I)


def _base_subject(s):
    return _norm_subject(_SENT_REPLY_PREFIX_RE.sub("", s or "", count=1))


def _parse_mail_date_local(value):
    """邮件 Date 头 → (本地日期 YYYY-MM-DD, 本地时间 YYYY-MM-DD HH:MM:SS)；解析失败返回 (None, None)。"""
    try:
        dt = parsedate_to_datetime(str(value or "").strip())
    except Exception:
        return None, None
    if dt is None:
        return None, None
    try:
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None, None


def _dict_rows(con, sql, args=()):
    cur = con.execute(sql, args)
    keys = [d[0] for d in cur.description]
    return [dict(zip(keys, r)) for r in cur.fetchall()]


def _match_sent_draft(con, addr, subject, sent_day):
    """按收件人找草稿：① 规范化主题一致；② 同收件人 14 天内已推且 sent_message_id 为空的最新一行。"""
    rows = _dict_rows(
        con,
        "SELECT id, candidate_id, recipient_email, subject, COALESCE(sent_message_id,'') AS sent_message_id, "
        "COALESCE(sent_at,'') AS sent_at, COALESCE(card_date,'') AS card_date, "
        "COALESCE(imap_pushed_on,'') AS imap_pushed_on FROM outreach_drafts "
        "WHERE LOWER(recipient_email)=LOWER(?) ORDER BY id DESC", (addr,))
    if not rows:
        return None
    key = _norm_subject(subject)
    by_subject = [r for r in rows if _norm_subject(r["subject"]) == key]
    if by_subject:
        # 同收件人多个草稿主题相同时：优先还没回填 sent_message_id 的
        by_subject.sort(key=lambda r: (0 if not r["sent_message_id"] else 1, -r["id"]))
        return by_subject[0]
    try:
        d0 = date.fromisoformat(sent_day) if sent_day else date.today()
    except ValueError:
        d0 = date.today()
    best = None
    for r in rows:
        if r["sent_message_id"]:
            continue
        pushed = (r["imap_pushed_on"] or r["card_date"] or "")[:10]
        try:
            pd = date.fromisoformat(pushed)
        except ValueError:
            continue
        delta = (d0 - pd).days
        if -1 <= delta <= 14:
            if best is None or pd > best[0]:
                best = (pd, r)
    return best[1] if best else None


def _sync_sent_followups(con, addr, subject, mid, sent_day, sent_dt, in_reply_to="", has_fu=None):
    """sync_sent 联动：Sent 箱匹配 followup_drafts（同收件人 + 同 Re: 主题，status pushed/sent）
    → 自动回填 sent_message_id / sent_at / status='sent'。表不存在时静默跳过；只填空字段，幂等。

    防父子串写三重门禁：
    1) Sent 主题本身必须带回复前缀（Re:/AW:/SV:/回复: 等）——无前缀首封绝不走 _base 匹配；
    2) 头里带 In-Reply-To 时优先按 in_reply_to_message_id 精确校验；
    3) 待写入 mid 与对应 parent_draft.sent_message_id 相同则拒写（父子 Message-ID 兜底）。
    同收件人同 Re: 主题多行时：优先 imap_pushed_on 为空或 <= sent_day 的最近一行。
    """
    zero = {"msgid_filled": 0, "sent_at_filled": 0}
    if has_fu is None:
        has_fu = bool(_dict_rows(con, "SELECT name FROM sqlite_master WHERE type='table' AND name='followup_drafts'"))
    if not has_fu:
        return zero
    if not _SENT_REPLY_PREFIX_RE.match(subject or ""):
        return zero
    rows = _dict_rows(
        con,
        "SELECT id, subject, COALESCE(sent_message_id,'') AS sent_message_id, "
        "COALESCE(sent_at,'') AS sent_at, COALESCE(imap_pushed_on,'') AS imap_pushed_on, "
        "parent_draft_id, COALESCE(in_reply_to_message_id,'') AS in_reply_to_message_id "
        "FROM followup_drafts "
        "WHERE LOWER(recipient_email)=LOWER(?) AND COALESCE(status,'') IN ('pushed','sent') ORDER BY id DESC",
        (addr,))
    if not rows:
        return zero

    def _mid_key(v):
        return (v or "").strip().strip("<>").strip().lower()

    def _pick(pool):
        key, key_base = _norm_subject(subject), _base_subject(subject)
        matched = [r for r in pool if _norm_subject(r["subject"]) == key]
        if not matched:
            matched = [r for r in pool if _base_subject(r["subject"]) == key_base]
        if not matched:
            return None
        if sent_day:
            in_time = [r for r in matched
                       if not (r.get("imap_pushed_on") or "").strip()
                       or (r.get("imap_pushed_on") or "")[:10] <= sent_day]
            if in_time:
                matched = in_time
        matched.sort(key=lambda r: ((r.get("imap_pushed_on") or "")[:10], r.get("id") or 0), reverse=True)
        return matched[0]

    hit = None
    irt_key = _mid_key(in_reply_to)
    if irt_key:
        irt_rows = [r for r in rows if _mid_key(r.get("in_reply_to_message_id")) == irt_key]
        if irt_rows:
            hit = _pick(irt_rows) or irt_rows[0]
    if hit is None:
        hit = _pick(rows)
    if not hit:
        return zero
    parent_mid = ""
    try:
        prs = _dict_rows(con, "SELECT COALESCE(sent_message_id,'') AS sent_message_id FROM outreach_drafts WHERE id=?",
                         (hit.get("parent_draft_id"),))
        parent_mid = (prs[0].get("sent_message_id") or "") if prs else ""
    except sqlite3.Error:
        parent_mid = ""
    if mid and parent_mid and _mid_key(mid) == _mid_key(parent_mid):
        return zero
    out = {"msgid_filled": 0, "sent_at_filled": 0}
    if mid and not (hit["sent_message_id"] or "").strip():
        cur = con.execute("UPDATE followup_drafts SET sent_message_id=? WHERE id=? AND COALESCE(sent_message_id,'')=''",
                          (mid, hit["id"]))
        if cur.rowcount:
            out["msgid_filled"] += 1
    if sent_dt and not (hit["sent_at"] or "").strip():
        cur = con.execute("UPDATE followup_drafts SET sent_at=? WHERE id=? AND COALESCE(sent_at,'')=''",
                          (sent_dt, hit["id"]))
        if cur.rowcount:
            out["sent_at_filled"] += 1
    con.execute("UPDATE followup_drafts SET status='sent', updated_at=? WHERE id=? AND COALESCE(status,'')<>'sent'",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), hit["id"]))
    return out


_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def imap_since_date(days, today=None):
    """IMAP SINCE 日期：RFC 3501 要求固定英文月份缩写，不用 strftime("%b")（受 locale 影响）。"""
    d = (today or date.today()) - timedelta(days=max(1, int(days or 30)))
    return "%02d-%s-%d" % (d.day, _IMAP_MONTHS[d.month - 1], d.year)


def sync_sent(con, env, days=30):
    """扫 Sent 近 days 天：回填 candidates.sent_on 与 outreach_drafts.sent_message_id / sent_at（幂等）。

    - 签名向后兼容（原 2 参调用 sync_sent(con, env) 不变）；内部幂等补列 sent_message_id / sent_at。
    - 解耦回填：即使 candidates.sent_on 已有值，只要匹配草稿的 sent_message_id 为空，
      也补 Sent 里最终生成的 Message-ID 与 sent_at（Webmail 发送会重生成 Message-ID）。
    - 草稿匹配：① 收件人 + 规范化主题一致；② 同收件人 14 天内已推且 sent_message_id 为空的最近一行。
    - sent_on：优先邮件 Date 头（转本地日期），解析失败兜底 date.today()；已有 sent_on 不覆盖。
    全程 M.select(..., readonly=True) + BODY.PEEK，不改邮箱状态。
    """
    _ensure_sent_cols(con)
    M = imap_connect(env)
    try:
        sent = find_folder(M, "\\Sent", ("sent",))
        if not sent:
            print("找不到已发送文件夹")
            return 1
        M.select('"' + sent + '"', readonly=True)
        _days = max(1, int(days or 30))
        since = imap_since_date(_days)
        typ, data = M.search(None, "SINCE", since)
        ids = (data[0].split() if typ == "OK" and data and data[0] else [])
        print("近 %d 天 Sent 邮件 %d 封" % (_days, len(ids)))
        stats = {"matched": 0, "msgid_filled": 0, "sent_on_filled": 0, "sent_at_filled": 0,
                 "followup_msgid_filled": 0, "followup_sent_at_filled": 0}
        has_fu = bool(_dict_rows(con, "SELECT name FROM sqlite_master WHERE type='table' AND name='followup_drafts'"))
        for i in ids:
            typ, msg = M.fetch(i, "(BODY.PEEK[HEADER.FIELDS (TO DATE SUBJECT MESSAGE-ID IN-REPLY-TO)])")
            if typ != "OK" or not msg or not msg[0]:
                continue
            try:
                m = message_from_bytes(msg[0][1])
            except Exception:
                continue
            subj = _hdr(m, "Subject")
            mid = _hdr(m, "Message-ID").strip()
            if mid and not mid.startswith("<"):
                mid = "<" + mid.strip("<>") + ">"
            sent_day, sent_dt = _parse_mail_date_local(_hdr(m, "Date"))
            irt = _hdr(m, "In-Reply-To").strip()
            addrs = [a for _, a in getaddresses([_hdr(m, "To")]) if a]
            for a in addrs:
                if has_fu:
                    fu = _sync_sent_followups(con, a, subj, mid, sent_day, sent_dt,
                                              in_reply_to=irt, has_fu=has_fu)
                    stats["followup_msgid_filled"] += fu["msgid_filled"]
                    stats["followup_sent_at_filled"] += fu["sent_at_filled"]
                d = _match_sent_draft(con, a, subj, sent_day)
                if not d:
                    continue
                stats["matched"] += 1
                if mid and not (d["sent_message_id"] or "").strip():
                    cur = con.execute("UPDATE outreach_drafts SET sent_message_id=?, status='sent' "
                                      "WHERE id=? AND COALESCE(sent_message_id,'')=''", (mid, d["id"]))
                    if cur.rowcount:
                        stats["msgid_filled"] += 1
                if sent_dt and not (d["sent_at"] or "").strip():
                    cur = con.execute("UPDATE outreach_drafts SET sent_at=? WHERE id=? AND COALESCE(sent_at,'')=''",
                                      (sent_dt, d["id"]))
                    if cur.rowcount:
                        stats["sent_at_filled"] += 1
                con.execute("UPDATE outreach_drafts SET status='sent' WHERE id=? AND COALESCE(status,'')<>'sent'",
                            (d["id"],))
                day = sent_day or date.today().isoformat()
                cur = con.execute("UPDATE candidates SET sent_on=? WHERE id=? AND COALESCE(sent_on,'')=''",
                                  (day, d["candidate_id"]))
                if cur.rowcount:
                    stats["sent_on_filled"] += 1
                    print("  回填 sent_on：%s (%s)" % (a, day))
        con.commit()
        print("回填 sent_on %d 家 · sent_message_id %d 条 · sent_at %d 条（匹配 Sent %d 封）" % (
            stats["sent_on_filled"], stats["msgid_filled"], stats["sent_at_filled"], stats["matched"]))
        if stats["followup_msgid_filled"] or stats["followup_sent_at_filled"]:
            print("  followup_drafts 联动回填：sent_message_id %d 条 · sent_at %d 条" % (
                stats["followup_msgid_filled"], stats["followup_sent_at_filled"]))
        return 0
    finally:
        try:
            M.logout()
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser(description="二阶段 · 开发信质检 + Excel + IMAP 草稿箱")
    ap.add_argument("--date", default=date.today().isoformat())
    ap.add_argument("--drafts", default=None)
    ap.add_argument("--dry-run", action="store_true", help="只质检+写 Excel，不推草稿箱")
    ap.add_argument("--push-test", default=None, help="把第一封测试稿推到自己邮箱（地址）")
    ap.add_argument("--sync-sent", action="store_true", help="扫 Sent 回填 sent_on")
    a = ap.parse_args()

    env = load_env()
    con = sqlite3.connect(str(DB), timeout=30)
    ensure_schema(con)

    drafts_json = a.drafts or str(OUT_DIR / ("_outreach_drafts_%s.json" % a.date.replace("-", "")))

    if a.sync_sent:
        r = sync_sent(con, env); con.close(); return r

    if a.push_test:
        r = push_test(env, a.push_test, drafts_json); con.close(); return r

    rows = push_all(con, env, a.date, drafts_json, dry_run=a.dry_run)
    con.close()

    print("=== %s 开发信（%s）===" % (a.date, "dry-run" if a.dry_run else "推草稿箱"))
    for r in rows:
        print("  %-24s %-28s %-16s %s" % (r["company"][:22], r["email"][:26],
                                          r["persona_label"][:14], r["draft_status"][:70]))
    _bad = [r for r in rows if "质检未通过" in (r.get("draft_status") or "")]
    _push_fail = [r for r in rows if (r.get("draft_status") or "").startswith("推送失败")]
    print("\n完成：%d 条，质检未通过 %d 条，推送失败 %d 条" % (len(rows), len(_bad), len(_push_fail)))
    return 1 if (_bad or _push_fail) else 0


if __name__ == "__main__":
    sys.exit(main())
