from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from core.constants import (
    CONFLUENCE_THRESHOLD,
    FEE_TAKER,
    MAX_HOLD_HOURS,
)
from core.market_data import (
    _compute_atr,
    _compute_atr_ratio,
    _compute_bollinger_bands,
    _compute_ema,
    _compute_rsi,
)
from core.risk_manager import RiskManager
from core.types import OHLCV, RiskParameters, Side, TradeResult, ExitReason


@dataclass
class BacktestConfig:
    symbol: str = "BTCUSDT"
    initial_capital: float = 300.0
    leverage: int = 5
    initial_position_fraction: float = 0.10
    kelly_cap: float = 0.25
    confluence_threshold: float = CONFLUENCE_THRESHOLD
    slippage_bps: float = 0.0


def run_replay(candles: list[OHLCV], config: BacktestConfig) -> dict[str, Any]:
    if len(candles) < 60:
        return _empty_result(config, "Pas assez de bougies pour rejouer la stratégie.")

    risk = RiskManager({
        "LEVERAGE": config.leverage,
        "INITIAL_POSITION_FRACTION": config.initial_position_fraction,
        "KELLY_CAP": config.kelly_cap,
    })
    capital = config.initial_capital
    trades: list[TradeResult] = []
    equity_curve: list[dict[str, Any]] = []
    position: dict[str, Any] | None = None

    for idx, candle in enumerate(candles):
        history = candles[:idx + 1]

        if position:
            closed = _maybe_close_position(position, candle, config)
            if closed:
                capital += closed.pnl_net
                trades.append(closed)
                position = None
                equity_curve.append({"timestamp": candle.timestamp.isoformat(), "equity": capital})
                continue
            equity_curve.append({
                "timestamp": candle.timestamp.isoformat(),
                "equity": capital + _unrealized_pnl(position, candle.close),
            })
            continue

        equity_curve.append({"timestamp": candle.timestamp.isoformat(), "equity": capital})

        signal_side = _signal_side(history, config.confluence_threshold)
        atr = _compute_atr(history)
        if signal_side is None or atr is None:
            continue

        params = risk.compute_risk_parameters(
            config.symbol, signal_side, candle.close, atr, capital, trades
        )
        if params is None:
            continue
        position = _open_position(config, signal_side, candle, params)

    if position:
        last = candles[-1]
        trades.append(_close_position(position, last.close, last.timestamp, ExitReason.TIME_EXIT, config))
        capital += trades[-1].pnl_net
        if equity_curve:
            equity_curve[-1] = {"timestamp": last.timestamp.isoformat(), "equity": capital}

    return _result(config, trades, equity_curve, capital)


def _signal_side(candles: list[OHLCV], threshold: float) -> Optional[Side]:
    long_score = _score(candles, Side.LONG)
    short_score = _score(candles, Side.SHORT)
    if long_score >= threshold and long_score >= short_score:
        return Side.LONG
    if short_score >= threshold:
        return Side.SHORT
    return None


def _score(candles: list[OHLCV], side: Side) -> float:
    mark = candles[-1].close
    bb = _compute_bollinger_bands(candles)
    rsi = _compute_rsi(candles)
    ema = _compute_ema(candles, period=min(80, max(20, len(candles) // 3)))
    atr_ratio = _compute_atr_ratio(candles)
    volume_ok = _volume_ratio_ok(candles)
    score = 0.0

    if bb is not None:
        upper, _, lower = bb
        if side == Side.LONG and mark < lower:
            score += 2
        if side == Side.SHORT and mark > upper:
            score += 2
    if rsi is not None:
        if side == Side.LONG and rsi < 35:
            score += 2
        if side == Side.SHORT and rsi > 65:
            score += 2
    if ema is not None:
        if side == Side.LONG and mark > ema:
            score += 2
        if side == Side.SHORT and mark < ema:
            score += 2
    if volume_ok:
        score += 1
    if atr_ratio is not None and 0.5 < atr_ratio < 2.0:
        score += 1

    # Replay has no historical order book; give neutral microstructure credit.
    score += 1
    return score


def _volume_ratio_ok(candles: list[OHLCV], period: int = 20) -> bool:
    if len(candles) < period + 1:
        return False
    previous = candles[-period - 1:-1]
    avg = sum(c.volume for c in previous) / len(previous)
    return avg > 0 and candles[-1].volume / avg > 1.2


def _open_position(
    config: BacktestConfig, side: Side, candle: OHLCV, params: RiskParameters
) -> dict[str, Any]:
    entry = _slipped_entry(candle.close, side, config.slippage_bps)
    quantity = (params.position_size_usdt * params.leverage) / entry
    return {
        "side": side,
        "entry": entry,
        "quantity": quantity,
        "sl": params.sl_price,
        "tp": params.tp_price,
        "entry_time": candle.timestamp,
        "max_favorable": entry,
        "min_favorable": entry,
    }


def _maybe_close_position(
    position: dict[str, Any], candle: OHLCV, config: BacktestConfig
) -> Optional[TradeResult]:
    side = position["side"]
    position["max_favorable"] = max(position["max_favorable"], candle.high)
    position["min_favorable"] = min(position["min_favorable"], candle.low)
    elapsed = (candle.timestamp - position["entry_time"]).total_seconds() / 3600

    if side == Side.LONG:
        if candle.low <= position["sl"]:
            return _close_position(position, position["sl"], candle.timestamp, ExitReason.STOP_LOSS, config)
        if candle.high >= position["tp"]:
            return _close_position(position, position["tp"], candle.timestamp, ExitReason.TAKE_PROFIT, config)
    else:
        if candle.high >= position["sl"]:
            return _close_position(position, position["sl"], candle.timestamp, ExitReason.STOP_LOSS, config)
        if candle.low <= position["tp"]:
            return _close_position(position, position["tp"], candle.timestamp, ExitReason.TAKE_PROFIT, config)

    if elapsed >= MAX_HOLD_HOURS:
        return _close_position(position, candle.close, candle.timestamp, ExitReason.TIME_EXIT, config)
    return None


def _close_position(
    position: dict[str, Any],
    raw_exit: float,
    timestamp: datetime,
    reason: ExitReason,
    config: BacktestConfig,
) -> TradeResult:
    side = position["side"]
    exit_price = _slipped_exit(raw_exit, side, config.slippage_bps)
    qty = position["quantity"]
    if side == Side.LONG:
        pnl_gross = (exit_price - position["entry"]) * qty
        mfe = max((position["max_favorable"] - position["entry"]) * qty, 0.0)
    else:
        pnl_gross = (position["entry"] - exit_price) * qty
        mfe = max((position["entry"] - position["min_favorable"]) * qty, 0.0)
    fees = (position["entry"] + exit_price) * qty * FEE_TAKER
    return TradeResult(
        position_id=f"bt-{int(timestamp.timestamp())}",
        symbol=config.symbol,
        side=side,
        pnl_net=pnl_gross - fees,
        pnl_gross=pnl_gross,
        fees=fees,
        funding=0.0,
        slippage_entry=0.0,
        slippage_exit=abs(exit_price - raw_exit),
        hold_time_hours=(timestamp - position["entry_time"]).total_seconds() / 3600,
        mae=0.0,
        mfe=mfe,
        exit_reason=reason,
        timestamp=timestamp,
    )


def _unrealized_pnl(position: dict[str, Any], mark_price: float) -> float:
    side = position["side"]
    qty = position["quantity"]
    if side == Side.LONG:
        return (mark_price - position["entry"]) * qty
    return (position["entry"] - mark_price) * qty


def _slipped_entry(price: float, side: Side, bps: float) -> float:
    slip = max(bps, 0.0) / 10_000.0
    return price * (1 + slip) if side == Side.LONG else price * (1 - slip)


def _slipped_exit(price: float, side: Side, bps: float) -> float:
    slip = max(bps, 0.0) / 10_000.0
    return price * (1 - slip) if side == Side.LONG else price * (1 + slip)


def _result(
    config: BacktestConfig,
    trades: list[TradeResult],
    equity_curve: list[dict[str, Any]],
    final_capital: float,
) -> dict[str, Any]:
    wins = [t.pnl_net for t in trades if t.pnl_net > 0]
    losses = [t.pnl_net for t in trades if t.pnl_net < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    return {
        "symbol": config.symbol,
        "initial_capital": config.initial_capital,
        "final_capital": round(final_capital, 6),
        "total_pnl": round(final_capital - config.initial_capital, 6),
        "trade_count": len(trades),
        "win_rate": round(len(wins) / len(trades) * 100, 2) if trades else None,
        "profit_factor": round(gross_profit / gross_loss, 3) if gross_loss else None,
        "max_drawdown": _max_drawdown(equity_curve),
        "equity_curve": equity_curve,
        "trades": [_trade_dict(t) for t in trades],
    }


def _empty_result(config: BacktestConfig, reason: str) -> dict[str, Any]:
    result = _result(config, [], [], config.initial_capital)
    result["warning"] = reason
    return result


def _max_drawdown(curve: list[dict[str, Any]]) -> float:
    peak = 0.0
    max_dd = 0.0
    for point in curve:
        equity = float(point["equity"])
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak)
    return round(max_dd * 100, 2)


def _trade_dict(trade: TradeResult) -> dict[str, Any]:
    return {
        "timestamp": trade.timestamp.isoformat(),
        "symbol": trade.symbol,
        "side": trade.side.value,
        "pnl_net": round(trade.pnl_net, 6),
        "pnl_gross": round(trade.pnl_gross, 6),
        "fees": round(trade.fees, 6),
        "hold_time_hours": round(trade.hold_time_hours, 3),
        "exit_reason": trade.exit_reason.value,
    }
