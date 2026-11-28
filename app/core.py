"""纯领域逻辑：份额窗口、最大余数法分账、主链/确认数计算。

本模块不依赖 Flask / SQLite，便于单元测试。所有金额均为整数聪。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence


def window_sequences(cutoff: Optional[int], n: int) -> List[int]:
    """返回参与分账的份额序号：从截止号起倒数 N 份（含截止号本身）。

    例：cutoff=10, n=4 -> [7, 8, 9, 10]
    cutoff=3,  n=10 -> [1, 2, 3]（不足 N 份全取，下限为 1）
    """
    if cutoff is None or cutoff <= 0 or n is None or n <= 0:
        return []
    start = max(1, cutoff - int(n) + 1)
    return list(range(start, int(cutoff) + 1))


@dataclass
class AllocationRow:
    miner_id: int
    miner_no: int
    count: int                 # 窗口内该矿工的份额数
    numerator: int             # reward * count
    floor_amount: int          # 向下取整所得
    remainder: int             # (reward * count) mod total_weight
    extra: int                 # 余数补齐得到的 0/1 聪
    amount: int                # 最终分得（整数聪）


@dataclass
class Allocation:
    reward_sats: int
    total_weight: int          # 窗口内实际份额总数 W
    leftover: int              # 待按余数补齐的聪数
    rows: List[AllocationRow]

    def amount_for(self, miner_id: int) -> int:
        for r in self.rows:
            if r.miner_id == miner_id:
                return r.amount
        raise KeyError(miner_id)

    def as_dict(self) -> Dict[int, int]:
        return {r.miner_id: r.amount for r in self.rows}


def largest_remainder_allocation(
    reward_sats: int,
    counts: Sequence[tuple],
) -> Allocation:
    """按份额占比分配整数聪奖励。

    counts: [(miner_id, miner_no, share_count), ...]，顺序不影响结果。
    步骤：
      1. total_weight = Σ count（窗口内份额总数 W）
      2. 每人先分 floor(reward * count / W)
      3. leftover = reward - Σ floor，按余数 (reward*count) mod W 从大到小，
         同余数按矿工编号 miner_no 升序，每人补 1 聪直到补完。
    """
    if reward_sats < 0:
        raise ValueError("reward_sats 不能为负")
    items = [(mid, no, max(0, int(c))) for mid, no, c in counts]
    total_weight = sum(c for _, _, c in items)

    rows: List[AllocationRow] = []
    if total_weight <= 0:
        # 没有任何可用份额：无人可分（样例数据不会出现，保留防御分支）。
        for mid, no, c in items:
            rows.append(AllocationRow(mid, no, c, 0, 0, 0, 0, 0))
        return Allocation(int(reward_sats), 0, int(reward_sats), rows)

    leftover = int(reward_sats)
    for mid, no, c in items:
        numerator = int(reward_sats) * c
        floor_amt = numerator // total_weight
        remainder = numerator - floor_amt * total_weight  # = numerator mod W
        leftover -= floor_amt
        rows.append(AllocationRow(mid, no, c, numerator, floor_amt, remainder, 0, floor_amt))

    # 余数降序、矿工编号升序。
    order = sorted(range(len(rows)), key=lambda i: (-rows[i].remainder, rows[i].miner_no))
    for i in order[:leftover]:
        rows[i].extra += 1
        rows[i].amount += 1

    total_assigned = sum(r.amount for r in rows)
    if total_weight > 0 and total_assigned != int(reward_sats):
        # 理论上不会发生；显式断言防止静默错账。
        raise AssertionError(
            f"分配总额 {total_assigned} != 奖励 {reward_sats}（leftover={leftover}）"
        )
    return Allocation(int(reward_sats), total_weight, leftover, rows)


def canonical_chain(block_map: Dict[int, dict], tip_id: int):
    """从链尖沿 parent 回溯，返回 (chain_ids[set], ordered[list 尖->根], tip_height)。

    block_map: id -> {"id","parent_id","height",...}
    包含环检测，避免坏数据导致死循环。
    """
    if tip_id not in block_map:
        raise KeyError(f"链尖 block_id={tip_id} 不存在")
    ordered: List[dict] = []
    ids = set()
    cur = block_map[tip_id]
    seen = set()
    while cur is not None:
        bid = cur["id"]
        if bid in seen:
            raise ValueError("区块父链出现环")
        seen.add(bid)
        ordered.append(cur)
        ids.add(bid)
        pid = cur.get("parent_id")
        if pid is None:
            break
        cur = block_map.get(pid)
        if cur is None:
            raise ValueError(f"区块 {bid} 的父块 {pid} 缺失")
    return ids, ordered, int(block_map[tip_id]["height"])


def confirmations(tip_height: int, block_height: int) -> int:
    """确认数，含本块：tip_h - block_h + 1。"""
    return int(tip_height) - int(block_height) + 1


def is_mature(tip_height: int, block_height: int, k: int) -> bool:
    return confirmations(tip_height, block_height) >= int(k)
