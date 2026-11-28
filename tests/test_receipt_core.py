"""回执口径纯函数测试：有效份额窗口、缺号区间合并、回执文本解析。"""
from app.core import (
    format_intervals,
    missing_intervals,
    parse_receipts_text,
    receipt_window_start,
)


def test_receipt_window_nth_valid_from_cutoff():
    # cutoff=12, N=5，有效序号 7,8,9,10,12 -> 倒数第 5 份是 7。
    assert receipt_window_start(12, 5, [7, 8, 9, 10, 12]) == 7
    # 乱序传入同样成立。
    assert receipt_window_start(12, 5, [12, 7, 10, 9, 8]) == 7


def test_receipt_window_floors_to_one_when_fewer_than_n_valid():
    assert receipt_window_start(12, 5, [8, 9, 10, 12]) == 1
    assert receipt_window_start(3, 10, [1, 2, 3]) == 1


def test_receipt_window_ignores_seqs_beyond_cutoff():
    # 截止号之外的有效回执不参与倒数。
    assert receipt_window_start(10, 3, [8, 9, 10, 11, 12]) == 8
    assert receipt_window_start(10, 5, [11, 12]) == 1


def test_receipt_window_invalid_args():
    assert receipt_window_start(None, 5, [1, 2]) is None
    assert receipt_window_start(10, 0, [1, 2]) is None
    assert receipt_window_start(0, 5, [1]) is None


def test_missing_intervals_merges_contiguous_ranges():
    assert missing_intervals([1, 2, 5, 8], 1, 10) == [(3, 4), (6, 7), (9, 10)]
    assert missing_intervals([], 1, 5) == [(1, 5)]
    assert missing_intervals([2, 3, 4], 1, 4) == [(1, 1)]
    # 完全齐备 -> 无缺口。
    assert missing_intervals([1, 2, 3], 1, 3) == []


def test_missing_intervals_handles_billion_scale_without_scanning():
    # 十亿尺度：只排序 6 个已到号，不能物化整个区间（耗时/内存由测试时钟间接保证）。
    gaps = missing_intervals(
        [999999995, 999999996, 999999997, 999999998, 999999999, 1_000_000_000],
        1, 1_000_000_000,
    )
    assert gaps == [(1, 999999994)]
    assert format_intervals(gaps) == "1-999999994"
    assert format_intervals([(3, 4), (7, 7), (9, 10)]) == "3-4、7、9-10"


def test_missing_intervals_void_counts_as_present():
    # 作废号算已有回执：把作废序号一并放进 present 集合即可，不产生缺号。
    present = [1, 2, 3, 4]  # 其中 2 号作废
    assert missing_intervals(present, 1, 4) == []


def test_parse_receipts_accepts_separators_and_verdict_tokens():
    text = """
    # 注释行
    12, 1, 有效
    11 4 作废
    10;3;valid
    9\t2\tvoid
    8|1|ok
    7,2,1
    6,3,0
    """
    parsed, errors = parse_receipts_text(text)
    assert errors == []
    assert [(p.seq, p.miner_no, p.verdict) for p in parsed] == [
        (12, 1, "valid"), (11, 4, "void"), (10, 3, "valid"),
        (9, 2, "void"), (8, 1, "valid"), (7, 2, "valid"), (6, 3, "void"),
    ]


def test_parse_receipts_collects_bad_lines():
    parsed, errors = parse_receipts_text("1,1,有效\n坏行\n2,x,有效\n3,1,未知\n0,1,有效\n")
    assert len(parsed) == 1 and parsed[0].seq == 1
    assert len(errors) == 4
    assert "3 列" in errors[0].reason
    assert errors[1].line_no == 3 and "矿工编号" in errors[1].reason
    assert errors[2].line_no == 4 and "校验结果" in errors[2].reason
    assert errors[3].line_no == 5 and "≥1" in errors[3].reason


def test_parse_receipts_empty_text():
    parsed, errors = parse_receipts_text("")
    assert parsed == [] and errors == []
    parsed, errors = parse_receipts_text("# 只有注释\n\n   \n")
    assert parsed == [] and errors == []
