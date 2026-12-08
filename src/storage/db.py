"""SQLite storage for the live runner (writer) and the monitor page (reader).

- The runner writes, the monitor only reads (read_only=True connections).
- WAL mode lets both work at the same time.
- DB path: $RUNNER_DB if set, otherwise <project root>/logs/runner.db
  (the same folder as runner.log).
  Set RUNNER_DB to a different file for replay / tests.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from storage.models import Candle, Event, Heartbeat, Run, Signal, Trade

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    inst_id   TEXT    NOT NULL,
    bar       TEXT    NOT NULL,
    run_utc   TEXT    NOT NULL,
    close     REAL    NOT NULL,
    upper     REAL    NOT NULL,
    middle    REAL    NOT NULL,
    long_sma  REAL    NOT NULL,
    enter     INTEGER NOT NULL,
    exit      INTEGER NOT NULL,
    signal    TEXT    NOT NULL,
    UNIQUE (inst_id, bar)
);

CREATE TABLE IF NOT EXISTS candles (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    inst_id   TEXT NOT NULL,
    interval  TEXT NOT NULL,
    open_time TEXT NOT NULL,
    open      REAL,
    high      REAL,
    low       REAL,
    close     REAL NOT NULL,
    volume    REAL,
    saved_utc TEXT NOT NULL,
    UNIQUE (inst_id, interval, open_time)
);

CREATE TABLE IF NOT EXISTS params (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_utc  TEXT NOT NULL,
    finished_utc TEXT,
    inst_id      TEXT NOT NULL,
    mode         TEXT,
    bar          TEXT,
    signal       TEXT,
    position     TEXT,
    action       TEXT,
    status       TEXT NOT NULL DEFAULT 'running',
    error        TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_utc);

CREATE TABLE IF NOT EXISTS trades (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    time_utc     TEXT    NOT NULL,
    env          TEXT    NOT NULL,
    inst_id      TEXT    NOT NULL,
    signal_bar   TEXT    NOT NULL,
    signal_close REAL,
    side         TEXT    NOT NULL,
    attempt      INTEGER NOT NULL,
    sz           REAL,
    sz_unit      TEXT,
    ord_id       TEXT,
    cl_ord_id    TEXT    NOT NULL UNIQUE,
    state        TEXT,
    filled_base  REAL    NOT NULL DEFAULT 0,
    avg_px       REAL    NOT NULL DEFAULT 0,
    fee          REAL    NOT NULL DEFAULT 0,
    fee_ccy      TEXT
);
CREATE INDEX IF NOT EXISTS idx_trades_time ON trades(time_utc);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    level   TEXT NOT NULL,
    logger  TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS heartbeat (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    alive_utc   TEXT NOT NULL,
    started_utc TEXT NOT NULL,
    inst_id     TEXT,
    mode        TEXT
);
"""

_log = logging.getLogger("storage")
_ready: set[str] = set()   # DB files whose schema has been created in this process


# ------------------------------------------------------------- connection

def db_path() -> Path:
    env = os.getenv("RUNNER_DB")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "logging" / "runner.db"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db() -> None:
    """Create the DB file and tables if missing (safe to call repeatedly)."""
    _ensure_schema(db_path())


def _ensure_schema(path: Path) -> None:
    key = str(path)
    if key in _ready:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        con.commit()
    finally:
        con.close()
    _ready.add(key)


@contextmanager
def connect(read_only: bool = False) -> Iterator[sqlite3.Connection]:
    path = db_path()
    _ensure_schema(path)
    if read_only:
        con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    else:
        con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        yield con
        if not read_only:
            con.commit()
    except Exception:
        if not read_only:
            con.rollback()
        raise
    finally:
        con.close()


def safe(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call a db function; on failure log and return None.

    Monitoring must never stop the strategy: if the disk is full or the DB is
    locked, the runner should still be able to place a sell order.
    """
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        _log.error("DB call %s failed: %s", getattr(fn, "__name__", fn), e)
        return None


# ------------------------------------------------------------- writers

def _insert(con: sqlite3.Connection, table: str, obj: Any,
            conflict: tuple[str, ...] | None = None) -> int | None:
    d = asdict(obj)
    d.pop("id", None)
    cols = ", ".join(d)
    placeholders = ", ".join(f":{k}" for k in d)
    sql = f"INSERT INTO {table} ({cols}) VALUES ({placeholders})"
    if conflict:
        updates = ", ".join(f"{k}=excluded.{k}" for k in d if k not in conflict)
        sql += f" ON CONFLICT({', '.join(conflict)}) DO UPDATE SET {updates}"
    return con.execute(sql, d).lastrowid


def insert_signal(sig: Signal) -> None:
    """One row per (inst_id, bar); re-evaluating the same bar updates it."""
    with connect() as con:
        _insert(con, "signals", sig, conflict=("inst_id", "bar"))


def insert_signals_if_missing(sigs: list[Signal]) -> int:
    """Backfill history for the chart: add bars not stored yet, never touch existing rows."""
    if not sigs:
        return 0
    rows = [asdict(s) for s in sigs]
    for r in rows:
        r.pop("id", None)
    cols = ", ".join(rows[0])
    placeholders = ", ".join(f":{k}" for k in rows[0])
    sql = (f"INSERT INTO signals ({cols}) VALUES ({placeholders}) "
           f"ON CONFLICT(inst_id, bar) DO NOTHING")
    with connect() as con:
        return con.executemany(sql, rows).rowcount


def insert_candles_if_missing(candles: list[Candle]) -> int:
    """Store bars that aren't in the DB yet; existing bars are never touched.
    Returns how many rows were added."""
    if not candles:
        return 0
    rows = [asdict(c) for c in candles]
    for r in rows:
        r.pop("id", None)
    cols = ", ".join(rows[0])
    placeholders = ", ".join(f":{k}" for k in rows[0])
    sql = (f"INSERT INTO candles ({cols}) VALUES ({placeholders}) "
           f"ON CONFLICT(inst_id, interval, open_time) DO NOTHING")
    with connect() as con:
        before = con.total_changes
        con.executemany(sql, rows)
        return con.total_changes - before


def set_params(params: dict[str, Any]) -> None:
    """Publish the settings the runner is using, so the viewer shows what really runs."""
    now = _now()
    with connect() as con:
        con.executemany(
            "INSERT INTO params (key, value, updated_utc) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_utc = excluded.updated_utc",
            [(k, str(v), now) for k, v in params.items()],
        )


def insert_trade(trade: Trade) -> None:
    with connect() as con:
        _insert(con, "trades", trade, conflict=("cl_ord_id",))


def start_run(run: Run) -> int:
    with connect() as con:
        return int(_insert(con, "runs", run))


_RUN_FIELDS = {"mode", "bar", "signal", "position", "action", "status", "error", "finished_utc"}


def update_run(run_id: int, **fields: Any) -> None:
    bad = set(fields) - _RUN_FIELDS
    if bad:
        raise ValueError(f"unknown run fields: {sorted(bad)}")
    if not fields:
        return
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as con:
        con.execute(f"UPDATE runs SET {sets} WHERE id = :_id", {**fields, "_id": run_id})


def finish_run(run_id: int, status: str, finished_utc: str, error: str | None = None) -> None:
    update_run(run_id, status=status, finished_utc=finished_utc, error=error)


def add_event(level: str, logger: str, message: str, ts: str | None = None) -> None:
    with connect() as con:
        _insert(con, "events", Event(ts=ts or _now(), level=level, logger=logger, message=message))


def beat(inst_id: str | None = None, mode: str | None = None, started: bool = False) -> None:
    """Touch the heartbeat row. started=True also resets started_utc (process start)."""
    with connect() as con:
        con.execute(
            """
            INSERT INTO heartbeat (id, alive_utc, started_utc, inst_id, mode)
            VALUES (1, :now, :now, :inst_id, :mode)
            ON CONFLICT(id) DO UPDATE SET
                alive_utc   = excluded.alive_utc,
                started_utc = CASE WHEN :started THEN excluded.started_utc
                                   ELSE heartbeat.started_utc END,
                inst_id     = COALESCE(excluded.inst_id, heartbeat.inst_id),
                mode        = COALESCE(excluded.mode, heartbeat.mode)
            """,
            {"now": _now(), "inst_id": inst_id, "mode": mode, "started": int(started)},
        )


# ------------------------------------------------------------- readers

def _select(model: Any, sql: str, args: tuple = ()) -> list[Any]:
    with connect(read_only=True) as con:
        return [model.from_row(r) for r in con.execute(sql, args)]


def latest_signals(limit: int = 100) -> list[Signal]:
    return _select(Signal, "SELECT * FROM signals ORDER BY bar DESC LIMIT ?", (limit,))


def last_signal(inst_id: str | None = None) -> Signal | None:
    if inst_id:
        rows = _select(Signal, "SELECT * FROM signals WHERE inst_id = ? ORDER BY bar DESC LIMIT 1",
                       (inst_id,))
    else:
        rows = latest_signals(1)
    return rows[0] if rows else None


def get_params() -> dict[str, str]:
    with connect(read_only=True) as con:
        return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM params")}


def count_candles(inst_id: str, interval: str) -> int:
    with connect(read_only=True) as con:
        return con.execute("SELECT COUNT(*) FROM candles WHERE inst_id = ? AND interval = ?",
                           (inst_id, interval)).fetchone()[0]


def latest_candles(inst_id: str, interval: str, limit: int = 500) -> list[Candle]:
    return _select(Candle, "SELECT * FROM candles WHERE inst_id = ? AND interval = ? "
                           "ORDER BY open_time DESC LIMIT ?", (inst_id, interval, limit))


def latest_runs(limit: int = 50) -> list[Run]:
    return _select(Run, "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))


def last_run() -> Run | None:
    rows = latest_runs(1)
    return rows[0] if rows else None


def latest_trades(limit: int = 100) -> list[Trade]:
    return _select(Trade, "SELECT * FROM trades ORDER BY time_utc DESC, id DESC LIMIT ?", (limit,))


def recent_events(limit: int = 100, level: str | None = None) -> list[Event]:
    if level:
        return _select(Event, "SELECT * FROM events WHERE level = ? ORDER BY id DESC LIMIT ?",
                       (level, limit))
    return _select(Event, "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))


def get_heartbeat() -> Heartbeat | None:
    rows = _select(Heartbeat, "SELECT * FROM heartbeat WHERE id = 1")
    return rows[0] if rows else None


def heartbeat_age_s() -> float | None:
    """Seconds since the runner last reported alive (None if it never has)."""
    hb = get_heartbeat()
    if hb is None:
        return None
    return (datetime.now(timezone.utc) - datetime.fromisoformat(hb.alive_utc)).total_seconds()


# ------------------------------------------------------------- logging

class SQLiteLogHandler(logging.Handler):
    """Copies WARNING+ log records (with tracebacks) into the events table."""

    def __init__(self, level: int = logging.WARNING) -> None:
        super().__init__(level)
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            ts = datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="seconds")
            add_event(record.levelname, record.name, self.format(record), ts=ts)
        except Exception:
            self.handleError(record)
