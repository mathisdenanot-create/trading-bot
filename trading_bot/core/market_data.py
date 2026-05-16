from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import datetime, timezone, timedelta
from typing import Optional

import aiohttp
import numpy as np

from core.constants import (
    ATR_MA_PERIOD,
    ATR_PERIOD,
    BB_PERIOD,
    BB_STD,
    EMA_HTF_PERIOD,
    ORDER_BOOK_DEPTH_LEVELS,
    RSI_PERIOD,
    VOLUME_MA_PERIOD,
)
from core.types import OHLCV, OrderBook, OrderBookLevel
from utils.logger import get_system_logger, log_event

_log = get_system_logger("MarketData")

_MAX_15M = 100   # ~25h of 15-minute candles
_MAX_4H = 220    # ~36 days of 4-hour candles
_OI_HISTORY_MAXLEN = 60  # 5h at 5-min poll interval


# ═══════════════════════════════════════════════════
# Pure helper functions — used directly in tests
# ═══════════════════════════════════════════════════

def _compute_obi(book: OrderBook, levels: int = ORDER_BOOK_DEPTH_LEVELS) -> float:
    bid_vol = sum(b.quantity for b in book.bids[:levels])
    ask_vol = sum(a.quantity for a in book.asks[:levels])
    total = bid_vol + ask_vol
    return bid_vol / total if total > 0 else 0.5


def _compute_bollinger_bands(
    candles: list[OHLCV],
    period: int = BB_PERIOD,
    std_mult: float = BB_STD,
) -> Optional[tuple[float, float, float]]:
    if len(candles) < period:
        return None
    closes = np.array([c.close for c in candles[-period:]])
    middle = float(np.mean(closes))
    std = float(np.std(closes, ddof=0))  # population std (matches TradingView)
    return middle + std_mult * std, middle, middle - std_mult * std


def _compute_rsi(candles: list[OHLCV], period: int = RSI_PERIOD) -> Optional[float]:
    if len(candles) < period + 1:
        return None
    closes = np.array([c.close for c in candles])
    deltas = np.diff(closes)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)

    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))

    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_gain == 0.0 and avg_loss == 0.0:
        return 50.0
    if avg_loss == 0.0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _compute_ema(candles: list[OHLCV], period: int = EMA_HTF_PERIOD) -> Optional[float]:
    if len(candles) < period:
        return None
    closes = [c.close for c in candles]
    alpha = 2.0 / (period + 1)
    ema = closes[0]
    for price in closes[1:]:
        ema = alpha * price + (1.0 - alpha) * ema
    return float(ema)


def _compute_atr(candles: list[OHLCV], period: int = ATR_PERIOD) -> Optional[float]:
    if len(candles) < period + 1:
        return None
    trs = _true_ranges(candles)
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return float(atr)


def _compute_rolling_atrs(candles: list[OHLCV], period: int = ATR_PERIOD) -> list[float]:
    trs = _true_ranges(candles)
    if len(trs) < period:
        return []
    atr = sum(trs[:period]) / period
    atrs = [atr]
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
        atrs.append(atr)
    return atrs


def _compute_atr_ratio(
    candles: list[OHLCV],
    atr_period: int = ATR_PERIOD,
    ma_period: int = ATR_MA_PERIOD,
) -> Optional[float]:
    atrs = _compute_rolling_atrs(candles, atr_period)
    if len(atrs) < ma_period:
        return None
    mean_atr = float(np.mean(atrs[-ma_period:]))
    if mean_atr == 0.0:
        return None
    return atrs[-1] / mean_atr


def _detect_market_structure(
    candles: list[OHLCV], left: int = 5, right: int = 5
) -> Optional[str]:
    pivot_highs = _find_pivots(candles, "high", left, right)
    pivot_lows = _find_pivots(candles, "low", left, right)
    if len(pivot_highs) < 2 or len(pivot_lows) < 2:
        return None
    hh = pivot_highs[-1] > pivot_highs[-2]
    hl = pivot_lows[-1] > pivot_lows[-2]
    lh = pivot_highs[-1] < pivot_highs[-2]
    ll = pivot_lows[-1] < pivot_lows[-2]
    if hh and hl:
        return "HH_HL"
    if lh and ll:
        return "LH_LL"
    return None


# ─── Private helpers ──────────────────────────────────────────────────────────

def _true_ranges(candles: list[OHLCV]) -> list[float]:
    trs = []
    for i in range(1, len(candles)):
        h = candles[i].high
        l = candles[i].low
        pc = candles[i - 1].close
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return trs


def _find_pivots(
    candles: list[OHLCV], kind: str, left: int, right: int
) -> list[float]:
    prices = [c.high if kind == "high" else c.low for c in candles]
    pivots: list[float] = []
    for i in range(left, len(candles) - right):
        neighbours = prices[i - left: i] + prices[i + 1: i + right + 1]
        if kind == "high" and prices[i] > max(neighbours):
            pivots.append(prices[i])
        elif kind == "low" and prices[i] < min(neighbours):
            pivots.append(prices[i])
    return pivots


def _raw_to_ohlcv(raw: list) -> OHLCV:
    return OHLCV(
        timestamp=datetime.fromtimestamp(raw[0] / 1000, tz=timezone.utc),
        open=float(raw[1]),
        high=float(raw[2]),
        low=float(raw[3]),
        close=float(raw[4]),
        volume=float(raw[5]),
    )


# ═══════════════════════════════════════════════════
# MarketData class
# ═══════════════════════════════════════════════════

class MarketData:
    def __init__(self, exchange: object, symbols: list[str]) -> None:
        self._exchange = exchange
        self._symbols = symbols
        self._candles_15m: dict[str, list[OHLCV]] = {}
        self._candles_4h: dict[str, list[OHLCV]] = {}
        self._order_books: dict[str, OrderBook] = {}
        self._mark_prices: dict[str, float] = {}
        self._funding_rates: dict[str, float] = {}
        self._volume_24h: dict[str, float] = {}
        self._oi_history: dict[str, deque] = {}
        self._ls_ratios: dict[str, float] = {}
        self._basis: dict[str, float] = {}
        self._last_update: dict[str, datetime] = {}
        self._tasks: list[asyncio.Task] = []
        self._running = False

    # ─── Lifecycle ────────────────────────────────────────────────────────────

    async def start(self) -> None:
        self._running = True
        for sym in self._symbols:
            self._oi_history[sym] = deque(maxlen=_OI_HISTORY_MAXLEN)
            await self._init_candles(sym)
            self._tasks += [
                asyncio.create_task(self._stream_candles_15m(sym), name=f"15m_{sym}"),
                asyncio.create_task(self._stream_candles_4h(sym), name=f"4h_{sym}"),
                asyncio.create_task(self._stream_order_book(sym), name=f"ob_{sym}"),
                asyncio.create_task(self._stream_mark_price(sym), name=f"mp_{sym}"),
                asyncio.create_task(self._poll_market_metrics(sym), name=f"poll_{sym}"),
            ]

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    # ─── Public data accessors ────────────────────────────────────────────────

    def get_mark_price(self, symbol: str) -> Optional[float]:
        return self._mark_prices.get(symbol)

    def get_order_book(self, symbol: str) -> Optional[OrderBook]:
        return self._order_books.get(symbol)

    def get_candles_15m(self, symbol: str) -> list[OHLCV]:
        return self._candles_15m.get(symbol, [])

    def get_candles_4h(self, symbol: str) -> list[OHLCV]:
        return self._candles_4h.get(symbol, [])

    def get_funding_rate(self, symbol: str) -> Optional[float]:
        return self._funding_rates.get(symbol)

    def get_volume_24h(self, symbol: str) -> Optional[float]:
        return self._volume_24h.get(symbol)

    def get_open_interest_change_4h(self, symbol: str) -> Optional[float]:
        history = self._oi_history.get(symbol)
        if not history or len(history) < 2:
            return None
        now_ts, now_oi = history[-1]
        for ts, oi in history:
            if (now_ts - ts) >= timedelta(hours=4):
                if oi == 0:
                    return None
                return (now_oi - oi) / oi
        return None

    def get_ls_ratio(self, symbol: str) -> Optional[float]:
        return self._ls_ratios.get(symbol)

    def get_basis(self, symbol: str) -> Optional[float]:
        return self._basis.get(symbol)

    def is_data_fresh(self, symbol: str, max_age_secs: int = 30) -> bool:
        ts = self._last_update.get(symbol)
        if ts is None:
            return False
        return (datetime.now(timezone.utc) - ts).total_seconds() < max_age_secs

    # ─── Indicator computation ────────────────────────────────────────────────

    def compute_bollinger_bands(
        self, symbol: str, period: int = BB_PERIOD, std_mult: float = BB_STD
    ) -> Optional[tuple[float, float, float]]:
        return _compute_bollinger_bands(self._candles_15m.get(symbol, []), period, std_mult)

    def compute_rsi(self, symbol: str, period: int = RSI_PERIOD) -> Optional[float]:
        return _compute_rsi(self._candles_15m.get(symbol, []), period)

    def compute_ema(
        self, symbol: str, period: int = EMA_HTF_PERIOD, timeframe: str = "4h"
    ) -> Optional[float]:
        candles = self._candles_4h.get(symbol, []) if timeframe == "4h" else self._candles_15m.get(symbol, [])
        return _compute_ema(candles, period)

    def compute_atr(self, symbol: str, period: int = ATR_PERIOD) -> Optional[float]:
        return _compute_atr(self._candles_15m.get(symbol, []), period)

    def compute_atr_ratio(self, symbol: str) -> Optional[float]:
        return _compute_atr_ratio(self._candles_15m.get(symbol, []))

    def compute_obi(self, symbol: str, levels: int = ORDER_BOOK_DEPTH_LEVELS) -> Optional[float]:
        book = self._order_books.get(symbol)
        return _compute_obi(book, levels) if book else None

    def compute_volume_ratio(self, symbol: str, ma_period: int = VOLUME_MA_PERIOD) -> Optional[float]:
        candles = self._candles_15m.get(symbol, [])
        if len(candles) < ma_period + 1:
            return None
        avg = float(np.mean([c.volume for c in candles[-ma_period - 1:-1]]))
        if avg == 0:
            return None
        return candles[-1].volume / avg

    # ─── WebSocket streams ────────────────────────────────────────────────────

    async def _init_candles(self, symbol: str) -> None:
        try:
            raw_15m = await self._exchange.fetch_ohlcv(symbol, "15m", limit=_MAX_15M)
            self._candles_15m[symbol] = [_raw_to_ohlcv(c) for c in raw_15m]
            raw_4h = await self._exchange.fetch_ohlcv(symbol, "4h", limit=_MAX_4H)
            self._candles_4h[symbol] = [_raw_to_ohlcv(c) for c in raw_4h]
            self._last_update[symbol] = datetime.now(timezone.utc)
        except Exception as exc:
            log_event(_log, logging.ERROR, "INIT_CANDLES_FAILED",
                      {"symbol": symbol, "error": str(exc)})

    async def _stream_candles_15m(self, symbol: str) -> None:
        while self._running:
            try:
                raw = await self._exchange.watch_ohlcv(symbol, "15m")
                if raw:
                    latest = _raw_to_ohlcv(raw[-1])
                    self._upsert_candle(self._candles_15m, symbol, latest, _MAX_15M)
                    self._last_update[symbol] = datetime.now(timezone.utc)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log_event(_log, logging.ERROR, "WS_15M_ERROR",
                          {"symbol": symbol, "error": str(exc)})
                await asyncio.sleep(2)

    async def _stream_candles_4h(self, symbol: str) -> None:
        while self._running:
            try:
                raw = await self._exchange.watch_ohlcv(symbol, "4h")
                if raw:
                    latest = _raw_to_ohlcv(raw[-1])
                    self._upsert_candle(self._candles_4h, symbol, latest, _MAX_4H)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log_event(_log, logging.ERROR, "WS_4H_ERROR",
                          {"symbol": symbol, "error": str(exc)})
                await asyncio.sleep(5)

    async def _stream_order_book(self, symbol: str) -> None:
        while self._running:
            try:
                raw = await self._exchange.watch_order_book(symbol, limit=20)
                self._order_books[symbol] = OrderBook(
                    symbol=symbol,
                    timestamp=datetime.now(timezone.utc),
                    bids=[OrderBookLevel(price=float(b[0]), quantity=float(b[1])) for b in raw["bids"]],
                    asks=[OrderBookLevel(price=float(a[0]), quantity=float(a[1])) for a in raw["asks"]],
                )
                self._last_update[symbol] = datetime.now(timezone.utc)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log_event(_log, logging.ERROR, "WS_OB_ERROR",
                          {"symbol": symbol, "error": str(exc)})
                await asyncio.sleep(2)

    async def _stream_mark_price(self, symbol: str) -> None:
        while self._running:
            try:
                raw = await self._exchange.watch_mark_price(symbol)
                self._mark_prices[symbol] = float(raw.get("markPrice", 0))
                self._funding_rates[symbol] = float(raw.get("fundingRate", 0))
                self._last_update[symbol] = datetime.now(timezone.utc)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log_event(_log, logging.WARNING, "WS_MARK_PRICE_ERROR",
                          {"symbol": symbol, "error": str(exc)})
                await asyncio.sleep(5)

    async def _poll_market_metrics(self, symbol: str) -> None:
        while self._running:
            await self._fetch_ticker(symbol)
            await self._fetch_open_interest(symbol)
            await self._fetch_ls_ratio(symbol)
            await asyncio.sleep(300)  # 5-minute poll interval

    async def _fetch_ticker(self, symbol: str) -> None:
        try:
            ticker = await self._exchange.fetch_ticker(symbol)
            self._volume_24h[symbol] = float(ticker.get("quoteVolume", 0))
        except Exception as exc:
            log_event(_log, logging.WARNING, "TICKER_FETCH_FAILED",
                      {"symbol": symbol, "error": str(exc)})

    async def _fetch_open_interest(self, symbol: str) -> None:
        try:
            oi = await self._exchange.fetch_open_interest(symbol)
            raw_value = oi.get("openInterestValue")
            if raw_value is None:
                return
            value = float(raw_value)
            self._oi_history[symbol].append((datetime.now(timezone.utc), value))
        except Exception as exc:
            log_event(_log, logging.WARNING, "OI_FETCH_FAILED",
                      {"symbol": symbol, "error": str(exc)})

    _LS_RATIO_URL = "https://fapi.binance.com/futures/data/globalLongShortAccountRatio"

    async def _fetch_ls_ratio(self, symbol: str) -> None:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    self._LS_RATIO_URL,
                    params={"symbol": symbol, "period": "1h", "limit": "1"},
                ) as resp:
                    data = await resp.json()
            if data and isinstance(data, list):
                self._ls_ratios[symbol] = float(data[0].get("longShortRatio", 1.0))
        except Exception as exc:
            log_event(_log, logging.WARNING, "LS_RATIO_FETCH_FAILED",
                      {"symbol": symbol, "error": str(exc)})

    # ─── Internal ─────────────────────────────────────────────────────────────

    @staticmethod
    def _upsert_candle(
        store: dict[str, list[OHLCV]], symbol: str, candle: OHLCV, max_size: int
    ) -> None:
        buf = store.setdefault(symbol, [])
        if buf and buf[-1].timestamp == candle.timestamp:
            buf[-1] = candle  # update current (in-progress) candle
        else:
            buf.append(candle)
        if len(buf) > max_size:
            store[symbol] = buf[-max_size:]
