import re
import ssl
import urllib.request
from collections import Counter

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}
Q = '"'
OFFERS = "itemprop=" + Q + "offers" + Q
AVAIL = "itemprop=" + Q + "availability" + Q


def fetch(url, t=30):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                timeout=t, context=CTX) as r:
        return r.read().decode("utf-8", "ignore")


print("=== Lextronic 类目页 ===")
h = fetch("https://www.lextronic.fr/commande-servomoteurs-4005")
print(f"{len(h)//1024}KB  offers {h.count(OFFERS)}  availability {h.count(AVAIL)}")
states = re.findall(AVAIL + r'[^>]*content="[^"]*/(\w+)"', h)
print("   状态分布:", dict(Counter(states)))
u = re.findall("itemprop=" + Q + "url" + Q + r'[^>]*href="([^"]+)"', h)
print("   URL 样例", len(u), ":", u[0] if u else "—")

print("\n=== LET Elektronik 单品页 ===")
h2 = fetch("https://let-elektronik.dk/35kg-high-torque-metal-waterproof-servo")
print(f"{len(h2)//1024}KB")
low = h2.lower()
for key in ("in stock", "instock", "out of stock", "udsolgt", "ikke på lager",
            "på lager", "add to cart", "læg i kurv", "availability", "sold out",
            "forudbestil", "restordre", "available"):
    n = low.count(key)
    if n:
        print(f"   {key:<22}{n}")
for kw in ("stock", "lager", "kurv"):
    i = low.find(kw)
    if i > 0:
        snippet = re.sub("<[^>]+>", " ", h2[max(0, i - 170):i + 130])
        print("\n   上下文:", re.sub(r"\s+", " ", snippet).strip()[:220])
        break
