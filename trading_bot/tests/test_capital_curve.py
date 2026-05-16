"""Tests for PRIORITÉ 2 — capital curve.

Covers:
  - Database.save_capital_snapshot / fetch_capital_history
  - Capital snapshot recorded in _health_check_loop
  - GET /api/capital-history endpoint handler
"""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import web.dashboard as _dash
from utils.db import Database
from web.dashboard import create_app


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _get_handler(app, path: str, method: str):
    from fastapi.routing import APIRoute
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path == path:
            if method.upper() in route.methods:
                return route.endpoint
    raise KeyError(f"{method} {path} not found")


@pytest.fixture
async def db(tmp_path):
    d = Database(path=tmp_path / "test.db")
    await d.connect()
    yield d
    await d.close()


# ─── DB — save & fetch ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_save_and_fetch_snapshot(db):
    await db.save_capital_snapshot(10_000.0, is_paper=True)
    rows = await db.fetch_capital_history(hours=1, is_paper=True)
    assert len(rows) == 1
    assert rows[0]["balance_usdt"] == 10_000.0


@pytest.mark.asyncio
async def test_fetch_returns_only_matching_mode(db):
    await db.save_capital_snapshot(5_000.0, is_paper=False)
    rows = await db.fetch_capital_history(hours=1, is_paper=True)
    assert rows == []


@pytest.mark.asyncio
async def test_fetch_multiple_snapshots_ordered(db):
    for v in [9_000.0, 9_500.0, 10_000.0]:
        await db.save_capital_snapshot(v, is_paper=True)
    rows = await db.fetch_capital_history(hours=1, is_paper=True)
    assert len(rows) == 3
    balances = [r["balance_usdt"] for r in rows]
    assert balances == sorted(balances) or balances == list(reversed(sorted(balances)))
    # verify ascending order
    assert balances[0] <= balances[-1]


@pytest.mark.asyncio
async def test_fetch_empty_when_no_data(db):
    rows = await db.fetch_capital_history(hours=24, is_paper=False)
    assert rows == []


@pytest.mark.asyncio
async def test_save_before_connect_raises():
    d = Database()
    with pytest.raises(RuntimeError, match="before connect"):
        await d.save_capital_snapshot(1000.0, is_paper=False)


@pytest.mark.asyncio
async def test_fetch_before_connect_raises():
    d = Database()
    with pytest.raises(RuntimeError, match="before connect"):
        await d.fetch_capital_history(hours=1, is_paper=False)


# ─── TradingBot._health_check_loop saves a snapshot ──────────────────────────

@pytest.mark.asyncio
async def test_health_check_loop_saves_snapshot():
    """_health_check_loop must call save_capital_snapshot once per iteration."""
    from core.types import TradingMode
    from core.trading_bot import TradingBot

    mock_db = MagicMock()
    mock_db.save_capital_snapshot = AsyncMock()

    mock_md = MagicMock()
    mock_md.is_data_fresh = MagicMock(return_value=True)

    mock_exec = MagicMock()
    mock_exec.get_balance = AsyncMock(return_value={"USDT": 10_000.0})

    mock_risk = MagicMock()
    mock_risk.state = MagicMock()
    mock_risk.state.value = "running"

    config = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT",
              "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}
    bot = TradingBot(mock_md, MagicMock(), mock_risk, mock_exec, mock_db, config)
    bot._balance_at_start = 10_000.0
    bot._running = True

    call_count = 0

    async def fake_sleep(_):
        nonlocal call_count
        call_count += 1
        if call_count >= 1:
            bot._running = False

    with patch("asyncio.sleep", side_effect=fake_sleep):
        await bot._health_check_loop()

    mock_db.save_capital_snapshot.assert_called_once_with(10_000.0, True)


@pytest.mark.asyncio
async def test_health_check_loop_adds_dashboard_notification_on_failure():
    from core.trading_bot import TradingBot

    _dash._state["notifications"] = []
    mock_db = MagicMock()
    mock_db.save_capital_snapshot = AsyncMock()

    mock_md = MagicMock()
    mock_md.is_data_fresh = MagicMock(return_value=False)

    mock_exec = MagicMock()
    mock_exec.get_balance = AsyncMock(return_value={"USDT": 10_000.0})

    mock_risk = MagicMock()
    mock_risk.state = MagicMock()
    mock_risk.state.value = "running"

    config = {"TRADING_MODE": "paper", "SYMBOLS": "BTCUSDT",
              "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}
    bot = TradingBot(mock_md, MagicMock(), mock_risk, mock_exec, mock_db, config)
    bot._balance_at_start = 10_000.0
    bot._running = True

    async def fake_sleep(_):
        bot._running = False

    with patch("asyncio.sleep", side_effect=fake_sleep):
        await bot._health_check_loop()

    assert _dash._state["notifications"][0]["level"] == "warning"
    assert "Santé" in _dash._state["notifications"][0]["title"]
    _dash._state["notifications"] = []


# ─── API endpoint ─────────────────────────────────────────────────────────────

@pytest.fixture
async def api_capital(tmp_path):
    real_db = Database(path=tmp_path / "cap.db")
    await real_db.connect()
    _dash._settings_db = real_db
    _dash._db = None

    app = create_app()
    handler = _get_handler(app, "/api/capital-history", "GET")
    yield real_db, handler

    await real_db.close()
    _dash._settings_db = None


@pytest.mark.asyncio
async def test_api_capital_empty(api_capital):
    _, handler = api_capital
    result = await handler(hours=24, paper=False)
    assert result == []


@pytest.mark.asyncio
async def test_api_capital_returns_data(api_capital):
    db, handler = api_capital
    await db.save_capital_snapshot(12_000.0, is_paper=True)
    result = await handler(hours=1, paper=True)
    assert len(result) == 1
    assert result[0]["balance_usdt"] == 12_000.0


@pytest.mark.asyncio
async def test_api_capital_uses_bot_db_when_running(tmp_path):
    """When bot is running _db takes priority over _settings_db."""
    bot_db = Database(path=tmp_path / "bot.db")
    await bot_db.connect()
    await bot_db.save_capital_snapshot(99_000.0, is_paper=False)

    settings_db = Database(path=tmp_path / "settings.db")
    await settings_db.connect()

    _dash._db = bot_db
    _dash._settings_db = settings_db

    app = create_app()
    handler = _get_handler(app, "/api/capital-history", "GET")
    result = await handler(hours=1, paper=False)

    assert len(result) == 1
    assert result[0]["balance_usdt"] == 99_000.0

    await bot_db.close()
    await settings_db.close()
    _dash._db = None
    _dash._settings_db = None


@pytest.mark.asyncio
async def test_api_capital_returns_empty_when_no_db():
    _dash._db = None
    _dash._settings_db = None
    app = create_app()
    handler = _get_handler(app, "/api/capital-history", "GET")
    result = await handler(hours=24, paper=False)
    assert result == []
