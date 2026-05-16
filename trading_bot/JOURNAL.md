# Trading Bot — Journal de développement

## État actuel à retenir

Ce journal garde l'historique initial du projet. Pour reprendre le travail aujourd'hui, lire aussi `PROJECT_CONTEXT.md`, qui est la source la plus à jour.

État actuel du logiciel :

- Interface FastAPI sur `127.0.0.1:8000` par défaut.
- Pages : `/`, `/dashboard`, `/markets`, `/backtest`, `/performance`, `/live`.
- API principale : `/api/bot/start`, `/api/bot/stop`, `/api/bot/panic`, `/api/status`, `/api/runtime`, `/api/trades`, `/api/capital-history`, `/api/report`, `/api/backtest/run`, `/api/markets`, `/api/config/preflight`, `/api/config/compare-profiles`, `/api/configs`, `/api/telegram/config`, `/api/telegram/test`.
- Mode paper par défaut, mode live protégé par checklist serveur.
- Profil agressif refusé en live.
- Scanner Binance : Futures USDT-M compatible bot ; Spot et Futures COIN-M en observation uniquement.
- Telegram configurable depuis le dashboard.
- Protections ajoutées : panic button, drawdowns, black swan, health checks, anti-surtrade par heure/jour.
- Dashboard stabilisé au rafraîchissement : listes dynamiques bornées, tableaux à largeur fixe, graphique à largeur stable.
- Runtime stabilisé : reprise automatique après arrêt de sécurité temporaire, date de reprise visible, health check plus robuste.
- Vérification récente : `338 passed`.

## Architecture générale

```
trading_bot/
├── main.py                    # Lance uniquement uvicorn sur :8000
├── core/
│   ├── trading_bot.py         # Orchestrateur principal (boucles async)
│   ├── market_data.py         # WebSocket + REST Binance, calcul indicateurs
│   ├── market_intelligence.py # Scoring de signaux (confluence)
│   ├── risk_manager.py        # Kelly, circuit breakers, stops
│   ├── executor.py            # Ordres réels ou paper simulation
│   ├── constants.py           # Toutes les constantes numériques
│   └── types.py               # Dataclasses : Position, TradeResult, etc.
├── utils/
│   ├── db.py                  # aiosqlite : trades, paper_trades, events
│   ├── logger.py              # Logs structurés JSON
│   ├── rate_limiter.py        # Limite REST Binance (1200 req/min)
│   └── telegram.py            # Alertes Telegram (optionnel)
├── web/
│   ├── dashboard.py           # FastAPI : pages + API bot/config/report/markets
│   └── static/
│       ├── index.html         # Page de configuration (formulaire de démarrage)
│       ├── dashboard.html     # Dashboard temps réel (polling 5 s)
│       ├── markets.html       # Scanner marchés + watchlist
│       ├── backtest.html      # Replay historique
│       ├── performance.html   # Historique et performance
│       ├── live.html          # Aide mode réel / VPS
│       └── visual-refresh.css # Thème visuel commun
├── tests/                     # 338 tests
├── .env                       # Secrets locaux (jamais committé)
├── .env.example               # Template
├── requirements.txt
├── install.sh                 # Installateur Mac (venv + dépendances)
└── deploy.sh                  # Déploiement Ubuntu 24.04 + systemd
```

**Stack :** Python 3.12 · FastAPI · uvicorn · ccxt.pro · aiosqlite · aiohttp · numpy

---

## Flux de démarrage

```
python3 main.py
  └─► uvicorn :8000 (uniquement)
        └─► GET /           → page de configuration
        └─► POST /api/bot/start → asyncio.create_task(_run_bot(cfg))
              └─► TradingBot.start()
                    ├── _health_check_loop()   (60 s)
                    ├── _trading_loop()        (15 s)
                    └── _performance_report_loop()
        └─► GET /dashboard  → dashboard (polling /api/status toutes les 5 s)
        └─► POST /api/bot/stop → bot.stop() + task.cancel()
```

En mode **paper** : aucun appel authentifié Binance. Balance simulée configurable, 10 000 USDT par défaut.
En mode **live** : clés API saisies dans le formulaire, jamais stockées dans les profils sauvegardés.

---

## Ce qui a été construit (chronologie)

### Phase 1-2 — Architecture de base
- Structure complète des modules core (MarketData, RiskManager, Executor, TradingBot)
- Indicateurs techniques implémentés en numpy pur : BB, RSI, EMA-200, ATR, OBI, Volume ratio
- Calcul de signal par confluence de 7 critères minimum
- Sizing Kelly avec cap configurable

### Phase 3 — Risk Manager
- Kelly Criterion avec cap et multiplicateur cooldown
- Circuit breakers : horaire / journalier / hebdomadaire
- Stops : breakeven automatique, trailing stop, sortie funding adverse
- Portfolio heat max 6%, liquidation price estimée

### Phase 4 — Executor & DB
- Mode paper : simulation complète sans appel API authentifié
- Mode live : ordres MARKET + OCO (STOP_MARKET + TAKE_PROFIT_MARKET)
- SQLite via aiosqlite : tables `trades`, `paper_trades`, `events`, `performance_snapshots`
- Retry avec backoff exponentiel (3 tentatives)

### Phase 5 — Tests (TDD)
- Suite actuelle : 334 tests
- Tests unitaires : RiskManager, MarketData, Executor, MarketIntelligence, DB, Telegram
- Tests d'intégration : circuit breakers, persistance trades, boucles trading

### Phase 6 — Corrections fonctionnelles critiques

**Circuit breaker** : `check_circuit_breakers()` n'était pas appelé dans la boucle principale → ajouté avec déclenchement `_emergency_close_all`.

**Persistance des trades** : `save_trade()` utilisait le même INSERT pour `trades` et `paper_trades` (schémas différents) → deux INSERTs séparés.

**Telegram** : module `utils/telegram.py` créé avec `TelegramAlerter` (alertes position ouverte/fermée, circuit breaker, health check).

**Black Swan CB** : circuit breaker permanent ajouté (seuil 30% configurable via `BLACK_SWAN_DROP_PCT`). Vérifie deux conditions :
- Chute ≥ 30% entre deux ticks de 15 s (`_capital_last_tick`)
- Chute ≥ 30% vs capital début de journée
Résultat : `_halted_until = 9999-12-31` → redémarrage manuel obligatoire.

### Phase 7 — Interface web

**Dashboard FastAPI** avec pages initiales :
- `/` — formulaire de configuration (mode, paires, levier, drawdowns, Kelly, clés API si live)
- `/dashboard` — métriques temps réel (win rate, profit factor, Sharpe), positions ouvertes, 10 derniers trades, bouton stop

Pages ajoutées ensuite :
- `/markets` — scanner Binance multi-marchés et watchlist intelligente
- `/backtest` — replay historique
- `/performance` — rapport paper/live
- `/live` — aide VPS, checklist et commandes utiles

**API REST :**
- `POST /api/bot/start` — démarre le bot avec le config du formulaire
- `POST /api/bot/stop` — arrêt propre (bot.stop() + task.cancel())
- `POST /api/bot/panic` — ferme les positions puis stoppe le bot
- `GET /api/status` — état complet + métriques calculées depuis DB
- `GET /api/runtime` — diagnostic tâche asyncio, instance active et dernière erreur
- `GET /api/trades?limit=10&paper=true` — historique
- `GET /api/report` — rapport JSON/CSV
- `POST /api/backtest/run` — replay historique
- `GET /api/markets` — scanner marchés Binance
- `POST /api/config/preflight` — diagnostic configuration avant lancement
- `POST /api/config/compare-profiles` — comparaison Prudent / Équilibré / Agressif
- `GET|POST /api/telegram/config` et `POST /api/telegram/test` — configuration et test Telegram

### Phase 8 — Corrections démarrage paper mode

`fetch_open_positions()`, `fetch_open_orders()`, `get_balance()`, `cancel_all_orders()` appelaient l'exchange même en paper → guards `if self._mode == TradingMode.PAPER: return ...` ajoutés dans Executor.

Port changé de 8080 → **8000**.

`ta-lib-python` supprimé de requirements.txt (jamais importé, cause crash sur Mac sans la lib C).

### Phase 9 — Corrections warnings production

**OI_FETCH_FAILED** : `float(oi.get("openInterestValue", 0))` crashait quand la clé existait avec valeur `None`. Fix : vérification explicite `if raw_value is None: return`.

**LS_RATIO_FETCH_FAILED** : `exchange.fapiDataPublicGetGlobalLongShortAccountRatio` n'existe pas dans la version ccxt utilisée. Remplacé par appel `aiohttp` direct sur `https://fapi.binance.com/futures/data/globalLongShortAccountRatio` (endpoint public, pas de clé API).

---

## Règles de risque en production

| Paramètre | Défaut | Rôle |
|---|---|---|
| `LEVERAGE` | 5x | Levier ISOLATED MARGIN uniquement |
| `KELLY_CAP` | 25% | Cap du sizing Kelly |
| `MAX_DRAWDOWN_PCT_HOUR` | 5% | CB horaire → halt 24h |
| `MAX_DRAWDOWN_PCT_DAY` | 10% | CB journalier → halt jusqu'à minuit |
| `MAX_DRAWDOWN_PCT_WEEK` | 20% | CB hebdo → halt jusqu'au lundi |
| `BLACK_SWAN_DROP_PCT` | 30% | CB permanent → redémarrage manuel |
| `MAX_CONCURRENT_TRADES` | 3 | Positions simultanées max |
| `MAX_TRADES_PER_HOUR` | 4 | Anti-surtrade horaire |
| `MAX_TRADES_PER_DAY` | 12 | Anti-surtrade journalier |
| `PORTFOLIO_HEAT_MAX` | 6% | Risque total ouvert / capital |
| `CONSECUTIVE_LOSS_MAX` | 3 | Pertes consécutives → cooldown Kelly×0.5 |

---

## Variables d'environnement (.env)

Le dashboard est aujourd'hui la source principale de configuration au lancement.
Les clés Binance live sont saisies dans l'interface et ne sont pas sauvegardées dans les profils.
Le fichier `.env` sert surtout aux options serveur/dashboard et aux valeurs legacy.

```env
TRADING_MODE=paper          # paper | live
BINANCE_API_KEY=            # legacy, laisser vide en usage normal
BINANCE_SECRET=             # legacy, laisser vide en usage normal
SYMBOLS=BTCUSDT,ETHUSDT
LEVERAGE=5
MAX_CONCURRENT_TRADES=3
MAX_DRAWDOWN_PCT_HOUR=5
MAX_DRAWDOWN_PCT_DAY=10
MAX_DRAWDOWN_PCT_WEEK=20
KELLY_CAP=0.25
INITIAL_POSITION_FRACTION=0.10
MARGIN_UTIL_CAP=0.80
MAX_TRADES_PER_HOUR=4
MAX_TRADES_PER_DAY=12
PAPER_INITIAL_BALANCE_USDT=10000
PAPER_SLIPPAGE_BPS=0
BLACK_SWAN_DROP_PCT=0.30
MIN_VOLUME_24H_DEFAULT=100000000
DASHBOARD_PORT=8000
TELEGRAM_BOT_TOKEN=         # optionnel
TELEGRAM_CHAT_ID=           # optionnel
DASHBOARD_HOST=127.0.0.1
DASHBOARD_USERNAME=admin
DASHBOARD_PASSWORD=         # optionnel
```

---

## Lancer le bot (Mac)

```bash
# Installation (une seule fois)
bash install.sh

# Démarrage
source .venv/bin/activate
python3 main.py
# → http://127.0.0.1:8000
```

## Déployer sur VPS Ubuntu

```bash
# Uploader le projet dans /opt/trading_bot/
bash deploy.sh
# Depuis votre ordinateur :
# ssh -L 8000:127.0.0.1:8000 root@IP_DU_VPS
# Puis ouvrir http://127.0.0.1:8000
# Logs : journalctl -u trading_bot -f
```

---

## Invariants à ne jamais briser

- Toujours MARK PRICE (jamais Last Price) pour stops/TP/PnL
- ISOLATED MARGIN uniquement, jamais Cross Margin
- Aucun secret dans le code Python
- Clés Binance jamais stockées dans les profils sauvegardés
- En paper mode : zéro appel authentifié Binance
- Nouveau code : viser des fonctions < 50 lignes, complexité cyclomatique max 10
