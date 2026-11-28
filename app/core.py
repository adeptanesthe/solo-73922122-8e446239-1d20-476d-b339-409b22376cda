"""纯领域逻辑：份额窗口、回执校验窗口、缺号区间、最大余数法分账、主链/确认数。

本模块不依赖 Flask / SQLite，便于单元测试。所有金额均为整数聪。

两种窗口口径：

- ``window_sequences``：旧口径（无回执场景的试算），从截止号倒数 N 个序号，
  下限为 1，不区分份额是否存在/是否作废。
- ``receipt_window_start``：回执口径（矿池断线后只按校验回执分账），
  从截止号（含）往前找第 N 份**有效**回执的序号；有效回执不足 N 份时查到 1。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple


def window_sequences(cutoff: Optional[int], n: int) -> List[int]:
    """返回参与分账的份额序号：从截止号起倒数 N 份（含截止号本身）。

    例：cutoff=10, n=4 -> [7, 8, 9, 10]
    cutoff=3,  n=10 -> [1, 2, 3]（不足 N 份全取，下限为 1）
    """
    if cutoff is None or cutoff <= 0 or n is None or n <= 0:
        return []
    start = max(1, int(cutoff) - int(n) + 1)
    return list(range(start, int(cutoff) + 1))


def receipt_window_start(cutoff: Optional[int], n: int,
                         valid_seqs: Sequence[int]) -> Optional[int]:
    """回执口径的窗口起点（含）。

    从截止号（含）往前找第 N 份**有效**份额（有效回执所在序号），
    返回第 N 份的序号；有效份额不足 N 份时返回 1。
    cutoff 缺失/非正或 N 非正时返回 None（无窗口）。

    只对传入的有效序号做排序，绝不逐号扫描，可安全用于 cutoff=10 亿。
    """
    if cutoff is None or int(cutoff) <= 0 or n is None or int(n) <= 0:
        return None
    eligible = sorted(int(s) for s in valid_seqs if 1 <= int(s) <= int(cutoff))
    if len(eligible) < int(n):
        return 1
    return eligible[-int(n)]


def missing_intervals(present_seqs: Sequence[int], lo: int, hi: int) -> List[Tuple[int, int]]:
    """闭区间 [lo, hi] 内、不在 present_seqs 中的序号，按连续区间合并返回。

    返回 [(start, end), ...]，start<=end，按 start 升序。
    基于已登记序号排序后求相邻缺口，O(R log R)，不逐号扫描，
    因此 hi 到 10 亿也不会慢。
    """
    if lo is None or hi is None or lo > hi:
        return []
    present = sorted({int(s) for s in present_seqs if lo <= int(s) <= hi})
    gaps: List[Tuple[int, int]] = []
    cursor = int(lo)
    for s in present:
        if s > cursor:
            gaps.append((cursor, s - 1))
        cursor = s + 1
    if cursor <= hi:
        gaps.append((cursor, int(hi)))
    return gaps


def format_intervals(intervals: Sequence[Tuple[int, int]]) -> str:
    """把 [(2,4),(7,7)] 渲染成 '2-4、7'。"""
    parts = []
    for start, end in intervals:
        parts.append(str(start) if start == end else f"{start}-{end}")
    return "、".join(parts)


# 回执文本：每行三列——份额序号、矿工编号、校验结果，空白/逗号/制表符/竖线均可分隔。
_VALID_TOKENS = {"valid", "ok", "有效", "真", "1"}
_VOID_TOKENS = {"void", "invalid", "作废", "废", "0"}


@dataclass
class ParsedReceipt:
    line_no: int
    seq: int
    miner_no: int
    verdict: str          # 'valid' | 'void'


@dataclass
class ReceiptParseError:
    line_no: int
    raw: str
    reason: str


def parse_receipts_text(text: str) -> Tuple[List[ParsedReceipt], List[ReceiptParseError]]:
    """解析结算员粘贴的回执文本。

    每行一条：``份额序号 矿工编号 校验结果``，列间可用空白/逗号/分号/制表符/竖线分隔；
    空行与以 # 开头的注释行跳过。校验结果接受
    有效/valid/ok/真/1 与 作废/void/invalid/废/0（大小写不敏感）。
    解析失败的行原样收集到错误列表，由上层决定整批退回。
    """
    parsed: List[ParsedReceipt] = []
    errors: List[ReceiptParseError] = []
    if not text:
        return parsed, errors
    for idx, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        cols = [c for c in re.split(r"[\s,;，；|]+", line) if c != ""]
        if len(cols) != 3:
            errors.append(ReceiptParseError(idx, raw_line, f"应有 3 列（序号/矿工编号/校验结果），实际 {len(cols)} 列"))
            continue
        seq_s, miner_s, verdict_s = cols
        try:
            seq = int(seq_s)
        except ValueError:
            errors.append(ReceiptParseError(idx, raw_line, f"份额序号不是整数：{seq_s!r}"))
            continue
        try:
            miner_no = int(miner_s)
        except ValueError:
            errors.append(ReceiptParseError(idx, raw_line, f"矿工编号不是整数：{miner_s!r}"))
            continue
        if seq <= 0:
            errors.append(ReceiptParseError(idx, raw_line, f"份额序号必须 ≥1：{seq}"))
            continue
        if miner_no <= 0:
            errors.append(ReceiptParseError(idx, raw_line, f"矿工编号必须 ≥1：{miner_no}"))
            continue
        token = verdict_s.lower()
        if token in _VALID_TOKENS:
            verdict = "valid"
        elif token in _VOID_TOKENS:
            verdict = "void"
        else:
            errors.append(ReceiptParseError(idx, raw_line,
                                            f"校验结果无法识别：{verdict_s!r}（有效/valid 或 作废/void）"))
            continue
        parsed.append(ParsedReceipt(idx, seq, miner_no, verdict))
    return parsed, errors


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
        # 没有任何可用份额：无人可分（回执齐备但全部作废时走到这里）。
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
