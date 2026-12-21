#!/usr/bin/env python
"""邮箱验证器 —— 复刻 Hunter/Snovio 的核心机制（格式候选 + SMTP 握手 + catch-all 识别）

原理：不发信，只连对方邮件服务器的 25 端口问一句「这个地址存在吗」，
服务器回 250（存在）/ 550（不存在）。这是唯一能真正确认具体人邮箱的办法。

用法：
    python tools/verify_email.py --name "Andrea Pagnin" --domain gbionics.ai
    python tools/verify_email.py --email someone@example.com
    python tools/verify_email.py --pending          # 验证库里标记为「推断·不入卡」的
    python tools/verify_email.py --pending --apply  # 验证通过的直接写回数据库

前提：出站 25 端口要能真的跑 SMTP（不只是 TCP 连得上）。
   代理 TUN 模式会接管所有 TCP，导致 1.1.1.1:25 这种不该通的地址也「连得上」。
   本脚本用「连 Google 真实 MX 能否收到 220 banner」做正向自检。
"""
import argparse
import json
import pathlib
import random
import re
import socket
import sqlite3
import string
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索/leads.db"
UA = {"User-Agent": "curl/8"}

MAIL_FROM = "verify@robotreal.cn"
PING_MX = "aspmx.l.google.com"

CRLF = bytes([13, 10])
NL = chr(13) + chr(10)

CANDIDATE_PATTERNS = [
    "{first}.{last}",
    "{first}{last}",
    "{first}",
    "{f}.{last}",
    "{first}_{last}",
    "{f}{last}",
]

RATE_DELAY = 2.0

_dns_cache = {}


def doh(name, qtype):
    key = (name, qtype)
    if key in _dns_cache:
        return _dns_cache[key]
    for _ in range(3):
        try:
            url = "https://dns.google/resolve?name=" + name + "&type=" + qtype
            req = urllib.request.Request(url, headers=UA)
            data = json.loads(urllib.request.urlopen(req, timeout=12).read())
            ans = [a.get("data") for a in data.get("Answer", [])]
            _dns_cache[key] = ans
            return ans
        except Exception:
            time.sleep(1)
    _dns_cache[key] = []
    return []


def mx_hosts(domain):
    out = []
    for d in doh(domain, "MX") or []:
        if d and " " in d:
            parts = d.split()
            try:
                out.append((int(parts[0]), parts[1].rstrip(".")))
            except (ValueError, IndexError):
                continue
    return [h for _, h in sorted(out)]


def host_ip(host):
    for a in doh(host, "A") or []:
        if a and a.count(".") == 3:
            return a
    return None


def recv_until_eol(sock, total_timeout=12):
    """TCP 会分片，必须循环收到行尾为止（只 recv 一次只会拿到 1 个字节）"""
    buf = b""
    deadline = time.time() + total_timeout
    while time.time() < deadline:
        try:
            chunk = sock.recv(1024)
            if not chunk:
                break
            buf += chunk
            if CRLF in buf:
                break
        except socket.timeout:
            continue
    return buf


def read_reply(sock):
    """读一条完整 SMTP 应答；处理 250-xxx 多行续行"""
    lines = []
    for _ in range(50):
        buf = recv_until_eol(sock, 12)
        if not buf:
            break
        for ln in buf.decode(errors="ignore").split(NL):
            ln = ln.strip()
            if not ln:
                continue
            lines.append(ln)
            if re.match(r"^\d{3} ", ln):
                return lines
    return lines


def check_port25():
    ip = host_ip(PING_MX)
    if not ip:
        return False, "DNS_FAIL：解析不到测试用 MX"
    try:
        s = socket.create_connection((ip, 25), timeout=12)
        s.settimeout(3)
        banner = recv_until_eol(s)
        s.close()
        if banner.startswith(b"220"):
            head = banner[:60].decode(errors="ignore").strip()
            return True, "OK：" + PING_MX + " 返回 " + head
        return False, "BLOCKED：连上了但收不到 220 banner（收到 " + repr(banner[:20]) + "）"
    except Exception as e:
        return False, "UNREACHABLE：" + type(e).__name__ + " —— 出站 25 被封"


def smtp_probe(address, domain):
    hosts = [h for h in mx_hosts(domain) if host_ip(h)]
    if not hosts:
        return "NO_MX", "该域名没有 MX 记录，收不了邮件"

    last_err = ""
    for host in hosts[:2]:
        ip = host_ip(host)
        try:
            s = socket.create_connection((ip, 25), timeout=15)
            s.settimeout(3)
            banner = read_reply(s)
            if not banner or not banner[0].startswith("220"):
                s.close()
                return "BLOCKED", host + " 未返回 220"
            s.sendall(b"EHLO robotreal.cn" + CRLF)
            read_reply(s)
            s.sendall(("MAIL FROM:<" + MAIL_FROM + ">").encode() + CRLF)
            read_reply(s)
            s.sendall(("RCPT TO:<" + address + ">").encode() + CRLF)
            rcpt = read_reply(s)
            s.sendall(b"QUIT" + CRLF)
            s.close()
            last = rcpt[-1] if rcpt else ""
            code = last[:3] if last[:3].isdigit() else "???"
            return code, last[:100]
        except Exception as e:
            last_err = host + ": " + type(e).__name__
            continue
    return "ERR", last_err or "全部 MX 均不可达"


def is_catch_all(domain):
    rnd = "".join(random.choices(string.ascii_lowercase + string.digits, k=14))
    code, _ = smtp_probe("zz" + rnd + "@" + domain, domain)
    return code in ("250", "251")


def name_parts(name):
    cleaned = re.sub(r"[（(].*?[）)]", "", name).strip()
    toks = [t for t in re.split(r"\s+", cleaned) if t]
    toks = [t for t in toks if t.isalpha()]
    if len(toks) < 2:
        return None
    return toks[0].lower(), toks[-1].lower()


def candidates(name, domain):
    p = name_parts(name)
    if not p:
        return []
    first, last = p
    out = []
    for pat in CANDIDATE_PATTERNS:
        local = pat.format(first=first, last=last, f=first[0])
        addr = local + "@" + domain
        if addr not in out:
            out.append(addr)
    return out


def verify_one(name, domain, verbose=True):
    cands = candidates(name, domain)
    if not cands:
        return {"name": name, "domain": domain, "status": "NO_NAME",
                "email": None, "note": "人名切不出姓和名"}
    if is_catch_all(domain):
        return {"name": name, "domain": domain, "status": "CATCH_ALL",
                "email": None, "note": "域名通配收信，任何地址都回 250 —— 验证不出具体人"}
    for addr in cands:
        code, msg = smtp_probe(addr, domain)
        time.sleep(RATE_DELAY)
        if code in ("250", "251"):
            if verbose:
                print("    HIT " + addr + "  <- " + code + " " + msg)
            return {"name": name, "domain": domain, "status": "VALID",
                    "email": addr, "note": msg}
        if code in ("450", "451", "452"):
            return {"name": name, "domain": domain, "status": "GREY",
                    "email": addr, "note": "临时拒绝：" + msg}
        if code in ("BLOCKED", "ERR", "NO_MX"):
            return {"name": name, "domain": domain, "status": code,
                    "email": None, "note": msg}
        if verbose:
            print("    miss " + addr + "  <- " + code)
    return {"name": name, "domain": domain, "status": "INVALID",
            "email": None, "note": "所有候选格式均被拒绝"}


def load_pending():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    rows = con.execute("""
        SELECT c.id, c.name, l.company, l.domain AS web,
               (SELECT c2.email FROM contacts c2
                 WHERE c2.lead_id = c.lead_id AND c2.email <> '' LIMIT 1) AS known
        FROM contacts c JOIN leads l ON l.id = c.lead_id
        WHERE c.verified LIKE '%推断%' AND c.name NOT LIKE '（%'
    """).fetchall()
    con.close()
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name")
    ap.add_argument("--domain")
    ap.add_argument("--email")
    ap.add_argument("--pending", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--skip-check", action="store_true")
    args = ap.parse_args()

    if not args.skip_check:
        ok, msg = check_port25()
        print("[网络自检] " + msg)
        print("")
        if not ok:
            print("出站 25 跑不了 SMTP，验证做不了。处理办法：")
            print("  1. 关掉代理的 TUN 模式（不是切直连模式，TUN 设备要关）")
            print("  2. 换到境外 VPS 上跑本脚本")
            print("  3. 改用第三方验证 API（Emailable / Reoon / Hunter 免费额度）")
            return 2

    if args.email:
        dom = args.email.split("@")[-1]
        code, msg = smtp_probe(args.email, dom)
        print(args.email + " -> " + code + " " + msg)
        return 0

    if args.pending:
        rows = load_pending()
        if not rows:
            print("库里没有待验证的联系人")
            return 0
        print("待验证 " + str(len(rows)) + " 人")
        print("")
        results = []
        for r in rows:
            dom = None
            if r["known"] and "@" in r["known"]:
                dom = r["known"].split("@")[-1].lower()
            if not dom and r["web"]:
                dom = r["web"].replace("www.", "").strip("/")
            if not dom:
                print("  " + r["name"] + ": 拿不到域名，跳过")
                continue
            print("  " + r["name"] + " @ " + dom)
            res = verify_one(r["name"], dom)
            res["id"] = r["id"]
            res["company"] = r["company"]
            results.append(res)
            print("    -> " + res["status"] + "  " + (res["email"] or ""))

        print("")
        print("=== 汇总 ===")
        for res in results:
            print("  " + res["status"].ljust(10) + str(res["email"] or "-").ljust(42) + res["name"])

        if args.apply:
            con = sqlite3.connect(DB, timeout=30)
            n = 0
            for res in results:
                if res["status"] == "VALID":
                    con.execute(
                        "UPDATE contacts SET email=?, verified='已验证（SMTP 握手）', source=? WHERE id=?",
                        (res["email"], "SMTP 握手确认 " + res["note"], res["id"]))
                    n += 1
            con.commit()
            con.close()
            print("")
            print("[OK] " + str(n) + " 条写回数据库")
        return 0

    if args.name and args.domain:
        res = verify_one(args.name, args.domain)
        print("")
        print("结果：" + res["status"])
        print("  邮箱：" + (res["email"] or "（未确认）"))
        print("  说明：" + res["note"])
        return 0

    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
