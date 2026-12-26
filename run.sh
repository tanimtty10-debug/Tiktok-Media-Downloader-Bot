#!/bin/sh
# Create/update the virtual environment on first run, then start the main bot.
set -eu
cd "$(dirname "$0")"

HOME_DIR="${HOME:-/data/user/0/ai.antigem/files/home}"
VENV="$HOME_DIR/projects/.buildtools/telebot-venv"
STAMP="$VENV/.requirements-main-installed"
mkdir -p "$(dirname "$VENV")"

if [ ! -x "$VENV/bin/python" ] || [ ! -f "$STAMP" ] || [ requirements.txt -nt "$STAMP" ]; then
  echo "Setting up the Python environment (first run only)…"
  python3 -m venv "$VENV"
  "$VENV/bin/python" -m pip install --upgrade pip
  "$VENV/bin/python" -m pip install -r requirements.txt
  touch "$STAMP"
fi

exec "$VENV/bin/python" bot.py
