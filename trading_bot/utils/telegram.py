from __future__ import annotations

import logging
import aiohttp

from utils.logger import get_system_logger, log_event

_log = get_system_logger("Telegram")
_BASE_URL = "https://api.telegram.org/bot{token}/sendMessage"

# Exported so dashboard.py can use the canonical defaults
DEFAULT_ALERTS: dict[str, bool] = {
    "position_opened":  True,
    "position_closed":  True,
    "circuit_breaker":  True,
    "health_failed":    False,   # noisy — off by default
    "daily_report":     True,
}


class TelegramAlerter:
    def __init__(
        self,
        token: str,
        chat_id: str,
        alerts: dict[str, bool] | None = None,
    ) -> None:
        self._token = token.strip()
        self._chat_id = chat_id.strip()
        self._enabled = bool(self._token and self._chat_id)
        self._alerts: dict[str, bool] = {**DEFAULT_ALERTS, **(alerts or {})}

    @property
    def enabled(self) -> bool:
        return self._enabled

    def reconfigure(
        self,
        token: str | None = None,
        chat_id: str | None = None,
        alerts: dict[str, bool] | None = None,
    ) -> None:
        if token is not None:
            self._token = token.strip()
        if chat_id is not None:
            self._chat_id = chat_id.strip()
        if alerts is not None:
            self._alerts.update(alerts)
        self._enabled = bool(self._token and self._chat_id)

    async def test_connection(self) -> tuple[bool, str | None]:
        if not self._enabled:
            return False, "Token ou chat_id non configuré"
        url = _BASE_URL.format(token=self._token)
        payload = {
            "chat_id": self._chat_id,
            "text": "🤖 <b>Trading Bot</b> — test de connexion OK",
            "parse_mode": "HTML",
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    url, json=payload, timeout=aiohttp.ClientTimeout(total=5)
                ) as resp:
                    if resp.status == 200:
                        return True, None
                    body = await resp.text()
                    return False, f"HTTP {resp.status}: {body[:120]}"
        except Exception as exc:
            return False, str(exc)

    async def send(self, text: str) -> None:
        if not self._enabled:
            return
        url = _BASE_URL.format(token=self._token)
        payload = {"chat_id": self._chat_id, "text": text, "parse_mode": "HTML"}
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    url, json=payload, timeout=aiohttp.ClientTimeout(total=5)
                ) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        log_event(_log, logging.WARNING, "TELEGRAM_SEND_FAILED",
                                  {"status": resp.status, "body": body[:200]})
        except Exception as exc:
            log_event(_log, logging.WARNING, "TELEGRAM_SEND_ERROR", {"error": str(exc)})

    async def alert_position_opened(
        self,
        symbol: str,
        side: str,
        entry: float,
        sl: float,
        tp: float,
        trade_id: str,
        margin_usdt: float | None = None,
        exposure_usdt: float | None = None,
        leverage: int | None = None,
    ) -> None:
        if not self._alerts.get("position_opened", True):
            return
        lines = [
            "📈 <b>Position ouverte</b>",
            f"Symbole : {symbol}  |  Sens : {side.upper()}",
            f"Entrée : {entry:.4f}  |  SL : {sl:.4f}  |  TP : {tp:.4f}",
        ]
        if margin_usdt is not None and exposure_usdt is not None:
            try:
                margin = float(margin_usdt)
                exposure = float(exposure_usdt)
                lev = f"  |  Levier : {int(leverage)}x" if leverage else ""
                lines.append(
                    f"Marge : {margin:.2f} USDT  |  "
                    f"Exposition : {exposure:.2f} USDT{lev}"
                )
            except (TypeError, ValueError):
                pass
        lines.append(f"ID : <code>{trade_id[:8]}</code>")
        await self.send("\n".join(lines))

    async def alert_position_closed(
        self, symbol: str, reason: str, pnl_net: float, trade_id: str
    ) -> None:
        if not self._alerts.get("position_closed", True):
            return
        sign = "🟢" if pnl_net >= 0 else "🔴"
        await self.send(
            f"{sign} <b>Position fermée</b>\n"
            f"Symbole : {symbol}  |  Raison : {reason}\n"
            f"PnL net : {pnl_net:+.2f} USDT\n"
            f"ID : <code>{trade_id[:8]}</code>"
        )

    async def alert_circuit_breaker(self, reason: str, halted_until: str) -> None:
        if not self._alerts.get("circuit_breaker", True):
            return
        await self.send(
            f"🚨 <b>Circuit Breaker déclenché</b>\n"
            f"Raison : {reason}\n"
            f"Suspendu jusqu'à : {halted_until}"
        )

    async def alert_health_failed(self, details: dict) -> None:
        if not self._alerts.get("health_failed", False):
            return
        lines = "\n".join(f"  • {k} : {v}" for k, v in details.items())
        await self.send(f"⚠️ <b>Health check échoué</b>\n{lines}")

    async def alert_daily_report(
        self,
        trade_count: int,
        date: str,
        total_pnl: float | None = None,
        win_rate: float | None = None,
    ) -> None:
        if not self._alerts.get("daily_report", True):
            return
        lines = [
            f"📊 <b>Rapport journalier</b> — {date}",
            f"Trades clôturés : {trade_count}",
        ]
        if total_pnl is not None:
            lines.append(f"PnL net : {total_pnl:+.2f} USDT")
        if win_rate is not None:
            lines.append(f"Win rate : {win_rate:.1f}%")
        await self.send(
            "\n".join(lines)
        )
