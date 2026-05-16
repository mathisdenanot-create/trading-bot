from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from core.constants import (
    ATR_RATIO_MAX,
    ATR_RATIO_MIN,
    BASIS_MAX_PCT,
    BASIS_MIN_PCT,
    CONFLUENCE_THRESHOLD,
    FUNDING_LONG_BLOCK,
    FUNDING_SHORT_BLOCK,
    FRIDAY_BLACKOUT_END_UTC,
    FRIDAY_BLACKOUT_START_UTC,
    LS_RATIO_MAX,
    LS_RATIO_MIN,
    MIN_VOLUME_24H_DEFAULT,
    OBI_THRESHOLD,
    OI_DECLINE_THRESHOLD,
    SPREAD_THRESHOLDS,
    VOLUME_CONFIRMATION_MULT,
)
from core.market_data import MarketData, _detect_market_structure
from core.types import MarketSignal, Side, VolatilityRegime

# Score weights for each signal (total = 10 pts)
_WEIGHTS = {
    "bb": 2,
    "rsi": 2,
    "htf": 2,
    "obi": 1,
    "market_structure": 1,
    "volume": 1,
    "atr_regime": 1,
}


class MarketIntelligence:
    def __init__(self, market_data: MarketData, config: dict) -> None:
        self._data = market_data
        self._config = config
        self._confluence_threshold: int = CONFLUENCE_THRESHOLD

    def set_confluence_threshold(self, threshold: int) -> None:
        self._confluence_threshold = threshold

    # ─── Main entry point ─────────────────────────────────────────────────────

    def evaluate_signal(self, symbol: str, side: Side) -> Optional[MarketSignal]:
        blocked, _ = self.check_blocking_filters(symbol, side)
        if blocked:
            return None
        if not self._data.is_data_fresh(symbol):
            return None

        signal = self._build_signal(symbol, side)
        if signal is None:
            return None

        score = self.compute_confluence_score(signal)
        signal.confluence_score = score

        if score < self._confluence_threshold:
            return None
        return signal

    # ─── Blocking filters ─────────────────────────────────────────────────────

    def check_blocking_filters(self, symbol: str, side: Side) -> tuple[bool, str]:
        funding_ok, _ = self.check_funding_rate(symbol, side)
        if not funding_ok:
            return True, "funding_rate"

        if not self.check_open_interest(symbol):
            return True, "open_interest_declining"

        if not self.check_volume_24h(symbol):
            return True, "volume_24h"

        ls = self._data.get_ls_ratio(symbol)
        if ls is not None and (ls > LS_RATIO_MAX or ls < LS_RATIO_MIN):
            return True, f"ls_ratio={ls:.2f}"

        basis = self._data.get_basis(symbol)
        if basis is not None and not (BASIS_MIN_PCT < basis < BASIS_MAX_PCT):
            return True, f"basis={basis:.4f}"

        if not self.check_maintenance_window():
            return True, "maintenance_window"

        if not self.check_spread(symbol):
            return True, "spread_too_wide"

        return False, ""

    # ─── Individual checks ────────────────────────────────────────────────────

    def check_spread(self, symbol: str) -> bool:
        book = self._data.get_order_book(symbol)
        if book is None:
            return False
        threshold = SPREAD_THRESHOLDS.get(symbol, SPREAD_THRESHOLDS["DEFAULT"])
        return book.spread_pct < threshold

    def check_volume_24h(self, symbol: str) -> bool:
        vol = self._data.get_volume_24h(symbol)
        if vol is None:
            return False
        key = f"MIN_VOLUME_24H_{symbol}"
        min_vol = self._config.get(
            key,
            self._config.get("MIN_VOLUME_24H_DEFAULT", MIN_VOLUME_24H_DEFAULT),
        )
        return vol >= float(min_vol)

    def check_obi(self, symbol: str, side: Side) -> bool:
        obi = self._data.compute_obi(symbol)
        if obi is None:
            return False
        if side == Side.LONG:
            return obi > OBI_THRESHOLD
        return (1.0 - obi) > OBI_THRESHOLD

    def check_funding_rate(self, symbol: str, side: Side) -> tuple[bool, float]:
        rate = self._data.get_funding_rate(symbol)
        if rate is None:
            return False, 0.0
        if side == Side.LONG and rate > FUNDING_LONG_BLOCK:
            return False, rate
        if side == Side.SHORT and rate < FUNDING_SHORT_BLOCK:
            return False, rate
        return True, rate

    def check_open_interest(self, symbol: str) -> bool:
        change = self._data.get_open_interest_change_4h(symbol)
        if change is None:
            return True  # no data → don't block
        return change > -OI_DECLINE_THRESHOLD

    def check_maintenance_window(self, now: Optional[datetime] = None) -> bool:
        if now is None:
            now = datetime.now(timezone.utc)
        # Friday = weekday 4; block 00:00–00:30 UTC
        if now.weekday() == 4:
            h, m = now.hour, now.minute
            start_h, start_m = FRIDAY_BLACKOUT_START_UTC
            end_h, end_m = FRIDAY_BLACKOUT_END_UTC
            if (h * 60 + m) < (end_h * 60 + end_m) and (h * 60 + m) >= (start_h * 60 + start_m):
                return False
        return True

    def check_correlation(self, symbol: str, open_positions: list) -> bool:
        # Simplified: block if same symbol already open
        open_symbols = [p.symbol for p in open_positions]
        return symbol not in open_symbols

    def compute_volatility_regime(self, symbol: str) -> VolatilityRegime:
        ratio = self._data.compute_atr_ratio(symbol)
        if ratio is None:
            return VolatilityRegime.CRISIS
        if ratio < ATR_RATIO_MIN:
            return VolatilityRegime.TOO_CALM
        if ratio > ATR_RATIO_MAX:
            return VolatilityRegime.CRISIS
        return VolatilityRegime.OPTIMAL

    def detect_market_structure(self, symbol: str) -> Optional[str]:
        candles = self._data.get_candles_15m(symbol)
        return _detect_market_structure(candles)

    def compute_confluence_score(self, signal: MarketSignal) -> float:
        score = 0.0
        if signal.bb_signal:
            score += _WEIGHTS["bb"]
        if signal.rsi_signal:
            score += _WEIGHTS["rsi"]
        if signal.htf_signal:
            score += _WEIGHTS["htf"]
        if signal.obi_signal:
            score += _WEIGHTS["obi"]
        if signal.market_structure_signal:
            score += _WEIGHTS["market_structure"]
        if signal.volume_signal:
            score += _WEIGHTS["volume"]
        if signal.atr_regime_ok:
            score += _WEIGHTS["atr_regime"]
        return score

    # ─── Private helpers ──────────────────────────────────────────────────────

    def _build_signal(self, symbol: str, side: Side) -> Optional[MarketSignal]:
        mark = self._data.get_mark_price(symbol)
        if mark is None:
            return None

        bb = self._data.compute_bollinger_bands(symbol)
        rsi = self._data.compute_rsi(symbol)
        ema_4h = self._data.compute_ema(symbol)
        atr_ratio = self._data.compute_atr_ratio(symbol)
        vol_ratio = self._data.compute_volume_ratio(symbol)
        structure = self.detect_market_structure(symbol)

        bb_signal = _check_bb(mark, bb, side)
        rsi_signal = _check_rsi(rsi, side)
        htf_signal = _check_htf(mark, ema_4h, side)
        obi_signal = self.check_obi(symbol, side)
        structure_signal = _check_structure(structure, side)
        volume_signal = vol_ratio is not None and vol_ratio > VOLUME_CONFIRMATION_MULT
        atr_ok = atr_ratio is not None and ATR_RATIO_MIN < atr_ratio < ATR_RATIO_MAX
        spread_ok = self.check_spread(symbol)
        vol_24h_ok = self.check_volume_24h(symbol)

        return MarketSignal(
            symbol=symbol,
            side=side,
            confluence_score=0.0,
            bb_signal=bb_signal,
            rsi_signal=rsi_signal,
            htf_signal=htf_signal,
            obi_signal=obi_signal,
            market_structure_signal=structure_signal,
            volume_signal=volume_signal,
            atr_regime_ok=atr_ok,
            spread_ok=spread_ok,
            volume_24h_ok=vol_24h_ok,
        )


# ─── Pure signal checks ───────────────────────────────────────────────────────

def _check_bb(
    mark: float,
    bb: Optional[tuple[float, float, float]],
    side: Side,
) -> bool:
    if bb is None:
        return False
    upper, _, lower = bb
    return mark < lower if side == Side.LONG else mark > upper


def _check_rsi(rsi: Optional[float], side: Side) -> bool:
    if rsi is None:
        return False
    from core.constants import RSI_OVERBOUGHT, RSI_OVERSOLD
    return rsi < RSI_OVERSOLD if side == Side.LONG else rsi > RSI_OVERBOUGHT


def _check_htf(mark: Optional[float], ema: Optional[float], side: Side) -> bool:
    if mark is None or ema is None:
        return False
    return mark > ema if side == Side.LONG else mark < ema


def _check_structure(structure: Optional[str], side: Side) -> bool:
    if structure is None:
        return False
    return structure == "HH_HL" if side == Side.LONG else structure == "LH_LL"
