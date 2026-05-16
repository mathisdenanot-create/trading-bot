# Trading Bot - Contexte projet et historique des modifications

Derniere mise a jour : 2026-05-08

Ce document sert de memoire de travail pour reprendre le projet avec Codex, Claude Code ou un autre assistant sans perdre le contexte. Il recapitule les regles fixees, l'architecture actuelle, les modifications appliquees pendant cette session, les raisons des choix, les validations effectuees et les points de vigilance.

## Objectif du logiciel

Le projet est un bot de trading Binance Futures USDT-M avec interface web.

Objectif utilisateur :

- Pouvoir utiliser le bot reellement avec un petit capital, typiquement quelques centaines d'euros.
- Eviter des trades minuscules en simulation et en reel.
- Garder une interface simple pour non-initie, tout en conservant des reglages avances pour utilisateurs plus experimentes.
- Avoir un dashboard comprehensible, rassurant, oriente decision.
- Pouvoir tester une configuration avant de passer en reel.
- Recevoir des notifications Telegram.
- Pouvoir deployer sur VPS proprement.

Le bot doit rester prudent par defaut : simulation par defaut, confirmation forte avant live, limites de risque, panic button, protections de drawdown.

## Regles fondamentales fixees

### Trading et risque

- Le bot utilise Binance Futures USDT-M.
- Les 10 marches par defaut sont BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT, DOGEUSDT, ADAUSDT, LINKUSDT, AVAXUSDT et LTCUSDT.
- L'assistant propose une grande liste de futures USDT-M populaires, et permet d'ajouter manuellement un symbole USDT-M.
- Le scanner peut produire une watchlist automatique de 10 marches.
- Le dashboard expose une vue "Opportunites maintenant", le regime marche, la charge API et le statut shadow paper.
- Le shadow paper live est persiste dans `shadow_trades` et consultable via `/api/shadow-report`.
- Les alertes shadow signalent une sous-performance live importante vs simulation.
- Ajout du mode observation-only, des recommandations de reglages, de l'analyse par marche et du backtest comparatif des presets.
- Le backtest peut comparer la watchlist de 10 marches.
- Les limites de risque incluent maintenant des stops journaliers/hebdomadaires en USDT et un cooldown par marche apres pertes repetees.
- Le mode `paper` est le mode par defaut.
- Le mode `live` doit etre protege et volontaire.
- Le levier est configurable, mais limite par l'interface et le backend.
- Le profil agressif est bloque en live.
- En live, la marge de base par trade est limitee a 10% maximum pour commencer.
- Les drawdowns doivent respecter l'ordre : horaire < journalier < hebdomadaire.
- Les positions simultanees sont limitees par `MAX_CONCURRENT_TRADES`.
- Le sizing initial ne doit plus etre bloque par une fraction Kelly trop faible quand il n'y a pas encore d'historique de trades.
- Pour les petits capitaux, la taille initiale de position utilise `INITIAL_POSITION_FRACTION`.
- Cette taille initiale reste plafonnee par `KELLY_CAP`.
- Les stops sont bases sur ATR.
- Le bot doit mettre a jour les stops reels quand le trailing ou breakeven change.
- Le panic button doit fermer toutes les positions puis arreter le bot.
- Apres une fermeture complete, les ordres restants doivent etre annules.
- Apres une fermeture partielle, la quantite restante et le stop doivent etre synchronises.

### Interface utilisateur

- L'interface doit etre comprensible par un utilisateur non expert.
- Il doit exister une logique Simple / Avance.
- L'utilisateur doit pouvoir choisir un preset de risque :
  - Prudent
  - Equilibre
  - Agressif
- L'interface doit expliquer les notions importantes avec des libelles courts.
- Le dashboard doit dire clairement :
  - si le bot est actif, en simulation, en reel, arrete ou en erreur,
  - ce que le bot fait maintenant,
  - pourquoi il n'a pas trade,
  - l'etat de sante du systeme.
- Le design doit etre plus joli, plus clair et moins "terminal sombre".
- Les pages principales doivent partager une meme identite visuelle.

### Securite

- Le dashboard ecoute par defaut sur `0.0.0.0` pour etre accessible depuis le reseau.
- Login dashboard par defaut : `admin` / `admin`.
- Le login peut etre surcharge via `DASHBOARD_USERNAME` et `DASHBOARD_PASSWORD`.
- Les cles Binance live ne doivent pas etre stockees dans les profils sauvegardes.
- Les cles Binance saisies pour le live doivent etre limitees, sans retrait, idealement whitelist IP.
- Telegram peut etre configure depuis le dashboard.
- Si un token Telegram apparait dans une capture ou un partage, il doit etre regenere via BotFather.

## Architecture actuelle

### Entree principale

- `main.py`
  - Charge `.env`.
  - Lance FastAPI via uvicorn.
  - Host par defaut : `0.0.0.0`.
  - Port par defaut : `8000`.

### Core trading

- `core/trading_bot.py`
  - Orchestrateur principal.
  - Boucle de trading.
  - Boucle health check.
  - Boucle rapport quotidien.
  - Gestion positions ouvertes.
  - Fermeture et persistance des trades.
  - Panic stop.

- `core/risk_manager.py`
  - Kelly sizing.
  - Fraction initiale de position.
  - Drawdowns horaire, journalier, hebdomadaire.
  - Black swan circuit breaker.
  - Breakeven, trailing stop, time exit.
  - Verification liquidation vs stop.
  - Portfolio heat.

- `core/executor.py`
  - Execution live et paper.
  - Placement ordre market.
  - Placement stop / take profit.
  - Annulation d'ordres.
  - Balance paper interne.
  - Slippage paper.

- `core/market_data.py`
  - Bougies 15m et 4h.
  - Order book.
  - Mark price.
  - Funding rate.
  - Volume 24h.
  - Open interest.
  - Ratio long/short public Binance.
  - Indicateurs : Bollinger Bands, RSI, EMA, ATR, ATR ratio, OBI, structure marche.

- `core/market_intelligence.py`
  - Filtres bloquants.
  - Scoring de confluence.
  - Evaluation long / short.
  - Raisons de non-trade.

- `core/backtester.py`
  - Replay historique sur bougies publiques Binance.
  - Simule les signaux, entrees, sorties, frais, slippage, equity curve.
  - Sert a tester une configuration avant usage live.

- `core/types.py`
  - Dataclasses et enums : `Position`, `TradeResult`, `RiskParameters`, `OHLCV`, etc.

- `core/constants.py`
  - Constantes de strategie, frais, stops, circuit breakers, paper trading, health checks.

### Persistance et utilitaires

- `utils/db.py`
  - SQLite via `aiosqlite`.
  - Tables :
    - `trades`
    - `paper_trades`
    - `performance_snapshots`
    - `events`
    - `settings`
    - `capital_snapshots`

- `utils/telegram.py`
  - `TelegramAlerter`.
  - Alertes :
    - position ouverte,
    - position fermee,
    - circuit breaker,
    - health check,
    - rapport journalier.

- `utils/logger.py`
  - Logs JSON structures.

- `utils/rate_limiter.py`
  - Token bucket pour limiter les appels REST Binance.

### Web

- `web/dashboard.py`
  - Application FastAPI.
  - Pages :
    - `/`
    - `/dashboard`
    - `/backtest`
    - `/markets`
    - `/performance`
    - `/live`
  - API :
    - `POST /api/bot/start`
    - `POST /api/bot/stop`
    - `POST /api/bot/panic`
    - `GET /api/status`
    - `GET /api/runtime`
    - `GET /api/trades`
    - `GET /api/capital-history`
    - `GET /api/report`
    - `POST /api/backtest/run`
    - `GET /api/markets`
    - `POST /api/config/preflight`
    - `POST /api/config/compare-profiles`
    - `GET /api/configs`
    - `POST /api/configs`
    - `DELETE /api/configs/{name}`
    - `GET /api/telegram/config`
    - `POST /api/telegram/config`
    - `POST /api/telegram/test`

- `web/static/index.html`
  - Assistant de configuration.
  - Mode simulation/reel.
  - Presets de risque.
  - Capital paper.
  - Slippage paper.
  - Reglages avances.
  - Configurations sauvegardees.
  - Checklist live.

- `web/static/dashboard.html`
  - Vue d'ensemble.
  - Statut central.
  - PnL jour/session.
  - Positions ouvertes.
  - Raisons de non-trade.
  - Activite recente.
  - Health panel.
  - Trades.
  - Telegram.
  - Export report.
  - Panic button.

- `web/static/backtest.html`
  - Page replay historique.
  - Symbol, timeframe, nombre de bougies.
  - Capital, levier, marge par trade, slippage.
  - Resultats, equity curve, trades simules.

- `web/static/markets.html`
  - Scanner Binance multi-marches.
  - Futures USDT-M compatibles bot.
  - Spot et Futures COIN-M en observation uniquement.
  - Watchlist intelligente.

- `web/static/performance.html`
  - Historique et performance paper/live.
  - PnL total, win rate, profit factor, drawdown, exports.

- `web/static/live.html`
  - Aide mode reel / VPS.
  - Checklist live, statut courant, tunnel SSH, commandes systemd.

- `web/static/visual-refresh.css`
  - Theme visuel commun clair/premium.
  - Cartes, boutons, badges, tabs, tableaux, metriques.

## Modifications importantes appliquees pendant cette session

### 1. Correction du sizing et des trades minuscules

Probleme observe :

- Les trades etaient seulement de quelques centimes.
- Le sizing initial reposait trop fortement sur une logique Kelly sans historique, ce qui produisait des tailles trop faibles.
- L'exposition effective n'etait pas assez claire pour petit capital.

Corrections :

- Ajout de `INITIAL_POSITION_FRACTION`.
- `RiskManager.compute_kelly_fraction()` utilise maintenant cette fraction quand :
  - il n'y a aucun historique,
  - il n'y a pas encore de distribution wins/losses exploitable.
- La fraction est plafonnee par `KELLY_CAP`.
- L'interface expose "Taille de base par trade (%)".
- Les presets reglent cette fraction :
  - prudent : 5%
  - equilibre : 10%
  - agressif : 20%

Fichiers touches :

- `core/risk_manager.py`
- `core/constants.py`
- `web/dashboard.py`
- `web/static/index.html`
- tests associes.

### 2. Correction de la quantite avec levier

Probleme :

- La quantite live/paper devait tenir compte de la marge et du levier de facon coherente.

Correction :

- La quantite utilise :
  `(position_size_usdt * leverage) / price`

Fichiers touches :

- `core/executor.py`
- `core/backtester.py`

### 3. Slippage paper et capital paper

Ajouts :

- Balance paper interne dans `Executor`.
- `apply_paper_trade_result()` met a jour la balance paper apres fermeture.
- Slippage paper adverse configurable via `PAPER_SLIPPAGE_BPS`.
- Prix d'entree/sortie paper modifies selon le sens long/short.
- Equity paper = balance wallet paper + PnL latent.

Fichiers touches :

- `core/executor.py`
- `core/trading_bot.py`
- `web/dashboard.py`
- `web/static/index.html`
- tests.

### 4. Gestion stops, partial exits et fermeture propre

Corrections :

- Quand le risk manager remonte un stop, `TradingBot` appelle `executor.update_stop_loss`.
- Si l'update stop echoue, l'ancien stop est restaure localement.
- Les partial exits ne modifient la quantite locale que si la fermeture a reussi.
- Apres partial exit, le stop est resynchronise pour la quantite restante.
- Apres fermeture complete, tous les ordres restants sont annules.
- `panic_stop()` ferme tout puis arrete le bot.

Fichiers touches :

- `core/trading_bot.py`
- `core/executor.py`

### 5. Dashboard oriente decision

Ajouts :

- Statut central :
  - simulation,
  - reel,
  - actif,
  - arrete,
  - arret de securite.
- Phrase lisible expliquant l'etat.
- Prochaine action.
- Equity, PnL jour, PnL session, positions ouvertes.
- Bloc "Pourquoi le bot n'a pas trade".
- Journal d'activite humain.
- Health panel simplifie :
  - donnees marche,
  - connexion exchange,
  - protection risque,
  - Telegram.
- Export JSON/CSV.
- Panic button.

Fichiers touches :

- `web/static/dashboard.html`
- `web/dashboard.py`
- `core/trading_bot.py`

### 6. Interface Simple / Avance et presets

Ajouts :

- Page configuration transformee en assistant simple.
- Mode Simulation/Reel.
- Presets :
  - Prudent,
  - Equilibre,
  - Agressif.
- Reglages avances masques par defaut.
- Resume avant lancement.
- Checklist live.
- Confirmation `LIVE` avant mode reel cote interface.
- Bloc API uniquement visible en live.

Fichiers touches :

- `web/static/index.html`
- `web/dashboard.py`

### 7. Protections live cote backend

Ajouts :

- Validation serveur avec `_validate_start_config`.
- Refuse :
  - mode invalide,
  - aucun symbole,
  - levier hors limites,
  - positions max hors limites,
  - drawdowns incoherents,
  - marge par trade hors limites,
  - Kelly cap hors limites,
  - profil agressif en live,
  - marge par trade > 10% en live.
- Normalisation symboles via `_normalize_symbols`.

Fichier touche :

- `web/dashboard.py`

### 8. Backtest / Replay historique

Ajouts :

- Nouveau moteur `core/backtester.py`.
- Endpoint `/api/backtest/run`.
- Fetch des bougies publiques Binance via `ccxt.async_support`.
- Page `/backtest`.
- Parametres :
  - symbol,
  - timeframe,
  - nombre de bougies,
  - capital,
  - levier,
  - marge par trade,
  - slippage.
- Resultats :
  - capital final,
  - PnL total,
  - nombre de trades,
  - win rate,
  - max drawdown,
  - equity curve,
  - trades simules.
- Fallback lisible si les bougies publiques ne peuvent pas etre recuperees.
- Correction ulterieure : equity curve inclut maintenant le PnL latent pendant position ouverte et le capital apres fermeture.

Fichiers touches :

- `core/backtester.py`
- `web/dashboard.py`
- `web/static/backtest.html`
- tests.

### 9. Configurations sauvegardees

Ajouts :

- Sauvegarde de profils dans la table `settings`.
- API :
  - `GET /api/configs`
  - `POST /api/configs`
  - `DELETE /api/configs/{name}`
- Interface :
  - nom de config,
  - sauvegarder,
  - charger,
  - supprimer.
- Correction ulterieure :
  - echappement HTML des noms,
  - suppression des gros JSON inline fragiles,
  - utilisation d'indices locaux pour charger/supprimer.

Fichiers touches :

- `web/dashboard.py`
- `web/static/index.html`
- `utils/db.py`

### 10. Telegram configurable dans l'interface

Ajouts :

- Stockage token/chat ID dans `settings`.
- Hot reload de `TelegramAlerter`.
- Bouton "Tester".
- Toggles d'alertes :
  - ouverture position,
  - fermeture position,
  - arret de securite,
  - probleme systeme,
  - rapport journalier.
- Defaults centralises dans `utils/telegram.py`.

Fichiers touches :

- `utils/telegram.py`
- `web/dashboard.py`
- `web/static/dashboard.html`
- tests.

Procedure utilisateur :

1. Creer un bot via `@BotFather`.
2. Recuperer le token.
3. Ouvrir la conversation Telegram avec le bot, envoyer `/start`, puis `test`.
4. Appeler :
   `https://api.telegram.org/botTOKEN/getUpdates`
5. Recuperer `chat.id`.
6. Mettre token + chat ID dans le dashboard.
7. Sauvegarder puis tester.

Important :

- Ne pas confondre le username du bot avec le token.
- L'URL Telegram API attend le token apres `/bot`, pas le username.
- Si un token apparait dans une capture, le regenerer via BotFather.

### 11. Theme visuel plus joli

Ajouts :

- Fichier `web/static/visual-refresh.css`.
- Theme clair plus moderne.
- Cartes plus lisibles.
- Boutons plus nets.
- Badges, tabs, metriques, panels harmonises.
- Application aux trois pages :
  - `index.html`
  - `dashboard.html`
  - `backtest.html`

Fichiers touches :

- `web/static/visual-refresh.css`
- `web/static/index.html`
- `web/static/dashboard.html`
- `web/static/backtest.html`

### 12. Securite dashboard et deploy VPS

Corrections et recommandations :

- `main.py` utilise `DASHBOARD_HOST=0.0.0.0` par defaut.
- `deploy.sh` definit aussi `DASHBOARD_HOST=0.0.0.0`.
- Login dashboard par defaut : `admin` / `admin`.
- Ouvrir : `http://IP_DU_SERVEUR:8000`.

### 13. Correction de `/api/trades`

Probleme trouve pendant relecture :

- La route `/api/trades` retournait `[]` si `_db` etait absent, mais le code utile qui lisait la base quand `_db` existait etait devenu inatteignable apres un `return` mal place dans une autre route.

Correction :

- Route reorganisee :
  - si `_db is None`, retourne `[]`,
  - sinon lit `fetch_recent_trades`.
- Test ajoute.

Fichiers touches :

- `web/dashboard.py`
- `tests/test_telegram_config.py`

### 14. Correction annulation ordre live

Probleme :

- `cancel_order(order_id)` etait appele sans symbole.
- Selon Binance/ccxt, le symbole peut etre requis.
- L'erreur etait silencieusement ignoree.

Correction :

- `cancel_order(order_id, symbol)`.
- Log warning en cas d'echec.

Fichier touche :

- `core/executor.py`

## Tests et validations effectues a cette etape historique

Etat apres ces corrections intermediaires :

- Suite complete :
  - `303 passed`
- Compilation Python :
  - OK via `python3 -m compileall`
- Parsing HTML :
  - `index.html ok`
  - `dashboard.html ok`
  - `backtest.html ok`
- Verification locale routes :
  - `/`
  - `/dashboard`
  - `/backtest`
  - `/api/status`
  - `/api/trades`
  - rejet backend du profil live agressif.

## Points de vigilance restants

### Replay historique

Le replay est utile pour tester une configuration, mais reste une approximation :

- Pas d'historique order book.
- Pas de vraie simulation de latence.
- Pas de funding historique complet.
- Pas d'impact marche reel.
- Signal microstructure neutralise avec un credit neutre dans `core/backtester.py`.

Il ne doit pas etre vendu comme une garantie de performance.

### Live Binance

Le mode live n'a pas ete teste avec de vraies cles dans cet environnement.

Avant live :

- Cles API sans retrait.
- IP whitelist si possible.
- Futures USDT-M active.
- Demarrer en paper.
- Tester Telegram.
- Commencer avec preset prudent ou equilibre.
- Eviter agressif en reel.
- Surveiller les premiers trades.

### Dashboard public

- `DASHBOARD_HOST=0.0.0.0`
- Login par defaut : `admin` / `admin`
- Firewall ouvert uniquement sur le port voulu.
- Idealement reverse proxy HTTPS si le service est expose sur Internet.

### Journal de developpement

`JOURNAL.md` existe deja mais il est partiellement date :

- Il mentionne un ancien nombre de tests.
- Il ne liste pas toutes les nouvelles pages et ameliorations UX.
- Ce fichier `PROJECT_CONTEXT.md` doit etre considere comme le contexte le plus a jour.

## Fichiers principaux modifies pendant la session

- `main.py`
- `deploy.sh`
- `core/constants.py`
- `core/types.py`
- `core/risk_manager.py`
- `core/executor.py`
- `core/trading_bot.py`
- `core/backtester.py`
- `web/dashboard.py`
- `web/static/index.html`
- `web/static/dashboard.html`
- `web/static/backtest.html`
- `web/static/visual-refresh.css`
- `utils/db.py`
- `utils/telegram.py`
- `tests/test_backtester.py`
- `tests/test_executor.py`
- `tests/test_risk_manager.py`
- `tests/test_pnl_session.py`
- `tests/test_telegram_config.py`

## Etat fonctionnel actuel

Le projet dispose maintenant de :

- Configuration simple.
- Assistant de configuration en 4 etapes.
- Reglages avances.
- Presets de risque.
- Mode simulation.
- Mode live protege.
- Checklist live validee cote frontend et backend.
- Paper balance configurable.
- Capital reel prevu configurable pour les estimations UI.
- Slippage paper.
- Sizing adapte petit capital.
- Dashboard clair.
- Journal d'activite.
- Notifications typées info / warning / danger / profit.
- Raisons de non-trade.
- Health panel.
- Notifications dashboard sur problemes de sante systeme.
- Panic button.
- Export rapports.
- Rapports exportes enrichis avec resume de performance.
- Configurations sauvegardees.
- Configurations sauvegardees avec resume lisible.
- Backtest / replay historique.
- Pre-test de configuration depuis l'ecran de demarrage.
- Diagnostic de configuration avant lancement.
- Telegram configurable depuis le dashboard.
- Rapport journalier Telegram enrichi.
- Panneau "Decisions du bot" dans le dashboard.
- Scanner de marches Binance avec distinction Futures USDT-M / Spot / COIN-M.
- Theme visuel commun.
- Protections backend supplementaires.
- Tests automatises complets.

## Ajouts recents du 2026-05-08

### Decisions du bot

Le dashboard affiche maintenant un panneau `Decisions du bot`.

Objectif :

- montrer les decisions internes en langage humain,
- expliquer si le bot attend, bloque un trade, valide un signal ou gere une position,
- eviter l'impression que le bot "ne fait rien".

Implementation :

- `web/dashboard.py`
  - ajout de `_state["decisions"]`,
  - ajout de `add_decision(symbol, kind, message, payload=None)`,
  - deduplication des decisions identiques repetees en moins de 60 secondes avec compteur `count`,
  - reset des decisions au demarrage du bot.
- `core/trading_bot.py`
  - appels a `add_decision()` pendant :
    - position deja ouverte,
    - entree bloquee par risk manager,
    - filtre de marche bloquant,
    - signal valide,
    - signal insuffisant,
    - stop ajuste,
    - sortie partielle,
    - sortie demandee.
- `web/static/dashboard.html`
  - nouveau panneau visuel,
  - affichage jusqu'a 12 decisions recentes,
  - styles par nature de decision : signal, manage, filter, blocked, wait, risk, exit.
- `tests/test_telegram_config.py`
  - test de deduplication des decisions repetees.

### Marches Binance

La page `Marches` distingue maintenant les familles Binance :

- Futures USDT-M : compatible avec le bot actuel.
- Spot : consultation uniquement.
- Futures COIN-M : consultation uniquement.

Important :

- Le moteur de trading actuel utilise `binanceusdm` et trade des futures USDT-M.
- Le Spot et le COIN-M sont visibles pour analyse, mais non selectionnables pour lancer le bot.
- L'interface indique clairement `Compatible bot` ou `Observation`.

Implementation :

- `web/dashboard.py`
  - ajout de `_market_type_meta(market_type)`,
  - extension de `_fetch_public_markets(profile, limit, market_type)`,
  - ajout du champ `bot_compatible`,
  - ajout de `market_label` et `compatibility_note`,
  - route `/api/markets` enrichie avec `market_type`.
- `web/static/markets.html`
  - onglets `Futures USDT-M`, `Spot`, `COIN-M`,
  - bouton `Utiliser la selection` desactive hors USDT-M,
  - cartes de marche avec type, risque, compatibilite et raison.
- `tests/test_telegram_config.py`
  - test du fallback marche,
  - test du comportement Spot en observation uniquement.

### Pre-test avant lancement

L'ecran de configuration contient maintenant un bloc `Pre-test conseille`.

Objectif :

- tester rapidement une configuration avant de lancer le bot,
- afficher un retour comprehensible sans aller sur la page backtest,
- encourager le test avant le mode reel.

Implementation :

- `web/static/index.html`
  - nouveau bloc dans le resume avant demarrage,
  - bouton `Tester cette config`,
  - appel `/api/backtest/run` avec :
    - premiere paire selectionnee,
    - capital,
    - levier,
    - taille de base,
    - slippage,
  - affichage marche teste, nombre de trades, PnL estime, drawdown max,
  - affichage des warnings si l'historique public n'est pas disponible.

### Assistant de configuration

L'ecran de demarrage `web/static/index.html` est maintenant structure en parcours guide.

Etapes :

1. Mode : simulation ou reel.
2. Risque : preset, capital, slippage et reglages avances.
3. Marches : paires a suivre.
4. Verification : sauvegarde, pre-test et demarrage.

Details :

- Le resume reste visible a droite pendant tout le parcours.
- Le bouton `Demarrer` et le bloc `Pre-test conseille` ne sont affiches qu'a l'etape finale.
- Le mode reel conserve la checklist live, les champs API et la confirmation `LIVE`.
- Les reglages avances restent disponibles mais seulement dans l'etape Risque.
- Correction visuelle : la colonne de configuration ne s'etire plus inutilement face au resume sticky.

### Notifications typees

Le dashboard distingue maintenant :

- `Activite recente` : timeline lisible des evenements.
- `Notifications` : evenements importants a ne pas rater.

Niveaux disponibles :

- `info`
- `warning`
- `danger`
- `profit`

Implementation :

- `web/dashboard.py`
  - ajout de `_state["notifications"]`,
  - ajout de `add_notification(level, title, message, payload=None)`,
  - normalisation des niveaux inconnus vers `info`,
  - reset au demarrage du bot,
  - notification au demarrage, a l'arret et au panic stop.
- `core/trading_bot.py`
  - notifications a l'ouverture de position,
  - notifications a la fermeture de position,
  - `profit` si PnL net positif ou nul,
  - `warning` si PnL net negatif,
  - `danger` en fermeture d'urgence.
- `web/static/dashboard.html`
  - nouveau panneau `Notifications`,
  - affichage des 6 dernieres notifications importantes,
  - bordure coloree selon le niveau.
- `tests/test_telegram_config.py`
  - test du stockage et de la normalisation des notifications.

Snapshot historique de cette etape : `308 passed`

### Capital reel prevu

L'ecran de demarrage a maintenant un champ `Capital reel prevu`.

Objectif :

- permettre a l'utilisateur qui veut trader avec quelques centaines d'euros de voir des estimations coherentes,
- eviter les calculs implicites bases sur une valeur cachee,
- rendre le pre-test plus proche du budget reel envisage.

Details :

- En mode simulation, l'interface affiche `Capital de simulation`.
- En mode reel, l'interface affiche `Capital reel prevu`.
- Le champ sert aux calculs UI :
  - exposition estimee,
  - perte stop estimee,
  - pre-test de configuration.
- Le moteur live continue d'utiliser le solde reel recupere depuis Binance au moment de trader.

### Rapports exportes enrichis

Les exports `/api/report` contiennent maintenant un bloc `summary`.

Metriques ajoutees :

- PnL net total.
- PnL moyen par trade.
- Meilleur trade.
- Pire trade.
- Drawdown net maximum calcule sur la sequence de trades.
- Duree moyenne de position.
- Nombre de trades gagnants, perdants et plats.
- Rappel des metriques existantes : win rate, profit factor, sharpe.

Details :

- JSON : bloc `summary` ajoute.
- CSV : metriques ajoutees en haut du fichier avant la liste des trades.
- Tests ajoutes dans `tests/test_telegram_config.py`.

Snapshot historique de cette etape : `310 passed`

### Rapport journalier Telegram enrichi

Le rapport journalier Telegram ne se limite plus au nombre de trades.

Contenu :

- Nombre de trades clotures.
- PnL net total de la journee/selection de trades recents.
- Win rate si calculable.

Implementation :

- `utils/telegram.py`
  - `alert_daily_report()` accepte maintenant `total_pnl` et `win_rate` en parametres optionnels.
- `core/trading_bot.py`
  - `_emit_daily_report()` calcule les PnL, le win rate et appelle Telegram.
- `tests/test_telegram.py`
  - test du contenu enrichi.
- `tests/test_coverage_boost.py`
  - verification que le rapport quotidien declenche bien l'envoi Telegram.

Snapshot historique de cette etape : `311 passed`

### Checklist live confirmee cote serveur

La checklist live n'est plus seulement une validation frontend.

Implementation :

- `web/static/index.html`
  - ajout de `liveChecklistReady()`,
  - envoi de `live_readiness_confirmed` dans le payload `/api/bot/start`.
- `web/dashboard.py`
  - `BotStartConfig` contient `live_readiness_confirmed`,
  - `_validate_start_config()` refuse le mode live si la checklist n'est pas confirmee.
- `tests/test_telegram_config.py`
  - test du rejet backend en live sans confirmation checklist.

Snapshot historique de cette etape : `312 passed`

### Configurations sauvegardees plus lisibles

Les configurations sauvegardees dans l'assistant ne montrent plus seulement un nom.

Affichage ajoute :

- mode : Simulation ou Reel,
- profil : Prudent, Equilibre, Agressif ou Personnalise,
- marches selectionnes,
- capital concerne.

Implementation :

- `web/static/index.html`
  - ajout de `savedConfigSummary(cfg)`,
  - affichage d'une ligne descriptive sous le nom de chaque configuration.

Snapshot historique de cette etape : `312 passed`

### Notifications de sante systeme

Le health check ne se contente plus de mettre le panneau sante a jour.

Comportement :

- Si donnees marche, connexion, balance ou marge sont problematiques, une notification `warning` est ajoutee au dashboard.
- Les notifications identiques sont dedupliquees pendant 5 minutes avec un compteur `count`.
- L'interface affiche `repete X fois` pour eviter le bruit visuel.

Implementation :

- `core/trading_bot.py`
  - `_health_check_loop()` appelle `add_notification()` quand `status.healthy` est faux.
- `web/dashboard.py`
  - `add_notification()` deduplique les notifications identiques recentes.
- `web/static/dashboard.html`
  - affichage du compteur de repetition.
- `tests/test_capital_curve.py`
  - test du health check qui ajoute une notification.
- `tests/test_telegram_config.py`
  - test de deduplication notification.

Snapshot historique de cette etape : `314 passed`

### Diagnostic de configuration avant lancement

L'assistant de configuration contient maintenant un diagnostic serveur.

Objectif :

- detecter les configurations qui produisent des trades minuscules,
- afficher l'exposition estimee avant lancement,
- prevenir l'utilisateur si le profil est trop agressif ou trop fragile,
- rendre le lancement plus comprehensible pour un petit capital reel.

Implementation :

- `web/dashboard.py`
  - ajout du champ `planned_live_capital` dans `BotStartConfig`,
  - ajout de `_config_preflight(cfg, telegram_configured=False)`,
  - ajout de l'endpoint `POST /api/config/preflight`.
- `web/static/index.html`
  - nouveau bloc `Diagnostic config`,
  - bouton `Analyser le risque`,
  - affichage marge/trade, exposition/trade, perte stop approximative et nombre de marches,
  - affichage de warnings lisibles.
- `tests/test_telegram_config.py`
  - test d'une exposition trop faible,
  - test d'une configuration paper progressive acceptee.

### Ajouts produit finaux

Les ajouts suivants ont ete faits apres le diagnostic de configuration.

#### Protection anti-surtrade

- Ajout de `MAX_TRADES_PER_HOUR` et `MAX_TRADES_PER_DAY` dans `core/constants.py`.
- `RiskManager` conserve un historique en memoire des ouvertures recentes.
- `RiskManager.is_entry_allowed()` bloque si le nombre de trades par heure ou par jour est depasse.
- `TradingBot._open_new_position()` appelle `record_position_opened()` apres ouverture reussie.
- Ces limites peuvent etre surchargees via `.env` meme quand le bot est lance depuis le dashboard.
- Tests ajoutes dans `tests/test_risk_manager.py`.

#### Page historique / performance

- Nouvelle page `/performance`.
- Fichier `web/static/performance.html`.
- Affiche PnL total, win rate, profit factor, meilleur/pire trade, drawdown net, duree moyenne.
- Permet de basculer Paper / Live.
- Permet export JSON / CSV.

#### Watchlist intelligente

- `web/dashboard.py`
  - ajout de `_build_watchlist(markets, profile)`.
  - `/api/markets` renvoie maintenant `watchlist`.
- `web/static/markets.html`
  - bloc `Watchlist intelligente`.
  - bouton `Utiliser la watchlist`.
  - selection automatique selon le profil.

#### Page Mode reel / VPS

- Nouvelle page `/live`.
- Fichier `web/static/live.html`.
- Affiche statut courant, checklist live, tunnel SSH et commandes systemctl/journalctl.

#### Alertes Telegram enrichies

- `utils/telegram.py`
  - `alert_position_opened()` accepte marge, exposition et levier.
- `core/trading_bot.py`
  - transmet ces informations depuis `risk_params`.
- Les alertes d'ouverture sont plus utiles pour comprendre la taille du trade.

#### Pourquoi une position a ete ouverte

- `core/trading_bot.py`
  - ajoute une decision `entry` apres ouverture reussie.
  - payload : entry, ATR, marge, exposition, levier, SL, TP.
- `web/static/dashboard.html`
  - affiche les details dans `Decisions du bot`.

#### Comparaison multi-profils

- `web/dashboard.py`
  - endpoint `POST /api/config/compare-profiles`.
  - helper `_compare_profiles(capital)`.
- `web/static/index.html`
  - bloc `Comparer les profils`.
  - compare Prudent / Equilibre / Agressif sur le capital courant.

#### Tests visuels legers

- Nouveau fichier `tests/test_static_pages.py`.
- Verifie que toutes les pages HTML sont parsees correctement.
- Verifie les ancres UI essentielles :
  - assistant,
  - dashboard,
  - marches,
  - backtest,
  - performance,
  - live.

#### README

- Nouveau `README.md` a la racine.
- Resume demarrage, pages, mode reel, petit capital, VPS et documents de reprise.

#### Correction coherence configuration cachee

- `web/dashboard.py`
  - ajoute `_env_float()` et `_env_int()`.
  - transmet au moteur les surcharges `.env` suivantes :
    - `MIN_VOLUME_24H_BTCUSDT`,
    - `MIN_VOLUME_24H_ETHUSDT`,
    - `MAX_TRADES_PER_HOUR`,
    - `MAX_TRADES_PER_DAY`,
    - `BLACK_SWAN_DROP_PCT`.
- `.env.example`
  - documente `MAX_TRADES_PER_HOUR` et `MAX_TRADES_PER_DAY`.
- `tests/test_telegram_config.py`
  - verifie la lecture des surcharges numeriques et le fallback en cas de valeur invalide.

#### Correction securite profils sauvegardes

- Probleme trouve : l'interface pouvait envoyer `api_key` et `api_secret` dans une configuration sauvegardee, alors que la regle projet dit que les cles Binance live ne doivent pas etre stockees dans les profils.
- `web/dashboard.py`
  - ajoute `_sanitize_saved_config()`.
  - retire toujours `api_key` et `api_secret` avant stockage.
  - nettoie aussi les anciens profils au chargement.
- `web/static/index.html`
  - retire `api_key` et `api_secret` avant l'appel `/api/configs`.
- `tests/test_telegram_config.py`
  - ajoute un test qui verifie qu'un profil live sauvegarde ne conserve jamais les secrets.

#### Correction statut Telegram dashboard

- Probleme trouve : `/api/status` affichait `telegram_configured=false` quand le bot etait arrete, meme si token et chat ID etaient sauvegardes en base.
- `web/dashboard.py`
  - `/api/status` regarde maintenant aussi les settings Telegram sauvegardes.
- `tests/test_telegram_config.py`
  - ajoute un test sur le statut Telegram quand le bot est arrete.

#### Renforcement live et dashboard public

- Probleme trouve : la confirmation texte `LIVE` etait verifiee par l'interface, mais pas par le serveur.
- `web/dashboard.py`
  - `BotStartConfig` contient maintenant `live_confirmation`.
  - `_validate_start_config()` refuse le live si la confirmation texte n'est pas exactement `LIVE`.
- `web/static/index.html`
  - envoie `live_confirmation` au lancement.
  - ne sauvegarde pas cette confirmation dans les profils.
- Probleme trouve : si `DASHBOARD_HOST=0.0.0.0` sans `DASHBOARD_PASSWORD`, le dashboard pouvait rester accessible.
- `web/dashboard.py`
  - `_dashboard_auth()` exige maintenant un mot de passe quand le dashboard est configure sur une interface publique.
  - Par defaut, le couple de connexion est `admin` / `admin`.
- `tests/test_telegram_config.py`
  - ajoute les tests de confirmation live serveur et d'auth obligatoire sur host public.

#### Corrections UI robustesse

- `web/static/dashboard.html`
  - les boutons `Arrêter` et `Tout fermer` se reactivent toujours apres l'appel API, meme en cas d'erreur.
- `web/static/markets.html`
  - le rendu des donnees marche externes echappe les textes avant insertion HTML.
- `tests/test_static_pages.py`
  - verifie les ancres liees a ces garde-fous UI.

#### Validation serveur des montants et nettoyage des champs sensibles

- Probleme trouve : certains garde-fous de montant/slippage etaient surtout portes par l'interface.
- `web/dashboard.py`
  - `_validate_start_config()` refuse maintenant :
    - capital simulation < 100 USDT ou > 1 000 000 USDT,
    - capital reel prevu < 50 USDT ou > 1 000 000 USDT,
    - slippage paper hors plage 0-100 bps.
- `web/static/index.html`
  - valide ces bornes cote interface.
  - efface `api-key`, `api-secret` et `live-confirm` apres lancement reussi.
  - efface aussi ces champs quand un profil sauvegarde est charge.
- `tests/test_telegram_config.py`
  - ajoute un test de rejet serveur pour capital/slippage invalides.

#### Correction multi-paires selectionnees

- Probleme trouve : l'interface permettait de selectionner plusieurs marches USDT-M, mais `MarketIntelligence.check_volume_24h()` bloquait tout symbole sans seuil explicite `MIN_VOLUME_24H_<SYMBOL>`.
- `core/constants.py`
  - ajoute `MIN_VOLUME_24H_DEFAULT = 100_000_000`.
- `core/market_intelligence.py`
  - utilise `MIN_VOLUME_24H_DEFAULT` pour les symboles non specifiques comme SOLUSDT, BNBUSDT, XRPUSDT, LINKUSDT.
- `web/dashboard.py`
  - transmet `MIN_VOLUME_24H_DEFAULT` depuis `.env`.
- `.env.example` et `JOURNAL.md`
  - documentent `MIN_VOLUME_24H_DEFAULT`.
- `tests/test_market_intelligence.py`
  - ajoute un test de passage au-dessus du seuil par defaut.

#### Correction arret runtime

- Probleme trouve : `TradingBot.start()` attendait directement les trois boucles via `asyncio.gather()`, dont la boucle de rapport journalier peut dormir jusqu'a minuit.
- Risque : un `stop()` seul pouvait mettre `_running=false` sans terminer immediatement la tache principale.
- `core/trading_bot.py`
  - stocke maintenant les taches internes dans `_loop_tasks`.
  - `stop()` annule explicitement les taches internes restantes et attend leur fin avec `return_exceptions=True`.
- `tests/test_executor.py`
  - ajoute un test qui verifie que `stop()` annule bien une tache interne dormante.

#### Diagnostic runtime VPS

- Ajout d'un diagnostic runtime pour distinguer l'etat visuel du dashboard de l'etat reel de la tache asyncio.
- `web/dashboard.py`
  - ajoute `_runtime_status()`.
  - ajoute `GET /api/runtime`.
  - inclut `runtime` dans `GET /api/status`.
  - conserve `started_at`, `stopped_at` et `last_error` pour les crashs du bot.
- `web/static/live.html`
  - affiche `Tache runtime`, `Instance bot` et `Derniere erreur`.
- `tests/test_telegram_config.py`
  - ajoute les tests de `/api/runtime` et du bloc `runtime` dans `/api/status`.
- `tests/test_static_pages.py`
  - verifie l'ancre UI `Tache runtime`.

## Correction stabilite dashboard au rafraichissement

Probleme utilisateur observe sur VPS : a chaque synchronisation automatique, certains blocs dynamiques pouvaient faire bouger ou agrandir la page. Le cas le plus probable venait d'une combinaison de contenus variables, tableaux a largeur naturelle, longues raisons/messages, et largeur de graphique recalculée depuis une mesure sensible au rendu.

Modifications appliquees :

- `web/static/dashboard.html`
  - ajoute `html { overflow-y: scroll; }` pour eviter le decalage horizontal quand la barre de scroll apparait/disparait ;
  - ajoute `min-width: 0` sur les grilles, cartes, sections et wrappers de tables pour empecher un enfant de forcer la largeur globale ;
  - ajoute `overflow: hidden` sur les cartes pour garder une structure visuelle stable ;
  - ajoute `.stable-list` sur les blocs dynamiques `Pourquoi le bot n'a pas trade`, `Notifications`, `Activite recente`, `Decisions du bot` ;
  - borne ces listes avec `min-height`, `max-height`, `overflow-y: auto` et `scrollbar-gutter: stable` ;
  - ajoute des hauteurs minimales fixes pour `health-box`, `config-summary`, positions, trades et `capital-chart` ;
  - force les tableaux en `table-layout: fixed` avec ellipsis sur cellules longues ;
  - applique `font-variant-numeric: tabular-nums` et `white-space: nowrap` aux gros chiffres pour limiter les variations visuelles ;
  - remplace la mesure du graphique par `clientWidth`, plus stable pendant les refresh ;
  - echappe les textes dynamiques dans les raisons, activites, positions, trades, configuration et sante.
- `web/static/visual-refresh.css`
  - ajoute une hauteur minimale stable au bloc de graphique.
- `tests/test_static_pages.py`
  - ajoute des ancres de non-regression : `stable-list`, `table-layout: fixed`, `scrollbar-gutter: stable`, `clientWidth`.

Resultat attendu : la page peut mettre a jour les donnees toutes les 5 secondes sans changer sa largeur ni pousser le layout principal. Les listes internes scrollent si elles ont trop de contenu, au lieu d'agrandir toute la page.

## Correction stabilite runtime apres 1-2h

Probleme utilisateur : le bot semblait arreter de fonctionner apres un certain temps. Analyse des zones runtime :

- `TradingBot.start()` lance trois boucles async : health check, trading loop, rapport journalier.
- Le trading loop respecte l'etat `RiskManager.state`.
- Quand un circuit breaker passait le bot en `HALTED`, le trading loop sautait toute evaluation et dormait, mais aucune reprise automatique fiable n'etait appelee.
- `RiskManager` stockait bien `_halted_until`, mais cette date n'etait pas exploitee pour relancer un halt temporaire.
- La fraicheur des donnees marche etait trop dependante des bougies 15m ; un flux mark price/order book vivant pouvait quand meme laisser le health check en `data_fresh=false`.

Corrections appliquees :

- `core/risk_manager.py`
  - ajoute `halted_until` et `is_permanent_halt`;
  - ajoute `resume_if_halt_expired(current_capital, now=None)`;
  - refuse de reprendre automatiquement un black swan permanent (`halted_until.year == 9999`);
  - remet l'etat en `RUNNING` quand l'arret temporaire est expire;
  - rebase les references circuit breaker sur le capital courant a la reprise;
  - initialise aussi la reference horaire au premier snapshot, meme si le bot ne demarre pas pile a `minute == 0`.
- `core/trading_bot.py`
  - appelle `_resume_if_halt_expired()` quand le bot est en `HALTED`;
  - rend les boucles `health_check` et `daily_report` resilientes : une exception est loggee et notifiee, mais ne tue plus toute la tache de fond;
  - pousse `halted_until` dans l'etat dashboard;
  - notifie clairement quand une periode d'arret de securite est terminee;
  - envoie a Telegram la vraie date `halted_until` au lieu du simple nom d'etat.
- `core/market_data.py`
  - met a jour `_last_update` aussi via order book et mark price, pas uniquement via bougies 15m.
- `web/dashboard.py`
  - expose `halted_until` dans `_state` et `/api/runtime`.
- `web/static/dashboard.html`
  - affiche une phrase lisible avec la date de reprise quand le bot est en `halted`.
- `tests/test_risk_manager.py`
  - ajoute les tests de reprise apres halt temporaire;
  - ajoute le test de non-reprise avant l'heure;
  - ajoute le test de non-reprise d'un black swan permanent;
  - ajoute le test d'initialisation de la reference horaire.

Resultat attendu : si le bot s'arrete volontairement par circuit breaker temporaire, l'interface indique jusqu'a quand. Quand la periode expire, le bot reprend automatiquement sa surveillance. Si l'arret est permanent, il reste volontairement bloque et demande une intervention humaine.

### Verification recente

Derniere verification locale :

```bash
pytest -q
```

Resultat :

```text
338 passed
```

## Recommandation de reprise pour un prochain assistant

Avant toute nouvelle modification :

1. Lire ce fichier.
2. Lire `CLAUDE.md`.
3. Lire `JOURNAL.md` pour l'historique initial.
4. Lancer :

```bash
pytest -q
```

5. Inspecter les zones concernees avant modification.
6. Ne pas casser les invariants :
   - paper par defaut,
   - protections live,
   - pas de dashboard public sans auth,
   - pas de secrets dans le code,
   - stops synchronises,
   - panic button fonctionnel,
   - sizing petit capital coherent.

## Commandes utiles

Lancer localement :

```bash
python3 main.py
```

Tests :

```bash
pytest -q
```

Tunnel VPS recommande :

```bash
ssh -L 8000:127.0.0.1:8000 root@IP_DU_VPS
```

Service VPS :

```bash
systemctl status trading_bot
systemctl restart trading_bot
journalctl -u trading_bot -f
```

Telegram getUpdates :

```text
https://api.telegram.org/botTOKEN/getUpdates
```

Telegram getMe :

```text
https://api.telegram.org/botTOKEN/getMe
```
