from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path

import pandas as pd
import requests

from configure.config import settings
from datafetch.data_layer import download_okx_data
from indicators.calculate_indicator import bollinger_breakout_frame
from okxclient.okx_client import OKXClient, OKXError
from storage import db
from storage.models import Candle, Run, Signal, Trade

ROOT = Path(__file__).parent
LOG_DIR = db.db_path().parent 
STOP_FILE = ROOT / "STOP"

# Strategy (same as backtester.py)
INTERVAL = "4h"
BB_LENGTH = 20
BB_STD = 1.0
SMA_LONG = 200

# Execution (env-repo)
INST_ID = settings.INST_ID
TRADE_EUR = settings.TRADE_EUR
RUN_DELAY_S = settings.RUN_DELAY_S

STEP = timedelta(hours=4)
HEARTBEAT_S = 600          # how often the loop reports "alive" while waiting

LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "runner.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
        db.SQLiteLogHandler(),          # WARNING+ also go to the events table
    ],
)
log = logging.getLogger("runner")


# ------------------------------------------------------------- helpers

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


sleep = time.sleep


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).isoformat(timespec="seconds")


def round_down(value: float, step: str) -> Decimal:
    step_d = Decimal(step)
    return (Decimal(str(value)) / step_d).to_integral_value(ROUND_DOWN) * step_d


def pct(a: float, b: float) -> str:
    return f"{(a / b - 1) * 100:+.2f}%"


def log_strategy(frame: pd.DataFrame) -> None:
    """Explain the signal on the last closed bar (runner.log + signals table)."""
    last = frame.iloc[-1]
    bar = frame.index[-1]
    c, up, mid, sma = (float(last[k]) for k in ("close", "upper", "middle", "long_sma"))
    signal = "LONG" if last["target_position"] else "FLAT"
    yes = lambda b: "YES" if b else "no "

    entries = frame.index[frame["enter"]]
    exits = frame.index[frame["exit"]]
    last_entry = f"{entries[-1]:%Y-%m-%d %H:%M}" if len(entries) else "-"
    last_exit = f"{exits[-1]:%Y-%m-%d %H:%M}" if len(exits) else "-"

    log.info(f"STRATEGY bar {bar:%Y-%m-%d %H:%M} UTC  close={c:.2f}  "
             f"BB({BB_LENGTH},{BB_STD}) upper={up:.2f} middle={mid:.2f}  SMA{SMA_LONG}={sma:.2f}")
    log.info(f"  entry: close>upper {yes(c > up)} ({pct(c, up)})   "
             f"close>SMA{SMA_LONG} {yes(c > sma)} ({pct(c, sma)})")
    log.info(f"  exit:  close<middle {yes(c < mid)} ({pct(c, mid)})")
    if signal == "FLAT":
        trigger = max(up, sma)
        log.info(f"  -> FLAT. Entry needs a 4h close above {trigger:.2f} ({pct(trigger, c)} from now). "
                 f"Last entry trigger {last_entry}, last exit trigger {last_exit}")
    else:
        log.info(f"  -> LONG. Exit on a 4h close below {mid:.2f} ({pct(mid, c)} from now). "
                 f"Last entry trigger {last_entry}")

    db.safe(db.insert_signal, Signal(
        inst_id=INST_ID,
        bar=bar.isoformat(),
        run_utc=iso(),
        close=c,
        upper=round(up, 2),
        middle=round(mid, 2),
        long_sma=round(sma, 2),
        enter=bool(last["enter"]),
        exit=bool(last["exit"]),
        signal=signal,
    ))


def closed_candles() -> pd.DataFrame:
    now = utcnow()
    start = (now - timedelta(days=90)).strftime("%Y-%m-%d")
    df = download_okx_data(start, now.strftime("%Y-%m-%d"), INTERVAL, use_cache=True)
    df = df[(df["confirm"] == 1) & (df["open_time"] + STEP <= now)]
    return df.set_index("open_time").sort_index()


def _num(row: pd.Series, *keys: str) -> float | None:
    """First of the given columns that exists and is not NaN, as float."""
    for k in keys:
        if k in row.index and pd.notna(row[k]):
            return float(row[k])
    return None

def strategy_params() -> dict:
    """Settings shown on the monitor page (stored in the params table)."""
    return {
        "inst_id": INST_ID,
        "interval": INTERVAL,
        "bb_length": BB_LENGTH,
        "bb_std": BB_STD,
        "sma_long": SMA_LONG,
        "entry_rule": f"close above the upper Bollinger band and above SMA {SMA_LONG}",
        "exit_rule": "close below the middle Bollinger band",
        "trade_eur": TRADE_EUR,
        "run_delay_s": RUN_DELAY_S,
    }

def save_candles(df: pd.DataFrame) -> None:
    """Store closed candles in the DB (df is indexed by bar open time).

    The first call, with an empty table, initialises the history that was just
    loaded. Later calls add only the bars that are not stored yet, which also
    fills any gap left by downtime.
    """
    had = db.count_candles(INST_ID, INTERVAL)
    saved = iso()
    candles = [
        Candle(inst_id=INST_ID, interval=INTERVAL, open_time=ts.isoformat(),
               open=_num(r, "open"), high=_num(r, "high"), low=_num(r, "low"),
               close=float(r["close"]), volume=_num(r, "volume", "vol"), saved_utc=saved)
        for ts, r in df.iterrows()
    ]
    added = db.insert_candles_if_missing(candles)
    if not had:
        log.info(f"candles: initialised {INST_ID} {INTERVAL} with {added} bars "
                 f"({df.index[0]:%Y-%m-%d %H:%M} .. {df.index[-1]:%Y-%m-%d %H:%M} UTC)")
    elif added:
        log.info(f"candles: +{added} new bar(s), latest {df.index[-1]:%Y-%m-%d %H:%M} UTC")


def wait_fill(client: OKXClient, ord_id: str, timeout: float = 20) -> dict:
    deadline = time.time() + timeout
    info = {}
    while time.time() < deadline:
        info = client.get_order(INST_ID, ord_id=ord_id) or {}
        if info.get("state") in ("filled", "canceled", "mmp_canceled"):
            break
        sleep(1)
    return info


# ------------------------------------------------------------- one run

def run_once(client: OKXClient | None = None) -> None:
    """Record the run in the DB around _run(): start row, outcome, error."""
    run_id = db.safe(db.start_run, Run(started_utc=iso(), inst_id=INST_ID))
    db.safe(db.set_params, strategy_params())
    try:
        status = _run(client, run_id)
    except Exception as e:
        if run_id is not None:
            db.safe(db.finish_run, run_id, "error", iso(), f"{type(e).__name__}: {e}")
        raise
    if run_id is not None:
        db.safe(db.finish_run, run_id, status, iso())


def _update(run_id: int | None, **fields) -> None:
    if run_id is not None:
        db.safe(db.update_run, run_id, **fields)


def _run(client: OKXClient | None, run_id: int | None) -> str:
    """Do one evaluation. Returns the run status written to the runs table."""
    if STOP_FILE.exists():
        log.warning("STOP file present - no trading")
        return "stopped"

    client = client or OKXClient()
    mode = "DEMO" if client.is_demo else "LIVE"
    _update(run_id, mode=mode)
    db.safe(db.beat, INST_ID, mode)
    if not client.is_demo and not settings.ALLOW_LIVE:
        log.error("OKX_FLAG=0 (live) but ALLOW_LIVE=true not set - refusing to trade")
        return "refused_live"

    # 1-2. data + signal. OKX can publish the closed candle a few seconds
    # late, so wait for the bar that just closed instead of skipping it.
    now = utcnow()
    expected = now.replace(minute=0, second=0, microsecond=0)
    expected -= timedelta(hours=expected.hour % 4) + STEP   # open time of last closed bar
    for attempt in range(10):
        df = closed_candles()
        if len(df) and df.index[-1] >= pd.Timestamp(expected):
            break
        log.info(f"waiting for bar {expected:%Y-%m-%d %H:%M} to be published (try {attempt + 1}/10)")
        db.safe(db.beat, INST_ID)
        sleep(30)

    if len(df):
        db.safe(save_candles, df)       # a storage problem must never block trading

    if len(df) < SMA_LONG + BB_LENGTH:
        log.error(f"only {len(df)} candles, need {SMA_LONG + BB_LENGTH}")
        return "no_data"

    bar_time = df.index[-1]
    age = utcnow() - (bar_time + STEP)
    if age > STEP:
        log.error(f"data is stale: last closed candle {bar_time} ({age} ago)")
        return "stale"

    frame = bollinger_breakout_frame(df, BB_LENGTH, BB_STD, SMA_LONG)


    #want_long = bool(frame["target_position"].iloc[-1])
    # TEST MODE:
    # Alternate LONG/FLAT every 4h candle
    bar_time = df.index[-1]

    # candles at 00,08,16 UTC => LONG
    # candles at 04,12,20 UTC => FLAT
    want_long = ((bar_time.hour // 4) % 2) == 0

    close = float(df["close"].iloc[-1])
    log_strategy(frame)
    _update(run_id, bar=bar_time.isoformat(), signal="LONG" if want_long else "FLAT")

    # 3. real position
    base, quote = INST_ID.split("-")
    inst = client.instrument(INST_ID)
    if not inst or inst.get("state") != "live":
        log.error(f"{INST_ID} not tradable on this account")
        return "not_tradable"
    bal = client.balances(base, quote)
    in_position = Decimal(str(bal[base])) >= Decimal(inst["minSz"])
    _update(run_id, position="LONG" if in_position else "FLAT")

    log.info(f"ACCOUNT  {INST_ID} "
             f"signal={'LONG' if want_long else 'FLAT'} "
             f"position={'LONG' if in_position else 'FLAT'} "
             f"{base}={bal[base]:.8f} {quote}={bal[quote]:.2f} "
             f"[{mode}]")

    # 4. act
    if want_long == in_position:
        log.info(f"ACTION   none - position already {'LONG' if in_position else 'FLAT'}")
        _update(run_id, action="none")
        return "ok"
    log.info(f"ACTION   {'BUY' if want_long else 'SELL'} - signal "
             f"{'LONG' if want_long else 'FLAT'} but position {'LONG' if in_position else 'FLAT'}")

    side = "buy" if want_long else "sell"

    # Don't stack orders: if one of ours is still open, let it finish.
    pending = [o for o in client.pending_orders(INST_ID) if o.get("clOrdId", "").startswith("bb")]
    if pending:
        log.info(f"{len(pending)} bot order(s) still open - skipping this run")
        _update(run_id, action="skipped_pending")
        return "ok"

    _update(run_id, action=side)
    return execute(client, inst, side, bar_time, close, bal, base, quote)


def execute(client: OKXClient, inst: dict, side: str, bar_time, close: float,
            bal: dict, base: str, quote: str, max_attempts: int = 5) -> str:
    """Place market orders until filled. Returns 'ok' or 'no_fill'."""
    budget = Decimal(str(min(TRADE_EUR, bal[quote] * 0.99)))   # buy: quote to spend
    spent = Decimal("0")
    total_filled = Decimal("0")
    run_tag = utcnow().strftime("%H%M%S")

    for attempt in range(1, max_attempts + 1):
        if side == "buy":
            sz = round_down(float(budget - spent), "0.01")
            if sz < Decimal("1"):
                break
            tgt = "quote_ccy"
        else:
            sz = round_down(client.balances(base)[base], inst["lotSz"])
            if sz < Decimal(inst["minSz"]):
                break
            tgt = None

        cl_ord_id = f"bb{side}{bar_time:%y%m%d%H}{run_tag}{attempt}"
        order = client.market_order(INST_ID, side, str(sz), cl_ord_id, tgt_ccy=tgt)
        info = wait_fill(client, order["ordId"])

        filled = Decimal(info.get("accFillSz") or "0")
        avg_px = Decimal(info.get("avgPx") or "0")
        spent += filled * avg_px
        total_filled += filled

        env = "demo" if client.is_demo else "live"
        state = info.get("state", "?")
        db.safe(db.insert_trade, Trade(
            time_utc=iso(),
            env=env,
            inst_id=INST_ID,
            signal_bar=bar_time.isoformat(),
            signal_close=close,
            side=side,
            attempt=attempt,
            sz=float(sz),
            sz_unit=quote if side == "buy" else base,
            ord_id=order["ordId"],
            cl_ord_id=cl_ord_id,
            state=state,
            filled_base=float(filled),
            avg_px=float(avg_px),
            fee=float(info.get("fee") or 0),
            fee_ccy=info.get("feeCcy") or None,
        ))
        # This line is also the fallback record if the DB write above failed.
        log.info(f"BB bot {env.upper()}: {side.upper()} {INST_ID} attempt {attempt} "
                 f"ordId={order['ordId']} clOrdId={cl_ord_id} "
                 f"filled {filled} @ {avg_px} ({state})")

        if state == "filled" or filled == 0:
            break
        sleep(2)

    if total_filled == 0:
        log.warning(f"{side.upper()} {INST_ID}: nothing was filled")
        return "no_fill"
    return "ok"


# ------------------------------------------------------------- loop

def next_run_time(now: datetime) -> datetime:
    """Next 4h candle close (00,04,...,20 UTC) + delay."""
    boundary = now.replace(minute=0, second=0, microsecond=0)
    boundary -= timedelta(hours=boundary.hour % 4)
    boundary += STEP
    return boundary + timedelta(seconds=RUN_DELAY_S)


def sleep_until(target: datetime) -> None:
    """Sleep until target, reporting 'alive' every HEARTBEAT_S seconds."""
    while True:
        remaining = (target - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0:
            return
        db.safe(db.beat, INST_ID)
        time.sleep(min(HEARTBEAT_S, remaining))


def main() -> None:
    db.safe(db.init_db)
    if "--loop" not in sys.argv:
        run_once()
        return

    log.info("loop started")
    db.safe(db.beat, INST_ID, started=True)
    while True:
        try:
            run_once()
        except (OKXError, requests.RequestException) as e:
            log.error(f"run failed: {e}")
        except Exception as e:
            log.exception(f"unexpected error: {e}")

        nxt = next_run_time(datetime.now(timezone.utc))
        log.info(f"next run {nxt:%Y-%m-%d %H:%M:%S} UTC")
        sleep_until(nxt)


if __name__ == "__main__":
    main()