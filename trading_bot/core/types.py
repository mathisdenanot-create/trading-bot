from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional
import uuid


class TradingMode(str, Enum):
    PAPER = "paper"
    LIVE = "live"


class BotState(str, Enum):
    RUNNING = "running"
    HALTED = "halted"
    COOLDOWN = "cooldown"
    SHUTDOWN = "shutdown"


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP_MARKET = "STOP_MARKET"


class PositionStatus(str, Enum):
    OPEN = "open"
    CLOSED = "closed"
    PARTIAL = "partial"


class ExitReason(str, Enum):
    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"
    TRAILING_STOP = "trailing_stop"
    TIME_EXIT = "time_exit"
    INVERSE_SIGNAL = "inverse_signal"
    FUNDING_EXIT = "funding_exit"
    CIRCUIT_BREAKER = "circuit_breaker"
    MANUAL = "manual"


class VolatilityRegime(str, Enum):
    TOO_CALM = "too_calm"
    OPTIMAL = "optimal"
    CRISIS = "crisis"


@dataclass
class OHLCV:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class OrderBookLevel:
    price: float
    quantity: float


@dataclass
class OrderBook:
    symbol: str
    timestamp: datetime
    bids: list[OrderBookLevel]
    asks: list[OrderBookLevel]

    @property
    def best_bid(self) -> float:
        return self.bids[0].price if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return self.asks[0].price if self.asks else 0.0

    @property
    def mid_price(self) -> float:
        return (self.best_bid + self.best_ask) / 2.0

    @property
    def spread_pct(self) -> float:
        if self.mid_price == 0:
            return float("inf")
        return (self.best_ask - self.best_bid) / self.mid_price


@dataclass
class MarketSignal:
    symbol: str
    side: Side
    confluence_score: float
    bb_signal: bool
    rsi_signal: bool
    htf_signal: bool
    obi_signal: bool
    market_structure_signal: bool
    volume_signal: bool
    atr_regime_ok: bool
    spread_ok: bool
    volume_24h_ok: bool
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class RiskParameters:
    kelly_fraction: float
    position_size_usdt: float
    entry_price: float
    sl_price: float
    tp_price: float
    liq_price: float
    atr: float
    estimated_fees: float
    tp_net: float
    leverage: int = 1


@dataclass
class Position:
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    symbol: str = ""
    side: Side = Side.LONG
    status: PositionStatus = PositionStatus.OPEN
    entry_price: float = 0.0
    mark_price: float = 0.0
    quantity: float = 0.0
    sl_price: float = 0.0
    tp_price: float = 0.0
    liq_price: float = 0.0
    atr_at_entry: float = 0.0
    trailing_stop_price: Optional[float] = None
    breakeven_set: bool = False
    partial_exit_done: bool = False
    max_favorable_price: float = 0.0
    max_adverse_price: float = 0.0
    unrealized_pnl: float = 0.0
    realized_pnl: float = 0.0
    fees_paid: float = 0.0
    funding_paid: float = 0.0
    entry_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    exit_time: Optional[datetime] = None
    exit_reason: Optional[ExitReason] = None
    slippage_entry: float = 0.0
    slippage_exit: float = 0.0


@dataclass
class TradeResult:
    position_id: str
    symbol: str
    side: Side
    pnl_net: float
    pnl_gross: float
    fees: float
    funding: float
    slippage_entry: float
    slippage_exit: float
    hold_time_hours: float
    mae: float
    mfe: float
    exit_reason: ExitReason
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class PerformanceMetrics:
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate: float
    profit_factor: float
    expectancy: float
    sharpe_ratio: float
    sortino_ratio: float
    calmar_ratio: float
    max_drawdown: float
    recovery_factor: float
    avg_hold_hours: float
    avg_slippage_entry: float
    avg_slippage_exit: float
    computed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class HealthStatus:
    websocket_alive: bool
    balance_consistent: bool
    margin_sufficient: bool
    data_fresh: bool
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def healthy(self) -> bool:
        return all([
            self.websocket_alive,
            self.balance_consistent,
            self.margin_sufficient,
            self.data_fresh,
        ])
