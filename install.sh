#!/usr/bin/env bash
# Operator Clipper installer for macOS (Linux: best effort).
# Installs Python 3.13 and ffmpeg when missing (Homebrew), creates .venv, installs the packages, downloads the two
# MediaPipe models, creates config.toml, and runs the setup check. Safe to run again.
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

OS="$(uname -s)"
PY=""

find_python() {
  for c in python3.13 /opt/homebrew/bin/python3.13 /usr/local/bin/python3.13; do
    if command -v "$c" >/dev/null 2>&1; then command -v "$c"; return 0; fi
  done
  return 1
}

if [ "$OS" = "Darwin" ]; then
  if ! command -v brew >/dev/null 2>&1; then
    for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do
      if [ -x "$b" ]; then eval "$("$b" shellenv)"; break; fi
    done
  fi
  if ! command -v brew >/dev/null 2>&1; then
    cat <<'MSG'

Homebrew is not installed. Install it with this one line in Terminal, then run ./install.sh again:

  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"

MSG
    exit 1
  fi
  if ! find_python >/dev/null; then
    say "Installing Python 3.13 with Homebrew"
    brew install python@3.13
  fi
  if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
    say "Installing ffmpeg with Homebrew"
    brew install ffmpeg
  fi
else
  if ! find_python >/dev/null || ! command -v ffmpeg >/dev/null 2>&1; then
    die "Please install Python 3.13 (with venv) and ffmpeg with your package manager (for example: sudo apt install python3.13 python3.13-venv ffmpeg), then run ./install.sh again."
  fi
fi

PY="$(find_python)" || die "python3.13 was not found after installing it. Open a new Terminal window and run ./install.sh again."
say "Using $("$PY" --version) at $PY"

if [ -x .venv/bin/python ] && ! .venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info[:2] >= (3, 12) else 1)' 2>/dev/null; then
  say "Existing .venv uses an old Python: recreating it"
  rm -rf .venv
fi
if [ ! -x .venv/bin/python ]; then
  say "Creating the virtual environment (.venv)"
  "$PY" -m venv .venv
fi

say "Installing the Python packages (a few minutes the first time)"
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -r requirements.txt

if [ ! -f config.toml ]; then
  cp config.example.toml config.toml
  echo "Created config.toml from config.example.toml"
fi

say "Downloading the MediaPipe models"
if ! .venv/bin/python -m clipper models; then
  echo "WARNING: the models could not be downloaded (offline?). Run: .venv/bin/python -m clipper models"
fi

say "Checking the setup"
RC=0
.venv/bin/python -m clipper doctor || RC=$?
if [ "$RC" -ne 0 ]; then
  echo
  echo "Some checks FAILED (see the FAIL lines above). Fix them, then run ./install.sh again."
  exit "$RC"
fi

cat <<'MSG'

Installed. Next step: double-click start.command
(or run: .venv/bin/python -m clipper start). Then add your AI, an account and a stream in the browser.
If macOS blocks start.command the first time, right-click it, choose Open, and confirm.
MSG
