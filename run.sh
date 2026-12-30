#!/bin/bash
# Sets itself up on first run (its own Python 3.12, nothing system-wide), then starts the bridge.
set -e
cd "$(dirname "$0")"
if [ ! -f .venv/ready-2 ]; then
  echo "Setting up (a minute or so)..."
  command -v python3 >/dev/null || { echo "Needs python3: run  xcode-select --install"; exit 1; }
  rm -rf .venv .setup
  python3 -m venv .setup
  .setup/bin/python -m pip -q install --upgrade pip uv
  .setup/bin/uv venv -q --python-preference only-managed --python 3.12 .venv
  .setup/bin/uv pip install -q --python .venv/bin/python "python-rtmidi==1.5.8"
  if [ "$(uname)" = Darwin ]; then
    .setup/bin/uv pip install -q --python .venv/bin/python "pyobjc-framework-Cocoa>=11,<14"
  fi
  .setup/bin/uv pip install -q --python .venv/bin/python "py-ptsl==602.0.1" \
    || echo "Pro Tools scripting library didn't install: track names will be 4 letters."
  touch .venv/ready-2
fi
[ "$1" = setup ] && exit 0
exec .venv/bin/python roto_protools.py "$@"
