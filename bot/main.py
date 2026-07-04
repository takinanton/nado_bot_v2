""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from typing import Dict

from bot.config import Settings, settings
from bot.exchange_nado import NadoClient as NadoClient_
from bot.journal import init_db, open_trades
from bot.scanner import Scanner
from bot.strategy_uk_v102 import Position, PositionManager
from bot.trader import attempt_entry, manage_open_position
from bot.universe import AssetTier, load_universe

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)

def _build_client(cfg: Settings) -> NadoClient_:
    return NadoClient_(cfg)

def _restore_positions_from_db(client) -> Dict[str, Position]:
    ""
    positions: Dict[str, Position] = {}
    try:
        exchange_pos = client.open_positions()
    except Exception as e:
        log.error("open_positions() on startup failed: %s", e)
        return positions

    try:
        db_open = open_trades()
    except Exception as e:
        log.error("open_trades() DB query failed: %s", e)
        return positions

    for row in db_open:
        coin = row["coin"]
        if coin not in exchange_pos:
            log.info("DB trade id=%d %s not on exchange — likely closed, skipping restore", row["id"], coin)
            continue
        pos = Position(
            coin=coin,
            tf=row["tf"],
            entry_price=row["entry"],
            sl_initial=row["sl_initial"],
            sl_current=row["sl_current"] or row["sl_initial"],
            tp1_price=row["tp1"] or (row["entry"] + 1.5 * (row["entry"] - row["sl_initial"])),
            size=row["size"],
            bar_entry_idx=0,
        )
        pos.__dict__["_trade_id"] = row["id"]
        pos.__dict__["_sl_order_id"] = row["sl_order_id"]
        positions[coin] = pos
        log.info(
            "Restored position %s %s: entry=%.6f sl=%.6f size=%s",
            coin, row["tf"], row["entry"], pos.sl_current, row["size"],
        )

    if positions:
        log.info("Restored %d open positions from DB", len(positions))
    return positions

def main_loop(dry_run: bool = False, run_once: bool = False) -> None:
    log.info("nado_bot_v2 starting (dry_run=%s, once=%s)", dry_run, run_once)
    log.info(
        "Config: tfs=%s leverage=%dx mm_cap=%.0f%% max_concurrent=%d "
        "risk=%.1f%% f1=%.1f",
        settings.working_tfs, settings.leverage,
        settings.mm_cap_pct * 100, settings.max_concurrent,
        settings.risk_per_trade * 100, settings.f1_min_dist_ema20_atr,
    )

    if dry_run:
        log.info("DRY-RUN mode: no orders will be placed")

    init_db()

    client = _build_client(settings)

    universe = load_universe(client)
    universe_tiers = {a.symbol: a.tier for a in universe}
    log.info("Universe: %d symbols (TIER1+2, FX excluded)", len(universe))

    open_positions: Dict[str, Position] = _restore_positions_from_db(client)

    scanner = Scanner(settings)
    position_manager = PositionManager(
        trail_after_tp_buffer_pct=settings.trail_after_tp_buffer_pct,
        trail_pivot_window=settings.trail_pivot_window,
        max_run_r=settings.max_run_r,
    )

    iteration = 0
    while True:
        iteration += 1
        t_loop_start = time.time()

        try:

            closed_coins = set()
            for coin, pos in list(open_positions.items()):
                try:

                    df = client.candles(coin, pos.tf, limit=50)
                    if df is not None and not df.empty:
                        from bot.strategy_uk_v102 import compute_indicators
                        df = compute_indicators(df)

                    exit_reason = manage_open_position(
                        pos=pos,
                        client=client,
                        settings=settings,
                        position_manager=position_manager,
                        df_latest={pos.tf: df},
                    )
                    if exit_reason is not None:
                        closed_coins.add(coin)
                        log.info("Position closed %s: %s", coin, exit_reason)
                except Exception as e:
                    log.error("manage_open_position(%s) error: %s", coin, e, exc_info=True)

            for coin in closed_coins:
                open_positions.pop(coin, None)

            if not dry_run or True:
                signals = scanner.scan_all_coins(
                    coins=universe,
                    client=client,
                    open_positions=open_positions,
                )

                for signal in signals:
                    if len(open_positions) >= settings.max_concurrent:
                        log.info(
                            "SKIP signal %s %s: max_concurrent=%d reached",
                            signal.coin, signal.tf, settings.max_concurrent,
                        )
                        break

                    if signal.coin in open_positions:
                        continue

                    bar_age = scanner.bar_age_sec(signal.tf)

                    if dry_run:
                        log.info(
                            "[DRY-RUN] Signal %s %s: trigger=%.6f sl=%.6f tp1=%.6f f1=%.2f bar_age=%.0fs",
                            signal.coin, signal.tf,
                            signal.trigger_price, signal.sl_price,
                            signal.tp1_price, signal.f1_dist, bar_age,
                        )
                        continue

                    pos = attempt_entry(
                        signal=signal,
                        client=client,
                        settings=settings,
                        universe_tiers=universe_tiers,
                        bar_age_sec=bar_age,
                    )

                    if pos is not None:
                        open_positions[signal.coin] = pos
                        log.info(
                            "ENTRY OK %s %s: entry=%.6f sl=%.6f size=%s",
                            pos.coin, pos.tf, pos.entry_price, pos.sl_current, pos.size,
                        )

        except Exception as e:
            log.error("Main loop error (iteration %d): %s", iteration, e, exc_info=True)

        if run_once:
            log.info("--once flag: exiting after single iteration")
            break

        elapsed = time.time() - t_loop_start
        sleep_sec = max(0, settings.loop_interval_sec - elapsed)
        log.debug("Loop done in %.1fs, sleeping %.1fs", elapsed, sleep_sec)
        time.sleep(sleep_sec)

    log.info("nado_bot_v2 exiting cleanly")
    import os as _os
    _os._exit(0)

def cli_universe(client) -> None:
    from bot.universe import print_universe
    print_universe(client)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="nado_bot_v2 — UK v102 ZigZag on Vertex/Nado")
    parser.add_argument("--dry-run", action="store_true", help="Scan signals but do not place orders")
    parser.add_argument("--once", action="store_true", help="Run one loop iteration then exit")
    args = parser.parse_args()
    main_loop(dry_run=args.dry_run, run_once=args.once)
