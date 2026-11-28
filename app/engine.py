"""结算引擎：串行化写事务、成熟块对账、扣回/补账、付款与查询模型。

核心不变量（任何已提交状态下都成立）：

    balance(miner) == Σ active block_settlements.amount_sats
                      − Σ payments(status='paid').paid_sats
                    == Σ journal.sats

所有“读—计算—写”都在同一把进程锁 + SQLite BEGIN IMMEDIATE 事务内完成，
因此不同页面/线程的切链、改参、付款请求按提交顺序构成一致的全序。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Optional

from .core import (
    Allocation,
    canonical_chain,
    confirmations,
    format_intervals,
    largest_remainder_allocation,
    missing_intervals,
    parse_receipts_text,
    receipt_window_start,
)
from .db import connect, create_schema
from .scenarios import (
    SCENARIO_BY_CODE,
    SCENARIOS,
    delete_dynamic_data,
    ensure_seed_receipts,
    load_static_data,
    now_iso,
    upsert_scenario_defs,
)

_write_lock = threading.RLock()


class ValidationError(Exception):
    """请求参数不合法（整个写事务回滚，不产生 op/流水）。"""


class NotFoundError(Exception):
    """场景或资源不存在。"""


# --------------------------------------------------------------------------- #
# 初始化
# --------------------------------------------------------------------------- #
def init_db(db_path: str | Path) -> None:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        create_schema(conn)
        upsert_scenario_defs(conn)
    finally:
        conn.close()

    for spec in SCENARIOS:
        _ensure_seeded(db_path, spec)


def _ensure_seeded(db_path: Path, spec: dict) -> None:
    code = spec["code"]
    with _write_lock:
        conn = connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM miners WHERE scenario_code=?", (code,)
            ).fetchone()["c"]
            if count == 0:
                load_static_data(conn, spec)
                cur = conn.execute(
                    """INSERT INTO ops(scenario_code, kind, payload, status, message, created_at)
                       VALUES(?, 'seed', '{}', 'applied', '载入合成样例', ?)""",
                    (code, now_iso()),
                )
                op_id = cur.lastrowid
                reconcile(conn, code, op_id)
            else:
                # 旧库升级：receipts 表可能刚由 schema 迁移建出且为空。
                # 幂等补播老样例的有效回执，避免首次写操作把已入账分成误判为缺号扣回。
                added = ensure_seed_receipts(conn, spec)
                if added:
                    conn.execute(
                        """INSERT INTO ops(scenario_code, kind, payload, status, message, created_at)
                           VALUES(?, 'migrate_seed_receipts', ?, 'applied', ?, ?)""",
                        (code, json.dumps({"added": added}, ensure_ascii=False),
                         f"旧库升级：补播有效回执 {added} 条", now_iso()),
                    )
                    reconcile(conn, code, None)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# --------------------------------------------------------------------------- #
# 读辅助
# --------------------------------------------------------------------------- #
def get_miners(conn, code: str):
    return conn.execute(
        "SELECT * FROM miners WHERE scenario_code=? ORDER BY miner_no, id", (code,)
    ).fetchall()


def get_share_rows(conn, code: str):
    return conn.execute(
        """SELECT s.seq AS seq, s.miner_id AS miner_id, m.miner_no AS miner_no
           FROM shares s JOIN miners m ON m.id = s.miner_id
           WHERE s.scenario_code=? ORDER BY s.seq""",
        (code,),
    ).fetchall()


def get_block_receipts(conn, code: str, block_id: int):
    """某块已登记的全部回执（含作废），按序号升序。"""
    return conn.execute(
        """SELECT r.*, m.miner_no AS miner_no, m.name AS miner_name
           FROM receipts r JOIN miners m ON m.id = r.miner_id
           WHERE r.scenario_code=? AND r.block_id=?
           ORDER BY r.seq""",
        (code, block_id),
    ).fetchall()


def get_state(conn, code: str):
    row = conn.execute("SELECT * FROM state WHERE scenario_code=?", (code,)).fetchone()
    if row is None:
        raise NotFoundError(f"场景 {code} 未初始化")
    return row


def miner_balance(conn, code: str, miner_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(sats), 0) AS b FROM journal WHERE scenario_code=? AND miner_id=?",
        (code, miner_id),
    ).fetchone()
    return int(row["b"])


def format_exact(numerator: int, denominator: int) -> str:
    if denominator <= 0:
        return "0"
    if numerator % denominator == 0:
        return str(numerator // denominator)
    value = numerator / denominator
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text


def receipt_window_info(block, n: int, receipts) -> dict:
    """按回执口径计算某块的窗口、缺号与齐备状态（纯计算，不写库）。

    - 有效回执序号 = verdict='valid' 的回执序号；
    - 窗口起点 = 从截止号（含）往前第 N 份有效份额的序号，不足 N 份则为 1；
    - 窗口内（含作废）已有回执的序号视为“已到号”，其余为缺号；
    - 缺号按连续区间合并；区间为空即回执齐备。
    只对回执序号排序求缺口，绝不逐号扫描，截止号 10 亿同样快。
    """
    cutoff = block["cutoff"]
    valid_seqs = sorted(int(r["seq"]) for r in receipts if r["verdict"] == "valid")
    start = receipt_window_start(cutoff, n, valid_seqs)
    if start is None:
        return {
            "window_start": None, "window_end": None, "missing": [],
            "missing_text": "", "complete": False, "has_receipts": bool(receipts),
            "valid_count": 0, "void_count": 0, "total_count": 0,
        }
    present_seqs = [int(r["seq"]) for r in receipts
                    if start <= int(r["seq"]) <= int(cutoff)]
    gaps = missing_intervals(present_seqs, start, int(cutoff))
    void_count = sum(1 for r in receipts
                     if r["verdict"] == "void" and start <= int(r["seq"]) <= int(cutoff))
    return {
        "window_start": start,
        "window_end": int(cutoff),
        "missing": gaps,
        "missing_text": format_intervals(gaps),
        "complete": not gaps,
        "has_receipts": bool(receipts),
        "valid_count": len([s for s in valid_seqs if start <= s <= int(cutoff)]),
        "void_count": void_count,
        "total_count": len(present_seqs),
    }


def split_preview(conn, code: str, block, n: int, miners=None,
                  receipts=None) -> dict:
    """计算某奖励块在给定 N 下的完整分账明细（纯读取，不写库）。

    分账只认校验回执：窗口由有效回执定位，窗口内有效回执按矿工计权，
    作废回执算已到号但不计权；无回执的样例块窗口/权重均为空并标记暂缓。
    """
    if miners is None:
        miners = get_miners(conn, code)
    if receipts is None:
        receipts = get_block_receipts(conn, code, block["id"])

    cutoff = block["cutoff"]
    info = receipt_window_info(block, n, receipts)
    start = info["window_start"]
    # 只用算术与区间比较描述窗口，绝不物化 range——截止号可达 10 亿。
    wanted_count = (int(cutoff) - start + 1) if start is not None else 0

    def in_window(seq: int) -> bool:
        return start is not None and start <= int(seq) <= int(cutoff)

    window_receipts = []
    counts = {m["id"]: 0 for m in miners}
    for r in receipts:
        seq = int(r["seq"])
        if in_window(seq):
            window_receipts.append({
                "seq": seq, "miner_id": r["miner_id"], "miner_no": r["miner_no"],
                "verdict": r["verdict"],
            })
            if r["verdict"] == "valid":
                counts[r["miner_id"]] = counts.get(r["miner_id"], 0) + 1

    count_tuples = [(m["id"], m["miner_no"], counts.get(m["id"], 0)) for m in miners]
    alloc: Allocation = largest_remainder_allocation(block["reward_sats"], count_tuples)
    row_by_miner = {r.miner_id: r for r in alloc.rows}

    rows = []
    for m in miners:
        r = row_by_miner[m["id"]]
        rows.append(
            {
                "miner_id": m["id"],
                "miner_no": m["miner_no"],
                "name": m["name"],
                "count": r.count,
                "numerator": r.numerator,
                "denominator": alloc.total_weight,
                "exact_text": format_exact(r.numerator, alloc.total_weight),
                "floor_amount": r.floor_amount,
                "remainder": r.remainder,
                "extra": r.extra,
                "amount": r.amount,
            }
        )

    no_valid_shares = info["complete"] and alloc.total_weight == 0
    return {
        "block_id": block["id"],
        "label": block["label"],
        "reward_sats": int(block["reward_sats"]),
        "cutoff": cutoff,
        "window_n": int(n),
        "window_start": start,
        "window_end": cutoff,
        "wanted_count": wanted_count,
        "is_short_window": bool(start is not None and start == 1
                                and int(cutoff) >= 1
                                and info["valid_count"] < int(n)),
        "window_receipts": window_receipts,
        "total_weight": alloc.total_weight,
        "leftover": alloc.leftover,
        "rows": rows,
        # 回执闸门信息
        "receipt_complete": info["complete"],
        "receipt_missing": info["missing"],
        "receipt_missing_text": info["missing_text"],
        "receipt_valid_count": info["valid_count"],
        "receipt_void_count": info["void_count"],
        "receipt_total_count": info["total_count"],
        "has_receipts": info["has_receipts"],
        "no_valid_shares": no_valid_shares,
        "settle_blocked": not info["complete"],
    }


# --------------------------------------------------------------------------- #
# 核心对账：把账本推进到 当前 tip/K/N 对应的规范状态
# --------------------------------------------------------------------------- #
def reconcile(conn, code: str, op_id: Optional[int]) -> dict:
    state = get_state(conn, code)
    k = int(state["conf_k"])
    n = int(state["window_n"])
    tip_id = state["tip_block_id"]

    block_rows = conn.execute(
        "SELECT * FROM blocks WHERE scenario_code=? ORDER BY height, id", (code,)
    ).fetchall()
    block_map = {b["id"]: dict(b) for b in block_rows}
    if tip_id not in block_map:
        raise ValidationError("当前链尖已不存在，请重置场景")

    chain_ids, _ordered, tip_height = canonical_chain(block_map, tip_id)

    maturity = {}
    mature_ids = set()
    for b in block_rows:
        if b["id"] in chain_ids:
            conf = confirmations(tip_height, b["height"])
            mature = conf >= k
            maturity[b["id"]] = {"on_chain": True, "confirmations": conf, "mature": mature}
            if mature and int(b["reward_sats"]) > 0:
                mature_ids.add(b["id"])
        else:
            maturity[b["id"]] = {"on_chain": False, "confirmations": None, "mature": False}

    miners = get_miners(conn, code)

    def post(miner_id, kind, sats, block_id, detail):
        cur = conn.execute(
            """INSERT INTO journal(scenario_code, op_id, miner_id, kind, sats,
                                   block_id, detail, created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (code, op_id, miner_id, kind, int(sats), block_id, detail, now_iso()),
        )
        return cur.lastrowid

    changes = {"clawed_back": 0, "credited": 0, "adjusted": 0, "entries": 0}

    # 预计算每个奖励块在当前 N 下的回执窗口试算：回执未齐备或无有效份额的块
    # 不具备入账条件（即使它仍在成熟主链上）。
    preview_by_block: dict[int, dict] = {}
    for b in block_rows:
        if int(b["reward_sats"]) > 0:
            preview_by_block[b["id"]] = split_preview(
                conn, code, block_map[b["id"]], n, miners=miners,
                receipts=get_block_receipts(conn, code, b["id"]),
            )

    def eligible(block_id: int) -> bool:
        """当前可入账：成熟主链奖励块 + 回执齐备 + 窗口内至少 1 份有效份额。"""
        if block_id not in mature_ids:
            return False
        pv = preview_by_block.get(block_id)
        return bool(pv and pv["receipt_complete"] and not pv["no_valid_shares"])

    # 1) 先扣回所有“仍 active 但已不再满足入账条件”的分成：
    #    换链失效 / 提高门槛 / 调 N 后窗口扩大出现新缺号 / 回执变全无有效份额。
    stale_rows = conn.execute(
        """SELECT bs.*, b.height AS bheight, m.miner_no AS mno
           FROM block_settlements bs
           JOIN blocks b ON b.id = bs.block_id
           JOIN miners m ON m.id = bs.miner_id
           WHERE bs.scenario_code=? AND bs.status='active'
           ORDER BY b.height, b.id, m.miner_no""",
        (code,),
    ).fetchall()
    for r in stale_rows:
        if eligible(r["block_id"]):
            continue
        amt = int(r["amount_sats"])
        pv = preview_by_block.get(r["block_id"])
        if r["block_id"] in mature_ids and pv is not None and not pv["receipt_complete"]:
            reason = "回执窗口出现缺号、暂缓分账，扣回已入账分成"
        elif r["block_id"] in mature_ids and pv is not None and pv["no_valid_shares"]:
            reason = "窗口内无有效份额，无份额可分，扣回已入账分成"
        else:
            reason = "奖励块不在当前成熟主链上，扣回已入账分成"
        jid = post(
            r["miner_id"], "clawback", -amt, r["block_id"], reason,
        ) if amt != 0 else None
        conn.execute(
            "UPDATE block_settlements SET status='reversed', reverse_journal_id=?, "
            "updated_op_id=? WHERE id=?",
            (jid, op_id, r["id"]),
        )
        changes["clawed_back"] += 1
        changes["entries"] += 1

    # 2) 再为当前成熟且回执齐备的块补账 / 重新激活 / 按新 N 调整。
    #    回执未齐备（窗口内仍有缺号）的成熟块暂缓分账；其早先若已入账（如补录后又
    #    调整 N 导致窗口扩大出现新缺号），会在上面的 stale 步骤被全额扣回。
    existing = conn.execute(
        "SELECT * FROM block_settlements WHERE scenario_code=?", (code,)
    ).fetchall()
    ex_map = {(r["block_id"], r["miner_id"]): r for r in existing}

    mature_blocks = sorted(
        (block_map[i] for i in mature_ids), key=lambda b: (b["height"], b["id"])
    )
    for b in mature_blocks:
        preview = preview_by_block[b["id"]]
        if preview["settle_blocked"]:
            # 回执未齐备：本块暂缓分账，不产生/保留任何 active 结算行。
            changes.setdefault("blocked", []).append(
                {"block": b["label"], "missing": preview["receipt_missing_text"]}
            )
            continue
        if preview["no_valid_shares"]:
            # 回执齐备却没有有效份额：标明无份额可分，不产生分成流水/结算行。
            changes.setdefault("no_share_blocks", []).append(b["label"])
            continue
        amount_by_miner = {row["miner_id"]: row["amount"] for row in preview["rows"]}
        for m in miners:
            amt = int(amount_by_miner[m["id"]])
            row = ex_map.get((b["id"], m["id"]))

            if row is None:
                jid = post(
                    m["id"], "reward", amt, b["id"],
                    f"奖励块 {b['label']} 成熟，按窗口 {preview['total_weight']} 份分成",
                ) if amt != 0 else None
                conn.execute(
                    """INSERT INTO block_settlements
                       (scenario_code, block_id, miner_id, amount_sats, status,
                        credit_journal_id, updated_op_id)
                       VALUES(?,?,?,?,'active',?,?)""",
                    (code, b["id"], m["id"], amt, jid, op_id),
                )
                changes["credited"] += 1
                if jid:
                    changes["entries"] += 1

            elif row["status"] == "reversed":
                # 切回原链：重新入账一次（此前的 +/− 周期净额为 0）。
                jid = post(
                    m["id"], "reward", amt, b["id"],
                    f"奖励块 {b['label']} 重新成熟，恢复分成",
                ) if amt != 0 else None
                conn.execute(
                    """UPDATE block_settlements
                       SET status='active', amount_sats=?, credit_journal_id=?,
                           reverse_journal_id=NULL, updated_op_id=?
                       WHERE id=?""",
                    (amt, jid, op_id, row["id"]),
                )
                changes["credited"] += 1
                if jid:
                    changes["entries"] += 1

            elif int(row["amount_sats"]) != amt:
                delta = amt - int(row["amount_sats"])
                kind = "reward" if delta > 0 else "clawback"
                jid = post(
                    m["id"], kind, delta, b["id"],
                    f"份额数 N={n} 重算，分成差额调整 {delta:+d}",
                ) if delta != 0 else None
                conn.execute(
                    "UPDATE block_settlements SET amount_sats=?, credit_journal_id=COALESCE(?, credit_journal_id), "
                    "updated_op_id=? WHERE id=?",
                    (amt, jid, op_id, row["id"]),
                )
                changes["adjusted"] += 1
                if jid:
                    changes["entries"] += 1

    changes["mature_blocks"] = [block_map[i]["label"] for i in mature_ids]
    changes["tip_height"] = tip_height
    changes["k"] = k
    changes["n"] = n
    return changes


# --------------------------------------------------------------------------- #
# 串行写事务
# --------------------------------------------------------------------------- #
def run_write(db_path, code: str, kind: str, payload: dict, handler) -> dict:
    if code not in SCENARIO_BY_CODE:
        raise NotFoundError(f"未知样例场景: {code}")
    with _write_lock:
        conn = connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """INSERT INTO ops(scenario_code, kind, payload, status, message, created_at)
                   VALUES(?,?,?, 'applied', '', ?)""",
                (code, kind, json.dumps(payload or {}, ensure_ascii=False), now_iso()),
            )
            op_id = cur.lastrowid
            result = handler(conn, op_id) or {}
            status = "rejected" if result.get("rejected") else "applied"
            conn.execute(
                "UPDATE ops SET status=?, message=? WHERE id=?",
                (status, result.get("message", ""), op_id),
            )
            conn.commit()
            result["op_id"] = op_id
            result["op_status"] = status
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# --------------------------------------------------------------------------- #
# 命令
# --------------------------------------------------------------------------- #
def _resolve_block(conn, code: str, label=None, block_id=None):
    if block_id is not None:
        b = conn.execute(
            "SELECT * FROM blocks WHERE id=? AND scenario_code=?", (block_id, code)
        ).fetchone()
    elif label is not None:
        b = conn.execute(
            "SELECT * FROM blocks WHERE label=? AND scenario_code=?", (label, code)
        ).fetchone()
    else:
        raise ValidationError("缺少链尖参数（label 或 block_id）")
    if b is None:
        raise ValidationError(f"区块不存在: {label or block_id}")
    return b


def cmd_select_tip(db_path, code: str, label=None, block_id=None) -> dict:
    def handle(conn, op_id):
        b = _resolve_block(conn, code, label=label, block_id=block_id)
        conn.execute(
            "UPDATE state SET tip_block_id=?, updated_at=? WHERE scenario_code=?",
            (b["id"], now_iso(), code),
        )
        changes = reconcile(conn, code, op_id)
        return {
            "message": f"已选定链尖 {b['label']}（高度 {b['height']}），"
                       f"成熟奖励块 {len(changes['mature_blocks'])} 个",
            "tip_label": b["label"],
            "block_id": b["id"],
            "changes": changes,
        }

    return run_write(db_path, code, "select_tip",
                     {"label": label, "block_id": block_id}, handle)


def cmd_update_settings(db_path, code: str, k=None, n=None) -> dict:
    try:
        k = int(k)
        n = int(n)
    except (TypeError, ValueError):
        raise ValidationError("确认门槛 K 与份额数 N 必须是整数")
    if k < 1:
        raise ValidationError("确认门槛 K 至少为 1（确认数含本块）")
    if n < 1:
        raise ValidationError("份额数 N 至少为 1")
    if k > 1_000_000 or n > 1_000_000:
        raise ValidationError("K / N 过大")

    def handle(conn, op_id):
        conn.execute(
            "UPDATE state SET conf_k=?, window_n=?, updated_at=? WHERE scenario_code=?",
            (k, n, now_iso(), code),
        )
        changes = reconcile(conn, code, op_id)
        return {
            "message": f"参数已更新：确认门槛 K={k}，份额数 N={n}，并已重新对账",
            "k": k, "n": n, "changes": changes,
        }

    return run_write(db_path, code, "update_settings", {"k": k, "n": n}, handle)


# --------------------------------------------------------------------------- #
# 回执粘贴补录
# --------------------------------------------------------------------------- #
MAX_RECEIPT_LINES = 10000


def cmd_submit_receipts(db_path, code: str, block_id=None, block_label=None,
                        text: str = "") -> dict:
    """结算员粘贴一批份额校验回执。

    每行：份额序号、矿工编号、校验结果（有效/作废）。
    - 同号回执原样重送（矿工与结果都相同）：只登记一次，计为 duplicate；
    - 同号内容冲突（矿工或结果不同），或行无法解析、矿工不存在、序号越界：
      整批退回，本事务不写入任何回执；
    - 回执与分账在同一事务内一并生效（提交后立即按当前链尖/K/N 重新对账）。
    """
    text = text or ""

    def handle(conn, op_id):
        block = _resolve_block(conn, code, label=block_label, block_id=block_id)
        if int(block["reward_sats"]) <= 0 or block["cutoff"] is None:
            raise ValidationError(f"区块 {block['label']} 不是带截止号的奖励块，无需登记回执")
        cutoff = int(block["cutoff"])

        parsed, parse_errors = parse_receipts_text(text)
        if parse_errors:
            details = "；".join(f"第 {e.line_no} 行：{e.reason}" for e in parse_errors[:8])
            return {
                "rejected": True,
                "message": f"整批退回：{len(parse_errors)} 行回执无法解析（{details}），未写入任何回执",
                "parse_errors": [
                    {"line_no": e.line_no, "raw": e.raw, "reason": e.reason}
                    for e in parse_errors
                ],
            }
        if not parsed:
            return {
                "rejected": True,
                "message": "整批退回：未解析到任何回执行（每行需包含 序号/矿工编号/校验结果 三列）",
            }
        if len(parsed) > MAX_RECEIPT_LINES:
            return {
                "rejected": True,
                "message": f"整批退回：单批回执 {len(parsed)} 条超过上限 {MAX_RECEIPT_LINES} 条",
            }

        miner_rows = conn.execute(
            "SELECT id, miner_no FROM miners WHERE scenario_code=?", (code,)
        ).fetchall()
        miner_id_by_no = {int(r["miner_no"]): int(r["id"]) for r in miner_rows}
        unknown = sorted({p.miner_no for p in parsed if p.miner_no not in miner_id_by_no})
        if unknown:
            return {
                "rejected": True,
                "message": f"整批退回：矿工编号不存在：{', '.join(map(str, unknown))}",
                "unknown_miner_nos": unknown,
            }
        out_of_range = sorted({p.seq for p in parsed if p.seq > cutoff or p.seq < 1})
        if out_of_range:
            shown = ", ".join(map(str, out_of_range[:10]))
            return {
                "rejected": True,
                "message": (
                    f"整批退回：份额序号超出区块 {block['label']} 的回执范围 1..{cutoff}："
                    f"{shown}{' …' if len(out_of_range) > 10 else ''}"
                ),
                "out_of_range": out_of_range,
            }

        # 批内同号：内容完全一致才允许（折叠为一条），否则整批退回。
        by_seq: dict = {}
        intra_conflicts = []
        for p in parsed:
            prev = by_seq.get(p.seq)
            if prev is not None and (prev.miner_no != p.miner_no or prev.verdict != p.verdict):
                intra_conflicts.append(p.seq)
            else:
                by_seq.setdefault(p.seq, p)
        if intra_conflicts:
            seqs = ", ".join(map(str, sorted(set(intra_conflicts))))
            return {
                "rejected": True,
                "message": f"整批退回：批内同号回执内容冲突，涉及份额序号 {seqs}",
                "conflict_seqs": sorted(set(intra_conflicts)),
            }

        existing = {
            int(r["seq"]): r
            for r in conn.execute(
                "SELECT * FROM receipts WHERE scenario_code=? AND block_id=?",
                (code, block["id"]),
            ).fetchall()
        }

        inserted, duplicates = 0, 0
        conflict_seqs = []
        for seq, p in sorted(by_seq.items()):
            miner_id = miner_id_by_no[p.miner_no]
            old = existing.get(seq)
            if old is not None:
                if int(old["miner_id"]) == miner_id and old["verdict"] == p.verdict:
                    duplicates += 1  # 原样重送：幂等，只登记一次。
                    continue
                conflict_seqs.append(seq)
                continue
            conn.execute(
                """INSERT INTO receipts(scenario_code, block_id, seq, miner_id, verdict,
                                        source, created_op_id, created_at)
                   VALUES(?,?,?,?,?,'paste',?,?)""",
                (code, block["id"], seq, miner_id, p.verdict, op_id, now_iso()),
            )
            inserted += 1
        if conflict_seqs:
            # 抛出异常触发 run_write 回滚，保证整批不留部分写入。
            raise ValidationError(
                "整批退回：同号回执与已登记内容冲突（矿工编号或校验结果不一致），"
                f"涉及份额序号 {', '.join(map(str, conflict_seqs))}"
            )

        changes = reconcile(conn, code, op_id)
        preview = split_preview(conn, code, block, int(get_state(conn, code)["window_n"]))
        status_text = (
            f"窗口内回执已齐备（有效 {preview['receipt_valid_count']} 份"
            + (f"、作废 {preview['receipt_void_count']} 份" if preview["receipt_void_count"] else "")
            + "），本块可参与分账"
            if preview["receipt_complete"]
            else f"窗口 {preview['window_start']}..{preview['window_end']} 仍缺号 "
                 f"{preview['receipt_missing_text']}，补齐前暂缓分账"
        )
        return {
            "rejected": False,
            "block_id": block["id"],
            "block_label": block["label"],
            "inserted": inserted,
            "duplicates": duplicates,
            "receipt_complete": preview["receipt_complete"],
            "missing_text": preview["receipt_missing_text"],
            "window_start": preview["window_start"],
            "window_end": preview["window_end"],
            "no_valid_shares": preview["no_valid_shares"],
            "changes": changes,
            "message": (
                f"区块 {block['label']}：新登记回执 {inserted} 条，原样重送 {duplicates} 条；"
                + ("回执齐备但窗口内无有效份额，标明无份额可分；"
                   if preview["no_valid_shares"] else status_text + "；")
                + "回执与分账已一并生效"
            ),
        }

    # 操作日志只留摘要，不把整段回执文本写进 ops.payload。
    line_count = len([ln for ln in (text or "").splitlines() if ln.strip()])
    return run_write(
        db_path, code, "submit_receipts",
        {"block_id": block_id, "block_label": block_label, "lines": line_count}, handle,
    )


def _pay_one(conn, code: str, op_id: int, miner) -> dict:
    bal = miner_balance(conn, code, miner["id"])
    ts = now_iso()
    if bal > 0:
        cur = conn.execute(
            """INSERT INTO payments(scenario_code, op_id, miner_id, requested_sats,
                                    paid_sats, status, reason, balance_before, created_at)
               VALUES(?,?,?,?,?, 'paid', '', ?, ?)""",
            (code, op_id, miner["id"], bal, bal, bal, ts),
        )
        conn.execute(
            """INSERT INTO journal(scenario_code, op_id, miner_id, kind, sats,
                                   block_id, detail, created_at)
               VALUES(?,?,?, 'payment', ?, NULL, '模拟付清当前正余额', ?)""",
            (code, op_id, miner["id"], -bal, ts),
        )
        return {
            "rejected": False, "miner_no": miner["miner_no"], "name": miner["name"],
            "paid_sats": bal, "balance_before": bal, "payment_id": cur.lastrowid,
            "message": f"已向 {miner['name']}（编号 {miner['miner_no']}）付清 {bal} 聪",
        }

    reason = f"当前余额 {bal} 聪 ≤ 0，拒绝付款"
    cur = conn.execute(
        """INSERT INTO payments(scenario_code, op_id, miner_id, requested_sats,
                                paid_sats, status, reason, balance_before, created_at)
           VALUES(?,?,?, 0, 0, 'rejected', ?, ?, ?)""",
        (code, op_id, miner["id"], reason, bal, ts),
    )
    return {
        "rejected": True, "miner_no": miner["miner_no"], "name": miner["name"],
        "paid_sats": 0, "balance": bal, "balance_before": bal,
        "payment_id": cur.lastrowid, "reason": reason,
        "message": f"付款被拒绝：{miner['name']}（编号 {miner['miner_no']}）{reason}",
    }


def cmd_pay_miner(db_path, code: str, miner_no) -> dict:
    try:
        miner_no = int(miner_no)
    except (TypeError, ValueError):
        raise ValidationError("miner_no 必须是整数编号")

    def handle(conn, op_id):
        miner = conn.execute(
            "SELECT * FROM miners WHERE scenario_code=? AND miner_no=?",
            (code, miner_no),
        ).fetchone()
        if miner is None:
            raise ValidationError(f"矿工编号 {miner_no} 不存在")
        return _pay_one(conn, code, op_id, miner)

    return run_write(db_path, code, "pay", {"miner_no": miner_no}, handle)


def cmd_pay_all(db_path, code: str) -> dict:
    def handle(conn, op_id):
        miners = get_miners(conn, code)
        paid = []
        total = 0
        for m in miners:
            bal = miner_balance(conn, code, m["id"])
            if bal > 0:
                r = _pay_one(conn, code, op_id, m)
                paid.append(r)
                total += r["paid_sats"]
        if not paid:
            return {
                "rejected": True, "paid_count": 0, "paid_sats": 0,
                "message": "所有矿工当前余额均 ≤ 0，没有可付清的正余额，操作被拒绝",
            }
        return {
            "rejected": False, "paid_count": len(paid), "paid_sats": total,
            "payments": paid,
            "message": f"已向 {len(paid)} 名矿工付清正余额，合计 {total} 聪",
        }

    return run_write(db_path, code, "pay_all", {}, handle)


def cmd_reset(db_path, code: str) -> dict:
    if code not in SCENARIO_BY_CODE:
        raise NotFoundError(f"未知样例场景: {code}")
    spec = SCENARIO_BY_CODE[code]
    with _write_lock:
        conn = connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            delete_dynamic_data(conn, code)
            load_static_data(conn, spec)
            cur = conn.execute(
                """INSERT INTO ops(scenario_code, kind, payload, status, message, created_at)
                   VALUES(?, 'reset', '{}', 'applied', '重置为初始合成数据', ?)""",
                (code, now_iso()),
            )
            op_id = cur.lastrowid
            changes = reconcile(conn, code, op_id)
            conn.commit()
            return {"op_id": op_id, "message": "场景已重置", "changes": changes}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# --------------------------------------------------------------------------- #
# 查询模型
# --------------------------------------------------------------------------- #
def list_scenarios(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM scenarios ORDER BY sort_order, code"
    ).fetchall()
    return [dict(r) for r in rows]


def build_snapshot(conn, code: str) -> dict:
    # 整个快照放在同一个只读事务里，保证并发写入期间页面各块数据来自同一时间点。
    conn.execute("BEGIN")
    try:
        return _build_snapshot_locked(conn, code)
    finally:
        conn.execute("COMMIT")


def _build_snapshot_locked(conn, code: str) -> dict:
    sc = conn.execute("SELECT * FROM scenarios WHERE code=?", (code,)).fetchone()
    if sc is None:
        raise NotFoundError(f"未知样例场景: {code}")
    scenario = dict(sc)
    state = get_state(conn, code)
    state_d = dict(state)

    tip = conn.execute("SELECT label, height FROM blocks WHERE id=?",
                       (state["tip_block_id"],)).fetchone()
    state_d["tip_label"] = tip["label"] if tip else None
    state_d["tip_height"] = tip["height"] if tip else None

    k = int(state["conf_k"])
    n = int(state["window_n"])

    block_rows = conn.execute(
        "SELECT * FROM blocks WHERE scenario_code=? ORDER BY height, id", (code,)
    ).fetchall()
    block_map = {b["id"]: dict(b) for b in block_rows}
    chain_ids, _ordered, tip_height = canonical_chain(block_map, state["tip_block_id"])

    miners = get_miners(conn, code)
    share_rows = get_share_rows(conn, code)

    settlements = conn.execute(
        "SELECT * FROM block_settlements WHERE scenario_code=?", (code,)
    ).fetchall()
    sett_by_block: dict[int, list] = {}
    for s in settlements:
        sett_by_block.setdefault(s["block_id"], []).append(dict(s))

    blocks = []
    previews_by_block: dict[int, dict] = {}
    maturity: dict[int, dict] = {}
    for b in block_rows:
        bd = dict(b)
        if b["id"] in chain_ids:
            conf = confirmations(tip_height, b["height"])
            bd["on_chain"] = True
            bd["confirmations"] = conf
            bd["mature"] = conf >= k
        else:
            bd["on_chain"] = False
            bd["confirmations"] = None
            bd["mature"] = False
        maturity[b["id"]] = {
            "on_chain": bd["on_chain"],
            "confirmations": bd["confirmations"],
            "mature": bd["mature"],
        }

        b_setts = sett_by_block.get(b["id"], [])
        active_setts = [s for s in b_setts if s["status"] == "active"]
        bd["settlement_status"] = (
            "active" if active_setts else ("reversed" if b_setts else "none")
        )
        bd["settlements"] = b_setts

        if int(b["reward_sats"]) > 0:
            receipts = get_block_receipts(conn, code, b["id"])
            preview = split_preview(conn, code, b, n, miners=miners, receipts=receipts)
            previews_by_block[b["id"]] = preview
            bd["preview"] = preview
            bd["receipts"] = [dict(r) for r in receipts]
            # 入账闸门综合状态，供页面/API 直接取用。
            if not preview["receipt_complete"]:
                bd["receipt_status"] = "pending"          # 窗口内缺号，暂缓分账
            elif preview["no_valid_shares"]:
                bd["receipt_status"] = "no_valid_shares"  # 齐备但全作废
            else:
                bd["receipt_status"] = "complete"
        else:
            bd["preview"] = None
            bd["receipts"] = []
            bd["receipt_status"] = "n/a"
        blocks.append(bd)

    # 构造递归树
    node_by_id = {}
    for bd in blocks:
        node = dict(bd)
        node["children"] = []
        node_by_id[bd["id"]] = node
    tree_roots = []
    for bd in blocks:
        node = node_by_id[bd["id"]]
        pid = bd["parent_id"]
        if pid and pid in node_by_id:
            node_by_id[pid]["children"].append(node)
        else:
            tree_roots.append(node)

    # 矿工余额
    miner_cards = []
    invariant_ok = True
    for m in miners:
        mid = m["id"]
        bal = miner_balance(conn, code, mid)
        paid_total = int(conn.execute(
            "SELECT COALESCE(SUM(paid_sats),0) AS s FROM payments "
            "WHERE scenario_code=? AND miner_id=? AND status='paid'",
            (code, mid),
        ).fetchone()["s"])
        active_gross = int(conn.execute(
            "SELECT COALESCE(SUM(amount_sats),0) AS s FROM block_settlements "
            "WHERE scenario_code=? AND miner_id=? AND status='active'",
            (code, mid),
        ).fetchone()["s"])
        check = active_gross - paid_total
        if check != bal:
            invariant_ok = False
        miner_cards.append({
            "miner_id": mid,
            "miner_no": m["miner_no"],
            "name": m["name"],
            "balance": bal,
            "claimable": max(bal, 0),
            "overpaid": max(-bal, 0),
            "paid_total": paid_total,
            "active_gross": active_gross,
            "invariant_match": check == bal,
        })

    totals = {
        "balance": sum(x["balance"] for x in miner_cards),
        "claimable": sum(x["claimable"] for x in miner_cards),
        "overpaid": sum(x["overpaid"] for x in miner_cards),
        "paid": sum(x["paid_total"] for x in miner_cards),
        "active_gross": sum(x["active_gross"] for x in miner_cards),
    }

    payments = [dict(r) for r in conn.execute(
        """SELECT p.*, m.miner_no AS miner_no, m.name AS miner_name
           FROM payments p JOIN miners m ON m.id = p.miner_id
           WHERE p.scenario_code=? ORDER BY p.id DESC""",
        (code,),
    ).fetchall()]

    journal = [dict(r) for r in conn.execute(
        """SELECT j.*, m.miner_no AS miner_no, m.name AS miner_name,
                  b.label AS block_label
           FROM journal j
           JOIN miners m ON m.id = j.miner_id
           LEFT JOIN blocks b ON b.id = j.block_id
           WHERE j.scenario_code=? ORDER BY j.id DESC""",
        (code,),
    ).fetchall()]

    ops = [dict(r) for r in conn.execute(
        "SELECT * FROM ops WHERE scenario_code=? ORDER BY id DESC LIMIT 200",
        (code,),
    ).fetchall()]

    shares_view = []
    for sr in share_rows:
        shares_view.append({"seq": sr["seq"], "miner_no": sr["miner_no"],
                            "miner_id": sr["miner_id"]})

    return {
        "scenario": scenario,
        "state": state_d,
        "k": k,
        "n": n,
        "tip_height": tip_height,
        "chain_ids": sorted(chain_ids),
        "mature_block_ids": sorted(
            i for i, v in maturity.items()
            if v["mature"] and int(block_map[i]["reward_sats"]) > 0
        ),
        "maturity": {str(i): v for i, v in maturity.items()},
        "blocks": blocks,
        "tree": tree_roots,
        "miners": miner_cards,
        "shares": shares_view,
        "payments": payments,
        "journal": journal,
        "ops": ops,
        "totals": totals,
        "invariant_ok": invariant_ok,
    }
