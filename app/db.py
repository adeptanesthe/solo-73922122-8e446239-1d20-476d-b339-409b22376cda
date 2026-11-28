"""SQLite 连接与账本结构。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS scenarios (
    code              TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    subtitle          TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    default_k         INTEGER NOT NULL,
    default_n         INTEGER NOT NULL,
    default_tip_label TEXT NOT NULL,
    sort_order        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS miners (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL REFERENCES scenarios(code) ON DELETE CASCADE,
    miner_no      INTEGER NOT NULL,
    name          TEXT NOT NULL,
    UNIQUE(scenario_code, miner_no)
);

CREATE TABLE IF NOT EXISTS shares (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL,
    seq           INTEGER NOT NULL,
    miner_id      INTEGER NOT NULL REFERENCES miners(id),
    UNIQUE(scenario_code, seq)
);
CREATE INDEX IF NOT EXISTS idx_shares_miner ON shares(miner_id);

-- 矿池断线后补到的份额校验回执：每个 (奖励块, 份额序号) 至多一条。
-- verdict='valid' 为有效份额、'void' 为作废（作废算已有回执，但不计权重）。
-- 同号回执原样重送只登记一次；同号内容冲突由引擎在事务内整批退回。
CREATE TABLE IF NOT EXISTS receipts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL,
    block_id      INTEGER NOT NULL REFERENCES blocks(id),
    seq           INTEGER NOT NULL,
    miner_id      INTEGER NOT NULL REFERENCES miners(id),
    verdict       TEXT NOT NULL CHECK (verdict IN ('valid', 'void')),
    source        TEXT NOT NULL DEFAULT 'paste',  -- seed（播种）/ paste（粘贴补录）
    created_op_id INTEGER REFERENCES ops(id),
    created_at    TEXT NOT NULL,
    UNIQUE(scenario_code, block_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_receipts_block ON receipts(scenario_code, block_id, seq);

CREATE TABLE IF NOT EXISTS blocks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL,
    label         TEXT NOT NULL,
    parent_id     INTEGER REFERENCES blocks(id),
    height        INTEGER NOT NULL,
    reward_sats   INTEGER NOT NULL DEFAULT 0 CHECK (reward_sats >= 0),
    cutoff        INTEGER,
    note          TEXT NOT NULL DEFAULT '',
    UNIQUE(scenario_code, label)
);
CREATE INDEX IF NOT EXISTS idx_blocks_scenario ON blocks(scenario_code);

CREATE TABLE IF NOT EXISTS state (
    scenario_code TEXT PRIMARY KEY REFERENCES scenarios(code) ON DELETE CASCADE,
    tip_block_id INTEGER REFERENCES blocks(id),
    conf_k        INTEGER NOT NULL,
    window_n      INTEGER NOT NULL,
    updated_at    TEXT NOT NULL
);

-- 所有写操作的全局先后顺序（自增 id 即串行次序）。
CREATE TABLE IF NOT EXISTS ops (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL,
    kind          TEXT NOT NULL,
    payload       TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'applied',  -- applied / rejected
    message       TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ops_scenario ON ops(scenario_code, id);

-- 会计流水：amount 带符号。reward 为正，clawback / payment 为负。
CREATE TABLE IF NOT EXISTS journal (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code TEXT NOT NULL,
    op_id         INTEGER REFERENCES ops(id),
    miner_id      INTEGER NOT NULL REFERENCES miners(id),
    kind          TEXT NOT NULL CHECK (kind IN ('reward', 'clawback', 'payment')),
    sats          INTEGER NOT NULL,
    block_id      INTEGER REFERENCES blocks(id),
    detail        TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_scenario ON journal(scenario_code, id);
CREATE INDEX IF NOT EXISTS idx_journal_miner ON journal(scenario_code, miner_id);

-- 每个 (奖励块, 矿工) 的规范分成及其生命周期，保证重复切链不重复入账。
CREATE TABLE IF NOT EXISTS block_settlements (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code      TEXT NOT NULL,
    block_id           INTEGER NOT NULL REFERENCES blocks(id),
    miner_id           INTEGER NOT NULL REFERENCES miners(id),
    amount_sats        INTEGER NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('active', 'reversed')),
    credit_journal_id  INTEGER,
    reverse_journal_id INTEGER,
    updated_op_id      INTEGER,
    UNIQUE(scenario_code, block_id, miner_id)
);
CREATE INDEX IF NOT EXISTS idx_settlements_lookup
    ON block_settlements(scenario_code, status);

-- 付款流水：成功付款与被拒绝的付款尝试都记录，status 区分。
CREATE TABLE IF NOT EXISTS payments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_code    TEXT NOT NULL,
    op_id            INTEGER REFERENCES ops(id),
    miner_id         INTEGER NOT NULL REFERENCES miners(id),
    requested_sats   INTEGER NOT NULL,
    paid_sats        INTEGER NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('paid', 'rejected')),
    reason           TEXT NOT NULL DEFAULT '',
    balance_before   INTEGER NOT NULL,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payments_scenario ON payments(scenario_code, id);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    # WAL 让读写不互相阻塞；写事务仍由 BEGIN IMMEDIATE 串行化。
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.DatabaseError:
        pass
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
