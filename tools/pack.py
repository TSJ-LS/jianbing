"""
安全打包：生成可外发的项目压缩包，自动排除密钥与数据库、缓存

用法：
    python tools/pack.py                  # 输出到桌面 外贸获客-YYYYMMDD.zip
    python tools/pack.py --out ./x.zip

排除清单（硬编码，不接受覆盖）：
    .env / .env.*        ← Reoon 等 API key
    *.db / *.db-wal     ← 客户数据与询价记录
    02-线索/*.xlsx      ← 已交付客户卡（含客户邮箱，不进外发包）
    __pycache__ / .venv / backups
"""
import argparse
import fnmatch
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

EXCLUDE_NAMES = {".env", ".env.local", ".env.production", "__pycache__", ".venv",
                 "venv", ".git", "backups", ".idea", ".vscode"}
EXCLUDE_PATTERNS = ["*.pyc", "*.db", "*.db-wal", "*.db-shm", "*.zip", "~$*",
                    "02-线索/客户卡-*.xlsx", "*.log"]


def skip(rel: str) -> bool:
    parts = rel.split("/")
    if any(p in EXCLUDE_NAMES for p in parts):
        return True
    if parts and parts[-1].startswith(".env"):
        return True
    return any(fnmatch.fnmatch(rel, p) for p in EXCLUDE_PATTERNS)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    out = Path(a.out) if a.out else (
        Path.home() / "Desktop" / f"外贸获客-{date.today():%Y%m%d}.zip")

    n = skipped = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(ROOT.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(ROOT).as_posix()
            if skip(rel):
                skipped += 1
                continue
            z.write(p, rel)
            n += 1

    size = out.stat().st_size / 1024 / 1024
    print(f"✓ {out}")
    print(f"  打包 {n} 个文件（跳过 {skipped} 个），{size:.2f} MB")

    # 交付前自检：包里绝不允许出现密钥文件
    with zipfile.ZipFile(out) as z:
        bad = [x for x in z.namelist() if x.split("/")[-1].startswith(".env")]
    print("  自检 .env：" + ("❌ 仍存在！" if bad else "✅ 无"))


if __name__ == "__main__":
    main()
