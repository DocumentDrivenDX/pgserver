#!/usr/bin/env bash
set -euo pipefail
PROJECT=$1
venv_parent=$(dirname "$(python -c 'import sys; print(sys.prefix)')")
if [ "$(id -u)" = 0 ]; then
    case $venv_parent in /tmp/tmp.*) chmod 0711 "$venv_parent" ;; esac
fi
python -m pytest -x -v --timeout=90 --timeout-method=thread --log-cli-level=INFO "$PROJECT/tests"
python "$PROJECT/.github/run_quickstart.py" "$PROJECT/README.md"
