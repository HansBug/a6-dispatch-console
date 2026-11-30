#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
python -c 'from playwright.sync_api import sync_playwright'

# Every run owns its database, secrets and controller state, including runs on the same host.
export COMPOSE_FILE=compose.yaml:e2e/compose.yaml
export COMPOSE_PROJECT_NAME="a6-e2e-$(python -c 'import uuid; print(uuid.uuid4().hex[:12])')"
export WORKSPACE_PORT="${E2E_PORT:-$(python -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')}"
export WORKSPACE_PUBLIC_ORIGINS="http://127.0.0.1:$WORKSPACE_PORT"
export WORKSPACE_BOOTSTRAP_USERNAME=workspace-owner
unset WORKSPACE_BOOTSTRAP_PASSWORD_FILE SUB2API_CONSOLE_URL SUB2API_RUNTIME_IMAGE
export A6_ACTIVE_MODEL=fixture-bootstrap A6_ACTIVE_VENDOR=other A6_GROUP_ID=1 A6_CHANNEL_ID=1
export A6_BOOTSTRAP_NATIVE_BINDING=0
a6_e2e_state=$(mktemp -d)
chmod 755 "$a6_e2e_state"
export A6_CONTROLLER_STATE="$a6_e2e_state"
export A6_API_ORIGIN=http://127.0.0.1:8039 A6_MARKET_ORIGIN=http://127.0.0.1:8039
export A6_INFERENCE_BASE_URL=http://127.0.0.1:8039/v1

dc=(docker compose --env-file /dev/null)
cleanup() {
    "${dc[@]}" down --volumes --remove-orphans --timeout 5 >/dev/null
    rm -rf -- "$a6_e2e_state"
}
trap cleanup EXIT
if [[ "${E2E_SKIP_BUILD:-0}" != 1 ]]; then
    "${dc[@]}" build init
fi
"${dc[@]}" up -d --no-build --wait --wait-timeout 120 api observer e2e-market
python e2e/workbench.py --base "$WORKSPACE_PUBLIC_ORIGINS"
