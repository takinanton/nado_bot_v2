""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger(__name__)

@dataclass
class LiquidityResult:
    ok: bool
    reject_reason: Optional[str]
    walk_slip_pct: Optional[float]
    spread_pct: Optional[float]
    vol_1h_usd: Optional[float]

def check_liquidity(
    client,
    coin: str,
    notional_target: float,
    min_1h_vol_usd: float,
    max_spread_pct: float,
    max_depth_walk_slip_pct: float,
    max_notional_pct_of_1h_vol: float,
) -> LiquidityResult:
    ""

    vol_1h = _get_1h_vol_usd(client, coin)
    if vol_1h is None:
        return LiquidityResult(
            ok=False,
            reject_reason="1h_vol_unavailable: cannot verify liquidity — skip for safety",
            walk_slip_pct=None,
            spread_pct=None,
            vol_1h_usd=None,
        )
    if vol_1h < min_1h_vol_usd:
        return LiquidityResult(
            ok=False,
            reject_reason=f"1h_vol_too_low: {vol_1h:.0f} < {min_1h_vol_usd:.0f}",
            walk_slip_pct=None,
            spread_pct=None,
            vol_1h_usd=vol_1h,
        )

    book = _fetch_orderbook(client, coin, depth=20)
    if book is None:
        return LiquidityResult(
            ok=False,
            reject_reason="orderbook_fetch_failed: skip for safety",
            walk_slip_pct=None,
            spread_pct=None,
            vol_1h_usd=vol_1h,
        )
    bids, asks = book

    if not bids or not asks:
        return LiquidityResult(
            ok=False,
            reject_reason="empty_orderbook: no bids or asks",
            walk_slip_pct=None,
            spread_pct=None,
            vol_1h_usd=vol_1h,
        )

    best_bid = bids[0][0]
    best_ask = asks[0][0]
    mid = (best_bid + best_ask) / 2.0

    if mid <= 0:
        return LiquidityResult(
            ok=False,
            reject_reason="mid_price_zero",
            walk_slip_pct=None,
            spread_pct=None,
            vol_1h_usd=vol_1h,
        )

    spread_pct = (best_ask - best_bid) / mid
    if spread_pct > max_spread_pct:
        return LiquidityResult(
            ok=False,
            reject_reason=f"spread_too_wide: {spread_pct*100:.3f}% > {max_spread_pct*100:.3f}%",
            walk_slip_pct=None,
            spread_pct=spread_pct,
            vol_1h_usd=vol_1h,
        )

    walk_slip_pct = _depth_walk_slip(asks, notional_target, mid)
    if walk_slip_pct is None:
        return LiquidityResult(
            ok=False,
            reject_reason=f"insufficient_depth: book too thin to fill ${notional_target:.0f} notional",
            walk_slip_pct=None,
            spread_pct=spread_pct,
            vol_1h_usd=vol_1h,
        )
    if walk_slip_pct > max_depth_walk_slip_pct:
        return LiquidityResult(
            ok=False,
            reject_reason=(
                f"depth_walk_slip_too_high: {walk_slip_pct*100:.3f}% > "
                f"{max_depth_walk_slip_pct*100:.3f}%"
            ),
            walk_slip_pct=walk_slip_pct,
            spread_pct=spread_pct,
            vol_1h_usd=vol_1h,
        )

    max_notional = max_notional_pct_of_1h_vol * vol_1h
    if notional_target > max_notional:
        return LiquidityResult(
            ok=False,
            reject_reason=(
                f"notional_exceeds_vol_cap: ${notional_target:.0f} > "
                f"${max_notional:.0f} (={max_notional_pct_of_1h_vol*100:.0f}% of "
                f"1h_vol=${vol_1h:.0f})"
            ),
            walk_slip_pct=walk_slip_pct,
            spread_pct=spread_pct,
            vol_1h_usd=vol_1h,
        )

    return LiquidityResult(
        ok=True,
        reject_reason=None,
        walk_slip_pct=walk_slip_pct,
        spread_pct=spread_pct,
        vol_1h_usd=vol_1h,
    )

def _get_1h_vol_usd(client, coin: str) -> Optional[float]:
    ""
    try:
        df = client.candles(coin, "1h", limit=5)
        if df is None or df.empty or len(df) < 2:
            return None

        row = df.iloc[-2]
        vol = float(row["Volume"])
        px = float(row["Close"])
        if vol <= 0 or px <= 0:
            return None
        return vol * px
    except Exception as e:
        log.warning("_get_1h_vol_usd(%s) failed: %s", coin, e)
        return None

def _fetch_orderbook(client, coin: str, depth: int = 20):
    ""
    try:
        pid = client._pid(coin)
        engine = client._sdk.context.engine_client
        book = engine.get_market_liquidity(product_id=pid, depth=depth)

        X18 = 10 ** 18

        def _parse_side(raw_side):
            result = []
            for level in (raw_side or []):
                try:
                    if isinstance(level, (list, tuple)) and len(level) >= 2:
                        px = int(level[0]) / X18
                        sz = int(level[1]) / X18
                    else:

                        px = int(level[0]) / X18 if hasattr(level, '__getitem__') else float(getattr(level, 'price', 0))
                        sz = int(level[1]) / X18 if hasattr(level, '__getitem__') else float(getattr(level, 'size', 0))
                    if px > 0 and sz > 0:
                        result.append((px, sz))
                except Exception:
                    continue
            return result

        bids = sorted(_parse_side(getattr(book, 'bids', [])), key=lambda x: -x[0])
        asks = sorted(_parse_side(getattr(book, 'asks', [])), key=lambda x: x[0])

        if not bids or not asks:
            log.warning("_fetch_orderbook(%s): empty bids or asks after parse", coin)
            return None

        return bids, asks
    except Exception as e:
        log.warning("_fetch_orderbook(%s) failed: %s", coin, e)
        return None

def _depth_walk_slip(asks: list, notional_target: float, mid: float) -> Optional[float]:
    ""
    if not asks or mid <= 0 or notional_target <= 0:
        return None

    filled_notional = 0.0
    weighted_price_sum = 0.0

    for (px, sz) in asks:
        level_notional = px * sz
        remaining = notional_target - filled_notional
        if remaining <= 0:
            break
        take = min(level_notional, remaining)
        weighted_price_sum += px * (take / px)

        weighted_price_sum = _update_wavg(weighted_price_sum, filled_notional, px, take)
        filled_notional += take

    if filled_notional < notional_target * 0.95:

        return None

    avg_fill = _wavg_price(asks, notional_target)
    if avg_fill is None or mid <= 0:
        return None
    return (avg_fill - mid) / mid

def _update_wavg(current_wavg_sum, filled_so_far, px, take_notional):
    ""
    return current_wavg_sum

def _wavg_price(asks: list, notional_target: float) -> Optional[float]:
    ""
    filled = 0.0
    weighted = 0.0
    for (px, sz) in asks:
        level_notional = px * sz
        remaining = notional_target - filled
        if remaining <= 0:
            break
        take_notional = min(level_notional, remaining)
        take_base = take_notional / px
        weighted += px * take_base
        filled += take_notional
    if filled < notional_target * 0.95:
        return None
    total_base = sum(
        min(px * sz, notional_target) / px
        for (px, sz) in asks
        if notional_target > 0
    )

    total_base_filled = 0.0
    weighted_filled = 0.0
    notional_remaining = notional_target
    for (px, sz) in asks:
        level_notional = px * sz
        take_notional = min(level_notional, notional_remaining)
        take_base = take_notional / px
        weighted_filled += px * take_base
        total_base_filled += take_base
        notional_remaining -= take_notional
        if notional_remaining <= 0:
            break
    if total_base_filled <= 0:
        return None
    return weighted_filled / total_base_filled
