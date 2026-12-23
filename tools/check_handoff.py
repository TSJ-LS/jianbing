#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
交付前复核：在把客户卡交给销售之前运行。

用法:
    python tools/check_handoff.py
    python tools/check_handoff.py --card 02-线索/交销售-客户卡-v4.xlsx

检查项:
  P0 致命  → 必填字段为空、邮箱格式错、卡与台账公司不对应、重复邮箱
  P1 需确认 → 邮箱域名与网站域名不一致（曾因这项交出过 3 个错域名）
  P2 提示  → 免费邮箱、未验证状态、规模未知

退出码: 有 P0 则返回 1（可挂到出表流程里当门禁）
"""
import argparse
import pathlib
import unicodedata
import re
import sys
from collections import Counter

from openpyxl import load_workbook

def _clean_mail(s):
    """把导出时追加的说明从邮箱行尾剥掉：⚠️未验证 / ⚠️通配域… / → 用【X】段"""
    import re as _re
    return _re.split(r"\s*(?:⚠️?|→|【)", str(s or ""))[0].strip()


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
FREE_MAIL = {"gmail.com", "hotmail.com", "outlook.com", "yahoo.com", "qq.com",
             "163.com", "126.com", "gmx.de", "web.de", "icloud.com", "proton.me"}
# 允许"邮箱域名与网站域名不同"的例外（人工确认过，写在这里留痕）
# 每条必须写清"为什么不同"，否则三个月后没人知道这是确认过还是漏掉的
DOMAIN_EXCEPTIONS = {
    "Generative Bionics": "邮箱是意大利法定 PEC 认证邮箱 @legalmail.it，与官网 gbionics.ai 不同属正常",
    "Multiplex / Hitec Europe": "集团双域名：官网 multiplex-rc.de，销售邮箱 multiplex-cs.de",
    "Engineered Arts": "同品牌双域名：官网 .co.uk，邮箱在 .com（investors@ 来自官网投资者页）",
    "RobotSavy": "同品牌双域名：官网 .co.uk，邮箱在 .com（sales@ 出现在 .co.uk 的条款页里）",
    "Tegara Corporation": "Tegara Corporation 官网用 tegtks.net，邮箱用集团域 tegara.com（来自 Trossen 经销商页）",
    "Carson Modellsport": "母公司域名：品牌站 carson-modelsport.com，邮箱属集团 Simba Dickie（service@simba-dickie.com）",
    "Humanoid (SKL Robotics)": "og@skl.vc 是创始人控股公司 SKL 的通用邮箱，与 thehumanoid.ai 不同域但真实存在（SMTP 250 已验证）",
    "K-Scale Labs": "创始人 Benjamin Bolte 用个人域名 bolte.cc（其博客站），公司域是 kscale.dev",
    "KST Servo Shop": "品牌域 vs 店铺域：kst-servos.com 是 KST 品牌，kst-servo-shop.de 是德国店铺",
    "Eckstein": "店铺域 vs 收信域：商店在 eckstein-shop.de，MX 与收信在 eckstein.pro（SMTP 250 已验证 info@eckstein.pro）",
}


def deaccent(t: str) -> str:
    """去掉重音符号，让 Clément 能对上 clement。欧洲人名天天遇到。"""
    return "".join(ch for ch in unicodedata.normalize("NFKD", t or "")
                   if not unicodedata.combining(ch)).lower()


def seg(domain: str) -> str:
    """取可比的二级域名主体，如 ww.robosavvy.co.uk -> robosavvy"""
    d = (domain or "").lower().strip().rstrip(".")
    d = re.sub(r"^https?://", "", d).split("/")[0]
    d = re.sub(r"^www\.", "", d)
    parts = [p for p in d.split(".") if p]
    if len(parts) >= 2:
        return parts[-2]
    return d


def load_ledger(path):
    wb = load_workbook(path)
    ws = wb["线索主表"]
    hdr = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
    idx = {h: i + 1 for i, h in enumerate(hdr)}
    rows = []
    for r in range(3, ws.max_row + 1):
        if not ws.cell(row=r, column=idx["company"]).value:
            continue
        rows.append({k: ws.cell(row=r, column=v).value for k, v in idx.items()})
    return rows


def load_db_names(batch=None):
    """有数据库时以数据库为准。客户卡 = stage=ready 且 P1–P4（P5 备用、不做、draft 都不进卡）。

    batch 非空时只比对该批次——客户卡是按批次交付的，用全库比对会把别的批次报成「缺失」。
    """
    import sqlite3
    db = pathlib.Path(__file__).resolve().parent.parent / "02-线索/leads.db"
    if not db.exists():
        return None
    con = sqlite3.connect(db)
    try:
        if batch:
            cond, params = " AND batch = ?", [batch]
        else:
            cond, params = "", []
        # send_part='待补渠道' 的公司进的是第二张表，不在主表——比对时要排除，
        # 否则会误报「数据库有、客户卡没有」。
        expected = {r[0] for r in con.execute(
            "SELECT company FROM leads WHERE stage='ready' AND priority IN ('P1','P2','P3','P4')"
            " AND COALESCE(send_part,'主发')<>'待补渠道'" + cond, params)}
        excluded = {r[0] for r in con.execute(
            "SELECT company FROM leads WHERE (stage='draft' OR priority IN ('P5','不做')"
            " OR COALESCE(send_part,'主发')='待补渠道')" + cond, params)}
        return expected, excluded
    finally:
        con.close()


def load_card(path):
    wb = load_workbook(path)
    # 第二张「待补渠道-不可直发」也要算作已交付，只是不可直发
    ALL_SHEETS = wb.sheetnames
    ws = wb["客户卡-交销售"] if "客户卡-交销售" in wb.sheetnames else wb.active
    hdr_row = None
    for r in range(1, 12):
        if ws.cell(row=r, column=3).value == "公司":
            hdr_row = r
            break
    if hdr_row is None:
        raise SystemExit("找不到客户卡表头（应有一行第 3 列是「公司」）")
    hdr = [ws.cell(row=hdr_row, column=c).value for c in range(1, ws.max_column + 1)]
    idx = {h: i + 1 for i, h in enumerate(hdr) if h}
    out = []
    for r in range(hdr_row + 1, ws.max_row + 1):
        if not ws.cell(row=r, column=idx["公司"]).value:
            continue
        out.append({k: ws.cell(row=r, column=v).value for k, v in idx.items()})

    return out


def main():
    ap = argparse.ArgumentParser()
    root = pathlib.Path(__file__).resolve().parent.parent
    ap.add_argument("--ledger", default=str(root / "02-线索/线索台账.xlsx"))
    ap.add_argument("--card", default=None)
    ap.add_argument("--batch", default=None, help="只比对该批次（如 第二批）；不给则从文件名自动识别")
    args = ap.parse_args()

    ledger = load_ledger(args.ledger)
    card_path = args.card
    if card_path is None:
        cards = sorted((root / "02-线索").glob("交销售-客户卡-v*.xlsx"))
        if not cards:
            raise SystemExit("没找到客户卡文件")
        card_path = str(cards[-1])
    card = load_card(card_path)

    print("=" * 74)
    print("交付前复核")
    print("  台账:", pathlib.Path(args.ledger).name, f"({len(ledger)} 条)")
    print("  客户卡:", pathlib.Path(card_path).name, f"({len(card)} 条)")
    print("=" * 74)

    p0, p1, p2 = [], [], []

    # --- P0: 卡与台账/数据库是否对应 ---
    batch = args.batch
    if not batch:
        import re as _re
        m = _re.search(r"第[一二三四五六七八九十]+批", str(card_path))
        batch = m.group(0) if m else None
    dbinfo = load_db_names(batch)
    if dbinfo:
        expected, excluded = dbinfo
        src_label = "数据库（stage≠draft）"
    else:
        expected = {x["company"] for x in ledger}
        drafts = set()
        src_label = "台账"
    card_names = {x["公司"] for x in card}
    for n in sorted(expected - card_names):
        p0.append(f"{src_label}有、客户卡没有：{n}")
    for n in sorted(card_names - expected):
        p0.append(f"客户卡有、{src_label}没有：{n}")
    for n in sorted(excluded & card_names):
        p0.append(f"{n}（draft 或 P5/不做），不该出现在客户卡里")

    # ---- 收件人单元格解析（多行：公司邮箱行 / （职位）姓名：邮箱）----
    GENERIC = ("info", "sales", "contact", "hello", "admin", "service", "support",
               "press", "media", "investors", "affiliates", "partners", "tks",
               "security", "privacy", "cvd", "jobs", "esales", "og",
               # 非英语职能前缀：德语 / 波兰语 / 西班牙语 / 法语 / 意大利语 / 葡萄牙语 / 荷兰语
               "vertrieb", "verkauf", "kontakt", "biuro", "sklep", "bok",
               "ventas", "contacto", "servicio", "clientes",
               "ventes", "commercial", "contatti", "vendite",
               "vendas", "atendimento", "suporte", "comercial",
               "verkoop", "office", "mail", "post", "hq", "team", "help", "support",
               # 业务线 / 订单类
               "orders", "order", "bestellung", "ordini", "commande", "shop", "store",
               "techno", "tech", "rma", "shipping", "billing", "accounting",
               # 欧陆常见职能线：sav=售后(FR) / kundendienst=客服(DE) / assistenza=技术支持(IT)
               "sav", "sac", "service", "kundendienst", "assistenza", "servicio",
               "aftersales", "after-sales", "wsparcie", "podpora", "infodesk",
               "anfrage", "pedidos", "obchod")

    def strip_title(left):
        """「（CBO 首席商务官｜…）Kirk Rostron」→ 「Kirk Rostron」"""
        if not left.startswith("（"):
            return left.strip()
        depth = 0
        for i, ch in enumerate(left):
            if ch == "（":
                depth += 1
            elif ch == "）":
                depth -= 1
                if depth == 0:
                    return left[i + 1:].strip()
        return left.strip()

    def recip_cell(x):
        """列名兼容：新版叫「邮箱」，旧版叫「收件人」"""
        return x.get("邮箱") or x.get("收件人")

    def parse_recipients(cell):
        """→ [(显示原文, 人名, 邮箱, 是否公司邮箱行)]"""
        out = []
        for raw in str(cell or "").split(chr(10)):
            line = raw.strip()
            if not line or line == "—":
                continue
            # 新格式：地址在前，身份在后 →  david@x.com 【名字：David Reger；职位：CEO】
            mail = _clean_mail(line)
            m = re.search(r"【名字：([^；】]+)(?:；职位：([^】]*))?】", line)
            name = (m.group(1) or "").strip() if m else ""
            is_corp = "【公司邮箱】" in line
            if EMAIL_RE.match(mail):
                out.append((line, "" if is_corp else name, mail, is_corp))
            else:
                # 兼容旧格式：（职位）姓名：邮箱
                if "：" in line:
                    left, mm = line.rsplit("：", 1)
                    mm = _clean_mail(mm)
                    if EMAIL_RE.match(mm):
                        out.append((line, strip_title(left), mm, False))
                        continue
                out.append((line, name or strip_title(line), "", False))
        return out

    # --- P0: 每家必须至少一个可发邮箱；格式；跨公司重复 ---
    emails = Counter()
    for x in card:
        recs = parse_recipients(x.get("邮箱") or x.get("收件人"))
        if not recs:
            p0.append(f"{x['公司']}：收件人为空")
            continue
        has_mail = False
        for disp, name, mail, is_corp in recs:
            if not mail:
                p0.append(f"{x['公司']}：收件人列出现没有邮箱的行「{disp}」——"
                          f"无邮箱的人应放「这家公司是做什么的」列")
                continue
            has_mail = True
            emails[mail.lower()] += 1
            if not EMAIL_RE.match(mail):
                p0.append(f"{x['公司']}：邮箱格式不合法 → {disp}")
        if not has_mail:
            p0.append(f"{x['公司']}：没有任何可用邮箱（销售无法联系）")
    for em, n in emails.items():
        if n > 1:
            p0.append(f"邮箱重复出现 {n} 次：{em}")

    # --- P1: 人名 ↔ 邮箱 对应关系 ---
    for x in card:
        for disp, name, mail, is_corp in parse_recipients(x.get("邮箱") or x.get("收件人")):
            if not mail or "@" not in mail:
                continue
            local = mail.split("@")[0].lower()
            # 前缀等于域名主体（lextronic@lextronic.fr）也是公司邮箱，不是人名
            dlabel = mail.split("@")[-1].split(".")[0].lower().replace("-", "")
            is_generic = (local in GENERIC
                          or local.replace("-", "") == dlabel)
            if is_corp:
                if not is_generic:
                    p1.append(f"{x['公司']}：公司邮箱行 {mail} 看着是个人地址 —— 应写成「（职位）姓名：邮箱」")
                continue
            if is_generic:
                # 空名字 / 占位写法配通用邮箱是正常组合，不该报警。
                # 只有「填了一个像人名的人名 + 通用邮箱」才误导销售。
                nm = (name or "").strip()
                placeholder = (not nm) or bool(re.match(r"^[（(\[—\-]|通用|总机|公司|销售|info", nm))
                if not placeholder:
                    p1.append(f"{x['公司']}：写了人名「{name}」但地址 {mail} 是通用邮箱 —— 销售会以为能直接找到他")
                continue
            toks = [t for t in re.split(r"[._\-]", local) if len(t) > 2]
            def squash(x):
                return re.sub(r"\s+", "", deaccent(x))
            if toks and not all(squash(t) in squash(name) for t in toks):
                p1.append(f"{x['公司']}：人名「{name}」与邮箱 {mail} 对不上 —— 确认是否同一人")

    # --- P0: 客户卡必填列 ---
    for x in card:
        if x.get("优先级") == "不做":
            continue
        for col in ("这家公司是做什么的", "破冰句（可直接复制）"):
            v = (x.get(col) or "").strip()
            if not v or v in ("（待补）", "见线索台账 notes"):
                p0.append(f"{x['公司']}：{col} 为空或占位")

    # --- P0: 红线扫描（01-公司认知基线 §3 红线 1）---
    # ❌「我们是 XX 品牌的代理」→ ✅「我们有稳定的合作产线」
    # 上游品牌名出现在客户可见文本里，客户会绕过我们直接找厂。
    UPSTREAM = ("飞特", "FEETECH", "德晟", "DSpower", "Desheng", "DS Power", "创客工场", "幻尔")
    # 禁的是「暗示这货出自我们 / 我们是它的渠道」——
    # 单纯记录「客户在用 X」是背调事实，不在此列。
    AGENCY = ("代理", "经销", "同源", "出货给", "我们代表",
              "我们的货", "我们供应", "我们供货", "同厂", "同一工厂",
              "我们做的是", "工厂直供")
    for x in card:
        if x.get("优先级") == "不做":
            continue
        for col, val in x.items():
            if not isinstance(val, str) or not val.strip():
                continue
            hit_up = [b for b in UPSTREAM if b.lower() in val.lower()]
            hit_ag = [a for a in AGENCY if a in val]
            # 「现有供应商」列记的是客户在用谁的货，是背调事实——
            # 允许出现「在售 FEETECH」，只拦「代理 FEETECH」这类关系断言。
            # 其余列（破冰句/痛点/注意事项）是我们要对客户说的话，品牌名一律禁。
            if col in ("现有供应商 / 已锁定", "现有供应商"):
                if hit_up and hit_ag:
                    p0.append(f"{x['公司']}：[{col}] 对客户关系做了「代理」断言"
                              f"（事实列只写「在售/在用」，不写代理）；原文：…{val[:50]}…")
                    break
                continue
            if hit_up and hit_ag:
                p0.append(f"{x['公司']}：[{col}] 触发红线——出现上游品牌 {hit_up} + 代理类用语 {hit_ag}"
                          f"（应改为「我们有稳定的合作产线」）；原文：…{val[:50]}…")
                break
        # 客户自己在卖的对家品牌（STS3215 等 SKU 名）不触发，只拦「我们代理 X」

    # --- P0: 其余业务红线（格式净化 + 事实错误）---
    # 每条都是踩过的：单位混拼被客户当场判不专业；** 在 Excel 里不渲染；
    # 「自有产线」「自研」是红线 2/7（工厂的资产，代理商不能宣称）。
    FORMAT_RED = [
        ("单位混拼", re.compile(r"(?<![\d.])3[–\-]98\s*N·m")),
        ("Markdown残留", re.compile(r"\*\*")),
        ("宣称自有产线", re.compile(r"自有产线|我们的产线|自建产线")),
        ("宣称自研", re.compile(r"我们自研|自主研发(?!.*SC01)")),
    ]
    for x in card:
        if x.get("优先级") == "不做":
            continue
        for col, val in x.items():
            if not isinstance(val, str) or not val.strip():
                continue
            # 自研豁免：只有 BJ-SC01 是我们自有产品
            v = val.replace("BJ-SC01", "")
            for label, pat in FORMAT_RED:
                if pat.search(v if label == "宣称自研" else val):
                    p0.append(f"{x['公司']}：[{col}] {label} → …{val[:46]}…")
                    break

    # --- P0: 占位词扫描 ---
    # 「待查」在销售眼里 = 这人没干活，整张卡贬值。
    # 合法终态只有两种：查实写结论 / 写「已查、未见 + 查了哪些地方」。
    # 规模列例外：结构化字段，拿不到时「未知」本身即准确信息。
    PLACEHOLDER = ("待查", "待挖", "待补", "暂无", "待确认", "需核实", "TODO", "待定", "TBD")
    for x in card:
        if x.get("优先级") == "不做":
            continue
        for col, val in x.items():
            if not isinstance(val, str) or not val.strip():
                continue
            if col == "公司规模":          # 规模允许「未知」
                continue
            for ph in PLACEHOLDER:
                if ph in val:
                    i = val.find(ph)
                    snippet = val[max(0, i - 30): i + 40].replace(chr(10), " ")
                    p0.append(f"{x['公司']}：[{col}] 出现占位词「{ph}」→ …{snippet}…")
                    break

    # --- P1/P2: 每个邮箱的域名 vs 网站域名 ---
    for x in card:
        web = (x.get("网站") or "").strip()
        for disp, name, mail, is_corp in parse_recipients(x.get("邮箱") or x.get("收件人")):
            if not mail or "@" not in mail:
                continue
            mail_dom = mail.split("@")[-1].lower()
            if mail_dom in FREE_MAIL:
                p2.append(f"{x['公司']}：用免费邮箱 {mail_dom}，客户可能不重视")
                continue
            if not web:
                p1.append(f"{x['公司']}：网站为空，无法核对 {mail} 的域名")
                continue
            if seg(mail_dom) != seg(web):
                if x["公司"] in DOMAIN_EXCEPTIONS:
                    continue
                p1.append(f"{x['公司']}：邮箱 {mail} 域名与网站 {web} 不一致 —— 需人工确认是否填错")

    # --- P2: 状态类提示 ---
    for x in card:
        if (x.get("背调") or "") == "未做":
            p2.append(f"{x['公司']}：背调未完成")
    for x in card:
        if (x.get("规模") or "") == "未知":
            p2.append(f"{x['公司']}：公司规模未知")

    def show(title, items):
        print(f"\n{title}（{len(items)}）")
        if not items:
            print("  无")
        for it in items:
            print("  -", it)

    show("P0 致命问题 · 必须修", p0)
    show("P1 需人工确认 · 通常是填错", p1)
    show("P2 提示 · 可接受", p2)

    print("\n" + "=" * 74)
    if p0:
        print("结论：不通过 ❌ —— 修完 P0 再交付")
        return 1
    if p1:
        print("结论：可交付，但请先逐条确认 P1 ⚠️")
        return 0
    print("结论：通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
