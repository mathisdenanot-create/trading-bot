"""Phase 3 — RiskManager unit tests. Written before implementation (TDD)."""
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from core.types import (
    BotState, ExitReason, Position, PositionStatus, Side, TradeResult
)
from core.risk_manager import RiskManager
from core.constants import CONFLUENCE_THRESHOLD, KELLY_COOLDOWN_FACTOR


# ─── Fixtures ─────────────────────────────────────────────────────────────────

BASE_CONFIG = {
    "TRADING_MODE": "paper",
    "LEVERAGE": 5,
    "MAX_CONCURRENT_TRADES": 3,
    "MAX_DRAWDOWN_PCT_HOUR": 5.0,
    "MAX_DRAWDOWN_PCT_DAY": 10.0,
    "MAX_DRAWDOWN_PCT_WEEK": 20.0,
    "KELLY_CAP": 0.25,
    "MARGIN_UTIL_CAP": 0.80,
}


def make_rm(overrides: dict | None = None) -> RiskManager:
    cfg = {**BASE_CONFIG, **(overrides or {})}
    return RiskManager(cfg)


def make_trade(pnl: float, avg_win: float | None = None, avg_loss: float | None = None) -> TradeResult:
    return TradeResult(
        position_id="test",
        symbol="BTCUSDT",
        side=Side.LONG,
        pnl_net=pnl,
        pnl_gross=pnl,
        fees=0.0,
        funding=0.0,
        slippage_entry=0.0,
        slippage_exit=0.0,
        hold_time_hours=1.0,
        mae=0.0,
        mfe=abs(pnl),
        exit_reason=ExitReason.TAKE_PROFIT if pnl > 0 else ExitReason.STOP_LOSS,
    )


def make_position(
    side: Side = Side.LONG,
    entry: float = 100.0,
    sl: float = 98.0,
    tp: float = 103.0,
    atr: float = 2.0,
    quantity: float = 1.0,
) -> Position:
    pos = Position(
        symbol="BTCUSDT",
        side=side,
        status=PositionStatus.OPEN,
        entry_price=entry,
        mark_price=entry,
        quantity=quantity,
        sl_price=sl,
        tp_price=tp,
        atr_at_entry=atr,
        max_favorable_price=entry,
    )
    return pos


def make_history(win_pnl: float, loss_pnl: float, n_wins: int, n_losses: int) -> list[TradeResult]:
    trades = [make_trade(win_pnl) for _ in range(n_wins)]
    trades += [make_trade(-loss_pnl) for _ in range(n_losses)]
    return trades


# ─── Kelly Criterion ──────────────────────────────────────────────────────────

def test_kelly_positive_edge_capped():
    # win_rate=0.6, avg_win=100, avg_loss=50
    # kelly = (0.6*100 - 0.4*50)/100 = 0.4 → capped at 0.25
    rm = make_rm()
    history = make_history(100, 50, 6, 4)
    k = rm.compute_kelly_fraction(history)
    assert k == pytest.approx(0.25)


def test_kelly_negative_edge_returns_zero():
    # win_rate=0.3, avg_win=50, avg_loss=100 → kelly < 0 → 0.0
    rm = make_rm()
    history = make_history(50, 100, 3, 7)
    k = rm.compute_kelly_fraction(history)
    assert k == pytest.approx(0.0)


def test_kelly_no_history_uses_initial_fraction():
    rm = make_rm()
    k = rm.compute_kelly_fraction([])
    assert k == pytest.approx(0.02)


def test_kelly_cap_enforced():
    # kelly_cap = 0.15 (override)
    rm = make_rm({"KELLY_CAP": 0.15})
    history = make_history(200, 10, 9, 1)  # very high kelly naturally
    k = rm.compute_kelly_fraction(history)
    assert k <= 0.15 + 1e-9


def test_kelly_very_high_edge_capped_at_kelly_cap():
    # 9 wins of 200, 1 loss of 1 → kelly ≈ (0.9*200 - 0.1*1)/200 ≈ 0.8995 → cap 0.25
    rm = make_rm()
    history = make_history(200, 1, 9, 1)
    k = rm.compute_kelly_fraction(history)
    assert k == pytest.approx(0.25)


# ─── Circuit Breakers ─────────────────────────────────────────────────────────

def test_black_swan_triggers_halt():
    rm = make_rm({"MAX_DRAWDOWN_PCT_HOUR": 5.0})
    rm._capital_at_start_of_hour = 10_000.0
    new_state = rm.check_circuit_breakers(current_capital=9_400.0)  # -6% > -5%
    assert new_state == BotState.HALTED
    assert rm.state == BotState.HALTED


def test_black_swan_not_triggered_within_limit():
    rm = make_rm({"MAX_DRAWDOWN_PCT_HOUR": 5.0})
    rm._capital_at_start_of_hour = 10_000.0
    new_state = rm.check_circuit_breakers(current_capital=9_600.0)  # -4% < -5%
    assert new_state is None
    assert rm.state == BotState.RUNNING


def test_daily_stop_triggers_halt():
    rm = make_rm({"MAX_DRAWDOWN_PCT_DAY": 10.0})
    rm._capital_at_start_of_day = 10_000.0
    rm._capital_at_start_of_hour = 10_000.0  # no hourly trigger
    new_state = rm.check_circuit_breakers(current_capital=8_900.0)  # -11%
    assert new_state == BotState.HALTED


def test_daily_absolute_usdt_loss_triggers_halt():
    rm = make_rm({"MAX_DAILY_LOSS_USDT": 150.0, "MAX_DRAWDOWN_PCT_DAY": 50.0})
    rm._capital_at_start_of_day = 10_000.0
    rm._capital_at_start_of_hour = 10_000.0

    result = rm.check_circuit_breakers(current_capital=9_800.0)

    assert result == BotState.HALTED


def test_weekly_stop_triggers_halt():
    rm = make_rm({"MAX_DRAWDOWN_PCT_WEEK": 20.0})
    rm._capital_at_start_of_week = 10_000.0
    rm._capital_at_start_of_day = 10_000.0
    rm._capital_at_start_of_hour = 10_000.0
    new_state = rm.check_circuit_breakers(current_capital=7_900.0)  # -21%
    assert new_state == BotState.HALTED


def test_no_circuit_breaker_with_zero_baselines():
    rm = make_rm()
    # All baselines at 0 → no reference → should not trigger
    result = rm.check_circuit_breakers(current_capital=100.0)
    assert result is None


def test_update_capital_snapshots_initializes_hour_reference():
    rm = make_rm()

    rm.update_capital_snapshots(10_000.0)

    assert rm._capital_at_start_of_hour == pytest.approx(10_000.0)


def test_temporary_halt_resumes_after_halted_until():
    rm = make_rm()
    now = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    rm._state = BotState.HALTED
    rm._halted_until = now - timedelta(seconds=1)

    resumed = rm.resume_if_halt_expired(9_850.0, now=now)

    assert resumed is True
    assert rm.state == BotState.RUNNING
    assert rm.halted_until is None
    assert rm._capital_at_start_of_hour == pytest.approx(9_850.0)
    assert rm._capital_at_start_of_day == pytest.approx(9_850.0)
    assert rm._capital_at_start_of_week == pytest.approx(9_850.0)


def test_temporary_halt_does_not_resume_before_halted_until():
    rm = make_rm()
    now = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    rm._state = BotState.HALTED
    rm._halted_until = now + timedelta(hours=1)

    assert rm.resume_if_halt_expired(9_850.0, now=now) is False
    assert rm.state == BotState.HALTED


def test_permanent_halt_never_auto_resumes():
    rm = make_rm()
    now = datetime(2026, 5, 9, 10, 0, tzinfo=timezone.utc)
    rm._state = BotState.HALTED
    rm._halted_until = datetime(9999, 12, 31, tzinfo=timezone.utc)

    assert rm.resume_if_halt_expired(9_850.0, now=now) is False
    assert rm.state == BotState.HALTED
    assert rm.is_permanent_halt is True


# ─── Black Swan Circuit Breaker ───────────────────────────────────────────────

def test_black_swan_single_cycle_drop_triggers_permanent_halt():
    # -31% in one 15-second tick → black swan
    rm = make_rm()
    rm._capital_last_tick = 10_000.0
    result = rm.check_circuit_breakers(current_capital=6_900.0)
    assert result == BotState.HALTED
    assert rm.state == BotState.HALTED
    # Permanent halt: halted_until far in the future, not recoverable automatically
    from datetime import datetime, timezone
    assert rm._halted_until is not None
    assert rm._halted_until.year == 9999


def test_black_swan_daily_drop_triggers_permanent_halt():
    # -35% vs start of day (no last-tick reference)
    rm = make_rm()
    rm._capital_at_start_of_day = 10_000.0
    result = rm.check_circuit_breakers(current_capital=6_500.0)
    assert result == BotState.HALTED
    assert rm._halted_until is not None
    assert rm._halted_until.year == 9999


def test_black_swan_below_threshold_no_permanent_halt():
    # -25% drop — severe but under the 30% black swan threshold
    rm = make_rm()
    rm._capital_last_tick = 10_000.0
    rm._capital_at_start_of_hour = 10_000.0  # ensure hourly CB also doesn't fire at -25%
    rm._capital_at_start_of_day = 10_000.0
    rm._capital_at_start_of_week = 10_000.0
    result = rm.check_circuit_breakers(current_capital=7_500.0)
    # Weekly CB fires at 20% → HALTED, but NOT the black swan (30%)
    assert result == BotState.HALTED
    assert rm._halted_until is not None
    assert rm._halted_until.year != 9999  # normal halt, not permanent


def test_black_swan_no_reference_no_halt():
    # All references at 0 → undefined baseline → no trigger
    rm = make_rm()
    result = rm.check_circuit_breakers(current_capital=100.0)
    assert result is None
    assert rm.state == BotState.RUNNING


def test_black_swan_updates_last_tick_on_normal_cycle():
    rm = make_rm()
    rm.check_circuit_breakers(current_capital=10_000.0)
    assert rm._capital_last_tick == 10_000.0
    rm.check_circuit_breakers(current_capital=9_800.0)
    assert rm._capital_last_tick == 9_800.0


def test_black_swan_custom_threshold_via_config():
    # Config sets threshold to 50% — a 40% drop should NOT trigger black swan
    rm = make_rm({"BLACK_SWAN_DROP_PCT": 0.50})
    rm._capital_last_tick = 10_000.0
    rm._capital_at_start_of_hour = 10_000.0
    rm._capital_at_start_of_day = 10_000.0
    rm._capital_at_start_of_week = 10_000.0
    result = rm.check_circuit_breakers(current_capital=6_000.0)  # -40% < 50% threshold
    # Weekly CB (20%) fires instead
    assert result == BotState.HALTED
    assert rm._halted_until is not None
    assert rm._halted_until.year != 9999  # normal weekly halt, not permanent black swan


# ─── Consecutive Losses ────────────────────────────────────────────────────────

def test_consecutive_loss_rule_activates_after_3():
    rm = make_rm()
    for _ in range(3):
        rm.record_trade_result(make_trade(-50.0))
    assert rm.kelly_multiplier == pytest.approx(0.5)
    assert rm.confluence_threshold == 9


def test_symbol_cooldown_after_repeated_losses():
    rm = make_rm({"SYMBOL_COOLDOWN_LOSSES": 2, "SYMBOL_COOLDOWN_HOURS": 6})

    rm.record_trade_result(make_trade(-10.0))
    assert rm.is_symbol_allowed("BTCUSDT")[0] is True
    rm.record_trade_result(make_trade(-12.0))

    allowed, reason = rm.is_symbol_allowed("BTCUSDT")
    assert allowed is False
    assert "symbol_cooldown" in reason


def test_consecutive_loss_resets_on_win():
    rm = make_rm()
    for _ in range(2):
        rm.record_trade_result(make_trade(-50.0))
    rm.record_trade_result(make_trade(100.0))
    assert rm._consecutive_losses == 0


def test_consecutive_loss_cooldown_reduces_kelly():
    rm = make_rm()
    for _ in range(3):
        rm.record_trade_result(make_trade(-100.0))
    history = make_history(100, 50, 6, 4)  # natural kelly = 0.4 → cap 0.25
    k = rm.compute_kelly_fraction(history)
    # In cooldown: kelly_multiplier = 0.5, natural = 0.4 → 0.4*0.5=0.2 < cap
    assert k == pytest.approx(0.2)


# ─── Portfolio Heat ───────────────────────────────────────────────────────────

def test_portfolio_heat_zero_with_no_positions():
    rm = make_rm()
    heat = rm.compute_portfolio_heat([], capital=10_000.0)
    assert heat == pytest.approx(0.0)


def test_portfolio_heat_single_position():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, quantity=10.0)  # risk = 2*10 = 20
    heat = rm.compute_portfolio_heat([pos], capital=10_000.0)
    assert heat == pytest.approx(20.0 / 10_000.0)


def test_portfolio_heat_blocks_new_entry():
    rm = make_rm()
    # Create positions with total risk = 6% of capital
    pos = make_position(entry=100.0, sl=94.0, quantity=10.0)  # risk = 6*10=60
    allowed, reason = rm.is_entry_allowed(capital=1_000.0, open_positions=[pos])
    assert allowed is False
    assert "heat" in reason.lower()


def test_portfolio_heat_allows_entry_when_low():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=99.5, quantity=1.0)  # risk = 0.5
    allowed, _ = rm.is_entry_allowed(capital=10_000.0, open_positions=[pos])
    assert allowed is True


def test_max_concurrent_trades_blocks_new_entry():
    rm = make_rm({"MAX_CONCURRENT_TRADES": 2})
    positions = [
        make_position(entry=100.0, sl=99.5, quantity=1.0),
        make_position(entry=100.0, sl=99.5, quantity=1.0),
    ]
    allowed, reason = rm.is_entry_allowed(capital=10_000.0, open_positions=positions)
    assert allowed is False
    assert "max_concurrent_trades" in reason


def test_max_trades_per_hour_blocks_new_entry():
    rm = make_rm({"MAX_TRADES_PER_HOUR": 2})
    now = datetime.now(timezone.utc)
    rm.record_position_opened(now - timedelta(minutes=20))
    rm.record_position_opened(now - timedelta(minutes=10))

    allowed, reason = rm.is_entry_allowed(capital=10_000.0, open_positions=[])

    assert allowed is False
    assert "max_trades_per_hour" in reason


def test_max_trades_per_day_blocks_new_entry():
    rm = make_rm({"MAX_TRADES_PER_HOUR": 10, "MAX_TRADES_PER_DAY": 2})
    now = datetime.now(timezone.utc)
    rm.record_position_opened(now - timedelta(hours=5))
    rm.record_position_opened(now - timedelta(hours=6))

    allowed, reason = rm.is_entry_allowed(capital=10_000.0, open_positions=[])

    assert allowed is False
    assert "max_trades_per_day" in reason


def test_old_trade_open_timestamps_are_pruned():
    rm = make_rm({"MAX_TRADES_PER_DAY": 1})
    rm.record_position_opened(datetime.now(timezone.utc) - timedelta(days=2))

    allowed, _ = rm.is_entry_allowed(capital=10_000.0, open_positions=[])

    assert allowed is True


# ─── Break-even Stop ──────────────────────────────────────────────────────────

def test_break_even_set_when_profit_reaches_half_atr():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, atr=2.0)
    pos.max_favorable_price = 101.1  # profit = 1.1 >= 0.5*2 = 1.0
    updated = rm.update_stops(pos, current_mark_price=101.1, atr=2.0)
    # SL should be at entry + fees (break-even), above original SL
    assert updated.breakeven_set is True
    assert updated.sl_price > 100.0  # moved up


def test_break_even_not_set_prematurely():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, atr=2.0)
    pos.max_favorable_price = 100.8  # profit = 0.8 < 0.5*2 = 1.0
    updated = rm.update_stops(pos, current_mark_price=100.8, atr=2.0)
    assert updated.breakeven_set is False
    assert updated.sl_price == pytest.approx(98.0)  # unchanged


def test_break_even_not_set_twice():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, atr=2.0)
    pos.max_favorable_price = 101.5
    pos = rm.update_stops(pos, current_mark_price=101.5, atr=2.0)
    sl_after_first = pos.sl_price
    # Call again — SL should not regress
    pos = rm.update_stops(pos, current_mark_price=101.5, atr=2.0)
    assert pos.sl_price >= sl_after_first


# ─── Trailing Stop ────────────────────────────────────────────────────────────

def test_trailing_stop_activates_after_one_atr():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, atr=2.0)
    pos.max_favorable_price = 102.5  # profit = 2.5 > 1.0*2.0
    updated = rm.update_stops(pos, current_mark_price=102.5, atr=2.0)
    # trail = 102.5 - 0.5*2 = 101.5 > original SL 98
    assert updated.trailing_stop_price is not None
    assert updated.sl_price == pytest.approx(101.5)


def test_trailing_stop_not_active_below_trigger():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, atr=2.0)
    pos.max_favorable_price = 101.5  # profit = 1.5 < 1.0*2.0 = 2.0
    updated = rm.update_stops(pos, current_mark_price=101.5, atr=2.0)
    assert updated.trailing_stop_price is None


def test_trailing_stop_only_moves_up_for_long():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, atr=2.0)
    pos.max_favorable_price = 105.0  # already high
    pos = rm.update_stops(pos, current_mark_price=105.0, atr=2.0)
    sl_high = pos.sl_price
    # Price retreats but SL should not go down
    pos = rm.update_stops(pos, current_mark_price=103.0, atr=2.0)
    assert pos.sl_price >= sl_high


def test_trailing_stop_short_moves_down():
    rm = make_rm()
    pos = make_position(side=Side.SHORT, entry=100.0, sl=102.0, tp=97.0, atr=2.0)
    pos.max_favorable_price = 97.0  # price fell 3 > 1*ATR
    updated = rm.update_stops(pos, current_mark_price=97.0, atr=2.0)
    # trail = 97.0 + 0.5*2.0 = 98.0 < original SL 102
    assert updated.trailing_stop_price is not None
    assert updated.sl_price == pytest.approx(98.0)


# ─── Exit Conditions ──────────────────────────────────────────────────────────

def test_time_based_exit_after_8_hours():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, tp=103.0)
    result = rm.should_exit(pos, current_mark_price=100.5, atr=2.0,
                            funding_rate=0.0, elapsed_hours=9.0)
    assert result == ExitReason.TIME_EXIT


def test_no_time_exit_within_limit():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, tp=103.0)
    result = rm.should_exit(pos, current_mark_price=100.5, atr=2.0,
                            funding_rate=0.0, elapsed_hours=7.0)
    assert result is None


def test_funding_exit_long_when_excessive():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, tp=103.0)
    result = rm.should_exit(pos, current_mark_price=100.5, atr=2.0,
                            funding_rate=0.0008, elapsed_hours=1.0)
    assert result == ExitReason.FUNDING_EXIT


def test_funding_exit_short_when_negative():
    rm = make_rm()
    pos = make_position(side=Side.SHORT, entry=100.0, sl=102.0, tp=97.0)
    result = rm.should_exit(pos, current_mark_price=99.5, atr=2.0,
                            funding_rate=-0.0008, elapsed_hours=1.0)
    assert result == ExitReason.FUNDING_EXIT


def test_no_averaging_down_exit_long():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, atr=2.0)
    # price fell 2*ATR=4.0 below entry → 96.0
    result = rm.should_exit(pos, current_mark_price=95.5, atr=2.0,
                            funding_rate=0.0, elapsed_hours=1.0)
    assert result == ExitReason.STOP_LOSS


def test_stop_loss_triggered():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, tp=103.0)
    result = rm.should_exit(pos, current_mark_price=97.9, atr=2.0,
                            funding_rate=0.0, elapsed_hours=1.0)
    assert result == ExitReason.STOP_LOSS


def test_take_profit_triggered():
    rm = make_rm()
    pos = make_position(entry=100.0, sl=98.0, tp=103.0)
    result = rm.should_exit(pos, current_mark_price=103.1, atr=2.0,
                            funding_rate=0.0, elapsed_hours=1.0)
    assert result == ExitReason.TAKE_PROFIT


# ─── Liquidation Price ────────────────────────────────────────────────────────

def test_liquidation_price_long_below_entry():
    rm = make_rm()
    liq = rm.compute_liquidation_price(Side.LONG, entry_price=100.0, leverage=5, quantity=1.0)
    assert liq < 100.0
    assert liq > 70.0  # sanity: not too low for 5x leverage


def test_liquidation_price_short_above_entry():
    rm = make_rm()
    liq = rm.compute_liquidation_price(Side.SHORT, entry_price=100.0, leverage=5, quantity=1.0)
    assert liq > 100.0
    assert liq < 130.0


def test_liquidation_price_higher_leverage_closer():
    rm = make_rm()
    liq_5x = rm.compute_liquidation_price(Side.LONG, 100.0, leverage=5, quantity=1.0)
    liq_10x = rm.compute_liquidation_price(Side.LONG, 100.0, leverage=10, quantity=1.0)
    assert liq_10x > liq_5x  # higher leverage → liq closer to entry


# ─── Fee-included TP ──────────────────────────────────────────────────────────

def test_fee_included_tp_positive():
    rm = make_rm()
    history = make_history(100, 50, 6, 4)
    params = rm.compute_risk_parameters(
        symbol="BTCUSDT", side=Side.LONG,
        entry_price=100.0, atr=2.0,
        capital=10_000.0, trade_history=history,
    )
    assert params is not None
    assert params.tp_net > 0


def test_fee_included_tp_rejects_when_negative():
    rm = make_rm()
    # ATR so tiny that fees eat all profit
    history = make_history(100, 50, 6, 4)
    params = rm.compute_risk_parameters(
        symbol="BTCUSDT", side=Side.LONG,
        entry_price=100_000.0, atr=0.001,  # 1.5*ATR = 0.0015, dwarfed by fees
        capital=10_000.0, trade_history=history,
    )
    assert params is None


# ─── Minimum Position Size ────────────────────────────────────────────────────

def test_minimum_position_size_blocks():
    rm = make_rm()
    history = make_history(10, 9, 5, 5)  # very low kelly
    params = rm.compute_risk_parameters(
        symbol="BTCUSDT", side=Side.LONG,
        entry_price=100.0, atr=2.0,
        capital=50.0,  # tiny capital → position < 10 USDT
        trade_history=[],
    )
    # capital=50, kelly=0.01 → size=0.5 USDT < 10 → None
    assert params is None


# ─── State guards ─────────────────────────────────────────────────────────────

def test_halted_state_blocks_entry():
    rm = make_rm()
    rm._state = BotState.HALTED
    allowed, reason = rm.is_entry_allowed(capital=10_000.0, open_positions=[])
    assert allowed is False
    assert "halted" in reason.lower()


# ─── BUG 7 — SL trop proche du prix de liquidation ──────────────────────────

def test_sl_below_liq_long_returns_none():
    """LONG : sl_price <= liq_price * 1.01 → None."""
    rm = make_rm({"LEVERAGE": 100})   # levier extrême → liq proche de entry
    history = make_history(100.0, 50.0, 6, 4)
    # ATR très petit → SL quasi collé au liq price
    params = rm.compute_risk_parameters(
        "BTCUSDT", Side.LONG, 30_000.0, atr=1.0, capital=10_000.0,
        trade_history=history,
    )
    assert params is None


def test_sl_above_liq_short_returns_none():
    """SHORT : sl_price >= liq_price * 0.99 → None."""
    rm = make_rm({"LEVERAGE": 100})
    history = make_history(100.0, 50.0, 6, 4)
    params = rm.compute_risk_parameters(
        "BTCUSDT", Side.SHORT, 30_000.0, atr=1.0, capital=10_000.0,
        trade_history=history,
    )
    assert params is None


def test_sl_safely_above_liq_long_accepted():
    """LONG avec levier raisonnable : SL suffisamment au-dessus du liq → accepté."""
    rm = make_rm({"LEVERAGE": 5})
    history = make_history(100.0, 50.0, 6, 4)
    params = rm.compute_risk_parameters(
        "BTCUSDT", Side.LONG, 30_000.0, atr=500.0, capital=10_000.0,
        trade_history=history,
    )
    assert params is not None
    assert params.sl_price > params.liq_price * 1.01


def test_sl_safely_below_liq_short_accepted():
    """SHORT avec levier raisonnable : SL suffisamment en dessous du liq → accepté."""
    rm = make_rm({"LEVERAGE": 5})
    history = make_history(100.0, 50.0, 6, 4)
    params = rm.compute_risk_parameters(
        "BTCUSDT", Side.SHORT, 30_000.0, atr=500.0, capital=10_000.0,
        trade_history=history,
    )
    assert params is not None
    assert params.sl_price < params.liq_price * 0.99


# ─── BUG 6 — INITIAL_KELLY_FRACTION = 0.02 ───────────────────────────────────

def test_initial_kelly_fraction_is_002():
    """Sans historique, compute_kelly_fraction doit retourner 0.02."""
    from core.constants import INITIAL_KELLY_FRACTION
    assert INITIAL_KELLY_FRACTION == 0.02
    rm = make_rm()
    assert rm.compute_kelly_fraction([]) == 0.02


def test_initial_position_fraction_can_be_configured_for_small_accounts():
    rm = make_rm({"INITIAL_POSITION_FRACTION": 0.10, "KELLY_CAP": 0.25})
    assert rm.compute_kelly_fraction([]) == pytest.approx(0.10)


def test_initial_position_fraction_is_capped_by_kelly_cap():
    rm = make_rm({"INITIAL_POSITION_FRACTION": 0.40, "KELLY_CAP": 0.25})
    assert rm.compute_kelly_fraction([]) == pytest.approx(0.25)


def test_initial_kelly_allows_first_trade_above_min_position():
    """Avec capital 10 000 et levier 5, la taille initiale dépasse MIN_POSITION_USDT."""
    from core.constants import MIN_POSITION_USDT
    rm = make_rm({"LEVERAGE": 5})
    # position_size = capital * kelly = 10_000 * 0.02 = 200 USDT
    # notional = 200 * 5 = 1000 USDT > MIN_POSITION_USDT = 10 USDT
    params = rm.compute_risk_parameters("BTCUSDT", Side.LONG, 30_000.0, 500.0, 10_000.0, [])
    assert params is not None
    assert params.position_size_usdt >= MIN_POSITION_USDT


# ─── BUG 5 — Cooldown reset par le temps sans trade ─────────────────────────

def test_cooldown_resets_via_check_circuit_breakers_without_trade():
    """kelly_multiplier doit revenir à 1.0 après cooldown_until, sans aucun trade."""
    rm = make_rm()
    # Activer le cooldown manuellement
    rm._activate_cooldown()
    assert rm._kelly_multiplier < 1.0
    assert rm._cooldown_until is not None

    # Simuler que le délai est dépassé
    rm._cooldown_until = datetime.now(timezone.utc) - timedelta(seconds=1)

    # check_circuit_breakers doit appeler _maybe_reset_cooldown
    rm._capital_at_start_of_day = 10_000.0   # éviter black swan
    rm._capital_last_tick       = 10_000.0
    rm.check_circuit_breakers(10_000.0)

    assert rm._kelly_multiplier == 1.0
    assert rm._cooldown_until is None
    assert rm._confluence_threshold == CONFLUENCE_THRESHOLD


def test_cooldown_not_reset_if_timer_not_expired():
    """Cooldown non expiré : kelly_multiplier doit rester réduit."""
    rm = make_rm()
    rm._activate_cooldown()
    rm._cooldown_until = datetime.now(timezone.utc) + timedelta(hours=10)

    rm._capital_at_start_of_day = 10_000.0
    rm._capital_last_tick       = 10_000.0
    rm.check_circuit_breakers(10_000.0)

    assert rm._kelly_multiplier == KELLY_COOLDOWN_FACTOR
    assert rm._cooldown_until is not None


# ─── BUG 4 — Snapshots journalier/hebdo initialisés au premier appel ─────────

def test_day_snapshot_initialized_on_first_call_outside_midnight():
    """Premier appel hors minuit doit quand même initialiser le snapshot journalier."""
    rm = make_rm()
    assert rm._capital_at_start_of_day == 0.0

    with patch("core.risk_manager.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 5, 8, 14, 35, 0, tzinfo=timezone.utc)
        rm.update_capital_snapshots(10_000.0)

    assert rm._capital_at_start_of_day == 10_000.0


def test_week_snapshot_initialized_on_first_call_outside_monday_midnight():
    """Premier appel hors lundi minuit doit initialiser le snapshot hebdomadaire."""
    rm = make_rm()
    assert rm._capital_at_start_of_week == 0.0

    with patch("core.risk_manager.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 5, 8, 14, 35, 0, tzinfo=timezone.utc)
        rm.update_capital_snapshots(10_000.0)

    assert rm._capital_at_start_of_week == 10_000.0


def test_day_snapshot_not_overwritten_after_initialization():
    """Une fois initialisé, le snapshot journalier ne doit pas changer hors fenêtre 00h."""
    rm = make_rm()
    rm._capital_at_start_of_day = 10_000.0

    with patch("core.risk_manager.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 5, 8, 14, 35, 0, tzinfo=timezone.utc)
        rm.update_capital_snapshots(9_000.0)

    assert rm._capital_at_start_of_day == 10_000.0


def test_snapshots_initialized_false_before_first_call():
    rm = make_rm()
    assert rm.snapshots_initialized is False


def test_snapshots_initialized_true_after_first_call():
    rm = make_rm()
    with patch("core.risk_manager.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 5, 8, 14, 35, 0, tzinfo=timezone.utc)
        rm.update_capital_snapshots(10_000.0)
    assert rm.snapshots_initialized is True


# ─── BUG 3 — Snapshot horaire ne se réinitialise qu'en début d'heure ─────────

def test_hourly_snapshot_unchanged_outside_minute_zero():
    """Hors minute 0, le snapshot horaire ne doit pas changer."""
    rm = make_rm()
    rm._capital_at_start_of_hour = 10_000.0

    with patch("core.risk_manager.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 5, 8, 14, 27, 45, tzinfo=timezone.utc)
        rm.update_capital_snapshots(9_500.0)

    assert rm._capital_at_start_of_hour == 10_000.0  # inchangé


def test_hourly_snapshot_updated_at_minute_zero():
    """À minute == 0 et second < 20, le snapshot horaire doit être mis à jour."""
    rm = make_rm()
    rm._capital_at_start_of_hour = 10_000.0

    with patch("core.risk_manager.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 5, 8, 15, 0, 5, tzinfo=timezone.utc)
        rm.update_capital_snapshots(9_500.0)

    assert rm._capital_at_start_of_hour == 9_500.0


def test_hourly_snapshot_not_updated_at_minute_zero_late_second():
    """À minute == 0 mais second >= 20, le snapshot ne doit pas changer."""
    rm = make_rm()
    rm._capital_at_start_of_hour = 10_000.0

    with patch("core.risk_manager.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 5, 8, 15, 0, 30, tzinfo=timezone.utc)
        rm.update_capital_snapshots(9_500.0)

    assert rm._capital_at_start_of_hour == 10_000.0


def test_two_calls_same_minute_do_not_overwrite_hourly_snapshot():
    """Deux appels dans la même minute (hors h:00) n'écrasent pas le snapshot."""
    rm = make_rm()
    rm._capital_at_start_of_hour = 10_000.0

    with patch("core.risk_manager.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 5, 8, 14, 30, 0, tzinfo=timezone.utc)
        rm.update_capital_snapshots(9_800.0)
        rm.update_capital_snapshots(9_600.0)

    assert rm._capital_at_start_of_hour == 10_000.0


# ─── BUG 2 — _estimate_fees avec levier + FEE_TAKER des deux côtés ───────────

def test_fees_use_taker_rate_on_both_sides():
    """Les deux legs (entry et exit) doivent utiliser FEE_TAKER, pas FEE_MAKER."""
    from core.risk_manager import _estimate_fees
    from core.constants import FEE_TAKER, FEE_MAKER

    position_size = 1000.0
    entry = 30_000.0
    tp = 31_500.0
    leverage = 5

    fees = _estimate_fees(position_size, entry, tp, leverage)

    notional = position_size * leverage          # 5 000
    expected_entry = notional * FEE_TAKER        # 5 000 * 0.0005
    quantity = notional / entry
    expected_exit  = quantity * tp * FEE_TAKER   # taker, pas maker
    expected_total = expected_entry + expected_exit

    assert abs(fees - expected_total) < 1e-10
    # Vérifie que la valeur serait différente si on avait utilisé FEE_MAKER à l'exit
    wrong_exit = quantity * tp * FEE_MAKER
    assert abs(fees - (expected_entry + wrong_exit)) > 1e-10


def test_fees_include_leverage_multiplier():
    """Sans levier les fees doivent être 5× inférieures (levier 1 vs 5)."""
    from core.risk_manager import _estimate_fees

    fees_lev1 = _estimate_fees(1000.0, 30_000.0, 31_500.0, leverage=1)
    fees_lev5 = _estimate_fees(1000.0, 30_000.0, 31_500.0, leverage=5)
    assert abs(fees_lev5 / fees_lev1 - 5.0) < 1e-6


def test_compute_risk_parameters_passes_leverage_to_fees():
    """Le tp_net calculé doit refléter les fees avec levier."""
    rm = make_rm({"LEVERAGE": 5})
    history = make_history(100.0, 50.0, 6, 4)
    params = rm.compute_risk_parameters("BTCUSDT", Side.LONG, 30_000.0, 500.0, 10_000.0, history)
    assert params is not None
    from core.risk_manager import _estimate_fees
    expected_fees = _estimate_fees(
        params.position_size_usdt, params.entry_price, params.tp_price, leverage=5
    )
    assert abs(params.estimated_fees - expected_fees) < 1e-10


# ─── BUG 1 — Levier appliqué à la quantité ───────────────────────────────────

def test_quantity_uses_leverage():
    """quantity doit être (position_size * leverage) / entry_price."""
    rm = make_rm({"LEVERAGE": 5})
    history = make_history(100.0, 50.0, 6, 4)
    params = rm.compute_risk_parameters("BTCUSDT", Side.LONG, 30_000.0, 500.0, 10_000.0, history)
    assert params is not None
    expected_qty = (params.position_size_usdt * 5) / 30_000.0
    assert abs(params.tp_net - (abs(params.tp_price - params.entry_price) * expected_qty - params.estimated_fees)) < 1e-8


def test_quantity_without_leverage_is_one_fifth():
    """Avec levier 5, quantity doit être 5x celle sans levier."""
    rm_lev = make_rm({"LEVERAGE": 5})
    rm_no  = make_rm({"LEVERAGE": 1})
    history = make_history(100.0, 50.0, 6, 4)
    p_lev = rm_lev.compute_risk_parameters("BTCUSDT", Side.LONG, 30_000.0, 500.0, 10_000.0, history)
    p_no  = rm_no.compute_risk_parameters("BTCUSDT", Side.LONG, 30_000.0, 500.0, 10_000.0, history)
    assert p_lev is not None and p_no is not None
    lev_qty = (p_lev.position_size_usdt * 5) / 30_000.0
    no_qty  = (p_no.position_size_usdt * 1) / 30_000.0
    assert abs(lev_qty / no_qty - 5.0) < 1e-6


def test_risk_parameters_exposes_leverage():
    """RiskParameters.leverage doit refléter la config."""
    rm = make_rm({"LEVERAGE": 10})
    history = make_history(100.0, 50.0, 6, 4)
    params = rm.compute_risk_parameters("BTCUSDT", Side.LONG, 30_000.0, 500.0, 10_000.0, history)
    assert params is not None
    assert params.leverage == 10
