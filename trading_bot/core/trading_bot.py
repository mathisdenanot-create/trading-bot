from __future__ import annotations

import asyncio
import logging
import signal
from datetime import datetime, timedelta, timezone
from typing import Optional

from core.constants import (
    DATA_STALENESS_MAX_SECS,
    FEE_TAKER,
    HEALTH_CHECK_INTERVAL_SECS,
    PAPER_SLIPPAGE_BPS,
    PARTIAL_EXIT_ATR_TRIGGER,
    PARTIAL_EXIT_RATIO,
)
from core.executor import Executor
from core.market_data import MarketData
from core.market_intelligence import MarketIntelligence
from core.risk_manager import RiskManager
from core.types import (
    BotState, ExitReason, HealthStatus, Position, Side, TradeResult, TradingMode
)
from utils.db import Database
from utils.logger import get_system_logger, get_trading_logger, log_event
from utils.telegram import TelegramAlerter
from web.dashboard import add_activity, add_decision, add_notification, update_state

_slog = get_system_logger("TradingBot")
_tlog = get_trading_logger("TradingBot")


class TradingBot:
    def __init__(
        self,
        market_data: MarketData,
        market_intelligence: MarketIntelligence,
        risk_manager: RiskManager,
        executor: Executor,
        db: Database,
        config: dict,
    ) -> None:
        self._market_data = market_data
        self._intelligence = market_intelligence
        self._risk = risk_manager
        self._executor = executor
        self._db = db
        self._config = config
        self._mode = TradingMode(config.get("TRADING_MODE", "paper"))
        self._symbols: list[str] = [
            s.strip() for s in config.get("SYMBOLS", "BTCUSDT").split(",")
        ]
        self._open_positions: dict[str, Position] = {}
        self._running = False
        self._balance_at_start: float = 0.0
        self._session_start_balance: float = 0.0
        self._last_snapshot_hour: int = -1
        self._telegram = TelegramAlerter(
            config.get("TELEGRAM_BOT_TOKEN", ""),
            config.get("TELEGRAM_CHAT_ID", ""),
            alerts=config.get("TELEGRAM_ALERTS"),
        )
        self._paper_slippage_bps = float(config.get("PAPER_SLIPPAGE_BPS", PAPER_SLIPPAGE_BPS))
        self._no_trade_reasons: dict[str, str] = {}
        self._loop_tasks: list[asyncio.Task] = []

    # ─── Lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        self._register_signal_handlers()
        await self._db.connect()
        await self._market_data.start()
        await self._reconcile_on_startup()
        self._running = True
        log_event(_slog, logging.INFO, "BOT_STARTED",
                  {"mode": self._mode.value, "symbols": self._symbols})
        self._loop_tasks = [
            asyncio.create_task(self._health_check_loop(), name="health_check"),
            asyncio.create_task(self._trading_loop(), name="trading_loop"),
            asyncio.create_task(self._performance_report_loop(), name="daily_report"),
        ]
        await asyncio.gather(*self._loop_tasks)

    async def stop(self) -> None:
        self._running = False
        log_event(_slog, logging.INFO, "BOT_STOPPING",
                  {"open_positions": list(self._open_positions.keys())})
        for task in self._loop_tasks:
            if not task.done():
                task.cancel()
        if self._loop_tasks:
            await asyncio.gather(*self._loop_tasks, return_exceptions=True)
            self._loop_tasks = []
        try:
            await self._market_data.stop()
        except Exception:
            pass
        await self._db.close()

    async def panic_stop(self) -> None:
        await self._emergency_close_all("panic_stop")
        await self.stop()

    # ─── Startup reconciliation ───────────────────────────────────────────────

    async def _reconcile_on_startup(self) -> None:
        log_event(_slog, logging.INFO, "RECONCILIATION_START", {})
        positions = await self._executor.fetch_open_positions()

        for pos in positions:
            self._open_positions[pos.id] = pos
            orders = await self._executor.fetch_open_orders(pos.symbol)
            has_sl = _has_sl_order(orders)
            if not has_sl:
                log_event(_tlog, logging.WARNING, "MISSING_SL_ON_STARTUP",
                          {"symbol": pos.symbol}, trade_id=pos.id)
                await self._executor.update_stop_loss(pos, pos.sl_price or pos.entry_price * 0.97)

        balance = await self._executor.get_balance()
        self._balance_at_start = float(balance.get("USDT", 0))
        self._session_start_balance = self._balance_at_start
        self._risk.update_capital_snapshots(self._balance_at_start)
        log_event(_slog, logging.INFO, "RECONCILIATION_DONE",
                  {"positions_found": len(positions),
                   "balance_usdt": self._balance_at_start})

    # ─── Main loops ───────────────────────────────────────────────────────────

    async def _health_check_loop(self) -> None:
        while self._running:
            try:
                status = await self._run_health_check()
                now = datetime.now(timezone.utc)
                account_equity = self._account_equity(self._balance_at_start)
                update_state(
                    bot_state=self._risk.state.value,
                    mode=self._mode.value,
                    balance_usdt=account_equity,
                    pnl_session=round(account_equity - self._session_start_balance, 2),
                    open_positions=[
                        {
                            "symbol": p.symbol, "side": p.side.value,
                            "quantity": p.quantity, "entry_price": p.entry_price,
                            "mark_price": p.mark_price, "sl_price": p.sl_price,
                            "tp_price": p.tp_price,
                            "duration_min": round(
                                (now - p.entry_time).total_seconds() / 60, 1
                            ),
                        }
                        for p in self._open_positions.values()
                    ],
                    health={
                        "websocket_alive": status.websocket_alive,
                        "balance_consistent": status.balance_consistent,
                        "margin_sufficient": status.margin_sufficient,
                        "data_fresh": status.data_fresh,
                    },
                    no_trade_reasons=self._no_trade_reasons,
                    halted_until=(
                        self._risk.halted_until.isoformat()
                        if self._risk.halted_until else ""
                    ),
                )
                try:
                    await self._db.save_capital_snapshot(
                        account_equity, self._mode == TradingMode.PAPER
                    )
                except Exception:
                    pass
                if not status.healthy:
                    details = {
                        "ws": status.websocket_alive,
                        "balance": status.balance_consistent,
                        "margin": status.margin_sufficient,
                        "data_fresh": status.data_fresh,
                    }
                    log_event(_slog, logging.WARNING, "HEALTH_CHECK_FAILED", details)
                    failed = [
                        label for label, ok in (
                            ("données marché", status.data_fresh),
                            ("connexion", status.websocket_alive),
                            ("balance", status.balance_consistent),
                            ("marge", status.margin_sufficient),
                        )
                        if not ok
                    ]
                    add_notification(
                        "warning",
                        "Santé à vérifier",
                        "Problème détecté: " + ", ".join(failed) + ".",
                        details,
                    )
                    await self._telegram.alert_health_failed(details)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log_event(_slog, logging.ERROR, "HEALTH_LOOP_ERROR",
                          {"error": str(exc)})
                add_notification("warning", "Health check interrompu", str(exc))
            await asyncio.sleep(HEALTH_CHECK_INTERVAL_SECS)

    async def _trading_loop(self) -> None:
        while self._running:
            if self._risk.state == BotState.HALTED:
                await self._resume_if_halt_expired()
                await asyncio.sleep(60)
                continue

            try:
                balance = await self._executor.get_balance()
                wallet_capital = float(balance.get("USDT", 0))
                capital = self._account_equity(wallet_capital)
                self._balance_at_start = capital

                now_hour = datetime.now(timezone.utc).hour
                if now_hour != self._last_snapshot_hour:
                    self._risk.update_capital_snapshots(capital)
                    self._last_snapshot_hour = now_hour

                if self._risk.check_circuit_breakers(capital) == BotState.HALTED:
                    await self._emergency_close_all("circuit_breaker")
                    continue
            except Exception as exc:
                log_event(_tlog, logging.ERROR, "TRADING_LOOP_BALANCE_ERROR",
                          {"error": str(exc)})

            for symbol in self._symbols:
                try:
                    await self._evaluate_symbol(symbol)
                except Exception as exc:
                    log_event(_tlog, logging.ERROR, "SYMBOL_EVAL_ERROR",
                              {"symbol": symbol, "error": str(exc)})
            await asyncio.sleep(15)  # 15-second polling interval

    async def _performance_report_loop(self) -> None:
        while self._running:
            try:
                now = datetime.now(timezone.utc)
                next_midnight = (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                await asyncio.sleep((next_midnight - now).total_seconds())
                await self._emit_daily_report()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log_event(_slog, logging.ERROR, "DAILY_REPORT_LOOP_ERROR",
                          {"error": str(exc)})
                add_notification("warning", "Rapport journalier échoué", str(exc))
                await asyncio.sleep(60)

    # ─── Symbol evaluation ────────────────────────────────────────────────────

    async def _evaluate_symbol(self, symbol: str) -> None:
        open_pos = _find_position(self._open_positions, symbol)
        if open_pos:
            self._no_trade_reasons[symbol] = "Position déjà ouverte, gestion en cours."
            add_decision(symbol, "manage", "Position ouverte: le bot gère le stop et la sortie.")
            await self._manage_open_position(open_pos, symbol)
            return

        allowed, reason = self._risk.is_entry_allowed(
            self._balance_at_start, list(self._open_positions.values())
        )
        if not allowed:
            self._no_trade_reasons[symbol] = _human_reason(reason)
            add_decision(symbol, "blocked", self._no_trade_reasons[symbol])
            return

        symbol_allowed, symbol_reason = self._risk.is_symbol_allowed(symbol)
        if not symbol_allowed:
            self._no_trade_reasons[symbol] = _human_reason(symbol_reason)
            add_decision(symbol, "cooldown", self._no_trade_reasons[symbol])
            return

        best_score = 0.0
        blocked_reasons = []
        for side in (Side.LONG, Side.SHORT):
            blocked, block_reason = self._intelligence.check_blocking_filters(symbol, side)
            if blocked:
                blocked_reasons.append(f"{side.value}: {_human_reason(block_reason)}")
                add_decision(
                    symbol,
                    "filter",
                    f"{side.value.upper()} bloqué: {_human_reason(block_reason)}.",
                )
                continue
            signal = self._intelligence.evaluate_signal(symbol, side)
            if signal:
                best_score = max(best_score, signal.confluence_score)
            if signal and signal.confluence_score >= self._risk.confluence_threshold:
                add_decision(
                    symbol,
                    "signal",
                    f"Signal {side.value.upper()} validé: score {signal.confluence_score:.0f}/{self._risk.confluence_threshold}.",
                    {"score": signal.confluence_score, "threshold": self._risk.confluence_threshold},
                )
                if self._config.get("OBSERVER_ONLY", False):
                    self._no_trade_reasons[symbol] = "Mode observation: signal notifié sans ouverture."
                    add_notification(
                        "info",
                        "Signal observé",
                        f"{symbol} {side.value.upper()} valide, aucune position ouverte.",
                        {"symbol": symbol, "side": side.value, "score": signal.confluence_score},
                    )
                    break
                await self._open_new_position(symbol, side)
                self._no_trade_reasons.pop(symbol, None)
                break
        else:
            if blocked_reasons:
                self._no_trade_reasons[symbol] = "; ".join(blocked_reasons)
            else:
                self._no_trade_reasons[symbol] = (
                    f"Signal insuffisant: score {best_score:.0f}/"
                    f"{self._risk.confluence_threshold}."
                )
                add_decision(
                    symbol,
                    "wait",
                    self._no_trade_reasons[symbol],
                    {"score": best_score, "threshold": self._risk.confluence_threshold},
                )

    async def _manage_open_position(self, position: Position, symbol: str) -> None:
        mark = self._market_data.get_mark_price(symbol)
        if mark is None:
            return
        position.mark_price = mark

        atr = self._market_data.compute_atr(symbol) or position.atr_at_entry
        funding = self._market_data.get_funding_rate(symbol) or 0.0
        elapsed = (datetime.now(timezone.utc) - position.entry_time).total_seconds() / 3600

        old_sl = position.sl_price
        position = self._risk.update_stops(position, mark, atr)
        if position.sl_price != old_sl:
            new_sl = position.sl_price
            updated = await self._executor.update_stop_loss(position, position.sl_price)
            if not updated:
                position.sl_price = old_sl
                log_event(_tlog, logging.ERROR, "STOP_UPDATE_FAILED",
                          {"symbol": symbol, "old_sl": old_sl, "new_sl": new_sl},
                          trade_id=position.id)
            else:
                add_decision(
                    symbol,
                    "risk",
                    f"Stop ajusté à {new_sl:.4f}.",
                    {"old_sl": old_sl, "new_sl": new_sl},
                )

        favorable_move = (
            mark - position.entry_price
            if position.side == Side.LONG
            else position.entry_price - mark
        )
        if (not position.partial_exit_done
                and favorable_move >= PARTIAL_EXIT_ATR_TRIGGER * atr):
            closed = await self._executor.close_position(
                position, "partial_exit", partial_ratio=PARTIAL_EXIT_RATIO
            )
            if closed:
                position.partial_exit_done = True
                position.quantity *= (1 - PARTIAL_EXIT_RATIO)
                await self._executor.update_stop_loss(position, position.sl_price)
                add_decision(symbol, "risk", "Sortie partielle exécutée, stop resynchronisé.")

        exit_reason = self._risk.should_exit(position, mark, atr, funding, elapsed)
        if exit_reason:
            add_decision(symbol, "exit", f"Sortie demandée: {exit_reason.value}.")
            await self._close_and_record(position, exit_reason)

    async def _open_new_position(self, symbol: str, side: Side) -> None:
        mark = self._market_data.get_mark_price(symbol)
        atr = self._market_data.compute_atr(symbol)
        if mark is None or atr is None:
            return

        balance = await self._executor.get_balance()
        capital = float(balance.get("USDT", 0))

        risk_params = self._risk.compute_risk_parameters(
            symbol, side, mark, atr, capital, []
        )
        if risk_params is None:
            return

        pos = await self._executor.open_position(symbol, side, risk_params, self._market_data)
        if pos:
            self._open_positions[pos.id] = pos
            self._risk.record_position_opened()
            margin = _safe_float(risk_params.position_size_usdt)
            leverage = int(_safe_float(risk_params.leverage, 1.0) or 1)
            exposure = margin * leverage
            add_decision(
                symbol,
                "entry",
                (
                    f"Position {side.value.upper()} ouverte: marge "
                    f"{margin:.2f} USDT, exposition "
                    f"{exposure:.2f} USDT."
                ),
                {
                    "entry": pos.entry_price,
                    "atr": risk_params.atr,
                    "margin": margin,
                    "exposure": exposure,
                    "leverage": leverage,
                    "sl": pos.sl_price,
                    "tp": pos.tp_price,
                },
            )
            log_event(_tlog, logging.INFO, "POSITION_OPENED",
                      {"symbol": symbol, "side": side.value,
                       "entry": pos.entry_price, "sl": pos.sl_price,
                       "tp": pos.tp_price}, trade_id=pos.id)
            add_activity(
                "trade",
                f"Position {side.value.upper()} ouverte sur {symbol}.",
                {"entry": pos.entry_price, "sl": pos.sl_price, "tp": pos.tp_price},
            )
            add_notification(
                "info",
                "Position ouverte",
                f"{symbol} {side.value.upper()} ouvert à {pos.entry_price:.4f}.",
                {"symbol": symbol, "side": side.value, "entry": pos.entry_price},
            )
            await self._telegram.alert_position_opened(
                symbol,
                side.value,
                pos.entry_price,
                pos.sl_price,
                pos.tp_price,
                pos.id,
                margin_usdt=margin,
                exposure_usdt=exposure,
                leverage=leverage,
            )

    # ─── Health check ─────────────────────────────────────────────────────────

    async def _run_health_check(self) -> HealthStatus:
        data_fresh = all(
            self._market_data.is_data_fresh(s, DATA_STALENESS_MAX_SECS)
            for s in self._symbols
        )
        try:
            balance = await self._executor.get_balance()
            usdt = float(balance.get("USDT", 0))
            balance_ok = self._balance_at_start == 0 or abs(usdt - self._balance_at_start) / max(self._balance_at_start, 1) < 0.5
            margin_ok = usdt > 0
        except Exception:
            balance_ok = False
            margin_ok = False

        return HealthStatus(
            websocket_alive=data_fresh,
            balance_consistent=balance_ok,
            margin_sufficient=margin_ok,
            data_fresh=data_fresh,
        )

    async def _resume_if_halt_expired(self) -> bool:
        try:
            balance = await self._executor.get_balance()
            wallet_capital = float(balance.get("USDT", 0))
            capital = self._account_equity(wallet_capital)
        except Exception as exc:
            log_event(_slog, logging.WARNING, "HALT_RESUME_BALANCE_ERROR",
                      {"error": str(exc)})
            return False

        resumed = self._risk.resume_if_halt_expired(capital)
        if resumed:
            self._balance_at_start = capital
            add_activity("info", "Arrêt de sécurité terminé, surveillance reprise.")
            add_notification(
                "info",
                "Bot réactivé",
                "La période d'arrêt de sécurité est terminée.",
            )
            update_state(bot_state=self._risk.state.value, halted_until="")
        return resumed

    # ─── Circuit breaker response ─────────────────────────────────────────────

    async def _emergency_close_all(self, reason: str) -> None:
        log_event(_tlog, logging.CRITICAL, "EMERGENCY_CLOSE_ALL", {"reason": reason})
        add_notification(
            "danger",
            "Protection déclenchée",
            f"Fermeture d'urgence demandée: {reason}.",
            {"reason": reason},
        )
        update_state(
            bot_state=self._risk.state.value,
            halted_until=(
                self._risk.halted_until.isoformat()
                if self._risk.halted_until else ""
            ),
        )
        await self._telegram.alert_circuit_breaker(
            reason,
            self._risk.halted_until.isoformat() if self._risk.halted_until else "",
        )
        for pos in list(self._open_positions.values()):
            await self._executor.close_position(pos, reason=reason)
            await self._executor.cancel_all_orders(pos.symbol)
        self._open_positions.clear()

    # ─── Daily report ─────────────────────────────────────────────────────────

    async def _emit_daily_report(self) -> None:
        trades = await self._db.fetch_recent_trades(limit=200,
                                                     is_paper=(self._mode == TradingMode.PAPER))
        pnls = [float(t.get("pnl_net") or 0.0) for t in trades]
        wins = len([p for p in pnls if p > 0])
        total_pnl = sum(pnls) if pnls else 0.0
        win_rate = (wins / len(pnls) * 100.0) if pnls else None
        report_date = datetime.now(timezone.utc).date().isoformat()
        log_event(
            get_system_logger("performance"),
            logging.INFO,
            "DAILY_REPORT",
            {"trade_count": len(trades), "date": report_date, "total_pnl": total_pnl, "win_rate": win_rate},
        )
        await self._telegram.alert_daily_report(
            len(trades),
            report_date,
            total_pnl=total_pnl,
            win_rate=win_rate,
        )

    # ─── Close & record ───────────────────────────────────────────────────────

    async def _close_and_record(self, position: Position, reason: ExitReason) -> None:
        success = await self._executor.close_position(position, reason.value)
        if not success:
            return
        await self._executor.cancel_all_orders(position.symbol)
        del self._open_positions[position.id]

        mark_exit = self._market_data.get_mark_price(position.symbol) or position.entry_price
        exit_price = self._exit_price(position, mark_exit)
        position.slippage_exit = abs(exit_price - mark_exit)
        elapsed = (datetime.now(timezone.utc) - position.entry_time).total_seconds() / 3600

        if position.side == Side.LONG:
            pnl_gross = (exit_price - position.entry_price) * position.quantity
            mfe = max((position.max_favorable_price - position.entry_price) * position.quantity, 0.0)
        else:
            pnl_gross = (position.entry_price - exit_price) * position.quantity
            mfe = max((position.entry_price - position.max_favorable_price) * position.quantity, 0.0)

        fees = (FEE_TAKER * position.entry_price + FEE_TAKER * exit_price) * position.quantity
        pnl_net = pnl_gross - fees

        result = TradeResult(
            position_id=position.id,
            symbol=position.symbol,
            side=position.side,
            pnl_net=pnl_net,
            pnl_gross=pnl_gross,
            fees=fees,
            funding=position.funding_paid,
            slippage_entry=position.slippage_entry,
            slippage_exit=position.slippage_exit,
            hold_time_hours=elapsed,
            mae=0.0,
            mfe=mfe,
            exit_reason=reason,
        )

        try:
            await self._db.save_trade(result, is_paper=(self._mode == TradingMode.PAPER))
            if self._mode == TradingMode.LIVE and self._config.get("PAPER_SHADOW_LIVE", True):
                shadow_row = _shadow_trade_row(position, result, mark_exit)
                await self._db.save_shadow_trade(shadow_row)
                await self._alert_shadow_delta(shadow_row)
        except Exception as exc:
            log_event(_tlog, logging.ERROR, "SAVE_TRADE_FAILED",
                      {"error": str(exc)}, trade_id=position.id)

        if self._mode == TradingMode.PAPER:
            self._executor.apply_paper_trade_result(result)
            balance = await self._executor.get_balance()
            self._balance_at_start = float(balance.get("USDT", self._balance_at_start))

        self._risk.record_trade_result(result)
        log_event(_tlog, logging.INFO, "POSITION_CLOSED",
                  {"symbol": position.symbol, "reason": reason.value,
                   "pnl_net": round(pnl_net, 2), "pnl_gross": round(pnl_gross, 2)},
                  trade_id=position.id)
        add_activity(
            "trade",
            f"Position fermée sur {position.symbol}: {reason.value}, PnL {pnl_net:+.2f} USDT.",
            {"pnl_net": pnl_net, "reason": reason.value},
        )
        add_notification(
            "profit" if pnl_net >= 0 else "warning",
            "Position fermée",
            f"{position.symbol}: {pnl_net:+.2f} USDT net après {reason.value}.",
            {"symbol": position.symbol, "pnl_net": pnl_net, "reason": reason.value},
        )
        await self._telegram.alert_position_closed(
            position.symbol, reason.value, pnl_net, position.id
        )

    async def _alert_shadow_delta(self, row: dict[str, object]) -> None:
        threshold = float(self._config.get("SHADOW_ALERT_DELTA_USDT", 5.0) or 0.0)
        delta = float(row.get("execution_delta") or 0.0)
        if threshold <= 0 or delta >= -threshold:
            return
        symbol = str(row.get("symbol") or "")
        await self._telegram.send(
            "<b>Shadow paper moins bon en live</b>\n"
            f"Symbole : {symbol}\n"
            f"Écart exécution : {delta:+.2f} USDT\n"
            f"Live : {float(row.get('live_pnl_net') or 0.0):+.2f} USDT | "
            f"Shadow : {float(row.get('shadow_pnl_net') or 0.0):+.2f} USDT"
        )
        add_notification(
            "warning",
            "Écart shadow paper",
            f"{symbol}: live sous le shadow de {abs(delta):.2f} USDT.",
            {"symbol": symbol, "execution_delta": delta},
        )

    # ─── Signal handlers ──────────────────────────────────────────────────────

    def _register_signal_handlers(self) -> None:
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(
                sig, lambda: asyncio.create_task(self.stop())
            )

    @property
    def state(self) -> BotState:
        return self._risk.state

    def _account_equity(self, wallet_balance: float) -> float:
        self._refresh_open_position_marks()
        if self._mode != TradingMode.PAPER:
            return wallet_balance
        return wallet_balance + sum(p.unrealized_pnl for p in self._open_positions.values())

    def _refresh_open_position_marks(self) -> None:
        for position in self._open_positions.values():
            mark = self._market_data.get_mark_price(position.symbol)
            if not isinstance(mark, (int, float)):
                continue
            position.mark_price = float(mark)
            position.unrealized_pnl = _unrealized_pnl(position)

    def _exit_price(self, position: Position, mark_price: float) -> float:
        if self._mode != TradingMode.PAPER:
            return mark_price
        slip = max(self._paper_slippage_bps, 0.0) / 10_000.0
        if position.side == Side.LONG:
            return mark_price * (1.0 - slip)
        return mark_price * (1.0 + slip)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _has_sl_order(orders: list[dict]) -> bool:
    return any(o.get("type") in ("STOP_MARKET", "STOP") for o in orders)


def _find_position(positions: dict[str, Position], symbol: str) -> Optional[Position]:
    for pos in positions.values():
        if pos.symbol == symbol:
            return pos
    return None


def _unrealized_pnl(position: Position) -> float:
    if position.side == Side.LONG:
        return (position.mark_price - position.entry_price) * position.quantity
    return (position.entry_price - position.mark_price) * position.quantity


def _shadow_trade_row(
    position: Position, live_result: TradeResult, mark_exit: float
) -> dict[str, object]:
    if position.side == Side.LONG:
        shadow_gross = (mark_exit - position.entry_price) * position.quantity
    else:
        shadow_gross = (position.entry_price - mark_exit) * position.quantity
    shadow_fees = (FEE_TAKER * position.entry_price + FEE_TAKER * mark_exit) * position.quantity
    shadow_net = shadow_gross - shadow_fees
    live_slippage = live_result.slippage_entry + live_result.slippage_exit
    return {
        "live_trade_id": live_result.position_id,
        "symbol": live_result.symbol,
        "side": live_result.side.value,
        "live_pnl_net": live_result.pnl_net,
        "shadow_pnl_net": shadow_net,
        "execution_delta": live_result.pnl_net - shadow_net,
        "live_fees": live_result.fees,
        "shadow_fees": shadow_fees,
        "live_slippage": live_slippage,
        "shadow_slippage": 0.0,
        "exit_reason": live_result.exit_reason.value,
    }


def _human_reason(reason: str) -> str:
    mapping = {
        "funding_rate": "funding défavorable",
        "open_interest_declining": "open interest en baisse",
        "volume_24h": "volume 24h insuffisant",
        "maintenance_window": "fenêtre de maintenance",
        "spread_too_wide": "spread trop large",
    }
    if reason.startswith("portfolio_heat"):
        return "risque global déjà trop élevé"
    if reason.startswith("max_concurrent_trades"):
        return "nombre maximum de positions atteint"
    if reason.startswith("ls_ratio"):
        return "ratio long/short extrême"
    if reason.startswith("basis"):
        return "écart futures/spot trop important"
    if reason.startswith("bot_halted"):
        return "bot en arrêt de sécurité"
    if reason.startswith("symbol_cooldown"):
        return "marché en pause après pertes récentes"
    return mapping.get(reason, reason or "condition non remplie")


def _safe_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
