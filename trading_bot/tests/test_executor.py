"""Phase 4 — Executor + TradingBot tests. Written before implementation (TDD)."""
import asyncio
import pytest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, call, patch

from core.types import (
    BotState, ExitReason, HealthStatus, Position, PositionStatus,
    RiskParameters, Side, TradeResult, TradingMode,
)
from core.executor import Executor
from core.trading_bot import TradingBot
from utils.rate_limiter import BinanceRateLimiter


# ─── Helpers ──────────────────────────────────────────────────────────────────

BASE_CONFIG = {
    "TRADING_MODE": "paper",
    "SYMBOLS": "BTCUSDT",
    "LEVERAGE": 5,
    "MAX_CONCURRENT_TRADES": 3,
    "MAX_DRAWDOWN_PCT_HOUR": 5.0,
    "MAX_DRAWDOWN_PCT_DAY": 10.0,
    "MAX_DRAWDOWN_PCT_WEEK": 20.0,
    "KELLY_CAP": 0.25,
    "MARGIN_UTIL_CAP": 0.80,
    "MIN_VOLUME_24H_BTCUSDT": 500_000_000,
}


def make_risk_params(entry: float = 100.0, atr: float = 2.0) -> RiskParameters:
    return RiskParameters(
        kelly_fraction=0.25,
        position_size_usdt=1000.0,
        entry_price=entry,
        sl_price=entry - atr,
        tp_price=entry + 1.5 * atr,
        liq_price=entry * 0.8,
        atr=atr,
        estimated_fees=0.7,
        tp_net=29.3,
    )


def make_leveraged_risk_params(
    entry: float = 100.0, atr: float = 2.0, leverage: int = 5
) -> RiskParameters:
    params = make_risk_params(entry, atr)
    params.leverage = leverage
    return params


def make_open_position(symbol: str = "BTCUSDT", side: Side = Side.LONG) -> Position:
    return Position(
        symbol=symbol, side=side,
        status=PositionStatus.OPEN,
        entry_price=100.0, mark_price=101.0,
        quantity=10.0, sl_price=98.0, tp_price=103.0,
        liq_price=80.0, atr_at_entry=2.0,
        max_favorable_price=101.0,
    )


def make_exchange(side_effect=None, fill_qty_ratio: float = 1.0) -> AsyncMock:
    """Mock ccxt.pro exchange."""
    ex = MagicMock()
    order_response = {
        "id": "order-123",
        "status": "closed",
        "filled": 10.0 * fill_qty_ratio,
        "amount": 10.0,
        "average": 100.0,
        "price": 100.0,
        "side": "buy",
    }
    if side_effect:
        ex.create_order = AsyncMock(side_effect=side_effect)
    else:
        ex.create_order = AsyncMock(return_value=order_response)
    ex.cancel_order = AsyncMock(return_value={})
    ex.cancel_all_orders = AsyncMock(return_value=[])
    ex.fetch_positions = AsyncMock(return_value=[])
    ex.fetch_open_orders = AsyncMock(return_value=[])
    ex.set_leverage = AsyncMock(return_value={})
    ex.set_margin_mode = AsyncMock(return_value={})
    ex.fetch_balance = AsyncMock(return_value={"USDT": {"free": 10_000.0}})
    return ex


def make_executor(
    mode: TradingMode = TradingMode.PAPER,
    exchange=None,
    config: dict | None = None,
) -> Executor:
    ex = exchange or make_exchange()
    rl = BinanceRateLimiter()
    cfg = {**BASE_CONFIG, **(config or {}), "TRADING_MODE": mode.value}
    return Executor(ex, rl, mode, cfg)


# ─── Paper mode ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_paper_mode_no_real_orders():
    """Paper mode must not call exchange.create_order."""
    ex = make_exchange()
    executor = make_executor(TradingMode.PAPER, ex)
    md = MagicMock()
    md.get_mark_price.return_value = 100.0

    pos = await executor.open_position("BTCUSDT", Side.LONG, make_risk_params(), md)

    ex.create_order.assert_not_called()
    assert pos is not None


@pytest.mark.asyncio
async def test_paper_mode_fills_at_mark_price():
    """Paper fill uses mark_price from market_data."""
    executor = make_executor(TradingMode.PAPER)
    md = MagicMock()
    md.get_mark_price.return_value = 99.5

    pos = await executor.open_position("BTCUSDT", Side.LONG, make_risk_params(), md)

    assert pos is not None
    assert pos.entry_price == pytest.approx(99.5)


@pytest.mark.asyncio
async def test_paper_mode_applies_adverse_entry_slippage():
    executor = make_executor(
        TradingMode.PAPER, config={"PAPER_SLIPPAGE_BPS": 10.0}
    )
    md = MagicMock()
    md.get_mark_price.return_value = 100.0

    long_pos = await executor.open_position("BTCUSDT", Side.LONG, make_risk_params(), md)
    short_pos = await executor.open_position("BTCUSDT", Side.SHORT, make_risk_params(), md)

    assert long_pos.entry_price == pytest.approx(100.1)
    assert short_pos.entry_price == pytest.approx(99.9)
    assert long_pos.slippage_entry == pytest.approx(0.1)


@pytest.mark.asyncio
async def test_paper_mode_returns_position_object():
    """Paper open_position returns a fully-formed Position."""
    executor = make_executor(TradingMode.PAPER)
    md = MagicMock()
    md.get_mark_price.return_value = 100.0

    pos = await executor.open_position("BTCUSDT", Side.LONG, make_risk_params(), md)

    assert isinstance(pos, Position)
    assert pos.symbol == "BTCUSDT"
    assert pos.side == Side.LONG
    assert pos.sl_price > 0
    assert pos.tp_price > pos.entry_price


@pytest.mark.asyncio
async def test_paper_balance_updates_after_trade_result():
    executor = make_executor(
        TradingMode.PAPER, config={"PAPER_INITIAL_BALANCE_USDT": 10_000.0}
    )
    result = TradeResult(
        position_id="paper-1",
        symbol="BTCUSDT",
        side=Side.LONG,
        pnl_net=125.0,
        pnl_gross=130.0,
        fees=5.0,
        funding=0.0,
        slippage_entry=0.0,
        slippage_exit=0.0,
        hold_time_hours=1.0,
        mae=0.0,
        mfe=130.0,
        exit_reason=ExitReason.TAKE_PROFIT,
    )

    executor.apply_paper_trade_result(result)

    balance = await executor.get_balance()
    assert balance["USDT"] == pytest.approx(10_125.0)


# ─── Retry & backoff ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_retry_succeeds_on_second_attempt():
    """Order fails once then succeeds — only 1 sleep of 1s."""
    ex = make_exchange(side_effect=[Exception("timeout"), {"id": "ok", "filled": 10.0, "amount": 10.0, "average": 100.0}])
    executor = make_executor(TradingMode.LIVE, ex)

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        result = await executor._place_order_with_retry(
            "BTCUSDT", "MARKET", "buy", 10.0
        )

    assert result is not None
    mock_sleep.assert_called_once_with(1.0)


@pytest.mark.asyncio
async def test_retry_exhausted_returns_none():
    """All 3 retries fail → returns None."""
    ex = make_exchange(side_effect=Exception("network error"))
    executor = make_executor(TradingMode.LIVE, ex)

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        result = await executor._place_order_with_retry(
            "BTCUSDT", "MARKET", "buy", 10.0
        )

    assert result is None
    # Sleeps: 1s, 2s, 4s between the retries
    sleep_calls = [c.args[0] for c in mock_sleep.call_args_list]
    assert sleep_calls == [1.0, 2.0, 4.0]


@pytest.mark.asyncio
async def test_retry_backoff_sequence():
    """Verify exact backoff sequence: 1s → 2s → 4s."""
    ex = make_exchange(side_effect=Exception("fail"))
    executor = make_executor(TradingMode.LIVE, ex)

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        await executor._place_order_with_retry("BTCUSDT", "MARKET", "buy", 10.0)

    assert mock_sleep.call_count == 3
    assert mock_sleep.call_args_list == [call(1.0), call(2.0), call(4.0)]


# ─── Partial fill ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_partial_fill_accepted_when_above_threshold():
    """Fill ≥ 95% of order → accepted without cancellation."""
    fill_ratio = 0.97  # 97% > 95% threshold
    ex = make_exchange(fill_qty_ratio=fill_ratio)
    executor = make_executor(TradingMode.LIVE, ex)
    md = MagicMock()
    md.get_mark_price.return_value = 100.0

    pos = await executor.open_position("BTCUSDT", Side.LONG, make_risk_params(), md)

    assert pos is not None
    ex.cancel_all_orders.assert_not_called()


@pytest.mark.asyncio
async def test_partial_fill_logged_when_below_threshold():
    """Fill < 95% → cancel rest, create position with actual fill qty."""
    fill_ratio = 0.80  # 80% < 95% threshold
    ex = make_exchange(fill_qty_ratio=fill_ratio)
    executor = make_executor(TradingMode.LIVE, ex)
    md = MagicMock()
    md.get_mark_price.return_value = 100.0

    pos = await executor.open_position("BTCUSDT", Side.LONG, make_risk_params(), md)

    assert pos is not None
    # Position quantity should match actual fill, not requested
    assert pos.quantity < 10.0  # original was 1000/100 = 10


@pytest.mark.asyncio
async def test_live_order_quantity_uses_risk_leverage():
    """Live order quantity must match the notional exposure computed by risk."""
    ex = make_exchange()
    executor = make_executor(TradingMode.LIVE, ex)
    md = MagicMock()
    md.get_mark_price.return_value = 100.0

    await executor.open_position(
        "BTCUSDT", Side.LONG, make_leveraged_risk_params(leverage=5), md
    )

    first_order = ex.create_order.call_args_list[0].kwargs
    assert first_order["amount"] == pytest.approx(50.0)


# ─── OCO orders ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_oco_placed_after_live_fill():
    """TP and SL orders placed simultaneously after market entry fill."""
    ex = make_exchange()
    executor = make_executor(TradingMode.LIVE, ex)
    md = MagicMock()
    md.get_mark_price.return_value = 100.0

    await executor.open_position("BTCUSDT", Side.LONG, make_risk_params(), md)

    # Market entry + TP order + SL order = 3 calls minimum
    assert ex.create_order.call_count >= 3


@pytest.mark.asyncio
async def test_mark_price_not_last_price():
    """Executor uses market_data.get_mark_price(), never a 'last_price' field."""
    executor = make_executor(TradingMode.PAPER)
    md = MagicMock()
    md.get_mark_price.return_value = 101.5
    # No get_last_price attribute — if executor tried to call it, it would raise
    del md.get_last_price  # ensure attribute doesn't exist

    pos = await executor.open_position("BTCUSDT", Side.LONG, make_risk_params(), md)

    assert pos is not None
    md.get_mark_price.assert_called_with("BTCUSDT")


# ─── Isolated margin ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_isolated_margin_called_before_open():
    """set_margin_mode called before every new live position."""
    ex = make_exchange()
    executor = make_executor(TradingMode.LIVE, ex)
    md = MagicMock()
    md.get_mark_price.return_value = 100.0

    await executor.open_position("BTCUSDT", Side.LONG, make_risk_params(), md)

    ex.set_margin_mode.assert_called()
    call_args = ex.set_margin_mode.call_args
    # Verify isolated mode requested
    assert "isolated" in str(call_args).lower() or "ISOLATED" in str(call_args)


# ─── Startup reconciliation (TradingBot) ─────────────────────────────────────

@pytest.mark.asyncio
async def test_reconciliation_reconstructs_open_positions():
    """Positions from exchange at startup are added to internal state."""
    mock_position = {
        "symbol": "BTCUSDT", "side": "long",
        "entryPrice": 100.0, "contracts": 10.0,
        "markPrice": 101.0,
    }
    executor = MagicMock()
    executor.fetch_open_positions = AsyncMock(return_value=[make_open_position()])
    executor.fetch_open_orders = AsyncMock(return_value=[
        {"type": "STOP_MARKET", "side": "sell", "stopPrice": 98.0}
    ])
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})

    bot = _make_bot(executor=executor)
    await bot._reconcile_on_startup()

    assert len(bot._open_positions) == 1


@pytest.mark.asyncio
async def test_reconciliation_detects_missing_sl():
    """Position without SL order triggers emergency SL placement."""
    executor = MagicMock()
    executor.fetch_open_positions = AsyncMock(return_value=[make_open_position()])
    executor.fetch_open_orders = AsyncMock(return_value=[])  # no SL
    executor.fetch_open_orders = AsyncMock(return_value=[])
    executor.update_stop_loss = AsyncMock(return_value=True)
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})

    bot = _make_bot(executor=executor)
    await bot._reconcile_on_startup()

    executor.update_stop_loss.assert_called_once()


# ─── Health check ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_health_check_detects_stale_data():
    """Health check fails when market data is not fresh."""
    md = MagicMock()
    md.is_data_fresh.return_value = False

    bot = _make_bot(market_data=md)
    status = await bot._run_health_check()

    assert status.data_fresh is False
    assert status.healthy is False


@pytest.mark.asyncio
async def test_health_check_passes_when_all_ok():
    """Health check passes when all conditions are met."""
    md = MagicMock()
    md.is_data_fresh.return_value = True

    executor = MagicMock()
    executor.get_balance = AsyncMock(return_value={"USDT": 10_000.0})

    bot = _make_bot(market_data=md, executor=executor)
    bot._balance_at_start = 9_000.0  # within tolerance

    status = await bot._run_health_check()

    assert status.data_fresh is True


# ─── Graceful shutdown ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_graceful_shutdown_stops_running():
    """stop() sets _running to False."""
    bot = _make_bot()
    bot._running = True
    await bot.stop()
    assert bot._running is False


@pytest.mark.asyncio
async def test_graceful_shutdown_cancels_background_tasks():
    bot = _make_bot()
    bot._running = True
    sleeper = asyncio.create_task(asyncio.sleep(60))
    bot._loop_tasks = [sleeper]

    await bot.stop()

    assert sleeper.cancelled()
    assert bot._loop_tasks == []


# ─── Helpers for TradingBot tests ─────────────────────────────────────────────

def _make_bot(
    market_data=None,
    executor=None,
    config: dict | None = None,
) -> TradingBot:
    from core.market_intelligence import MarketIntelligence
    from core.risk_manager import RiskManager
    from utils.db import Database

    md = market_data or MagicMock()
    if not hasattr(md, "is_data_fresh") or not callable(md.is_data_fresh):
        md.is_data_fresh = MagicMock(return_value=True)

    ex = executor or MagicMock()
    if not hasattr(ex, "get_balance") or not isinstance(ex.get_balance, AsyncMock):
        ex.get_balance = AsyncMock(return_value={"USDT": 10_000.0})
    if not hasattr(ex, "fetch_open_positions") or not isinstance(ex.fetch_open_positions, AsyncMock):
        ex.fetch_open_positions = AsyncMock(return_value=[])
    if not hasattr(ex, "fetch_open_orders") or not isinstance(ex.fetch_open_orders, AsyncMock):
        ex.fetch_open_orders = AsyncMock(return_value=[])

    mi = MagicMock(spec=MarketIntelligence)
    rm = MagicMock(spec=RiskManager)
    rm.state = BotState.RUNNING
    db = MagicMock(spec=Database)
    db.connect = AsyncMock()
    db.close = AsyncMock()

    cfg = {**BASE_CONFIG, **(config or {})}
    return TradingBot(md, mi, rm, ex, db, cfg)
