"""平台判别：靠首页 / 静态资源标记 + 结构化数据"""
import re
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
    ("Botland", "botland.store"),
    ("Pololu", "www.pololu.com"),
    ("Generation Robots", "www.generationrobots.com"),
    ("MyBotShop", "www.mybotshop.de"),
    ("Trossen", "www.trossenrobotics.com"),
]

SIGNS = {
    "Shopify":     [r"cdn\.shopify\.com", r"Shopify\.theme"],
    "PrestaShop":  [r"prestashop", r"/modules/ps_", r"var prestashop"],
    "WooCommerce": [r"woocommerce", r"wp-content/plugins/woocommerce"],
    "Magento":     [r"mage/cookies", r"Magento_", r"/static/version\d+"],
    "BigCommerce": [r"bigcommerce\.com", r"/stencil/"],
    "Joomla":      [r"/media/jui/", r"com_content"],
}

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9,de;q=0.8"}


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return r.status, r.read().decode("utf-8", "ignore")


for name, dom in STORES:
    got = None
    for scheme in ("https://", "http://"):
        try:
            st, html = fetch(f"{scheme}{dom}/")
            got = (st, html, scheme)
            break
        except urllib.error.HTTPError as e:
            if e.code in (403, 503):
                print(f"  🛡️  {name:<18}{dom:<26}被拦 HTTP {e.code}（Cloudflare/WAF）")
                got = None
                break
            continue
        except Exception:
            continue
    if not got:
        continue
    st, html, scheme = got
    low = html.lower()
    plat = [p for p, pats in SIGNS.items() if any(re.search(x, low) for x in pats)]
    # 结构化数据线索
    hints = []
    if '"@type":"product"' in low.replace(" ", "") or '"@type": "product"' in low:
        hints.append("JSON-LD")
    if "itemprop=\"availability\"" in low or "itemprop='availability'" in low:
        hints.append("itemprop可用性")
    if "data-stock" in low or "data-available" in low:
        hints.append("data-stock")
    print(f"  {' '.join(plat) or '未知平台':<14} {name:<18}{dom:<26}{len(html)//1024}KB  "
          f"{'|'.join(hints) or '无结构化库存线索'}")
