from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path


STATIC = Path(__file__).resolve().parents[1] / "web" / "static"


class Parser(HTMLParser):
    pass


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def test_static_pages_are_parseable():
    for path in sorted(STATIC.glob("*.html")):
        parser = Parser()
        parser.feed(path.read_text(encoding="utf-8"))


def test_main_pages_expose_expected_ui_anchors():
    expectations = {
        "index.html": ["Assistant de configuration", "Diagnostic config", "Comparer les profils", "api-secret", "live-confirm", "custom-symbol", "Watchlist auto", "Observer seulement", "TIAUSDT", "PEPEUSDT"],
        "dashboard.html": ["Santé du système", "Notifications", "Décisions du bot", "Opportunités maintenant", "Rapport shadow", "Observation seule", "finally", "stable-list", "table-layout: fixed", "scrollbar-gutter: stable", "clientWidth", "halted_until"],
        "markets.html": ["Watchlist intelligente", "Futures USDT-M", "Utiliser la watchlist", "Auto 10", "escapeHtml", "limit=100"],
        "backtest.html": ["Replay historique", "Lancer le replay", "Tester la watchlist 10", "Comparer les presets", "Courbe equity", "TIAUSDT", "ORDIUSDT"],
        "performance.html": ["Historique & performance", "PnL total", "Derniers trades"],
        "live.html": ["Mode réel / VPS", "Checklist live", "Tunnel SSH recommandé", "Tâche runtime"],
    }
    for name, anchors in expectations.items():
        html = _read(name)
        for anchor in anchors:
            assert anchor in html
