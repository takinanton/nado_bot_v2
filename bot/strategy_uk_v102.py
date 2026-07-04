""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Optional

import pandas as pd
import numpy as np

log = logging.getLogger(__name__)

@dataclass
class Signal:
    coin: str
    tf: str
    side: str
    trigger_price: float
    entry_price: float
    sl_price: float
    tp1_price: float
    sl_dist_pct: float
    pivot_high: float
    pivot_low: float
    bar_ts: int
    atr14: float
    ema20: float
    f1_dist: float

@dataclass
class Position:
    coin: str
    tf: str
    entry_price: float
    sl_initial: float
    sl_current: float
    tp1_price: float
    size: float
    bar_entry_idx: int
    tp1_hit: bool = False
    trail_sl: Optional[float] = None

def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    ""
    df = df.copy()
    close = df["Close"]
    high = df["High"]
    low = df["Low"]

    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()

    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    df["atr14"] = tr.ewm(span=14, adjust=False).mean()

    return df

def scan_for_signal(
    df: pd.DataFrame,
    coin: str,
    tf: str,
    zigzag_length: int,
    raw_rr_target: float,
    require_ema50_up: bool,
    f1_min_dist_ema20_atr: float,
    tf_max_sl: dict,
    min_sl_dist_pct: float,
) -> Optional[Signal]:
    ""
    if len(df) < 100:
        return None

    i = len(df) - 1
    close_i = float(df["Close"].iloc[i])
    ema50_i = float(df["ema50"].iloc[i])
    ema20_i = float(df["ema20"].iloc[i])
    atr14_i = float(df["atr14"].iloc[i])

    if require_ema50_up and close_i <= ema50_i:
        return None

    if f1_min_dist_ema20_atr > 0:
        if atr14_i <= 0 or ema20_i <= 0:
            log.debug("F1 skip %s %s: invalid atr14=%s ema20=%s", coin, tf, atr14_i, ema20_i)
            return None
        f1_dist = (close_i - ema20_i) / atr14_i
        if f1_dist < f1_min_dist_ema20_atr:
            return None
    else:
        f1_dist = 0.0

    L = zigzag_length
    last_pivot_high: Optional[tuple] = None
    last_pivot_low: Optional[tuple] = None

    for j in range(i - L - 1, max(0, i - 200), -1):
        left = j - L
        right = j + L + 1
        if left < 0 or right > len(df):
            continue
        seg_h = df["High"].iloc[left:right].values
        seg_l = df["Low"].iloc[left:right].values
        if len(seg_h) == 0:
            continue

        if last_pivot_high is None and float(df["High"].iloc[j]) == float(np.max(seg_h)):
            last_pivot_high = (j, float(df["High"].iloc[j]))

        if last_pivot_low is None and float(df["Low"].iloc[j]) == float(np.min(seg_l)):
            last_pivot_low = (j, float(df["Low"].iloc[j]))

        if last_pivot_high is not None and last_pivot_low is not None:
            break

    if last_pivot_high is None or last_pivot_low is None:
        return None

    if last_pivot_high[1] <= last_pivot_low[1]:
        return None

    trigger = last_pivot_high[1]
    if close_i <= trigger:
        return None

    tick_size = _estimate_tick(close_i)

    entry = trigger + tick_size

    open_i = float(df["Open"].iloc[i])
    if open_i > entry:
        entry = open_i

    sl = last_pivot_low[1] - tick_size
    if sl >= entry:
        return None

    sl_dist = entry - sl
    sl_dist_pct = sl_dist / entry
    max_sl_pct = tf_max_sl.get(tf, 0.10)

    if sl_dist_pct < min_sl_dist_pct:
        return None
    if sl_dist_pct > max_sl_pct:
        return None

    tp1 = entry + raw_rr_target * sl_dist

    try:
        bar_ts = int(df["time"].iloc[i].value // 10**6)
    except Exception:
        bar_ts = 0

    return Signal(
        coin=coin,
        tf=tf,
        side="long",
        trigger_price=trigger,
        entry_price=entry,
        sl_price=sl,
        tp1_price=tp1,
        sl_dist_pct=sl_dist_pct,
        pivot_high=last_pivot_high[1],
        pivot_low=last_pivot_low[1],
        bar_ts=bar_ts,
        atr14=atr14_i,
        ema20=ema20_i,
        f1_dist=f1_dist,
    )

def _estimate_tick(price: float) -> float:
    ""
    if price <= 0:
        return 0.0001
    magnitude = 10 ** math.floor(math.log10(price))

    tick = magnitude * 0.0001

    return max(0.0001, min(tick, 0.01 * price))

class PositionManager:
    ""

    TRAIL_TP_TFS = frozenset({"1d", "8h"})

    def __init__(
        self,
        trail_after_tp_buffer_pct: float,
        trail_pivot_window: int,
        max_run_r: float,
    ):
        self._trail_buffer = trail_after_tp_buffer_pct
        self._trail_window = trail_pivot_window
        self._max_run_r = max_run_r

    def update_sl_on_new_bar(
        self,
        pos: Position,
        df: pd.DataFrame,
        enable_trail_after_tp: bool,
    ) -> tuple[Optional[float], Optional[str]]:
        ""
        if df.empty:
            return None, None

        i = len(df) - 1
        high_i = float(df["High"].iloc[i])
        low_i = float(df["Low"].iloc[i])
        close_i = float(df["Close"].iloc[i])

        sl_dist = pos.entry_price - pos.sl_initial
        if sl_dist <= 0:
            return None, None

        if enable_trail_after_tp and pos.tf in self.TRAIL_TP_TFS:
            if not pos.tp1_hit:

                if high_i >= pos.tp1_price:

                    new_sl = pos.entry_price * (1 + self._trail_buffer)
                    if new_sl > pos.sl_current:
                        pos.sl_current = new_sl
                        pos.trail_sl = new_sl
                    pos.tp1_hit = True
                    log.info(
                        "TP1 HIT %s %s: trail activated, SL moved to %.6f",
                        pos.coin, pos.tf, new_sl,
                    )
                    return new_sl, None
            else:

                cur_r = (close_i - pos.entry_price) / sl_dist
                if cur_r >= self._max_run_r:
                    exit_px = pos.entry_price + self._max_run_r * sl_dist
                    log.info(
                        "MAX_RUN_R %.1fR cap: exit %s %s @ %.6f",
                        self._max_run_r, pos.coin, pos.tf, exit_px,
                    )
                    return None, "max_run_cap"

                pivot_start = max(0, i - self._trail_window)
                if pivot_start < i:
                    recent_low = float(df["Low"].iloc[pivot_start:i + 1].min())
                    tick = _estimate_tick(recent_low)
                    new_sl = recent_low - tick
                    cur_sl = pos.trail_sl if pos.trail_sl is not None else pos.sl_current
                    if new_sl > cur_sl:
                        pos.sl_current = new_sl
                        pos.trail_sl = new_sl
                        return new_sl, None

        return None, None

    def check_sl_hit(
        self,
        pos: Position,
        df: pd.DataFrame,
        vstop_wick_check: bool,
    ) -> Optional[tuple[float, str]]:
        ""
        if df.empty:
            return None

        bar = df.iloc[-1]
        o = float(bar["Open"])
        l = float(bar["Low"])
        sl = pos.sl_current

        if o < sl:
            return (o, "gap_through_sl")

        if vstop_wick_check and l <= sl:
            return (sl, "wick_sl")

        return None
