#!/usr/bin/env bash
set -euo pipefail

IMAGE_OR_BUILD="${1:-}"
if [[ -z "${IMAGE_OR_BUILD}" ]]; then
  echo "Usage: deploy-trace.sh <image-uri | --local-src /opt/trace/backend-go>" >&2
  exit 1
fi

ENV_FILE="/etc/trace/backend.env"
UPSTREAM_FILE="/etc/caddy/trace-upstream.caddy"

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "[deploy] ERROR: Missing ${ENV_FILE}" >&2
  exit 1
fi

IMAGE_URI="${IMAGE_OR_BUILD}"
if [[ "${IMAGE_OR_BUILD}" == "--local-src" ]]; then
  SRC_DIR="${2:-/opt/trace/backend-go}"
  TAG="local-$(date +%s)"
  IMAGE_URI="trace-backend:${TAG}"
  echo "[deploy] Building ${IMAGE_URI} on OCI host from ${SRC_DIR}..."
  docker build -t "${IMAGE_URI}" "${SRC_DIR}"
else
  echo "[deploy] Pulling ${IMAGE_URI}..."
  docker pull "${IMAGE_URI}"
fi

# Determine active vs candidate blue/green slot
CURRENT_PORT="8081"
if [[ -f "${UPSTREAM_FILE}" ]] && grep -q "127.0.0.1:8082" "${UPSTREAM_FILE}"; then
  CURRENT_PORT="8082"
fi

if [[ "${CURRENT_PORT}" == "8081" ]]; then
  TARGET_SLOT="green"
  TARGET_PORT="8082"
  OLD_SLOT="blue"
else
  TARGET_SLOT="blue"
  TARGET_PORT="8081"
  OLD_SLOT="green"
fi

TARGET_NAME="trace-${TARGET_SLOT}"
OLD_NAME="trace-${OLD_SLOT}"

echo "[deploy] Blue/Green swap: current=${OLD_NAME}:${CURRENT_PORT} -> candidate=${TARGET_NAME}:${TARGET_PORT}"
docker rm -f "${TARGET_NAME}" >/dev/null 2>&1 || true

docker run -d \
  --name "${TARGET_NAME}" \
  --restart unless-stopped \
  --env-file "${ENV_FILE}" \
  -e PORT=8080 \
  -p "127.0.0.1:${TARGET_PORT}:8080" \
  --log-opt max-size=10m \
  --log-opt max-file=3 \
  "${IMAGE_URI}"

echo "[deploy] Waiting for http://127.0.0.1:${TARGET_PORT}/health..."
HEALTHY=0
for i in $(seq 1 30); do
  if curl -fsS --max-time 2 "http://127.0.0.1:${TARGET_PORT}/health" >/dev/null 2>&1; then
    HEALTHY=1
    break
  fi
  if ! docker ps --format '{{.Names}}' | grep -qx "${TARGET_NAME}"; then
    echo "[deploy] ERROR: Candidate ${TARGET_NAME} exited prematurely:" >&2
    docker logs --tail 50 "${TARGET_NAME}" >&2 || true
    docker rm -f "${TARGET_NAME}" >/dev/null 2>&1 || true
    exit 1
  fi
  sleep 1
done

if [[ "${HEALTHY}" -ne 1 ]]; then
  echo "[deploy] ERROR: Candidate ${TARGET_NAME} failed /health after 30s; keeping live slot untouched." >&2
  docker logs --tail 50 "${TARGET_NAME}" >&2 || true
  docker rm -f "${TARGET_NAME}" >/dev/null 2>&1 || true
  exit 1
fi

echo "[deploy] Candidate healthy. Atomically flipping Caddy upstream..."
TMP_UPSTREAM="$(mktemp /etc/caddy/.upstream.XXXXXX)"
cat > "${TMP_UPSTREAM}" <<EOF
reverse_proxy 127.0.0.1:${TARGET_PORT} {
    flush_interval -1
    transport http {
        read_timeout 300s
        write_timeout 300s
    }
}
EOF
mv -f "${TMP_UPSTREAM}" "${UPSTREAM_FILE}"
chmod 644 "${UPSTREAM_FILE}"

caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl reload caddy

if docker ps -a --format '{{.Names}}' | grep -qx "${OLD_NAME}"; then
  echo "[deploy] Gracefully draining ${OLD_NAME} (SIGTERM, 15s SSE drain)..."
  docker stop -t 15 "${OLD_NAME}" >/dev/null 2>&1 || true
  docker rm -f "${OLD_NAME}" >/dev/null 2>&1 || true
fi

docker image prune -af --filter "until=24h" >/dev/null 2>&1 || true
echo "[deploy] SUCCESS: ${TARGET_NAME} (${IMAGE_URI}) serving live traffic on 127.0.0.1:${TARGET_PORT}."
