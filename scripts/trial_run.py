#!/usr/bin/env python3
"""对运行中的网站做端到端试跑：切链、付款、拒绝、并发一致性、页面渲染。

用法：
    BASE_URL=http://127.0.0.1:8000 python3 scripts/trial_run.py
退出码 0 表示全部检查通过。
"""
import concurrent.futures
import os
import sys
import time

import requests

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    mark = "PASS" if cond else "FAIL"
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print(f"[{mark}] {name}" + (f"  -> {detail}" if detail and not cond else ""))


def wait_ready(timeout=20):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            r = requests.get(BASE + "/api/health", timeout=2)
            if r.ok:
                return True
        except requests.RequestException as e:
            last = e
        time.sleep(0.4)
    print("服务未就绪:", last)
    return False


def bal_map(snap):
    return {m["miner_no"]: m["balance"] for m in snap["miners"]}


def main():
    if not wait_ready():
        return 2
    print(f"== 目标 {BASE} ==")

    # 1) 重置并核对初始分账 -------------------------------------------
    requests.post(f"{BASE}/api/scenario/reorg/reset", timeout=10)
    snap = requests.get(f"{BASE}/api/scenario/reorg", timeout=10).json()
    check("初始余额 400/300/300", bal_map(snap) == {1: 400, 2: 300, 3: 300},
          str(bal_map(snap)))
    check("初始账本不变量", snap["invariant_ok"] is True)

    # 2) 付清所有正余额 -------------------------------------------------
    r = requests.post(f"{BASE}/api/scenario/reorg/pay-all", timeout=10).json()
    check("一键付清 1000 聪", r.get("paid_sats") == 1000 and r.get("paid_count") == 3, str(r))
    snap = requests.get(f"{BASE}/api/scenario/reorg", timeout=10).json()
    check("付款后余额全 0", bal_map(snap) == {1: 0, 2: 0, 3: 0}, str(bal_map(snap)))

    # 3) 0 余额再次付款 -> 409 拒绝，流水仍记录 --------------------------
    resp = requests.post(f"{BASE}/api/scenario/reorg/pay", json={"miner_no": 1}, timeout=10)
    check("零余额付款返回 409", resp.status_code == 409 and resp.json().get("rejected"))
    snap = requests.get(f"{BASE}/api/scenario/reorg", timeout=10).json()
    rej = [p for p in snap["payments"] if p["status"] == "rejected"]
    check("拒绝尝试进入付款流水且余额不变",
          len(rej) == 1 and bal_map(snap) == {1: 0, 2: 0, 3: 0})

    # 4) 切到 C3：扣回后负余额 ------------------------------------------
    requests.post(f"{BASE}/api/scenario/reorg/tip", json={"label": "C3"}, timeout=10)
    snap = requests.get(f"{BASE}/api/scenario/reorg", timeout=10).json()
    check("切 C3 后余额 -267/-200/-200",
          bal_map(snap) == {1: -267, 2: -200, 3: -200}, str(bal_map(snap)))

    # 5) 切到 C5：后续分成抵扣负余额，得到“多付”额 -----------------------
    requests.post(f"{BASE}/api/scenario/reorg/tip", json={"label": "C5"}, timeout=10)
    snap = requests.get(f"{BASE}/api/scenario/reorg", timeout=10).json()
    check("切 C5 后余额 -107/-85/-125",
          bal_map(snap) == {1: -107, 2: -85, 3: -125}, str(bal_map(snap)))
    over = {m["miner_no"]: m["overpaid"] for m in snap["miners"]}
    check("多付额 107/85/125，合计 317",
          over == {1: 107, 2: 85, 3: 125} and snap["totals"]["overpaid"] == 317, str(over))
    check("负余额阶段无可领金额", snap["totals"]["claimable"] == 0)

    # 6) 切回 A3：只算一次，余额回到 0 -----------------------------------
    requests.post(f"{BASE}/api/scenario/reorg/tip", json={"label": "A3"}, timeout=10)
    snap = requests.get(f"{BASE}/api/scenario/reorg", timeout=10).json()
    check("切回 A3 后余额恢复为 0（不重复入账）",
          bal_map(snap) == {1: 0, 2: 0, 3: 0}, str(bal_map(snap)))
    check("付款记录仍为 4 条（3 已付 + 1 拒绝）", len(snap["payments"]) == 4)
    check("账本不变量始终成立", snap["invariant_ok"] is True)

    # 7) 余数/窗口样例的网页与数值 ---------------------------------------
    math = requests.get(f"{BASE}/api/scenario/math", timeout=10).json()
    blocks = {b["label"]: b for b in math["blocks"] if b.get("preview")}
    m1 = {r["miner_no"]: r["amount"] for r in blocks["M1"]["preview"]["rows"]}
    m2 = {r["miner_no"]: r["amount"] for r in blocks["M2"]["preview"]["rows"]}
    check("M1 不足 N 全取 + 编号决胜 -> 4/3/3", m1 == {1: 4, 2: 3, 3: 3}, str(m1))
    check("M2 倒数 N 份 -> 4/3/7", m2 == {1: 4, 2: 3, 3: 7}, str(m2))

    # 8) 关键页面渲染 -----------------------------------------------------
    page_checks = [
        ("/", "样例"),
        ("/scenario/reorg", "区块树"),
        ("/scenario/reorg/blocks", "逐块分成"),
        ("/scenario/reorg/balances", "矿工余额"),
        ("/scenario/reorg/payments", "付款流水"),
        ("/scenario/reorg/journal", "账本流水"),
        ("/scenario/reorg/ops", "一致操作顺序"),
        ("/scenario/math/blocks", "余数"),
        ("/scenario/backfill/blocks", "校验回执"),
    ]
    for path, token in page_checks:
        r = requests.get(BASE + path, timeout=10)
        ok = r.status_code == 200 and token in r.text
        check(f"页面 {path} 含 “{token}”", ok, f"status={r.status_code}")

    # 9) 断线补录样例：补回作废回执后分账、补录时换链 ----------------------
    requests.post(f"{BASE}/api/scenario/backfill/reset", timeout=10)

    def bf_snap():
        return requests.get(f"{BASE}/api/scenario/backfill", timeout=10).json()

    def bf_block(label):
        return next(b for b in bf_snap()["blocks"] if b["label"] == label)

    def receipts(label, text):
        return requests.post(f"{BASE}/api/scenario/backfill/receipts",
                             json={"block_label": label, "text": text}, timeout=10)

    b2 = bf_block("B2")
    check("backfill 初始 B2 成熟但无回执、暂缓分账",
          b2["mature"] and b2["receipt_status"] == "pending"
          and b2["preview"]["receipt_missing_text"] == "1-12")

    # 第一批 4 份有效（乱序）：不足 N=5，窗口下探 1，缺号拦账。
    r = receipts("B2", "12,1,有效\n10,3,valid\n9,2,有效\n8,1,有效\n").json()
    b2 = bf_block("B2")
    check("部分回执窗口下探 1 且缺号拦账",
          r["inserted"] == 4 and b2["preview"]["window_start"] == 1
          and b2["preview"]["receipt_missing_text"] == "1-7、11"
          and bal_map(bf_snap()) == {1: 0, 2: 0, 3: 0, 4: 0},
          str(b2["preview"]["receipt_missing_text"]))

    # 同号冲突整批退回（400），回执数不变。
    resp = receipts("B2", "10,2,有效\n7,4,作废\n")
    check("同号内容冲突整批退回 400",
          resp.status_code == 400 and len(bf_block("B2")["receipts"]) == 4)
    # 原样重送幂等 + 第 5 份有效：窗口跳到 7..12，仅缺 11。
    r = receipts("B2", "8,1,有效\n7,4,有效\n").json()
    b2 = bf_block("B2")
    check("幂等重送只登记一次且窗口跳到 7",
          r["inserted"] == 1 and r["duplicates"] == 1
          and b2["preview"]["window_start"] == 7
          and b2["preview"]["receipt_missing_text"] == "11")

    # 补回作废回执 11：窗口齐备自动分账 401/201/201/200。
    r = receipts("B2", "11,4,作废\n").json()
    snap = bf_snap()
    b2 = next(b for b in snap["blocks"] if b["label"] == "B2")
    check("补回作废回执后自动分账 401/201/201/200",
          r["receipt_complete"] and b2["preview"]["receipt_void_count"] == 1
          and {x["miner_no"]: x["amount"] for x in b2["preview"]["rows"]}
          == {1: 401, 2: 201, 3: 201, 4: 200}
          and bal_map(snap) == {1: 401, 2: 201, 3: 201, 4: 200})

    # 补录期间先换链（B2 扣回）、调参、尝试付款，均不被回执缺口阻塞。
    requests.post(f"{BASE}/api/scenario/backfill/tip",
                  json={"label": "D3"}, timeout=10)
    snap = bf_snap()
    check("补录时换链：B2 扣回、D2 仍缺回执暂缓",
          bal_map(snap) == {1: 0, 2: 0, 3: 0, 4: 0}
          and next(b for b in snap["blocks"] if b["label"] == "B2")["settlement_status"] == "reversed"
          and next(b for b in snap["blocks"] if b["label"] == "D2")["receipt_status"] == "pending")
    resp = requests.post(f"{BASE}/api/scenario/backfill/pay",
                         json={"miner_no": 1}, timeout=10)
    check("补录期间零余额付款仍按原规则拒绝(409)", resp.status_code == 409)
    requests.post(f"{BASE}/api/scenario/backfill/settings",
                  json={"k": 1, "n": 5}, timeout=10)
    snap = bf_snap()
    d2 = next(b for b in snap["blocks"] if b["label"] == "D2")
    check("补录期间调参生效，D2 成熟但仍被缺号拦住",
          d2["mature"] is True and d2["receipt_status"] == "pending")

    # D2 先缺号拦账，补齐后分账；切回 B3 时已付款照留、D2 扣回成负余额。
    receipts("D2", "4,1,有效\n5,2,作废\n6,2,有效\n7,3,有效\n8,4,有效\n")
    d2 = bf_block("D2")
    check("D2 有效不足 N 时下探 1 并缺号拦账",
          d2["preview"]["window_start"] == 1
          and d2["preview"]["receipt_missing_text"] == "1-3")
    receipts("D2", "1,1,有效\n2,2,有效\n3,3,有效\n")
    snap = bf_snap()
    d2 = next(b for b in snap["blocks"] if b["label"] == "D2")
    check("D2 补齐后按窗口 3..8 分账 120/120/240/120",
          (d2["preview"]["window_start"], d2["preview"]["window_end"]) == (3, 8)
          and {x["miner_no"]: x["amount"] for x in d2["preview"]["rows"]}
          == {1: 120, 2: 120, 3: 240, 4: 120}
          and bal_map(snap) == {1: 120, 2: 120, 3: 240, 4: 120})
    requests.post(f"{BASE}/api/scenario/backfill/pay-all", timeout=10)
    requests.post(f"{BASE}/api/scenario/backfill/settings",
                  json={"k": 2, "n": 5}, timeout=10)
    requests.post(f"{BASE}/api/scenario/backfill/tip",
                  json={"label": "B3"}, timeout=10)
    snap = bf_snap()
    # 切回 B3：D2 扣回（reversed）、付款 600 照留；B2 回执齐备重新成熟入账，
    # 余额 = B2 分成(401/201/201/200) − 已付(各120) = 281/81/-39/80（矿工3 仍为负）。
    check("切回后 D2 扣回、已付款照留，B2 重新入账并抵扣",
          next(b for b in snap["blocks"] if b["label"] == "D2")["settlement_status"] == "reversed"
          and next(b for b in snap["blocks"] if b["label"] == "B2")["settlement_status"] == "active"
          and bal_map(snap) == {1: 281, 2: 81, 3: -39, 4: 80}
          and snap["invariant_ok"] is True, str(bal_map(snap)))

    # 十亿截止号稀疏回执即时分账（不逐号扫描）。
    requests.post(f"{BASE}/api/scenario/backfill/tip",
                  json={"label": "E3"}, timeout=10)
    r = receipts("E2", "999999996,1,有效\n999999997,2,有效\n999999998,3,有效\n"
                       "999999999,4,有效\n1000000000,1,有效\n999999995,4,作废\n").json()
    e2 = bf_block("E2")
    check("十亿截止号稀疏回执即时分账 311/156/155/155",
          r["receipt_complete"] and e2["preview"]["window_start"] == 999999996
          and {x["miner_no"]: x["amount"] for x in e2["preview"]["rows"]}
          == {1: 311, 2: 156, 3: 155, 4: 155})

    # 全作废：齐备但无份额可分。
    requests.post(f"{BASE}/api/scenario/backfill/tip",
                  json={"label": "F3"}, timeout=10)
    receipts("F2", "1,1,作废\n2,2,作废\n3,3,作废\n4,4,作废\n")
    f2 = bf_block("F2")
    check("回执齐备却全作废 -> 无份额可分、不入账",
          f2["preview"]["no_valid_shares"] is True
          and f2["settlement_status"] == "none"
          and sum(x["amount"] for x in f2["preview"]["rows"]) == 0)

    # 10) 并发：不同“页面”同时切链/付款 ----------------------------------
    def burst(i):
        out = []
        for j in range(12):
            mod = (i + j) % 4
            if mod == 0:
                r = requests.post(f"{BASE}/api/scenario/reorg/tip",
                                  json={"label": "A3"}, timeout=15)
            elif mod == 1:
                r = requests.post(f"{BASE}/api/scenario/reorg/tip",
                                  json={"label": "C5"}, timeout=15)
            elif mod == 2:
                r = requests.post(f"{BASE}/api/scenario/reorg/pay",
                                  json={"miner_no": (j % 3) + 1}, timeout=15)
            else:
                r = requests.post(f"{BASE}/api/scenario/triple/tip",
                                  json={"label": "R5"}, timeout=15)
            out.append(r.status_code)
        return out

    statuses = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for out in ex.map(burst, range(12)):
            statuses.extend(out)
    bad = [s for s in statuses if s not in (200, 409)]
    check(f"并发 144 个写请求无 5xx/400（实际状态 {set(statuses)}）", not bad, str(bad[:5]))

    snap = requests.get(f"{BASE}/api/scenario/reorg", timeout=10).json()
    triple = requests.get(f"{BASE}/api/scenario/triple", timeout=10).json()
    check("并发后 reorg 账本不变量成立", snap["invariant_ok"] is True)
    check("并发后 triple 账本不变量成立", triple["invariant_ok"] is True)

    ops = snap["ops"]
    check("操作顺序号单调可查", len(ops) > 0 and all(
        ops[i]["id"] > ops[i + 1]["id"] for i in range(len(ops) - 1)))

    print(f"\n== 结果：{PASS} 通过，{FAIL} 失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
