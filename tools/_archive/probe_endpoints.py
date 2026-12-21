"""找每家的结构化库存入口"""
import json
import re
import ssl
import urllib.request

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return r.read().decode("utf-8", "ignore")


print("=== ① WooCommerce Store API（Melopero / Robonine）===")
for dom in ("www.melopero.com", "robonine.com"):
    try:
        d = json.loads(fetch(f"https://{dom}/wp-json/wc/store/v1/products?per_page=3"))
        sample = d[0] if d else {}
        print(f"  ✅ {dom}: {len(d)} 条，字段含 is_in_stock={'is_in_stock' in sample}, "
              f"name={'name' in sample}, sku={'sku' in sample}")
        print(f"     样例：{sample.get('name','')[:52]} | stock={sample.get('is_in_stock')} "
              f"| qty={sample.get('stock_availability',{})}")
    except Exception as e:
        print(f"  ❌ {dom}: {type(e).__name__} {str(e)[:60]}")

print("\n=== ② Shopify collections（Robot Italy）===")
try:
    cols = json.loads(fetch("https://robot-italy.com/collections.json?limit=250"))["collections"]
    hits = [c for c in cols if re.search(r"dynamixel|herkulex|servo|motor|hiwonder|savox", c["handle"], re.I)]
    print(f"  共 {len(cols)} 个集合，匹配舵机相关 {len(hits)} 个：")
    for c in hits[:14]:
        print(f"     {c['handle']:<38}{c.get('title','')[:40]}")
except Exception as e:
    print(f"  ❌ {type(e).__name__} {str(e)[:70]}")

print("\n=== ③ PrestaShop 类目页有没有 JSON-LD Availability ===")
for dom, path in (("shop.mchobby.be", "/fr/28-servos"), ("www.lextronic.fr", "/"),
                  ("www.generationrobots.com", "/")):
    try:
        html = fetch(f"https://{dom}{path}")
        jl = re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S)
        avail = "availability" in html.lower()
        instock_words = re.findall(r'(In stock|En stock|Auf Lager|Disponibile|Rupture|Out of stock)',
                                   html, re.I)
        print(f"  {dom} {path:<22} JSON-LD块 {len(jl)} ｜ availability字样 {'✅' if avail else '❌'} "
              f"｜ 库存词 {len(instock_words)} 个 {list(set(w.lower() for w in instock_words))[:4]}")
    except Exception as e:
        print(f"  ❌ {dom}: {type(e).__name__} {str(e)[:50]}")

print("\n=== ④ 未知平台：搜站内 servos 类目 + 库存词 ===")
for dom, path in (("eckstein-shop.de", "/en/Servos"),
                  ("www.watterott.com", "/en/Servos"),
                  ("www.berrybase.de", "/en/servos"),
                  ("let-elektronik.dk", "/shop/servoer")):
    try:
        html = fetch(f"https://{dom}{path}")
        words = re.findall(r'(Ausverkauft|Sold out|Out of stock|Nicht verfügbar|Ikke på lager|'
                           r'Udsolgt|In stock|Auf Lager|På lager)', html, re.I)
        print(f"  {dom}{path:<24} {len(html)//1024}KB 库存词 {len(words)} 个 "
              f"{sorted(set(w.lower() for w in words))[:5]}")
    except Exception as e:
        print(f"  ❌ {dom}{path}: {type(e).__name__} {str(e)[:44]}")
