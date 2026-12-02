"""SQLite 连接与建表。

金额/净值的存储单位（全部为整数，杜绝浮点误差）：
- 净值、调价额单位：0.01 分（即 0.0001 元），字段名 *_nav / adjustment，下称 micro
- 确认金额单位：分（0.01 元），字段名 amount_cents
- 原始总款留痕：raw_micros = 份额 × 单位净值（micro），用于核对四舍五入
- 补差/待办金额单位同样为分：基金收款记正、付款记负，字段名 *_cents

版本化更正（基础净值录错后的重算）：
- pricing_versions：每个工作日每个版本一条，版本 1 为原确认，后续为重算版
- days.pricing_version 指向当前生效版本；status='recomputing' 表示新款待生效，
  整日新款一起生效后回到 confirmed，更正失败整体回滚、沿用上一版
- confirmations 按 (order_id, version) 留痕，原确认单（version=1）永久可查
- settlements：柜台历次办款流水；待办 = 重算款 − 原确认款 − 历次已办补差
"""
import os
import sqlite3

DEFAULT_DB_PATH = os.environ.get("SWING_DB_PATH", "/data/swing.db")

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS days (
    day_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    day_date         TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL CHECK (status IN ('open', 'closed', 'confirmed', 'recomputing')),
    base_nav         INTEGER,           -- 基础净值，单位 0.01 分
    adjustment       INTEGER,           -- 每份调价额，单位 0.01 分
    threshold        INTEGER,           -- 净份额门槛，正整数
    final_nav        INTEGER,           -- 出单统一净值，单位 0.01 分
    swing_direction  TEXT,              -- 'up' / 'down' / NULL(未达门槛)
    net_sub_shares   INTEGER,           -- 净申购份额（可为负），出单时落账
    pricing_version  INTEGER NOT NULL DEFAULT 1, -- 当前生效的定价版本
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no    TEXT NOT NULL UNIQUE,   -- 数字单号，全局唯一
    day_id      INTEGER NOT NULL REFERENCES days(day_id),
    kind        TEXT NOT NULL CHECK (kind IN ('sub', 'red')),
    shares      INTEGER NOT NULL CHECK (shares > 0),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pricing_versions (
    version        INTEGER NOT NULL,          -- 1=原确认，2..=重算版
    day_id         INTEGER NOT NULL REFERENCES days(day_id),
    base_nav       INTEGER NOT NULL,
    adjustment     INTEGER NOT NULL,
    threshold      INTEGER NOT NULL,
    final_nav      INTEGER NOT NULL,
    swing_direction TEXT,
    net_sub_shares INTEGER NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('active', 'pending', 'superseded')),
    created_at     TEXT NOT NULL,
    activated_at   TEXT,
    PRIMARY KEY (day_id, version)
);

CREATE TABLE IF NOT EXISTS confirmations (
    order_id       INTEGER NOT NULL REFERENCES orders(order_id),
    day_id         INTEGER NOT NULL REFERENCES days(day_id),
    version        INTEGER NOT NULL,
    final_nav      INTEGER NOT NULL,
    amount_cents   INTEGER NOT NULL,
    raw_micros     INTEGER NOT NULL,    -- 份额×净值（0.01 分），留痕
    confirmed_at   TEXT NOT NULL,
    PRIMARY KEY (order_id, version)
);

CREATE TABLE IF NOT EXISTS settlements (
    settlement_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no       TEXT NOT NULL,       -- 数字单号，受理时快照
    day_id         INTEGER NOT NULL REFERENCES days(day_id),
    amount_cents   INTEGER NOT NULL,     -- 带符号：收款为正、付款为负
    due_before_cents INTEGER NOT NULL,   -- 办理前待办（留痕）
    due_after_cents  INTEGER NOT NULL,   -- 办理后待办（留痕）
    pricing_version INTEGER NOT NULL,    -- 办理时的生效版本
    note           TEXT NOT NULL,
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_day ON orders(day_id);
CREATE INDEX IF NOT EXISTS idx_conf_day_ver ON confirmations(day_id, version);
CREATE INDEX IF NOT EXISTS idx_settle_order ON settlements(order_no);
CREATE INDEX IF NOT EXISTS idx_pv_day ON pricing_versions(day_id);
"""

# 旧库（v1，无版本表）迁移用：重建 days（放开 status CHECK 以容纳 recomputing）。
_MIGRATE_DAYS = """
CREATE TABLE days_new (
    day_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    day_date         TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL CHECK (status IN ('open', 'closed', 'confirmed', 'recomputing')),
    base_nav         INTEGER,
    adjustment       INTEGER,
    threshold        INTEGER,
    final_nav        INTEGER,
    swing_direction  TEXT,
    net_sub_shares   INTEGER,
    pricing_version  INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL
);
INSERT INTO days_new
    (day_id, day_date, status, base_nav, adjustment, threshold, final_nav,
     swing_direction, net_sub_shares, pricing_version, created_at)
SELECT day_id, day_date, status, base_nav, adjustment, threshold, final_nav,
       swing_direction, net_sub_shares, 1, created_at FROM days;
DROP TABLE days;
ALTER TABLE days_new RENAME TO days;
"""

# 旧库（v1，无版本表）迁移用：重建 confirmations 主键。
_MIGRATE_CONFIRMATIONS = """
CREATE TABLE confirmations_new (
    order_id       INTEGER NOT NULL REFERENCES orders(order_id),
    day_id         INTEGER NOT NULL REFERENCES days(day_id),
    version        INTEGER NOT NULL,
    final_nav      INTEGER NOT NULL,
    amount_cents   INTEGER NOT NULL,
    raw_micros     INTEGER NOT NULL,
    confirmed_at   TEXT NOT NULL,
    PRIMARY KEY (order_id, version)
);
INSERT INTO confirmations_new
    (order_id, day_id, version, final_nav, amount_cents, raw_micros, confirmed_at)
SELECT order_id, day_id, 1, final_nav, amount_cents, raw_micros, confirmed_at
FROM confirmations;
DROP TABLE confirmations;
ALTER TABLE confirmations_new RENAME TO confirmations;
"""


def connect(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _column_names(conn: sqlite3.Connection, table: str) -> set:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def migrate(conn: sqlite3.Connection) -> None:
    """把无版本化的旧 SQLite 账升级到版本化结构，原数据原样保留。

    - 新库：各表由 SCHEMA 直接创建，无需迁移
    - 旧库：days 补 pricing_version；confirmations 重建主键并补 version=1；
      已出单日回填一条 active 的版本 1；未出单日不建版本
    迁移幂等，已升级过的库检测到新表/新列即跳过。
    """
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "pricing_versions" not in tables:
        # 1) 先重建 days：旧表 status CHECK 不含 recomputing，且需补 pricing_version
        days_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='days'"
        ).fetchone()["sql"]
        if "recomputing" not in days_sql:
            conn.executescript(_MIGRATE_DAYS)
        elif "pricing_version" not in _column_names(conn, "days"):
            conn.execute(
                "ALTER TABLE days ADD COLUMN pricing_version INTEGER NOT NULL DEFAULT 1")

        # 2) 建版本表与补差表
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS pricing_versions ("
            "version INTEGER NOT NULL, day_id INTEGER NOT NULL REFERENCES days(day_id), "
            "base_nav INTEGER NOT NULL, adjustment INTEGER NOT NULL, threshold INTEGER NOT NULL, "
            "final_nav INTEGER NOT NULL, swing_direction TEXT, net_sub_shares INTEGER NOT NULL, "
            "status TEXT NOT NULL CHECK (status IN ('active','pending','superseded')), "
            "created_at TEXT NOT NULL, activated_at TEXT, PRIMARY KEY (day_id, version));"
            "CREATE TABLE IF NOT EXISTS settlements ("
            "settlement_id INTEGER PRIMARY KEY AUTOINCREMENT, order_no TEXT NOT NULL, "
            "day_id INTEGER NOT NULL REFERENCES days(day_id), amount_cents INTEGER NOT NULL, "
            "due_before_cents INTEGER NOT NULL, due_after_cents INTEGER NOT NULL, "
            "pricing_version INTEGER NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_settle_order ON settlements(order_no);"
            "CREATE INDEX IF NOT EXISTS idx_pv_day ON pricing_versions(day_id);")

        # 3) 旧 confirmations 主键是单列 order_id，重建为 (order_id, version) 复合主键
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='confirmations'"
        ).fetchone()["sql"]
        if "PRIMARY KEY (order_id, version)" not in sql:
            conn.executescript(_MIGRATE_CONFIRMATIONS)

        # 4) 已出单日回填版本 1
        for d in conn.execute(
                "SELECT * FROM days WHERE status='confirmed'").fetchall():
            exists = conn.execute(
                "SELECT 1 FROM pricing_versions WHERE day_id=? AND version=1",
                (d["day_id"],)).fetchone()
            if exists is None:
                conn.execute(
                    "INSERT INTO pricing_versions(version, day_id, base_nav, adjustment, "
                    "threshold, final_nav, swing_direction, net_sub_shares, status, "
                    "created_at, activated_at) VALUES (1, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
                    (d["day_id"], d["base_nav"], d["adjustment"], d["threshold"],
                     d["final_nav"], d["swing_direction"], d["net_sub_shares"],
                     d["created_at"], d["created_at"]))
        conn.commit()


def init_db(conn: sqlite3.Connection) -> None:
    """建表并把旧版无版本化的 SQLite 账升级到当前结构（幂等）。

    新库：直接执行全量 SCHEMA。
    旧库：先 migrate 完成表结构升级（含 confirmations 复合主键重建），
    再执行全量 SCHEMA 补齐索引等缺失对象（全部 IF NOT EXISTS）。
    """
    has_days = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='days'").fetchone()
    if has_days is None:
        conn.executescript(SCHEMA)
        conn.commit()
        return
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "pricing_versions" not in tables:
        migrate(conn)
    conn.executescript(SCHEMA)
    conn.commit()
