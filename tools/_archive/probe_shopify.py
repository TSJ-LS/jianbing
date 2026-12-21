"""CH-A19 前置探测：判断目标站是否 Shopify（有 products.json 就不用爬 HTML）"""
import json
import ssl
import urllib.error
import urllib.request

STORES = [
    ("Eckstein", "eckstein-shop.de"),
    ("Robot Italy", "robot-italy.com"),
    ("MCHobby", "shop.mchobby.be"),
    ("Watterott", "www.watterott.com"),
    ("Antratek", "www.antratek.com"),
    ("BerryBase", "www.berrybase.de"),
    ("LET Elektronik", "let-elektronik.dk"),
    ("Lextronic", "www.lextronic.fr"),
    ("Melopero", "www.melopero.com"),
    ("Robonine", "robonine.com"),
    ("Source Robotics", "source-robotics.com"),
    ("Botland", "botland.store"),
]

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept": "application/json,text/html,*/*"}


def get(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return r.status, r.read()


for name, dom in STORES:
    for scheme in ("https://", "http://"):
        try:
            st, body = get(f"{scheme}{dom}/products.json?limit=1")
            data = json.loads(body)
            if "products" in data:
                # 顺手看总商品数
                st2, b2 = get(f"{scheme}{dom}/products.json?limit=250")
                total = len(json.loads(b2).get("products", []))
                print(f"  ✅ {name:<16}{dom:<24}Shopify  products.json 可达，首页返回 {total} 个（≤250）")
                break
            print(f"  ⚠️  {name:<16}{dom:<24}返回 JSON 但无 products 键")
            break
        except urllib.error.HTTPError as e:
            if scheme == "https://":
                print(f"  ❌ {name:<16}{dom:<24}HTTP {e.code}")
                break
        except json.JSONDecodeError:
            print(f"  ❌ {name:<16}{dom:<24}非 JSON（不是 Shopify）")
            break
        except Exception as e:
            if scheme == "http://":
                print(f"  ❌ {name:<16}{dom:<24}{type(e).__name__}: {str(e)[:52]}")
