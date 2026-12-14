#!/bin/bash
set -e

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
IMAGE_NAME="ircan/corail:latest"
LOCK_FILE="/tmp/corail-update.lock"
DEPLOYED_FILE="$APP_DIR/.last_deployed"

cd "$APP_DIR"

# Only one update at a time: overlapping runs create duplicate Docker networks.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "==> Another update is already running, exiting."
    exit 0
fi

echo "==> Pulling latest code..."
git pull

# Skip the rebuild/restart when HEAD is already the last successfully deployed commit.
HEAD_COMMIT="$(git rev-parse HEAD)"
if [ "$1" != "--force" ] && [ "$(cat "$DEPLOYED_FILE" 2>/dev/null)" = "$HEAD_COMMIT" ]; then
    echo "==> $HEAD_COMMIT already deployed, nothing to do (use --force to redeploy)."
    exit 0
fi

echo "==> Building Docker image..."
docker build -t "$IMAGE_NAME" .

echo "==> Restarting containers..."
docker-compose down
docker-compose up -d

echo "$HEAD_COMMIT" > "$DEPLOYED_FILE"

echo "==> Done. Checking status..."
docker-compose ps
