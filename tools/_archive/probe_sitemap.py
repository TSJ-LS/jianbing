"""从 sitemap 找舵机类目页的真实 URL"""
import re
import ssl
import urllib.request

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}


def fetch(url, timeout=30):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                timeout=timeout, context=CTX) as r:
        return r.read().decode("utf-8", "ignore")


SITES = [
    "www.lextronic.fr", "www.generationrobots.com", "eckstein-shop.de",
    "www.berrybase.de", "www.watterott.com", "let-elektronik.dk",
    "www.mybotshop.de", "www.trossenrobotics.com", "www.pololu.com",
]
KW = re.compile(r"(servo|servos|servoer|dynamixel|herkulex|hiwonder)", re.I)

for dom in SITES:
    urls = []
    for sm in ("/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml"):
        try:
            body = fetch(f"https://{dom}{sm}")
            # 若是索引，抓子 sitemap
            subs = re.findall(r"<loc>(.*?)</loc>", body)
            for s in subs[:25]:
                try:
                    urls += re.findall(r"<loc>(.*?)</loc>", fetch(s))
                except Exception:
                    pass
            urls += subs
            break
        except Exception:
            continue
    # 只留像「类目页」的（层级浅、含关键词、不是 .html 商品页）
    cands = [u for u in set(urls) if KW.search(u)
             and u.count("/") <= 5
             and not re.search(r"\.(jpg|png|pdf|js|css)$", u, re.I)]
    print(f"\n{dom}  总 URL {len(urls)}，舵机相关 {len(cands)}")
    for c in sorted(cands)[:7]:
        print(f"   {c}")
