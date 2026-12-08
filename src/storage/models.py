"""Data models for the SQLite storage layer.

One dataclass per table. Timestamps are ISO-8601 UTC strings, booleans are
stored as 0/1 in SQLite, and every model can be built from a sqlite3.Row.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Any, TypeVar

M = TypeVar("M", bound="Model")


class Model:
    """Mixin: build from a DB row, dump to a dict (for JSON / the monitor page)."""

    @classmethod
    def from_row(cls: type[M], row: Any) -> M:
        names = {f.name for f in fields(cls)}  # type: ignore[arg-type]
        return cls(**{k: row[k] for k in row.keys() if k in names})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)  # type: ignore[call-overload]


@dataclass
class Signal(Model):
    """Indicator snapshot for one closed bar. One row per (inst_id, bar)."""
    inst_id: str
    bar: str              # ISO open time of the closed 4h bar
    run_utc: str          # when the runner evaluated it
    close: float
    upper: float          # Bollinger upper band
    middle: float         # Bollinger middle band (exit level)
    long_sma: float
    enter: bool           # entry trigger fired on this bar
    exit: bool            # exit trigger fired on this bar
    signal: str           # LONG / FLAT (target position)
    id: int | None = None

    def __post_init__(self) -> None:
        self.enter = bool(self.enter)
        self.exit = bool(self.exit)


@dataclass
class Candle(Model):
    """One closed OHLCV bar. One row per (inst_id, interval, open_time)."""
    inst_id: str
    interval: str         # 4h
    open_time: str        # ISO UTC open time of the bar
    close: float
    saved_utc: str        # when the runner stored it
    open: float | None = None
    high: float | None = None
    low: float | None = None
    volume: float | None = None
    id: int | None = None


@dataclass
class Run(Model):
    """One call of run_once(): what it saw, what it did, how it ended."""
    started_utc: str
    inst_id: str
    mode: str | None = None          # DEMO / LIVE
    finished_utc: str | None = None
    bar: str | None = None
    signal: str | None = None        # LONG / FLAT wanted by the strategy
    position: str | None = None      # LONG / FLAT actually held on the exchange
    action: str | None = None        # none / buy / sell / skipped_pending
    status: str = "running"          # running / ok / stopped / stale / error ...
    error: str | None = None
    id: int | None = None


@dataclass
class Trade(Model):
    """One market-order attempt and its fill."""
    time_utc: str
    env: str                         # demo / live
    inst_id: str
    signal_bar: str
    side: str                        # buy / sell
    attempt: int
    cl_ord_id: str
    signal_close: float | None = None
    sz: float | None = None
    sz_unit: str | None = None
    ord_id: str | None = None
    state: str | None = None
    filled_base: float = 0.0
    avg_px: float = 0.0
    fee: float = 0.0                 # OKX: negative = cost
    fee_ccy: str | None = None
    id: int | None = None


@dataclass
class Event(Model):
    """WARNING/ERROR log line, so problems show up on the monitor page."""
    ts: str
    level: str
    logger: str
    message: str
    id: int | None = None


@dataclass
class Heartbeat(Model):
    """Single row (id=1), touched about once a minute while the loop is alive."""
    alive_utc: str
    started_utc: str
    inst_id: str | None = None
    mode: str | None = None
    id: int = 1
