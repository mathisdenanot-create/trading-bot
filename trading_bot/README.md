# Trading Bot

Interface locale pour configurer, tester, surveiller et lancer un bot de trading Binance USDT-M.

## Demarrage rapide

```bash
python3 main.py
```

Interface :

```text
http://127.0.0.1:8000
http://IP_DU_SERVEUR:8000
```

Tests :

```bash
pytest -q
```

## Pages principales

- `/` : assistant de configuration.
- `/dashboard` : suivi temps reel, positions, notifications, decisions du bot.
- `/markets` : scanner Binance et watchlist intelligente.
- `/backtest` : replay historique.
- `/performance` : historique et performance paper/live.
- `/live` : aide mode reel et VPS.

## Mode reel

Avant tout lancement live :

- utiliser une cle API Binance sans retrait,
- activer une restriction IP si possible,
- tester Telegram,
- lancer un profil en simulation,
- verifier le diagnostic de configuration,
- comprendre le panic button.

Le backend refuse le mode live si la checklist de preparation n'est pas confirmee.

## Petit capital

L'assistant contient :

- capital reel prevu,
- diagnostic de configuration,
- comparaison Prudent / Equilibre / Agressif,
- estimation marge, exposition et perte stop approximative.

Cela evite de lancer un bot avec des trades trop minuscules sans comprendre pourquoi.

## Marches supportes

Le moteur trade les futures Binance USDT-M. La configuration propose maintenant
par defaut :

```text
BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT, DOGEUSDT, ADAUSDT, LINKUSDT, AVAXUSDT, LTCUSDT
```

L'assistant et le backtest gardent une grande liste d'alts USDT-M liquides
comme XRP, ADA, DOGE, LINK, AVAX, LTC, DOT, BCH, NEAR, UNI, AAVE, ARB, OP,
INJ, APT, SUI, SEI, TIA, PEPE, WIF et ORDI. Un champ permet aussi d'ajouter
manuellement un symbole USDT-M. La page `/markets` scanne jusqu'a 100 marches
Binance et peut envoyer une watchlist de 10 marches vers l'assistant.

## Fonctions d'aide a la decision

- `/dashboard` affiche maintenant les opportunites du moment, le regime marche,
  la charge API estimee et le rapport shadow paper live vs simulation.
- `/markets` peut generer automatiquement une watchlist de 10 marches.
- `/backtest` peut comparer la watchlist de 10 marches en replay historique.
- L'assistant propose des limites de perte en USDT, un cooldown par marche apres
  pertes repetees, un mode shadow paper live et une pause si le regime marche
  est dangereux.
- Le shadow paper live enregistre chaque comparaison dans `shadow_trades` et
  expose `/api/shadow-report`.
- Le mode observation-only permet de recevoir les signaux sans ouvrir de
  position.
- L'API expose aussi `/api/market-performance`, `/api/recommendations` et
  `/api/backtest/presets`.

## Acces reseau / VPS

Le dashboard ecoute par defaut sur `0.0.0.0:8000`, donc il est accessible depuis
une autre machine via :

```text
http://IP_DU_SERVEUR:8000
```

Login par defaut :

```text
admin / admin
```

Service :

```bash
systemctl status trading_bot
systemctl restart trading_bot
journalctl -u trading_bot -f
```

## Documentation de reprise

Lire en priorite :

- `PROJECT_CONTEXT.md`
- `CLAUDE.md`
- `JOURNAL.md`

`PROJECT_CONTEXT.md` est le document le plus a jour sur les choix, regles et modifications recentes.
