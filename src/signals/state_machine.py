"""Strategy state machine: turn indicator signals into executable trade actions.

Timing convention (CRITICAL — no lookahead):
    * The indicator signal at bar t is computed FROM bar t's close (and prior).
    * The corresponding trade action executes at bar t+1's OPEN.
    * Output series is timestamped at the EXECUTION bar (t+1), so joining it
      back to your OHLCV DataFrame's 'open' column gives the correct fill.

Signal encoding:
    +1  = ENTRY  (flat -> long)
    -1  = EXIT   (long -> flat)
     0  = no action (stay flat or stay long)

Two APIs:
    signals_to_actions(target)      — vectorized, for backtests
    StrategyStateMachine.on_bar_close(signal) — stateful, for live use

Both produce identical outputs on the same input.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd


# ---------------------------------------------------------------------------
# Vectorized API — use this for backtesting a full history at once.
# ---------------------------------------------------------------------------

def signals_to_actions(target_position: pd.Series) -> pd.Series:

    if not target_position.index.is_monotonic_increasing:
        raise ValueError("Signal index must be sorted ascending in time.")

    target = target_position.fillna(False).astype(bool).astype("int8")
    held_now = target.shift(1, fill_value=0)   # position during bar t
    held_prev = target.shift(2, fill_value=0)  # position during bar t-1
    action = (held_now - held_prev).astype("int8")
    action.name = "action"
    return action


def actions_to_trades(actions: pd.Series, ohlcv: pd.DataFrame) -> pd.DataFrame:

    if "open" not in ohlcv.columns:
        raise KeyError("ohlcv must contain an 'open' column.")

    entries = actions.index[actions == +1]
    exits = actions.index[actions == -1]

    rows = []
    exit_iter = iter(exits)
    next_exit = next(exit_iter, None)

    for entry_t in entries:
        # Advance to the first exit strictly after this entry.
        while next_exit is not None and next_exit <= entry_t:
            next_exit = next(exit_iter, None)

        entry_p = float(ohlcv.at[entry_t, "open"])
        if next_exit is None:
            rows.append({
                "entry_time": entry_t,
                "exit_time": pd.NaT,
                "entry_price": entry_p,
                "exit_price": float("nan"),
                "bars_held": pd.NA,
                "return_pct": float("nan"),
            })
        else:
            exit_p = float(ohlcv.at[next_exit, "open"])
            bars = ohlcv.index.get_loc(next_exit) - ohlcv.index.get_loc(entry_t)
            rows.append({
                "entry_time": entry_t,
                "exit_time": next_exit,
                "entry_price": entry_p,
                "exit_price": exit_p,
                "bars_held": int(bars),
                "return_pct": (exit_p / entry_p - 1.0) * 100.0,
            })
            next_exit = next(exit_iter, None)

    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Stateful API — use this for live / streaming (one bar at a time).
# ---------------------------------------------------------------------------

@dataclass
class StrategyStateMachine:
    """Bar-by-bar state machine mirroring signals_to_actions().

    Lifecycle per bar t:
        1. Bar t closes. Compute the indicator's signal for bar t.
        2. Call sm.on_bar_close(signal_t). It returns the action for the
           NEXT bar's open: +1 (enter), -1 (exit), or 0 (do nothing).
        3. At bar t+1's open, your execution layer places that order.

    Internally: any action returned at bar t's close is treated as executed
    at bar t+1's open, so `in_position` updates on the FOLLOWING call.
    """
    in_position: bool = False
    _pending: int = 0  # action queued at last on_bar_close; executes at next open

    def on_bar_close(self, signal: bool) -> int:
        """Emit the action to execute at the next bar's open."""
        # Step 1: any action queued at the previous bar's close has just been
        # filled at THIS bar's open. Update our in_position state accordingly.
        if self._pending == +1:
            self.in_position = True
        elif self._pending == -1:
            self.in_position = False
        self._pending = 0

        # Step 2: given the new signal (computed at this bar's close), decide
        # what to execute at the NEXT bar's open.
        want = bool(signal)
        if want and not self.in_position:
            self._pending = +1
        elif not want and self.in_position:
            self._pending = -1
        # else: no state change, _pending stays 0

        return self._pending

    def reset(self) -> None:
        self.in_position = False
        self._pending = 0


