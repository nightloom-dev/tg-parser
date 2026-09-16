#!/usr/bin/env bash
# Pull, verify, restart. Run it on the VPS after every push:
#
#     ./scripts/deploy.sh
#
# Idempotent — re-running it with nothing new just restarts the service.
set -euo pipefail

cd "$(dirname "$0")/.."
SERVICE="${SERVICE:-tgparser}"
UNIT="/etc/systemd/system/$SERVICE.service"

# The token is typed in here, at every run, and stored nowhere. Git's own prompt
# does that already and hides the input, so there is nothing to implement — but
# under cron there is no terminal to type into, and a prompt would hang forever.
if [ -t 0 ]; then export GIT_TERMINAL_PROMPT=1; else export GIT_TERMINAL_PROMPT=0; fi
git pull --ff-only
uv sync --frozen

# Never restart into a broken build. The self-check runs against DB_PATH=:memory:
# and a fake bot token, so it touches nothing the live process owns.
uv run python test_pipeline.py

# daemon-reload is only meaningful when the unit itself changed, so the unit
# lives in the repo and this is the one place that installs it.
if ! cmp -s deploy/tgparser.service "$UNIT"; then
    sudo install -m 644 deploy/tgparser.service "$UNIT"
    sudo systemctl daemon-reload
    echo "unit reinstalled"
fi

sudo systemctl restart "$SERVICE"
sudo systemctl enable --quiet "$SERVICE"

# A bad .env or a missing key kills the process seconds after start, and
# Restart=always would hide that behind a service that looks like it launched.
sleep 3
if ! systemctl is-active --quiet "$SERVICE"; then
    echo "$SERVICE did not stay up:" >&2
    sudo journalctl -u "$SERVICE" -n 30 --no-pager >&2
    exit 1
fi
echo "$SERVICE up on $(git rev-parse --short HEAD)"
