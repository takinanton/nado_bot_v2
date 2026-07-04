""
from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from typing import Optional

from bot.config import FX_EXCLUDE

log = logging.getLogger(__name__)

_TIER1_SYMBOLS: frozenset[str] = frozenset({
    "BTC-PERP", "ETH-PERP", "SOL-PERP", "XRP-PERP", "DOGE-PERP",
    "BNB-PERP", "LTC-PERP", "BCH-PERP", "ADA-PERP", "AVAX-PERP",
})

_TIER2_SYMBOLS: frozenset[str] = frozenset({
    "LINK-PERP", "ARB-PERP", "OP-PERP", "MATIC-PERP", "ATOM-PERP",
    "NEAR-PERP", "AAVE-PERP", "TRX-PERP", "XMR-PERP", "UNI-PERP",
    "ZEC-PERP", "ETC-PERP", "ENA-PERP", "kPEPE-PERP", "ONDO-PERP",
    "HYPE-PERP",

    "AAPL-PERP", "MSFT-PERP", "NVDA-PERP", "AMZN-PERP", "GOOGL-PERP",
    "META-PERP", "TSLA-PERP",

    "SPY-PERP", "QQQ-PERP",

    "WTI-PERP", "XAU-PERP", "XAG-PERP",
})

_TIER3_KNOWN: frozenset[str] = frozenset({
    "FARTCOIN-PERP",
})

@dataclass
class AssetTier:
    symbol: str
    tier: int
    note: str

def load_universe(client) -> list[AssetTier]:
    ""
    try:
        symbols_raw = client._sdk.market.get_all_product_symbols()
        all_syms = sorted(s.symbol for s in symbols_raw if s.symbol and "PERP" in s.symbol.upper())
    except Exception as e:
        log.error("Failed to load Nado universe from SDK: %s — using hardcoded lists", e)
        all_syms = sorted(_TIER1_SYMBOLS | _TIER2_SYMBOLS)

    result: list[AssetTier] = []
    excluded_fx = 0
    excluded_tier3 = 0

    for sym in all_syms:

        if sym in FX_EXCLUDE or _is_fx(sym):
            excluded_fx += 1
            log.debug("UNIVERSE EXCLUDE FX: %s", sym)
            continue

        if sym in _TIER3_KNOWN:
            excluded_tier3 += 1
            log.debug("UNIVERSE EXCLUDE TIER3: %s", sym)
            continue

        if sym in _TIER1_SYMBOLS:
            result.append(AssetTier(symbol=sym, tier=1, note="hardcoded tier1"))
        elif sym in _TIER2_SYMBOLS:
            result.append(AssetTier(symbol=sym, tier=2, note="hardcoded tier2"))
        else:

            result.append(AssetTier(symbol=sym, tier=2, note="unknown-new-listing"))

    result.sort(key=lambda a: (a.tier, a.symbol))
    log.info(
        "Universe loaded: %d tradeable (TIER1=%d TIER2=%d, excl FX=%d TIER3=%d)",
        len(result),
        sum(1 for a in result if a.tier == 1),
        sum(1 for a in result if a.tier == 2),
        excluded_fx, excluded_tier3,
    )
    return result

def _is_fx(sym: str) -> bool:
    ""
    base = sym.replace("-PERP", "").replace("/", "").upper()
    _CCY = {
        "EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD", "SEK", "NOK",
        "DKK", "HKD", "SGD", "MXN", "ZAR", "TRY", "PLN", "HUF",
    }
    if len(base) == 6:
        left, right = base[:3], base[3:]
        if left in _CCY or right in _CCY:
            return True
    return False

def print_universe(client) -> None:
    ""
    tiers = load_universe(client)
    print(f"{'Symbol':<22} {'Tier':<6} {'Note'}")
    print("-" * 55)
    for a in tiers:
        print(f"{a.symbol:<22} {a.tier:<6} {a.note}")
    print(f"\nTotal: {len(tiers)} symbols")
    fx_leak = [a.symbol for a in tiers if _is_fx(a.symbol)]
    if fx_leak:
        print(f"\nWARNING: possible FX leak: {fx_leak}")
    else:
        print("FX check: clean")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--print", action="store_true")
    args = parser.parse_args()
    if args.print:
        from bot.config import settings
        from bot.exchange_nado import NadoClient as NadoClient_
        logging.basicConfig(level=logging.INFO)
        client = NadoClient_(settings)
        print_universe(client)
