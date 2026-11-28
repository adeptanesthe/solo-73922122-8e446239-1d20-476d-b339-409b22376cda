#!/usr/bin/env python3
"""多进程并发压测：每个进程有独立的内存写锁，真正检验 SQLite BEGIN IMMEDIATE
能否让跨进程的切链/付款按一致顺序生效。

用法：python3 scripts/mp_stress.py [db路径] [进程数] [每进程操作数]
"""
import multiprocessing as mp
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import engine
from app.db import connect


def worker(db_path: str, wid: int, iterations: int, failures):
    try:
        for i in range(iterations):
            j = (wid * 13 + i * 5) % 6
            if j == 0:
                engine.cmd_select_tip(db_path, "reorg", label="A3")
            elif j == 1:
                engine.cmd_select_tip(db_path, "reorg", label="C3")
            elif j == 2:
                engine.cmd_select_tip(db_path, "reorg", label="C5")
            elif j == 3:
                engine.cmd_pay_miner(db_path, "reorg", (i % 3) + 1)
            elif j == 4:
                engine.cmd_pay_all(db_path, "reorg")
            else:
                engine.cmd_select_tip(db_path, "triple",
                                      label=("Q3" if i % 2 else "R5"))
    except Exception as e:  # noqa: BLE001
        failures.put(repr(e))


def main():
    db_path = sys.argv[1] if len(sys.argv) > 1 else \
        str(Path(tempfile.mkdtemp()) / "mp.db")
    procs = int(sys.argv[2]) if len(sys.argv) > 2 else 4
    iters = int(sys.argv[3]) if len(sys.argv) > 3 else 25

    engine.init_db(db_path)
    ctx = mp.get_context("fork")
    failures = ctx.Queue()
    ps = [ctx.Process(target=worker, args=(db_path, w, iters, failures))
          for w in range(procs)]
    for p in ps:
        p.start()
    for p in ps:
        p.join(timeout=120)
        if p.is_alive():
            print("FAIL: 进程超时/死锁")
            p.terminate()
            return 2
        if p.exitcode != 0:
            print(f"FAIL: worker exit {p.exitcode}")
            return 2

    errs = []
    while not failures.empty():
        errs.append(failures.get())
    if errs:
        print("FAIL: worker 异常:", errs[:3])
        return 1

    conn = connect(db_path)
    ok = True
    try:
        for code in ("reorg", "math", "triple", "backfill"):
            snap = engine.build_snapshot(conn, code)
            print(f"scenario={code} invariant_ok={snap['invariant_ok']} "
                  f"ops={len(snap['ops'])}")
            ok &= snap["invariant_ok"]
        locked = conn.execute("PRAGMA integrity_check").fetchone()[0]
        print("sqlite integrity_check =", locked)
        ok &= locked == "ok"
    finally:
        conn.close()

    print(f"== 多进程压测 {'PASS' if ok else 'FAIL'}："
          f"{procs} 进程 x {iters} 操作 = {procs*iters} 次写 ==")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
