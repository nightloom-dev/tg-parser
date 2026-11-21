#!/usr/bin/env bash
# Pull, verify, restart. Every push to main runs it on the VPS through
# .github/workflows/deploy.yml; by hand it is the same command:
#
#     ./scripts/deploy.sh
#
# It also installs the unit on a first run, and the timer of the daily backup
# beside it, so there is nothing to copy by hand.
# Idempotent — re-running it with nothing new just restarts the service.
# SKIP_PULL=1 redeploys the working tree as it stands, without fetching.
# A deploy that fails after the pull puts the checkout back on the commit it
# found, and exits non-zero saying so.
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd -P)"
SERVICE="${SERVICE:-tgparser}"
# SERVICE names the files installed as root under /etc/systemd/system, so it
# is held to the characters of a unit's name, as scripts/backup.py holds it.
case "$SERVICE" in
    "" | *[!A-Za-z0-9_.@:-]*)
        echo "SERVICE names the unit: letters, digits and _.@:- only, not '$SERVICE'" >&2
        exit 1 ;;
esac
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
# The three paths are written into the units by sed's s|…|…|, where a | ends
# the expression, & stands for the placeholder and \ escapes, and a line
# break ends the unit's line: sed would fail after the self-check, or render
# a unit that crash-loops. Refused here, before anything has changed.
for path in "$ROOT" "$UV" "$HOME"; do
    case "$path" in
        *[\|\&\\]* | *$'\n'*)
            echo "'$path' holds |, & or \\ or a line break, which the units cannot be written with: deploy from a path without them" >&2
            exit 1 ;;
    esac
done
[ -f "$ROOT/.env" ] || { echo "no .env in $ROOT — copy .env.example and fill it in" >&2; exit 1; }

# What the running bot was deployed from, as far as this checkout knows: where
# a deploy that fails puts it back.
BEFORE="$(git rev-parse HEAD)"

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

# daemon-reload is only meaningful when the unit itself changed, so the unit
# lives in the repo and this is the one place that installs it.
RENDERED="$(mktemp)"
trap 'rm -f "$RENDERED"' EXIT
# A template of deploy/ rendered against this checkout, into $RENDERED.
render() {
    sed -e "s|@WORKDIR@|$ROOT|g" -e "s|@UV@|$UV|g" -e "s|@HOME@|$HOME|g" \
        -e "s|@SERVICE@|$SERVICE|g" "$1" > "$RENDERED"
}
install_unit() {
    render deploy/tgparser.service.in
    if ! cmp -s "$RENDERED" "$UNIT"; then
        sudo install -m 644 "$RENDERED" "$UNIT"
        sudo systemctl daemon-reload
        echo "unit reinstalled for $ROOT"
    fi
}

# The daily copy of the database (scripts/backup.py): a oneshot service and
# the timer that starts it, rendered and installed the same way, and the timer
# enabled. Only once the bot is up on the new commit, so a deploy that rolls
# back never leaves a timer behind for a script the commit it went back to
# may not have.
install_backup() {
    local unit changed=""
    for unit in tgparser-backup.service tgparser-backup.timer; do
        render "deploy/$unit.in"
        if ! cmp -s "$RENDERED" "/etc/systemd/system/$SERVICE-${unit#tgparser-}"; then
            sudo install -m 644 "$RENDERED" "/etc/systemd/system/$SERVICE-${unit#tgparser-}"
            changed=1
        fi
    done
    if [ -n "$changed" ]; then
        sudo systemctl daemon-reload
        echo "backup timer reinstalled for $ROOT"
    fi
    sudo systemctl enable --now --quiet "$SERVICE-backup.timer"
}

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

# A deploy that failed after the pull must not leave the rejected commit on
# disk: the live process keeps its code in memory, but the next restart of any
# kind (Restart=always, an OOM kill, a reboot) runs what is there, on the venv
# uv sync replaced. So the checkout, the venv and the unit go back to the
# commit the deploy found, and the bot is restarted onto it: always after the
# deploy's own restart ($1 = restart), and after a failed self-check only if
# it is running, so that a bot somebody stopped stays stopped.
roll_back() {
    if [ "$(git rev-parse HEAD)" = "$BEFORE" ]; then
        echo "nothing to roll back to: the deploy found the checkout on $(git rev-parse --short HEAD)" >&2
        return
    fi
    echo "rolling back to $(git rev-parse --short "$BEFORE")" >&2
    # --keep rather than --hard: a change made by hand in the working tree is
    # kept, and the reset refuses rather than overwrite one.
    if ! { git reset --quiet --keep "$BEFORE" && uv sync --frozen; }; then
        echo "the rollback did not finish: the next restart of $SERVICE runs the checkout on $(git rev-parse --short HEAD), on a venv that may not match it" >&2
        return
    fi
    install_unit
    if [ "${1:-}" = restart ] || systemctl is-active --quiet "$SERVICE"; then
        sudo systemctl restart "$SERVICE"
        if stays_up; then
            echo "$SERVICE is back up on $(git rev-parse --short HEAD)" >&2
        fi
    fi
}

# An install that fails half-way (the network, the disk) leaves a venv that is
# neither commit's, under the new one; it goes back the same way.
if ! uv sync --frozen; then
    echo "uv sync failed on $(git rev-parse --short HEAD): not deployed" >&2
    roll_back
    exit 1
fi

# Never restart into a broken build. The self-check runs against DB_PATH=:memory:
# and a fake bot token, so it touches nothing the live process owns. It runs,
# as the unit does, on exactly what uv sync installed: a plain `uv run` would
# re-resolve a lock that disagrees with pyproject.toml, test that set instead,
# and rewrite uv.lock in the checkout, which the next pull then refuses.
if ! uv run --frozen --no-sync python test_pipeline.py; then
    echo "the self-check failed on $(git rev-parse --short HEAD): not deployed" >&2
    roll_back
    exit 1
fi

install_unit
sudo systemctl restart "$SERVICE"
sudo systemctl enable --quiet "$SERVICE"

if ! stays_up; then
    roll_back restart
    exit 1
fi
install_backup
echo "$SERVICE up on $(git rev-parse --short HEAD)"
