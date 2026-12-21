"""
上线前体检：0x08 退格符 + 语法编译 + 正则能否真命中。

为什么需要它：`\\b` 在 JSON 里是合法转义，经过工具链写文件会变成 0x08 退格符。
正则照样编译通过、脚本照样跑，但**永远匹配不到**。本项目已踩三次（classify 17 处、
classify 的 expo、ownership_check 的 5 处），每次都是"看起来正常、结果全空"。

用法：
    python tools/health_check.py            # 体检 tools/ 下所有 py
    python tools/health_check.py --fix      # 顺手把 0x08 清掉（清完要自己补语义）
"""
import argparse
import py_compile
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
BS = bytes([8])          # 0x08，用码点构造，避免源码里写转义


def scan(files, fix=False):
    bad08, badcompile = [], []
    for f in files:
        raw = f.read_bytes()
        n = raw.count(BS)
        if n:
            bad08.append((f.name, n))
            if fix:
                f.write_bytes(raw.replace(BS, b""))
        try:
            py_compile.compile(str(f), doraise=True)
        except Exception as e:
            badcompile.append((f.name, str(e).splitlines()[0][:90]))
    return bad08, badcompile


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fix", action="store_true")
    a = ap.parse_args()

    files = sorted(TOOLS.glob("*.py"))
    bad08, badcompile = scan(files, fix=a.fix)

    print(f"体检 {len(files)} 个脚本")
    if bad08:
        print(f"  ❌ 0x08 退格符 {len(bad08)} 个文件" + ("（已清除）" if a.fix else ""))
        for n, c in bad08:
            print(f"     {n} × {c}")
        if not a.fix:
            print("     → 这些文件里的正则大概率永不命中，先看是哪条规则，再 --fix 后补语义")
    else:
        print("  ✅ 无 0x08 退格符")

    if badcompile:
        print(f"  ❌ 编译失败 {len(badcompile)} 个")
        for n, e in badcompile:
            print(f"     {n}: {e}")
    else:
        print("  ✅ 全部编译通过")

    # 关键正则自检：改了规则必须能命中反例
    checks = []
    try:
        sys.path.insert(0, str(TOOLS))
        import classify
        cases = [
            ("kstservo-maker.com", "KST servo manufacturer", "hard_reject"),
            ("gotronic.fr", "Roboter Bausatz Shop Servo Händler", "channel_parked"),
            ("petoi.com", "Bionic robot kit for education, robot arm", "terminal"),
            ("gs.com", "ITAR-free gyro-stabilized gimbals for law enforcement", "hard_reject"),
            ("edu.example", "法国教育机器人分销商，面向学校", "channel_parked"),
            ("bio.example", "自研仿生手，套件商", "terminal"),
        ]
        for dom, txt, exp in cases:
            got = classify.classify({"domain": dom, "name": dom, "summary": txt, "emails": ""})[0]
            checks.append((f"classify {dom}", got == exp, f"{got} (期望 {exp})"))
    except Exception as e:
        checks.append(("classify 自检", False, f"{type(e).__name__}: {e}"))

    try:
        import ownership_check as oc
        ok = oc.parse_parent("Inertial Labs was acquired by VIAVI Solutions.", "Inertial Labs")
        checks.append(("ownership 正例", bool(ok), str(ok)))
        neg = oc.parse_parent("In 1989, it was renamed and settled in Naples.", "Everaxis")
        checks.append(("ownership 反例", not neg, str(neg)))
    except Exception as e:
        checks.append(("ownership 自检", False, f"{type(e).__name__}: {e}"))

    print("\n关键规则自检：")
    for name, ok, detail in checks:
        print(f"  {'✅' if ok else '❌'} {name:<22}{detail}")

    failed = bool(bad08 and not a.fix) or bool(badcompile) or any(not c[1] for c in checks)
    print("\n" + ("❌ 体检未通过" if failed else "✅ 体检通过"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
