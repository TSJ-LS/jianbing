#!/usr/bin/env python
"""SMTP 验证升级：用随机串做 catch-all 对照 + 换探测参数重试被拒域名

关键方法修正：
  之前只用「真实姓名候选」测，全 250 就判 catch-all —— 这不严谨。
  正确做法先测一个绝不可能存在的随机地址当对照：
    随机串 250  → 确认 catch-all（服务器收所有地址，真名结果无意义）
    随机串 550  → 不是 catch-all，那真名的 250 就是真存在
"""
import socket
import ssl
import struct
import sys
import urllib.request
import json
import re
import random
import string

DOH = "https://dns.google/resolve?name={}&type=MX"
UA = {"User-Agent": "curl/8"}


def resolve_mx(domain):
    try:
        r = urllib.request.urlopen(urllib.request.Request(DOH.format(domain), headers=UA), timeout=15)
        d = json.loads(r.read())
        hosts = []
        for a in d.get("Answer", []):
            if a.get("type") == 15:
                parts = a["data"].split()
                if len(parts) >= 2:
                    hosts.append((int(parts[0]), parts[1].rstrip(".")))
        return [h for _, h in sorted(hosts)]
    except Exception as e:
        return []


def read_reply(sock):
    sock.settimeout(20)
    buf = b""
    try:
        while True:
            chunk = sock.recv(2048)
            if not chunk:
                break
            buf += chunk
            lines = buf.decode("utf-8", "ignore").split("\r\n")
            done = False
            for ln in lines:
                if re.match(r"^\d{3} ", ln):
                    done = True
            if done:
                break
    except socket.timeout:
        pass
    return buf.decode("utf-8", "ignore").strip()


def probe(domain, addr, helo="mail.bianjie-robotics.com", mailfrom="info@bianjie-robotics.com", port=25):
    """返回 (结论, 原始应答)"""
    mxs = resolve_mx(domain)
    if not mxs:
        return "NO_MX", ""
    last = ""
    for mx in mxs[:2]:
        try:
            s = socket.create_connection((mx, port), timeout=15)
        except Exception as e:
            last = f"{mx} 连接失败 {type(e).__name__}"
            continue
        try:
            banner = read_reply(s)
            if not banner.startswith("2"):
                last = f"{mx} 无有效 banner: {banner[:40]!r}"
                s.close()
                continue
            s.sendall(f"EHLO {helo}\r\n".encode())
            read_reply(s)
            s.sendall(f"MAIL FROM:<{mailfrom}>\r\n".encode())
            mf = read_reply(s)
            if not mf.startswith("2"):
                last = f"{mx} MAIL FROM 被拒: {mf[:60]}"
                s.close()
                continue
            s.sendall(f"RCPT TO:<{addr}>\r\n".encode())
            rcpt = read_reply(s)
            s.sendall(b"QUIT\r\n")
            s.close()
            code = rcpt[:3]
            if code == "250":
                return "EXISTS", f"{mx} 250"
            if code in ("550", "551", "553"):
                return "NO_USER", f"{mx} {rcpt[:70]}"
            if code.startswith("4"):
                return "TEMPORARY", f"{mx} {rcpt[:70]}"
            return "UNKNOWN", f"{mx} {rcpt[:70]}"
        except Exception as e:
            last = f"{mx} {type(e).__name__}"
            try:
                s.close()
            except Exception:
                pass
    return "FAILED", last


def rand_local(n=14):
    return "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(n))


print("=" * 92)
print("诊断 0：确认 25 端口不是被本地代理假接管")
print("=" * 92)
for ip in ("1.1.1.1", "203.0.113.7"):
    try:
        s = socket.create_connection((ip, 25), timeout=8)
        b = read_reply(s)
        s.close()
        verdict = "⚠️ 有 SMTP banner，像真的" if b.startswith("2") else "✓ 无 banner（TCP 被接但无 SMTP 服务）→ 正常"
        print(f"  {ip}:25  {verdict}   banner={b[:40]!r}")
    except Exception as e:
        print(f"  {ip}:25  ✓ 连不上（{type(e).__name__}）→ 没有透明劫持")

print()
print("=" * 92)
print("测试 1：catch-all 真伪 —— 用随机串做对照")
print("=" * 92)
TARGETS = {
    "feather.dev": ["sales@feather.dev"],
    "engineeredarts.co.uk": ["affiliates@engineeredarts.com"],
    "perceptyne.com": ["sales@perceptyne.com"],
}
for dom, known in TARGETS.items():
    rnd = f"{rand_local()}@{dom}"
    verdict, raw = probe(dom, rnd)
    print(f"\n  {dom}")
    print(f"    随机串 {rnd[:34]:<36}→ {verdict:<10} {raw[:56]}")
    for k in known:
        v2, r2 = probe(dom, k)
        print(f"    已知   {k:<36}→ {v2:<10} {r2[:56]}")
    if verdict == "EXISTS":
        print("    结论：确认 catch-all，真名结果无参考价值")
    elif verdict == "NO_USER":
        print("    结论：**不是 catch-all**！真名返回的 250 是真实存在 → 可以推断同域其他人的格式")
    else:
        print(f"    结论：随机串探测未成功（{verdict}），需换方式")

print()
print("=" * 92)
print("测试 2：被拒域名换参数重试（换 HELO / 换信封发件域）")
print("=" * 92)
BLOCKED = [("idminer.com.tw", "info@idminer.com.tw", "hotmail.com"),
           ("mgsl.in", "sales@mgsl.in", "gmail.com"),
           ("tribotix.com", "admin@tribotix.com", "gmail.com")]
for dom, addr, mf_dom in BLOCKED:
    print(f"\n  {dom}  →  {addr}")
    combos = [
        ("默认参数", dict()),
        ("换信封发件域", dict(mailfrom=f"check@{mf_dom}")),
        ("换 HELO + 发件域", dict(helo="outlook.com", mailfrom=f"check@{mf_dom}")),
        ("587 端口", dict(port=587)),
    ]
    for label, kw in combos:
        v, r = probe(dom, addr, **kw)
        print(f"    {label:<18}{v:<10}{r[:64]}")
