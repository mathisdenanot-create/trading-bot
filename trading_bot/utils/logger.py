from __future__ import annotations

import json
import logging
import logging.handlers
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


LOG_DIR = Path("logs")


def _ensure_log_dir() -> None:
    LOG_DIR.mkdir(exist_ok=True)


class JSONFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = getattr(record, "payload", {})
        trade_id = getattr(record, "trade_id", None)
        event = getattr(record, "event", record.getMessage())

        doc: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "module": record.name,
            "trade_id": trade_id,
            "event": event,
            "payload": payload,
        }
        if record.exc_info:
            doc["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(doc, default=str)


def _make_rotating_handler(filename: str) -> logging.handlers.RotatingFileHandler:
    from core.constants import LOG_MAX_BYTES, LOG_BACKUP_COUNT
    _ensure_log_dir()
    handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / filename,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setFormatter(JSONFormatter())
    return handler


def get_trading_logger(module: str) -> logging.Logger:
    logger = logging.getLogger(module)
    if not logger.handlers:
        logger.addHandler(_make_rotating_handler("trading.log"))
        logger.addHandler(_stdout_handler())
        logger.setLevel(logging.DEBUG)
    return logger


def get_system_logger(module: str) -> logging.Logger:
    logger = logging.getLogger(f"system.{module}")
    if not logger.handlers:
        logger.addHandler(_make_rotating_handler("system.log"))
        logger.addHandler(_stdout_handler())
        logger.setLevel(logging.DEBUG)
    return logger


def get_performance_logger() -> logging.Logger:
    logger = logging.getLogger("performance")
    if not logger.handlers:
        logger.addHandler(_make_rotating_handler("performance.log"))
        logger.setLevel(logging.INFO)
    return logger


def _stdout_handler() -> logging.StreamHandler:
    handler = logging.StreamHandler()
    handler.setFormatter(JSONFormatter())
    handler.setLevel(logging.INFO)
    return handler


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    payload: Optional[dict[str, Any]] = None,
    trade_id: Optional[str] = None,
) -> None:
    extra = {
        "event": event,
        "payload": payload or {},
        "trade_id": trade_id,
    }
    logger.log(level, event, extra=extra)
