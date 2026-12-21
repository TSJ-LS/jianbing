"""风险词公共闸门（2026-12-17）

技术未证实 / 待核 / 租赁 / 二手 / 整机分销等，一律不允许出卡或进开发信路由。
daily_card 三个选池函数与 outreach_route.build_todo 共用本函数。
"""
RISK_WORDS = ("未证实", "待核实", "待核", "未确认", "可能分包", "轮驱",
              "整机分销", "不单采", "租赁", "二手", "经纪")


def risk_hits(row):
    """返回命中的风险词列表（查 f_caution + note；无字段按空处理）"""
    parts = []
    for k in ("f_caution", "note"):
        try:
            v = row[k]
        except Exception:
            v = None
        if v:
            parts.append(str(v))
    s = " ".join(parts)
    return [w for w in RISK_WORDS if w in s]
