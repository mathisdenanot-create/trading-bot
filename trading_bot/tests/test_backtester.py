from __future__ import annotations

from datetime import datetime, timedelta, timezone

from core.backtester import BacktestConfig, run_replay
from core.types import OHLCV


def candle(i: int, close: float, volume: float = 1000.0) -> OHLCV:
    return OHLCV(
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=15 * i),
        open=close,
        high=close * 1.004,
        low=close * 0.996,
        close=close,
        volume=volume,
    )


def test_replay_returns_warning_when_not_enough_candles():
    result = run_replay([candle(i, 100.0) for i in range(10)], BacktestConfig())
    assert result["trade_count"] == 0
    assert "warning" in result


def test_replay_runs_on_historical_candles():
    prices = []
    for i in range(120):
        base = 100 + (i % 30) * 0.2
        shock = 5 if i in (70, 95) else 0
        prices.append(base + shock)
    candles = [candle(i, p, volume=2000.0 if i in (70, 95) else 1000.0) for i, p in enumerate(prices)]

    result = run_replay(
        candles,
        BacktestConfig(initial_capital=300.0, leverage=5, initial_position_fraction=0.10),
    )

    assert "final_capital" in result
    assert "equity_curve" in result
    assert isinstance(result["trades"], list)
