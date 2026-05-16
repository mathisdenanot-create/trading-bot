from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from core.constants import (
    BACKOFF_BASE,
    FEE_MAKER,
    FEE_TAKER,
    MAX_RETRIES,
    PAPER_INITIAL_BALANCE_USDT,
    PAPER_SLIPPAGE_BPS,
    PARTIAL_FILL_THRESHOLD,
    SL_ATR_MULT,
    TP_ATR_MULT,
)
from core.types import (
    OrderType, Position, PositionStatus, RiskParameters, Side, TradeResult, TradingMode
)
from utils.logger import get_trading_logger, log_event
from utils.rate_limiter import BinanceRateLimiter

_log = get_trading_logger("Executor")

_BACKOFF_SECS = [BACKOFF_BASE * (2 ** i) for i in range(MAX_RETRIES)]  # [1, 2, 4]


class Executor:
    def __init__(
        self,
        exchange: object,
        rate_limiter: BinanceRateLimiter,
        mode: TradingMode,
        config: dict,
    ) -> None:
        self._exchange = exchange
        self._rate_limiter = rate_limiter
        self._mode = mode
        self._config = config
        self._sl_order_ids: dict[str, str] = {}
        self._tp_order_ids: dict[str, str] = {}
        self._paper_balance = float(
            self._config.get("PAPER_INITIAL_BALANCE_USDT", PAPER_INITIAL_BALANCE_USDT)
        )
        self._paper_slippage_bps = float(
            self._config.get("PAPER_SLIPPAGE_BPS", PAPER_SLIPPAGE_BPS)
        )

    # ─── Position lifecycle ───────────────────────────────────────────────────

    async def open_position(
        self,
        symbol: str,
        side: Side,
        risk_params: RiskParameters,
        market_data: object,
    ) -> Optional[Position]:
        if self._mode == TradingMode.PAPER:
            return self._simulate_paper_fill(symbol, side, risk_params, market_data)
        return await self._open_live_position(symbol, side, risk_params, market_data)

    async def close_position(
        self,
        position: Position,
        reason: str,
        partial_ratio: Optional[float] = None,
    ) -> bool:
        qty = position.quantity * (partial_ratio or 1.0)
        close_side = "sell" if position.side == Side.LONG else "buy"

        if self._mode == TradingMode.PAPER:
            log_event(_log, logging.INFO, "PAPER_CLOSE",
                      {"symbol": position.symbol, "reason": reason, "qty": qty},
                      trade_id=position.id)
            return True

        result = await self._place_order_with_retry(
            position.symbol, "MARKET", close_side, qty
        )
        if result is None:
            return False
        log_event(_log, logging.INFO, "POSITION_CLOSED",
                  {"symbol": position.symbol, "reason": reason, "qty": qty},
                  trade_id=position.id)
        return True

    async def update_stop_loss(self, position: Position, new_sl_price: float) -> bool:
        if self._mode == TradingMode.PAPER:
            position.sl_price = new_sl_price
            return True
        await self._cancel_order_if_exists(self._sl_order_ids.get(position.id), position.symbol)
        close_side = "sell" if position.side == Side.LONG else "buy"
        result = await self._place_order_with_retry(
            position.symbol, "STOP_MARKET", close_side, position.quantity,
            params={"stopPrice": new_sl_price, "closePosition": True},
        )
        if result:
            self._sl_order_ids[position.id] = result.get("id", "")
            position.sl_price = new_sl_price
            return True
        return False

    async def cancel_all_orders(self, symbol: str) -> None:
        if self._mode == TradingMode.PAPER:
            return
        try:
            await self._rate_limiter.acquire_rest()
            await self._exchange.cancel_all_orders(symbol)
        except Exception as exc:
            log_event(_log, logging.ERROR, "CANCEL_ALL_FAILED",
                      {"symbol": symbol, "error": str(exc)})

    # ─── Account / setup ─────────────────────────────────────────────────────

    async def fetch_open_positions(self) -> list[Position]:
        if self._mode == TradingMode.PAPER:
            return []
        try:
            await self._rate_limiter.acquire_rest()
            raw = await self._exchange.fetch_positions()
            return [_raw_to_position(p) for p in raw if float(p.get("contracts", 0)) != 0]
        except Exception as exc:
            log_event(_log, logging.ERROR, "FETCH_POSITIONS_FAILED",
                      {"error": str(exc)})
            return []

    async def fetch_open_orders(self, symbol: str) -> list[dict]:
        if self._mode == TradingMode.PAPER:
            return []
        try:
            await self._rate_limiter.acquire_rest()
            return await self._exchange.fetch_open_orders(symbol)
        except Exception as exc:
            log_event(_log, logging.ERROR, "FETCH_ORDERS_FAILED",
                      {"symbol": symbol, "error": str(exc)})
            return []

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        try:
            await self._rate_limiter.acquire_rest(weight=2)
            await self._exchange.set_leverage(leverage, symbol)
        except Exception as exc:
            log_event(_log, logging.WARNING, "SET_LEVERAGE_FAILED",
                      {"symbol": symbol, "leverage": leverage, "error": str(exc)})

    async def set_isolated_margin(self, symbol: str) -> None:
        try:
            await self._rate_limiter.acquire_rest(weight=2)
            await self._exchange.set_margin_mode("isolated", symbol)
        except Exception as exc:
            log_event(_log, logging.WARNING, "SET_MARGIN_MODE_FAILED",
                      {"symbol": symbol, "error": str(exc)})

    async def get_balance(self) -> dict[str, float]:
        if self._mode == TradingMode.PAPER:
            return {"USDT": self._paper_balance}
        try:
            await self._rate_limiter.acquire_rest(weight=5)
            raw = await self._exchange.fetch_balance()
            return {k: float(v.get("free", 0)) for k, v in raw.items()
                    if isinstance(v, dict) and "free" in v}
        except Exception as exc:
            log_event(_log, logging.ERROR, "FETCH_BALANCE_FAILED",
                      {"error": str(exc)})
            return {}

    # ─── Core order primitive ─────────────────────────────────────────────────

    async def _place_order_with_retry(
        self,
        symbol: str,
        order_type: str,
        side: str,
        quantity: float,
        price: Optional[float] = None,
        params: Optional[dict] = None,
    ) -> Optional[dict]:
        last_exc: Optional[Exception] = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                await self._rate_limiter.acquire_rest()
                order = await self._exchange.create_order(
                    symbol=symbol,
                    type=order_type,
                    side=side,
                    amount=quantity,
                    price=price,
                    params=params or {},
                )
                return order
            except Exception as exc:
                last_exc = exc
                log_event(_log, logging.WARNING, "ORDER_RETRY",
                          {"attempt": attempt + 1, "error": str(exc), "symbol": symbol})
                if attempt < MAX_RETRIES:
                    await asyncio.sleep(_BACKOFF_SECS[attempt])

        log_event(_log, logging.CRITICAL, "ORDER_FAILED_ALL_RETRIES",
                  {"symbol": symbol, "error": str(last_exc)})
        return None

    # ─── Live position helpers ────────────────────────────────────────────────

    async def _open_live_position(
        self,
        symbol: str,
        side: Side,
        risk_params: RiskParameters,
        market_data: object,
    ) -> Optional[Position]:
        await self.set_isolated_margin(symbol)
        leverage = int(self._config.get("LEVERAGE", 5))
        await self.set_leverage(symbol, leverage)

        entry_side = "buy" if side == Side.LONG else "sell"
        quantity = _risk_quantity(risk_params)

        fill = await self._place_order_with_retry(symbol, "MARKET", entry_side, quantity)
        if fill is None:
            return None

        filled_qty = float(fill.get("filled", quantity))
        fill_price = float(fill.get("average", risk_params.entry_price))

        if filled_qty < quantity * PARTIAL_FILL_THRESHOLD:
            await self.cancel_all_orders(symbol)
            log_event(_log, logging.WARNING, "PARTIAL_FILL",
                      {"symbol": symbol, "requested": quantity, "filled": filled_qty})

        position = _build_position(symbol, side, fill_price, filled_qty, risk_params)
        await self._place_oco(position, risk_params)
        return position

    async def _place_oco(self, position: Position, risk_params: RiskParameters) -> None:
        close_side = "sell" if position.side == Side.LONG else "buy"
        qty = position.quantity

        tp = await self._place_order_with_retry(
            position.symbol, "TAKE_PROFIT_MARKET", close_side, qty,
            params={"stopPrice": risk_params.tp_price,
                    "closePosition": True, "timeInForce": "GTE_GTC"},
        )
        sl = await self._place_order_with_retry(
            position.symbol, "STOP_MARKET", close_side, qty,
            params={"stopPrice": risk_params.sl_price, "closePosition": True},
        )
        if tp:
            self._tp_order_ids[position.id] = tp.get("id", "")
        if sl:
            self._sl_order_ids[position.id] = sl.get("id", "")

    async def _cancel_order_if_exists(self, order_id: Optional[str], symbol: str) -> None:
        if not order_id:
            return
        try:
            await self._rate_limiter.acquire_rest()
            await self._exchange.cancel_order(order_id, symbol)
        except Exception as exc:
            log_event(_log, logging.WARNING, "CANCEL_ORDER_FAILED",
                      {"symbol": symbol, "order_id": order_id, "error": str(exc)})

    # ─── Paper mode simulation ────────────────────────────────────────────────

    def _simulate_paper_fill(
        self,
        symbol: str,
        side: Side,
        risk_params: RiskParameters,
        market_data: object,
    ) -> Position:
        mark_price = market_data.get_mark_price(symbol) or risk_params.entry_price
        fill_price = _paper_entry_price(mark_price, side, self._paper_slippage_bps)
        quantity = (risk_params.position_size_usdt * risk_params.leverage) / fill_price
        position = _build_position(symbol, side, fill_price, quantity, risk_params)
        position.slippage_entry = abs(fill_price - mark_price)
        log_event(_log, logging.INFO, "PAPER_FILL",
                  {"symbol": symbol, "side": side.value,
                   "fill_price": fill_price, "qty": quantity},
                  trade_id=position.id)
        return position

    def apply_paper_trade_result(self, result: TradeResult) -> None:
        if self._mode != TradingMode.PAPER:
            return
        self._paper_balance += result.pnl_net


# ─── Pure builders ────────────────────────────────────────────────────────────

def _build_position(
    symbol: str,
    side: Side,
    fill_price: float,
    quantity: float,
    risk_params: RiskParameters,
) -> Position:
    atr = risk_params.atr
    sl = fill_price - SL_ATR_MULT * atr if side == Side.LONG else fill_price + SL_ATR_MULT * atr
    tp = fill_price + TP_ATR_MULT * atr if side == Side.LONG else fill_price - TP_ATR_MULT * atr
    return Position(
        symbol=symbol,
        side=side,
        status=PositionStatus.OPEN,
        entry_price=fill_price,
        mark_price=fill_price,
        quantity=quantity,
        sl_price=sl,
        tp_price=tp,
        liq_price=risk_params.liq_price,
        atr_at_entry=atr,
        max_favorable_price=fill_price,
        entry_time=datetime.now(timezone.utc),
    )


def _risk_quantity(risk_params: RiskParameters) -> float:
    return (
        risk_params.position_size_usdt * risk_params.leverage
    ) / risk_params.entry_price


def _paper_entry_price(mark_price: float, side: Side, slippage_bps: float) -> float:
    slip = max(slippage_bps, 0.0) / 10_000.0
    if side == Side.LONG:
        return mark_price * (1.0 + slip)
    return mark_price * (1.0 - slip)


def _raw_to_position(raw: dict) -> Position:
    side = Side.LONG if raw.get("side") == "long" else Side.SHORT
    entry = float(raw.get("entryPrice", 0))
    qty = float(raw.get("contracts", 0))
    return Position(
        symbol=raw.get("symbol", ""),
        side=side,
        status=PositionStatus.OPEN,
        entry_price=entry,
        mark_price=float(raw.get("markPrice", entry)),
        quantity=qty,
        max_favorable_price=entry,
    )
