#!/usr/bin/env python
"""单域邮箱验证：随机串对照 + 候选地址批量试探（含重试，抗限流）

用法：
  python tools/verify_one.py source-robotics.com info@ petar@ petar.crnjak@

为什么必须重试：
  Google Workspace / Cloudflare 在连续探测时会限流，对合法地址也回
  553 5.1.3 / 500 5.5.2。把这些当成「地址不存在」是错的。
  判定顺序：先跑随机串 → 若随机串 250（catch-all），后面的 553 一律按限流处理。
"""
import json
import random
import re
import socket
import string
import sys
import time
import urllib.request

DOH = "https://dns.google/resolve?name={}&type=MX"
UA = {"User-Agent": "curl/8"}
TRANSIENT = {"553", "451", "421", "500", "___"}


def mx(domain):
    try:
        d = json.loads(urllib.request.urlopen(
            urllib.request.Request(DOH.format(domain), headers=UA), timeout=15).read())
        hs = [(int(a["data"].split()[0]), a["data"].split()[1].rstrip("."))
              for a in d.get("Answer", []) if a.get("type") == 15]
        return [h for _, h in sorted(hs)]
    except Exception:
        return []


def read(s, t=15):
    s.settimeout(t)
    b = b""
    try:
        while True:
            c = s.recv(2048)
            if not c:
                break
            b += c
            if re.search(rb"(?m)^\d{3} ", b):
                break
    except Exception:
        pass
    return b.decode("utf-8", "ignore").strip()


def probe_once(domain, addr, hosts):
    for host in hosts[:2]:
        try:
            s = socket.create_connection((host, 25), timeout=15)
        except Exception:
            continue
        try:
            if not read(s).startswith("2"):
                s.close()
                continue
            s.sendall(b"EHLO robotreal.cn\r\n"); read(s)
            s.sendall(b"MAIL FROM:<noreply@robotreal.cn>\r\n"); read(s)
            s.sendall(f"RCPT TO:<{addr}>\r\n".encode())
            r = read(s)
            s.sendall(b"QUIT\r\n"); s.close()
            return r[:3], r[:80]
        except Exception:
            try:
                s.close()
            except Exception:
                pass
    return "___", "连不上 / 无 banner"


def probe(domain, addr, hosts, tries=3):
    last = ("___", "")
    for i in range(tries):
        code, raw = probe_once(domain, addr, hosts)
        if code not in TRANSIENT:
            return code, raw
        last = (code, raw)
        time.sleep(2.5 * (i + 1))
    return last


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 1
    domain = sys.argv[1].strip().lower()
    # 参数可以是：完整地址(info@x.com) / 前缀(info) / 带尾@的前缀(info@) —— 后两种统一补全
    def _full(a):
        a = a.strip()
        if a.endswith("@"):
            return a + domain
        return a if "@" in a else f"{a}@{domain}"
    addrs = [_full(a) for a in sys.argv[2:]]
    hosts = mx(domain)

    print("=" * 76)
    print(f"域名 {domain}   MX: {', '.join(hosts[:2]) or '无'}")
    print("=" * 76)
    rnd = "".join(random.choices(string.ascii_lowercase + string.digits, k=14))
    code, raw = probe(domain, f"{rnd}@{domain}", hosts)
    is_wild = (code == "250")
    print(f"  随机串对照 {rnd}@{domain:<20}-> {code}")
    print("  判定:", "CATCH-ALL（任何地址都收，个人邮箱无法验证）" if is_wild else "非通配（250 即真实存在）")
    if is_wild:
        print("  -> 后续结果只表示「服务器会收」，不代表此人存在")
    print("-" * 76)
    for a in addrs:
        time.sleep(6.0)
        code, raw = probe(domain, a, hosts)
        if is_wild:
            mark = "通配收下" if code == "250" else f"{code}（限流，非地址问题）"
        else:
            mark = {"250": "存在", "550": "不存在", "553": "格式拒收",
                    "___": "连不上", "NO_MX": "无 MX"}.get(code, code)
        print(f"  {a:<42}{mark:<24}{raw[:34]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
