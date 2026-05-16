"""Tests for PRIORITÉ 3 — pnl_session + duration_min.

Covers:
  - _session_start_balance initialised in _reconcile_on_startup
  - pnl_session = current_balance - session_start_balance
  - duration_min present in open_positions pushed via update_state
  - pnl_session key present in /api/status response
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import web.dashboard as _dash
from core.types import Position, PositionStatus, Side
from core.trading_bot import TradingBot
from web.dashboard import create_app


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _get_handler(app, path: str, method: str):
    from fastapi.routing import APIRoute
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path == path:
            if method.upper() in route.methods:
                return route.endpoint
    raise KeyError(f"{method} {path} not found")


def _make_bot(balance: float = 10_000.0) -> TradingBot:
    mock_exec = MagicMock()
    mock_exec.get_balance = AsyncMock(return_value={"USDT": balance})
    mock_exec.fetch_open_positions = AsyncMock(return_value=[])
    mock_exec.fetch_open_orders = AsyncMock(return_value=[])

    mock_md = MagicMock()
    mock_md.is_data_fresh = MagicMock(return_value=True)

    mock_risk = MagicMock()
    mock_risk.state = MagicMock()
    mock_risk.state.value = "running"
    mock_risk.update_capital_snapshots = MagicMock()

    config = {
        "TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT",
        "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": "",
    }
    bot = TradingBot(mock_md, MagicMock(), mock_risk, mock_exec, MagicMock(), config)
    bot._executor = mock_exec
    return bot


# ─── session_start_balance set at reconciliation ─────────────────────────────

@pytest.mark.asyncio
async def test_session_start_balance_set_on_reconcile():
    bot = _make_bot(balance=12_500.0)
    bot._db = MagicMock()
    bot._db.connect = AsyncMock()
    await bot._reconcile_on_startup()
    assert bot._session_start_balance == 12_500.0


@pytest.mark.asyncio
async def test_session_start_balance_does_not_change_after_reconcile():
    bot = _make_bot(balance=10_000.0)
    bot._db = MagicMock()
    bot._db.connect = AsyncMock()
    await bot._reconcile_on_startup()

    # Simulate trading loop updating balance
    bot._balance_at_start = 11_000.0
    assert bot._session_start_balance == 10_000.0


# ─── pnl_session pushed via update_state ────────────────────────────────────

@pytest.mark.asyncio
async def test_health_check_loop_pushes_pnl_session():
    bot = _make_bot()
    bot._db = MagicMock()
    bot._db.save_capital_snapshot = AsyncMock()
    bot._session_start_balance = 10_000.0
    bot._balance_at_start = 10_500.0   # +500 session gain
    bot._running = True

    captured = {}

    def fake_update_state(**kwargs):
        captured.update(kwargs)

    call_count = 0

    async def fake_sleep(_):
        nonlocal call_count
        call_count += 1
        bot._running = False

    with patch("core.trading_bot.update_state", side_effect=fake_update_state), \
         patch("asyncio.sleep", side_effect=fake_sleep):
        await bot._health_check_loop()

    assert "pnl_session" in captured
    assert captured["pnl_session"] == 500.0


@pytest.mark.asyncio
async def test_pnl_session_negative():
    bot = _make_bot()
    bot._db = MagicMock()
    bot._db.save_capital_snapshot = AsyncMock()
    bot._session_start_balance = 10_000.0
    bot._balance_at_start = 9_200.0   # -800 session loss
    bot._running = True

    captured = {}

    async def fake_sleep(_):
        bot._running = False

    with patch("core.trading_bot.update_state", side_effect=lambda **kw: captured.update(kw)), \
         patch("asyncio.sleep", side_effect=fake_sleep):
        await bot._health_check_loop()

    assert captured["pnl_session"] == -800.0


# ─── duration_min in open_positions ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_health_check_loop_pushes_duration_min():
    bot = _make_bot()
    bot._db = MagicMock()
    bot._db.save_capital_snapshot = AsyncMock()
    bot._session_start_balance = 10_000.0
    bot._balance_at_start = 10_000.0
    bot._running = True

    entry = datetime.now(timezone.utc) - timedelta(minutes=37)
    pos = Position(
        id="pos-1", symbol="BTCUSDT", side=Side.LONG,
        quantity=0.01, entry_price=30_000.0, mark_price=30_500.0,
        sl_price=29_500.0, tp_price=31_500.0, status=PositionStatus.OPEN,
        entry_time=entry,
    )
    bot._open_positions = {"pos-1": pos}

    captured = {}

    async def fake_sleep(_):
        bot._running = False

    with patch("core.trading_bot.update_state", side_effect=lambda **kw: captured.update(kw)), \
         patch("asyncio.sleep", side_effect=fake_sleep):
        await bot._health_check_loop()

    positions = captured.get("open_positions", [])
    assert len(positions) == 1
    assert "duration_min" in positions[0]
    assert 35 <= positions[0]["duration_min"] <= 40


@pytest.mark.asyncio
async def test_health_check_loop_uses_unrealized_pnl_for_paper_equity():
    bot = _make_bot(balance=10_000.0)
    bot._db = MagicMock()
    bot._db.save_capital_snapshot = AsyncMock()
    bot._session_start_balance = 10_000.0
    bot._balance_at_start = 10_000.0
    bot._running = True

    bot._market_data.get_mark_price.return_value = 105.0
    pos = Position(
        id="pos-1", symbol="BTCUSDT", side=Side.LONG,
        quantity=10.0, entry_price=100.0, mark_price=100.0,
        sl_price=98.0, tp_price=110.0, status=PositionStatus.OPEN,
    )
    bot._open_positions = {"pos-1": pos}

    captured = {}

    async def fake_sleep(_):
        bot._running = False

    with patch("core.trading_bot.update_state", side_effect=lambda **kw: captured.update(kw)), \
         patch("asyncio.sleep", side_effect=fake_sleep):
        await bot._health_check_loop()

    assert captured["balance_usdt"] == pytest.approx(10_050.0)
    assert captured["pnl_session"] == pytest.approx(50.0)
    bot._db.save_capital_snapshot.assert_called_once_with(10_050.0, True)


@pytest.mark.asyncio
async def test_health_check_loop_uses_short_unrealized_pnl():
    bot = _make_bot(balance=10_000.0)
    bot._db = MagicMock()
    bot._db.save_capital_snapshot = AsyncMock()
    bot._session_start_balance = 10_000.0
    bot._balance_at_start = 10_000.0
    bot._running = True

    bot._market_data.get_mark_price.return_value = 95.0
    pos = Position(
        id="pos-1", symbol="BTCUSDT", side=Side.SHORT,
        quantity=10.0, entry_price=100.0, mark_price=100.0,
        sl_price=102.0, tp_price=90.0, status=PositionStatus.OPEN,
    )
    bot._open_positions = {"pos-1": pos}

    captured = {}

    async def fake_sleep(_):
        bot._running = False

    with patch("core.trading_bot.update_state", side_effect=lambda **kw: captured.update(kw)), \
         patch("asyncio.sleep", side_effect=fake_sleep):
        await bot._health_check_loop()

    assert captured["balance_usdt"] == pytest.approx(10_050.0)
    assert pos.unrealized_pnl == pytest.approx(50.0)


# ─── /api/status exposes pnl_session ────────────────────────────────────────

@pytest.mark.asyncio
async def test_api_status_contains_pnl_session():
    _dash._state["pnl_session"] = 250.0
    _dash._db = None

    app = create_app()
    handler = _get_handler(app, "/api/status", "GET")
    result = await handler()

    assert "pnl_session" in result
    assert result["pnl_session"] == 250.0

    _dash._state["pnl_session"] = 0.0
