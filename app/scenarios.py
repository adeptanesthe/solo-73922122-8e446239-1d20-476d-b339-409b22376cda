"""合成样例：区块树（含分叉）、带序号等权份额、默认参数。

份额列表 shares 的第 i 项表示 seq=i 的份额属于哪位矿工（miner_no）。
所有金额单位均为整数聪。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Dict, List

# 每个场景的数字都在 tests/test_core.py 中做了手工期望值校验。
SCENARIOS: List[dict] = [
    {
        "code": "reorg",
        "name": "深度重组 · 多付与追回",
        "subtitle": "先成熟奖励并付清，再切到竞争链触发扣回与负余额",
        "description": (
            "A 链 tip=A3、K=2 时，奖励块 A2(1000 聪, 截止号10) 恰好成熟，"
            "分成 400/300/300。付清后切到 C3：A2 失效被扣回，C2(333) 成熟；"
            "再切 C5，C3(100)、C4(250) 陆续成熟并抵扣负余额；最后切回 A3，"
            "C 链分成全部扣回、A2 只重新入账一次，余额回到 0。"
        ),
        "default_k": 2,
        "default_n": 10,
        "default_tip_label": "A3",
        "miners": [(1, "矿工甲"), (2, "矿工乙"), (3, "矿工丙")],
        # seq 1..10：编号 1 持 4 份，2/3 各 3 份
        "shares": [1, 1, 1, 2, 2, 2, 3, 3, 3, 1],
        "blocks": [
            # label, parent, height, reward_sats, cutoff, note
            ("G",  None, 0, 0,    None, "创世块"),
            ("A1", "G",  1, 0,    None, ""),
            ("A2", "A1", 2, 1000, 10,   "A 链奖励块"),
            ("A3", "A2", 3, 0,    None, "A 链链尖"),
            ("C2", "A1", 2, 333,  10,   "竞争链奖励块：余数补齐"),
            ("C3", "C2", 3, 100,  5,    "截止号 5，窗口只有 5 份"),
            ("C4", "C3", 4, 250,  10,   ""),
            ("C5", "C4", 5, 0,    None, "竞争链长链尖"),
        ],
    },
    {
        "code": "math",
        "name": "余数补齐 · 窗口边界",
        "subtitle": "不足 N 份全取、同余数按矿工编号决胜",
        "description": (
            "3 名矿工各持 2 份（seq 1..6 为 1,2,3,1,2,3）。"
            "M1 奖励 10 聪、截止号 3：窗口只有 3 份且 N=4，不足 N 全取，"
            "三人精确占比相同，各 floor 3 聪后剩 1 聪，余数并列，编号 1 补得。"
            "M2 奖励 14 聪、截止号 6、N=4：窗口为 seq 3..6，"
            "计数 1/1/2，剩 1 聪在编号 1、2 间余数并列，编号 1 补得。"
        ),
        "default_k": 2,
        "default_n": 4,
        "default_tip_label": "M3",
        "miners": [(1, "矿工一"), (2, "矿工二"), (3, "矿工三")],
        "shares": [1, 2, 3, 1, 2, 3],
        "blocks": [
            ("G",  None, 0, 0,  None, ""),
            ("M1", "G",  1, 10,  3,    "不足 N 份 + 三人余数并列"),
            ("M2", "M1", 2, 14,  6,    "倒数 4 份窗口 seq3..6"),
            ("M3", "M2", 3, 0,   None, "链尖"),
        ],
    },
    {
        "code": "triple",
        "name": "三叉竞争 · 确认门槛",
        "subtitle": "三个链尖、不同高度，验证确认数含本块与复杂余数",
        "description": (
            "4 名矿工各 2 份（seq1..8 为 1,2,3,4 循环两遍）。同一棵树有 "
            "P4(h4)、Q3(h3)、R5(h5) 三个链尖。默认 Q3、K=2 时 Q2(81, cutoff4) "
            "恰好 2 确认成熟；换 P4 后 P2(80) 成熟；换 R5 后 R2(77, cutoff6) 与 "
            "R4(10, cutoff2) 成熟。调高 K 可观察临界未成熟。"
        ),
        "default_k": 2,
        "default_n": 8,
        "default_tip_label": "Q3",
        "miners": [(1, "矿工A"), (2, "矿工B"), (3, "矿工C"), (4, "矿工D")],
        "shares": [1, 2, 3, 4, 1, 2, 3, 4],
        "blocks": [
            ("G",  None, 0, 0,  None, ""),
            ("X1", "G",  1, 0,  None, "分叉点"),
            ("P2", "X1", 2, 80, 8,    "P 支"),
            ("P3", "P2", 3, 0,  None, ""),
            ("P4", "P3", 4, 0,  None, "P 链尖"),
            ("Q2", "X1", 2, 81, 4,    "Q 支：4 人均分余数"),
            ("Q3", "Q2", 3, 0,  None, "Q 链尖（默认）"),
            ("R2", "X1", 2, 77, 6,    "R 支：余数 5/5/4/4"),
            ("R3", "R2", 3, 0,  None, ""),
            ("R4", "R3", 4, 10, 2,    "窗口 seq1..2"),
            ("R5", "R4", 5, 0,  None, "R 链尖（最高）"),
        ],
    },
]

SCENARIO_BY_CODE: Dict[str, dict] = {s["code"]: s for s in SCENARIOS}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def upsert_scenario_defs(conn: sqlite3.Connection) -> None:
    for i, s in enumerate(SCENARIOS):
        conn.execute(
            """INSERT INTO scenarios(code, name, subtitle, description,
                                     default_k, default_n, default_tip_label, sort_order)
               VALUES(:code,:name,:subtitle,:description,:k,:n,:tip,:ord)
               ON CONFLICT(code) DO UPDATE SET
                 name=excluded.name, subtitle=excluded.subtitle,
                 description=excluded.description,
                 default_k=excluded.default_k, default_n=excluded.default_n,
                 default_tip_label=excluded.default_tip_label,
                 sort_order=excluded.sort_order""",
            {
                "code": s["code"], "name": s["name"], "subtitle": s["subtitle"],
                "description": s["description"], "k": s["default_k"],
                "n": s["default_n"], "tip": s["default_tip_label"], "ord": i,
            },
        )


def load_static_data(conn: sqlite3.Connection, spec: dict) -> None:
    """插入矿工、份额、区块和默认状态（调用方负责事务）。"""
    code = spec["code"]
    miner_id_by_no: Dict[int, int] = {}
    for no, name in spec["miners"]:
        cur = conn.execute(
            "INSERT INTO miners(scenario_code, miner_no, name) VALUES(?,?,?)",
            (code, no, name),
        )
        miner_id_by_no[no] = cur.lastrowid

    for seq, miner_no in enumerate(spec["shares"], start=1):
        conn.execute(
            "INSERT INTO shares(scenario_code, seq, miner_id) VALUES(?,?,?)",
            (code, seq, miner_id_by_no[miner_no]),
        )

    block_id_by_label: Dict[str, int] = {}
    for label, parent, height, reward, cutoff, note in spec["blocks"]:
        parent_id = block_id_by_label.get(parent) if parent else None
        cur = conn.execute(
            """INSERT INTO blocks(scenario_code, label, parent_id, height,
                                  reward_sats, cutoff, note)
               VALUES(?,?,?,?,?,?,?)""",
            (code, label, parent_id, height, int(reward), cutoff, note),
        )
        block_id_by_label[label] = cur.lastrowid

    tip_id = block_id_by_label[spec["default_tip_label"]]
    conn.execute(
        """INSERT INTO state(scenario_code, tip_block_id, conf_k, window_n, updated_at)
           VALUES(?,?,?,?,?)""",
        (code, tip_id, spec["default_k"], spec["default_n"], now_iso()),
    )


def delete_dynamic_data(conn: sqlite3.Connection, code: str) -> None:
    """清空某场景的演练数据（保留 scenarios 定义），用于重置。"""
    for table in (
        "payments", "journal", "block_settlements", "ops",
        "state", "shares", "blocks", "miners",
    ):
        conn.execute(f"DELETE FROM {table} WHERE scenario_code = ?", (code,))
