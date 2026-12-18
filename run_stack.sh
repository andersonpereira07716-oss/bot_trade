#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p logs
if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

export PYTHONUNBUFFERED=1
export DRY_RUN="${DRY_RUN:-1}"
export BOT_API_KEY="${BOT_API_KEY:-dev-local-key-change-me}"

for f in logs/server.log logs/signer.log logs/bot.log; do
  if [ -f "$f" ] && [ "$(wc -c < "$f")" -gt 1048576 ]; then
    mv "$f" "${f}.1"
  fi
done

if [ "$DRY_RUN" = "0" ] && { [ "$BOT_API_KEY" = "dev-local-key-change-me" ] || [ -z "${BINANCE_API_KEY:-}" ] || [ -z "${BINANCE_API_SECRET:-}" ]; }; then
  echo "BLOQUEADO: DRY_RUN=0 exige BOT_API_KEY forte, BINANCE_API_KEY e BINANCE_API_SECRET." >&2
  exit 1
fi

python -u server.py > logs/server.log 2>&1 &
PID_SRV=$!
python -u api_signer.py > logs/signer.log 2>&1 &
PID_SIG=$!
python -u bot.py > logs/bot.log 2>&1 &
PID_BOT=$!

cleanup() {
  kill "$PID_SRV" "$PID_SIG" "$PID_BOT" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

sleep 1
for port in 8080 8090; do
  if python -c "import socket; s=socket.create_connection(('127.0.0.1',$port),timeout=1); s.close()" 2>/dev/null; then
    echo "[OK] Porta 127.0.0.1:$port respondendo"
  else
    echo "[FALHA] Porta 127.0.0.1:$port indisponível" >&2
  fi
done

echo "Stack rodando: UI http://127.0.0.1:8080 | Signer http://127.0.0.1:8090 (DRY_RUN=$DRY_RUN)"
wait

# --- TESTNET_ENV_LOADER_FINAL ---
if [ "${USE_TESTNET_ENV:-0}" = "1" ] && [ -f .env.testnet ]; then
  set -a && . ./.env.testnet && set +a
  export BOT_API_KEY BINANCE_TESTNET_API_KEY BINANCE_TESTNET_API_SECRET BINANCE_TESTNET_BASE_URL SIGNER_URL
fi
