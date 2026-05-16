"""Phase 2 — MarketData unit tests. All tests run against real implementation."""
import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from core.types import OHLCV, OrderBook, OrderBookLevel
from core.market_data import (
    MarketData,
    _compute_bollinger_bands,
    _compute_rsi,
    _compute_ema,
    _compute_atr,
    _compute_rolling_atrs,
    _compute_atr_ratio,
    _compute_obi,
    _detect_market_structure,
)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def make_candle(
    close: float, i: int = 0, high_off: float = 1.0, low_off: float = 1.0
) -> OHLCV:
    return OHLCV(
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=15 * i),
        open=close,
        high=close + high_off,
        low=close - low_off,
        close=close,
        volume=1000.0,
    )


def flat(n: int, price: float = 100.0) -> list[OHLCV]:
    return [make_candle(price, i, 0.0, 0.0) for i in range(n)]


def rising(n: int, start: float = 100.0, step: float = 1.0) -> list[OHLCV]:
    return [make_candle(start + i * step, i) for i in range(n)]


def falling(n: int, start: float = 150.0, step: float = 1.0) -> list[OHLCV]:
    return [make_candle(start - i * step, i) for i in range(n)]


def ranging(n: int, lo: float = 100.0, hi: float = 102.0) -> list[OHLCV]:
    """Alternating lo/hi closes with zero intra-candle range."""
    return [make_candle(lo if i % 2 == 0 else hi, i, 0.0, 0.0) for i in range(n)]


def make_ob(bid_vols: list[float], ask_vols: list[float]) -> OrderBook:
    bids = [OrderBookLevel(price=100.0 - i * 0.1, quantity=v) for i, v in enumerate(bid_vols)]
    asks = [OrderBookLevel(price=100.1 + i * 0.1, quantity=v) for i, v in enumerate(ask_vols)]
    return OrderBook(symbol="BTCUSDT", timestamp=datetime.now(timezone.utc), bids=bids, asks=asks)


# ─── OBI ──────────────────────────────────────────────────────────────────────

def test_obi_equal_volumes():
    ob = make_ob([10.0] * 10, [10.0] * 10)
    assert _compute_obi(ob, levels=10) == pytest.approx(0.5)


def test_obi_dominant_bids():
    ob = make_ob([60.0] * 10, [40.0] * 10)
    assert _compute_obi(ob, levels=10) == pytest.approx(0.6)


def test_obi_all_bids():
    ob = make_ob([10.0] * 10, [0.0] * 10)
    assert _compute_obi(ob, levels=10) == pytest.approx(1.0)


def test_obi_respects_level_limit():
    ob = make_ob([10.0] * 20, [10.0] * 20)
    assert _compute_obi(ob, levels=5) == pytest.approx(0.5)


def test_obi_empty_book_returns_half():
    ob = make_ob([], [])
    assert _compute_obi(ob) == pytest.approx(0.5)


# ─── Bollinger Bands ──────────────────────────────────────────────────────────

def test_bb_flat_series():
    result = _compute_bollinger_bands(flat(20, 100.0), period=20, std_mult=2.0)
    assert result is not None
    upper, middle, lower = result
    assert middle == pytest.approx(100.0)
    assert upper == pytest.approx(100.0)
    assert lower == pytest.approx(100.0)


def test_bb_alternating_series():
    # closes: 10×100 + 10×102 → mean=101, pop_std=1 → BB=(103, 101, 99)
    candles = ranging(20, lo=100.0, hi=102.0)
    upper, middle, lower = _compute_bollinger_bands(candles, period=20, std_mult=2.0)
    assert middle == pytest.approx(101.0)
    assert upper == pytest.approx(103.0)
    assert lower == pytest.approx(99.0)


def test_bb_uses_last_n_candles():
    early = flat(10, 200.0)
    recent = flat(20, 100.0)
    upper, middle, lower = _compute_bollinger_bands(early + recent, period=20, std_mult=2.0)
    assert middle == pytest.approx(100.0)


def test_bb_insufficient_data_returns_none():
    assert _compute_bollinger_bands(flat(5), period=20) is None


# ─── RSI ──────────────────────────────────────────────────────────────────────

def test_rsi_all_gains_returns_100():
    assert _compute_rsi(rising(20), period=14) == pytest.approx(100.0)


def test_rsi_all_losses_returns_0():
    assert _compute_rsi(falling(20), period=14) == pytest.approx(0.0)


def test_rsi_flat_returns_50():
    # No deltas → avg_gain=avg_loss=0 → defined as 50
    assert _compute_rsi(flat(20), period=14) == pytest.approx(50.0)


def test_rsi_insufficient_data_returns_none():
    assert _compute_rsi(flat(10), period=14) is None


def test_rsi_in_valid_range():
    candles = rising(30)
    rsi = _compute_rsi(candles, period=14)
    assert rsi is not None
    assert 0.0 <= rsi <= 100.0


# ─── EMA ──────────────────────────────────────────────────────────────────────

def test_ema_flat_series_equals_price():
    assert _compute_ema(flat(250, 100.0), period=200) == pytest.approx(100.0, rel=1e-5)


def test_ema_insufficient_data_returns_none():
    assert _compute_ema(flat(10), period=200) is None


def test_ema_lags_rising_price():
    candles = rising(40, start=100.0, step=1.0)
    ema = _compute_ema(candles, period=10)
    assert ema is not None
    assert ema < candles[-1].close


def test_ema_converges_to_constant():
    assert _compute_ema(flat(50, 200.0), period=20) == pytest.approx(200.0, rel=1e-3)


# ─── ATR ──────────────────────────────────────────────────────────────────────

def test_atr_constant_range():
    # high=close+2, low=close-2 → TR = max(4, 2, 2) = 4 → ATR = 4
    candles = [make_candle(100.0, i, 2.0, 2.0) for i in range(20)]
    assert _compute_atr(candles, period=14) == pytest.approx(4.0, rel=1e-6)


def test_atr_insufficient_data_returns_none():
    assert _compute_atr(flat(10), period=14) is None


def test_atr_positive():
    assert _compute_atr(rising(30), period=14) > 0.0


def test_rolling_atrs_length():
    candles = [make_candle(100.0, i, 2.0, 2.0) for i in range(30)]
    atrs = _compute_rolling_atrs(candles, period=14)
    # len(TRs) = 29, initial ATR from first 14 TRs, then 15 more
    assert len(atrs) == 16


# ─── ATR Ratio ────────────────────────────────────────────────────────────────

def test_atr_ratio_constant_volatility_equals_one():
    candles = [make_candle(100.0, i, 2.0, 2.0) for i in range(70)]
    ratio = _compute_atr_ratio(candles, atr_period=14, ma_period=50)
    assert ratio == pytest.approx(1.0, rel=1e-2)


def test_atr_ratio_insufficient_data_returns_none():
    assert _compute_atr_ratio(flat(30), atr_period=14, ma_period=50) is None


def test_atr_ratio_recent_calm_below_one():
    volatile = [make_candle(100.0, i, 10.0, 10.0) for i in range(65)]
    calm = [make_candle(100.0, 65 + i, 0.1, 0.1) for i in range(15)]
    ratio = _compute_atr_ratio(volatile + calm, atr_period=14, ma_period=50)
    assert ratio is not None
    assert ratio < 1.0


def test_atr_ratio_recent_spike_above_one():
    calm = [make_candle(100.0, i, 0.5, 0.5) for i in range(65)]
    volatile = [make_candle(100.0, 65 + i, 20.0, 20.0) for i in range(15)]
    ratio = _compute_atr_ratio(calm + volatile, atr_period=14, ma_period=50)
    assert ratio is not None
    assert ratio > 1.0


# ─── Market Structure ─────────────────────────────────────────────────────────

def _make_structure_candles(highs: list[float], lows: list[float]) -> list[OHLCV]:
    candles = []
    for i, (h, l) in enumerate(zip(highs, lows)):
        mid = (h + l) / 2
        candles.append(OHLCV(
            timestamp=datetime(2024, 1, 1) + timedelta(minutes=15 * i),
            open=mid, high=h, low=l, close=mid, volume=1000.0,
        ))
    return candles


def test_market_structure_hh_hl():
    n = 40
    highs = [100.0] * n
    lows = [98.0] * n
    highs[5] = 105.0   # pivot high 1
    lows[10] = 95.0    # pivot low 1
    highs[20] = 110.0  # pivot high 2 (Higher High)
    lows[25] = 97.0    # pivot low 2 (Higher Low)
    candles = _make_structure_candles(highs, lows)
    assert _detect_market_structure(candles) == "HH_HL"


def test_market_structure_lh_ll():
    n = 40
    highs = [100.0] * n
    lows = [98.0] * n
    highs[5] = 110.0   # pivot high 1
    lows[10] = 95.0    # pivot low 1
    highs[20] = 105.0  # pivot high 2 (Lower High)
    lows[25] = 92.0    # pivot low 2 (Lower Low)
    candles = _make_structure_candles(highs, lows)
    assert _detect_market_structure(candles) == "LH_LL"


def test_market_structure_unclear_returns_none():
    candles = flat(20)
    assert _detect_market_structure(candles) is None


# ─── Data Freshness ───────────────────────────────────────────────────────────

def test_data_fresh_recent_update():
    md = MarketData(exchange=MagicMock(), symbols=["BTCUSDT"])
    md._last_update["BTCUSDT"] = datetime.now(timezone.utc)
    assert md.is_data_fresh("BTCUSDT", max_age_secs=30) is True


def test_data_stale_old_update():
    md = MarketData(exchange=MagicMock(), symbols=["BTCUSDT"])
    md._last_update["BTCUSDT"] = datetime.now(timezone.utc) - timedelta(seconds=31)
    assert md.is_data_fresh("BTCUSDT", max_age_secs=30) is False


def test_data_fresh_no_update_at_all():
    md = MarketData(exchange=MagicMock(), symbols=["BTCUSDT"])
    assert md.is_data_fresh("BTCUSDT", max_age_secs=30) is False


# ─── Volume Ratio ─────────────────────────────────────────────────────────────

def _vol_candle(i: int, volume: float) -> OHLCV:
    return OHLCV(
        timestamp=datetime(2024, 1, 1) + timedelta(minutes=15 * i),
        open=100.0, high=101.0, low=99.0, close=100.0, volume=volume,
    )


def test_volume_ratio_above_threshold():
    candles = [_vol_candle(i, 100.0) for i in range(20)] + [_vol_candle(20, 150.0)]
    md = MarketData(exchange=MagicMock(), symbols=["BTCUSDT"])
    md._candles_15m["BTCUSDT"] = candles
    ratio = md.compute_volume_ratio("BTCUSDT")
    assert ratio == pytest.approx(1.5)


def test_volume_ratio_below_threshold():
    candles = [_vol_candle(i, 100.0) for i in range(20)] + [_vol_candle(20, 80.0)]
    md = MarketData(exchange=MagicMock(), symbols=["BTCUSDT"])
    md._candles_15m["BTCUSDT"] = candles
    ratio = md.compute_volume_ratio("BTCUSDT")
    assert ratio == pytest.approx(0.8)


def test_volume_ratio_insufficient_data():
    md = MarketData(exchange=MagicMock(), symbols=["BTCUSDT"])
    md._candles_15m["BTCUSDT"] = flat(5)
    assert md.compute_volume_ratio("BTCUSDT") is None
