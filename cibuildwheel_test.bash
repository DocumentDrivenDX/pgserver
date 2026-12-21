#!/usr/bin/env bash
set -euo pipefail
PROJECT=$1
# cibuildwheel puts the test venv inside its own owner-only mktemp directory. As root the
# server runs as the `pgserver` user, which must be able to traverse into the install.
venv_parent=$(dirname "$(python -c 'import sys; print(sys.prefix)')")
if [ "$(id -u)" = 0 ]; then
    case $venv_parent in /tmp/tmp.*) chmod 0711 "$venv_parent" ;; esac
fi
# Abort promptly on failure; bound tests even when a child never answers a queue.
python -m pytest -x -v --timeout=90 --timeout-method=thread --log-cli-level=INFO "$PROJECT/tests"
# The README quickstart must keep working against the installed wheel.
python "$PROJECT/.github/run_quickstart.py" "$PROJECT/README.md"
