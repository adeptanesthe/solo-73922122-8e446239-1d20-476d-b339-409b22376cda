"""端到端账本测试：换链扣回、负余额、幂等、付款拒绝、并发一致性。"""
import threading

import pytest

from app import engine
from app.db import connect


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "settle-test.db"
    engine.init_db(path)
    return str(path)


def bals(db, code="reorg"):
    conn = connect(db)
    try:
        snap = engine.build_snapshot(conn, code)
        assert snap["invariant_ok"], "账本不变量被破坏"
        return {m["miner_no"]: m["balance"] for m in snap["miners"]}, snap
    finally:
        conn.close()


def test_initial_maturity_and_split(db):
    b, snap = bals(db)
    assert b == {1: 400, 2: 300, 3: 300}
    assert snap["state"]["tip_label"] == "A3"
    assert [x["label"] for x in snap["blocks"]
            if x["id"] in snap["mature_block_ids"]] == ["A2"]


def test_pay_full_then_reject_non_positive(db):
    r = engine.cmd_pay_all(db, "reorg")
    assert r["paid_count"] == 3 and r["paid_sats"] == 1000
    assert bals(db)[0] == {1: 0, 2: 0, 3: 0}

    # 0 余额：拒绝，但留下 rejected 付款记录。
    r = engine.cmd_pay_miner(db, "reorg", 1)
    assert r["rejected"] is True
    assert bals(db)[0] == {1: 0, 2: 0, 3: 0}

    conn = connect(db)
    try:
        rows = conn.execute(
            "SELECT status, paid_sats FROM payments WHERE scenario_code='reorg' "
            "ORDER BY id").fetchall()
    finally:
        conn.close()
    assert [dict(x) for x in rows][-1]["status"] == "rejected"
    assert sum(x["paid_sats"] for x in rows if x["status"] == "paid") == 1000


def test_reorg_clawback_negative_then_offset_then_restore_once(db):
    engine.cmd_pay_all(db, "reorg")

    # 切到 C3：A2 失效扣回，C2(333 -> 133/100/100) 成熟，C3 仅 1 确认未成熟。
    engine.cmd_select_tip(db, "reorg", label="C3")
    assert bals(db)[0] == {1: -267, 2: -200, 3: -200}

    # 切到 C5：C3(100 -> 60/40/0)、C4(250 -> 100/75/75) 再成熟，抵扣负余额。
    engine.cmd_select_tip(db, "reorg", label="C5")
    b, snap = bals(db)
    assert b == {1: -107, 2: -85, 3: -125}
    over = {m["miner_no"]: m["overpaid"] for m in snap["miners"]}
    assert over == {1: 107, 2: 85, 3: 125}
    assert snap["totals"]["overpaid"] == 317

    # 切回 A3：C 链扣回、A2 重新入账，已付款 1000 正好抵消 -> 全 0，不翻倍。
    engine.cmd_select_tip(db, "reorg", label="A3")
    assert bals(db)[0] == {1: 0, 2: 0, 3: 0}

    conn = connect(db)
    try:
        # 每个 (块,矿工) 只有唯一规范结算行，当前 active 的 A2 行金额仍是原始额。
        rows = conn.execute(
            "SELECT miner_id, amount_sats, status FROM block_settlements bs "
            "JOIN blocks b ON b.id=bs.block_id WHERE b.label='A2' "
            "AND bs.scenario_code='reorg' ORDER BY miner_id").fetchall()
        assert [(r["amount_sats"], r["status"]) for r in rows] == [
            (400, "active"), (300, "active"), (300, "active")]
        # 付款记录始终保留：pay_all 产生 3 笔 paid（本用例没有额外的拒绝尝试）。
        cnt = conn.execute(
            "SELECT COUNT(*) c FROM payments WHERE scenario_code='reorg'").fetchone()["c"]
        assert cnt == 3
    finally:
        conn.close()


def test_repeated_same_tip_does_not_duplicate_journal(db):
    conn = connect(db)
    before = conn.execute(
        "SELECT COUNT(*) c, COALESCE(SUM(sats),0) s FROM journal "
        "WHERE scenario_code='reorg'").fetchone()
    conn.close()

    engine.cmd_select_tip(db, "reorg", label="A3")
    engine.cmd_select_tip(db, "reorg", label="A3")

    conn = connect(db)
    after = conn.execute(
        "SELECT COUNT(*) c, COALESCE(SUM(sats),0) s FROM journal "
        "WHERE scenario_code='reorg'").fetchone()
    conn.close()
    assert after["c"] == before["c"]
    assert after["s"] == before["s"]


def test_switch_back_and_forth_each_block_net_once(db):
    # 多次往返后，当前在 A3，余额必须仍恰为一次 A2 分成。
    for tip in ("C5", "A3", "C3", "A3", "C5", "A3"):
        engine.cmd_select_tip(db, "reorg", label=tip)
    assert bals(db)[0] == {1: 400, 2: 300, 3: 300}


def test_raising_k_claws_back_immature(db):
    # A3 高度 3；K=3 时 A2 确认数 2，不再成熟 -> 全额扣回，余额 0。
    engine.cmd_update_settings(db, "reorg", k=3, n=10)
    assert bals(db)[0] == {1: 0, 2: 0, 3: 0}
    # 降回 K=2 -> 重新入账。
    engine.cmd_update_settings(db, "reorg", k=2, n=10)
    assert bals(db)[0] == {1: 400, 2: 300, 3: 300}


def test_changing_n_recomputes_with_invariant(db):
    engine.cmd_update_settings(db, "reorg", k=2, n=3)
    # A2 cutoff=10, N=3 -> seq8,9,10 = 3,3,1，计数 (1,0,2)，W=3，R=1000。
    # m1 floor333 rem1；m2=0；m3 floor666 rem2；leftover=1 给余数最大的 m3。
    b, snap = bals(db)
    assert b == {1: 333, 2: 0, 3: 667}
    assert snap["invariant_ok"]


def test_invalid_settings_raise(db):
    with pytest.raises(engine.ValidationError):
        engine.cmd_update_settings(db, "reorg", k=0, n=10)
    with pytest.raises(engine.ValidationError):
        engine.cmd_update_settings(db, "reorg", k=2, n="abc")


def test_math_scenario_vectors(db):
    conn = connect(db)
    try:
        snap = engine.build_snapshot(conn, "math")
    finally:
        conn.close()
    by_label = {b["label"]: b for b in snap["blocks"] if b["preview"]}
    m1 = {r["miner_no"]: r["amount"] for r in by_label["M1"]["preview"]["rows"]}
    m2 = {r["miner_no"]: r["amount"] for r in by_label["M2"]["preview"]["rows"]}
    assert m1 == {1: 4, 2: 3, 3: 3}
    assert m2 == {1: 4, 2: 3, 3: 7}
    assert bals(db, "math")[0] == {1: 8, 2: 6, 3: 10}


def test_concurrent_mixed_operations_are_serializable(db):
    errors = []

    def worker(seed):
        try:
            for i in range(20):
                j = (seed * 7 + i) % 6
                if j == 0:
                    engine.cmd_select_tip(db, "reorg", label="A3")
                elif j == 1:
                    engine.cmd_select_tip(db, "reorg", label="C3")
                elif j == 2:
                    engine.cmd_select_tip(db, "reorg", label="C5")
                elif j == 3:
                    engine.cmd_pay_miner(db, "reorg", (i % 3) + 1)
                elif j == 4:
                    engine.cmd_pay_all(db, "reorg")
                else:
                    engine.cmd_select_tip(db, "triple", label="R5") \
                        if seed % 2 else engine.cmd_select_tip(db, "triple", label="Q3")
        except Exception as exc:  # pragma: no cover - 并发压力下不应出错
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(s,)) for s in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
        assert not t.is_alive(), "worker 超时（疑似死锁）"

    assert errors == []

    # 所有场景不变量成立。
    conn = connect(db)
    try:
        for code in ("reorg", "math", "triple"):
            snap = engine.build_snapshot(conn, code)
            assert snap["invariant_ok"], code

        # ops 全局自增号连续无空洞（本测试不做 reset）。
        ids = [r[0] for r in conn.execute("SELECT id FROM ops ORDER BY id")]
        assert ids == list(range(1, len(ids) + 1))

        # 每笔成功付款都满足：付款前余额 > 0 且实付 == 付款前余额。
        bad = conn.execute(
            "SELECT COUNT(*) c FROM payments WHERE status='paid' "
            "AND (balance_before <= 0 OR paid_sats != balance_before)").fetchone()["c"]
        assert bad == 0
    finally:
        conn.close()


def test_reset_restores_initial_state(db):
    engine.cmd_pay_all(db, "reorg")
    engine.cmd_select_tip(db, "reorg", label="C5")
    engine.cmd_reset(db, "reorg")
    assert bals(db)[0] == {1: 400, 2: 300, 3: 300}
    conn = connect(db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) c FROM payments WHERE scenario_code='reorg'").fetchone()["c"] == 0
    finally:
        conn.close()
