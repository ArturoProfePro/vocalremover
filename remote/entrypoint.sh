#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${VR_DATA_DIR:-/data}"
PORT="${VR_PORT:-8791}"
BACKEND="${VR_BACKEND:-mvsep}"
mkdir -p "$DATA_DIR/logs" "$DATA_DIR/jobs"

: "${VR_ADMIN_TOKEN:?VR_ADMIN_TOKEN is required}"
: "${VR_WORKER_TOKEN:?VR_WORKER_TOKEN is required}"

# Публичный HTTPS-туннель поддерживает внешний процесс (см. remote/README.md):
# lhr_tunnel.sh пишет URL в $DATA_DIR/public_url. Здесь его не перезаписываем.
if [ -f "$DATA_DIR/public_url" ]; then
    echo "[entrypoint] public URL: $(cat "$DATA_DIR/public_url")"
else
    echo "[entrypoint] WARNING: $DATA_DIR/public_url ещё не создан (туннель не запущен?)" >&2
fi

echo "[entrypoint] starting queue server on :${PORT}"
python /app/queue_server.py \
    --host 0.0.0.0 --port "${PORT}" \
    --data-dir "$DATA_DIR" &
QS_PID=$!

for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

if [ "$BACKEND" = "colab" ]; then
    ECHO_CFG="${VR_LAUNCHER_CONFIG:-/app/config.json}"
    echo "[entrypoint] starting Colab launcher (config=${ECHO_CFG})"
    python /app/colab_launcher.py \
        --server-url "http://127.0.0.1:${PORT}" \
        --admin-token "$VR_ADMIN_TOKEN" \
        --worker-token "$VR_WORKER_TOKEN" \
        --config "$ECHO_CFG" &
    WORKER_PID=$!
elif [ "$BACKEND" = "mvsep" ]; then
    echo "[entrypoint] starting MVSEP worker"
    python /app/mvsep_worker.py \
        --server-url "http://127.0.0.1:${PORT}" \
        --worker-token "$VR_WORKER_TOKEN" \
        --data-dir "$DATA_DIR" &
    WORKER_PID=$!
else
    echo "[entrypoint] ERROR: неизвестный VR_BACKEND=${BACKEND} (ожидается mvsep или colab)" >&2
    kill "$QS_PID" 2>/dev/null || true
    exit 1
fi

cleanup() {
    echo "[entrypoint] stopping children..."
    kill "$QS_PID" "$WORKER_PID" 2>/dev/null || true
    wait 2>/dev/null || true
}
trap cleanup TERM INT

while true; do
    if ! kill -0 "$QS_PID" 2>/dev/null; then
        echo "[entrypoint] queue server exited" >&2
        break
    fi
    if ! kill -0 "$WORKER_PID" 2>/dev/null; then
        echo "[entrypoint] worker exited" >&2
        break
    fi
    sleep 5
done

cleanup
exit 1
