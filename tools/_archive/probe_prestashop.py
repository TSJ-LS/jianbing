"""验证 PrestaShop 类目页能否稳定解析出「产品名 + 库存状态」"""
import re
import ssl
import urllib.request

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9,fr;q=0.8"}

html = urllib.request.urlopen(
    urllib.request.Request("https://shop.mchobby.be/fr/28-servos", headers=UA),
    timeout=25, context=CTX).read().decode("utf-8", "ignore")

print(f"页面 {len(html)//1024}KB")

# 找 product 容器（PrestaShop 1.7 标准结构）
arts = re.findall(r'<article[^>]*class="[^"]*product-miniature[^"]*"[^>]*>(.*?)</article>', html, re.S)
print(f"product-miniature 块：{len(arts)} 个")

ok = 0
for a in arts[:6]:
    # 产品名
    m = re.search(r'class="product-title"[^>]*>\s*<a[^>]*>(.*?)</a>', a, re.S) \
        or re.search(r'<h[23][^>]*class="[^"]*product-title[^"]*"[^>]*>(.*?)</h[23]>', a, re.S) \
        or re.search(r'itemprop="name"[^>]*>(.*?)<', a, re.S)
    name = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else "?"
    # 库存
    if re.search(r"rupture|out-of-stock|unavailable|épuisé", a, re.I):
        stock = "缺货"
    elif re.search(r"en stock|in-stock|disponible|auf lager", a, re.I):
        stock = "有货"
    else:
        stock = "未标注"
    # SKU
    sk = re.search(r'itemprop="sku"[^>]*>([^<]{2,40})<', a)
    print(f"  {stock:<5} {name[:52]:<54}{sk.group(1).strip() if sk else '—'}")
    ok += 1 if stock != "未标注" else 0

print(f"\n能判定库存的：{ok}/{min(6,len(arts))}")

# 看有没有 availability 的 schema 标记
print("\n库存相关标记出现次数：")
for key in ("rupture", "en stock", "out-of-stock", "in-stock", "itemprop=\"availability\"",
            "data-stock", "product-availability"):
    print(f"  {key:<26}{html.lower().count(key.lower())}")
