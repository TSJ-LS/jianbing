#!/usr/bin/env python
"""第二批剩余域名的重验（修正地址格式后）

每个域：
  1) 随机串对照 —— 250 说明 catch-all（任何地址都收，无信息）
  2) 真实/候选地址 —— 250=存在，550 User unknown=不存在，550 Access denied=对方拦
间隔 10 秒，避免限流把 250 伪造成 553。
"""
import json
import random
import re
import socket
import string
import time
import urllib.request

# 多源兜底：dns.google / cloudflare 在国内会 SSL 握手超时，阿里 DNS 稳定
DOH_PROVIDERS = [
    "https://dns.alidns.com/resolve?name={}&type=MX",
    "https://dns.google/resolve?name={}&type=MX",
]
UA = {"User-Agent": "curl/8", "accept": "application/dns-json"}

TARGETS = [
    ("let-elektronik.dk", ["info@let-elektronik.dk"]),
    ("lextronic.fr", ["lextronic@lextronic.fr", "info@lextronic.fr"]),
    ("robot-italy.com", ["orders@robot-italy.com", "info@robot-italy.com"]),
    ("almond.bot", ["hello@almond.bot", "saba@almond.bot"]),
    ("anninrobotics.com", ["info@anninrobotics.com", "chris@anninrobotics.com"]),
    ("botland.store", ["bok@botland.store"]),
    ("jizai.ai", ["ishikawa@jizai.ai"]),
    ("mchobby.be", ["hello@mchobby.be", "info@mchobby.be"]),
    ("melopero.com", ["info@melopero.com"]),
    ("robonine.com", ["hello@robonine.com", "nikita@robonine.com"]),
    ("source-robotics.com", ["info@source-robotics.com", "petar@source-robotics.com"]),
]


def mx(d):
    """依次尝试各 DoH 源；全失败则本地解析兜底。返回 (主机列表, 用哪个源)"""
    for url in DOH_PROVIDERS:
        try:
            j = json.loads(urllib.request.urlopen(
                urllib.request.Request(url.format(d), headers=UA), timeout=12).read())
        except Exception:
            continue
        hs = [(int(a["data"].split()[0]), a["data"].split()[1].rstrip("."))
              for a in j.get("Answer", []) if a.get("type") == 15]
        if hs:
            return [h for _, h in sorted(hs)], url.split("/")[2]
    # 兜底：本地 DNS（只有 A 记录也能连，很多 MX 主机与站点同 IP）
    try:
        socket.getaddrinfo(d, 25)
        return [d], "local"
    except Exception:
        return [], "失败"


def rd(s, t=18):
    s.settimeout(t)
    b = b""
    try:
        while True:
            c = s.recv(4096)
            if not c:
                break
            b += c
            if re.search(rb"(?m)^\d{3} ", b):
                break
    except Exception:
        pass
    return b.decode("utf-8", "ignore").strip()


def probe(dom, addr, hosts):
    for h in hosts[:2]:
        try:
            s = socket.create_connection((h, 25), timeout=15)
        except Exception:
            continue
        try:
            if not rd(s).startswith("2"):
                s.close()
                continue
            s.sendall(b"EHLO robotreal.cn\r\n"); rd(s)
            s.sendall(b"MAIL FROM:<noreply@robotreal.cn>\r\n"); rd(s)
            s.sendall(("RCPT TO:<" + addr + ">\r\n").encode())
            r = rd(s)
            s.sendall(b"QUIT\r\n"); s.close()
            return r
        except Exception:
            try:
                s.close()
            except Exception:
                pass
    return "（连不上）"


def verdict(r, is_wild):
    if r.startswith("250"):
        return "catch-all·无信息" if is_wild else "★ 存在"
    if "5.1.1" in r:
        return "不存在"
    if "Access denied" in r or "5.7.1" in r:
        return "对方拦截"
    if r.startswith("45"):
        return "临时（greylist）"
    if r.startswith("501") or r.startswith("553"):
        return "报文/限流"
    return r[:16]


out = {}
for dom, addrs in TARGETS:
    hosts, src = mx(dom)
    print(f"\n{'='*70}\n# {dom}   源={src}   MX: {', '.join(hosts[:1]) or '无'}")
    if not hosts:
        out[dom] = {"error": "解析失败"}
        continue
    rnd = "".join(random.choices(string.ascii_lowercase + string.digits, k=14)) + "@" + dom
    time.sleep(10)
    rr = probe(dom, rnd, hosts)
    is_wild = rr.startswith("250")
    print(f"  随机串 {rnd[:30]:<32}→ {verdict(rr, False)}")
    res = {"catch_all": is_wild, "addrs": {}}
    for a in addrs:
        time.sleep(10)
        r = probe(dom, a, hosts)
        v = verdict(r, is_wild)
        print(f"  {a:<34}→ {v:<16}{r[:44]}")
        res["addrs"][a] = {"code": r[:3], "verdict": v, "raw": r[:90]}
    out[dom] = res

with open(r"C:\Users\Administrator\Desktop\外贸获客\02-线索\_recheck2.json", "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=1)
print("\n[完成] 结果已存 _recheck2.json")
