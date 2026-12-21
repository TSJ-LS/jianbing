#!/usr/bin/env python3
"""
ECS 邮箱验证可行性自检（在 ECS 上运行，只依赖标准库）

回答三个问题：
  ① 这台机器的公网 IP 有没有 PTR（反向解析）——没有的话对方会回 450
  ② 出方向 TCP 25 通不通——阿里云默认封 25，不通就完全没法验
  ③ 真发一次 SMTP 握手，看对方给什么码（250 才是能用）

用法：
    python3 ecs_preflight.py
    python3 ecs_preflight.py --target someone@example.com   # 指定测试对象

注意：SMTP 验证只做 EHLO / MAIL FROM / RCPT TO，拿到结果立即 QUIT，
      不会真正投递任何邮件。
"""
import argparse
import json
import socket
import ssl
import sys
import urllib.request

DOH = "https://dns.alidns.com/resolve?name={}&type={}"
UA = {"User-Agent": "Mozilla/5.0 preflight"}


def doh(name, rtype="MX"):
    try:
        u = DOH.format(name, rtype)
        d = json.loads(urllib.request.urlopen(
            urllib.request.Request(u, headers=UA), timeout=12).read())
        return [a.get("data") for a in d.get("Answer", [])
                if a.get("type") == {"MX": 15, "A": 1, "PTR": 12}.get(rtype, 0)]
    except Exception:
        return []


def public_ip():
    for u in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://ipinfo.io/ip"):
        try:
            return urllib.request.urlopen(
                urllib.request.Request(u, headers=UA), timeout=10).read().decode().strip()
        except Exception:
            continue
    return ""


def check_ptr(ip):
    """反向解析：用 PTR 查询确认有没有 rDNS"""
    rev = ".".join(reversed(ip.split(".")))
    names = doh(rev + ".in-addr.arpa", "PTR")
    try:
        g = socket.gethostbyaddr(ip)[0]
        names.append(g)
    except Exception:
        pass
    return sorted(set(n for n in names if n))


def check_port25(host, timeout=8):
    try:
        s = socket.create_connection((host, 25), timeout=timeout)
        banner = s.recv(256).decode("utf-8", "ignore").strip()
        s.close()
        return True, banner[:60]
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:60]}"


def smtp_probe(mx, target, helo):
    """完整握手：EHLO → MAIL FROM → RCPT TO（不投递）"""
    log = []
    try:
        s = socket.create_connection((mx, 25), timeout=12)
        s.settimeout(12)
        banner = s.recv(256).decode("utf-8", "ignore").strip()
        log.append(("banner", banner))
        s.sendall(f"EHLO {helo}\r\n".encode())
        log.append(("ehlo", s.recv(512).decode("utf-8", "ignore").strip()[:120]))
        s.sendall(b"MAIL FROM:<verify@bianjie-robotics.com>\r\n")
        log.append(("mailfrom", s.recv(256).decode("utf-8", "ignore").strip()))
        s.sendall(f"RCPT TO:<{target}>\r\n".encode())
        rcpt = s.recv(512).decode("utf-8", "ignore").strip()
        log.append(("rcpt", rcpt))
        s.sendall(b"QUIT\r\n")
        try:
            s.recv(128)
        except Exception:
            pass
        s.close()
        return log
    except Exception as e:
        log.append(("error", f"{type(e).__name__}: {str(e)[:80]}"))
        return log


def verdict(has_ptr, can25, rcpt):
    if not can25:
        return ("❌ 不可用", "出方向 25 不通。阿里云 ECS 默认封 25，需工单申请解封，"
                           "或改用付费验证 API。")
    if not has_ptr:
        return ("⚠️ 半可用", "25 通、但没有 PTR。多数服务器会在 RCPT 阶段回 "
                             "450 cannot find your reverse hostname。需先给这个 IP 配 rDNS。")
    if rcpt and rcpt.startswith("250"):
        return ("✅ 可用", "25 通 + 有 PTR + RCPT 返 250，可以正式跑邮箱验证。")
    if rcpt and rcpt.startswith(("450", "451", "550")):
        return ("⚠️ 受限", f"25 通、有 PTR，但对方回 {rcpt[:40]}。可能 IP 信誉不足。")
    return ("⚠️ 待确认", "条件看着齐，但测试对象没给出明确 250，换个目标再试。")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default="info@robot-italy.com")
    ap.add_argument("--helo", default="")
    a = ap.parse_args()

    ip = public_ip()
    print("=" * 62)
    print("ECS 邮箱验证自检")
    print("=" * 62)
    print(f"① 公网 IP      {ip or '取不到'}")

    ptr = check_ptr(ip) if ip else []
    print(f"   PTR 记录     {ptr if ptr else '❌ 无（关键：没 PTR 会被 450）'}")

    helo = a.helo or (ptr[0] if ptr else socket.getfqdn())
    print(f"   EHLO 用名    {helo}")

    print("\n② 出方向 TCP 25 连通性")
    mxs = doh("robot-italy.com", "MX") or doh("gmail.com", "MX")
    mxs = [m.split()[-1].rstrip(".") for m in mxs if m][:3]
    ok_any = False
    for mx in mxs:
        ok, msg = check_port25(mx)
        print(f"   {'✅' if ok else '❌'} {mx:<38}{msg}")
        ok_any = ok_any or ok

    print(f"\n③ 真实 SMTP 握手测试（目标 {a.target}）")
    rcpt = ""
    if ok_any and mxs:
        log = smtp_probe(mxs[0], a.target, helo)
        for k, v in log:
            print(f"   {k:<10}{v}")
            if k == "rcpt":
                rcpt = v
    else:
        print("   跳过（25 不通，握手必然失败）")

    v, why = verdict(bool(ptr), ok_any, rcpt)
    print("\n" + "=" * 62)
    print(f"结论：{v}")
    print(f"  {why}")
    print("=" * 62)
    print("\n把以上输出整段发回即可判断能不能用。")


if __name__ == "__main__":
    main()
