"""Tests for PRIORITÉ 1 — Telegram configurable via UI.

Covers:
  - Database.get_setting / set_setting
  - TelegramAlerter alert filtering, reconfigure, test_connection
  - /api/telegram/config (GET + POST) and /api/telegram/test route handlers
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from utils.db import Database
from utils.telegram import DEFAULT_ALERTS, TelegramAlerter
from core.types import ExitReason, Side, TradeResult


# ─── Database settings ────────────────────────────────────────────────────────

@pytest.fixture
async def db(tmp_path):
    d = Database(path=tmp_path / "test.db")
    await d.connect()
    yield d
    await d.close()


@pytest.mark.asyncio
async def test_get_setting_missing_returns_none(db):
    assert await db.get_setting("nonexistent") is None


@pytest.mark.asyncio
async def test_set_and_get_setting(db):
    await db.set_setting("telegram_token", "tok123")
    assert await db.get_setting("telegram_token") == "tok123"


@pytest.mark.asyncio
async def test_set_setting_upsert(db):
    await db.set_setting("key", "first")
    await db.set_setting("key", "second")
    assert await db.get_setting("key") == "second"


@pytest.mark.asyncio
async def test_get_setting_before_connect_raises():
    d = Database()
    with pytest.raises(RuntimeError, match="before connect"):
        await d.get_setting("k")


@pytest.mark.asyncio
async def test_set_setting_before_connect_raises():
    d = Database()
    with pytest.raises(RuntimeError, match="before connect"):
        await d.set_setting("k", "v")


# ─── TelegramAlerter — alert filtering ────────────────────────────────────────

@pytest.mark.asyncio
async def test_alert_skipped_when_disabled_in_alerts():
    alerter = TelegramAlerter("tok", "123", alerts={"position_opened": False})
    alerter.send = AsyncMock()
    await alerter.alert_position_opened("BTCUSDT", "long", 100.0, 98.0, 103.0, "id1")
    alerter.send.assert_not_called()


@pytest.mark.asyncio
async def test_health_failed_off_by_default():
    alerter = TelegramAlerter("tok", "123")
    alerter.send = AsyncMock()
    await alerter.alert_health_failed({"ws": False})
    alerter.send.assert_not_called()


@pytest.mark.asyncio
async def test_health_failed_sent_when_enabled():
    alerter = TelegramAlerter("tok", "123", alerts={"health_failed": True})
    alerter.send = AsyncMock()
    await alerter.alert_health_failed({"ws": False})
    alerter.send.assert_called_once()


@pytest.mark.asyncio
async def test_daily_report_on_by_default():
    alerter = TelegramAlerter("tok", "123")
    alerter.send = AsyncMock()
    await alerter.alert_daily_report(5, "2026-05-07")
    alerter.send.assert_called_once()


@pytest.mark.asyncio
async def test_default_alerts_exported():
    assert "position_opened" in DEFAULT_ALERTS
    assert "circuit_breaker" in DEFAULT_ALERTS
    assert DEFAULT_ALERTS["health_failed"] is False


# ─── TelegramAlerter — reconfigure ───────────────────────────────────────────

def test_reconfigure_token_and_chat_id():
    alerter = TelegramAlerter("", "")
    assert not alerter.enabled
    alerter.reconfigure(token="new_tok", chat_id="999")
    assert alerter.enabled


def test_reconfigure_partial_update():
    alerter = TelegramAlerter("tok", "123")
    alerter.reconfigure(token="new_tok")
    assert alerter.enabled  # chat_id preserved


def test_reconfigure_alerts_merged():
    alerter = TelegramAlerter("tok", "123")
    assert alerter._alerts["health_failed"] is False
    alerter.reconfigure(alerts={"health_failed": True})
    assert alerter._alerts["health_failed"] is True
    assert alerter._alerts["position_opened"] is True  # preserved


def test_reconfigure_none_args_noop():
    alerter = TelegramAlerter("tok", "123")
    alerter.reconfigure()
    assert alerter.enabled


# ─── TelegramAlerter — test_connection ───────────────────────────────────────

@pytest.mark.asyncio
async def test_test_connection_disabled():
    alerter = TelegramAlerter("", "")
    ok, err = await alerter.test_connection()
    assert ok is False
    assert err is not None


@pytest.mark.asyncio
async def test_test_connection_success():
    alerter = TelegramAlerter("tok", "123")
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
        ok, err = await alerter.test_connection()

    assert ok is True
    assert err is None


@pytest.mark.asyncio
async def test_test_connection_http_error():
    alerter = TelegramAlerter("tok", "123")
    mock_resp = MagicMock()
    mock_resp.status = 401
    mock_resp.text = AsyncMock(return_value="Unauthorized")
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
        ok, err = await alerter.test_connection()

    assert ok is False
    assert "401" in err


@pytest.mark.asyncio
async def test_test_connection_network_exception():
    alerter = TelegramAlerter("tok", "123")
    with patch("aiohttp.ClientSession", side_effect=Exception("timeout")):
        ok, err = await alerter.test_connection()
    assert ok is False
    assert "timeout" in err


# ─── API endpoint handlers (called directly, no HTTP transport) ───────────────
#
# The route handlers are closures inside create_app() that read/write the
# module-level globals _settings_db and _telegram_alerter.  We inject a real
# temp DB, extract the handler callables from app.routes, and call them.

import web.dashboard as _dash
from web.dashboard import TelegramConfigUpdate, create_app
from fastapi.security import HTTPBasicCredentials


def _get_handler(app, path: str, method: str):
    """Return the endpoint callable for a given path and HTTP method."""
    from fastapi.routing import APIRoute
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path == path:
            if method.upper() in route.methods:
                return route.endpoint
    raise KeyError(f"{method} {path} not found")


@pytest.fixture
async def handlers(tmp_path):
    """Inject a temp settings DB and yield (get_cfg, set_cfg, test_tg)."""
    real_db = Database(path=tmp_path / "settings.db")
    await real_db.connect()

    _dash._settings_db = real_db
    _dash._telegram_alerter = None

    app = create_app()
    get_cfg  = _get_handler(app, "/api/telegram/config", "GET")
    post_cfg = _get_handler(app, "/api/telegram/config", "POST")
    test_tg  = _get_handler(app, "/api/telegram/test",   "POST")

    yield get_cfg, post_cfg, test_tg, app

    await real_db.close()
    _dash._settings_db = None
    _dash._telegram_alerter = None


@pytest.mark.asyncio
async def test_get_config_defaults(handlers):
    get_cfg, _, _, _ = handlers
    data = await get_cfg()
    assert data["token_set"] is False
    assert data["chat_id_set"] is False
    assert "position_opened" in data["alerts"]


def test_dashboard_auth_disabled_without_password(monkeypatch):
    import web.dashboard as _dash

    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    monkeypatch.delenv("DASHBOARD_HOST", raising=False)
    assert _dash._dashboard_auth(None) is None


def test_dashboard_auth_requires_password_on_public_host(monkeypatch):
    import web.dashboard as _dash

    monkeypatch.setenv("DASHBOARD_HOST", "0.0.0.0")
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)

    with pytest.raises(Exception):
        _dash._dashboard_auth(None)

    creds = HTTPBasicCredentials(username="admin", password="admin")
    assert _dash._dashboard_auth(creds) is None


def test_dashboard_auth_rejects_wrong_password(monkeypatch):
    import web.dashboard as _dash

    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_HOST", "127.0.0.1")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "secret")
    creds = HTTPBasicCredentials(username="admin", password="wrong")
    with pytest.raises(Exception):
        _dash._dashboard_auth(creds)


def test_public_dashboard_start_defaults_to_admin_credentials(monkeypatch):
    import main

    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    monkeypatch.delenv("DASHBOARD_USERNAME", raising=False)
    monkeypatch.delenv("DASHBOARD_HOST", raising=False)

    main._prepare_dashboard_access("0.0.0.0")

    assert _dash.os.environ["DASHBOARD_HOST"] == "0.0.0.0"
    assert _dash.os.environ["DASHBOARD_USERNAME"] == "admin"
    assert _dash.os.environ["DASHBOARD_PASSWORD"] == "admin"


def test_env_helpers_parse_numeric_safety_overrides(monkeypatch):
    monkeypatch.setenv("MAX_TRADES_PER_HOUR", "7")
    monkeypatch.setenv("BLACK_SWAN_DROP_PCT", "0.42")

    assert _dash._env_int("MAX_TRADES_PER_HOUR", 4) == 7
    assert _dash._env_float("BLACK_SWAN_DROP_PCT", 0.30) == 0.42


def test_env_helpers_keep_defaults_for_invalid_values(monkeypatch):
    monkeypatch.setenv("MAX_TRADES_PER_DAY", "twelve")
    monkeypatch.setenv("MIN_VOLUME_24H_BTCUSDT", "large")

    assert _dash._env_int("MAX_TRADES_PER_DAY", 12) == 12
    assert _dash._env_float("MIN_VOLUME_24H_BTCUSDT", 500_000_000) == 500_000_000


def test_default_trading_symbols_include_more_usdt_futures():
    symbols = _dash._normalize_symbols(_dash.DEFAULT_TRADING_SYMBOLS)

    assert symbols == [
        "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
        "DOGEUSDT", "ADAUSDT", "LINKUSDT", "AVAXUSDT", "LTCUSDT",
    ]


def test_volume_threshold_config_includes_popular_alt_markets(monkeypatch):
    monkeypatch.setenv("MIN_VOLUME_24H_SOLUSDT", "123456789")

    config = _dash._volume_threshold_config()

    assert config["MIN_VOLUME_24H_SOLUSDT"] == 123456789
    assert "MIN_VOLUME_24H_AVAXUSDT" in config
    assert "MIN_VOLUME_24H_PEPEUSDT" in config
    assert len(_dash.POPULAR_USDT_FUTURES) >= 40


@pytest.mark.asyncio
async def test_post_config_saves_token(handlers):
    get_cfg, post_cfg, _, _ = handlers
    result = await post_cfg(TelegramConfigUpdate(token="tok999"))
    assert result == {"status": "ok"}

    data = await get_cfg()
    assert data["token_set"] is True
    assert data["chat_id_set"] is False


@pytest.mark.asyncio
async def test_post_config_saves_alerts(handlers):
    get_cfg, post_cfg, _, _ = handlers
    await post_cfg(TelegramConfigUpdate(alerts={"health_failed": True}))

    data = await get_cfg()
    assert data["alerts"]["health_failed"] is True


@pytest.mark.asyncio
async def test_post_config_alerts_are_merged_across_saves(handlers):
    """Two successive single-key saves must both persist (no overwrite)."""
    get_cfg, post_cfg, _, _ = handlers
    await post_cfg(TelegramConfigUpdate(alerts={"health_failed": True}))
    await post_cfg(TelegramConfigUpdate(alerts={"position_opened": False}))

    data = await get_cfg()
    assert data["alerts"]["health_failed"] is True      # must survive second save
    assert data["alerts"]["position_opened"] is False   # second save applied


@pytest.mark.asyncio
async def test_post_config_hot_reloads_alerter(handlers):
    _, post_cfg, _, _ = handlers
    alerter = TelegramAlerter("old_tok", "old_chat")
    _dash._telegram_alerter = alerter

    await post_cfg(TelegramConfigUpdate(token="new_tok", chat_id="new_chat"))

    assert alerter._token == "new_tok"
    assert alerter._chat_id == "new_chat"


@pytest.mark.asyncio
async def test_test_telegram_no_config_returns_error(handlers):
    _, _, test_tg, _ = handlers
    data = await test_tg()
    assert data["ok"] is False
    assert data["error"] is not None


@pytest.mark.asyncio
async def test_test_telegram_with_saved_config(handlers):
    _, post_cfg, test_tg, _ = handlers
    await post_cfg(TelegramConfigUpdate(token="tok", chat_id="123"))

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
        data = await test_tg()

    assert data["ok"] is True


@pytest.mark.asyncio
async def test_saved_configs_roundtrip(handlers):
    _, _, _, app = handlers
    get_configs = _get_handler(app, "/api/configs", "GET")
    save_config = _get_handler(app, "/api/configs", "POST")

    await save_config(_dash.SavedConfig(name="Petit capital", config={"leverage": 5}))
    configs = await get_configs()

    assert configs[0]["name"] == "Petit capital"
    assert configs[0]["config"]["leverage"] == 5


@pytest.mark.asyncio
async def test_saved_configs_strip_live_api_secrets(handlers):
    _, _, _, app = handlers
    get_configs = _get_handler(app, "/api/configs", "GET")
    save_config = _get_handler(app, "/api/configs", "POST")

    await save_config(_dash.SavedConfig(
        name="Live test",
        config={"mode": "live", "api_key": "key", "api_secret": "secret", "leverage": 3},
    ))
    configs = await get_configs()

    assert configs[0]["config"]["leverage"] == 3
    assert "api_key" not in configs[0]["config"]
    assert "api_secret" not in configs[0]["config"]


@pytest.mark.asyncio
async def test_status_reports_saved_telegram_config_when_bot_stopped(handlers):
    _, post_cfg, _, app = handlers
    status = _get_handler(app, "/api/status", "GET")

    await post_cfg(TelegramConfigUpdate(token="tok", chat_id="123"))
    _dash._telegram_alerter = None

    result = await status()

    assert result["telegram_configured"] is True


@pytest.mark.asyncio
async def test_runtime_endpoint_reports_task_and_instance_state(handlers):
    _, _, _, app = handlers
    runtime = _get_handler(app, "/api/runtime", "GET")

    _dash._bot_instance = object()
    _dash._bot_started_at = "2026-05-09T10:00:00+00:00"
    _dash._bot_last_error = ""
    _dash._bot_last_stopped_at = ""
    _dash._bot_task = asyncio.create_task(asyncio.sleep(60))

    result = await runtime()

    assert result["task_active"] is True
    assert result["instance_active"] is True
    assert result["started_at"] == "2026-05-09T10:00:00+00:00"

    _dash._bot_task.cancel()
    await asyncio.gather(_dash._bot_task, return_exceptions=True)
    _dash._bot_task = None
    _dash._bot_instance = None


@pytest.mark.asyncio
async def test_status_includes_runtime_block(handlers):
    _, _, _, app = handlers
    status = _get_handler(app, "/api/status", "GET")

    result = await status()

    assert "runtime" in result
    assert "task_active" in result["runtime"]


@pytest.mark.asyncio
async def test_report_endpoint_returns_summary(handlers):
    _, _, _, app = handlers
    report = _get_handler(app, "/api/report", "GET")

    result = await report(format="json", paper=True, limit=10)

    assert "generated_at" in result
    assert result["trade_count"] == 0


@pytest.mark.asyncio
async def test_trades_endpoint_reads_connected_db(handlers, db):
    _, _, _, app = handlers
    trades = _get_handler(app, "/api/trades", "GET")
    _dash._db = db
    await db.save_trade(
        TradeResult(
            position_id="pos-1",
            symbol="BTCUSDT",
            side=Side.LONG,
            pnl_net=1.25,
            pnl_gross=1.5,
            fees=0.25,
            funding=0.0,
            slippage_entry=0.0,
            slippage_exit=0.0,
            hold_time_hours=0.5,
            mae=0.0,
            mfe=2.0,
            exit_reason=ExitReason.TAKE_PROFIT,
        ),
        is_paper=True,
    )

    result = await trades(limit=10, paper=True)

    assert len(result) == 1
    assert result[0]["symbol"] == "BTCUSDT"
    assert result[0]["pnl_net"] == 1.25
    _dash._db = None


@pytest.mark.asyncio
async def test_start_bot_rejects_risky_live_config(handlers):
    _, _, _, app = handlers
    start = _get_handler(app, "/api/bot/start", "POST")

    result = await start(_dash.BotStartConfig(
        mode="live",
        risk_preset="aggressive",
        api_key="key",
        api_secret="secret",
    ))

    assert "error" in result
    assert "agressif" in result["error"]


@pytest.mark.asyncio
async def test_start_bot_rejects_live_without_readiness_confirmation(handlers):
    _, _, _, app = handlers
    start = _get_handler(app, "/api/bot/start", "POST")

    result = await start(_dash.BotStartConfig(
        mode="live",
        risk_preset="balanced",
        api_key="key",
        api_secret="secret",
    ))

    assert "error" in result
    assert "Checklist live" in result["error"]


@pytest.mark.asyncio
async def test_start_bot_rejects_live_without_text_confirmation(handlers):
    _, _, _, app = handlers
    start = _get_handler(app, "/api/bot/start", "POST")

    result = await start(_dash.BotStartConfig(
        mode="live",
        risk_preset="balanced",
        initial_position_fraction=0.05,
        live_readiness_confirmed=True,
        api_key="key",
        api_secret="secret",
    ))

    assert "error" in result
    assert "LIVE" in result["error"]


@pytest.mark.asyncio
async def test_start_bot_rejects_invalid_capital_and_slippage(handlers):
    _, _, _, app = handlers
    start = _get_handler(app, "/api/bot/start", "POST")

    low_capital = await start(_dash.BotStartConfig(mode="paper", paper_balance=50))
    bad_slippage = await start(_dash.BotStartConfig(mode="paper", paper_slippage_bps=150))

    assert "simulation" in low_capital["error"]
    assert "slippage" in bad_slippage["error"]


@pytest.mark.asyncio
async def test_backtest_endpoint_uses_replay_when_candles_available(handlers, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from core.types import OHLCV

    _, _, _, app = handlers
    run_bt = _get_handler(app, "/api/backtest/run", "POST")

    async def fake_fetch(symbol, timeframe, limit):
        return [
            OHLCV(
                timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=15 * i),
                open=100.0,
                high=101.0,
                low=99.0,
                close=100.0 + (i % 10) * 0.1,
                volume=1000.0,
            )
            for i in range(80)
        ]

    monkeypatch.setattr(_dash, "_fetch_public_candles", fake_fetch)
    result = await run_bt(_dash.BacktestRequest(symbol="BTCUSDT", candle_limit=80))
    assert "equity_curve" in result
    assert result["symbol"] == "BTCUSDT"


@pytest.mark.asyncio
async def test_backtest_endpoint_returns_readable_fallback_when_candles_fail(handlers, monkeypatch):
    _, _, _, app = handlers
    run_bt = _get_handler(app, "/api/backtest/run", "POST")

    async def failing_fetch(symbol, timeframe, limit):
        raise RuntimeError("public candles unavailable")

    monkeypatch.setattr(_dash, "_fetch_public_candles", failing_fetch)
    result = await run_bt(_dash.BacktestRequest(capital=300.0, slippage_bps=2.0))

    assert result["quick_estimate"] is True
    assert result["final_capital"] == 300.0
    assert result["trade_count"] == 0
    assert result["slippage_per_trade"] > 0
    assert "warning" in result


def test_market_score_prefers_liquid_balanced_market():
    liquid = _dash._market_score({
        "symbol": "BTC/USDT:USDT",
        "quoteVolume": 900_000_000,
        "percentage": 4.0,
        "last": 100.0,
        "bid": 99.99,
        "ask": 100.01,
    })
    thin = _dash._market_score({
        "symbol": "TINY/USDT:USDT",
        "quoteVolume": 20_000_000,
        "percentage": 15.0,
        "last": 1.0,
        "bid": 0.99,
        "ask": 1.01,
    })

    assert liquid["score"] > thin["score"]
    assert liquid["symbol"] == "BTCUSDT"
    assert thin["risk"] == "élevé"


def test_add_decision_deduplicates_recent_repeated_decisions():
    _dash._state["decisions"] = []

    _dash.add_decision("BTCUSDT", "wait", "Signal insuffisant")
    _dash.add_decision("BTCUSDT", "wait", "Signal insuffisant")

    assert len(_dash._state["decisions"]) == 1
    assert _dash._state["decisions"][0]["count"] == 2
    assert _dash._state["decisions"][0]["symbol"] == "BTCUSDT"
    _dash._state["decisions"] = []


def test_add_notification_keeps_recent_typed_alerts():
    _dash._state["notifications"] = []

    _dash.add_notification("profit", "Trade gagnant", "BTCUSDT +2.50 USDT")
    _dash.add_notification("unknown", "Info", "Niveau inconnu")

    assert len(_dash._state["notifications"]) == 2
    assert _dash._state["notifications"][0]["level"] == "info"
    assert _dash._state["notifications"][1]["level"] == "profit"
    _dash._state["notifications"] = []


def test_add_notification_deduplicates_repeated_alerts():
    _dash._state["notifications"] = []

    _dash.add_notification("warning", "Santé à vérifier", "Données marché.")
    _dash.add_notification("warning", "Santé à vérifier", "Données marché.")

    assert len(_dash._state["notifications"]) == 1
    assert _dash._state["notifications"][0]["count"] == 2
    _dash._state["notifications"] = []


def test_build_report_includes_human_summary_metrics():
    report = _dash._build_report([
        {"pnl_net": 10.0, "hold_time_hours": 1.0},
        {"pnl_net": -4.0, "hold_time_hours": 3.0},
        {"pnl_net": 2.0, "hold_time_hours": 2.0},
    ], {"mode": "paper", "balance_usdt": 1008.0, "pnl_session": 8.0})

    assert report["summary"]["total_pnl_net"] == 8.0
    assert report["summary"]["best_trade"] == 10.0
    assert report["summary"]["worst_trade"] == -4.0
    assert report["summary"]["max_drawdown_net"] == -4.0
    assert report["summary"]["average_hold_time_hours"] == 2.0
    assert report["summary"]["winning_trades"] == 2
    assert "win_rate" in report["metrics"]


def test_report_csv_exports_summary_metrics():
    report = _dash._build_report([
        {"symbol": "BTCUSDT", "side": "long", "exit_reason": "take_profit", "pnl_net": 1.5},
    ], {"mode": "paper"})
    csv = _dash._report_csv(report)

    assert "average_pnl_net" in csv
    assert "best_trade" in csv
    assert "win_rate" in csv
    assert "BTCUSDT" in csv


def test_config_preflight_warns_about_tiny_exposure():
    result = _dash._config_preflight(_dash.BotStartConfig(
        mode="paper",
        paper_balance=100.0,
        leverage=1,
        initial_position_fraction=0.05,
    ))

    assert result["exposure_per_trade"] == 5.0
    assert result["warnings"]
    assert "minuscules" in result["warnings"][0]


def test_config_preflight_accepts_progressive_paper_setup():
    result = _dash._config_preflight(_dash.BotStartConfig(
        mode="paper",
        paper_balance=1000.0,
        leverage=3,
        initial_position_fraction=0.05,
        max_concurrent_trades=1,
    ))

    assert result["ok"] is True
    assert result["margin_per_trade"] == 50.0


def test_build_watchlist_prefers_low_risk_safe_markets():
    markets = [
        {"symbol": "BTCUSDT", "score": 90, "risk": "faible", "bot_compatible": True},
        {"symbol": "ETHUSDT", "score": 88, "risk": "faible", "bot_compatible": True},
        {"symbol": "SOLUSDT", "score": 80, "risk": "modéré", "bot_compatible": True},
        {"symbol": "TINYUSDT", "score": 99, "risk": "élevé", "bot_compatible": True},
    ]

    watchlist = _dash._build_watchlist(markets, "safe")

    assert watchlist["symbols"] == ["BTCUSDT", "ETHUSDT"]
    assert "liquides" in watchlist["reason"]


def test_build_watchlist_can_return_ten_markets():
    markets = [
        {"symbol": f"COIN{i}USDT", "score": 100 - i, "risk": "faible", "bot_compatible": True}
        for i in range(12)
    ]

    watchlist = _dash._build_watchlist(markets, "balanced")

    assert len(watchlist["symbols"]) == 10


def test_api_load_estimate_warns_above_ten_symbols():
    assert _dash._api_load_estimate(10)["level"] == "ok"
    assert _dash._api_load_estimate(15)["level"] == "warning"


def test_market_regime_blocks_dangerous_conditions():
    markets = [
        {"change_pct": 14.0, "risk": "élevé"},
        {"change_pct": -12.0, "risk": "élevé"},
    ]

    regime = _dash._market_regime(markets)

    assert regime["trade_allowed"] is False
    assert regime["label"] == "dangereux"


def test_opportunity_rows_explain_ready_market():
    rows = _dash._opportunity_rows([
        {"symbol": "BTCUSDT", "score": 82, "risk": "faible", "bot_compatible": True}
    ])

    assert rows[0]["action"] == "prêt"
    assert rows[0]["long_score"] > rows[0]["short_score"]


def test_build_shadow_report_summarizes_execution_delta():
    report = _dash._build_shadow_report([
        {"live_pnl_net": 10.0, "shadow_pnl_net": 12.0, "execution_delta": -2.0},
        {"live_pnl_net": 5.0, "shadow_pnl_net": 4.0, "execution_delta": 1.0},
    ])

    assert report["trade_count"] == 2
    assert report["live_total_pnl"] == pytest.approx(15.0)
    assert report["shadow_total_pnl"] == pytest.approx(16.0)
    assert report["execution_delta_total"] == pytest.approx(-1.0)
    assert report["worse_than_shadow_count"] == 1


def test_market_performance_groups_by_symbol():
    rows = _dash._market_performance([
        {"symbol": "BTCUSDT", "pnl_net": 10.0},
        {"symbol": "BTCUSDT", "pnl_net": -4.0},
        {"symbol": "ETHUSDT", "pnl_net": 3.0},
    ])

    assert rows[0]["symbol"] == "BTCUSDT"
    assert rows[0]["total_pnl"] == pytest.approx(6.0)
    assert rows[0]["win_rate"] == pytest.approx(50.0)


def test_recommended_settings_scales_with_capital():
    small = _dash._recommended_settings(100.0)
    larger = _dash._recommended_settings(2_000.0)

    assert small["leverage"] <= larger["leverage"]
    assert small["max_daily_loss_usdt"] >= 5.0
    assert len(larger["symbols"]) == 10


def test_compare_profiles_scales_with_capital():
    result = _dash._compare_profiles(300.0)

    assert result[0]["profile"] == "Prudent"
    assert result[0]["exposure_per_trade"] == 30.0
    assert result[1]["exposure_per_trade"] == 150.0
    assert result[2]["exposure_per_trade"] == 480.0


@pytest.mark.asyncio
async def test_markets_endpoint_returns_fallback_when_scan_fails(handlers, monkeypatch):
    _, _, _, app = handlers
    markets = _get_handler(app, "/api/markets", "GET")

    async def failing_scan(profile, limit, market_type):
        raise RuntimeError("binance unavailable")

    monkeypatch.setattr(_dash, "_fetch_public_markets", failing_scan)
    result = await markets(profile="safe", limit=3)

    assert result["profile"] == "safe"
    assert len(result["markets"]) == 3
    assert result["watchlist"]["symbols"]
    assert "warning" in result


@pytest.mark.asyncio
async def test_markets_endpoint_marks_spot_as_observation_only(handlers, monkeypatch):
    _, _, _, app = handlers
    markets = _get_handler(app, "/api/markets", "GET")

    async def fake_scan(profile, limit, market_type):
        meta = _dash._market_type_meta(market_type)
        item = _dash._market_score({
            "symbol": "BTC/USDT",
            "quoteVolume": 900_000_000,
            "percentage": 2.0,
            "last": 100.0,
            "bid": 99.99,
            "ask": 100.01,
        }, profile)
        item["market_type"] = market_type
        item["market_label"] = meta["label"]
        item["bot_compatible"] = meta["compatible"]
        item["compatibility_note"] = meta["note"]
        return [item]

    monkeypatch.setattr(_dash, "_fetch_public_markets", fake_scan)
    result = await markets(profile="balanced", limit=3, market_type="spot")

    assert result["market_type"] == "spot"
    assert result["bot_compatible"] is False
    assert result["markets"][0]["bot_compatible"] is False
