"""映射规则固化：Reoon 状态 → email_status / email_type

规则（2026-12-11 实测后有订正）：
  safe            → valid  + personal    真人邮箱
  role_account    → valid  + role        角色邮箱（info@/sales@/sav@…）
  catch_all       → catch_all            域接受一切地址，纯猜测不算数
  unknown         → unverified           Reoon 自动退额度，隔 2–3 天重验
  invalid/…       → blocked              禁止进主表

特别处理：前缀等于域名主体的（lextronic@lextronic.fr）虽是 safe，
但它是公司通用信箱不是某个人 → 标 role，破冰句要按「问路/转交」写。
"""
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "02-线索" / "leads.db"

ROLE_LOCALS = {"info", "infodesk", "sales", "hello", "contact", "orders", "sav", "support",
               "office", "service", "bestellung", "ordini", "commande", "admin",
               "team", "mail", "kontakt", "contacto", "servicio",
               # 2026-12-18：marketing 与多语种非采购部门/职能词 → role（不是 personal）
               "marketing", "formazione", "formation", "formacion", "training",
               "buchhaltung", "bewerbung", "redaktion", "datenschutz",
               "kundenservice", "facturation", "recrutement", "comptabilite",
               "presse", "prensa", "contabilidad", "education", "events",
               "shipping", "returns", "warranty", "billing", "accounts", "finance",
               # 2026-12-23：欧洲常见职能前缀（德语询价 / 西语订单 / 捷克·波兰商店 / 波兰办公室）
               "anfrage", "pedidos", "obchod", "sklep", "biuro",
               # 2026-12-25：补齐通用邮箱前缀（orders/compras/customer service 等）
               "compras", "purchasing", "procurement", "customercare",
               "customer.service", "customer_service", "customer-service",
               "shop", "store", "help", "reception", "frontdesk", "export"}


def map_status(reoon_status, addr=""):
    """返回 (email_status, email_type)"""
    st = (reoon_status or "").lower()
    local, _, dom = (addr or "").partition("@")
    base = local.lower().split("+")[0]
    sld = dom.split(".")[0] if dom else ""

    if st in ("safe", "valid"):
        # 前缀 = 域名主体 或 已知角色/部门词 → 公司在用的通用信箱，不是个人
        if base in ROLE_LOCALS or (local.lower() and local.lower() == sld.lower()):
            return "valid", "role"
        return "valid", "personal"
    if st in ("role_account", "role"):
        return "valid", "role"
    if st in ("catch_all", "catchall"):
        return "catch_all", ""
    if st in ("unknown",):
        return "unverified", ""
    if st in ("invalid", "disabled", "disposable", "spamtrap", "abuse",
              "do_not_mail", "inbox_full"):
        return "blocked", ""
    return "unverified", ""


def fix_lextronic(con):
    row = con.execute("""SELECT l.id FROM leads l WHERE l.company='Lextronic'""").fetchone()
    if not row:
        return
    lid = row[0]
    con.execute("UPDATE contacts SET email_status='valid' WHERE lead_id=? AND email=?",
                (lid, "lextronic@lextronic.fr"))
    con.execute("UPDATE leads SET email_type='role' WHERE id=?", (lid,))


if __name__ == "__main__":
    print("映射自测：")
    CASES = [
        ("safe", "james@fashionstar.com.hk", ("valid", "personal")),
        ("safe", "infodesk@example.com", ("valid", "role")),
        ("safe", "lextronic@lextronic.fr", ("valid", "role")),
        ("role_account", "info@mchobby.be", ("valid", "role")),
        ("catch_all", "alfonso@alpibru.com", ("catch_all", "")),
        ("unknown", "hello@komatachi.com", ("unverified", "")),
        ("invalid", "hello@mchobby.be", ("blocked", "")),
        ("disposable", "x@mailinator.com", ("blocked", "")),
    ]
    bad = 0
    for st, addr, want in CASES:
        got = map_status(st, addr)
        ok = got == want
        bad += 0 if ok else 1
        print(f"  {'✅' if ok else '❌'} {st:<14}{addr:<30}{got}")
    print(f"\n通过 {len(CASES)-bad}/{len(CASES)}")

    con = sqlite3.connect(DB, timeout=30)
    fix_lextronic(con)
    con.commit()
    r = con.execute("SELECT email_type FROM leads WHERE company='Lextronic'").fetchone()
    print(f"\nLextronic email_type → {r[0] if r else '（无记录）'}")
    con.close()
