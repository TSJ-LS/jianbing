"""
日更骨架脚本（纯脚本层，不含 LLM 背调）

由 daily_leads.sh 调用的老入口，2026-12-11 同步到新全链路：
    harvest(GitHub) → harvest_tavily(套件源) → enrich → classify
    → deep_probe(L2) → email_hunt(L3) → verify_api

⚠️ 只做机械步骤。背调（f_what / 破冰句）必须由 agent 用浏览器读官网后写
   02-线索/_daily_fill.json，再 apply_daily_fill.py 合并。
⚠️ 出卡必须显式传 --commit，否则只出草稿不记账。
"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable


def run(desc, cmd, timeout=900):
    print(f"\n===== {desc} =====")
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True,
                           text=True, timeout=timeout, encoding="utf-8",
                           errors="ignore")
    except subprocess.TimeoutExpired:
        print(f"  ⏱ 超时（>{timeout}s），跳过")
        return False
    tail = (p.stdout or "")[-1200:]
    if tail.strip():
        print(tail)
    if p.returncode != 0:
        print(f"  ⚠ 退出码 {p.returncode}")
        if p.stderr:
            print("  " + (p.stderr or "")[-400:])
        return False
    print(f"  ✓ {time.time() - t0:.0f}s")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", type=int, default=10)
    ap.add_argument("--geo", default="geo_us",
                    help="geo_us / geo_de / geo_fr / geo_it / geo_uk")
    ap.add_argument("--skip-verify", action="store_true")
    a = ap.parse_args()

    run("① GitHub 生态源", [PY, "tools/harvest_daily.py"])
    run("② 商业套件源", [PY, "tools/harvest_tavily.py", "--source", "kit_shop"])
    run("③ 地理树", [PY, "tools/harvest_tavily.py", "--source", a.geo])
    run("④ 首页取证", [PY, "tools/enrich_candidates.py", "--limit", "45"])
    run("⑤ 三桶分流", [PY, "tools/classify.py", "--write"])
    run("⑥ 深度子页挖邮箱(L2)", [PY, "tools/deep_probe.py"], timeout=1200)
    run("⑦ 搜索旁证挖邮箱(L3)", [PY, "tools/email_hunt.py"], timeout=900)
    if not a.skip_verify:
        # 不传 --budget：脚本自动吃满所有 key 的当日免费额度
        run("⑧ 邮箱验证（双 key 轮换）", [PY, "tools/verify_api.py"], timeout=1500)

    print("\n===== 以下需 agent 完成 =====")
    print("  1) 对 bucket=terminal 且已验证的候选做真实背调")
    print("  2) 写 02-线索/_daily_fill.json → python tools/apply_daily_fill.py 02-线索/_daily_fill.json")
    print("  3) python tools/daily_card.py --commit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
