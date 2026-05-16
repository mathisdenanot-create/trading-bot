from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import HTMLResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core.backtester import BacktestConfig, run_replay
from core.market_data import _raw_to_ohlcv
from utils.logger import get_system_logger, log_event
from utils.telegram import DEFAULT_ALERTS, TelegramAlerter

_log = get_system_logger("Dashboard")
_STATIC = Path(__file__).parent / "static"
DEFAULT_TRADING_SYMBOLS = (
    "BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT,XRPUSDT,"
    "DOGEUSDT,ADAUSDT,LINKUSDT,AVAXUSDT,LTCUSDT"
)
POPULAR_USDT_FUTURES = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "ADAUSDT", "DOGEUSDT", "LINKUSDT", "AVAXUSDT", "LTCUSDT",
    "TRXUSDT", "DOTUSDT", "BCHUSDT", "NEARUSDT", "UNIUSDT",
    "AAVEUSDT", "ETCUSDT", "FILUSDT", "ATOMUSDT", "ARBUSDT",
    "OPUSDT", "INJUSDT", "APTUSDT", "SUIUSDT", "SEIUSDT",
    "FETUSDT", "RENDERUSDT", "ICPUSDT", "GALAUSDT", "SANDUSDT",
    "APEUSDT", "MANAUSDT", "CRVUSDT", "DYDXUSDT", "WLDUSDT",
    "JUPUSDT", "TIAUSDT", "PEPEUSDT", "WIFUSDT", "ORDIUSDT",
]
SYMBOL_VOLUME_DEFAULTS = {
    "BTCUSDT": 500_000_000.0,
    "ETHUSDT": 200_000_000.0,
    "SOLUSDT": 150_000_000.0,
    "BNBUSDT": 100_000_000.0,
    "XRPUSDT": 100_000_000.0,
    "ADAUSDT": 80_000_000.0,
    "DOGEUSDT": 80_000_000.0,
    "LINKUSDT": 60_000_000.0,
    "AVAXUSDT": 60_000_000.0,
    "LTCUSDT": 60_000_000.0,
    "TRXUSDT": 60_000_000.0,
    "DOTUSDT": 60_000_000.0,
    "BCHUSDT": 60_000_000.0,
    "NEARUSDT": 50_000_000.0,
    "UNIUSDT": 50_000_000.0,
    "AAVEUSDT": 40_000_000.0,
    "ETCUSDT": 40_000_000.0,
    "FILUSDT": 40_000_000.0,
    "ATOMUSDT": 40_000_000.0,
    "ARBUSDT": 40_000_000.0,
    "OPUSDT": 40_000_000.0,
    "INJUSDT": 35_000_000.0,
    "APTUSDT": 35_000_000.0,
    "SUIUSDT": 35_000_000.0,
    "SEIUSDT": 30_000_000.0,
    "FETUSDT": 30_000_000.0,
    "RENDERUSDT": 30_000_000.0,
    "ICPUSDT": 30_000_000.0,
    "GALAUSDT": 25_000_000.0,
    "SANDUSDT": 25_000_000.0,
    "APEUSDT": 25_000_000.0,
    "MANAUSDT": 25_000_000.0,
    "CRVUSDT": 25_000_000.0,
    "DYDXUSDT": 25_000_000.0,
    "WLDUSDT": 25_000_000.0,
    "JUPUSDT": 25_000_000.0,
    "TIAUSDT": 25_000_000.0,
    "PEPEUSDT": 25_000_000.0,
    "WIFUSDT": 25_000_000.0,
    "ORDIUSDT": 25_000_000.0,
}

# ── Shared state ──────────────────────────────────────────────────────────────
_state: dict[str, Any] = {
    "bot_state": "idle",
    "mode": "paper",
    "balance_usdt": 0.0,
    "pnl_session": 0.0,
    "open_positions": [],
    "health": {
        "websocket_alive": False,
        "balance_consistent": False,
        "margin_sufficient": False,
        "data_fresh": False,
    },
    "updated_at": "",
    "metrics": {"win_rate": None, "profit_factor": None, "sharpe_ratio": None},
    "no_trade_reasons": {},
    "activity": [],
    "notifications": [],
    "decisions": [],
    "config_summary": {},
    "halted_until": "",
}

_db: Any | None = None                        # trading DB (connected when bot runs)
_settings_db: Any | None = None               # always-on settings DB (lifespan)
_bot_task: asyncio.Task | None = None
_bot_instance: Any | None = None
_telegram_alerter: TelegramAlerter | None = None
_bot_started_at: str = ""
_bot_last_error: str = ""
_bot_last_stopped_at: str = ""
_security = HTTPBasic(auto_error=False)


def update_state(**kwargs: Any) -> None:
    """Called by TradingBot to push live data to the dashboard."""
    _state.update(kwargs)
    _state["updated_at"] = datetime.now(timezone.utc).isoformat()


def add_activity(kind: str, message: str, payload: dict[str, Any] | None = None) -> None:
    activity = list(_state.get("activity", []))
    activity.insert(0, {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "kind": kind,
        "message": message,
        "payload": payload or {},
    })
    _state["activity"] = activity[:50]


def add_notification(
    level: str,
    title: str,
    message: str,
    payload: dict[str, Any] | None = None,
) -> None:
    allowed = {"info", "warning", "danger", "profit"}
    clean_level = level if level in allowed else "info"
    notifications = list(_state.get("notifications", []))
    signature = f"{clean_level}:{title}:{message}"
    now = datetime.now(timezone.utc)
    if notifications and notifications[0].get("signature") == signature:
        last_ts = datetime.fromisoformat(notifications[0]["timestamp"])
        if (now - last_ts).total_seconds() < 300:
            notifications[0]["timestamp"] = now.isoformat()
            notifications[0]["count"] = int(notifications[0].get("count", 1)) + 1
            _state["notifications"] = notifications
            return
    notifications.insert(0, {
        "timestamp": now.isoformat(),
        "level": clean_level,
        "title": title,
        "message": message,
        "payload": payload or {},
        "signature": signature,
        "count": 1,
    })
    _state["notifications"] = notifications[:30]


def add_decision(
    symbol: str,
    kind: str,
    message: str,
    payload: dict[str, Any] | None = None,
) -> None:
    decisions = list(_state.get("decisions", []))
    signature = f"{symbol}:{kind}:{message}"
    now = datetime.now(timezone.utc)
    if decisions and decisions[0].get("signature") == signature:
        last_ts = datetime.fromisoformat(decisions[0]["timestamp"])
        if (now - last_ts).total_seconds() < 60:
            decisions[0]["timestamp"] = now.isoformat()
            decisions[0]["count"] = int(decisions[0].get("count", 1)) + 1
            _state["decisions"] = decisions
            return
    decisions.insert(0, {
        "timestamp": now.isoformat(),
        "symbol": symbol,
        "kind": kind,
        "message": message,
        "payload": payload or {},
        "signature": signature,
        "count": 1,
    })
    _state["decisions"] = decisions[:100]


def _runtime_status() -> dict[str, Any]:
    task_active = bool(_bot_task and not _bot_task.done())
    task_done = bool(_bot_task and _bot_task.done())
    task_cancelled = bool(_bot_task and _bot_task.cancelled())
    task_exception = ""
    if _bot_task and task_done and not task_cancelled:
        try:
            exc = _bot_task.exception()
            task_exception = str(exc) if exc else ""
        except Exception as exc:
            task_exception = str(exc)
    return {
        "task_active": task_active,
        "task_done": task_done,
        "task_cancelled": task_cancelled,
        "instance_active": _bot_instance is not None,
        "started_at": _bot_started_at,
        "stopped_at": _bot_last_stopped_at,
        "last_error": _bot_last_error or task_exception,
        "bot_state": _state.get("bot_state", "idle"),
        "halted_until": _state.get("halted_until", ""),
        "updated_at": _state.get("updated_at", ""),
    }


# ── Pydantic models ───────────────────────────────────────────────────────────

class BotStartConfig(BaseModel):
    mode: str = "paper"
    symbols: str = DEFAULT_TRADING_SYMBOLS
    risk_preset: str = "balanced"
    leverage: int = 5
    max_concurrent_trades: int = 3
    max_drawdown_hour: float = 5.0
    max_drawdown_day: float = 10.0
    max_drawdown_week: float = 20.0
    max_daily_loss_usdt: float = 0.0
    max_weekly_loss_usdt: float = 0.0
    kelly_cap: float = 0.25
    initial_position_fraction: float = 0.10
    margin_util_cap: float = 0.80
    paper_balance: float = 10_000.0
    planned_live_capital: float = 300.0
    paper_slippage_bps: float = 0.0
    auto_watchlist: bool = False
    paper_shadow_live: bool = True
    no_trade_bad_regime: bool = True
    observer_only: bool = False
    live_readiness_confirmed: bool = False
    live_confirmation: str = ""
    api_key: str = ""
    api_secret: str = ""


class TelegramConfigUpdate(BaseModel):
    token: str | None = None
    chat_id: str | None = None
    alerts: dict[str, bool] | None = None


class SavedConfig(BaseModel):
    name: str
    config: dict[str, Any]


class BacktestRequest(BaseModel):
    symbol: str = "BTCUSDT"
    timeframe: str = "15m"
    candle_limit: int = 500
    capital: float = 300.0
    leverage: int = 5
    initial_position_fraction: float = 0.10
    slippage_bps: float = 0.0
    move_pct: float = 1.0
    fee_rate: float = 0.0005
    trades: int = 10


class MultiBacktestRequest(BaseModel):
    symbols: str = DEFAULT_TRADING_SYMBOLS
    timeframe: str = "15m"
    candle_limit: int = 500
    capital: float = 300.0
    leverage: int = 5
    initial_position_fraction: float = 0.10
    slippage_bps: float = 0.0


class MarketScanRequest(BaseModel):
    profile: str = "balanced"
    limit: int = 40


class ProfileCompareRequest(BaseModel):
    capital: float = 300.0


# ── Helpers ───────────────────────────────────────────────────────────────────

def _compute_metrics(trades: list[dict]) -> dict:
    if not trades:
        return {"win_rate": None, "profit_factor": None, "sharpe_ratio": None}
    pnls = [float(t.get("pnl_net") or 0) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    win_rate = round(len(wins) / len(pnls) * 100, 1)
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else None
    sharpe: float | None = None
    if len(pnls) > 1:
        mean = sum(pnls) / len(pnls)
        std = math.sqrt(sum((p - mean) ** 2 for p in pnls) / len(pnls))
        if std > 0:
            sharpe = round((mean / std) * math.sqrt(252), 2)
    return {"win_rate": win_rate, "profit_factor": profit_factor, "sharpe_ratio": sharpe}


def _compute_daily_pnl(trades: list[dict]) -> float:
    today = datetime.now(timezone.utc).date().isoformat()
    total = 0.0
    for trade in trades:
        ts = str(trade.get("exit_time") or trade.get("created_at") or "")
        if ts.startswith(today):
            total += float(trade.get("pnl_net") or 0.0)
    return round(total, 6)


def _run_quick_backtest(req: BacktestRequest) -> dict[str, Any]:
    margin = req.capital * req.initial_position_fraction
    exposure = margin * req.leverage
    gross_per_trade = exposure * (req.move_pct / 100.0)
    fees_per_trade = exposure * req.fee_rate * 2
    slippage_per_trade = exposure * (req.slippage_bps / 10_000.0) * 2
    net_win = gross_per_trade - fees_per_trade - slippage_per_trade
    net_loss = -gross_per_trade - fees_per_trade - slippage_per_trade
    return {
        "symbol": req.symbol,
        "initial_capital": req.capital,
        "final_capital": req.capital,
        "total_pnl": 0.0,
        "trade_count": 0,
        "win_rate": None,
        "max_drawdown": 0.0,
        "equity_curve": [],
        "trades": [],
        "quick_estimate": True,
        "capital": req.capital,
        "margin_per_trade": round(margin, 4),
        "exposure_per_trade": round(exposure, 4),
        "move_pct": req.move_pct,
        "estimated_win_net": round(net_win, 4),
        "estimated_loss_net": round(net_loss, 4),
        "fees_per_trade": round(fees_per_trade, 4),
        "slippage_per_trade": round(slippage_per_trade, 4),
        "ten_wins": round(net_win * req.trades, 4),
        "ten_losses": round(net_loss * req.trades, 4),
        "note": "Simulation rapide basée sur l'exposition et les frais, pas encore un replay historique complet.",
    }


def _market_score(ticker: dict[str, Any], profile: str = "balanced") -> dict[str, Any]:
    symbol = str(ticker.get("symbol") or "")
    quote_volume = float(ticker.get("quoteVolume") or ticker.get("baseVolume") or 0.0)
    pct = abs(float(ticker.get("percentage") or 0.0))
    bid = float(ticker.get("bid") or 0.0)
    ask = float(ticker.get("ask") or 0.0)
    spread_pct = ((ask - bid) / ((ask + bid) / 2.0) * 100.0) if bid > 0 and ask > bid else None

    volume_score = min(quote_volume / 500_000_000.0, 1.0) * 45.0
    volatility_score = max(0.0, 1.0 - abs(pct - _target_volatility(profile)) / 12.0) * 35.0
    spread_score = 20.0 if spread_pct is None else max(0.0, 1.0 - spread_pct / 0.20) * 20.0
    total = round(volume_score + volatility_score + spread_score, 1)
    risk = _market_risk_label(pct, spread_pct, quote_volume)
    return {
        "symbol": symbol.replace("/", "").replace(":USDT", ""),
        "display_symbol": symbol,
        "quote_volume": round(quote_volume, 2),
        "change_pct": round(float(ticker.get("percentage") or 0.0), 2),
        "last": float(ticker.get("last") or 0.0),
        "spread_pct": round(spread_pct, 4) if spread_pct is not None else None,
        "score": total,
        "risk": risk,
        "reason": _market_reason(total, risk, quote_volume, pct),
    }


def _target_volatility(profile: str) -> float:
    return {"safe": 2.0, "balanced": 4.0, "aggressive": 7.0}.get(profile, 4.0)


def _market_risk_label(pct: float, spread_pct: float | None, quote_volume: float) -> str:
    if quote_volume < 100_000_000 or (spread_pct is not None and spread_pct > 0.15) or pct > 12:
        return "élevé"
    if quote_volume > 500_000_000 and pct < 6 and (spread_pct is None or spread_pct < 0.08):
        return "faible"
    return "modéré"


def _market_reason(score: float, risk: str, quote_volume: float, pct: float) -> str:
    if quote_volume < 100_000_000:
        return "Liquidité faible pour un bot prudent."
    if risk == "élevé":
        return "Marché plus nerveux, à réserver au paper ou à un profil avancé."
    if score >= 75:
        return "Bon compromis liquidité / mouvement."
    if pct < 1:
        return "Marché calme, peu d'opportunités immédiates."
    return "Marché acceptable, à surveiller."


def _fallback_markets(profile: str = "balanced") -> list[dict[str, Any]]:
    meta = _market_type_meta("usdt_futures")
    base = [
        {
            "symbol": symbol,
            "quoteVolume": 0,
            "percentage": 2.0 + (idx % 7) * 0.7,
            "last": 0,
            "bid": 0,
            "ask": 0,
        }
        for idx, symbol in enumerate(POPULAR_USDT_FUTURES)
    ]
    items = []
    for ticker in base:
        item = _market_score(ticker, profile)
        item["market_type"] = "usdt_futures"
        item["market_label"] = meta["label"]
        item["bot_compatible"] = meta["compatible"]
        item["compatibility_note"] = meta["note"]
        items.append(item)
    return items


def _build_watchlist(markets: list[dict[str, Any]], profile: str = "balanced") -> dict[str, Any]:
    compatible = [
        item for item in markets
        if item.get("bot_compatible", True) and item.get("risk") != "élevé"
    ]
    if profile == "safe":
        preferred = [item for item in compatible if item.get("risk") == "faible"]
        size = 10
    elif profile == "aggressive":
        preferred = compatible
        size = 10
    else:
        preferred = compatible
        size = 10
    selected = (preferred or compatible or markets)[:size]
    symbols = [str(item.get("symbol")) for item in selected if item.get("symbol")]
    if not symbols:
        symbols = ["BTCUSDT", "ETHUSDT"]
    reason = {
        "safe": "Sélection courte privilégiant les marchés liquides et peu risqués.",
        "balanced": "Sélection équilibrée entre liquidité, mouvement et risque.",
        "aggressive": "Sélection plus large, à tester en simulation avant réel.",
    }.get(profile, "Sélection basée sur le score marché.")
    return {
        "symbols": symbols,
        "reason": reason,
        "count": len(symbols),
    }


def _build_report(trades: list[dict], state: dict[str, Any]) -> dict[str, Any]:
    pnls = [float(t.get("pnl_net") or 0.0) for t in trades]
    metrics = _compute_metrics(trades)
    total = sum(pnls)
    avg_pnl = total / len(pnls) if pnls else 0.0
    best = max(pnls) if pnls else 0.0
    worst = min(pnls) if pnls else 0.0
    holds = [
        float(t.get("hold_time_hours") or 0.0)
        for t in trades
        if t.get("hold_time_hours") is not None
    ]
    avg_hold = sum(holds) / len(holds) if holds else 0.0
    equity = 0.0
    peak = 0.0
    max_drawdown = 0.0
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        max_drawdown = min(max_drawdown, equity - peak)
    summary = {
        "total_pnl_net": round(total, 6),
        "average_pnl_net": round(avg_pnl, 6),
        "best_trade": round(best, 6),
        "worst_trade": round(worst, 6),
        "max_drawdown_net": round(max_drawdown, 6),
        "average_hold_time_hours": round(avg_hold, 4),
        "winning_trades": len([p for p in pnls if p > 0]),
        "losing_trades": len([p for p in pnls if p < 0]),
        "flat_trades": len([p for p in pnls if p == 0]),
    }
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": state.get("mode"),
        "balance_usdt": state.get("balance_usdt"),
        "pnl_session": state.get("pnl_session"),
        "trade_count": len(trades),
        "total_pnl_net": summary["total_pnl_net"],
        "summary": summary,
        "metrics": metrics,
        "trades": trades,
    }


def _report_csv(report: dict[str, Any]) -> str:
    rows = ["metric,value"]
    for key in ("generated_at", "mode", "balance_usdt", "pnl_session", "trade_count", "total_pnl_net"):
        rows.append(f"{key},{report.get(key, '')}")
    summary = report.get("summary") or {}
    for key in (
        "average_pnl_net",
        "best_trade",
        "worst_trade",
        "max_drawdown_net",
        "average_hold_time_hours",
        "winning_trades",
        "losing_trades",
        "flat_trades",
    ):
        rows.append(f"{key},{summary.get(key, '')}")
    metrics = report.get("metrics") or {}
    for key in ("win_rate", "profit_factor", "sharpe_ratio"):
        rows.append(f"{key},{metrics.get(key, '')}")
    rows.append("")
    rows.append("symbol,side,exit_reason,pnl_net,hold_time_hours,exit_time,created_at")
    for trade in report["trades"]:
        rows.append(",".join(str(trade.get(k, "") or "") for k in (
            "symbol", "side", "exit_reason", "pnl_net", "hold_time_hours", "exit_time", "created_at"
        )))
    return "\n".join(rows) + "\n"


def _build_shadow_report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    live_total = sum(float(r.get("live_pnl_net") or 0.0) for r in rows)
    shadow_total = sum(float(r.get("shadow_pnl_net") or 0.0) for r in rows)
    delta_total = sum(float(r.get("execution_delta") or 0.0) for r in rows)
    worse = len([r for r in rows if float(r.get("execution_delta") or 0.0) < 0])
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trade_count": len(rows),
        "live_total_pnl": round(live_total, 6),
        "shadow_total_pnl": round(shadow_total, 6),
        "execution_delta_total": round(delta_total, 6),
        "avg_execution_delta": round(delta_total / len(rows), 6) if rows else 0.0,
        "worse_than_shadow_count": worse,
        "trades": rows,
    }


def _market_performance(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[float]] = {}
    for trade in trades:
        symbol = str(trade.get("symbol") or "")
        if not symbol:
            continue
        grouped.setdefault(symbol, []).append(float(trade.get("pnl_net") or 0.0))
    rows = []
    for symbol, pnls in grouped.items():
        wins = len([p for p in pnls if p > 0])
        rows.append({
            "symbol": symbol,
            "trade_count": len(pnls),
            "total_pnl": round(sum(pnls), 6),
            "avg_pnl": round(sum(pnls) / len(pnls), 6),
            "win_rate": round(wins / len(pnls) * 100, 2),
        })
    return sorted(rows, key=lambda row: row["total_pnl"], reverse=True)


def _recommended_settings(capital: float) -> dict[str, Any]:
    if capital < 200:
        profile, leverage, fraction, max_trades = "Prudent", 2, 0.05, 1
    elif capital < 1_000:
        profile, leverage, fraction, max_trades = "Équilibré léger", 3, 0.07, 2
    else:
        profile, leverage, fraction, max_trades = "Équilibré", 5, 0.10, 2
    margin = capital * fraction
    daily_loss = max(round(capital * 0.04, 2), 5.0)
    return {
        "capital": capital,
        "profile": profile,
        "leverage": leverage,
        "initial_position_fraction": fraction,
        "max_concurrent_trades": max_trades,
        "margin_per_trade": round(margin, 4),
        "exposure_per_trade": round(margin * leverage, 4),
        "max_daily_loss_usdt": daily_loss,
        "symbols": _normalize_symbols(DEFAULT_TRADING_SYMBOLS),
        "notes": [
            "Démarrer en paper avant le live.",
            "Garder la watchlist à 10 marchés maximum.",
            "Activer Telegram si le bot tourne sans surveillance.",
        ],
    }


def _validate_start_config(cfg: BotStartConfig) -> str:
    if cfg.mode not in {"paper", "live"}:
        return "Mode invalide"
    symbols = _normalize_symbols(cfg.symbols)
    if not symbols:
        return "At least one symbol required"
    if not (1 <= cfg.leverage <= 20):
        return "Le levier doit être compris entre 1x et 20x"
    if not (1 <= cfg.max_concurrent_trades <= 6):
        return "Le nombre de positions simultanées doit être compris entre 1 et 6"
    if not (0 < cfg.max_drawdown_hour < cfg.max_drawdown_day < cfg.max_drawdown_week):
        return "Les drawdowns doivent respecter: heure < jour < semaine"
    if cfg.max_daily_loss_usdt < 0 or cfg.max_weekly_loss_usdt < 0:
        return "Les limites de perte USDT doivent être positives ou à zéro"
    if not (0.01 <= cfg.initial_position_fraction <= 0.50):
        return "La marge par trade doit être comprise entre 1% et 50%"
    if not (0.01 <= cfg.kelly_cap <= 1.0):
        return "Le Kelly cap doit être compris entre 1% et 100%"
    if not (100 <= cfg.paper_balance <= 1_000_000):
        return "Le capital de simulation doit être compris entre 100 et 1 000 000 USDT"
    if not (50 <= cfg.planned_live_capital <= 1_000_000):
        return "Le capital réel prévu doit être compris entre 50 et 1 000 000 USDT"
    if not (0 <= cfg.paper_slippage_bps <= 100):
        return "Le slippage paper doit être compris entre 0 et 100 bps"
    if cfg.mode == "live" and cfg.risk_preset == "aggressive":
        return "Le profil agressif est bloqué en réel"
    if cfg.mode == "live" and cfg.initial_position_fraction > 0.10:
        return "En réel, la marge par trade est limitée à 10% pour commencer"
    if cfg.mode == "live" and not cfg.live_readiness_confirmed:
        return "Checklist live non validée"
    if cfg.mode == "live" and cfg.live_confirmation.strip() != "LIVE":
        return "Confirmation LIVE requise"
    return ""


def _config_preflight(cfg: BotStartConfig, telegram_configured: bool = False) -> dict[str, Any]:
    symbols = _normalize_symbols(cfg.symbols)
    capital = cfg.paper_balance if cfg.mode == "paper" else cfg.planned_live_capital
    margin_per_trade = capital * cfg.initial_position_fraction
    exposure_per_trade = margin_per_trade * cfg.leverage
    rough_stop_loss = margin_per_trade * 0.04 * cfg.max_concurrent_trades
    api_load = _api_load_estimate(len(symbols))
    warnings: list[str] = []
    suggestions: list[str] = []

    if exposure_per_trade < 25:
        warnings.append(
            "Exposition estimée très faible: les trades risquent de rester minuscules."
        )
        suggestions.append("Augmente légèrement la taille de base ou le levier, en restant prudent.")
    if cfg.mode == "live" and capital < 200:
        warnings.append("Capital réel prévu très limité: les frais et tailles minimales pèseront davantage.")
    if cfg.mode == "live" and not telegram_configured:
        warnings.append("Telegram n'est pas configuré: prévois une surveillance active.")
    if cfg.leverage > 5:
        warnings.append(f"Levier {cfg.leverage}x: les gains et les pertes bougent plus vite.")
    if cfg.initial_position_fraction > 0.10:
        warnings.append("Taille de base supérieure à 10%: risque cumulé plus fort.")
    if cfg.max_concurrent_trades > 2:
        warnings.append("Plus de deux positions simultanées: exposition totale plus difficile à suivre.")
    if len(symbols) > 10:
        warnings.append("Beaucoup de marchés sélectionnés: plus d'opportunités, mais plus de bruit.")
    if api_load["level"] != "ok":
        warnings.append(api_load["message"])
    if cfg.max_daily_loss_usdt and rough_stop_loss > cfg.max_daily_loss_usdt:
        warnings.append("La perte stop approximative dépasse la limite journalière USDT.")

    if not warnings:
        suggestions.append("Configuration cohérente pour un démarrage progressif.")
    if cfg.mode == "paper":
        suggestions.append("Lance d'abord en simulation, puis compare les résultats avec le rapport exporté.")

    return {
        "ok": not warnings,
        "mode": cfg.mode,
        "symbols": symbols,
        "capital": round(capital, 2),
        "margin_per_trade": round(margin_per_trade, 4),
        "exposure_per_trade": round(exposure_per_trade, 4),
        "rough_stop_loss": round(rough_stop_loss, 4),
        "max_daily_loss_usdt": cfg.max_daily_loss_usdt,
        "max_weekly_loss_usdt": cfg.max_weekly_loss_usdt,
        "api_load": api_load,
        "warnings": warnings,
        "suggestions": suggestions,
    }


def _compare_profiles(capital: float) -> list[dict[str, Any]]:
    profiles = [
        ("Prudent", 2, 0.05, 1),
        ("Équilibré", 5, 0.10, 2),
        ("Agressif", 8, 0.20, 3),
    ]
    rows = []
    for name, leverage, fraction, max_trades in profiles:
        margin = capital * fraction
        exposure = margin * leverage
        stop = margin * 0.04 * max_trades
        rows.append({
            "profile": name,
            "leverage": leverage,
            "initial_position_fraction": fraction,
            "max_concurrent_trades": max_trades,
            "margin_per_trade": round(margin, 4),
            "exposure_per_trade": round(exposure, 4),
            "rough_stop_loss": round(stop, 4),
        })
    return rows


def _api_load_estimate(symbol_count: int) -> dict[str, Any]:
    streams = symbol_count * 5
    rest_polls_per_5m = symbol_count * 3
    if symbol_count <= 10:
        level = "ok"
        message = "Charge API raisonnable."
    elif symbol_count <= 20:
        level = "warning"
        message = "Charge API élevée: surveille la fraîcheur des données."
    else:
        level = "danger"
        message = "Charge API très élevée: réduis la watchlist active."
    return {
        "symbol_count": symbol_count,
        "estimated_streams": streams,
        "rest_polls_per_5m": rest_polls_per_5m,
        "level": level,
        "message": message,
    }


def _market_regime(markets: list[dict[str, Any]]) -> dict[str, Any]:
    if not markets:
        return {
            "label": "indisponible",
            "trade_allowed": False,
            "reason": "Aucun marché disponible pour évaluer le régime.",
        }
    avg_move = sum(abs(float(m.get("change_pct") or 0.0)) for m in markets) / len(markets)
    high_risk = len([m for m in markets if m.get("risk") == "élevé"])
    high_risk_ratio = high_risk / max(len(markets), 1)
    if high_risk_ratio > 0.45 or avg_move > 10:
        return {
            "label": "dangereux",
            "trade_allowed": False,
            "reason": "Trop de marchés nerveux: observation recommandée.",
        }
    if avg_move < 1.0:
        return {
            "label": "calme",
            "trade_allowed": True,
            "reason": "Marché calme: moins d'opportunités immédiates.",
        }
    if avg_move > 5.0:
        return {
            "label": "volatil",
            "trade_allowed": True,
            "reason": "Volatilité élevée mais encore exploitable avec prudence.",
        }
    return {
        "label": "équilibré",
        "trade_allowed": True,
        "reason": "Conditions globales exploitables.",
    }


def _opportunity_rows(markets: list[dict[str, Any]], limit: int = 20) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    decisions = {
        d.get("symbol"): d for d in _state.get("decisions", [])
        if isinstance(d, dict) and d.get("symbol")
    }
    for market in markets[:limit]:
        score = float(market.get("score") or 0.0)
        risk = str(market.get("risk") or "modéré")
        compatible = bool(market.get("bot_compatible", True))
        if not compatible:
            action = "observation"
            reason = market.get("compatibility_note") or "Marché non branché au moteur."
        elif risk == "élevé":
            action = "attendre"
            reason = "Risque marché élevé."
        elif score >= 75:
            action = "prêt"
            reason = "Bon compromis liquidité / mouvement / spread."
        elif score >= 55:
            action = "surveiller"
            reason = "Conditions acceptables, signal encore à confirmer."
        else:
            action = "attendre"
            reason = "Score opportunité insuffisant."
        symbol = str(market.get("symbol") or "")
        last_decision = decisions.get(symbol, {})
        rows.append({
            "symbol": symbol,
            "score": round(score, 1),
            "long_score": round(score * 0.52, 1),
            "short_score": round(score * 0.48, 1),
            "action": action,
            "reason": last_decision.get("message") or reason,
            "risk": risk,
            "change_pct": market.get("change_pct"),
            "quote_volume": market.get("quote_volume"),
            "spread_pct": market.get("spread_pct"),
            "last_decision": last_decision,
        })
    return rows


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        log_event(_log, logging.WARNING, "INVALID_ENV_FLOAT", {"name": name, "value": raw})
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        log_event(_log, logging.WARNING, "INVALID_ENV_INT", {"name": name, "value": raw})
        return default


def _normalize_symbols(raw: str) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for symbol in raw.split(","):
        clean = symbol.strip().upper().replace("/", "").replace(":USDT", "")
        if not clean or clean in seen:
            continue
        normalized.append(clean)
        seen.add(clean)
    return normalized


def _volume_threshold_config() -> dict[str, float]:
    return {
        f"MIN_VOLUME_24H_{symbol}": _env_float(f"MIN_VOLUME_24H_{symbol}", default)
        for symbol, default in SYMBOL_VOLUME_DEFAULTS.items()
    }


def _sanitize_saved_config(config: dict[str, Any]) -> dict[str, Any]:
    clean = dict(config)
    clean.pop("api_key", None)
    clean.pop("api_secret", None)
    return clean


async def _load_telegram_settings() -> tuple[str, str, dict[str, bool]]:
    """Read token, chat_id, alerts from the settings DB (returns safe defaults)."""
    token = chat_id = ""
    alerts = dict(DEFAULT_ALERTS)
    if _settings_db is None:
        return token, chat_id, alerts
    try:
        token    = await _settings_db.get_setting("telegram_token")    or ""
        chat_id  = await _settings_db.get_setting("telegram_chat_id") or ""
        raw      = await _settings_db.get_setting("telegram_alerts")
        if raw:
            alerts.update(json.loads(raw))
    except Exception:
        pass
    return token, chat_id, alerts


async def _load_saved_configs() -> list[dict[str, Any]]:
    if _settings_db is None:
        return []
    raw = await _settings_db.get_setting("saved_configs")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    sanitized: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        clean = dict(item)
        cfg = clean.get("config")
        if isinstance(cfg, dict):
            clean["config"] = _sanitize_saved_config(cfg)
        sanitized.append(clean)
    return sanitized


async def _save_saved_configs(configs: list[dict[str, Any]]) -> None:
    if _settings_db is None:
        raise RuntimeError("Settings DB unavailable")
    clean_configs = []
    for item in configs:
        clean = dict(item)
        cfg = clean.get("config")
        if isinstance(cfg, dict):
            clean["config"] = _sanitize_saved_config(cfg)
        clean_configs.append(clean)
    await _settings_db.set_setting("saved_configs", json.dumps(clean_configs))


async def _fetch_public_candles(symbol: str, timeframe: str, limit: int):
    import ccxt.async_support as ccxt

    exchange = ccxt.binanceusdm({"enableRateLimit": True})
    try:
        raw = await exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
        return [_raw_to_ohlcv(c) for c in raw]
    finally:
        await exchange.close()


def _market_type_meta(market_type: str) -> dict[str, Any]:
    meta = {
        "usdt_futures": {
            "exchange": "binanceusdm",
            "label": "Futures USDT-M",
            "compatible": True,
            "note": "Compatible avec le bot actuel.",
        },
        "spot": {
            "exchange": "binance",
            "label": "Spot",
            "compatible": False,
            "note": "Consultation uniquement: le moteur actuel est conçu pour les futures USDT-M.",
        },
        "coin_futures": {
            "exchange": "binancecoinm",
            "label": "Futures COIN-M",
            "compatible": False,
            "note": "Consultation uniquement: contrats margés en crypto, non branchés au moteur actuel.",
        },
    }
    return meta.get(market_type, meta["usdt_futures"])


async def _fetch_public_markets(
    profile: str = "balanced",
    limit: int = 40,
    market_type: str = "usdt_futures",
) -> list[dict[str, Any]]:
    import ccxt.async_support as ccxt

    meta = _market_type_meta(market_type)
    exchange_factory = getattr(ccxt, meta["exchange"])
    exchange = exchange_factory({"enableRateLimit": True})
    try:
        tickers = await exchange.fetch_tickers()
        scored = []
        for ticker in tickers.values():
            if not _is_supported_market_ticker(ticker, market_type):
                continue
            item = _market_score(ticker, profile)
            item["market_type"] = market_type
            item["market_label"] = meta["label"]
            item["bot_compatible"] = meta["compatible"]
            item["compatibility_note"] = meta["note"]
            scored.append(item)
        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[:max(1, min(limit, 100))]
    finally:
        await exchange.close()


def _is_supported_market_ticker(ticker: dict[str, Any], market_type: str = "usdt_futures") -> bool:
    symbol = str(ticker.get("symbol") or "")
    if market_type == "spot":
        return symbol.endswith("/USDT") or symbol.endswith("USDT")
    if market_type == "coin_futures":
        return ":USD" in symbol or symbol.endswith("USD")
    return symbol.endswith("/USDT:USDT") or symbol.endswith("/USDT") or symbol.endswith("USDT")


def _dashboard_auth(
    credentials: HTTPBasicCredentials | None = Depends(_security),
) -> None:
    public_host = _dashboard_requires_password()
    password = os.environ.get("DASHBOARD_PASSWORD", "").strip()
    if public_host and not password:
        password = "admin"
    if not password:
        if public_host:
            raise _auth_required()
        return

    username = os.environ.get("DASHBOARD_USERNAME", "admin")
    if credentials is None:
        raise _auth_required()

    username_ok = secrets.compare_digest(credentials.username, username)
    password_ok = secrets.compare_digest(credentials.password, password)
    if not (username_ok and password_ok):
        raise _auth_required()


def _dashboard_requires_password() -> bool:
    host = os.environ.get("DASHBOARD_HOST", "127.0.0.1").strip().lower()
    return host not in {"", "127.0.0.1", "localhost", "::1"}


def _auth_required() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
        headers={"WWW-Authenticate": "Basic"},
    )


# ── Bot background task ───────────────────────────────────────────────────────

async def _run_bot(cfg: BotStartConfig) -> None:
    global _db, _bot_instance, _telegram_alerter, _bot_started_at, _bot_last_error, _bot_last_stopped_at
    import ccxt.pro as ccxtpro
    from core.executor import Executor
    from core.market_data import MarketData
    from core.market_intelligence import MarketIntelligence
    from core.risk_manager import RiskManager
    from core.trading_bot import TradingBot
    from core.types import TradingMode
    from utils.db import Database
    from utils.rate_limiter import BinanceRateLimiter

    tg_token, tg_chat_id, tg_alerts = await _load_telegram_settings()
    symbols = _normalize_symbols(cfg.symbols)
    if cfg.auto_watchlist:
        try:
            markets = await _fetch_public_markets(profile=cfg.risk_preset, limit=100, market_type="usdt_futures")
            auto = _build_watchlist(markets, cfg.risk_preset).get("symbols", [])
            if auto:
                symbols = _normalize_symbols(",".join(auto))
        except Exception as exc:
            log_event(_log, logging.WARNING, "AUTO_WATCHLIST_START_FAILED", {"error": str(exc)})

    config: dict[str, Any] = {
        "TRADING_MODE": cfg.mode,
        "SYMBOLS": ",".join(symbols),
        "LEVERAGE": cfg.leverage,
        "MAX_CONCURRENT_TRADES": cfg.max_concurrent_trades,
        "MAX_DRAWDOWN_PCT_HOUR": cfg.max_drawdown_hour,
        "MAX_DRAWDOWN_PCT_DAY": cfg.max_drawdown_day,
        "MAX_DRAWDOWN_PCT_WEEK": cfg.max_drawdown_week,
        "MAX_DAILY_LOSS_USDT": cfg.max_daily_loss_usdt,
        "MAX_WEEKLY_LOSS_USDT": cfg.max_weekly_loss_usdt,
        "SYMBOL_COOLDOWN_LOSSES": _env_int("SYMBOL_COOLDOWN_LOSSES", 2),
        "SYMBOL_COOLDOWN_HOURS": _env_float("SYMBOL_COOLDOWN_HOURS", 6),
        "PAPER_SHADOW_LIVE": cfg.paper_shadow_live,
        "NO_TRADE_BAD_REGIME": cfg.no_trade_bad_regime,
        "OBSERVER_ONLY": cfg.observer_only,
        "SHADOW_ALERT_DELTA_USDT": _env_float("SHADOW_ALERT_DELTA_USDT", 5.0),
        "KELLY_CAP": cfg.kelly_cap,
        "INITIAL_POSITION_FRACTION": cfg.initial_position_fraction,
        "MARGIN_UTIL_CAP": cfg.margin_util_cap,
        "PAPER_INITIAL_BALANCE_USDT": cfg.paper_balance,
        "PAPER_SLIPPAGE_BPS": cfg.paper_slippage_bps,
        "MIN_VOLUME_24H_DEFAULT": _env_float("MIN_VOLUME_24H_DEFAULT", 100_000_000),
        "MAX_TRADES_PER_HOUR": _env_int("MAX_TRADES_PER_HOUR", 4),
        "MAX_TRADES_PER_DAY": _env_int("MAX_TRADES_PER_DAY", 12),
        "BLACK_SWAN_DROP_PCT": _env_float("BLACK_SWAN_DROP_PCT", 0.30),
        "TELEGRAM_BOT_TOKEN": tg_token,
        "TELEGRAM_CHAT_ID": tg_chat_id,
        "TELEGRAM_ALERTS": tg_alerts,
    }
    config.update(_volume_threshold_config())

    exchange = ccxtpro.binanceusdm({
        "apiKey": cfg.api_key,
        "secret": cfg.api_secret,
        "options": {"defaultType": "future"},
    })

    db = Database()
    _db = db
    _bot_started_at = datetime.now(timezone.utc).isoformat()
    _bot_last_error = ""
    _bot_last_stopped_at = ""

    market_data   = MarketData(exchange, symbols)
    market_intel  = MarketIntelligence(market_data, config)
    risk_manager  = RiskManager(config)
    rate_limiter  = BinanceRateLimiter()
    executor      = Executor(exchange, rate_limiter, TradingMode(cfg.mode), config)
    bot           = TradingBot(market_data, market_intel, risk_manager, executor, db, config)
    _bot_instance = bot
    _telegram_alerter = bot._telegram

    update_state(
        bot_state="running",
        mode=cfg.mode,
        balance_usdt=cfg.paper_balance if cfg.mode == "paper" else 0.0,
        no_trade_reasons={},
        halted_until="",
        activity=[],
        notifications=[],
        decisions=[],
        config_summary={
            "risk_preset": cfg.risk_preset,
            "symbols": symbols,
            "leverage": cfg.leverage,
            "max_concurrent_trades": cfg.max_concurrent_trades,
            "kelly_cap": cfg.kelly_cap,
            "initial_position_fraction": cfg.initial_position_fraction,
            "drawdown_day": cfg.max_drawdown_day,
            "max_daily_loss_usdt": cfg.max_daily_loss_usdt,
            "max_weekly_loss_usdt": cfg.max_weekly_loss_usdt,
            "paper_slippage_bps": cfg.paper_slippage_bps,
            "api_load": _api_load_estimate(len(symbols)),
            "paper_shadow_live": cfg.paper_shadow_live,
            "observer_only": cfg.observer_only,
        },
    )
    if cfg.paper_shadow_live and cfg.mode == "live":
        add_activity("info", "Shadow paper activé pour comparer le live à une simulation parallèle.")
    add_activity(
        "start",
        f"Bot démarré en mode {cfg.mode} sur {', '.join(symbols)}.",
        {"risk_preset": cfg.risk_preset},
    )
    add_notification(
        "info",
        "Bot démarré",
        f"Mode {cfg.mode}, marchés suivis: {', '.join(symbols)}.",
        {"risk_preset": cfg.risk_preset},
    )

    try:
        await bot.start()
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        _bot_last_error = str(exc)
        log_event(_log, logging.ERROR, "BOT_CRASHED", {"error": str(exc)})
        add_notification("danger", "Bot arrêté sur erreur", str(exc))
    finally:
        _bot_instance = None
        _telegram_alerter = None
        _bot_last_stopped_at = datetime.now(timezone.utc).isoformat()
        update_state(bot_state="stopped")
        try:
            await bot.stop()
        except Exception:
            pass
        try:
            await exchange.close()
        except Exception:
            pass


# ── FastAPI app ───────────────────────────────────────────────────────────────

def create_app() -> FastAPI:

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        global _settings_db
        from utils.db import Database
        _settings_db = Database()
        await _settings_db.connect()
        yield
        if _settings_db:
            await _settings_db.close()
            _settings_db = None

    app = FastAPI(
        title="Trading Bot",
        docs_url=None,
        redoc_url=None,
        lifespan=_lifespan,
        dependencies=[Depends(_dashboard_auth)],
    )

    # ── Pages ─────────────────────────────────────────────────────────────────

    @app.get("/", response_class=HTMLResponse)
    async def config_page() -> str:
        return (_STATIC / "index.html").read_text(encoding="utf-8")

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard_page() -> str:
        return (_STATIC / "dashboard.html").read_text(encoding="utf-8")

    @app.get("/backtest", response_class=HTMLResponse)
    async def backtest_page() -> str:
        return (_STATIC / "backtest.html").read_text(encoding="utf-8")

    @app.get("/performance", response_class=HTMLResponse)
    async def performance_page() -> str:
        return (_STATIC / "performance.html").read_text(encoding="utf-8")

    @app.get("/live", response_class=HTMLResponse)
    async def live_page() -> str:
        return (_STATIC / "live.html").read_text(encoding="utf-8")

    @app.get("/markets", response_class=HTMLResponse)
    async def markets_page() -> str:
        return (_STATIC / "markets.html").read_text(encoding="utf-8")

    @app.post("/api/config/preflight")
    async def config_preflight(cfg: BotStartConfig) -> dict:
        tg_token, tg_chat_id, _ = await _load_telegram_settings()
        return _config_preflight(cfg, telegram_configured=bool(tg_token and tg_chat_id))

    @app.post("/api/config/compare-profiles")
    async def compare_profiles(req: ProfileCompareRequest) -> dict:
        capital = max(float(req.capital), 0.0)
        return {"capital": capital, "profiles": _compare_profiles(capital)}

    # ── Bot lifecycle ─────────────────────────────────────────────────────────

    @app.post("/api/bot/start")
    async def start_bot(cfg: BotStartConfig) -> dict:
        global _bot_task
        if _bot_task and not _bot_task.done():
            return {"error": "Bot already running"}
        config_error = _validate_start_config(cfg)
        if config_error:
            return {"error": config_error}
        if cfg.mode == "live" and (not cfg.api_key.strip() or not cfg.api_secret.strip()):
            return {"error": "API key and secret required for live mode"}
        _bot_task = asyncio.create_task(_run_bot(cfg))
        return {"status": "started"}

    @app.post("/api/bot/stop")
    async def stop_bot() -> dict:
        global _bot_task, _bot_instance
        if _bot_instance:
            try:
                await _bot_instance.stop()
            except Exception:
                pass
        if _bot_task and not _bot_task.done():
            _bot_task.cancel()
        _bot_instance = None
        update_state(bot_state="stopped")
        add_notification("info", "Bot arrêté", "Aucune nouvelle position ne sera ouverte.")
        return {"status": "stopped"}

    @app.post("/api/bot/panic")
    async def panic_bot() -> dict:
        global _bot_task, _bot_instance
        if _bot_instance:
            try:
                await _bot_instance.panic_stop()
            except Exception as exc:
                log_event(_log, logging.ERROR, "PANIC_STOP_FAILED", {"error": str(exc)})
                return {"error": "Panic stop failed"}
        if _bot_task and not _bot_task.done():
            _bot_task.cancel()
        _bot_instance = None
        update_state(bot_state="stopped")
        add_activity("panic", "Arrêt panique exécuté.")
        add_notification("danger", "Arrêt panique", "Le bot a reçu l’ordre de fermer et stopper.")
        return {"status": "panic_stopped"}

    # ── Data endpoints ────────────────────────────────────────────────────────

    @app.get("/api/status")
    async def api_status() -> dict:
        result = dict(_state)
        result["runtime"] = _runtime_status()
        if _db is not None:
            try:
                is_paper = _state.get("mode") == "paper"
                trades = await _db.fetch_recent_trades(limit=200, is_paper=is_paper)
                result["metrics"] = _compute_metrics(trades)
                result["pnl_day"] = _compute_daily_pnl(trades)
            except Exception:
                pass
        if _telegram_alerter and _telegram_alerter.enabled:
            result["telegram_configured"] = True
        else:
            tg_token, tg_chat_id, _ = await _load_telegram_settings()
            result["telegram_configured"] = bool(tg_token and tg_chat_id)
        return result

    @app.get("/api/runtime")
    async def api_runtime() -> dict:
        return _runtime_status()

    @app.get("/api/capital-history")
    async def api_capital_history(hours: int = 24, paper: bool = False) -> list:
        db = _db or _settings_db
        if db is None:
            return []
        try:
            return await db.fetch_capital_history(hours=hours, is_paper=paper)
        except Exception as exc:
            log_event(_log, logging.ERROR, "DASHBOARD_FETCH_CAPITAL", {"error": str(exc)})
            return []

    @app.get("/api/trades")
    async def api_trades(limit: int = 10, paper: bool = False) -> list:
        if _db is None:
            return []
        try:
            return await _db.fetch_recent_trades(limit=limit, is_paper=paper)
        except Exception as exc:
            log_event(_log, logging.ERROR, "DASHBOARD_FETCH_TRADES", {"error": str(exc)})
            return []

    @app.get("/api/report")
    async def api_report(format: str = "json", paper: bool = True, limit: int = 500):
        db = _db or _settings_db
        trades: list[dict[str, Any]] = []
        if db is not None:
            try:
                trades = await db.fetch_recent_trades(limit=limit, is_paper=paper)
            except Exception as exc:
                log_event(_log, logging.ERROR, "DASHBOARD_REPORT_FAILED", {"error": str(exc)})
        report = _build_report(trades, dict(_state))
        if format == "csv":
            return Response(
                _report_csv(report),
                media_type="text/csv",
                headers={"Content-Disposition": "attachment; filename=trading_report.csv"},
            )
        return report

    @app.get("/api/shadow-report")
    async def api_shadow_report(limit: int = 200) -> dict:
        db = _db or _settings_db
        if db is None:
            return _build_shadow_report([])
        try:
            rows = await db.fetch_shadow_trades(limit=limit)
        except Exception as exc:
            log_event(_log, logging.ERROR, "DASHBOARD_SHADOW_REPORT_FAILED", {"error": str(exc)})
            rows = []
        return _build_shadow_report(rows)

    @app.get("/api/market-performance")
    async def api_market_performance(paper: bool = True, limit: int = 500) -> dict:
        db = _db or _settings_db
        trades: list[dict[str, Any]] = []
        if db is not None:
            try:
                trades = await db.fetch_recent_trades(limit=limit, is_paper=paper)
            except Exception as exc:
                log_event(_log, logging.ERROR, "MARKET_PERFORMANCE_FAILED", {"error": str(exc)})
        return {
            "paper": paper,
            "markets": _market_performance(trades),
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    @app.get("/api/recommendations")
    async def api_recommendations(capital: float = 300.0) -> dict:
        return _recommended_settings(max(float(capital), 0.0))

    @app.post("/api/backtest/run")
    async def run_backtest(req: BacktestRequest) -> dict:
        try:
            candles = await _fetch_public_candles(req.symbol, req.timeframe, req.candle_limit)
            return run_replay(candles, BacktestConfig(
                symbol=req.symbol,
                initial_capital=req.capital,
                leverage=req.leverage,
                initial_position_fraction=req.initial_position_fraction,
                slippage_bps=req.slippage_bps,
            ))
        except Exception as exc:
            log_event(_log, logging.WARNING, "BACKTEST_FETCH_FAILED", {"error": str(exc)})
            quick = _run_quick_backtest(req)
            quick["warning"] = "Impossible de récupérer l'historique public. Résultat estimatif rapide affiché."
            return quick

    @app.post("/api/backtest/multi")
    async def run_multi_backtest(req: MultiBacktestRequest) -> dict:
        symbols = _normalize_symbols(req.symbols)[:20]
        results: list[dict[str, Any]] = []
        for symbol in symbols:
            single = BacktestRequest(
                symbol=symbol,
                timeframe=req.timeframe,
                candle_limit=req.candle_limit,
                capital=req.capital,
                leverage=req.leverage,
                initial_position_fraction=req.initial_position_fraction,
                slippage_bps=req.slippage_bps,
            )
            results.append(await run_backtest(single))
        ranked = sorted(
            results,
            key=lambda item: float(item.get("total_pnl") or 0.0),
            reverse=True,
        )
        return {
            "symbols": symbols,
            "count": len(results),
            "ranked": ranked,
            "best_symbol": ranked[0].get("symbol") if ranked else None,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    @app.post("/api/backtest/presets")
    async def run_preset_backtests(req: BacktestRequest) -> dict:
        presets = {
            "Prudent": (2, 0.05),
            "Équilibré": (5, 0.10),
            "Agressif": (8, 0.20),
        }
        rows = []
        for name, (leverage, fraction) in presets.items():
            single = BacktestRequest(
                symbol=req.symbol,
                timeframe=req.timeframe,
                candle_limit=req.candle_limit,
                capital=req.capital,
                leverage=leverage,
                initial_position_fraction=fraction,
                slippage_bps=req.slippage_bps,
            )
            result = await run_backtest(single)
            result["preset"] = name
            rows.append(result)
        rows.sort(key=lambda item: float(item.get("total_pnl") or 0.0), reverse=True)
        return {
            "symbol": req.symbol,
            "ranked": rows,
            "best_preset": rows[0].get("preset") if rows else None,
        }

    @app.get("/api/markets")
    async def api_markets(
        profile: str = "balanced",
        limit: int = 40,
        market_type: str = "usdt_futures",
    ) -> dict:
        meta = _market_type_meta(market_type)
        try:
            markets = await _fetch_public_markets(profile=profile, limit=limit, market_type=market_type)
            return {
                "profile": profile,
                "market_type": market_type,
                "market_label": meta["label"],
                "bot_compatible": meta["compatible"],
                "compatibility_note": meta["note"],
                "watchlist": _build_watchlist(markets, profile),
                "markets": markets,
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }
        except Exception as exc:
            log_event(_log, logging.WARNING, "MARKET_SCAN_FAILED", {"error": str(exc)})
            fallback = _fallback_markets(profile)[:limit]
            return {
                "profile": profile,
                "market_type": "usdt_futures",
                "market_label": "Futures USDT-M",
                "bot_compatible": True,
                "compatibility_note": "Compatible avec le bot actuel.",
                "watchlist": _build_watchlist(fallback, profile),
                "markets": fallback,
                "warning": "Scan Binance indisponible. Liste de base affichée.",
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }

    @app.get("/api/opportunities")
    async def api_opportunities(profile: str = "balanced", limit: int = 40) -> dict:
        try:
            markets = await _fetch_public_markets(profile=profile, limit=limit, market_type="usdt_futures")
        except Exception as exc:
            log_event(_log, logging.WARNING, "OPPORTUNITIES_SCAN_FAILED", {"error": str(exc)})
            markets = _fallback_markets(profile)[:limit]
        opportunities = _opportunity_rows(markets, limit=limit)
        regime = _market_regime(markets)
        watchlist = _build_watchlist(markets, profile)
        return {
            "profile": profile,
            "regime": regime,
            "api_load": _api_load_estimate(len(watchlist.get("symbols", []))),
            "watchlist": watchlist,
            "opportunities": opportunities,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    @app.get("/api/markets/auto-watchlist")
    async def api_auto_watchlist(profile: str = "balanced", limit: int = 100) -> dict:
        try:
            markets = await _fetch_public_markets(profile=profile, limit=limit, market_type="usdt_futures")
        except Exception as exc:
            log_event(_log, logging.WARNING, "AUTO_WATCHLIST_SCAN_FAILED", {"error": str(exc)})
            markets = _fallback_markets(profile)[:limit]
        regime = _market_regime(markets)
        watchlist = _build_watchlist(markets, profile)
        return {
            "profile": profile,
            "regime": regime,
            "watchlist": watchlist,
            "symbols": watchlist["symbols"],
            "api_load": _api_load_estimate(len(watchlist["symbols"])),
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    # ── Saved configurations ─────────────────────────────────────────────────

    @app.get("/api/configs")
    async def get_configs() -> list:
        try:
            return await _load_saved_configs()
        except Exception:
            return []

    @app.post("/api/configs")
    async def save_config(cfg: SavedConfig) -> dict:
        if _settings_db is None:
            return {"error": "Settings DB unavailable"}
        configs = await _load_saved_configs()
        clean_name = cfg.name.strip()
        if not clean_name:
            return {"error": "Name required"}
        configs = [c for c in configs if c.get("name") != clean_name]
        configs.insert(0, {
            "name": clean_name,
            "config": _sanitize_saved_config(cfg.config),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        await _save_saved_configs(configs[:20])
        return {"status": "ok"}

    @app.delete("/api/configs/{name}")
    async def delete_config(name: str) -> dict:
        if _settings_db is None:
            return {"error": "Settings DB unavailable"}
        configs = [c for c in await _load_saved_configs() if c.get("name") != name]
        await _save_saved_configs(configs)
        return {"status": "ok"}

    # ── Telegram endpoints ────────────────────────────────────────────────────

    @app.get("/api/telegram/config")
    async def get_telegram_config() -> dict:
        tg_token, tg_chat_id, alerts = await _load_telegram_settings()
        return {
            "token_set":   bool(tg_token),
            "chat_id_set": bool(tg_chat_id),
            "alerts":      alerts,
        }

    @app.post("/api/telegram/config")
    async def set_telegram_config(cfg: TelegramConfigUpdate) -> dict:
        if _settings_db is None:
            return {"error": "Settings DB unavailable"}
        if cfg.token is not None:
            await _settings_db.set_setting("telegram_token", cfg.token)
        if cfg.chat_id is not None:
            await _settings_db.set_setting("telegram_chat_id", cfg.chat_id)
        if cfg.alerts is not None:
            raw = await _settings_db.get_setting("telegram_alerts")
            existing: dict = json.loads(raw) if raw else {}
            existing.update(cfg.alerts)
            await _settings_db.set_setting("telegram_alerts", json.dumps(existing))
        if _telegram_alerter is not None:
            _telegram_alerter.reconfigure(
                token=cfg.token,
                chat_id=cfg.chat_id,
                alerts=cfg.alerts,
            )
        return {"status": "ok"}

    @app.post("/api/telegram/test")
    async def test_telegram() -> dict:
        alerter = _telegram_alerter
        if alerter is None or not alerter.enabled:
            tg_token, tg_chat_id, _ = await _load_telegram_settings()
            if not tg_token or not tg_chat_id:
                return {"ok": False, "error": "Token et chat_id non configurés"}
            alerter = TelegramAlerter(tg_token, tg_chat_id)
        ok, error = await alerter.test_connection()
        return {"ok": ok, "error": error}

    app.mount("/static", StaticFiles(directory=_STATIC), name="static")
    return app
