#!/bin/bash
cd "$(dirname "$0")"

export PATH="/opt/homebrew/bin:/usr/local/bin:/Library/Frameworks/Python.framework/Versions/Current/bin:$PATH"

PORT=8778

if [ "${WEBEX_REMOVER_SKIP_UPDATE:-}" != "1" ] && [ -f "update_from_github.py" ]; then
  echo "Checking GitHub for updates..."
  python3 update_from_github.py || true
fi

if [ ! -d ".venv" ]; then
  echo "Creating virtual environment (first run only)..."
  python3 -m venv .venv
fi

.venv/bin/pip install -q -r requirements.txt

if lsof -ti :"$PORT" >/dev/null 2>&1; then
  echo "Stopping previous server on port $PORT..."
  lsof -ti :"$PORT" | xargs kill 2>/dev/null || true
  sleep 1
fi

echo "Starting Webex Space Remover..."
open "http://127.0.0.1:$PORT"
.venv/bin/python app.py

read -p "Press Enter to close this window..."
