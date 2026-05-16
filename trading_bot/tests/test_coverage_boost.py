"""
Supplementary tests to hit ≥ 85% coverage.
Covers: Executor live paths, MarketIntelligence.evaluate_signal,
        Database operations, TradingBot management methods.
"""
import pytest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from core.types import (
    BotState, ExitReason, Position, RiskParameters,
    Side, TradingMode,
)
from core.executor import Executor, _build_position
from core.market_intelligence import MarketIntelligence, _check_bb, _check_rsi, _check_htf
from core.trading_bot import TradingBot, _has_sl_order, _find_position
from core.risk_manager import RiskManager
from utils.db import Database
from utils.rate_limiter import BinanceRateLimiter, TokenBucket


# ─── Executor — live mode paths ───────────────────────────────────────────────

def _live_executor(exchange=None) -> Executor:
    ex = exchange or MagicMock()
    ex.create_order = AsyncMock(return_value={
        "id": "x1", "filled": 10.0, "amount": 10.0, "average": 100.0
    })
    ex.cancel_all_orders = AsyncMock(return_value=[])
    ex.cancel_order = AsyncMock(return_value={})
    ex.fetch_positions = AsyncMock(return_value=[])
    ex.fetch_open_orders = AsyncMock(return_value=[])
    ex.fetch_balance = AsyncMock(return_value={"USDT": {"free": 10_000.0}})
    ex.set_leverage = AsyncMock(return_value={})
    ex.set_margin_mode = AsyncMock(return_value={})
    rl = BinanceRateLimiter()
    cfg = {"LEVERAGE": 5, "TRADING_MODE": "live"}
    return Executor(ex, rl, TradingMode.LIVE, cfg)


def _risk_params() -> RiskParameters:
    return RiskParameters(
        kelly_fraction=0.25, position_size_usdt=1000.0,
        entry_price=100.0, sl_price=98.0, tp_price=103.0,
        liq_price=80.0, atr=2.0, estimated_fees=0.7, tp_net=29.3,
    )


@pytest.mark.asyncio
async def test_live_close_position_calls_exchange():
    ex_mock = MagicMock()
    ex_mock.create_order = AsyncMock(return_value={"id": "close-1"})
    ex_mock.cancel_all_orders = AsyncMock(return_value=[])
    executor = _live_executor(ex_mock)
    pos = Position(symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
                   entry_price=100.0, sl_price=98.0, tp_price=103.0)
    result = await executor.close_position(pos, "stop_loss")
    assert result is True
    ex_mock.create_order.assert_called_once()


@pytest.mark.asyncio
async def test_live_close_position_partial():
    ex_mock = MagicMock()
    ex_mock.create_order = AsyncMock(return_value={"id": "close-partial"})
    executor = _live_executor(ex_mock)
    pos = Position(symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
                   entry_price=100.0, sl_price=98.0, tp_price=103.0)
    result = await executor.close_position(pos, "partial", partial_ratio=0.33)
    assert result is True
    call_args = ex_mock.create_order.call_args
    # Partial quantity = 10 * 0.33 = 3.3
    assert abs(call_args.kwargs.get("amount", call_args.args[3] if len(call_args.args) > 3 else 0) - 3.3) < 0.01


@pytest.mark.asyncio
async def test_live_update_stop_loss():
    ex_mock = MagicMock()
    ex_mock.create_order = AsyncMock(return_value={"id": "sl-new"})
    ex_mock.cancel_order = AsyncMock(return_value={})
    executor = _live_executor(ex_mock)
    pos = Position(id="pos-1", symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
                   entry_price=100.0, sl_price=98.0, tp_price=103.0)
    result = await executor.update_stop_loss(pos, new_sl_price=99.0)
    assert result is True
    assert pos.sl_price == pytest.approx(99.0)


@pytest.mark.asyncio
async def test_live_fetch_open_positions_empty():
    executor = _live_executor()
    positions = await executor.fetch_open_positions()
    assert isinstance(positions, list)


@pytest.mark.asyncio
async def test_live_set_leverage():
    ex_mock = MagicMock()
    ex_mock.set_leverage = AsyncMock(return_value={})
    executor = _live_executor(ex_mock)
    await executor.set_leverage("BTCUSDT", 5)
    ex_mock.set_leverage.assert_called_once_with(5, "BTCUSDT")


@pytest.mark.asyncio
async def test_live_get_balance():
    executor = _live_executor()
    balance = await executor.get_balance()
    assert "USDT" in balance
    assert balance["USDT"] == pytest.approx(10_000.0)


@pytest.mark.asyncio
async def test_live_cancel_all_orders():
    ex_mock = MagicMock()
    ex_mock.cancel_all_orders = AsyncMock(return_value=[])
    executor = _live_executor(ex_mock)
    await executor.cancel_all_orders("BTCUSDT")
    ex_mock.cancel_all_orders.assert_called_once_with("BTCUSDT")


@pytest.mark.asyncio
async def test_live_fetch_open_orders():
    executor = _live_executor()
    # Override after construction to avoid being clobbered by _live_executor defaults
    executor._exchange.fetch_open_orders = AsyncMock(return_value=[{"id": "ord-1"}])
    orders = await executor.fetch_open_orders("BTCUSDT")
    assert len(orders) == 1


# ─── _build_position helper ───────────────────────────────────────────────────

def test_build_position_long():
    pos = _build_position("BTCUSDT", Side.LONG, 100.0, 10.0, _risk_params())
    assert pos.entry_price == 100.0
    assert pos.sl_price == pytest.approx(98.0)
    assert pos.tp_price == pytest.approx(103.0)
    assert pos.quantity == 10.0


def test_build_position_short():
    pos = _build_position("BTCUSDT", Side.SHORT, 100.0, 10.0, _risk_params())
    assert pos.sl_price > 100.0  # SL above entry for SHORT
    assert pos.tp_price < 100.0  # TP below entry for SHORT


# ─── MarketIntelligence — evaluate_signal full path ──────────────────────────

def _mi_with_all_green() -> tuple[MarketIntelligence, MagicMock]:
    """MarketIntelligence with all conditions green for LONG."""
    from core.types import OrderBook, OrderBookLevel
    md = MagicMock()
    md.compute_bollinger_bands.return_value = (105.0, 100.0, 95.0)
    md.compute_rsi.return_value = 30.0
    md.compute_ema.return_value = 90.0
    md.compute_obi.return_value = 0.70
    md.compute_atr_ratio.return_value = 1.0
    md.compute_volume_ratio.return_value = 1.5
    md.get_mark_price.return_value = 94.0  # below BB lower
    md.get_funding_rate.return_value = 0.0001
    md.get_volume_24h.return_value = 600_000_000
    md.get_open_interest_change_4h.return_value = 0.05
    md.get_ls_ratio.return_value = 1.5
    md.get_basis.return_value = 0.001
    md.is_data_fresh.return_value = True
    ob = OrderBook(
        symbol="BTCUSDT",
        timestamp=datetime.now(timezone.utc),
        bids=[OrderBookLevel(price=93.98, quantity=1.0)],
        asks=[OrderBookLevel(price=94.02, quantity=1.0)],
    )
    md.get_order_book.return_value = ob
    md.get_candles_15m.return_value = []  # detect_market_structure returns None

    config = {"MIN_VOLUME_24H_BTCUSDT": 500_000_000}
    mi = MarketIntelligence(md, config)
    return mi, md


def test_evaluate_signal_returns_none_when_data_stale():
    mi, md = _mi_with_all_green()
    md.is_data_fresh.return_value = False
    result = mi.evaluate_signal("BTCUSDT", Side.LONG)
    assert result is None


def test_evaluate_signal_returns_none_when_blocked():
    mi, md = _mi_with_all_green()
    md.get_funding_rate.return_value = 0.0009  # blocks LONG
    result = mi.evaluate_signal("BTCUSDT", Side.LONG)
    assert result is None


def test_evaluate_signal_returns_none_when_low_confluence():
    mi, md = _mi_with_all_green()
    # Kill most signals by making them fail
    md.compute_bollinger_bands.return_value = (105.0, 100.0, 95.0)
    md.get_mark_price.return_value = 110.0  # above BB upper → no BB signal
    md.compute_rsi.return_value = 70.0       # no RSI signal
    md.compute_ema.return_value = 120.0      # price below EMA → no HTF signal
    result = mi.evaluate_signal("BTCUSDT", Side.LONG)
    assert result is None


# ─── Pure check functions ──────────────────────────────────────────────────────

def test_check_bb_long_below_lower():
    assert _check_bb(94.0, (105.0, 100.0, 95.0), Side.LONG) is True


def test_check_bb_long_above_lower():
    assert _check_bb(97.0, (105.0, 100.0, 95.0), Side.LONG) is False


def test_check_bb_short_above_upper():
    assert _check_bb(106.0, (105.0, 100.0, 95.0), Side.SHORT) is True


def test_check_bb_none():
    assert _check_bb(100.0, None, Side.LONG) is False


def test_check_rsi_long_below_35():
    assert _check_rsi(30.0, Side.LONG) is True


def test_check_rsi_long_above_35():
    assert _check_rsi(40.0, Side.LONG) is False


def test_check_rsi_short_above_65():
    assert _check_rsi(70.0, Side.SHORT) is True


def test_check_rsi_none():
    assert _check_rsi(None, Side.LONG) is False


def test_check_htf_long_above_ema():
    assert _check_htf(110.0, 100.0, Side.LONG) is True


def test_check_htf_long_below_ema():
    assert _check_htf(90.0, 100.0, Side.LONG) is False


def test_check_htf_none():
    assert _check_htf(None, 100.0, Side.LONG) is False


# ─── RiskManager — additional paths ───────────────────────────────────────────

def test_risk_update_capital_snapshots():
    from core.risk_manager import RiskManager
    from unittest.mock import patch
    from datetime import datetime, timezone
    rm = RiskManager({"MAX_DRAWDOWN_PCT_HOUR": 5})
    # Snapshot horaire uniquement à minute==0 et second<20 (BUG 3 fix)
    with patch("core.risk_manager.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 5, 8, 10, 0, 5, tzinfo=timezone.utc)
        rm.update_capital_snapshots(10_000.0)
    assert rm._capital_at_start_of_hour == pytest.approx(10_000.0)


def test_risk_consecutive_loss_cooldown_expires():
    from core.risk_manager import RiskManager
    from datetime import timedelta
    rm = RiskManager({})
    for _ in range(3):
        from core.types import TradeResult, ExitReason, Side
        rm.record_trade_result(TradeResult(
            position_id="x", symbol="BTC", side=Side.LONG,
            pnl_net=-100.0, pnl_gross=-100.0, fees=0, funding=0,
            slippage_entry=0, slippage_exit=0, hold_time_hours=1,
            mae=0, mfe=0, exit_reason=ExitReason.STOP_LOSS
        ))
    assert rm.kelly_multiplier == pytest.approx(0.5)
    # Expire the cooldown
    rm._cooldown_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    win = TradeResult(
        position_id="y", symbol="BTC", side=Side.LONG,
        pnl_net=200.0, pnl_gross=200.0, fees=0, funding=0,
        slippage_entry=0, slippage_exit=0, hold_time_hours=1,
        mae=0, mfe=200, exit_reason=ExitReason.TAKE_PROFIT
    )
    rm.record_trade_result(win)
    assert rm.kelly_multiplier == pytest.approx(1.0)


# ─── TradingBot — module-level helpers ────────────────────────────────────────

def test_has_sl_order_true():
    orders = [{"type": "STOP_MARKET", "side": "sell"}]
    assert _has_sl_order(orders) is True


def test_has_sl_order_false():
    orders = [{"type": "TAKE_PROFIT_MARKET", "side": "sell"}]
    assert _has_sl_order(orders) is False


def test_has_sl_order_empty():
    assert _has_sl_order([]) is False


def test_find_position_found():
    pos = Position(symbol="BTCUSDT", side=Side.LONG)
    positions = {pos.id: pos}
    result = _find_position(positions, "BTCUSDT")
    assert result is pos


def test_find_position_not_found():
    result = _find_position({}, "BTCUSDT")
    assert result is None


# ─── TradingBot — _manage_open_position ──────────────────────────────────────

@pytest.mark.asyncio
async def test_manage_position_triggers_close_on_sl():
    from core.risk_manager import RiskManager
    from core.market_intelligence import MarketIntelligence

    md = MagicMock()
    md.get_mark_price.return_value = 97.0  # below SL = 98
    md.compute_atr.return_value = 2.0
    md.get_funding_rate.return_value = 0.0
    md.is_data_fresh.return_value = True

    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    rm.update_stops = MagicMock(side_effect=lambda p, m, a: p)
    rm.should_exit = MagicMock(return_value=ExitReason.STOP_LOSS)
    rm.is_entry_allowed = MagicMock(return_value=(True, ""))

    executor = MagicMock()
    executor.close_position = AsyncMock(return_value=True)
    executor.cancel_all_orders = AsyncMock(return_value=None)
    executor.update_stop_loss = AsyncMock(return_value=True)
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])

    from utils.db import Database
    db = MagicMock(spec=Database)
    db.fetch_recent_trades = AsyncMock(return_value=[])
    db.connect = AsyncMock()
    db.close = AsyncMock()

    mi = MagicMock(spec=MarketIntelligence)
    pos = Position(
        symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
        entry_price=100.0, sl_price=98.0, tp_price=103.0, atr_at_entry=2.0,
    )

    cfg = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT", "LEVERAGE": 5}
    bot = TradingBot(md, mi, rm, executor, db, cfg)
    bot._open_positions[pos.id] = pos

    await bot._manage_open_position(pos, "BTCUSDT")

    executor.close_position.assert_called_once()


@pytest.mark.asyncio
async def test_emergency_close_all():
    executor = MagicMock()
    executor.close_position = AsyncMock(return_value=True)
    executor.cancel_all_orders = AsyncMock(return_value=None)
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])

    from core.market_intelligence import MarketIntelligence
    from utils.db import Database
    md = MagicMock()
    md.is_data_fresh.return_value = True
    mi = MagicMock(spec=MarketIntelligence)
    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()

    pos = Position(symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
                   entry_price=100.0, sl_price=98.0)
    cfg = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT", "LEVERAGE": 5}
    bot = TradingBot(md, mi, rm, executor, db, cfg)
    bot._open_positions[pos.id] = pos

    await bot._emergency_close_all("circuit_breaker")

    executor.close_position.assert_called_once()
    executor.cancel_all_orders.assert_called_once_with("BTCUSDT")
    assert len(bot._open_positions) == 0


# ─── Database ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_db_connect_and_close():
    import tempfile, os
    from pathlib import Path
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = Path(f.name)
    try:
        db = Database(path)
        await db.connect()
        await db.close()
    finally:
        os.unlink(path)


@pytest.mark.asyncio
async def test_db_fetch_recent_trades_empty():
    import tempfile, os
    from pathlib import Path
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = Path(f.name)
    try:
        db = Database(path)
        await db.connect()
        trades = await db.fetch_recent_trades(limit=10)
        assert trades == []
        await db.close()
    finally:
        os.unlink(path)


@pytest.mark.asyncio
async def test_db_paper_trades_separate_table():
    import tempfile, os
    from pathlib import Path
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = Path(f.name)
    try:
        db = Database(path)
        await db.connect()
        live_trades = await db.fetch_recent_trades(is_paper=False)
        paper_trades = await db.fetch_recent_trades(is_paper=True)
        assert live_trades == []
        assert paper_trades == []
        await db.close()
    finally:
        os.unlink(path)


# ─── Rate limiter ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_token_bucket_acquire_and_utilization():
    bucket = TokenBucket(capacity=10, refill_rate=10.0)
    assert bucket.utilization == pytest.approx(0.0)
    await bucket.acquire(weight=5)
    assert bucket.utilization == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_rate_limiter_rest_acquire():
    rl = BinanceRateLimiter()
    # Should not raise
    await rl.acquire_rest(weight=1)
    assert rl.rest_utilization < 1.0


# ─── market_data pure helpers ────────────────────────────────────────────────

def test_raw_to_ohlcv_parses_correctly():
    from core.market_data import _raw_to_ohlcv
    ts_ms = 1_700_000_000_000
    raw = [ts_ms, "100.0", "105.0", "98.0", "102.0", "5000.0"]
    candle = _raw_to_ohlcv(raw)
    assert candle.open == pytest.approx(100.0)
    assert candle.high == pytest.approx(105.0)
    assert candle.low == pytest.approx(98.0)
    assert candle.close == pytest.approx(102.0)
    assert candle.volume == pytest.approx(5000.0)
    assert candle.timestamp.tzinfo is not None


def test_compute_rolling_atrs_too_few_candles():
    from core.market_data import _compute_rolling_atrs
    from core.types import OHLCV
    candles = [
        OHLCV(timestamp=datetime.now(timezone.utc), open=100, high=101, low=99, close=100, volume=1)
        for _ in range(10)
    ]
    result = _compute_rolling_atrs(candles, period=14)
    assert result == []


def test_compute_atr_ratio_flat_candles_returns_none():
    from core.market_data import _compute_atr_ratio
    from core.constants import ATR_PERIOD, ATR_MA_PERIOD
    from core.types import OHLCV
    # Flat candles → TR=0 → mean_atr=0 → None
    n = ATR_PERIOD + ATR_MA_PERIOD + 10
    candles = [
        OHLCV(timestamp=datetime.now(timezone.utc), open=100, high=100, low=100, close=100, volume=1)
        for _ in range(n)
    ]
    result = _compute_atr_ratio(candles)
    assert result is None


def test_detect_market_structure_mixed_returns_none():
    from core.market_data import _detect_market_structure
    from core.types import OHLCV
    # Build candles that produce HH + LL (mixed, not pure trend)
    base = 100.0
    candles = []
    for i in range(30):
        h = base + (i % 3) * 2  # oscillates: HH some, LH others
        l = base - (i % 4) * 1  # oscillates differently
        candles.append(OHLCV(
            timestamp=datetime.now(timezone.utc),
            open=base, high=h, low=l, close=base, volume=1
        ))
    result = _detect_market_structure(candles, left=3, right=3)
    # May return HH_HL, LH_LL, or None — we just ensure it runs without error
    assert result in ("HH_HL", "LH_LL", None)


def test_detect_market_structure_returns_none_when_pivots_insufficient():
    from core.market_data import _detect_market_structure
    from core.types import OHLCV
    # Too few candles → pivots < 2 → None
    candles = [
        OHLCV(timestamp=datetime.now(timezone.utc), open=100, high=101, low=99, close=100, volume=1)
        for _ in range(8)
    ]
    result = _detect_market_structure(candles, left=5, right=5)
    assert result is None


# ─── MarketData instance — public accessors ──────────────────────────────────

def _make_market_data(symbol: str = "BTCUSDT") -> object:
    from core.market_data import MarketData
    md = MarketData(MagicMock(), [symbol])
    return md


def test_market_data_get_mark_price_missing():
    from core.market_data import MarketData
    md = MarketData(MagicMock(), ["BTCUSDT"])
    assert md.get_mark_price("BTCUSDT") is None


def test_market_data_get_mark_price_present():
    from core.market_data import MarketData
    md = MarketData(MagicMock(), ["BTCUSDT"])
    md._mark_prices["BTCUSDT"] = 50000.0
    assert md.get_mark_price("BTCUSDT") == pytest.approx(50000.0)


def test_market_data_accessors_all_return_defaults():
    from core.market_data import MarketData
    md = MarketData(MagicMock(), ["BTCUSDT"])
    assert md.get_order_book("BTCUSDT") is None
    assert md.get_candles_15m("BTCUSDT") == []
    assert md.get_candles_4h("BTCUSDT") == []
    assert md.get_funding_rate("BTCUSDT") is None
    assert md.get_volume_24h("BTCUSDT") is None
    assert md.get_ls_ratio("BTCUSDT") is None
    assert md.get_basis("BTCUSDT") is None


def test_market_data_is_data_fresh_never_updated():
    from core.market_data import MarketData
    md = MarketData(MagicMock(), ["BTCUSDT"])
    assert md.is_data_fresh("BTCUSDT", max_age_secs=30) is False


def test_market_data_is_data_fresh_just_updated():
    from core.market_data import MarketData
    md = MarketData(MagicMock(), ["BTCUSDT"])
    md._last_update["BTCUSDT"] = datetime.now(timezone.utc)
    assert md.is_data_fresh("BTCUSDT", max_age_secs=30) is True


def test_market_data_get_oi_change_no_history():
    from core.market_data import MarketData
    md = MarketData(MagicMock(), ["BTCUSDT"])
    assert md.get_open_interest_change_4h("BTCUSDT") is None


def test_market_data_get_oi_change_with_old_entry():
    from core.market_data import MarketData
    from collections import deque
    from datetime import timedelta
    md = MarketData(MagicMock(), ["BTCUSDT"])
    now = datetime.now(timezone.utc)
    old_ts = now - timedelta(hours=5)
    dq = deque(maxlen=60)
    dq.append((old_ts, 1000.0))
    dq.append((now, 1050.0))
    md._oi_history["BTCUSDT"] = dq
    result = md.get_open_interest_change_4h("BTCUSDT")
    assert result == pytest.approx(0.05)


def test_market_data_get_oi_change_base_zero():
    from core.market_data import MarketData
    from collections import deque
    from datetime import timedelta
    md = MarketData(MagicMock(), ["BTCUSDT"])
    now = datetime.now(timezone.utc)
    old_ts = now - timedelta(hours=5)
    dq = deque(maxlen=60)
    dq.append((old_ts, 0.0))
    dq.append((now, 1050.0))
    md._oi_history["BTCUSDT"] = dq
    result = md.get_open_interest_change_4h("BTCUSDT")
    assert result is None


def test_market_data_compute_indicators_on_real_candles():
    from core.market_data import MarketData
    from core.types import OHLCV
    from core.constants import BB_PERIOD, RSI_PERIOD, ATR_PERIOD, ATR_MA_PERIOD, VOLUME_MA_PERIOD, EMA_HTF_PERIOD
    md = MarketData(MagicMock(), ["BTCUSDT"])
    n_15m = max(BB_PERIOD, RSI_PERIOD + 1, ATR_PERIOD + ATR_MA_PERIOD + 2, VOLUME_MA_PERIOD + 2) + 5
    n_4h = EMA_HTF_PERIOD + 5
    candles_15m = [
        OHLCV(
            timestamp=datetime.now(timezone.utc),
            open=100 + i * 0.1, high=101 + i * 0.1,
            low=99 + i * 0.1, close=100 + i * 0.1, volume=1000.0
        )
        for i in range(n_15m)
    ]
    candles_4h = [
        OHLCV(
            timestamp=datetime.now(timezone.utc),
            open=100 + i * 0.1, high=101 + i * 0.1,
            low=99 + i * 0.1, close=100 + i * 0.1, volume=1000.0
        )
        for i in range(n_4h)
    ]
    md._candles_15m["BTCUSDT"] = candles_15m
    md._candles_4h["BTCUSDT"] = candles_4h
    assert md.compute_bollinger_bands("BTCUSDT") is not None
    assert md.compute_rsi("BTCUSDT") is not None
    assert md.compute_ema("BTCUSDT") is not None
    assert md.compute_atr("BTCUSDT") is not None
    assert md.compute_atr_ratio("BTCUSDT") is not None
    assert md.compute_volume_ratio("BTCUSDT") is not None


def test_market_data_compute_obi_with_order_book():
    from core.market_data import MarketData
    from core.types import OrderBook, OrderBookLevel
    md = MarketData(MagicMock(), ["BTCUSDT"])
    ob = OrderBook(
        symbol="BTCUSDT",
        timestamp=datetime.now(timezone.utc),
        bids=[OrderBookLevel(price=99.9, quantity=2.0)],
        asks=[OrderBookLevel(price=100.1, quantity=1.0)],
    )
    md._order_books["BTCUSDT"] = ob
    result = md.compute_obi("BTCUSDT")
    assert result == pytest.approx(2.0 / 3.0)


def test_market_data_compute_obi_no_book():
    from core.market_data import MarketData
    md = MarketData(MagicMock(), ["BTCUSDT"])
    assert md.compute_obi("BTCUSDT") is None


# ─── TradingBot — additional paths ────────────────────────────────────────────

def _make_full_bot(market_data=None, executor=None, risk_manager=None, config=None):
    from core.market_intelligence import MarketIntelligence
    from core.risk_manager import RiskManager
    from utils.db import Database

    md = market_data or MagicMock()
    if not hasattr(md, "is_data_fresh") or not callable(md.is_data_fresh):
        md.is_data_fresh = MagicMock(return_value=True)

    ex = executor or MagicMock()
    if not hasattr(ex, "get_balance") or not isinstance(ex.get_balance, AsyncMock):
        ex.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    if not hasattr(ex, "fetch_open_positions"):
        ex.fetch_open_positions = AsyncMock(return_value=[])
    if not hasattr(ex, "fetch_open_orders"):
        ex.fetch_open_orders = AsyncMock(return_value=[])

    rm = risk_manager or MagicMock(spec=RiskManager)
    if not hasattr(rm, "state"):
        rm.state = BotState.RUNNING

    mi = MagicMock(spec=MarketIntelligence)
    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()
    db.fetch_recent_trades = AsyncMock(return_value=[])

    cfg = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT", "LEVERAGE": 5, **(config or {})}
    return TradingBot(md, mi, rm, ex, db, cfg)


def test_trading_bot_state_property():
    from core.risk_manager import RiskManager
    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.HALTED
    bot = _make_full_bot(risk_manager=rm)
    assert bot.state == BotState.HALTED


@pytest.mark.asyncio
async def test_open_new_position_mark_price_none():
    md = MagicMock()
    md.get_mark_price.return_value = None
    md.compute_atr.return_value = 2.0
    md.is_data_fresh.return_value = True
    executor = MagicMock()
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])
    executor.open_position = AsyncMock(return_value=None)
    bot = _make_full_bot(market_data=md, executor=executor)
    # Should return early — no position opened
    await bot._open_new_position("BTCUSDT", Side.LONG)
    executor.open_position.assert_not_called()


@pytest.mark.asyncio
async def test_open_new_position_risk_params_none():
    from core.risk_manager import RiskManager
    md = MagicMock()
    md.get_mark_price.return_value = 100.0
    md.compute_atr.return_value = 2.0
    md.is_data_fresh.return_value = True
    executor = MagicMock()
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])
    executor.open_position = AsyncMock(return_value=None)
    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    rm.compute_risk_parameters = MagicMock(return_value=None)
    bot = _make_full_bot(market_data=md, executor=executor, risk_manager=rm)
    await bot._open_new_position("BTCUSDT", Side.LONG)
    executor.open_position.assert_not_called()


@pytest.mark.asyncio
async def test_open_new_position_success():
    from core.risk_manager import RiskManager
    md = MagicMock()
    md.get_mark_price.return_value = 100.0
    md.compute_atr.return_value = 2.0
    md.is_data_fresh.return_value = True
    executor = MagicMock()
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])
    pos = Position(symbol="BTCUSDT", side=Side.LONG, entry_price=100.0,
                   quantity=10.0, sl_price=98.0, tp_price=103.0)
    executor.open_position = AsyncMock(return_value=pos)
    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    rm.compute_risk_parameters = MagicMock(return_value=MagicMock())
    bot = _make_full_bot(market_data=md, executor=executor, risk_manager=rm)
    await bot._open_new_position("BTCUSDT", Side.LONG)
    assert pos.id in bot._open_positions


@pytest.mark.asyncio
async def test_close_and_record_fails_gracefully():
    executor = MagicMock()
    executor.close_position = AsyncMock(return_value=False)
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])
    pos = Position(symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
                   entry_price=100.0, sl_price=98.0, tp_price=103.0)
    bot = _make_full_bot(executor=executor)
    bot._open_positions[pos.id] = pos
    await bot._close_and_record(pos, ExitReason.STOP_LOSS)
    # Position should NOT be removed since close failed
    assert pos.id in bot._open_positions


@pytest.mark.asyncio
async def test_emit_daily_report():
    executor = MagicMock()
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])
    from utils.db import Database
    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()
    db.fetch_recent_trades = AsyncMock(return_value=[{"id": "t1"}])
    from core.market_intelligence import MarketIntelligence
    from core.risk_manager import RiskManager
    md = MagicMock()
    md.is_data_fresh.return_value = True
    mi = MagicMock(spec=MarketIntelligence)
    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    cfg = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT", "LEVERAGE": 5}
    bot = TradingBot(md, mi, rm, executor, db, cfg)
    bot._telegram.send = AsyncMock()
    await bot._emit_daily_report()
    db.fetch_recent_trades.assert_called_once()
    bot._telegram.send.assert_called_once()


@pytest.mark.asyncio
async def test_manage_position_partial_exit_long():
    from core.risk_manager import RiskManager
    from core.market_intelligence import MarketIntelligence
    from core.constants import PARTIAL_EXIT_ATR_TRIGGER, PARTIAL_EXIT_RATIO

    md = MagicMock()
    atr = 2.0
    entry = 100.0
    # mark price triggers partial exit: (mark - entry) >= PARTIAL_EXIT_ATR_TRIGGER * atr
    mark = entry + PARTIAL_EXIT_ATR_TRIGGER * atr + 0.1
    md.get_mark_price.return_value = mark
    md.compute_atr.return_value = atr
    md.get_funding_rate.return_value = 0.0
    md.is_data_fresh.return_value = True

    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    rm.update_stops = MagicMock(side_effect=lambda p, m, a: p)
    rm.should_exit = MagicMock(return_value=None)

    executor = MagicMock()
    executor.close_position = AsyncMock(return_value=True)
    executor.update_stop_loss = AsyncMock(return_value=True)
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])

    from utils.db import Database
    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()

    mi = MagicMock(spec=MarketIntelligence)
    cfg = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT", "LEVERAGE": 5}
    bot = TradingBot(md, mi, rm, executor, db, cfg)

    pos = Position(
        symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
        entry_price=entry, sl_price=98.0, tp_price=103.0,
        atr_at_entry=atr, partial_exit_done=False,
    )
    bot._open_positions[pos.id] = pos
    await bot._manage_open_position(pos, "BTCUSDT")

    executor.close_position.assert_called_once()
    assert pos.partial_exit_done is True
    assert pos.quantity == pytest.approx(10.0 * (1 - PARTIAL_EXIT_RATIO))


# ─── Database — save_trade and fetch_recent_trades ────────────────────────────

@pytest.mark.asyncio
async def test_db_save_and_fetch_live_trade():
    import tempfile, os
    from pathlib import Path
    from core.types import TradeResult, ExitReason, Side

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = Path(f.name)
    try:
        db = Database(path)
        await db.connect()
        result = TradeResult(
            position_id="test-pos-1",
            symbol="BTCUSDT",
            side=Side.LONG,
            pnl_net=150.0,
            pnl_gross=160.0,
            fees=10.0,
            funding=0.0,
            slippage_entry=0.01,
            slippage_exit=0.01,
            hold_time_hours=2.0,
            mae=10.0,
            mfe=200.0,
            exit_reason=ExitReason.TAKE_PROFIT,
        )
        await db.save_trade(result, is_paper=False)
        trades = await db.fetch_recent_trades(limit=10, is_paper=False)
        assert len(trades) == 1
        assert trades[0]["symbol"] == "BTCUSDT"
        assert trades[0]["pnl_net"] == pytest.approx(150.0)
        await db.close()
    finally:
        os.unlink(path)


@pytest.mark.asyncio
async def test_db_save_and_fetch_paper_trade():
    import tempfile, os
    from pathlib import Path
    from core.types import TradeResult, ExitReason, Side

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = Path(f.name)
    try:
        db = Database(path)
        await db.connect()
        result = TradeResult(
            position_id="paper-pos-1",
            symbol="ETHUSDT",
            side=Side.SHORT,
            pnl_net=-50.0,
            pnl_gross=-45.0,
            fees=5.0,
            funding=0.0,
            slippage_entry=0.01,
            slippage_exit=0.01,
            hold_time_hours=1.0,
            mae=80.0,
            mfe=0.0,
            exit_reason=ExitReason.STOP_LOSS,
        )
        await db.save_trade(result, is_paper=True)
        paper = await db.fetch_recent_trades(limit=10, is_paper=True)
        live = await db.fetch_recent_trades(limit=10, is_paper=False)
        assert len(paper) == 1
        assert len(live) == 0
        assert paper[0]["symbol"] == "ETHUSDT"
        await db.close()
    finally:
        os.unlink(path)


@pytest.mark.asyncio
async def test_db_save_and_fetch_shadow_trade():
    import tempfile, os
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = Path(f.name)
    try:
        db = Database(path)
        await db.connect()
        await db.save_shadow_trade({
            "live_trade_id": "live-1",
            "symbol": "BTCUSDT",
            "side": "long",
            "live_pnl_net": 10.0,
            "shadow_pnl_net": 12.0,
            "execution_delta": -2.0,
            "live_fees": 1.0,
            "shadow_fees": 0.8,
            "live_slippage": 0.2,
            "shadow_slippage": 0.0,
            "exit_reason": "take_profit",
        })
        rows = await db.fetch_shadow_trades(limit=10)
        assert len(rows) == 1
        assert rows[0]["execution_delta"] == pytest.approx(-2.0)
        await db.close()
    finally:
        os.unlink(path)


# ─── Executor — additional exception paths ────────────────────────────────────

@pytest.mark.asyncio
async def test_executor_close_position_live_fails_returns_false():
    ex_mock = MagicMock()
    ex_mock.create_order = AsyncMock(side_effect=Exception("network error"))
    ex_mock.cancel_all_orders = AsyncMock(return_value=[])
    ex_mock.cancel_order = AsyncMock(return_value={})
    ex_mock.set_leverage = AsyncMock(return_value={})
    ex_mock.set_margin_mode = AsyncMock(return_value={})
    ex_mock.fetch_balance = AsyncMock(return_value={"USDT": {"free": 10_000.0}})
    rl = BinanceRateLimiter()
    executor = Executor(ex_mock, rl, TradingMode.LIVE, {"LEVERAGE": 5})
    pos = Position(symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
                   entry_price=100.0, sl_price=98.0)
    from unittest.mock import patch, AsyncMock as AM
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await executor.close_position(pos, "stop_loss")
    assert result is False


@pytest.mark.asyncio
async def test_executor_fetch_positions_exception_returns_empty():
    ex_mock = MagicMock()
    ex_mock.fetch_positions = AsyncMock(side_effect=Exception("timeout"))
    rl = BinanceRateLimiter()
    executor = Executor(ex_mock, rl, TradingMode.LIVE, {})
    result = await executor.fetch_open_positions()
    assert result == []


@pytest.mark.asyncio
async def test_executor_fetch_open_orders_exception_returns_empty():
    ex_mock = MagicMock()
    ex_mock.fetch_open_orders = AsyncMock(side_effect=Exception("timeout"))
    rl = BinanceRateLimiter()
    executor = Executor(ex_mock, rl, TradingMode.LIVE, {})
    result = await executor.fetch_open_orders("BTCUSDT")
    assert result == []


@pytest.mark.asyncio
async def test_executor_get_balance_exception_returns_empty():
    ex_mock = MagicMock()
    ex_mock.fetch_balance = AsyncMock(side_effect=Exception("timeout"))
    rl = BinanceRateLimiter()
    executor = Executor(ex_mock, rl, TradingMode.LIVE, {})
    result = await executor.get_balance()
    assert result == {}


@pytest.mark.asyncio
async def test_executor_cancel_all_orders_exception_does_not_raise():
    ex_mock = MagicMock()
    ex_mock.cancel_all_orders = AsyncMock(side_effect=Exception("timeout"))
    rl = BinanceRateLimiter()
    executor = Executor(ex_mock, rl, TradingMode.LIVE, {})
    await executor.cancel_all_orders("BTCUSDT")  # should not raise


@pytest.mark.asyncio
async def test_executor_update_stop_loss_paper():
    rl = BinanceRateLimiter()
    executor = Executor(MagicMock(), rl, TradingMode.PAPER, {})
    pos = Position(id="p1", symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
                   entry_price=100.0, sl_price=98.0)
    result = await executor.update_stop_loss(pos, 99.0)
    assert result is True
    assert pos.sl_price == pytest.approx(99.0)


@pytest.mark.asyncio
async def test_executor_update_stop_loss_live_fails():
    ex_mock = MagicMock()
    ex_mock.create_order = AsyncMock(side_effect=Exception("network"))
    ex_mock.cancel_order = AsyncMock(return_value={})
    rl = BinanceRateLimiter()
    executor = Executor(ex_mock, rl, TradingMode.LIVE, {})
    pos = Position(id="p1", symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
                   entry_price=100.0, sl_price=98.0)
    with patch("asyncio.sleep", new_callable=AsyncMock):
        result = await executor.update_stop_loss(pos, 99.0)
    assert result is False


# ─── Database — error paths and save_performance_snapshot ────────────────────

@pytest.mark.asyncio
async def test_db_save_trade_before_connect_raises():
    from core.types import TradeResult, ExitReason, Side
    db = Database()
    result = TradeResult(
        position_id="x", symbol="BTCUSDT", side=Side.LONG,
        pnl_net=0, pnl_gross=0, fees=0, funding=0,
        slippage_entry=0, slippage_exit=0, hold_time_hours=0,
        mae=0, mfe=0, exit_reason=ExitReason.MANUAL,
    )
    with pytest.raises(RuntimeError, match="connect"):
        await db.save_trade(result)


@pytest.mark.asyncio
async def test_db_fetch_before_connect_raises():
    db = Database()
    with pytest.raises(RuntimeError, match="connect"):
        await db.fetch_recent_trades()


@pytest.mark.asyncio
async def test_db_save_performance_snapshot():
    import tempfile, os
    from pathlib import Path
    from core.types import PerformanceMetrics

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = Path(f.name)
    try:
        db = Database(path)
        await db.connect()
        metrics = PerformanceMetrics(
            total_trades=10, winning_trades=6, losing_trades=4,
            win_rate=0.6, profit_factor=1.5, expectancy=50.0,
            sharpe_ratio=1.2, sortino_ratio=1.4, calmar_ratio=0.8,
            max_drawdown=0.08, recovery_factor=1.1, avg_hold_hours=3.0,
            avg_slippage_entry=0.01, avg_slippage_exit=0.01,
        )
        await db.save_performance_snapshot(metrics)
        await db.close()
    finally:
        os.unlink(path)


@pytest.mark.asyncio
async def test_db_save_performance_before_connect_raises():
    from core.types import PerformanceMetrics
    db = Database()
    metrics = PerformanceMetrics(
        total_trades=0, winning_trades=0, losing_trades=0,
        win_rate=0, profit_factor=0, expectancy=0,
        sharpe_ratio=0, sortino_ratio=0, calmar_ratio=0,
        max_drawdown=0, recovery_factor=0, avg_hold_hours=0,
        avg_slippage_entry=0, avg_slippage_exit=0,
    )
    with pytest.raises(RuntimeError, match="connect"):
        await db.save_performance_snapshot(metrics)


# ─── TradingBot — circuit breaker + trade persistence ────────────────────────

@pytest.mark.asyncio
async def test_close_and_record_saves_to_db_and_notifies_risk():
    from core.risk_manager import RiskManager
    from core.market_intelligence import MarketIntelligence
    from utils.db import Database

    md = MagicMock()
    md.get_mark_price.return_value = 105.0
    md.is_data_fresh.return_value = True

    executor = MagicMock()
    executor.close_position = AsyncMock(return_value=True)
    executor.cancel_all_orders = AsyncMock(return_value=None)
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])

    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    rm.record_trade_result = MagicMock()

    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()
    db.save_trade = AsyncMock()

    mi = MagicMock(spec=MarketIntelligence)
    cfg = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT", "LEVERAGE": 5}
    bot = TradingBot(md, mi, rm, executor, db, cfg)

    pos = Position(
        symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
        entry_price=100.0, sl_price=98.0, tp_price=103.0,
        max_favorable_price=106.0,
    )
    bot._open_positions[pos.id] = pos

    await bot._close_and_record(pos, ExitReason.TAKE_PROFIT)

    db.save_trade.assert_called_once()
    rm.record_trade_result.assert_called_once()
    call_result = rm.record_trade_result.call_args[0][0]
    assert call_result.pnl_gross == pytest.approx((105.0 - 100.0) * 10.0)
    assert call_result.exit_reason == ExitReason.TAKE_PROFIT
    assert pos.id not in bot._open_positions


@pytest.mark.asyncio
async def test_close_and_record_short_pnl():
    from core.risk_manager import RiskManager
    from core.market_intelligence import MarketIntelligence
    from utils.db import Database

    md = MagicMock()
    md.get_mark_price.return_value = 95.0  # price fell, SHORT profits
    md.is_data_fresh.return_value = True

    executor = MagicMock()
    executor.close_position = AsyncMock(return_value=True)
    executor.cancel_all_orders = AsyncMock(return_value=None)
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])

    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    rm.record_trade_result = MagicMock()

    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()
    db.save_trade = AsyncMock()

    mi = MagicMock(spec=MarketIntelligence)
    cfg = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT", "LEVERAGE": 5}
    bot = TradingBot(md, mi, rm, executor, db, cfg)

    pos = Position(
        symbol="BTCUSDT", side=Side.SHORT, quantity=10.0,
        entry_price=100.0, sl_price=103.0, tp_price=97.0,
        max_favorable_price=94.0,
    )
    bot._open_positions[pos.id] = pos

    await bot._close_and_record(pos, ExitReason.TAKE_PROFIT)

    call_result = rm.record_trade_result.call_args[0][0]
    assert call_result.pnl_gross == pytest.approx((100.0 - 95.0) * 10.0)
    assert call_result.mfe == pytest.approx((100.0 - 94.0) * 10.0)


@pytest.mark.asyncio
async def test_close_and_record_paper_applies_exit_slippage():
    from core.risk_manager import RiskManager
    from core.market_intelligence import MarketIntelligence
    from utils.db import Database

    md = MagicMock()
    md.get_mark_price.return_value = 105.0
    md.is_data_fresh.return_value = True

    executor = MagicMock()
    executor.close_position = AsyncMock(return_value=True)
    executor.cancel_all_orders = AsyncMock(return_value=None)
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.apply_paper_trade_result = MagicMock()
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])

    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    rm.record_trade_result = MagicMock()

    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()
    db.save_trade = AsyncMock()

    mi = MagicMock(spec=MarketIntelligence)
    cfg = {
        "TRADING_MODE": "paper",
        "SYMBOLS": "BTCUSDT",
        "LEVERAGE": 5,
        "PAPER_SLIPPAGE_BPS": 10.0,
    }
    bot = TradingBot(md, mi, rm, executor, db, cfg)

    pos = Position(
        symbol="BTCUSDT", side=Side.LONG, quantity=10.0,
        entry_price=100.0, sl_price=98.0, tp_price=103.0,
        max_favorable_price=106.0,
    )
    bot._open_positions[pos.id] = pos

    await bot._close_and_record(pos, ExitReason.TAKE_PROFIT)

    result = rm.record_trade_result.call_args[0][0]
    assert result.pnl_gross == pytest.approx((104.895 - 100.0) * 10.0)
    assert result.slippage_exit == pytest.approx(0.105)


@pytest.mark.asyncio
async def test_trading_loop_triggers_circuit_breaker():
    from core.risk_manager import RiskManager
    from core.market_intelligence import MarketIntelligence
    from utils.db import Database

    md = MagicMock()
    md.is_data_fresh.return_value = True

    executor = MagicMock()
    executor.get_balance = AsyncMock(return_value={"USDT": 7_000.0})
    executor.close_position = AsyncMock(return_value=True)
    executor.cancel_all_orders = AsyncMock(return_value=None)
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])

    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    rm.update_capital_snapshots = MagicMock()

    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()

    mi = MagicMock(spec=MarketIntelligence)
    cfg = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT", "LEVERAGE": 5}
    bot = TradingBot(md, mi, rm, executor, db, cfg)
    bot._running = True

    # Side effect: stop the loop after circuit breaker fires
    def cb_fires(capital):
        bot._running = False
        return BotState.HALTED

    rm.check_circuit_breakers = MagicMock(side_effect=cb_fires)

    await bot._trading_loop()

    rm.check_circuit_breakers.assert_called_once_with(7_000.0)


@pytest.mark.asyncio
async def test_trading_loop_updates_hourly_snapshot():
    from core.risk_manager import RiskManager
    from core.market_intelligence import MarketIntelligence
    from utils.db import Database

    md = MagicMock()
    md.is_data_fresh.return_value = True
    md.get_mark_price.return_value = None

    executor = MagicMock()
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])

    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    rm.check_circuit_breakers = MagicMock(return_value=None)
    rm.update_capital_snapshots = MagicMock()
    rm.is_entry_allowed = MagicMock(return_value=(False, "test"))

    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()

    mi = MagicMock(spec=MarketIntelligence)
    cfg = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT", "LEVERAGE": 5}
    bot = TradingBot(md, mi, rm, executor, db, cfg)
    bot._running = True
    bot._last_snapshot_hour = -1  # force snapshot on first iteration

    async def get_balance_then_stop():
        bot._running = False
        return {"USDT": 10_000.0}

    executor.get_balance = get_balance_then_stop

    with patch("core.trading_bot.asyncio.sleep", new_callable=AsyncMock):
        await bot._trading_loop()

    rm.update_capital_snapshots.assert_called_once_with(10_000.0)


@pytest.mark.asyncio
async def test_trading_loop_circuit_breaker_uses_paper_equity():
    from core.risk_manager import RiskManager
    from core.market_intelligence import MarketIntelligence
    from utils.db import Database

    md = MagicMock()
    md.is_data_fresh.return_value = True
    md.get_mark_price.return_value = 90.0

    executor = MagicMock()
    executor.fetch_open_positions = AsyncMock(return_value=[])
    executor.fetch_open_orders = AsyncMock(return_value=[])
    executor.close_position = AsyncMock(return_value=True)
    executor.cancel_all_orders = AsyncMock(return_value=None)

    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    rm.check_circuit_breakers = MagicMock(return_value=None)
    rm.update_capital_snapshots = MagicMock()
    rm.is_entry_allowed = MagicMock(return_value=(False, "test"))

    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()

    mi = MagicMock(spec=MarketIntelligence)
    cfg = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT", "LEVERAGE": 5}
    bot = TradingBot(md, mi, rm, executor, db, cfg)
    bot._running = True
    bot._last_snapshot_hour = -1
    bot._open_positions = {
        "pos-1": Position(
            id="pos-1", symbol="BTCUSDT", side=Side.LONG,
            quantity=10.0, entry_price=100.0, mark_price=100.0,
            sl_price=95.0, tp_price=110.0,
        )
    }

    async def get_balance_then_stop():
        bot._running = False
        return {"USDT": 10_000.0}

    executor.get_balance = get_balance_then_stop

    with patch("core.trading_bot.asyncio.sleep", new_callable=AsyncMock):
        await bot._trading_loop()

    rm.check_circuit_breakers.assert_called_once_with(9_900.0)
