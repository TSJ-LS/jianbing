"""初始化 query_queue：60 条不重样查询（终端 30 / 渠道 30）

⚠️ 默认只补种子（INSERT OR IGNORE），**不会清空现有队列**；只有显式传 --reset 才重置。
"""
import argparse
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "02-线索" / "leads.db"

DDL = """
CREATE TABLE IF NOT EXISTS query_queue (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tree_node_id TEXT NOT NULL,
    bucket_hint  TEXT NOT NULL,          -- terminal / channel
    query        TEXT NOT NULL UNIQUE,
    status       TEXT DEFAULT 'pending', -- pending / done
    used_on      TEXT,
    found_cnt    INTEGER DEFAULT 0,
    created_on   TEXT DEFAULT (date('now'))
)"""

# ── 终端 30 条：高毛利垂类，每条独立打标 ──────────────────────────
TERMINAL = [
 # 仿生装置 / 鬼屋 / 主题公园（已验证吃大单：CineMagic、Scarefactory）
 ("industry/animatronics", 'animatronic figure manufacturer "custom" studio "our work" -site:aliexpress.com'),
 ("industry/animatronics", 'haunted attraction props supplier animatronic mechanism servo driven'),
 ("industry/animatronics", 'theme park animatronic studio company products contact'),
 ("industry/animatronics", '"show control" animatronic motion systems integrator manufacturer'),
 ("industry/animatronics", 'museum animatronic dinosaur maker company product line'),
 ("industry/animatronics", 'escape room prop mechanism maker servo actuator products shop'),

 # 工业 PTZ / 安防 / 航拍云台（已验证：J-Systems、MRMC 系）
 ("industry/ptz", 'pan tilt positioner manufacturer RS485 heavy duty products'),
 ("industry/ptz", 'PTZ gimbal system integrator "custom" rugged enclosure servo'),
 ("industry/ptz", 'aerial camera gimbal manufacturer cinema drone payload servo stabilized'),
 ("industry/ptz", 'surveillance pan tilt unit maker ONVIF product catalog'),
 ("industry/ptz", 'camera crane OR jib motion head manufacturer servo driven'),
 ("industry/ptz", 'remote weapon station OR sensor turret pan tilt maker products'),

 # 仿生手 / 肌电假肢 / 外骨骼（已验证：Aether Biomedical、Covvi、Esperbionics）
 ("industry/bionics", 'multi-articulating bionic hand manufacturer myoelectric products'),
 ("industry/bionics", 'myoelectric prosthetic arm maker company product specifications'),
 ("industry/bionics", 'powered exoskeleton manufacturer actuation products company'),
 ("industry/bionics", 'upper limb orthosis powered actuator maker products'),
 ("industry/bionics", 'prosthetic hand research spin-off company commercialization shop'),
 ("industry/bionics", 'dexterous robotic hand research company products buy'),

 # 开源机械臂 / 足式套件站（带交易词，源 1 已验证：Petoi、ArmDojo、robokits）
 ("ecosystem/kit-shop", '"robot arm kit" ("add to cart" OR "buy now") -site:amazon.com -site:aliexpress.com'),
 ("ecosystem/kit-shop", '"quadruped robot" OR "hexapod robot" kit shop "USD" OR "EUR"'),
 ("ecosystem/kit-shop", '"SO-ARM101" OR "SO-ARM100" OR "LeRobot" kit reseller shop stock'),
 ("ecosystem/kit-shop", '"robot gripper" kit shop "add to cart" servo driven'),
 ("ecosystem/kit-shop", 'STEM robotics arm kit manufacturer classroom "buy" -site:amazon.com'),
 ("ecosystem/kit-shop", 'open source robot arm kit maker "shipping" "USD" servo'),

 # 农业无人机挂载 / 投放机构 / 测试夹具
 ("industry/agri-drone", 'agricultural drone payload mechanism manufacturer release system servo'),
 ("industry/agri-drone", 'drone gimbal OR sprayer mount maker products company servo actuator'),
 ("industry/fixture", 'automated test fixture manufacturer servo positioning products'),
 ("industry/fixture", 'inspection jig OR rotary indexer maker servo driven products'),
 ("industry/fixture", 'laboratory automation motion stage manufacturer products servo'),
 ("industry/fixture", 'packaging machine OEM servo mechanism "custom" manufacturer'),
]

# ── 渠道 30 条：11 国节点 × 真分销/本地店，严禁飞特 ──────────────────
CHANNEL = [
 ("geo/us", 'Dynamixel OR ROBOTIS distributor United States robotics shop'),
 ("geo/us", 'robot kit servo retailer USA shop "add to cart"'),
 ("geo/us", 'RC hobby shop robotics servo dealer United States'),
 ("geo/de", 'Dynamixel OR Hiwonder Distributor Deutschland Roboter Shop'),
 ("geo/de", 'RC Modellbau Roboter Bausatz Servo Händler Deutschland'),
 ("geo/de", 'Servo Händler Robotertechnik Deutschland Modellbau Shop'),
 ("geo/fr", 'Dynamixel OR KST distributeur France robotique boutique'),
 ("geo/fr", 'modélisme RC servomoteur robotique boutique France'),
 ("geo/fr", 'revendeur robotique éducative servo France shop'),
 ("geo/it", 'Dynamixel OR Savox distributore Italia robotica modellismo'),
 ("geo/it", 'modellismo dinamico servo robotica negozio Italia'),
 ("geo/it", 'rivenditore robotica educativa servo Italia shop'),
 ("geo/uk", 'Dynamixel OR Hiwonder distributor UK robotics servo shop'),
 ("geo/uk", 'robot kit servo supplier UK shop buy'),
 ("geo/uk", 'RC model shop servo robotics UK "add to cart"'),
 ("geo/pl", 'Dynamixel OR Hiwonder dystrybutor Polska serwa robotyka sklep'),
 ("geo/pl", 'serwa modelarskie robotyka sklep Polska'),
 ("geo/pl", 'robot edukacyjny serwo sklep Polska dystrybutor'),
 ("geo/nl", 'Dynamixel OR Hiwonder distributeur Nederland robotica winkel'),
 ("geo/nl", 'servo modelbouw robotica winkel Nederland'),
 ("geo/nl", 'robotica educatie servo leverancier Nederland'),
 ("geo/cz", 'Dynamixel OR Hiwonder distributor Česko servo robotika obchod'),
 ("geo/cz", 'serva modelářství robotika obchod Česko'),
 ("geo/cz", 'vzdělávací robot servo prodejce Česko'),
 ("geo/jp", 'Dynamixel OR KST 販売店 日本 サーボ ロボット'),
 ("geo/jp", 'ロボット キット サーボ 販売 日本 通販'),
 ("geo/jp", 'サーボモーター 代理店 日本 ロボット 教育'),
 ("geo/au", 'Dynamixel OR Hiwonder distributor Australia robotics servo shop'),
 ("geo/au", 'robot kit servo supplier Australia shop "add to cart"'),
 ("geo/ca", 'Dynamixel OR Hiwonder distributor Canada robotics servo shop'),
]


def main():
    ap = argparse.ArgumentParser(description="初始化 query_queue（默认保留现值，仅补齐种子词）")
    ap.add_argument("--reset", action="store_true",
                    help="危险：先 DELETE FROM query_queue 再灌回 60 条种子；仅人工确认时使用")
    a = ap.parse_args()
    con = sqlite3.connect(DB, timeout=30)
    con.execute(DDL)
    if a.reset:
        con.execute("DELETE FROM query_queue")
        print("⚠ --reset：已清空 query_queue，准备重灌种子词")
    else:
        print("ℹ 未传 --reset：保留现有 query_queue，仅 INSERT OR IGNORE 补齐种子词")
    rows = [(t, "terminal", q) for t, q in TERMINAL] + \
           [(t, "channel", q) for t, q in CHANNEL]
    before_total = con.execute("SELECT COUNT(*) FROM query_queue").fetchone()[0]
    con.executemany(
        "INSERT OR IGNORE INTO query_queue (tree_node_id,bucket_hint,query) VALUES (?,?,?)", rows)
    con.commit()

    total = con.execute("SELECT COUNT(*) FROM query_queue").fetchone()[0]
    print(f"✓ query_queue 现有 {total} 条（本次新增 {total - before_total} 条）")
    print("\n按 bucket_hint：")
    for r in con.execute("SELECT bucket_hint,COUNT(*) FROM query_queue GROUP BY bucket_hint"):
        print(f"  {r[0]:<12}{r[1]}")
    print("\n按 tree_node_id：")
    for r in con.execute("SELECT tree_node_id,COUNT(*) FROM query_queue "
                         "GROUP BY tree_node_id ORDER BY 1"):
        print(f"  {r[0]:<26}{r[1]}")
    n_c = con.execute("SELECT COUNT(DISTINCT tree_node_id) FROM query_queue "
                      "WHERE bucket_hint='channel'").fetchone()[0]
    print(f"\n渠道覆盖国家节点：{n_c} 个")
    con.close()


if __name__ == "__main__":
    main()
