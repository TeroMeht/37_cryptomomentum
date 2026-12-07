from pathlib import Path
import time

import pandas as pd
import requests


# Configuration
BASE_URL = "https://www.okx.com"
INST_ID = "BTC-USDC"
CACHE_DIR = Path(__file__).parent / "data" / "klines"

COLUMNS = ["open_time", "open", "high", "low", "close", "volume", "confirm"]

INTERVALS = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1H",
    "2h": "2H",
    "4h": "4H",
    "6h": "6H",
    "12h": "12H",
    "1d": "1D",
    "1w": "1W",
}


def _to_ms(date: str, end: bool = False) -> int:
    """Convert date or ISO timestamp to UTC milliseconds."""

    dt = pd.Timestamp(date)

    if dt.tzinfo is None:
        dt = dt.tz_localize("UTC")
    else:
        dt = dt.tz_convert("UTC")

    # Date-only end dates are inclusive.
    if end and len(date) == 10:
        dt += pd.Timedelta(days=1) - pd.Timedelta(milliseconds=1)

    return int(dt.timestamp() * 1000)


def _cache_path(interval: str) -> Path:
    path = CACHE_DIR / f"{interval}_{INST_ID}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _fetch_range(
    interval: str,
    start_ms: int,
    end_ms: int,
) -> pd.DataFrame:
    """Fetch historical candles, paginating backwards."""

    rows = []
    cursor = end_ms + 1

    while cursor > start_ms:
        response = requests.get(
            f"{BASE_URL}/api/v5/market/history-candles",
            params={
                "instId": INST_ID,
                "bar": interval,
                "after": cursor,
                "limit": 100,
            },
            timeout=20,
        )

        response.raise_for_status()
        result = response.json()

        if result["code"] != "0":
            raise RuntimeError(result["msg"])

        data = result["data"]

        if not data:
            break

        rows.extend(data)

        oldest = min(int(candle[0]) for candle in data)

        if oldest >= cursor:
            break

        cursor = oldest

        time.sleep(0.15)

        if oldest <= start_ms:
            break

    if not rows:
        return pd.DataFrame(columns=COLUMNS)

    df = pd.DataFrame(
        rows,
        columns=[
            "timestamp", "open", "high", "low", "close",
            "volume", "volume_currency", "volume_quote", "confirm"
        ],
    )

    df["open_time"] = pd.to_datetime(
        pd.to_numeric(df["timestamp"]),
        unit="ms",
        utc=True,
    )

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col])

    df["confirm"] = pd.to_numeric(df["confirm"]).astype("int8")

    df = df[COLUMNS]

    # Keep only closed candles, so the cache never stores a still-forming bar.
    df = df[df["confirm"] == 1]

    return (
        df[
            (df["open_time"] >= pd.to_datetime(start_ms, unit="ms", utc=True))
            & (df["open_time"] <= pd.to_datetime(end_ms, unit="ms", utc=True))
        ]
        .drop_duplicates("open_time")
        .sort_values("open_time")
        .reset_index(drop=True)
    )


def download_okx_data(
    start_date: str,
    end_date: str,
    interval: str = "4h",
    use_cache: bool = True,
) -> pd.DataFrame:
    """Download BTC-EUR OHLCV with Parquet caching."""

    if interval not in INTERVALS:
        raise ValueError(f"Unsupported interval: {interval}")

    bar = INTERVALS[interval]

    start_ms = _to_ms(start_date)
    end_ms = _to_ms(end_date, end=True)

    if start_ms > end_ms:
        raise ValueError("start_date must be before end_date")

    path = _cache_path(interval)

    cached = (
        pd.read_parquet(path)
        if use_cache and path.exists()
        else pd.DataFrame(columns=COLUMNS)
    )

    if not cached.empty:
        cached["open_time"] = pd.to_datetime(
            cached["open_time"], utc=True
        )
        cached = cached.sort_values("open_time").reset_index(drop=True)

    start = pd.to_datetime(start_ms, unit="ms", utc=True)
    end = pd.to_datetime(end_ms, unit="ms", utc=True)

    # Fetch only missing ranges.
    if cached.empty:
        fetched = _fetch_range(bar, start_ms, end_ms)
        combined = fetched

    else:
        cached_start = cached["open_time"].min()
        cached_end = cached["open_time"].max()

        parts = [cached]

        if start < cached_start:
            parts.append(
                _fetch_range(
                    bar,
                    start_ms,
                    int(cached_start.timestamp() * 1000) - 1,
                )
            )

        if end > cached_end:
            parts.append(
                _fetch_range(
                    bar,
                    int(cached_end.timestamp() * 1000) + 1,
                    end_ms,
                )
            )

        parts = [p for p in parts if not p.empty]
        combined = pd.concat(parts, ignore_index=True)

    combined = (
        combined
        .drop_duplicates("open_time", keep="last")
        .sort_values("open_time")
        .reset_index(drop=True)
    )

    if use_cache and not combined.empty:
        combined.to_parquet(path, index=False)

    return combined[
        (combined["open_time"] >= start)
        & (combined["open_time"] <= end)
    ].reset_index(drop=True)


def load(interval: str = "4h") -> pd.DataFrame:
    """Load the complete cached BTC-EUR dataset."""

    path = _cache_path(interval)

    if not path.exists():
        raise FileNotFoundError(f"No cache found: {path}")

    return pd.read_parquet(path).sort_values("open_time").reset_index(drop=True)
