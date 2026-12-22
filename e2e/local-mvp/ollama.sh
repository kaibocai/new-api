#!/usr/bin/env bash
# Native Ollama for the local MVP: loopback only, 8K context, one request at a
# time, one loaded model, Ollama cloud features off. See README.md (第 7 节).
#   ./ollama.sh serve    run the server in the foreground (Ctrl-C to stop)
#   ./ollama.sh start    run it in the background, log to ~/.ollama/serve.log
#   ./ollama.sh status   server version, downloaded and loaded models (no inference)
#   ./ollama.sh stop     stop the server listening on 127.0.0.1:11434
#   ./ollama.sh pull     download qwen3.5:9b (only model used by the MVP)
# OLLAMA_BIN overrides the binary (default: newest ~/.local/ollama-*/ollama, then PATH).
set -euo pipefail

bin=${OLLAMA_BIN:-$(ls -d "$HOME"/.local/ollama-*/ollama 2>/dev/null | sort -V | tail -1)}
bin=${bin:-$(command -v ollama || true)}
[[ -x "$bin" ]] || { echo "未找到 ollama，可设置 OLLAMA_BIN" >&2; exit 1; }

export OLLAMA_HOST=127.0.0.1:11434
export OLLAMA_CONTEXT_LENGTH=8192
export OLLAMA_NUM_PARALLEL=1
export OLLAMA_MAX_LOADED_MODELS=1
export OLLAMA_NO_CLOUD=1
model=qwen3.5:9b
api=http://$OLLAMA_HOST

case "${1:-status}" in
  serve) exec "$bin" serve ;;
  start)
    if curl -fsS --max-time 2 "$api/api/version" >/dev/null 2>&1; then echo "已在运行"; exit 0; fi
    mkdir -p "$HOME/.ollama"
    nohup "$bin" serve >>"$HOME/.ollama/serve.log" 2>&1 &
    for _ in $(seq 1 30); do curl -fsS --max-time 1 "$api/api/version" >/dev/null 2>&1 && break; sleep 1; done
    curl -fsS "$api/api/version"; echo
    ;;
  status)
    curl -fsS --max-time 3 "$api/api/version" || { echo "未运行"; exit 1; }
    echo
    "$bin" list
    echo "已加载到内存（ps）："
    "$bin" ps
    ;;
  stop)
    pids=$(lsof -nP -t -iTCP:11434 -sTCP:LISTEN || true)
    [[ -n "$pids" ]] && kill $pids && echo "已停止" || echo "未运行"
    ;;
  pull) "$bin" pull "$model" ;;
  *) sed -n '2,10p' "$0"; exit 2 ;;
esac
