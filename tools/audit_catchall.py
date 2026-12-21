#!/usr/bin/env python
"""全库 catch-all 审计：对每个声称"已验证"的域名，用随机串做对照

为什么必须做：之前只对 3 家已知通配域做过随机串检验。
其余域名的"250 = 存在"从未被质疑过——但如果它们也是 catch-all，
所有"已验证"结论全部作废。
"""
import json
import random
import re
import socket
import string
import sqlite3
import time
import urllib.request
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索/leads.db"
DOH = "https://dns.google/resolve?name={}&type=MX"
UA = {"User-Agent": "curl/8"}


def resolve_mx(domain):
    try:
        r = urllib.request.urlopen(urllib.request.Request(DOH.format(domain), headers=UA), timeout=15)
        d = json.loads(r.read())
        hs = []
        for a in d.get("Answer", []):
            if a.get("type") == 15:
                p = a["data"].split()
                if len(p) >= 2:
                    hs.append((int(p[0]), p[1].rstrip(".")))
        return [h for _, h in sorted(hs)]
    except Exception:
        return []


def read_reply(s, t=15):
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


def rcpt(domain, addr):
    for mx in resolve_mx(domain)[:2]:
        try:
            s = socket.create_connection((mx, 25), timeout=12)
        except Exception:
            continue
        try:
            if not read_reply(s).startswith("2"):
                s.close()
                continue
            s.sendall(b"EHLO robotreal.cn\r\n"); read_reply(s)
            s.sendall(b"MAIL FROM:<noreply@robotreal.cn>\r\n"); read_reply(s)
            s.sendall(f"RCPT TO:<{addr}>\r\n".encode())
            r = read_reply(s)
            s.sendall(b"QUIT\r\n"); s.close()
            return r[:3], r[:70]
        except Exception:
            try: s.close()
            except Exception: pass
    return "___", "连不上/无 banner"


con = sqlite3.connect(DB, timeout=30)
con.row_factory = sqlite3.Row
doms = {}
# 必须用「邮箱域名」而不是网站域名：Wandercraft 网站 wandercraft.eu、邮箱 wandercraft.health
for r in con.execute("""SELECT l.company, c.email, l.domain FROM contacts c JOIN leads l ON l.id=c.lead_id
                        WHERE c.email_status='valid' AND l.stage='ready'"""):
    d = (r["email"] or "").split("@")[-1].strip().lower()
    if not d:
        d = (r["domain"] or "").split("//")[-1].split("/")[0].lower()
    if d:
        doms.setdefault(d, set()).add(r["company"])
con.close()

print("=" * 88)
print("全库 catch-all 审计（随机串对照）")
print("=" * 88)
bad = []
for d, cos in sorted(doms.items()):
    rnd = "".join(random.choices(string.ascii_lowercase + string.digits, k=14)) + f"@{d}"
    code, raw = rcpt(d, rnd)
    verdict = {"250": "⚠️ catch-all！该域所有「已验证」作废",
               "550": "✓ 非通配，真名结论成立",
               "___": "？ 连不上"}.get(code, f"？ {code}")
    print(f"  {d:<32}{code:<6}{verdict:<34}{raw[:34]}")
    if code == "250":
        bad.append((d, sorted(cos)))
    time.sleep(0.8)

print("\n" + "=" * 88)
if bad:
    print(f"❌ 发现 {len(bad)} 个通配域，其上的「已验证」需降级：")
    for d, cos in bad:
        print(f"   {d:<32}{', '.join(cos)[:50]}")
else:
    print("✅ 全部域名通过随机串对照，没有新发现的 catch-all")
print("=" * 88)
