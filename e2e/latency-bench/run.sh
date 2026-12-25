#!/bin/bash
# Entry for the gateway vs direct streaming latency tools (bench.py; --roll-drill runs rolldrill.py).
# Creates a private venv with the official OpenAI SDK on first use.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
if [ ! -x "$HERE/.venv/bin/python" ] || ! "$HERE/.venv/bin/python" -c "import openai, httpx2" 2>/dev/null; then
  python3 -m venv "$HERE/.venv"
  "$HERE/.venv/bin/pip" install -q --disable-pip-version-check "openai==3.75.0"
fi
if [ "${1:-}" = "--roll-drill" ]; then
  shift
  exec "$HERE/.venv/bin/python" "$HERE/rolldrill.py" "$@"
fi
exec "$HERE/.venv/bin/python" "$HERE/bench.py" "$@"
