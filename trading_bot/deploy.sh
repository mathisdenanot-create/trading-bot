#!/bin/bash
set -e  # Arrêt immédiat si une commande échoue

echo "==> 1. Mise à jour système"
apt-get update && apt-get upgrade -y

echo "==> 2. Installation des dépendances système"
apt-get install -y python3 python3-pip python3-venv \
  build-essential wget curl git

echo "==> 3. Création de l'environnement virtuel Python"
python3 -m venv /opt/trading_bot_env
source /opt/trading_bot_env/bin/activate

echo "==> 4. Préparation du projet"
cd /opt/trading_bot

echo "==> 5. Installation des dépendances Python"
pip install --upgrade pip
pip install -r requirements.txt

echo "==> 6. Configuration de l'environnement"
if [ ! -f .env ]; then
  cp .env.example .env
  echo "   Fichier .env créé depuis .env.example."
  echo "   Editez /opt/trading_bot/.env seulement pour le dashboard et les options serveur."
  echo "   Les clés Binance live se saisissent dans l'interface au lancement."
else
  echo "   .env existant conservé"
fi

echo "==> 6b. Création utilisateur système"
if ! id tradingbot >/dev/null 2>&1; then
  useradd --system --home /opt/trading_bot --shell /usr/sbin/nologin tradingbot
fi
chown -R tradingbot:tradingbot /opt/trading_bot /opt/trading_bot_env

echo "==> 7. Création du service systemd"
cat > /etc/systemd/system/trading_bot.service << 'SERVICE'
[Unit]
Description=Trading Bot Elite
After=network.target

[Service]
Type=simple
User=tradingbot
Group=tradingbot
WorkingDirectory=/opt/trading_bot
ExecStart=/opt/trading_bot_env/bin/python3 main.py
Restart=always
RestartSec=10
Environment=PYTHONUNBUFFERED=1
Environment=DASHBOARD_HOST=0.0.0.0
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=/opt/trading_bot

[Install]
WantedBy=multi-user.target
SERVICE

echo "==> 8. Activation et démarrage du service"
systemctl daemon-reload
systemctl enable trading_bot
systemctl start trading_bot

echo ""
echo "Déploiement terminé !"
echo "Le service écoute sur le réseau : http://IP_DU_VPS:8000"
echo "Login dashboard par défaut : admin / admin"
echo "Logs : journalctl -u trading_bot -f"
echo "Arrêter : systemctl stop trading_bot"
