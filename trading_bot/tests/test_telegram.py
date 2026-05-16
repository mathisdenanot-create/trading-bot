"""Tests for TelegramAlerter — no real HTTP calls."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from utils.telegram import TelegramAlerter


def _alerter(token: str = "tok123", chat_id: str = "456") -> TelegramAlerter:
    return TelegramAlerter(token, chat_id)


# ─── enabled / disabled ───────────────────────────────────────────────────────

def test_enabled_when_both_set():
    assert _alerter().enabled is True


def test_disabled_when_token_empty():
    assert TelegramAlerter("", "456").enabled is False


def test_disabled_when_chat_id_empty():
    assert TelegramAlerter("tok", "").enabled is False


def test_disabled_when_both_empty():
    assert TelegramAlerter("", "").enabled is False


# ─── send — no-op when disabled ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_send_noop_when_disabled():
    alerter = TelegramAlerter("", "")
    with patch("aiohttp.ClientSession") as mock_session:
        await alerter.send("hello")
    mock_session.assert_not_called()


# ─── send — HTTP success ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_send_posts_to_telegram():
    alerter = _alerter()
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)

    mock_post = MagicMock()
    mock_post.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_post.__aexit__ = AsyncMock(return_value=False)

    mock_session = MagicMock()
    mock_session.post = MagicMock(return_value=mock_post)
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=False)

    with patch("aiohttp.ClientSession", return_value=mock_session):
        await alerter.send("test message")

    mock_session.post.assert_called_once()
    call_kwargs = mock_session.post.call_args
    assert "test message" in str(call_kwargs)


# ─── send — HTTP error logged, no raise ───────────────────────────────────────

@pytest.mark.asyncio
async def test_send_logs_on_http_error():
    alerter = _alerter()
    mock_resp = MagicMock()
    mock_resp.status = 400
    mock_resp.text = AsyncMock(return_value="Bad Request")
    mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_resp.__aexit__ = AsyncMock(return_value=False)

    mock_post = MagicMock()
    mock_post.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_post.__aexit__ = AsyncMock(return_value=False)

    mock_session = MagicMock()
    mock_session.post = MagicMock(return_value=mock_post)
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=False)

    with patch("aiohttp.ClientSession", return_value=mock_session):
        await alerter.send("test")  # must not raise


@pytest.mark.asyncio
async def test_send_handles_network_exception():
    alerter = _alerter()
    with patch("aiohttp.ClientSession", side_effect=Exception("connection refused")):
        await alerter.send("test")  # must not raise


# ─── convenience helpers ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_alert_position_opened_calls_send():
    alerter = _alerter()
    alerter.send = AsyncMock()
    await alerter.alert_position_opened(
        "BTCUSDT",
        "long",
        100.0,
        98.0,
        103.0,
        "abc-123",
        margin_usdt=30.0,
        exposure_usdt=150.0,
        leverage=5,
    )
    alerter.send.assert_called_once()
    text = alerter.send.call_args[0][0]
    assert "BTCUSDT" in text
    assert "LONG" in text
    assert "Marge : 30.00 USDT" in text
    assert "Exposition : 150.00 USDT" in text


@pytest.mark.asyncio
async def test_alert_position_closed_green():
    alerter = _alerter()
    alerter.send = AsyncMock()
    await alerter.alert_position_closed("BTCUSDT", "take_profit", 150.0, "abc-123")
    text = alerter.send.call_args[0][0]
    assert "🟢" in text
    assert "+150.00" in text


@pytest.mark.asyncio
async def test_alert_position_closed_red():
    alerter = _alerter()
    alerter.send = AsyncMock()
    await alerter.alert_position_closed("ETHUSDT", "stop_loss", -50.0, "xyz-789")
    text = alerter.send.call_args[0][0]
    assert "🔴" in text
    assert "-50.00" in text


@pytest.mark.asyncio
async def test_alert_circuit_breaker():
    alerter = _alerter()
    alerter.send = AsyncMock()
    await alerter.alert_circuit_breaker("drawdown_hourly", "2026-05-06T22:00:00+00:00")
    text = alerter.send.call_args[0][0]
    assert "Circuit Breaker" in text
    assert "drawdown_hourly" in text


@pytest.mark.asyncio
async def test_alert_health_failed():
    alerter = TelegramAlerter("tok123", "456", alerts={"health_failed": True})
    alerter.send = AsyncMock()
    await alerter.alert_health_failed({"ws": False, "data_fresh": False})
    text = alerter.send.call_args[0][0]
    assert "Health check" in text
    assert "ws" in text


@pytest.mark.asyncio
async def test_alert_daily_report_includes_optional_performance():
    alerter = TelegramAlerter("tok123", "456")
    alerter.send = AsyncMock()
    await alerter.alert_daily_report(3, "2026-05-09", total_pnl=12.5, win_rate=66.6)
    text = alerter.send.call_args[0][0]
    assert "Trades clôturés : 3" in text
    assert "+12.50 USDT" in text
    assert "66.6%" in text
