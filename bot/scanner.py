""
from __future__ import annotations

import logging
import time
from typing import Dict, Optional

import pandas as pd

from bot.config import Settings, TF_MS
from bot.strategy_uk_v102 import Signal, compute_indicators, scan_for_signal

log = logging.getLogger(__name__)

class Scanner:
    ""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._last_bar_ts: Dict[str, int] = {}

    def _current_bar_start_ms(self, tf: str) -> int:
        ms = TF_MS.get(tf, 3600_000)
        now_ms = int(time.time() * 1000)
        return (now_ms // ms) * ms

    def _prev_bar_start_ms(self, tf: str) -> int:
        ms = TF_MS.get(tf, 3600_000)
        now_ms = int(time.time() * 1000)
        current_bar = (now_ms // ms) * ms
        return current_bar - ms

    def new_bar_closed(self, tf: str) -> bool:
        ""
        prev_bar = self._prev_bar_start_ms(tf)
        last_seen = self._last_bar_ts.get(tf, 0)
        if prev_bar > last_seen:
            self._last_bar_ts[tf] = prev_bar
            log.debug("New bar closed: tf=%s bar_start_ms=%d", tf, prev_bar)
            return True
        return False

    def bar_age_sec(self, tf: str) -> float:
        ""
        ms = TF_MS.get(tf, 3600_000)
        now_ms = int(time.time() * 1000)
        current_bar_start = (now_ms // ms) * ms

        age_since_close_sec = (now_ms - current_bar_start) / 1000.0
        return age_since_close_sec

    def scan_all_coins(
        self,
        coins: list,
        client,
        open_positions: dict,
    ) -> list[Signal]:
        ""
        signals: list[Signal] = []
        s = self.settings

        per_tf_age_gate = {"4h": s.bar_age_max_sec, "1d": max(s.bar_age_max_sec, 43200)}

        for tf in s.working_tfs:
            if not self.new_bar_closed(tf):
                continue

            age_sec = self.bar_age_sec(tf)
            gate = per_tf_age_gate.get(tf, s.bar_age_max_sec)
            if age_sec > gate:
                log.warning(
                    "Bar too stale for %s: age=%.0fs > %ds — skipping scan",
                    tf, age_sec, gate,
                )
                continue

            log.info("Scanning %d coins on tf=%s (bar_age=%.0fs)", len(coins), tf, age_sec)

            for asset_tier in coins:
                sym = asset_tier.symbol

                if sym in open_positions:
                    log.debug("Cross-TF skip %s %s: position open on %s", sym, tf, open_positions[sym].tf)
                    continue

                try:
                    df = client.candles(sym, tf, limit=300)
                except Exception as e:
                    log.warning("candles(%s, %s) failed: %s", sym, tf, e)
                    continue

                if df is None or len(df) < 100:
                    continue

                try:
                    df = compute_indicators(df)
                except Exception as e:
                    log.warning("compute_indicators(%s, %s) failed: %s", sym, tf, e)
                    continue

                signal = scan_for_signal(
                    df=df,
                    coin=sym,
                    tf=tf,
                    zigzag_length=s.zigzag_raw_length,
                    raw_rr_target=s.raw_rr_target,
                    require_ema50_up=s.require_ema50_up,
                    f1_min_dist_ema20_atr=s.f1_min_dist_ema20_atr,
                    tf_max_sl=s.tf_max_sl,
                    min_sl_dist_pct=s.min_sl_dist_pct,
                )

                if signal is not None:
                    log.info(
                        "SIGNAL %s %s: trigger=%.6f entry=%.6f sl=%.6f tp1=%.6f f1=%.2f",
                        sym, tf, signal.trigger_price, signal.entry_price,
                        signal.sl_price, signal.tp1_price, signal.f1_dist,
                    )
                    signals.append(signal)

        return signals
