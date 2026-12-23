#!/usr/bin/env bash
# Start a fake Ollama + the app with fake GPU data, then run the browser smoke test.
set -euo pipefail
cd "$(dirname "$0")/../.."
PY="${PYTHON:-python3}"
D="$(mktemp -d)"
$PY -m tests.fake_ollama 11999 >"$D/ollama.log" 2>&1 &
P1=$!
LAI_DATA_DIR="$D" LAI_OLLAMA_URL=http://127.0.0.1:11999 LAI_NVIDIA_SMI="$PWD/tests/fixtures/nvidia-smi" \
  LAI_OLLAMA_LOG_CMD="$PWD/tests/fixtures/ollama-log" LAI_OLLAMA_MODELS_DIR="$D" LAI_PROXY_ENABLED=1 LAI_PROXY_PORT=11998 \
  LAI_ADMIN_USER=admin LAI_ADMIN_PASSWORD=een-lang-wachtwoord $PY -m lokaleai.main >"$D/app.log" 2>&1 &
P2=$!
# Wait until both are gone: the next run needs the same ports.
trap 'kill $P1 $P2 2>/dev/null || true; wait || true' EXIT
for _ in $(seq 1 30); do curl -fsS http://127.0.0.1:8095/healthz >/dev/null 2>&1 && break; sleep 0.5; done
for c in Media Reports; do
  curl -fsS -H "X-Client-Name: $c" http://127.0.0.1:11998/api/generate -d '{"model":"llama3.1:8b","prompt":"x","stream":false}' >/dev/null
done
PYTHON="$PY" node tests/ui/smoke.js || { cat "$D/app.log" | tail -40; exit 1; }
if grep -q Traceback "$D/app.log"; then cat "$D/app.log"; exit 1; fi
