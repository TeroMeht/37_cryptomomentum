import pandas as pd


def bollinger_breakout_frame(df: pd.DataFrame,
                             bb_length: int,
                             bb_std: float,
                             sma_long: int) -> pd.DataFrame:
    """All intermediate values of the Bollinger breakout rule, per bar.

    Columns: close, middle, upper, long_sma, enter, exit, target_position.
    Used by bollinger_breakout_signal() and for logging in live_runner.py.
    """
    close = df["close"]
    middle = close.rolling(window=bb_length).mean()
    std = close.rolling(window=bb_length).std()
    upper = middle + bb_std * std
    long_sma = close.rolling(window=sma_long).mean()

    enter = (close > upper) & (close > long_sma)
    exit_ = close < middle

    # Stateful long-only rule: enter on `enter` trigger, hold until `exit_`.
    target = pd.Series(pd.NA, index=df.index, dtype="Int8")
    target[enter] = 1
    target[exit_] = 0
    target = target.ffill().fillna(0).astype(bool)

    return pd.DataFrame({
        "close": close,
        "middle": middle,
        "upper": upper,
        "long_sma": long_sma,
        "enter": enter,
        "exit": exit_,
        "target_position": target,
    })


def bollinger_breakout_signal(df: pd.DataFrame,
                              bb_length: int,
                              bb_std: float,
                              sma_long: int) -> pd.Series:
    """Bollinger breakout with a long-term trend filter (long-only).

    Rules (all evaluated on bar t's close):
        Entry:  close(t) > upper_band(t)  AND  close(t) > sma_long(t)
        Exit:   close(t) < middle_band(t)     (i.e. below the BB SMA)

    Returns a bool Series aligned to df.index. True means "should be long
    during the NEXT bar" — feed into signals_to_actions() for t+1 open fills.
    """
    target = bollinger_breakout_frame(df, bb_length, bb_std, sma_long)["target_position"]
    target.name = "target_position"
    return target
