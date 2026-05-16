from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from core.constants import (
    BLACK_SWAN_DROP_PCT,
    BREAKEVEN_ATR_TRIGGER,
    CONFLUENCE_COOLDOWN,
    CONFLUENCE_THRESHOLD,
    CONSECUTIVE_LOSS_MAX,
    COOLDOWN_HOURS,
    FEE_MAKER,
    FEE_TAKER,
    FUNDING_LONG_EXIT,
    FUNDING_SHORT_EXIT,
    INITIAL_KELLY_FRACTION,
    KELLY_CAP_DEFAULT,
    KELLY_COOLDOWN_FACTOR,
    MAX_HOLD_HOURS,
    MAX_TRADES_PER_DAY,
    MAX_TRADES_PER_HOUR,
    MIN_POSITION_USDT,
    NO_AVERAGE_DOWN_ATR_MULT,
    PORTFOLIO_HEAT_MAX,
    SL_ATR_MULT,
    TP_ATR_MULT,
    TRAIL_ATR_DISTANCE,
    TRAIL_ATR_TRIGGER,
)
from core.types import (
    BotState, ExitReason, Position, RiskParameters, Side, TradeResult
)
from utils.logger import get_trading_logger, log_event

_log = get_trading_logger("RiskManager")

_MAINTENANCE_MARGIN_RATE = 0.004  # 0.4% for Binance BTC tier-1


class RiskManager:
    def __init__(self, config: dict) -> None:
        self._config = config
        self._state: BotState = BotState.RUNNING
        self._consecutive_losses: int = 0
        self._kelly_multiplier: float = 1.0
        self._confluence_threshold: int = CONFLUENCE_THRESHOLD
        self._halted_until: Optional[datetime] = None
        self._cooldown_until: Optional[datetime] = None
        self._capital_at_start_of_hour: float = 0.0
        self._capital_at_start_of_day: float = 0.0
        self._capital_at_start_of_week: float = 0.0
        self._capital_last_tick: float = 0.0  # updated every trading cycle for black swan detection
        self._trade_open_timestamps: list[datetime] = []
        self._symbol_loss_streaks: dict[str, int] = {}
        self._symbol_cooldowns: dict[str, datetime] = {}

    # ─── Public properties ────────────────────────────────────────────────────

    @property
    def state(self) -> BotState:
        return self._state

    @property
    def confluence_threshold(self) -> int:
        return self._confluence_threshold

    @property
    def kelly_multiplier(self) -> float:
        return self._kelly_multiplier

    @property
    def snapshots_initialized(self) -> bool:
        return self._capital_at_start_of_day > 0.0 and self._capital_at_start_of_week > 0.0

    @property
    def halted_until(self) -> Optional[datetime]:
        return self._halted_until

    @property
    def is_permanent_halt(self) -> bool:
        return bool(self._halted_until and self._halted_until.year == 9999)

    # ─── Position sizing ──────────────────────────────────────────────────────

    def compute_risk_parameters(
        self,
        symbol: str,
        side: Side,
        entry_price: float,
        atr: float,
        capital: float,
        trade_history: list[TradeResult],
    ) -> Optional[RiskParameters]:
        kelly = self.compute_kelly_fraction(trade_history)
        if kelly <= 0.0:
            return None

        position_size = capital * kelly
        if position_size < MIN_POSITION_USDT:
            return None

        sl_price = _compute_sl(side, entry_price, atr)
        tp_price = _compute_tp(side, entry_price, atr)
        leverage = int(self._config.get("LEVERAGE", 5))
        quantity = (position_size * leverage) / entry_price
        liq_price = self.compute_liquidation_price(side, entry_price, leverage, quantity)
        if side == Side.LONG and sl_price <= liq_price * 1.01:
            log_event(_log, logging.WARNING, "SL_BELOW_LIQ",
                      {"symbol": symbol, "sl": sl_price, "liq": liq_price})
            return None
        if side == Side.SHORT and sl_price >= liq_price * 0.99:
            log_event(_log, logging.WARNING, "SL_ABOVE_LIQ",
                      {"symbol": symbol, "sl": sl_price, "liq": liq_price})
            return None
        fees = _estimate_fees(position_size, entry_price, tp_price, leverage)
        tp_gross = abs(tp_price - entry_price) * quantity
        tp_net = tp_gross - fees

        if tp_net <= 0:
            log_event(_log, logging.WARNING, "TP_NET_NEGATIVE",
                      {"symbol": symbol, "tp_net": tp_net, "fees": fees})
            return None

        return RiskParameters(
            kelly_fraction=kelly,
            position_size_usdt=position_size,
            entry_price=entry_price,
            sl_price=sl_price,
            tp_price=tp_price,
            liq_price=liq_price,
            atr=atr,
            estimated_fees=fees,
            tp_net=tp_net,
            leverage=leverage,
        )

    def compute_kelly_fraction(self, trade_history: list[TradeResult]) -> float:
        if not trade_history:
            return self._initial_position_fraction()

        wins = [t.pnl_net for t in trade_history if t.pnl_net > 0]
        losses = [abs(t.pnl_net) for t in trade_history if t.pnl_net < 0]

        if not wins or not losses:
            return self._initial_position_fraction()

        win_rate = len(wins) / len(trade_history)
        loss_rate = 1.0 - win_rate
        avg_win = sum(wins) / len(wins)
        avg_loss = sum(losses) / len(losses)

        if avg_win == 0.0:
            return 0.0

        kelly_raw = (win_rate * avg_win - loss_rate * avg_loss) / avg_win
        if kelly_raw <= 0.0:
            return 0.0

        kelly_cap = float(self._config.get("KELLY_CAP", KELLY_CAP_DEFAULT))
        return min(kelly_raw * self._kelly_multiplier, kelly_cap)

    def _initial_position_fraction(self) -> float:
        fraction = float(
            self._config.get("INITIAL_POSITION_FRACTION", INITIAL_KELLY_FRACTION)
        )
        kelly_cap = float(self._config.get("KELLY_CAP", KELLY_CAP_DEFAULT))
        return min(max(fraction, 0.0), kelly_cap)

    def compute_portfolio_heat(
        self, open_positions: list[Position], capital: float
    ) -> float:
        if not open_positions or capital <= 0:
            return 0.0
        total_risk = sum(
            abs(p.entry_price - p.sl_price) * p.quantity for p in open_positions
        )
        return total_risk / capital

    def compute_liquidation_price(
        self, side: Side, entry_price: float, leverage: int, quantity: float
    ) -> float:
        mmr = _MAINTENANCE_MARGIN_RATE
        if side == Side.LONG:
            return entry_price * (1.0 - 1.0 / leverage + mmr)
        return entry_price * (1.0 + 1.0 / leverage - mmr)

    # ─── Entry guards ─────────────────────────────────────────────────────────

    def is_entry_allowed(
        self, capital: float, open_positions: list[Position]
    ) -> tuple[bool, str]:
        if self._state == BotState.HALTED:
            return False, f"bot_halted until={self._halted_until}"

        max_trades = int(self._config.get("MAX_CONCURRENT_TRADES", 1))
        if len(open_positions) >= max_trades:
            return False, f"max_concurrent_trades={max_trades}"

        self._prune_trade_open_timestamps()
        max_hour = int(self._config.get("MAX_TRADES_PER_HOUR", MAX_TRADES_PER_HOUR))
        max_day = int(self._config.get("MAX_TRADES_PER_DAY", MAX_TRADES_PER_DAY))
        now = datetime.now(timezone.utc)
        trades_hour = len([
            ts for ts in self._trade_open_timestamps
            if now - ts <= timedelta(hours=1)
        ])
        trades_day = len([
            ts for ts in self._trade_open_timestamps
            if now - ts <= timedelta(days=1)
        ])
        if trades_hour >= max_hour:
            return False, f"max_trades_per_hour={max_hour}"
        if trades_day >= max_day:
            return False, f"max_trades_per_day={max_day}"

        heat = self.compute_portfolio_heat(open_positions, capital)
        if heat >= PORTFOLIO_HEAT_MAX:
            return False, f"portfolio_heat={heat:.2%}"

        return True, ""

    def is_symbol_allowed(
        self, symbol: str, now: datetime | None = None
    ) -> tuple[bool, str]:
        now = now or datetime.now(timezone.utc)
        until = self._symbol_cooldowns.get(symbol)
        if until and now < until:
            return False, f"symbol_cooldown until={until.isoformat()}"
        if until and now >= until:
            self._symbol_cooldowns.pop(symbol, None)
            self._symbol_loss_streaks[symbol] = 0
        return True, ""

    def record_position_opened(self, opened_at: datetime | None = None) -> None:
        self._trade_open_timestamps.append(opened_at or datetime.now(timezone.utc))
        self._prune_trade_open_timestamps()

    # ─── Circuit breakers ─────────────────────────────────────────────────────

    def check_circuit_breakers(
        self, current_capital: float
    ) -> Optional[BotState]:
        # Black swan checked first — permanent halt, highest priority
        if self._check_black_swan(current_capital):
            result = self._trigger_permanent_halt()
            self._capital_last_tick = current_capital
            return result

        self._capital_last_tick = current_capital
        self._maybe_reset_cooldown()

        if self._check_hourly(current_capital):
            return self._trigger_halt(hours=COOLDOWN_HOURS)
        if self._check_daily(current_capital):
            return self._trigger_halt_until_midnight()
        if self._check_weekly(current_capital):
            return self._trigger_halt_until_monday()
        return None

    def resume_if_halt_expired(
        self,
        current_capital: float | None = None,
        now: datetime | None = None,
    ) -> bool:
        if self._state != BotState.HALTED or self._halted_until is None:
            return False
        if self.is_permanent_halt:
            return False
        now = now or datetime.now(timezone.utc)
        if now < self._halted_until:
            return False

        self._state = BotState.RUNNING
        self._halted_until = None
        if current_capital and current_capital > 0:
            self._reset_circuit_baselines(current_capital)
        log_event(_log, logging.INFO, "HALT_EXPIRED_RESUMED",
                  {"capital": current_capital})
        return True

    def update_capital_snapshots(self, capital: float) -> None:
        """Call at start of each hour/day/week from TradingBot."""
        now = datetime.now(timezone.utc)
        if self._capital_at_start_of_hour == 0.0:
            self._capital_at_start_of_hour = capital
        elif now.minute == 0 and now.second < 20:
            self._capital_at_start_of_hour = capital

        if self._capital_at_start_of_day == 0.0:
            self._capital_at_start_of_day = capital
        elif now.hour == 0 and now.minute < 5:
            self._capital_at_start_of_day = capital

        if self._capital_at_start_of_week == 0.0:
            self._capital_at_start_of_week = capital
        elif now.weekday() == 0 and now.hour == 0 and now.minute < 5:
            self._capital_at_start_of_week = capital

    # ─── Stop management ──────────────────────────────────────────────────────

    def update_stops(
        self, position: Position, current_mark_price: float, atr: float
    ) -> Position:
        _update_max_favorable(position, current_mark_price)
        profit = _position_profit(position, current_mark_price)

        if not position.breakeven_set and profit >= BREAKEVEN_ATR_TRIGGER * atr:
            position = _set_breakeven(position)

        if profit >= TRAIL_ATR_TRIGGER * atr:
            position = _update_trailing(position, atr)

        return position

    def should_exit(
        self,
        position: Position,
        current_mark_price: float,
        atr: float,
        funding_rate: float,
        elapsed_hours: float,
    ) -> Optional[ExitReason]:
        if _sl_hit(position, current_mark_price):
            return ExitReason.STOP_LOSS
        if _tp_hit(position, current_mark_price):
            return ExitReason.TAKE_PROFIT
        if elapsed_hours >= MAX_HOLD_HOURS:
            return ExitReason.TIME_EXIT
        if _funding_adverse(position.side, funding_rate):
            return ExitReason.FUNDING_EXIT
        if _no_avg_down_triggered(position, current_mark_price, atr):
            return ExitReason.STOP_LOSS
        return None

    # ─── Trade result processing ──────────────────────────────────────────────

    def record_trade_result(self, result: TradeResult) -> None:
        if result.pnl_net < 0:
            self._consecutive_losses += 1
            self._record_symbol_loss(result.symbol)
            if self._consecutive_losses >= CONSECUTIVE_LOSS_MAX:
                self._activate_cooldown()
        else:
            self._consecutive_losses = 0
            self._symbol_loss_streaks[result.symbol] = 0
            self._maybe_reset_cooldown()

    # ─── Private helpers ──────────────────────────────────────────────────────

    def _check_black_swan(self, capital: float) -> bool:
        threshold = float(self._config.get("BLACK_SWAN_DROP_PCT", BLACK_SWAN_DROP_PCT))
        tick_ref = self._capital_last_tick
        if tick_ref > 0 and (tick_ref - capital) / tick_ref >= threshold:
            return True
        daily_ref = self._capital_at_start_of_day
        if daily_ref > 0 and (daily_ref - capital) / daily_ref >= threshold:
            return True
        return False

    def _trigger_permanent_halt(self) -> BotState:
        self._state = BotState.HALTED
        # No automatic recovery — operator must restart the process manually
        self._halted_until = datetime(9999, 12, 31, tzinfo=timezone.utc)
        log_event(_log, logging.CRITICAL, "BLACK_SWAN_HALT",
                  {"state": "PERMANENT_HALT", "reason": "capital_drop_exceeds_black_swan_threshold"})
        return BotState.HALTED

    def _check_hourly(self, capital: float) -> bool:
        ref = self._capital_at_start_of_hour
        if ref <= 0:
            return False
        threshold = float(self._config.get("MAX_DRAWDOWN_PCT_HOUR", 5)) / 100.0
        return (ref - capital) / ref >= threshold

    def _check_daily(self, capital: float) -> bool:
        ref = self._capital_at_start_of_day
        if ref <= 0:
            return False
        abs_limit = float(self._config.get("MAX_DAILY_LOSS_USDT", 0) or 0)
        if abs_limit > 0 and ref - capital >= abs_limit:
            return True
        threshold = float(self._config.get("MAX_DRAWDOWN_PCT_DAY", 10)) / 100.0
        return (ref - capital) / ref >= threshold

    def _check_weekly(self, capital: float) -> bool:
        ref = self._capital_at_start_of_week
        if ref <= 0:
            return False
        abs_limit = float(self._config.get("MAX_WEEKLY_LOSS_USDT", 0) or 0)
        if abs_limit > 0 and ref - capital >= abs_limit:
            return True
        threshold = float(self._config.get("MAX_DRAWDOWN_PCT_WEEK", 20)) / 100.0
        return (ref - capital) / ref >= threshold

    def _trigger_halt(self, hours: int) -> BotState:
        self._state = BotState.HALTED
        self._halted_until = datetime.now(timezone.utc) + timedelta(hours=hours)
        log_event(_log, logging.CRITICAL, "CIRCUIT_BREAKER_TRIGGERED",
                  {"state": "HALTED", "halted_until": str(self._halted_until)})
        return BotState.HALTED

    def _trigger_halt_until_midnight(self) -> BotState:
        now = datetime.now(timezone.utc)
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        self._state = BotState.HALTED
        self._halted_until = midnight
        log_event(_log, logging.CRITICAL, "DAILY_STOP_TRIGGERED",
                  {"halted_until": str(midnight)})
        return BotState.HALTED

    def _trigger_halt_until_monday(self) -> BotState:
        now = datetime.now(timezone.utc)
        days_until_monday = (7 - now.weekday()) % 7 or 7
        monday = (now + timedelta(days=days_until_monday)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        self._state = BotState.HALTED
        self._halted_until = monday
        log_event(_log, logging.CRITICAL, "WEEKLY_STOP_TRIGGERED",
                  {"halted_until": str(monday)})
        return BotState.HALTED

    def _activate_cooldown(self) -> None:
        self._kelly_multiplier = KELLY_COOLDOWN_FACTOR
        self._confluence_threshold = CONFLUENCE_COOLDOWN
        self._cooldown_until = datetime.now(timezone.utc) + timedelta(hours=COOLDOWN_HOURS)
        log_event(_log, logging.WARNING, "COOLDOWN_ACTIVATED",
                  {"consecutive_losses": self._consecutive_losses})

    def _record_symbol_loss(self, symbol: str) -> None:
        streak = self._symbol_loss_streaks.get(symbol, 0) + 1
        self._symbol_loss_streaks[symbol] = streak
        max_losses = int(self._config.get("SYMBOL_COOLDOWN_LOSSES", 2))
        if streak >= max_losses:
            hours = float(self._config.get("SYMBOL_COOLDOWN_HOURS", 6))
            until = datetime.now(timezone.utc) + timedelta(hours=hours)
            self._symbol_cooldowns[symbol] = until
            log_event(_log, logging.WARNING, "SYMBOL_COOLDOWN_ACTIVATED",
                      {"symbol": symbol, "loss_streak": streak, "until": until.isoformat()})

    def _maybe_reset_cooldown(self) -> None:
        if (self._cooldown_until
                and datetime.now(timezone.utc) >= self._cooldown_until):
            self._kelly_multiplier = 1.0
            self._confluence_threshold = CONFLUENCE_THRESHOLD
            self._cooldown_until = None

    def _prune_trade_open_timestamps(self) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        self._trade_open_timestamps = [
            ts for ts in self._trade_open_timestamps
            if ts >= cutoff
        ]

    def _reset_circuit_baselines(self, capital: float) -> None:
        self._capital_at_start_of_hour = capital
        self._capital_at_start_of_day = capital
        self._capital_at_start_of_week = capital
        self._capital_last_tick = capital


# ─── Pure helpers (module-level for clarity) ──────────────────────────────────

def _compute_sl(side: Side, entry: float, atr: float) -> float:
    return entry - SL_ATR_MULT * atr if side == Side.LONG else entry + SL_ATR_MULT * atr


def _compute_tp(side: Side, entry: float, atr: float) -> float:
    return entry + TP_ATR_MULT * atr if side == Side.LONG else entry - TP_ATR_MULT * atr


def _estimate_fees(
    position_size: float, entry: float, tp: float, leverage: int = 1
) -> float:
    notional_entry = position_size * leverage
    fee_entry = notional_entry * FEE_TAKER
    quantity = notional_entry / entry
    fee_exit = quantity * tp * FEE_TAKER   # exit market = TAKER, pas MAKER
    return fee_entry + fee_exit


def _position_profit(position: Position, mark: float) -> float:
    if position.side == Side.LONG:
        return mark - position.entry_price
    return position.entry_price - mark


def _update_max_favorable(position: Position, mark: float) -> None:
    if position.side == Side.LONG:
        if mark > position.max_favorable_price:
            position.max_favorable_price = mark
    else:
        if position.max_favorable_price == 0.0 or mark < position.max_favorable_price:
            position.max_favorable_price = mark


def _set_breakeven(position: Position) -> Position:
    fee_offset = position.entry_price * (FEE_TAKER + FEE_MAKER)
    if position.side == Side.LONG:
        be_sl = position.entry_price + fee_offset
        if be_sl > position.sl_price:
            position.sl_price = be_sl
    else:
        be_sl = position.entry_price - fee_offset
        if be_sl < position.sl_price:
            position.sl_price = be_sl
    position.breakeven_set = True
    return position


def _update_trailing(position: Position, atr: float) -> Position:
    best = position.max_favorable_price
    if position.side == Side.LONG:
        trail = best - TRAIL_ATR_DISTANCE * atr
        if trail > position.sl_price:
            position.sl_price = trail
            position.trailing_stop_price = trail
    else:
        trail = best + TRAIL_ATR_DISTANCE * atr
        if position.trailing_stop_price is None or trail < position.sl_price:
            position.sl_price = trail
            position.trailing_stop_price = trail
    return position


def _sl_hit(position: Position, mark: float) -> bool:
    if position.side == Side.LONG:
        return mark <= position.sl_price
    return mark >= position.sl_price


def _tp_hit(position: Position, mark: float) -> bool:
    if position.side == Side.LONG:
        return mark >= position.tp_price
    return mark <= position.tp_price


def _funding_adverse(side: Side, rate: float) -> bool:
    if side == Side.LONG and rate > FUNDING_LONG_EXIT:
        return True
    if side == Side.SHORT and rate < FUNDING_SHORT_EXIT:
        return True
    return False


def _no_avg_down_triggered(
    position: Position, mark: float, atr: float
) -> bool:
    loss = _position_profit(position, mark)
    return loss <= -NO_AVERAGE_DOWN_ATR_MULT * atr
