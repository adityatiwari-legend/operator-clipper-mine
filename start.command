#!/usr/bin/env bash
# Double-click to start Operator Clipper (watcher + review page, opens your browser).
cd "$(dirname "$0")" || exit 1
if [ ! -x .venv/bin/python ]; then
  echo "Operator Clipper is not installed yet. Run ./install.sh first."
  read -r -p "Press Return to close." _
  exit 1
fi
exec .venv/bin/python -m clipper start "$@"
