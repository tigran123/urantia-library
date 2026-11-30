#!/bin/bash
# What start.sh would build at its first start, built by the deploying user
# instead, for a host where the service runs as `ulib` and can write neither
# (webapp/deploy/urantia-library.service):
#
#   backend/.venv    with uv's CPython kept beside it, in backend/.python,
#                    where the service can reach it (in the deploying user's
#                    home, uv's own place for it, the service could not, and
#                    the unit would not start);
#   frontend/dist    with the two settings of secrets.env that are compiled
#                    into it, APP_ROOT_PATH and VITE_API_URL, and no other:
#                    the secrets beside them are not npm's business.
#
#   webapp/deploy/build.sh            whatever is missing
#   webapp/deploy/build.sh venv       the venv, again
#   webapp/deploy/build.sh frontend   the frontend, again
#
# Then: sudo systemctl restart urantia-library
set -euo pipefail

cd "$(dirname "$0")/.."
PYTHONS="$PWD/backend/.python"
what="${1:-missing}"

setting() {   # one variable of secrets.env, its quotes off; empty where unset
    sed -n "s/^$1=//p" secrets.env | tail -n1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

if [ "$what" = venv ] || { [ "$what" = missing ] && [ ! -d backend/.venv ]; }; then
    echo "build.sh: backend/.venv"
    cd backend
    rm -rf .venv
    UV_PYTHON_INSTALL_DIR="$PYTHONS" uv venv
    UV_PYTHON_INSTALL_DIR="$PYTHONS" uv pip sync requirements.txt
    case "$(readlink -f .venv/bin/python)" in
        "$PYTHONS"/*) ;;
        *) echo "build.sh: .venv/bin/python leads to $(readlink -f .venv/bin/python), not into $PYTHONS" >&2; exit 1 ;;
    esac
    cd ..
fi

if [ "$what" = frontend ] || { [ "$what" = missing ] && [ ! -d frontend/dist ]; }; then
    [ -f secrets.env ] || { echo "build.sh: no webapp/secrets.env to read APP_ROOT_PATH and VITE_API_URL from" >&2; exit 1; }
    echo "build.sh: frontend/dist"
    APP_ROOT_PATH="$(setting APP_ROOT_PATH)"
    VITE_API_URL="$(setting VITE_API_URL)"
    export APP_ROOT_PATH
    [ -n "$VITE_API_URL" ] && export VITE_API_URL
    echo "build.sh: APP_ROOT_PATH='$APP_ROOT_PATH' VITE_API_URL='${VITE_API_URL:-}'"
    cd frontend
    export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
    # nvm.sh reads variables it has not set
    set +u; [ -s "$NVM_DIR/nvm.sh" ] && \. "$NVM_DIR/nvm.sh"; set -u
    npm ci
    # Into dist itself, as the project builds: vite.config.ts copies pdf.js's
    # fonts and character maps to dist/pdfjs by that name, whatever --outDir says.
    npm run build
    cd ..
fi

echo "build.sh: done"
