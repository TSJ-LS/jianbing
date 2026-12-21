import re
import ssl
import urllib.request

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept-Language": "fr-FR,fr;q=0.9"}

html = urllib.request.urlopen(
    urllib.request.Request("https://shop.mchobby.be/fr/28-servos", headers=UA),
    timeout=25, context=CTX).read().decode("utf-8", "ignore")

i = html.find('itemprop="availability"')
print("=== availability 前后 700 字符 ===")
print(html[max(0, i - 500): i + 250].strip())

print("\n\n=== product-title 出现位置 ===")
j = html.find("product-title")
print(html[max(0, j - 200): j + 400].strip() if j > 0 else "未找到 product-title")

print("\n\n=== 所有 availability 的取值 ===")
vals = re.findall(r'itemprop="availability"[^>]*href="([^"]+)"', html)
from collections import Counter
for v, n in Counter(vals).items():
    print(f"  {n:3d}  {v}")
