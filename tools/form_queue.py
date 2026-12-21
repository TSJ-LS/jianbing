"""
表单直投队列：把「只有联系表单」的公司变成可执行任务

背景：GitHub 与 D 两条源实测下来，20 人以下的小硬件公司绝大多数只留 Contact 表单，
官网无公开邮箱。销售不投表单，但我们可以替销售投。

本模块负责「投递前的机械工作」：
  - 探测表单是否真实可用（HTTP 200 + 有 email/message 字段）
  - 记录 action / 字段名 / 是否有验证码
  - 写 form_queue 表，状态 pending

真正的填写与提交由 agent 用浏览器完成（需要人工确认文案），本模块不自动提交，
避免变成群发垃圾。

用法：
    python tools/form_queue.py              # 探测并入库（高信号缺邮箱的）
    python tools/form_queue.py --list       # 看队列
    python tools/form_queue.py --domains a.com,b.com
"""
import argparse
import re
import ssl
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}

PATHS = ["/contact", "/contact-us", "/contacts", "/about", "/about-us",
         "/support", "/impressum", "/imprint", "/kontakt", "/contacto",
         "/pages/contact", "/en/contact"]
FORM = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.I | re.S)
NAME = re.compile(r'name=["\']([^"\']+)["\']', re.I)
ACTION = re.compile(r'action=["\']([^"\']*)["\']', re.I)
CAPTCHA = re.compile(r"(recaptcha|hcaptcha|turnstile|captcha)", re.I)

DDL = """
CREATE TABLE IF NOT EXISTS form_queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    domain        TEXT UNIQUE,
    company       TEXT,
    country       TEXT,
    form_url      TEXT,
    action        TEXT,
    fields        TEXT,
    has_captcha   INTEGER DEFAULT 0,
    signal        INTEGER DEFAULT 0,
    status        TEXT DEFAULT 'pending',
    note          TEXT,
    created_on    TEXT
)"""


def get(url, timeout=16):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                    timeout=timeout, context=CTX) as r:
            if "text" not in r.headers.get("Content-Type", ""):
                return ""
            return r.read(400_000).decode("utf-8", "ignore")
    except Exception:
        return ""


def find_form(dom):
    for p in PATHS:
        url = f"https://{dom}{p}"
        html = get(url)
        if not html:
            continue
        for attrs, body in FORM.findall(html):
            names = [n for n in NAME.findall(body) if not n.startswith("_")]
            if not any(re.search(r"mail|message|msg|comment|subject|name", n, re.I)
                       for n in names):
                continue
            act = ACTION.search(attrs)
            return {
                "form_url": url,
                "action": urljoin(url, act.group(1)) if act else url,
                "fields": ",".join(names[:12]),
                "has_captcha": 1 if CAPTCHA.search(html) else 0,
            }
        time.sleep(0.4)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--domains", default="")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()

    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute(DDL)
    con.commit()

    if a.list:
        rows = list(con.execute("""SELECT domain,company,form_url,fields,has_captcha,
                                   signal,status FROM form_queue ORDER BY signal DESC"""))
        print(f"表单队列 {len(rows)} 条\n")
        for r in rows:
            cap = "有验证码" if r["has_captcha"] else "可直接投"
            print(f"  {r['domain']:<26}{cap:<8}舵机词{r['signal']:<3}{r['status']:<10}"
                  f"{(r['company'] or '')[:20]}")
            print(f"  {'':26}{r['form_url'][:70]}")
        con.close()
        return 0

    if a.domains:
        doms = [d.strip() for d in a.domains.split(",") if d.strip()]
    else:
        doms = [r["domain"] for r in con.execute("""
            SELECT domain FROM candidates
            WHERE status NOT IN ('rejected','parked_qdd') AND COALESCE(emails,'')='' AND domain<>''
              AND (servo_hits>=1 OR source='pdf')
            ORDER BY servo_hits DESC LIMIT 15""")]

    ok = 0
    for d in doms:
        f = find_form(d)
        if not f:
            print(f"  · {d:<26}无可用表单")
            continue
        row = con.execute("SELECT name,location FROM candidates WHERE domain=?",
                          (d,)).fetchone()
        con.execute("""INSERT INTO form_queue
            (domain,company,country,form_url,action,fields,has_captcha,signal,created_on)
            VALUES (?,?,?,?,?,?,?,?,date('now'))
            ON CONFLICT(domain) DO UPDATE SET form_url=excluded.form_url,
                action=excluded.action, fields=excluded.fields,
                has_captcha=excluded.has_captcha""",
                    (d, row["name"] if row else "", row["location"] if row else "",
                     f["form_url"], f["action"], f["fields"], f["has_captcha"],
                     con.execute("SELECT COALESCE(servo_hits,0) FROM candidates WHERE domain=?",
                                 (d,)).fetchone()[0]))
        ok += 1
        print(f"  ✓ {d:<26}{'有验证码' if f['has_captcha'] else '可直接投':<8}{f['fields'][:44]}")
        time.sleep(0.6)

    con.commit()
    n = con.execute("SELECT COUNT(*) FROM form_queue WHERE status='pending'").fetchone()[0]
    print(f"\n本次入队 {ok} 条；队列待投 {n} 条")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
