#!/usr/bin/env bash
# Runs the complete engine + dashboard on THIS machine against a simulated workload.
# No VMs, no cloud account. Needs Python 3.10+.
#
#   ./scripts/run_local_demo.sh              # scripted scenarios, then the dashboard stays up
#   ./scripts/run_local_demo.sh --no-script  # dashboard only; use its "Controlled failure testing" panel
#   ./scripts/run_local_demo.sh --port 9000
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null || { echo "python3 not found (install Python 3.10+)" >&2; exit 1; }
"$PY" - <<'PYEOF' || { echo "Python 3.10 or newer is required" >&2; exit 1; }
import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)
PYEOF

if [[ ! -d .venv ]]; then
  echo "Creating virtualenv (.venv)…"
  "$PY" -m venv .venv
fi
# shellcheck disable=SC1091
if [[ -f .venv/bin/activate ]]; then source .venv/bin/activate; else source .venv/Scripts/activate; fi
python -m pip install --quiet --upgrade pip
python -m pip install --quiet -r requirements.txt
exec python -m incident_engine.demo "$@"
