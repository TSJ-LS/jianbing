"""渠道快筛取证：抓首页/常见舵机页，客观统计品牌词与飞特命中

不做判断，只出证据。判死活由人/Agent 看过证据后写 --what。
用法：python tools/channel_probe.py domain1 domain2 ...
"""
import re
import ssl
import sys
import urllib.request

CTX_VERIFY = ssl.create_default_context()
# 少数小站证书过期/自签，严格校验会直接抓不到 → 仅在这种情况下降级重试一次。
# 不全局关校验：探测结果会被当成「在售舵机」的证据，任由中间人改写等于证据可伪造。
CTX_INSECURE = ssl.create_default_context()
CTX_INSECURE.check_hostname = False
CTX_INSECURE.verify_mode = ssl.CERT_NONE

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}

PATHS = ["", "/servo", "/servos", "/en/", "/shop"]
BRANDS = {
    "FEETECH": r"feetech",
    "Savox": r"savox",
    "Dynamixel": r"dynamixel",
    "ROBOTIS": r"robotis",
    "Futaba": r"futaba",
    "Hitec": r"hitec",
    "KST": r"(?<![A-Za-z])kst(?![A-Za-z])",
    "Hiwonder": r"hiwonder",
    "Graupner": r"graupner",
    "JR": r"(?<![A-Za-z])jr(?![A-Za-z])",
}
SIGNAL = {
    "舵机词": r"servo",
    "机器人": r"robot",
    "套件": r"(?<![A-Za-z])kit(?![A-Za-z])|(?<![A-Za-z])bausatz(?![A-Za-z])",
}


def fetch(url):
    """先按严格 TLS 校验抓；仅证书类错误才降级重试一次。

    2026-12-14 修（审查两处）：
      ① 原来 utf-8 decode(errors="ignore") 永不抛异常 → latin-1 兜底是死代码，
         非 UTF-8 页面会静默丢字节，品牌词可能被吞。现在严格 decode，失败才切 latin-1。
      ② 原来全局 CERT_NONE → 中间人可伪造「在售舵机」证据。现在默认校验。
    注意：证书错误实际是 urllib.error.URLError 包着 ssl.SSLError，
    只写 `except ssl.SSLError` 接不住（实测 f3x.de / mg-modellbau.de 直接变成抓不到）。
    """
    for idx, ctx in enumerate((CTX_VERIFY, CTX_INSECURE)):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=12, context=ctx) as r:
                raw = r.read(120000)
        except Exception as e:
            msg = str(e).upper()
            ssl_like = ("SSL" in msg or "CERTIFICATE" in msg or "CERT_" in msg)
            if idx == 0 and ssl_like:
                continue                    # 证书问题 → 换不校验的 context 再试一次
            return ""
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1", "ignore")
    return ""


def probe(domain):
    text = ""
    for p in PATHS:
        t = fetch(f"https://{domain}{p}")
        if t and len(t) > 400:
            text += t
        if len(text) > 250000:
            break
    low = text.lower()
    hits = {}
    for name, pat in BRANDS.items():
        n = len(re.findall(pat, low))
        if n:
            hits[name] = n
    sig = {k: len(re.findall(p, low)) for k, p in SIGNAL.items()}
    return len(text), hits, sig


def main():
    domains = sys.argv[1:]
    if not domains:
        print("用法: python tools/channel_probe.py a.com b.com …")
        return
    for d in domains:
        size, hits, sig = probe(d)
        if size < 400:
            print(f"  ✗ {d:<26} 抓不到（{size} 字节）")
            continue
        feetech = hits.get("FEETECH", 0)
        flag = "⛔ 飞特" if feetech else "  "
        brands = " ".join(f"{k}×{v}" for k, v in sorted(hits.items(), key=lambda x: -x[1])
                          if k != "FEETECH") or "（无竞品品牌词）"
        s = " ".join(f"{k}{v}" for k, v in sig.items())
        print(f"  {flag} {d:<26}{size//1000:>4}KB  {brands:<52}{s}")


if __name__ == "__main__":
    main()
