"""主域归一化（跨源查重与多树打标的公共依赖）

为什么需要：
  harvest_daily 存的是 `www.therobotstudio.com`，harvest_tavily 去掉 www 存
  `therobotstudio.com`，两棵树分别抓到主站和商城子域（shop./store./en.）时
  字符串对不上，会建出两条独立线索并各自出卡 —— 重复发信比不发更伤品牌。

规则：
  - 去掉 www. / www2. / shop. / store. / en. / de. 等常见前缀（仅当还有后续点）
  - 公共托管域（github.com / youtube.com …）不归一化：`x.github.io` 是不同公司
  - 空值返回空串，调用方自行跳过（不参与唯一约束）
"""

PUBLIC_HOSTS = {
    "youtube.com", "github.com", "twitter.com", "x.com", "facebook.com",
    "linkedin.com", "instagram.com", "medium.com", "reddit.com",
    "wikipedia.org", "substack.com", "wordpress.com", "blogspot.com",
    "tumblr.com", "notion.site",
}

STRIP_PREFIXES = ("www.", "www2.", "www3.", "shop.", "store.", "en.", "de.",
                  "fr.", "it.", "es.", "jp.", "us.", "eu.")

# 2026-12-23 v3.4：纯子域脏词（不能当公司展示名）；clean_brand_name 命中时回退 root 主体
BRAND_SUBDOMAIN_PREFIXES = {
    "docs", "shop", "store", "www", "www2", "www3", "en", "es", "de", "fr",
    "it", "jp", "uk", "us", "eu", "blog", "app", "portal", "support", "help",
    "my", "edu",
}


def clean_brand_name(domain, root_dom=""):
    """从域名推干净公司名：过滤无意义子域前缀，回退 root_domain 主体的首字母大写。
    例：docs.phospho.ai / docs.phospho.ai -> Phospho；shop.acme.com -> Acme。
    """
    def _norm(x):
        s = str(x or "").strip().lower()
        for pre in ("https://", "http://"):
            if s.startswith(pre):
                s = s[len(pre):]
        return s.strip("/").rstrip(".")

    d = _norm(domain)
    r = _norm(root_dom)
    if not d and not r:
        return ""
    first = d.split(".")[0] if d else ""
    if first and first not in BRAND_SUBDOMAIN_PREFIXES:
        base = first
    else:
        base = ""
        for label in (r or d).split("."):
            if label and label not in BRAND_SUBDOMAIN_PREFIXES:
                base = label
                break
        if not base:
            base = first or (r.split(".")[0] if r else "")
    return (base[:1].upper() + base[1:]) if base else ""


def root_domain(host):
    """把任意 host/域名归一化成主域；返回 '' 表示无法判定（调用方跳过）。"""
    if not host:
        return ""
    d = str(host).strip().lower().rstrip(".")
    if not d:
        return ""
    # 去掉协议/path 残留（有些人把整串 URL 塞进来）
    for sep in ("://", "/", "?"):
        if sep in d:
            d = d.split(sep)[-1] if sep == "://" else d.split(sep)[0]
    if d.startswith("www.") and d.count(".") >= 2:
        d = d[4:]
    if d in PUBLIC_HOSTS or d.endswith(".github.io") or d.endswith(".github.com"):
        return d
    for p in STRIP_PREFIXES:
        if d.startswith(p) and d.count(".") >= 2:
            d = d[len(p):]
            break
    return d


if __name__ == "__main__":
    cases = [
        ("www.therobotstudio.com", "therobotstudio.com"),
        ("shop.barnabasrobotics.com", "barnabasrobotics.com"),
        ("store.todsystem.com", "todsystem.com"),
        ("en.some-shop.de", "some-shop.de"),
        ("https://WWW.Example.COM/path", "example.com"),
        ("youtube.com", "youtube.com"),
        ("alice.github.io", "alice.github.io"),
        ("", ""),
        (None, ""),
        ("example.com", "example.com"),
    ]
    bad = 0
    for src, want in cases:
        got = root_domain(src)
        ok = got == want
        bad += not ok
        print(f"  {'✅' if ok else '❌'} {str(src):<34} → {got or '(空)'}"
              f"{'' if ok else '  应为 ' + (want or '(空)')}")
    print("\n" + ("✅ 全部通过" if not bad else f"❌ {bad} 条不符"))
