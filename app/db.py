"""SQLite 持久化：称重记录、配载表、出车单。

数据库路径由环境变量 ``DB_PATH`` 覆盖（Docker Compose 中指向挂载卷
``/app/data/stowage.db``）；默认放在仓库根目录 ``data/stowage.db``。
每个操作使用独立连接（FastAPI 同步路由在线程池中执行），写事务用
``with conn:`` 提交，配合进程内写锁避免并发写冲突。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "stowage.db"

_write_lock = threading.RLock()


def db_path() -> Path:
    return Path(os.environ.get("DB_PATH", str(DEFAULT_DB_PATH)))


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS weighings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    box_code    TEXT NOT NULL,
    weight_kg   REAL NOT NULL,
    source      TEXT NOT NULL DEFAULT 'manual',  -- plan_input | reweigh | manual
    plan_no     TEXT,
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_weighings_box ON weighings(box_code, id);

CREATE TABLE IF NOT EXISTS stowage_plans (
    plan_no          TEXT PRIMARY KEY,          -- 配载表号 PL-YYYYMMDD-HHMMSS-xxxx
    created_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    objective        TEXT NOT NULL,
    feasible         INTEGER NOT NULL,          -- 求解是否有可行方案
    status           TEXT NOT NULL DEFAULT 'valid', -- valid | invalid（复秤改重失效）
    invalid_reason   TEXT,
    request_json     TEXT NOT NULL,             -- 录入的完整请求
    result_json      TEXT NOT NULL,             -- 求解回包（箱位/挪箱/各段轴荷）
    box_codes_json   TEXT NOT NULL,              -- 本表涉及箱号
    weights_json     TEXT NOT NULL,             -- 建表时各箱重量快照
    moved_count      INTEGER NOT NULL DEFAULT 0,
    worst_margin_kg  REAL,
    message          TEXT
);
CREATE INDEX IF NOT EXISTS idx_plans_status ON stowage_plans(status, created_at);

CREATE TABLE IF NOT EXISTS dispatch_orders (
    order_no            TEXT PRIMARY KEY,       -- 出车单号 DC-YYYYMMDD-HHMMSS-xxxx
    plan_no             TEXT NOT NULL REFERENCES stowage_plans(plan_no),
    created_at          TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    status              TEXT NOT NULL DEFAULT 'issued', -- issued | invalid
    invalid_reason      TEXT,
    actual_loading_json TEXT NOT NULL,          -- 上报的实装箱位
    reporter            TEXT,
    snapshot_json       TEXT,                   -- 开单时关键轴荷/余量快照
    UNIQUE(plan_no)
);
CREATE INDEX IF NOT EXISTS idx_orders_plan ON dispatch_orders(plan_no);
CREATE INDEX IF NOT EXISTS idx_orders_status ON dispatch_orders(status);
"""


def init_db() -> None:
    """建表（幂等）。"""
    with _write_lock:
        conn = connect()
        try:
            conn.executescript(SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()
