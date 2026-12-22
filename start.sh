#!/usr/bin/env bash
set -euo pipefail
cd "$(cd -- "$(dirname -- "$0")" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is required to run SMTP Mailer Web UI." >&2
  exit 1
fi

exec python3 webapp/server.py --open "$@"
