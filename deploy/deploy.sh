#!/usr/bin/env bash
# Update the bot to a commit of main. Runs as the `deploy` user, normally as the forced command of the
# GitHub Actions key (SSH_ORIGINAL_COMMAND = "deploy <sha>"). Rolls back if the bot does not come up.
set -euo pipefail

APP=/opt/pokerhubs
PORT=${POKER_HEALTH_PORT:-8080}

ARG=${1:-${SSH_ORIGINAL_COMMAND:-}}
ARG=${ARG#deploy }
if [ -z "$ARG" ] || [ "$ARG" = deploy ]; then
  ARG=origin/main
elif ! [[ "$ARG" =~ ^[0-9a-f]{7,40}$ ]]; then
  echo "refusing: expected a commit sha, got '$ARG'" >&2
  exit 2
fi

cd "$APP"
exec 9>/tmp/pokerhubs-deploy.lock
flock -n 9 || { echo "another deploy is running" >&2; exit 3; }

PREV=$(git rev-parse HEAD)
git fetch --quiet origin main
TARGET=$(git rev-parse --verify "$ARG^{commit}")
if ! git merge-base --is-ancestor "$TARGET" origin/main; then
  echo "refusing: $TARGET is not on main" >&2
  exit 2
fi
echo "deploy: $PREV -> $TARGET"

health() {
  for _ in $(seq 1 20); do
    sleep 2
    if sudo /usr/bin/systemctl is-active pokerhubs >/dev/null && curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null; then
      return 0
    fi
  done
  return 1
}

switch_to() {
  git checkout --quiet --detach "$1"
  "$APP/.venv/bin/pip" install --quiet -r requirements.txt
  sudo /usr/bin/systemctl restart pokerhubs
}

# backup + chip audit through the unit, which has the env file (deploy cannot read it)
sudo /usr/bin/systemctl start pokerhubs-backup.service
switch_to "$TARGET"
if health; then
  echo "deploy ok: $(git log --oneline -1)"
  exit 0
fi

echo "new version is not healthy, rolling back to $PREV" >&2
switch_to "$PREV"
health && echo "rolled back to $PREV" >&2 || echo "ROLLBACK ALSO UNHEALTHY: check journalctl -u pokerhubs" >&2
exit 1
