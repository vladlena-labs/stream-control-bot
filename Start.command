#!/bin/bash
set -eu
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
if [ ! -f .venv/streamcontrol-ready ]; then
  .venv/bin/python -m pip install -r requirements.txt
  touch .venv/streamcontrol-ready
fi
export PATH="$PWD/.venv/bin:$PATH"
if [ ! -f data/settings.json ]; then
  .venv/bin/python setup_bot.py
fi
exec .venv/bin/python bot.py
