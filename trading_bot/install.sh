#!/usr/bin/env bash
# Trading Bot — Mac installer
# Usage: bash install.sh
set -euo pipefail

VENV=".venv"
PYTHON=""

# ── Find Python 3.11+ ──────────────────────────────────────────────────────────
for candidate in python3.13 python3.12 python3.11 python3; do
    if command -v "$candidate" &>/dev/null; then
        version=$("$candidate" -c "import sys; print(f'{sys.version_info.major}{sys.version_info.minor}')")
        if [ "$version" -ge 311 ] 2>/dev/null; then
            PYTHON="$candidate"
            break
        fi
    fi
done

if [ -z "$PYTHON" ]; then
    echo "ERROR: Python 3.11+ not found."
    echo "Install with: brew install python@3.12"
    exit 1
fi

PY_VERSION=$("$PYTHON" -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')")
echo "==> Python $PY_VERSION ($PYTHON)"

# ── Virtual environment ────────────────────────────────────────────────────────
if [ ! -d "$VENV" ]; then
    echo "==> Creating virtual environment in $VENV/ ..."
    "$PYTHON" -m venv "$VENV"
else
    echo "==> Virtual environment $VENV/ already exists"
fi

PIP="$VENV/bin/pip"
PYTHON_VENV="$VENV/bin/python3"

# ── Dependencies ───────────────────────────────────────────────────────────────
echo "==> Upgrading pip ..."
"$PIP" install --upgrade pip --quiet

echo "==> Installing dependencies from requirements.txt ..."
"$PIP" install -r requirements.txt --quiet

# ── Environment file ──────────────────────────────────────────────────────────
if [ ! -f .env ]; then
    cp .env.example .env
    echo "==> Created .env from .env.example"
    echo "    Edit .env only for dashboard/server options."
    echo "    Binance live API keys are entered in the dashboard when starting live mode."
else
    echo "==> .env already exists — skipping"
fi

# ── Sanity check ──────────────────────────────────────────────────────────────
echo "==> Running import check ..."
"$PYTHON_VENV" - <<'EOF'
import importlib, sys
missing = []
for mod in ["ccxt", "aiohttp", "dotenv", "numpy", "aiosqlite", "fastapi", "uvicorn"]:
    if importlib.util.find_spec(mod) is None:
        missing.append(mod)
if missing:
    print(f"WARN: missing modules: {missing}", file=sys.stderr)
    sys.exit(1)
print("   All required modules found.")
EOF

echo ""
echo "Installation complete."
echo ""
echo "To start the bot:"
echo "  source $VENV/bin/activate"
echo "  python main.py"
echo ""
echo "Dashboard local: http://127.0.0.1:8000"
echo "Depuis une autre machine: http://IP_DE_CETTE_MACHINE:8000"
