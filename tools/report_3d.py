"""
尖兵 · 三日报告生成器

目的：用数据回答「哪一环在漏」，而不是只报「出了几条」。

用法：
    python tools/report_3d.py                # 最近 3 天
    python tools/report_3d.py --days 7
    python tools/report_3d.py --days 3 --write   # 落盘到 04-报告/
"""
import argparse
import sqlite3
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
OUTDIR = ROOT / "04-报告"


def q1(con, sql, args=()):
    r = con.execute(sql, args).fetchone()
    return (r[0] if r and r[0] is not None else 0)

def md_cell(v):
    """把库里的自由文本塞进 Markdown 表格前先清洗。

    2026-12-14 审查：查询词/公司名/备注里可能带 `|` 或换行，
    直接拼进表格会把整张表撑坏（列错位、后面的行全被吞）。
    """
    t = "" if v is None else str(v)
    return t.replace("|", "/").replace(chr(13), " ").replace(chr(10), " ").strip()



def pct(a, b):
    return f"{a}/{b} = {a / b * 100:.0f}%" if b else f"{a}/0 = —"


def current_inventory(con, min_score=0):
    """当前实际可出卡存量（统一走 daily_card.eligible_inventory，只读）。"""
    import daily_card as _dc
    return _dc.eligible_inventory(con, min_score=min_score)


def build(days=3):
    since = (date.today() - timedelta(days=days - 1)).isoformat()
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    L = []
    A = L.append

    A(f"# 尖兵 · {days} 日报告（{since} ~ {date.today()}）")
    A("")
    A("> 口径：只统计窗口内**新增**的候选，存量不算；出卡≠已发（sent_on 才是真交付）。")
    A("")

    # ── 1. 采集 ───────────────────────────────────────────
    new = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=?", (since,))
    A("## 一、采集")
    A("")
    A(f"新增候选 **{new}** 家")
    A("")
    srcs = list(con.execute("""
        SELECT COALESCE(tree_node_id,'未标') t, COUNT(*) c
        FROM candidates WHERE found_on>=? GROUP BY t ORDER BY c DESC""", (since,)))
    if srcs:
        A("| 树节点 | 新增 | 占比 |")
        A("|---|---:|---:|")
        for r in srcs:
            A(f"| {md_cell(r['t'])} | {r['c']} | {r['c']/new*100:.0f}% |")
        A("")

    # 跨树多标签：一家公司被多条树枝命中过（2026-12-14 新增）
    # 老口径下后到的命中会被直接丢弃，剪枝时会误杀「后跑但同样有效」的枝。
    try:
        cross = list(con.execute("""
            SELECT tree_node_id t, COUNT(*) c FROM candidate_nodes
            GROUP BY t ORDER BY c DESC"""))
        multi = q1(con, """SELECT COUNT(*) FROM (
            SELECT candidate_id FROM candidate_nodes
            GROUP BY candidate_id HAVING COUNT(*) >= 2)""")
        if cross:
            A("**跨树标签**（同一家公司可挂多个节点，剪枝按此口径算）")
            A("")
            A("| 树节点 | 关联公司数 |")
            A("|---|---:|")
            for r in cross:
                A(f"| {md_cell(r['t'])} | {r['c']} |")
            A("")
            A(f"跨树双命中（挂 ≥2 个节点）的公司：**{multi}** 家 —— 属高意向，背调时优先。")
            A("")
    except Exception as e:
        A("_跨树标签统计失败（%s）：%s_" % (type(e).__name__, str(e)[:80]))
        A("")

    # 查询队列消耗
    used_q = list(con.execute("""
        SELECT query,tree_node_id,found_cnt,used_on FROM query_queue
        WHERE used_on>=? ORDER BY found_cnt DESC""", (since,)))
    pend = q1(con, "SELECT COUNT(*) FROM query_queue WHERE status='pending'")
    A(f"查询队列：本窗口消耗 **{len(used_q)}** 条，剩余 pending **{pend}** 条"
      f"（约 {pend/6:.1f} 天）")
    if used_q:
        A("")
        A("| 查询（截断） | 节点 | 挖到新域名 |")
        A("|---|---|---:|")
        for r in used_q[:12]:
            A(f"| {md_cell(r['query'])[:48]} | {md_cell(r['tree_node_id'])} | {r['found_cnt']} |")
        avg = sum(r["found_cnt"] for r in used_q) / len(used_q)
        A("")
        A(f"单查询平均产出 **{avg:.1f}** 个新域名")
    A("")

    # ── 2. 分流（终端 / 渠道 / 硬剔）─────────────────────
    A("## 二、分流（三桶）")
    A("")
    A("| 桶 | 数量 | 占新增 | 含义 |")
    A("|---|---:|---:|---|")
    for b, label in (("terminal", "终端高潜"), ("channel_parked", "渠道"), ("hard_reject", "硬剔")):
        c = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? AND bucket=?", (since, b))
        A(f"| {b} | {c} | {c/new*100 if new else 0:.0f}% | {label} |")
    unk = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? "
                  "AND COALESCE(bucket,'unknown')='unknown'", (since,))
    A(f"| unknown | {unk} | {unk/new*100 if new else 0:.0f}% | 抓不到业务信号 |")
    A("")

    # ── 3. 邮箱漏斗（最关键的命中率）─────────────────────
    A("## 三、邮箱漏斗")
    A("")
    A("| 阶段 | 家数 | 相对新增 |")
    A("|---|---:|---:|")
    has_mail = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? "
                       "AND COALESCE(emails,'')<>''", (since,))
    verified = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? "
                       "AND verify_status IN ('safe','valid','role_account')", (since,))
    catchall = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? "
                       "AND verify_status='catch_all'", (since,))
    backed = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? "
                     "AND COALESCE(f_what,'')<>''", (since,))
    carded = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? "
                     "AND COALESCE(delivered_on,'')<>''", (since,))
    sent = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? "
                   "AND COALESCE(sent_on,'')<>''", (since,))
    for label, v in (("抓到邮箱", has_mail), ("验活可用（safe/valid/role_account）", verified),
                     ("通配域 catch_all", catchall), ("完成背调", backed),
                     ("出过卡", carded), ("真正发给销售", sent)):
        A(f"| {label} | {v} | {pct(v, new)} |")
    A("")
    # 头条口径必须与第六节「可直发」一致：已验证 + 已背调 + 未发送
    ready_win = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? "
                        "AND verify_status IN ('safe','valid','role_account') "
                        "AND COALESCE(f_what,'')<>'' AND COALESCE(sent_on,'')='' "
                        "AND COALESCE(status,'')<>'rejected'", (since,))
    A(f"**端到端命中率（新增 → 可直发）**：{pct(ready_win, new)}")
    A("")

    # ── 4. 验证流水（额度与命中）────────────────────────
    A("## 四、验证流水（Reoon 额度）")
    A("")
    cnt = q1(con, "SELECT COUNT(*) FROM usage_log WHERE day>=?", (since,))
    if cnt:
        by_st = list(con.execute("""
            SELECT status, COUNT(*) c FROM usage_log WHERE day>=?
            GROUP BY status ORDER BY c DESC""", (since,)))
        A(f"窗口内消耗 **{cnt}** 条验证额度")
        A("")
        A("| 验证结果 | 条数 | 占比 |")
        A("|---|---:|---:|")
        for r in by_st:
            A(f"| {r['status']} | {r['c']} | {r['c']/cnt*100:.0f}% |")
        by_key = list(con.execute("""
            SELECT key_idx, COUNT(*) c FROM usage_log WHERE day>=?
            GROUP BY key_idx ORDER BY key_idx""", (since,)))
        A("")
        A("按 key：" + " / ".join(f"key{r['key_idx']} {r['c']} 条" for r in by_key))
    else:
        A("_本窗口没有验证流水（usage_log 从 2026-12-11 起记账）_")
    A("")

    # ── 4b. Hunter 消耗与决策人命中 ─────────────────────
    A("## 四b、Hunter 决策人（付费池）")
    A("")
    try:
        hu = con.execute("""SELECT COUNT(*) calls, COALESCE(SUM(calls),0) c,
                            COALESCE(SUM(found),0) f FROM hunter_usage WHERE day>=?""",
                         (since,)).fetchone()
        if hu and hu["calls"]:
            A(f"窗口内调用 **{hu['calls']}** 个域，累计 {hu['c']} 次 search，"
              f"拿到决策人 **{hu['f']}** 个（命中率 {hu['f']/hu['calls']*100:.0f}%）")
            # 必须带窗口过滤，否则报的是全库累计数，和上面「窗口内」口径不一致
            hot = q1(con, """SELECT COUNT(*) FROM candidates
                WHERE hunter_counted_on>=? AND COALESCE(hunter_personal,0)>0""", (since,))
            cold = q1(con, """SELECT COUNT(*) FROM candidates
                WHERE hunter_counted_on>=? AND COALESCE(hunter_personal,0)=0""", (since,))
            A("")
            A(f"- 免费预检：有个人邮箱 {hot} 个域 / 无个人邮箱 {cold} 个域（后者一分没花）")
            A(f"- 免费预检共省下约 {cold} 次 search 额度")
        else:
            A("_本窗口无 Hunter 调用_")
    except Exception as e:
        A("_Hunter 板块生成失败（%s）：%s_" % (type(e).__name__, str(e)[:80]))
    A("")

    # ── 5. 硬剔原因（优化选词的依据）────────────────────
    A("## 五、硬剔原因分布（改查询词的依据）")
    A("")
    reasons = Counter()
    # note 形如 " | 分流:云台/PTZ | 评估核实：…"，要看**最终**判定原因
    KEEP = ("停业", "同行", "中国", "媒体", "展会", "加工", "租赁", "二手", "备件",
            "分销", "不对口", "非买家", "评估", "原厂", "CRM", "影视", "无人机", "卫星")
    for r in con.execute("""SELECT note FROM candidates
                            WHERE found_on>=? AND bucket='hard_reject'""", (since,)):
        segs = [s.strip() for s in (r["note"] or "").split("|") if s.strip()]
        pick = ""
        for s in reversed(segs):
            if any(k in s for k in KEEP):
                pick = s.replace("分流:", "")[:24]
                break
        if not pick and segs:
            pick = segs[-1][:24]
        if pick:
            reasons[pick] += 1

    if reasons:
        A("| 原因 | 家数 |")
        A("|---|---:|")
        for k, v in reasons.most_common(10):
            A(f"| {k} | {v} |")
    else:
        A("_本窗口无硬剔记录_")
    A("")
    # ── 6. 结论与建议 ───────────────────────────────────
    A("## 六、本窗口结论")
    A("")
    terminal_new = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? AND bucket='terminal'", (since,))
    hard_new = q1(con, "SELECT COUNT(*) FROM candidates WHERE found_on>=? AND bucket='hard_reject'", (since,))
    history_carded = q1(con, "SELECT COUNT(*) FROM candidates WHERE COALESCE(delivered_on,'')<>''")
    history_sent = q1(con, "SELECT COUNT(*) FROM candidates WHERE COALESCE(sent_on,'')<>''")
    queue_open = q1(con, """SELECT COUNT(*) FROM form_queue
        WHERE status IN ('pending','we_email','verify')""")
    _inv = None
    try:
        _inv = current_inventory(con)
    except Exception as e:
        A("_当前库存口径生成失败（%s）：%s_" % (type(e).__name__, str(e)[:80]))

    if new:
        A(f"- 终端占比 {terminal_new/new*100:.0f}%，硬剔占比 {hard_new/new*100:.0f}%")
        if has_mail:
            A(f"- 抓邮箱成功率 {has_mail/new*100:.0f}%，验活转化 {verified/has_mail*100:.0f}%")
        if verified:
            A(f"- 验活后能出卡 {carded/verified*100:.0f}%（缺口多在背调与发送两头）")
    A(f"- 历史累计产出（delivered_on 非空）：**{history_carded}**｜历史累计已发送：**{history_sent}**")
    if _inv is not None:
        _ca = _inv["terminal_catch_all"] + _inv["channel_catch_all"]
        A(f"- 当前实际可出卡存量：非特效终端 **{_inv['terminal_non_anim']}** / 特效终端 **{_inv['terminal_anim']}**"
          f" / 渠道 **{_inv['channel_regular']}**｜通配候补 **{_ca}**"
          f"（终端 {_inv['terminal_catch_all']} / 渠道 {_inv['channel_catch_all']}）")
    A("- 内部队列待处理：" + str(queue_open))
    A("")
    A("### 优化建议（自动生成，需人工判断）")
    A("")
    if new and terminal_new / new < 0.25:
        A("- ⚠ 终端占比偏低：查询词需要更贴「造设备」而不是「卖零件」，建议换垂类词")
    if has_mail and verified / has_mail < 0.5:
        A("- ⚠ 验活转化偏低：多为 catch_all 或无邮箱，建议加强 L2/L3 深挖")
    if backed and carded / max(backed, 1) < 0.6:
        A("- ⚠ 背调后出卡率偏低：检查是否卡在验证额度或技术路线核实")
    A("")

    # ── 7. 销售反馈（闭环）────────────────────────────
    A("## 七、销售反馈")
    A("")
    try:
        fb_total = q1(con, "SELECT COUNT(*) FROM feedback")
        sent_total = q1(con, "SELECT COUNT(*) FROM candidates WHERE COALESCE(sent_on,'')<>''")
        A(f"累计交付 **{sent_total}** 家，feedback 记录 **{fb_total}** 条")
        if fb_total:
            rows_fb = list(con.execute("""
                SELECT result, company, note, logged_at FROM feedback
                ORDER BY id DESC LIMIT 8"""))
            A("")
            A("| 记录日 | 结果 | 公司 | 备注（截断） |")
            A("|---|---|---|---|")
            for r in rows_fb:
                A(f"| {md_cell(r['logged_at'])} | {md_cell(r['result'])} "
                  f"| {md_cell(r['company']) or '未指明'} | {md_cell(r['note'])[:40]} |")
            known = [r for r in rows_fb if r["company"]]
            A("")
            if not known:
                A("> ⚠ **反馈缺公司名**：无法按来源（树节点/垂类）算回复率，"
                  "也就无法剪枝。下次问销售必须拿到「具体哪几家」。")
        else:
            A("")
            A("_销售尚未回填，无法做来源剪枝_")
    except Exception as e:
        # 2026-12-14 审查：原来一律报「表不存在」，会把列缺失/格式错误都说成表问题。
        A("_销售反馈板块生成失败（%s）：%s_" % (type(e).__name__, str(e)[:80]))
    A("")
    con.close()
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    if a.days < 1:
        ap.error("--days 必须 >= 1（0 或负数会把窗口算到未来，产出空报告）")

    text = build(a.days)
    print(text)

    if a.write:
        OUTDIR.mkdir(exist_ok=True)
        p = OUTDIR / f"报告-{date.today()}-近{a.days}天.md"
        p.write_text(text.replace("\n", "\r\n"), encoding="utf-8")
        print(f"\n✓ 已写入 {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
