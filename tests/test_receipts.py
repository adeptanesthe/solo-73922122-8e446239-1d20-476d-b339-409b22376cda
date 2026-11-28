"""回执补录端到端：幂等/冲突/缺号拦账/作废/十亿截止号/换链/无份额可分。"""
import pytest

from app import engine
from app.db import connect


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "settle-receipts.db"
    engine.init_db(path)
    return str(path)


def bals(db, code="backfill"):
    conn = connect(db)
    try:
        snap = engine.build_snapshot(conn, code)
        assert snap["invariant_ok"], "账本不变量被破坏"
        return {m["miner_no"]: m["balance"] for m in snap["miners"]}, snap
    finally:
        conn.close()


def block(snap, label):
    return next(b for b in snap["blocks"] if b["label"] == label)


def amounts(preview):
    return {r["miner_no"]: r["amount"] for r in preview["rows"]}


def test_initial_backfill_blocks_are_blocked_without_receipts(db):
    _b, snap = bals(db)
    assert snap["state"]["tip_label"] == "B3"
    b2 = block(snap, "B2")
    assert b2["mature"] is True
    assert b2["receipt_status"] == "pending"
    assert b2["settlement_status"] == "none"
    assert b2["preview"]["receipt_missing_text"] == "1-12"
    # 初始无任何分成入账。
    assert bals(db)[0] == {1: 0, 2: 0, 3: 0, 4: 0}


def test_partial_receipts_window_floors_to_one_and_blocks(db):
    engine.cmd_submit_receipts(
        db, "backfill", block_label="B2",
        text="12, 1, 有效\n10, 3, valid\n9, 2, 有效\n8, 1, 有效\n",
    )
    _b, snap = bals(db)
    p = block(snap, "B2")["preview"]
    # 仅 4 份有效回执，不足 N=5 -> 窗口下探到 1；缺号合并为连续区间。
    assert p["window_start"] == 1 and p["window_end"] == 12
    assert p["receipt_missing_text"] == "1-7、11"
    assert p["settle_blocked"] is True
    assert bals(db)[0] == {1: 0, 2: 0, 3: 0, 4: 0}


def test_conflicting_receipt_rolls_back_whole_batch(db):
    conn = connect(db)
    try:
        ops_before = conn.execute(
            "SELECT COUNT(*) c FROM ops WHERE scenario_code='backfill'"
        ).fetchone()["c"]
    finally:
        conn.close()
    engine.cmd_submit_receipts(
        db, "backfill", block_label="B2", text="10, 3, 有效\n8, 1, 有效\n",
    )
    # 同号内容冲突（矿工变了）-> ValidationError，整事务回滚。
    with pytest.raises(engine.ValidationError):
        engine.cmd_submit_receipts(
            db, "backfill", block_label="B2", text="10, 2, 有效\n7, 4, 作废\n",
        )
    _b, snap = bals(db)
    assert len(block(snap, "B2")["receipts"]) == 2  # 冲突批一条都没写进去
    # 冲突批整体回滚，不新增 op（只剩 seed + 第一批 submit）。
    conn = connect(db)
    try:
        ops_after = conn.execute(
            "SELECT COUNT(*) c FROM ops WHERE scenario_code='backfill'"
        ).fetchone()["c"]
    finally:
        conn.close()
    assert ops_after == ops_before + 1


def test_parse_unknown_miner_and_out_of_range_reject_batch(db):
    r = engine.cmd_submit_receipts(
        db, "backfill", block_label="B2", text="8, 1, 有效\n坏行",
    )
    assert r["op_status"] == "rejected" and r["rejected"] is True
    r = engine.cmd_submit_receipts(
        db, "backfill", block_label="B2", text="8, 9, 有效",
    )
    assert r["rejected"] and "矿工编号不存在" in r["message"]
    r = engine.cmd_submit_receipts(
        db, "backfill", block_label="B2", text="13, 1, 有效",
    )
    assert r["rejected"] and "超出" in r["message"]
    _b, snap = bals(db)
    assert block(snap, "B2")["receipts"] == []


def test_idempotent_resend_then_void_receipt_completes_and_settles(db):
    engine.cmd_submit_receipts(
        db, "backfill", block_label="B2",
        text="12, 1, 有效\n10, 3, valid\n9, 2, 有效\n8, 1, 有效\n",
    )
    # 原样重送 8 只登记一次，新增 7 后有效回执满 5 份，窗口跳到 7..12，仅缺 11。
    r = engine.cmd_submit_receipts(
        db, "backfill", block_label="B2", text="8, 1, 有效\n7, 4, 有效\n",
    )
    assert r["inserted"] == 1 and r["duplicates"] == 1
    _b, snap = bals(db)
    p = block(snap, "B2")["preview"]
    assert p["window_start"] == 7 and p["receipt_missing_text"] == "11"

    # 作废号 11 算已有回执：窗口齐备，自动分账。
    engine.cmd_submit_receipts(
        db, "backfill", block_label="B2", text="11, 4, 作废\n",
    )
    b, snap = bals(db)
    p = block(snap, "B2")["preview"]
    assert p["receipt_complete"] is True
    assert p["receipt_void_count"] == 1 and p["total_weight"] == 5
    # 窗口 7..12 有效：7(4),8(1),9(2),10(3),12(1) -> 计数 2/1/1/1，R=1003。
    # floor 401/200/200/200，leftover=2 给余数并列的编号 2、3。
    assert amounts(p) == {1: 401, 2: 201, 3: 201, 4: 200}
    assert b == {1: 401, 2: 201, 3: 201, 4: 200}
    assert block(snap, "B2")["settlement_status"] == "active"


def test_reorg_settings_and_pay_can_proceed_during_backfill(db):
    # 先让 B2 成熟入账。
    engine.cmd_submit_receipts(
        db, "backfill", block_label="B2",
        text=("12,1,有效\n10,3,有效\n9,2,有效\n8,1,有效\n"
              "7,4,有效\n11,4,作废\n"),
    )
    # 换链到 D3：B2 失效全额扣回；D2 缺回执暂缓。
    engine.cmd_select_tip(db, "backfill", label="D3")
    assert bals(db)[0] == {1: 0, 2: 0, 3: 0, 4: 0}
    _b, snap = bals(db)
    assert block(snap, "B2")["settlement_status"] == "reversed"
    assert block(snap, "D2")["receipt_status"] == "pending"
    # 零余额付款被拒但流水照旧；调参可先完成。
    assert engine.cmd_pay_miner(db, "backfill", 1)["rejected"] is True
    engine.cmd_update_settings(db, "backfill", k=1, n=5)
    _b, snap = bals(db)
    assert block(snap, "D2")["mature"] is True
    assert block(snap, "D2")["receipt_status"] == "pending"


def test_gap_fill_then_settlement_and_payments_survive_clawback(db):
    engine.cmd_select_tip(db, "backfill", label="D3")
    engine.cmd_update_settings(db, "backfill", k=1, n=5)
    # 第一批 4..8：有效仅 4 份 -> 窗口下探 1，缺 1-3 拦账。
    engine.cmd_submit_receipts(
        db, "backfill", block_label="D2",
        text="4,1,有效\n5,2,作废\n6,2,有效\n7,3,有效\n8,4,有效\n",
    )
    _b, snap = bals(db)
    p = block(snap, "D2")["preview"]
    assert p["window_start"] == 1 and p["receipt_missing_text"] == "1-3"
    # 补齐 1..3：有效 7 份，倒数第 5 份是 seq3 -> 窗口 3..8；作废 5 在窗内。
    engine.cmd_submit_receipts(
        db, "backfill", block_label="D2",
        text="1,1,有效\n2,2,有效\n3,3,有效\n",
    )
    b, snap = bals(db)
    p = block(snap, "D2")["preview"]
    assert (p["window_start"], p["window_end"]) == (3, 8)
    assert p["receipt_complete"] and p["receipt_void_count"] == 1
    # 窗内有效 3(3),4(1),6(2),7(3),8(4) -> 计数 1/1/2/1，W=5，R=600。
    assert amounts(p) == {1: 120, 2: 120, 3: 240, 4: 120}
    assert b == {1: 120, 2: 120, 3: 240, 4: 120}

    # 付清后切回 B3：D2 扣回，已付款照留 -> 负余额由 B2 之外的状态体现为 0（B2 无回执）。
    engine.cmd_pay_all(db, "backfill")
    engine.cmd_update_settings(db, "backfill", k=2, n=5)
    engine.cmd_select_tip(db, "backfill", label="B3")
    b, snap = bals(db)
    assert b == {1: -120, 2: -120, 3: -240, 4: -120}
    conn = connect(db)
    try:
        paid = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(paid_sats),0) t FROM payments "
            "WHERE scenario_code='backfill' AND status='paid'"
        ).fetchone()
        assert paid["c"] == 4 and paid["t"] == 600
    finally:
        conn.close()


def test_billion_cutoff_sparse_receipts_settle_without_scanning(db):
    # E2 在默认 B3 链尖下不是主链块，先切到 E3 使其成熟。
    engine.cmd_select_tip(db, "backfill", label="E3")
    r = engine.cmd_submit_receipts(
        db, "backfill", block_label="E2",
        text=(
            "999999996, 1, 有效\n999999997, 2, 有效\n999999998, 3, 有效\n"
            "999999999, 4, 有效\n1000000000, 1, 有效\n999999995, 4, 作废\n"
        ),
    )
    b, snap = bals(db)
    p = block(snap, "E2")["preview"]
    # 5 份有效 -> 窗口起点 999999996；作废号在窗口外，缺号不拦账。
    assert r["receipt_complete"] is True
    assert p["window_start"] == 999999996 and p["window_end"] == 1_000_000_000
    assert p["receipt_missing"] == []
    # 计数 2/1/1/1，W=5，R=777：floor 310/155/155/155，leftover=2，
    # 余数最大的编号 1（rem4）与编号 2（rem2 并列中编号最小）各 +1。
    assert amounts(p) == {1: 311, 2: 156, 3: 155, 4: 155}
    assert b == {1: 311, 2: 156, 3: 155, 4: 155}


def test_all_void_receipts_complete_but_no_valid_shares(db):
    engine.cmd_select_tip(db, "backfill", label="F3")
    engine.cmd_submit_receipts(
        db, "backfill", block_label="F2",
        text="1,1,作废\n2,2,作废\n3,3,作废\n4,4,作废\n",
    )
    _b, snap = bals(db)
    b2 = block(snap, "F2")
    p = b2["preview"]
    assert p["receipt_complete"] is True
    assert p["no_valid_shares"] is True
    assert p["total_weight"] == 0
    assert sum(r["amount"] for r in p["rows"]) == 0
    assert b2["settlement_status"] == "none"  # 不产生分成流水
    assert bals(db)[0] == {1: 0, 2: 0, 3: 0, 4: 0}


def test_increasing_n_expands_window_and_reblocks_with_clawback(db):
    engine.cmd_submit_receipts(
        db, "backfill", block_label="B2",
        text=("12,1,有效\n10,3,有效\n9,2,有效\n8,1,有效\n"
              "7,4,有效\n11,4,作废\n"),
    )
    assert bals(db)[0] == {1: 401, 2: 201, 3: 201, 4: 200}
    # N 调到 8：有效仅 5 份 -> 窗口下探 1，新缺号 1-6 出现，已入账分成被扣回。
    engine.cmd_update_settings(db, "backfill", k=2, n=8)
    b, snap = bals(db)
    p = block(snap, "B2")["preview"]
    assert p["window_start"] == 1 and p["receipt_missing_text"] == "1-6"
    assert block(snap, "B2")["settlement_status"] == "reversed"
    assert b == {1: 0, 2: 0, 3: 0, 4: 0}
    assert snap["invariant_ok"] is True


def test_reset_clears_receipts_and_settlements(db):
    engine.cmd_submit_receipts(
        db, "backfill", block_label="B2",
        text="12,1,有效\n10,3,有效\n9,2,有效\n8,1,有效\n7,4,有效\n11,4,作废\n",
    )
    engine.cmd_reset(db, "backfill")
    _b, snap = bals(db)
    assert block(snap, "B2")["receipt_status"] == "pending"
    assert block(snap, "B2")["receipts"] == []
    assert bals(db)[0] == {1: 0, 2: 0, 3: 0, 4: 0}


def test_legacy_db_upgrade_backfills_receipts_without_clawback(db):
    # 老样例先正常入账并产生历史流水/付款。
    engine.cmd_pay_all(db, "reorg")
    conn = connect(db)
    try:
        journal_before = conn.execute(
            "SELECT COUNT(*) c FROM journal WHERE scenario_code='reorg'"
        ).fetchone()["c"]
        pay_before = conn.execute(
            "SELECT COUNT(*) c FROM payments WHERE scenario_code='reorg'"
        ).fetchone()["c"]
    finally:
        conn.close()

    # 模拟旧版本数据库：receipts 表尚不存在。
    import sqlite3
    raw = sqlite3.connect(db)
    raw.execute("DROP TABLE receipts")
    raw.commit()
    raw.close()

    # 升级后首次初始化：自动补播有效回执，且不得误扣回已入账分成。
    engine.init_db(db)
    conn = connect(db)
    try:
        rc = conn.execute(
            "SELECT COUNT(*) c FROM receipts WHERE scenario_code='reorg'"
        ).fetchone()["c"]
        journal_after = conn.execute(
            "SELECT COUNT(*) c FROM journal WHERE scenario_code='reorg'"
        ).fetchone()["c"]
        pay_after = conn.execute(
            "SELECT COUNT(*) c FROM payments WHERE scenario_code='reorg'"
        ).fetchone()["c"]
        assert rc == 35  # A2/C2/C4 各 10 + C3 共 5
        assert journal_after == journal_before
        assert pay_after == pay_before
        snap = engine.build_snapshot(conn, "reorg")
        assert snap["invariant_ok"] is True
    finally:
        conn.close()

    # 升级后的写操作仍正常，账本不变量保持。
    engine.cmd_select_tip(db, "reorg", label="A3")
    _b, snap = bals(db, "reorg")
    assert snap["invariant_ok"] is True
