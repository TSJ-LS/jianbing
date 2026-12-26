"""当日行动计划（极薄算账口）：读 mode.json + candidates 水位 + Reoon 实时余额。

用法：
    python tools/plan.py
    python tools/plan.py --active-mode steady   # 临时看另一档（不改文件）
"""
import argparse
import contextlib
import io
import json
import math
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "02-线索" / "leads.db"
MODE_FILE = ROOT / "tools" / "mode.json"
DAILY_PER_KEY = 20          # Reoon 免费日额/把；理论日容 = len(KEYS) × 此值


def load_mode(path=None, active=None):
    """返回 (mode_name, mode_cfg)。"""
    p = Path(path) if path else MODE_FILE
    d = json.loads(p.read_text(encoding="utf-8"))
    name = active or d.get("active_mode") or "fill"
    modes = d.get("modes") or {}
    if name not in modes:
        raise SystemExit(f"❌ mode.json 没有 active_mode={name!r}（有：{', '.join(modes)}）")
    return name, modes[name]


def get_quota():
    """调 verify_api.quota() 拿实时余额；返回 (daily, instant, ok, key_count)。"""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import verify_api as va
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            daily, instant, ok = va.quota()
        return daily, instant, ok, len(va.KEYS)
    except Exception as e:
        print(f"  ⚠ quota() 调用失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 0, 0, False, len(getattr(va, "KEYS", []))


def pool_counts(con, inv=None):
    """和 verify_api.funnel_board 同口径的 5 个读数：(raw, verify_n, inv_t, inv_c, ca_term)。

    2026-12-25：inv_t / inv_c / ca_term 改由 daily_card.eligible_inventory 统一口径给出（只读）。
    inv 可传入已算好的 eligible_inventory，避免 main 重复全量扫描。
    """
    import daily_card as _dc
    raw = con.execute("""SELECT COUNT(*) FROM candidates
        WHERE COALESCE(f_what,'')='' AND status NOT IN ('rejected','parked_qdd')""").fetchone()[0]
    rows3 = con.execute("""SELECT bucket, location FROM candidates
        WHERE COALESCE(emails,'')<>'' AND COALESCE(f_what,'')<>''
          AND COALESCE(verified_on,'')=''
          AND COALESCE(bucket,'') IN ('terminal','channel_parked')
          AND TRIM(COALESCE(location,''))<>''
          AND status NOT IN ('rejected','parked_qdd')""").fetchall()
    try:
        from verify_api import is_banned_location
    except ImportError:
        is_banned_location = None
    if is_banned_location is not None:
        rows3 = [r for r in rows3 if not is_banned_location(r[1])]
    t3 = sum(1 for r in rows3 if r[0] == "terminal")
    h3 = sum(1 for r in rows3 if r[0] == "channel_parked")
    if inv is None:
        inv = _dc.eligible_inventory(con, min_score=0)
    return raw, t3 + h3, inv["terminal_regular_total"], inv["channel_regular"], inv["terminal_catch_all"]


def inventory_pools(con):
    """公开给 main / 回归测试：当前实际可出卡库存（与 daily_card --dry 同口径）。"""
    import daily_card as _dc
    return _dc.eligible_inventory(con, min_score=0)


def delivery_forecast(con, mode_cfg=None, max_batches=5, min_score=0, card_date=None,
                      pools=None):
    """P1/C04：库存 + 汇总推演 + 真实选卡无写入连续取样对账（供总控/回归复用）。"""
    import daily_card as _dc
    if mode_cfg is None:
        _name, mode_cfg = load_mode()
    card_cfg = (mode_cfg or {}).get("card", {})
    return _dc.compare_delivery_simulation(
        con, card_cfg, max_batches=max_batches, card_date=card_date, min_score=min_score,
        pools=pools)


def build_plan(mode_name, mode_cfg, raw, verify_n, inv_t, inv_c, ca_term,
               daily, instant, ok, key_count, pools=None, sim=None, inventory=None,
               gap_plan=None):
    """返回 6 行计划文本；纯函数，方便回归测试。pools 可由 daily_card.eligible_inventory 传入。"""
    card = mode_cfg.get("card", {})
    harvest = mode_cfg.get("harvest", {})
    wm = mode_cfg.get("watermarks", {})
    vf = mode_cfg.get("verify", {})
    theoretical = max(0, int(key_count)) * DAILY_PER_KEY
    low = math.ceil(theoretical * float(wm.get("verify_low_mult", 0.7)))
    high = int(round(theoretical * float(wm.get("verify_high_mult", 1.0))))
    raw_low, raw_high = int(wm.get("raw_low", 80)), int(wm.get("raw_high", 140))

    if raw < raw_low:
        harvest_act = f"⚠ 需补采 harvest_tavily --term {int(harvest.get('term', 10))} --chan {int(harvest.get('chan', 2))}"
    elif raw > raw_high:
        harvest_act = "≥ 上限，停采"
    else:
        harvest_act = "正常，不开采"

    need = max(0, low - verify_n)
    pool_act = f"⚠ 需补筛 {need} 家" if need else ("达标" if verify_n <= high else "≥ 上限，可转深背调")
    target_rem = int(vf.get("target_remaining", 5))
    min_loop = int(vf.get("min_loop_trigger", 10))
    if not ok:
        verify_act = "余额查询失败/未刷新 → 不追验，按理论目标备货"
    elif daily >= min_loop:
        verify_act = f"daily_left={daily} ≥ {min_loop} → 继续补筛/捞邮/再验，直到剩余 ≤{target_rem}"
    else:
        verify_act = f"daily_left={daily} < {min_loop} → 不追验（目标剩余 ≤{target_rem}）"

    if pools is None:
        # 旧调用口只给 total，无法拆分特效/非特效；保留 terminal_regular_total 并沿用
        # 既有兼容口径（全部计入非特效），新调用请传 eligible_inventory。
        pools = inventory or {
            "terminal_regular_total": max(0, int(inv_t)),
            "terminal_non_anim": max(0, int(inv_t)),
            "terminal_anim": 0,
            "terminal_catch_all": max(0, int(ca_term)),
            "channel_regular": max(0, int(inv_c)),
            "channel_catch_all": 0,
        }
    if sim is None:
        import daily_card as _dc
        sim = _dc.simulate_delivery_days(pools, card, 5)
    _nn = int(pools.get("terminal_non_anim", 0) or 0)
    _na = int(pools.get("terminal_anim", 0) or 0)
    _cr = int(pools.get("channel_regular", 0) or 0)
    _ca = int(pools.get("terminal_catch_all", 0) or 0) + int(pools.get("channel_catch_all", 0) or 0)

    _est = ""
    if sim.get("is_estimate"):
        _est = "（估算：与真实选卡差异 %s 项，未一致前不用于自动阻止补货）" % int(sim.get("diffs", 0) or 0)
    _gh = ""
    if gap_plan:
        try:
            import verify_api as _va_g
            _gh = "｜" + _va_g.format_gap_hint(gap_plan)
        except Exception as e:
            print(f"  ⚠ 缺口建议格式化失败：{type(e).__name__}: {e}", file=sys.stderr)
            _gh = ""
    return [
        f"模式={mode_name}｜理论日容={key_count}×{DAILY_PER_KEY}={theoretical}",
        f"① 毛坯池 {raw} 家（目标 {raw_low}–{raw_high}）→ {harvest_act}",
        f"② 待验池 {verify_n} 家（目标 {low}–{high}，按理论日容×系数）→ {pool_act}",
        f"③ 实际可出卡常规池：非特效终端 {_nn} / 特效终端 {_na} / 渠道 {_cr}｜通配候补 {_ca}"
        f"｜按当前配额满额可出 {int(sim.get('full_days', 0))} 天"
        f"（连出 5 批缺非特效终端 {int(sim.get('non_anim_gap_5d', 0))} 家）{_est}",
        f"④ Reoon 实时：daily={daily} instant={instant} ok={ok}｜{verify_act}{_gh}",
        f"⑤ 出卡：终端 {int(card.get('terminal', 6))} / 渠道≤{int(card.get('channel_cap', 4))} "
        f"/ 封顶 {int(card.get('cap', 10))} / catch_all≤{int(card.get('catch_all_cap', 1))}",
    ]


def main():
    ap = argparse.ArgumentParser(description="当日行动计划（mode.json + 水位 + Reoon 实时余额）")
    ap.add_argument("--active-mode", default=None, help="临时覆盖 mode.json 的 active_mode（不写文件）")
    a = ap.parse_args()
    name, cfg = load_mode(active=a.active_mode)
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        inv = inventory_pools(con)
        raw, verify_n, inv_t, inv_c, ca_term = pool_counts(con, inv=inv)
        fc = delivery_forecast(con, mode_cfg=cfg, pools=inv)
    finally:
        con.close()
    daily, instant, ok, key_count = get_quota()
    gap_plan = None
    try:
        import verify_api as _va
        con_g = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        try:
            gap_plan = _va.gap_verify_plan(
                con_g, mode_name=name, mode_cfg=cfg, inventory=inv,
                sim=fc.get("simulated"), daily=daily, instant=instant, ok=ok)
        finally:
            con_g.close()
    except Exception as e:
        print(f"  ⚠ 缺口建议计算失败：{type(e).__name__}: {e}", file=sys.stderr)
        gap_plan = None
    sim_out = dict(fc.get("simulated") or {})
    sim_out["is_estimate"] = fc.get("is_estimate")
    sim_out["diffs"] = len(fc.get("diffs") or [])
    for line in build_plan(name, cfg, raw, verify_n, inv_t, inv_c, ca_term,
                           daily, instant, ok, key_count, pools=inv,
                           sim=sim_out, gap_plan=gap_plan):
        print(line)


if __name__ == "__main__":
    main()
