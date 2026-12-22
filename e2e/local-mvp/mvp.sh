#!/usr/bin/env bash
# Local MVP control script. See README.md (Chinese usage guide).
#   ./mvp.sh [up]     build from this checkout, start, seed demo channel once
#   ./mvp.sh status   container state and whether first-time setup is pending
#   ./mvp.sh logs     follow New API logs
#   ./mvp.sh ollama   add the optional channel to native Ollama (qwen3.5:9b) once
#   ./mvp.sh failover optional primary/backup demo (separate instance only, README 第 11 节)
#   ./mvp.sh fault primary|backup ok|503|500   switch a demo mock's injected fault
#   ./mvp.sh stop     stop containers, keep data
#   ./mvp.sh down     remove containers, keep data (PostgreSQL volume, env file)
#   ./mvp.sh destroy  remove containers, data volume and the generated env file
# MVP_INSTANCE (default local-mvp) selects an isolated instance: its own compose
# project, data volume, env file and port (MVP_PORT, default 18080, fixed at
# first start).
set -euo pipefail
cd "$(dirname "$0")"

instance=${MVP_INSTANCE:-local-mvp}
env_file=".env.${instance}"
project="newapi-${instance}"

if [[ ! -f "$env_file" ]]; then
  # Random local-only secrets, never printed. Owner read/write only.
  (
    umask 077
    {
      echo "MVP_PORT=${MVP_PORT:-18080}"
      echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)"
      echo "SESSION_SECRET=$(openssl rand -hex 32)"
      echo "CRYPTO_SECRET=$(openssl rand -hex 32)"
    } > "$env_file"
  )
fi
port=$(sed -n 's/^MVP_PORT=//p' "$env_file")
compose=(docker compose -p "$project" --env-file "$env_file" -f docker-compose.yml)
# The failover demo's mocks belong to every command of an instance that enabled it.
grep -q '^FAILOVER=1$' "$env_file" && compose+=(--profile failover)
url="http://127.0.0.1:${port}"

setup_state() {
  if curl -fsS --max-time 5 "$url/api/setup" | grep -q '"root_init":true'; then
    echo "已初始化：用你设置的管理员账号登录 $url/login"
  else
    echo "尚未初始化：打开 $url/setup 自行设置管理员用户名和密码"
  fi
}

case "${1:-up}" in
  up)
    "${compose[@]}" up -d --build --wait postgres redis mock-upstream new-api
    seeded=$("${compose[@]}" exec -T postgres psql -U newapi -d newapi -v ON_ERROR_STOP=1 -q -f /seed/seed.sql 2>&1)
    echo "$seeded" | sed -n 's/.*NOTICE: *//p'
    if [[ "$seeded" == *"seed: applied"* ]]; then
      # New API loads channels and options into memory at startup.
      "${compose[@]}" restart new-api
    fi
    "${compose[@]}" up -d --wait
    echo "控制台和 API 入口（经 Envoy，仅本机）：$url"
    setup_state
    ;;
  status)
    "${compose[@]}" ps
    setup_state
    ;;
  logs) "${compose[@]}" logs -f new-api ;;
  ollama)
    # Optional channel to the native Ollama on this Mac (see ollama.sh).
    "${compose[@]}" exec -T postgres psql -U newapi -d newapi -v ON_ERROR_STOP=1 -q -f - < seed-ollama.sql 2>&1 \
      | sed -n 's/.*NOTICE: *//p'
    echo "New API 会在 60 秒内自动加载新渠道和价格"
    ;;
  failover)
    # Optional primary/backup demo. Sets the site-wide RetryTimes, so it is
    # kept off the default instance.
    if [[ "$instance" == local-mvp ]]; then
      echo "故障切换演示会修改全站重试次数，请在单独实例运行：MVP_INSTANCE=failover MVP_PORT=18083 $0 up && MVP_INSTANCE=failover $0 failover" >&2
      exit 2
    fi
    grep -q '^FAILOVER=1$' "$env_file" || echo "FAILOVER=1" >> "$env_file"
    "${compose[@]}" --profile failover up -d --wait mock-primary mock-backup
    "${compose[@]}" exec -T postgres psql -U newapi -d newapi -v ON_ERROR_STOP=1 -q -f - < seed-failover.sql 2>&1 \
      | sed -n 's/.*NOTICE: *//p'
    echo "New API 会在 60 秒内自动加载演示渠道、价格和重试次数"
    ;;
  fault)
    # ./mvp.sh fault primary|backup ok|500|503|...  (failover demo only)
    [[ "${2:-}" =~ ^(primary|backup)$ && "${3:-}" =~ ^(ok|[1-5][0-9][0-9])$ ]] \
      || { echo "用法：$0 fault primary|backup ok|503|500|..." >&2; exit 2; }
    "${compose[@]}" exec -T new-api wget -qO- "http://mock-$2:8080/_fault/$3"; echo
    ;;
  stop) "${compose[@]}" stop ;;
  down) "${compose[@]}" down --remove-orphans ;;
  destroy)
    "${compose[@]}" down -v --remove-orphans
    rm -f "$env_file"
    ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac
