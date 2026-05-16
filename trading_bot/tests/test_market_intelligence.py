"""Phase 2 — MarketIntelligence unit tests."""
import pytest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from core.types import MarketSignal, OrderBook, OrderBookLevel, Side, VolatilityRegime
from core.market_data import MarketData
from core.market_intelligence import MarketIntelligence


# ─── Fixtures ────────────────────────────────────────────────────────────────

BASE_CONFIG = {
    "MIN_VOLUME_24H_DEFAULT": 100_000_000,
    "MIN_VOLUME_24H_BTCUSDT": 500_000_000,
    "MIN_VOLUME_24H_ETHUSDT": 200_000_000,
}


def _make_mi(overrides: dict | None = None) -> tuple[MarketIntelligence, MagicMock]:
    """Returns (MarketIntelligence, mock_market_data) with all-green defaults for LONG."""
    md = MagicMock(spec=MarketData)
    md.compute_bollinger_bands.return_value = (105.0, 100.0, 95.0)
    md.compute_rsi.return_value = 30.0
    md.compute_ema.return_value = 90.0
    md.compute_obi.return_value = 0.65
    md.compute_atr.return_value = 2.0
    md.compute_atr_ratio.return_value = 1.0
    md.compute_volume_ratio.return_value = 1.3
    md.get_mark_price.return_value = 94.0  # below BB lower (95)
    md.get_funding_rate.return_value = 0.0001
    md.get_volume_24h.return_value = 600_000_000
    md.get_open_interest_change_4h.return_value = 0.02
    md.get_ls_ratio.return_value = 1.5
    md.get_basis.return_value = 0.001
    md.is_data_fresh.return_value = True

    # Default: candles produce HH_HL structure (mocked via detect_market_structure)
    config = {**BASE_CONFIG, **(overrides or {})}
    mi = MarketIntelligence(md, config)
    return mi, md


# ─── Spread filter ────────────────────────────────────────────────────────────

def test_spread_filter_blocks_when_too_wide():
    mi, md = _make_mi()
    ob = OrderBook(
        symbol="BTCUSDT",
        timestamp=datetime.now(timezone.utc),
        bids=[OrderBookLevel(price=99.85, quantity=1.0)],
        asks=[OrderBookLevel(price=100.15, quantity=1.0)],
    )
    md.get_order_book.return_value = ob
    # spread = 0.30 / 100.0 = 0.30% >> 0.05% threshold
    assert mi.check_spread("BTCUSDT") is False


def test_spread_filter_passes_when_tight():
    mi, md = _make_mi()
    ob = OrderBook(
        symbol="BTCUSDT",
        timestamp=datetime.now(timezone.utc),
        bids=[OrderBookLevel(price=99.98, quantity=1.0)],
        asks=[OrderBookLevel(price=100.02, quantity=1.0)],
    )
    md.get_order_book.return_value = ob
    # spread = 0.04 / 100.0 = 0.04% < 0.05% threshold
    assert mi.check_spread("BTCUSDT") is True


def test_spread_filter_no_order_book_returns_false():
    mi, md = _make_mi()
    md.get_order_book.return_value = None
    assert mi.check_spread("BTCUSDT") is False


# ─── Funding rate filter ──────────────────────────────────────────────────────

def test_funding_rate_blocks_long_when_high():
    mi, md = _make_mi()
    md.get_funding_rate.return_value = 0.0006  # > 0.05%
    ok, rate = mi.check_funding_rate("BTCUSDT", Side.LONG)
    assert ok is False
    assert rate == pytest.approx(0.0006)


def test_funding_rate_allows_long_when_low():
    mi, md = _make_mi()
    md.get_funding_rate.return_value = 0.0003
    ok, _ = mi.check_funding_rate("BTCUSDT", Side.LONG)
    assert ok is True


def test_funding_rate_blocks_short_when_negative():
    mi, md = _make_mi()
    md.get_funding_rate.return_value = -0.0006  # < -0.05%
    ok, _ = mi.check_funding_rate("BTCUSDT", Side.SHORT)
    assert ok is False


def test_funding_rate_allows_short_when_neutral():
    mi, md = _make_mi()
    md.get_funding_rate.return_value = -0.0003
    ok, _ = mi.check_funding_rate("BTCUSDT", Side.SHORT)
    assert ok is True


def test_funding_rate_missing_blocks():
    mi, md = _make_mi()
    md.get_funding_rate.return_value = None
    ok, _ = mi.check_funding_rate("BTCUSDT", Side.LONG)
    assert ok is False


# ─── OBI filter ───────────────────────────────────────────────────────────────

def test_obi_passes_long_when_bids_dominant():
    mi, md = _make_mi()
    md.compute_obi.return_value = 0.70
    assert mi.check_obi("BTCUSDT", Side.LONG) is True


def test_obi_blocks_long_when_asks_dominant():
    mi, md = _make_mi()
    md.compute_obi.return_value = 0.45
    assert mi.check_obi("BTCUSDT", Side.LONG) is False


def test_obi_passes_short_when_asks_dominant():
    mi, md = _make_mi()
    md.compute_obi.return_value = 0.35  # ask pressure (1 - 0.35 = 0.65 > 0.60)
    assert mi.check_obi("BTCUSDT", Side.SHORT) is True


def test_obi_blocks_short_when_bids_dominant():
    mi, md = _make_mi()
    md.compute_obi.return_value = 0.65  # bid pressure, wrong for SHORT
    assert mi.check_obi("BTCUSDT", Side.SHORT) is False


# ─── Open Interest ────────────────────────────────────────────────────────────

def test_oi_declining_blocks_signal():
    mi, md = _make_mi()
    md.get_open_interest_change_4h.return_value = -0.12  # -12% > threshold
    assert mi.check_open_interest("BTCUSDT") is False


def test_oi_stable_allows_signal():
    mi, md = _make_mi()
    md.get_open_interest_change_4h.return_value = 0.05
    assert mi.check_open_interest("BTCUSDT") is True


def test_oi_missing_allows_signal():
    """No OI data → don't block (conservative: allow trade)."""
    mi, md = _make_mi()
    md.get_open_interest_change_4h.return_value = None
    assert mi.check_open_interest("BTCUSDT") is True


# ─── Long/Short ratio ─────────────────────────────────────────────────────────

def test_ls_ratio_too_high_blocks():
    mi, md = _make_mi()
    md.get_ls_ratio.return_value = 3.5
    blocked, reason = mi.check_blocking_filters("BTCUSDT", Side.LONG)
    assert blocked is True
    assert "ls_ratio" in reason.lower()


def test_ls_ratio_too_low_blocks():
    mi, md = _make_mi()
    md.get_ls_ratio.return_value = 0.30
    blocked, reason = mi.check_blocking_filters("BTCUSDT", Side.LONG)
    assert blocked is True


def test_ls_ratio_normal_does_not_block():
    mi, md = _make_mi()
    md.get_ls_ratio.return_value = 1.5
    ob = OrderBook(
        symbol="BTCUSDT",
        timestamp=datetime.now(timezone.utc),
        bids=[OrderBookLevel(price=99.98, quantity=1.0)],
        asks=[OrderBookLevel(price=100.02, quantity=1.0)],
    )
    md.get_order_book.return_value = ob
    blocked, _ = mi.check_blocking_filters("BTCUSDT", Side.LONG)
    assert blocked is False


# ─── Volume 24h ───────────────────────────────────────────────────────────────

def test_volume_24h_below_threshold_blocks():
    mi, md = _make_mi()
    md.get_volume_24h.return_value = 100_000_000  # < 500M
    assert mi.check_volume_24h("BTCUSDT") is False


def test_volume_24h_below_threshold_blocks_entry_filters():
    mi, md = _make_mi()
    md.get_volume_24h.return_value = 100_000_000
    blocked, reason = mi.check_blocking_filters("BTCUSDT", Side.LONG)
    assert blocked is True
    assert reason == "volume_24h"


def test_volume_24h_above_threshold_passes():
    mi, md = _make_mi()
    md.get_volume_24h.return_value = 600_000_000
    assert mi.check_volume_24h("BTCUSDT") is True


def test_volume_24h_unknown_symbol_uses_default():
    mi, md = _make_mi()
    md.get_volume_24h.return_value = 0
    assert mi.check_volume_24h("XRPUSDT") is False


def test_volume_24h_unknown_symbol_above_default_passes():
    mi, md = _make_mi()
    md.get_volume_24h.return_value = 150_000_000
    assert mi.check_volume_24h("XRPUSDT") is True


# ─── Maintenance window ───────────────────────────────────────────────────────

def test_friday_00_15_is_blocked():
    mi, _ = _make_mi()
    # Friday = weekday 4
    friday_0015 = datetime(2024, 1, 5, 0, 15, tzinfo=timezone.utc)  # Jan 5 2024 = Friday
    assert mi.check_maintenance_window(now=friday_0015) is False


def test_friday_01_00_is_allowed():
    mi, _ = _make_mi()
    friday_0100 = datetime(2024, 1, 5, 1, 0, tzinfo=timezone.utc)
    assert mi.check_maintenance_window(now=friday_0100) is True


def test_monday_is_allowed():
    mi, _ = _make_mi()
    monday = datetime(2024, 1, 1, 0, 15, tzinfo=timezone.utc)  # Jan 1 2024 = Monday
    assert mi.check_maintenance_window(now=monday) is True


# ─── Volatility regime ────────────────────────────────────────────────────────

def test_volatility_regime_optimal():
    mi, md = _make_mi()
    md.compute_atr_ratio.return_value = 1.0
    assert mi.compute_volatility_regime("BTCUSDT") == VolatilityRegime.OPTIMAL


def test_volatility_regime_too_calm():
    mi, md = _make_mi()
    md.compute_atr_ratio.return_value = 0.3
    assert mi.compute_volatility_regime("BTCUSDT") == VolatilityRegime.TOO_CALM


def test_volatility_regime_crisis():
    mi, md = _make_mi()
    md.compute_atr_ratio.return_value = 2.5
    assert mi.compute_volatility_regime("BTCUSDT") == VolatilityRegime.CRISIS


def test_volatility_regime_missing_data():
    mi, md = _make_mi()
    md.compute_atr_ratio.return_value = None
    assert mi.compute_volatility_regime("BTCUSDT") == VolatilityRegime.CRISIS


# ─── Confluence score ─────────────────────────────────────────────────────────

def test_confluence_score_all_signals():
    signal = MarketSignal(
        symbol="BTCUSDT", side=Side.LONG,
        confluence_score=0,
        bb_signal=True, rsi_signal=True, htf_signal=True,
        obi_signal=True, market_structure_signal=True,
        volume_signal=True, atr_regime_ok=True,
        spread_ok=True, volume_24h_ok=True,
        timestamp=datetime.now(timezone.utc),
    )
    mi, _ = _make_mi()
    score = mi.compute_confluence_score(signal)
    assert score == pytest.approx(10.0)


def test_confluence_score_no_signals():
    signal = MarketSignal(
        symbol="BTCUSDT", side=Side.LONG,
        confluence_score=0,
        bb_signal=False, rsi_signal=False, htf_signal=False,
        obi_signal=False, market_structure_signal=False,
        volume_signal=False, atr_regime_ok=False,
        spread_ok=False, volume_24h_ok=False,
        timestamp=datetime.now(timezone.utc),
    )
    mi, _ = _make_mi()
    score = mi.compute_confluence_score(signal)
    assert score == pytest.approx(0.0)


def test_confluence_score_partial():
    signal = MarketSignal(
        symbol="BTCUSDT", side=Side.LONG,
        confluence_score=0,
        bb_signal=True, rsi_signal=True, htf_signal=True,  # 2+2+2 = 6
        obi_signal=False, market_structure_signal=False,
        volume_signal=False, atr_regime_ok=False,
        spread_ok=True, volume_24h_ok=True,
        timestamp=datetime.now(timezone.utc),
    )
    mi, _ = _make_mi()
    score = mi.compute_confluence_score(signal)
    assert score == pytest.approx(6.0)
