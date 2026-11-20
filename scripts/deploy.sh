#!/usr/bin/env bash
# Pull, verify, restart. Every push to main runs it on the VPS through
# .github/workflows/deploy.yml; by hand it is the same command:
#
#     ./scripts/deploy.sh
#
# It also installs the unit on a first run, so there is nothing to copy by hand.
# Idempotent — re-running it with nothing new just restarts the service.
# SKIP_PULL=1 redeploys the working tree as it stands, without fetching.
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd -P)"
SERVICE="${SERVICE:-tgparser}"
UNIT="/etc/systemd/system/$SERVICE.service"

# The unit is rendered against this checkout rather than a path baked into the
# repo: WorkingDirectory has to be right or DB_PATH resolves next to a database
# that does not exist, and EnvironmentFile has to be right or systemd refuses to
# spawn at all — both of which look like a bot that starts and does nothing.
# The Actions deploy arrives as a forced ssh command, which skips the profile
# that uv's installer puts itself on PATH from, so its two homes are added here.
PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
UV="$(command -v uv || true)"
[ -n "$UV" ] || { echo "uv is not on PATH" >&2; exit 1; }
[ -f "$ROOT/.env" ] || { echo "no .env in $ROOT — copy .env.example and fill it in" >&2; exit 1; }

# The token is typed in here, at every run, and stored nowhere. Git's own prompt
# does that already and hides the input, so there is nothing to implement — but
# under the Actions deploy there is no terminal to type into, and a prompt would
# hang forever.
if [ "${SKIP_PULL:-}" = "1" ]; then
    echo "SKIP_PULL=1 — deploying the working tree, not fetching"
else
    if [ -t 0 ]; then export GIT_TERMINAL_PROMPT=1; else export GIT_TERMINAL_PROMPT=0; fi
    git pull --ff-only
fi
uv sync --frozen

# Never restart into a broken build. The self-check runs against DB_PATH=:memory:
# and a fake bot token, so it touches nothing the live process owns.
uv run python test_pipeline.py

# daemon-reload is only meaningful when the unit itself changed, so the unit
# lives in the repo and this is the one place that installs it.
RENDERED="$(mktemp)"
trap 'rm -f "$RENDERED"' EXIT
sed -e "s|@WORKDIR@|$ROOT|g" -e "s|@UV@|$UV|g" -e "s|@HOME@|$HOME|g" \
    deploy/tgparser.service.in > "$RENDERED"
if ! cmp -s "$RENDERED" "$UNIT"; then
    sudo install -m 644 "$RENDERED" "$UNIT"
    sudo systemctl daemon-reload
    echo "unit reinstalled for $ROOT"
fi

# A bad .env or a missing key kills the process seconds after start, and
# Restart=always would hide that behind a service that looks like it launched.
# The unit is active from the fork, but the bot reads its settings only after
# ~4 s of imports (longer on a small VPS) and logs in later still, so the check
# waits out a whole restart cycle (RestartSec=10) and then asks whether the
# process it started is the one still running, not only whether one is.
stays_up() {
    local pid restarts
    pid="$(systemctl show -p MainPID --value "$SERVICE")"
    restarts="$(systemctl show -p NRestarts --value "$SERVICE")"
    sleep 20
    if systemctl is-active --quiet "$SERVICE" \
        && [ "$(systemctl show -p MainPID --value "$SERVICE")" = "$pid" ] \
        && [ "$(systemctl show -p NRestarts --value "$SERVICE")" = "$restarts" ]; then
        return 0
    fi
    echo "$SERVICE did not stay up on $(git rev-parse --short HEAD):" >&2
    sudo journalctl -u "$SERVICE" -n 30 --no-pager >&2
    return 1
}

sudo systemctl restart "$SERVICE"
sudo systemctl enable --quiet "$SERVICE"

stays_up || exit 1
echo "$SERVICE up on $(git rev-parse --short HEAD)"
