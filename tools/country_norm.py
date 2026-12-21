"""
国家/地区名归一化（2026-12-17）

目的：库里的 location 来自 Hunter / Agent / 手工多种来源，中英混杂
（'United States of America' / 'USA' / 'USA (Las Vegas, NV)' / 'Shenzhen, China' / '台湾'）。
统一成**中文标准国名**，便于「硬拦截国」判定与出卡「国家」列。

用法：
    from country_norm import normalize_country, is_banned_location
    normalize_country('United States of America') -> '美国'
    normalize_country('USA (Las Vegas, NV)')     -> '美国'
    normalize_country('Shenzhen, China')         -> '中国'
    normalize_country('台湾')                     -> '中国台湾'
"""
import re

# 英文/别名 → 中文标准名（全部小写做 key）
_EN2CN = {
    "china": "中国", "cn": "中国", "prc": "中国", "people's republic of china": "中国",
    "hong kong": "中国香港", "hongkong": "中国香港", "hk": "中国香港",
    "taiwan": "中国台湾", "tw": "中国台湾", "taiwan, province of china": "中国台湾",
    "macau": "中国澳门", "macao": "中国澳门", "mo": "中国澳门",
    "united states": "美国", "usa": "美国", "us": "美国", "u.s.": "美国", "u.s.a.": "美国",
    "united states of america": "美国", "america": "美国",
    "united kingdom": "英国", "uk": "英国", "u.k.": "英国", "great britain": "英国", "england": "英国",
    "germany": "德国", "deutschland": "德国",
    "france": "法国", "italy": "意大利", "spain": "西班牙", "portugal": "葡萄牙",
    "netherlands": "荷兰", "holland": "荷兰", "belgium": "比利时", "poland": "波兰",
    "czech republic": "捷克", "czechia": "捷克", "denmark": "丹麦", "sweden": "瑞典",
    "norway": "挪威", "finland": "芬兰", "switzerland": "瑞士", "austria": "奥地利",
    "ireland": "爱尔兰", "hungary": "匈牙利", "romania": "罗马尼亚", "croatia": "克罗地亚",
    "greece": "希腊", "bulgaria": "保加利亚", "slovakia": "斯洛伐克", "slovenia": "斯洛文尼亚",
    "lithuania": "立陶宛", "latvia": "拉脱维亚", "estonia": "爱沙尼亚", "serbia": "塞尔维亚",
    "turkey": "土耳其", "türkiye": "土耳其", "turkiye": "土耳其",
    "israel": "以色列", "india": "印度", "japan": "日本",
    "korea": "韩国", "south korea": "韩国", "republic of korea": "韩国",
    "singapore": "新加坡", "vietnam": "越南", "viet nam": "越南", "thailand": "泰国",
    "malaysia": "马来西亚", "indonesia": "印度尼西亚", "philippines": "菲律宾",
    "australia": "澳大利亚", "new zealand": "新西兰", "canada": "加拿大",
    "mexico": "墨西哥", "brazil": "巴西", "argentina": "阿根廷", "chile": "智利",
    "colombia": "哥伦比亚", "peru": "秘鲁", "costa rica": "哥斯达黎加",
    "iran": "伊朗", "russia": "俄罗斯", "russian federation": "俄罗斯",
    "north korea": "朝鲜", "dprk": "朝鲜", "korea, dprk": "朝鲜",
    "ukraine": "乌克兰", "belarus": "白俄罗斯", "kazakhstan": "哈萨克斯坦",
    "united arab emirates": "阿联酋", "uae": "阿联酋", "saudi arabia": "沙特阿拉伯",
    "qatar": "卡塔尔", "kuwait": "科威特", "egypt": "埃及", "south africa": "南非",
    "nigeria": "尼日利亚", "kenya": "肯尼亚", "morocco": "摩洛哥",
}

# 城市名兜底（库里出现过只写城市的 location）
_CITY2CN = {
    "hamburg": "德国", "munich": "德国", "münchen": "德国", "berlin": "德国", "stuttgart": "德国",
    "nashik": "印度", "ahmedabad": "印度", "pune": "印度", "bengaluru": "印度",
    "bangalore": "印度", "mumbai": "印度", "delhi": "印度", "new delhi": "印度",
    "chennai": "印度", "hyderabad": "印度",
    "changsha": "中国", "shenzhen": "中国", "tianjin": "中国", "beijing": "中国",
    "shanghai": "中国", "guangzhou": "中国", "dongguan": "中国", "ningbo": "中国",
    "suzhou": "中国", "hangzhou": "中国", "xiamen": "中国", "qingdao": "中国",
    "seoul": "韩国", "tokyo": "日本", "osaka": "日本",
    "vancouver": "加拿大", "toronto": "加拿大", "montreal": "加拿大",
    "auckland": "新西兰", "liège": "比利时", "liege": "比利时", "brussels": "比利时",
    "budapest": "匈牙利", "bucharest": "罗马尼亚", "prague": "捷克", "vienna": "奥地利",
}

CN_NAMES = {v for v in _EN2CN.values()} | {"印度尼西亚"}

# 硬拦截国（2026-12-17 口径）：中国（含港澳台同行）、伊朗、朝鲜、俄罗斯
BANNED_COUNTRIES = ("中国", "伊朗", "朝鲜", "俄罗斯")
_BANNED_FULL = frozenset(BANNED_COUNTRIES) | {"中国香港", "中国台湾", "中国澳门"}


def _norm_part(part):
    """单个片段 → 中文标准国名（认不出原样返回）"""
    p = part.strip()
    if not p:
        return ""
    low = p.lower().strip(" ,.;")

    # 已是中文标准名（可带括号城市，如 '美国 (明尼苏达)'）
    head = re.split(r"[（(]", p)[0].strip()
    if head in CN_NAMES or head in ("中国香港", "中国台湾", "中国澳门"):
        return p
    # 历史写法：台湾 / 香港 / 澳门
    if head == "台湾":
        return "中国台湾"
    if head == "香港":
        return "中国香港"
    if head == "澳门":
        return "中国澳门"

    # 整串直接命中
    if low in _EN2CN:
        return _EN2CN[low]
    # 去重音/变体
    if low.replace("ü", "u") in _EN2CN:
        return _EN2CN[low.replace("ü", "u")]

    # 开头是英文国名 + 括号（USA (Las Vegas, NV)）
    m = re.match(r"^([A-Za-z .]+?)\s*[（(]", p)
    if m and m.group(1).strip().lower() in _EN2CN:
        return _EN2CN[m.group(1).strip().lower()]

    # 按逗号/斜杠切 token 找（Shenzhen, China → 中国；Pasadena, CA, USA → 美国）
    for tok in re.split(r"[,/]", p):
        t = tok.strip().lower()
        if t in _EN2CN:
            return _EN2CN[t]
        if t in _CITY2CN:
            return _CITY2CN[t]

    # 整串是城市名
    if low in _CITY2CN:
        return _CITY2CN[low]
    # 结尾单词是城市名（China Tianjin → 中国）
    for w in low.split():
        if w in _EN2CN:
            return _EN2CN[w]
        if w in _CITY2CN:
            return _CITY2CN[w]
    return p


def normalize_country(value):
    """把混杂的 location 字符串统一成中文标准国名；空值返回 ''。"""
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    parts = [x for x in re.split(r"\s*/\s*", s) if x.strip()]
    out, seen = [], set()
    for pt in parts:
        n = _norm_part(pt)
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return " / ".join(out) if out else s


def is_banned_location(loc):
    """location 是否命中硬拦截国（中国含港澳台 / 伊朗 / 朝鲜 / 俄罗斯）

    先归一化再精确比对（避免 `俄罗斯` 误中 `白俄罗斯`）。
    """
    s = (loc or "").strip()
    if not s:
        return False
    n = normalize_country(s)
    for part in n.split(" / "):
        head = re.split(r"[（(]", part.strip())[0].strip()
        if head in _BANNED_FULL:
            return True
    return False
