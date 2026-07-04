""
from __future__ import annotations

import logging
import time
from typing import Optional

from bot.config import Settings
from bot.journal import (
    close_trade,
    insert_rejected,
    insert_trade,
    open_trades,
    update_trade_sl,
    update_trade_sl_order,
)
from bot.liquidity import LiquidityResult, check_liquidity
from bot.risk import SizeResult, check_concurrent_cap, check_mm_cap, compute_size
from bot.strategy_uk_v102 import Position, PositionManager, Signal

log = logging.getLogger(__name__)

def attempt_entry(
    signal: Signal,
    client,
    settings: Settings,
    universe_tiers: dict,
    bar_age_sec: float,
) -> Optional[Position]:
    ""

    if bar_age_sec > settings.bar_age_max_sec:
        reason = f"stale_signal: bar_age={bar_age_sec:.0f}s > {settings.bar_age_max_sec}s"
        log.info("REJECT %s %s: %s", signal.coin, signal.tf, reason)
        insert_rejected(
            coin=signal.coin, tf=signal.tf,
            trigger_price=signal.trigger_price,
            entry_price=signal.entry_price,
            sl_price=signal.sl_price,
            reason=reason,
        )
        return None

    tier = universe_tiers.get(signal.coin, 2)
    if tier not in (1, 2):
        reason = f"tier_excluded: TIER {tier}"
        _reject_and_log(signal, reason)
        return None

    try:
        equity = client.account_value()
    except Exception as e:
        log.error("account_value() failed: %s — skipping entry", e)
        return None

    if equity <= 0:
        _reject_and_log(signal, "equity_zero_or_negative")
        return None

    try:
        open_positions_exchange = client.open_positions()
        n_open = len(open_positions_exchange)
    except Exception as e:
        log.error("open_positions() failed: %s — skipping entry", e)
        return None

    allowed, reason = check_concurrent_cap(n_open, settings.max_concurrent)
    if not allowed:
        _reject_and_log(signal, reason)
        return None

    try:
        meta = client.asset(signal.coin)
    except KeyError:
        _reject_and_log(signal, f"asset_not_found: {signal.coin}")
        return None

    size_result = compute_size(
        entry_price=signal.entry_price,
        sl_price=signal.sl_price,
        account_value=equity,
        settings=settings,
        sz_decimals=meta.sz_decimals,
    )
    if size_result is None:
        _reject_and_log(signal, "size_compute_failed: risk too small for min_size")
        return None

    if size_result.size < meta.min_size:
        reason = (
            f"below_min_size: size={size_result.size} < "
            f"nado_min={meta.min_size} for {signal.coin}"
        )
        _reject_and_log(signal, reason)
        return None

    current_notional = _current_notional(open_positions_exchange, client)
    mm_allowed, mm_reason = check_mm_cap(
        new_notional=size_result.notional,
        current_positions_notional=current_notional,
        account_value=equity,
        leverage=settings.leverage,
        mm_cap_pct=settings.mm_cap_pct,
    )
    if not mm_allowed:
        _reject_and_log(signal, mm_reason)
        return None

    liq_result = check_liquidity(
        client=client,
        coin=signal.coin,
        notional_target=size_result.notional,
        min_1h_vol_usd=settings.min_1h_vol_usd,
        max_spread_pct=settings.max_spread_pct,
        max_depth_walk_slip_pct=settings.max_depth_walk_slip_pct,
        max_notional_pct_of_1h_vol=settings.max_notional_pct_of_1h_vol,
    )
    if not liq_result.ok:
        insert_rejected(
            coin=signal.coin, tf=signal.tf,
            trigger_price=signal.trigger_price,
            entry_price=signal.entry_price,
            sl_price=signal.sl_price,
            reason=liq_result.reject_reason or "liquidity_gate_failed",
            walk_slip_pct=liq_result.walk_slip_pct,
            vol_1h_usd=liq_result.vol_1h_usd,
        )
        log.info(
            "REJECT LIQUIDITY %s %s: %s",
            signal.coin, signal.tf, liq_result.reject_reason,
        )
        return None

    vol_cap_notional = (
        settings.max_notional_pct_of_1h_vol * (liq_result.vol_1h_usd or 0)
    )
    if vol_cap_notional > 0 and size_result.notional > vol_cap_notional:
        size_result = compute_size(
            entry_price=signal.entry_price,
            sl_price=signal.sl_price,
            account_value=equity,
            settings=settings,
            sz_decimals=meta.sz_decimals,
            liquidity_cap_notional=vol_cap_notional,
        )
        if size_result is None or size_result.size < meta.min_size:
            _reject_and_log(signal, "size_after_liq_cap_below_min")
            return None

    limit_px = signal.entry_price * (1 + settings.entry_limit_cap_pct)
    limit_px = client.round_price(signal.coin, limit_px)

    log.info(
        "ENTRY %s %s: trigger=%.6f entry=%.6f limit=%.6f sl=%.6f tp1=%.6f size=%s",
        signal.coin, signal.tf,
        signal.trigger_price, signal.entry_price, limit_px,
        signal.sl_price, signal.tp1_price, size_result.size,
    )

    fill_result = _place_and_wait_fill(
        client=client,
        coin=signal.coin,
        is_buy=True,
        size=size_result.size,
        limit_px=limit_px,
        ttl_sec=settings.entry_limit_ttl_sec,
        min_fill_ratio=settings.min_fill_ratio,
        meta=meta,
    )

    if fill_result is None:
        insert_rejected(
            coin=signal.coin, tf=signal.tf,
            trigger_price=signal.trigger_price,
            entry_price=signal.entry_price,
            sl_price=signal.sl_price,
            reason="entry_limit_unfilled: TTL expired or emergency close",
            walk_slip_pct=liq_result.walk_slip_pct,
        )
        return None

    actual_entry, filled_size = fill_result

    sl_order_id = None
    sl_resp = client.trigger_sl(
        coin=signal.coin,
        is_buy=False,
        sz=filled_size,
        trigger_px=signal.sl_price,
    )
    if sl_resp.get("status") == "ok":
        try:
            statuses = sl_resp["response"]["data"]["statuses"]
            if statuses and "resting" in statuses[0]:
                sl_order_id = statuses[0]["resting"].get("oid")
        except Exception:
            pass
    else:
        log.warning(
            "SL trigger placement FAILED for %s %s: %s — position open WITHOUT SL",
            signal.coin, signal.tf, sl_resp,
        )

    trade_id = insert_trade(
        coin=signal.coin,
        tf=signal.tf,
        entry=actual_entry,
        sl_initial=signal.sl_price,
        tp1=signal.tp1_price,
        size=filled_size,
        risk_dollars=size_result.risk_dollars,
        notional=filled_size * actual_entry,
        walk_slip_pct=liq_result.walk_slip_pct,
        entry_order_id=None,
        notes=f"f1_dist={signal.f1_dist:.2f} pivot_h={signal.pivot_high:.6f} pivot_l={signal.pivot_low:.6f}",
    )
    if sl_order_id:
        update_trade_sl_order(trade_id, sl_order_id)

    pos = Position(
        coin=signal.coin,
        tf=signal.tf,
        entry_price=actual_entry,
        sl_initial=signal.sl_price,
        sl_current=signal.sl_price,
        tp1_price=signal.tp1_price,
        size=filled_size,
        bar_entry_idx=0,
    )
    pos.__dict__["_trade_id"] = trade_id
    pos.__dict__["_sl_order_id"] = sl_order_id

    return pos

def _place_and_wait_fill(
    client,
    coin: str,
    is_buy: bool,
    size: float,
    limit_px: float,
    ttl_sec: int,
    min_fill_ratio: float,
    meta,
) -> Optional[tuple[float, float]]:
    ""

    t_start = time.time()
    try:
        resp = client.market_open(coin=coin, is_buy=is_buy, sz=size)
    except Exception as e:
        log.error("market_open(%s) exception: %s", coin, e)
        return None

    try:
        statuses = resp["response"]["data"]["statuses"]
        s = statuses[0] if statuses else {}
        if "error" in s:
            log.warning("market_open(%s) error: %s", coin, s["error"])
            return None
        if "filled" in s:
            avg_px_str = s["filled"].get("avgPx", "0")
            avg_px = float(avg_px_str) if avg_px_str else 0.0
            total_sz_str = s["filled"].get("totalSz", "0")
            filled_sz = float(total_sz_str) if total_sz_str else size

            if avg_px > 0 and avg_px > limit_px * 1.001:
                log.warning(
                    "Fill price %.6f exceeds limit_px %.6f (cap breach) — treating as rejected",
                    avg_px, limit_px,
                )
                client.market_close(coin)
                return None

            fill_ratio = filled_sz / size if size > 0 else 0
            if fill_ratio < min_fill_ratio:
                log.warning(
                    "Partial fill %s: filled %.4f / %.4f (%.1f%% < %.0f%%) — emergency close",
                    coin, filled_sz, size, fill_ratio * 100, min_fill_ratio * 100,
                )
                client.market_close(coin)
                return None

            actual_px = avg_px if avg_px > 0 else limit_px
            return actual_px, filled_sz
    except Exception as e:
        log.warning("Fill parse error for %s: %s", coin, e)

    mark = client.mark_price(coin)
    if mark > 0:
        return mark, size
    return None

def manage_open_position(
    pos: Position,
    client,
    settings: Settings,
    position_manager: PositionManager,
    df_latest: dict,
) -> Optional[str]:
    ""
    trade_id = pos.__dict__.get("_trade_id")
    sl_order_id = pos.__dict__.get("_sl_order_id")

    tf = pos.tf
    df = df_latest.get(tf)
    if df is None or df.empty:
        return None

    try:
        exchange_positions = client.open_positions()
        if pos.coin not in exchange_positions:

            exit_px = client.mark_price(pos.coin) or pos.sl_current
            _record_close(
                trade_id=trade_id,
                pos=pos,
                exit_price=exit_px,
                exit_reason="sl_triggered_by_exchange",
            )
            return "sl_triggered_by_exchange"
    except Exception as e:
        log.warning("open_positions() check failed for %s: %s", pos.coin, e)

    sl_hit = position_manager.check_sl_hit(pos, df, settings.vstop_wick_check)
    if sl_hit is not None:
        exit_px, reason = sl_hit
        log.info("SL hit %s %s: reason=%s exit=%.6f", pos.coin, tf, reason, exit_px)
        _emergency_close(client, pos, exit_px, reason, trade_id, sl_order_id)
        return reason

    new_sl, exit_reason = position_manager.update_sl_on_new_bar(
        pos=pos,
        df=df,
        enable_trail_after_tp=settings.enable_trail_after_tp,
    )

    if exit_reason == "max_run_cap":
        exit_px = pos.entry_price + settings.max_run_r * (pos.entry_price - pos.sl_initial)
        _emergency_close(client, pos, exit_px, "max_run_cap", trade_id, sl_order_id)
        return "max_run_cap"

    if new_sl is not None and new_sl > pos.sl_current:

        if sl_order_id:
            client.cancel_sl_order(pos.coin, sl_order_id)

        new_sl_resp = client.trigger_sl(
            coin=pos.coin,
            is_buy=False,
            sz=pos.size,
            trigger_px=new_sl,
        )
        new_sl_oid = None
        try:
            sts = new_sl_resp["response"]["data"]["statuses"]
            if sts and "resting" in sts[0]:
                new_sl_oid = sts[0]["resting"].get("oid")
        except Exception:
            pass

        pos.__dict__["_sl_order_id"] = new_sl_oid
        if trade_id:
            update_trade_sl(trade_id, new_sl)
            if new_sl_oid:
                update_trade_sl_order(trade_id, new_sl_oid)

        log.info("SL updated %s %s: %.6f → %.6f", pos.coin, tf, pos.sl_current, new_sl)

    return None

def _emergency_close(client, pos: Position, exit_px: float, reason: str, trade_id, sl_order_id) -> None:
    ""
    log.info("EMERGENCY CLOSE %s %s: reason=%s exit=%.6f", pos.coin, pos.tf, reason, exit_px)

    if sl_order_id:
        try:
            client.cancel_sl_order(pos.coin, sl_order_id)
        except Exception as e:
            log.warning("cancel_sl_order failed: %s", e)

    try:
        client.market_close(pos.coin)
    except Exception as e:
        log.error("market_close(%s) failed: %s — MANUAL INTERVENTION REQUIRED", pos.coin, e)

    _record_close(trade_id, pos, exit_px, reason)

def _record_close(trade_id, pos: Position, exit_price: float, exit_reason: str) -> None:
    if trade_id is None:
        return
    pnl = (exit_price - pos.entry_price) * pos.size
    sl_dist = pos.entry_price - pos.sl_initial
    realized_r = (exit_price - pos.entry_price) / sl_dist if sl_dist > 0 else 0.0
    close_trade(
        trade_id=trade_id,
        exit_price=exit_price,
        exit_reason=exit_reason,
        pnl_dollars=pnl,
        realized_r=realized_r,
    )

def _reject_and_log(signal: Signal, reason: str) -> None:
    log.info("REJECT %s %s: %s", signal.coin, signal.tf, reason)
    insert_rejected(
        coin=signal.coin, tf=signal.tf,
        trigger_price=signal.trigger_price,
        entry_price=signal.entry_price,
        sl_price=signal.sl_price,
        reason=reason,
    )

def _current_notional(exchange_positions: dict, client) -> float:
    ""
    total = 0.0
    for coin, pos_data in exchange_positions.items():
        try:
            sz = abs(float(pos_data.get("szi", 0) or 0))
            px = float(pos_data.get("entryPx", 0) or 0)
            if sz > 0 and px > 0:
                total += sz * px
        except Exception:
            continue
    return total
