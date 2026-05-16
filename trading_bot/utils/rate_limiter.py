from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional

from core.constants import RATE_LIMIT_REST_PER_MIN, RATE_LIMIT_WARN_PCT
from utils.logger import get_system_logger

logger = get_system_logger("rate_limiter")


@dataclass
class TokenBucket:
    capacity: int
    refill_rate: float  # tokens per second
    _tokens: float = field(init=False)
    _last_refill: float = field(init=False)
    _lock: asyncio.Lock = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._tokens = float(self.capacity)
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_refill
        added = elapsed * self.refill_rate
        self._tokens = min(self.capacity, self._tokens + added)
        self._last_refill = now

    @property
    def utilization(self) -> float:
        return 1.0 - (self._tokens / self.capacity)

    async def acquire(self, weight: int = 1) -> None:
        async with self._lock:
            self._refill()
            if self.utilization >= RATE_LIMIT_WARN_PCT:
                from utils.logger import log_event
                import logging
                log_event(
                    logger,
                    logging.WARNING,
                    "RATE_LIMIT_WARNING",
                    {"utilization_pct": round(self.utilization * 100, 1)},
                )
            while self._tokens < weight:
                self._refill()
                wait = (weight - self._tokens) / self.refill_rate
                await asyncio.sleep(wait)
                self._refill()
            self._tokens -= weight


class BinanceRateLimiter:
    def __init__(self) -> None:
        self._rest = TokenBucket(
            capacity=RATE_LIMIT_REST_PER_MIN,
            refill_rate=RATE_LIMIT_REST_PER_MIN / 60.0,
        )

    async def acquire_rest(self, weight: int = 1) -> None:
        await self._rest.acquire(weight)

    @property
    def rest_utilization(self) -> float:
        return self._rest.utilization
