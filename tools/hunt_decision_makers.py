"""对已有姓名的决策人，批量生成候选格式并 SMTP 验证"""
import sys, time, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from verify_email import verify_one, is_catch_all, mx_hosts

# 姓名来自官网团队页 / 领英搜索 / 登记文件，全部是已核实的人
TARGETS = [
    # 公司, 域名, [(姓名, 职位)]
    ("NEURA Robotics", "neura-robotics.com", [
        ("Jens Fabrowsky", "COO"),
        ("David Reger", "CEO"),
    ]),
    ("Humanoid", "thehumanoid.ai", [
        ("Kirk Rostron", "CBO"),
        ("Devin Billings", "工业 CRO"),
        ("Artem Sokolov", "CEO"),
    ]),
    ("Wandercraft", "wandercraft.health", [
        ("Erwan Jagueneau", "供应链 VP"),
        ("Audrey Baudet", "生产运营"),
        ("Fabien Expert", "机器人平台"),
        ("Nicolas Simon", "联合创始人"),
    ]),
    ("Feather Robotics", "feather.dev", [
        ("Hoa Mai", "CEO"),
        ("Parsa Bakhtiari", "CPO"),
    ]),
    ("Engineered Arts", "engineeredarts.co.uk", [
        ("Will Jackson", "CEO"),
        ("Morgan Roe", "COO"),
    ]),
    ("Perceptyne", "perceptyne.com", [
        ("Raviteja Chivukula", "CEO"),
        ("Jagga Raju", "COO"),
    ]),
    ("Generative Bionics", "gbionics.ai", [
        ("Alessio Del Bue", "首席 AI 官"),
    ]),
]

print("=" * 78)
print("对已有姓名的决策人做「格式生成 + SMTP 握手验证」")
print("=" * 78)

wild = {}
for co, dom, people in TARGETS:
    if dom not in wild:
        wild[dom] = is_catch_all(dom) if mx_hosts(dom) else "NO_MX"
    print(f"\n【{co}】{dom}  —  " +
          ("⚠️通配收信（任何地址都收，无法区分具体人）" if wild[dom] is True
           else "无 MX（收不了信）" if wild[dom] == "NO_MX" else "精确校验"))
    for name, title in people:
        if wild[dom] == "NO_MX":
            print(f"  {name:<22}{title:<12}NO_MX")
            continue
        if wild[dom] is True:
            # 通配域无法验证，只能给最可能的格式
            first, last = name.lower().split()[0], name.lower().split()[-1]
            print(f"  {name:<22}{title:<12}→ {first}.{last}@{dom}  （通配域，无法验证）")
            continue
        res = verify_one(name, dom, verbose=False)
        mark = "✓" if res["status"] == "VALID" else "✗"
        print(f"  {name:<22}{title:<12}{mark} {res['status']:<10}{res['email'] or '-'}")
        time.sleep(1)
