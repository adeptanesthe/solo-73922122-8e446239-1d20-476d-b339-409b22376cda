"""领域纯函数测试：份额窗口 + 最大余数法。"""
from app.core import (
    canonical_chain, confirmations, largest_remainder_allocation, window_sequences,
)


def test_window_counts_backwards_n_including_cutoff():
    assert window_sequences(10, 4) == [7, 8, 9, 10]
    assert window_sequences(10, 10) == list(range(1, 11))


def test_window_short_takes_all():
    # cutoff=3 < N=10：不足 N 份全取，下限为 1。
    assert window_sequences(3, 10) == [1, 2, 3]
    assert window_sequences(0, 10) == []
    assert window_sequences(None, 10) == []


def test_equal_split_no_remainder():
    alloc = largest_remainder_allocation(1000, [(1, 1, 4), (2, 2, 3), (3, 3, 3)])
    assert alloc.total_weight == 10
    assert alloc.leftover == 0
    assert alloc.as_dict() == {1: 400, 2: 300, 3: 300}
    assert sum(alloc.as_dict().values()) == 1000


def test_reorg_c2_vector():
    # R=333, counts 4/3/3, W=10 -> floors 133/99/99, leftover 2
    # remainders 2 / 9 / 9；两个余数 9（编号 2、3）补齐。
    alloc = largest_remainder_allocation(333, [(1, 1, 4), (2, 2, 3), (3, 3, 3)])
    by_no = {r.miner_no: r for r in alloc.rows}
    assert alloc.leftover == 2
    assert [by_no[i].amount for i in (1, 2, 3)] == [133, 100, 100]


def test_tie_break_by_miner_number_decides_single_seat():
    # 三人等权 W=3，R=10：floor 各 3，leftover=1，余数全为 1，编号 1 补得。
    alloc = largest_remainder_allocation(10, [(10, 1, 1), (20, 2, 1), (30, 3, 1)])
    assert alloc.leftover == 1
    assert alloc.as_dict() == {10: 4, 20: 3, 30: 3}


def test_m2_window_vector():
    # seq3..6 计数 1/1/2, W=4, R=14 -> 4/3/7，编号 1 赢得并列余数席位。
    alloc = largest_remainder_allocation(14, [(1, 1, 1), (2, 2, 1), (3, 3, 2)])
    assert [alloc.amount_for(1), alloc.amount_for(2), alloc.amount_for(3)] == [4, 3, 7]


def test_triple_r2_vector():
    # W=6 counts 2/2/1/1, R=77 -> 26/25/13/13
    alloc = largest_remainder_allocation(
        77, [(1, 1, 2), (2, 2, 2), (3, 3, 1), (4, 4, 1)]
    )
    assert [alloc.amount_for(i) for i in (1, 2, 3, 4)] == [26, 25, 13, 13]


def test_confirmation_includes_self():
    assert confirmations(3, 3) == 1
    assert confirmations(3, 2) == 2
    assert confirmations(5, 2) == 4


def test_canonical_chain_walk():
    blocks = {
        1: {"id": 1, "parent_id": None, "height": 0},
        2: {"id": 2, "parent_id": 1, "height": 1},
        3: {"id": 3, "parent_id": 2, "height": 2},
        4: {"id": 4, "parent_id": 2, "height": 2},
    }
    ids, ordered, h = canonical_chain(blocks, 4)
    assert ids == {1, 2, 4}
    assert [b["id"] for b in ordered] == [4, 2, 1]
    assert h == 2
