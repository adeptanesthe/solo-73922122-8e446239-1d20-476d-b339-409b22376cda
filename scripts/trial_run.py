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
    ]
    for path, token in page_checks:
        r = requests.get(BASE + path, timeout=10)
        ok = r.status_code == 200 and token in r.text
        check(f"页面 {path} 含 “{token}”", ok, f"status={r.status_code}")

    # 9) 并发：不同“页面”同时切链/付款 -----------------------------------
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
