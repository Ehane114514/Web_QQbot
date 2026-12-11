#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [[ "${1:-}" == "docker" ]]; then
  shift || true
  cmd="${1:-sandbox}"
  [[ -f .env ]] || cp .env.example .env
  case "$cmd" in
    sandbox)
      docker compose up -d --build --wait
      ;;
    snowluma)
      docker compose -f compose.yml -f compose.snowluma.yml up -d --build --wait
      ;;
    napcat)
      docker compose -f compose.yml -f compose.napcat.yml up -d --build --wait
      ;;
    down)
      docker compose -f compose.yml -f compose.snowluma.yml -f compose.napcat.yml down
      exit 0
      ;;
    logs)
      docker compose logs -f --tail=100
      exit 0
      ;;
    token)
      docker compose exec -T app cat /data/ui_token
      echo
      exit 0
      ;;
    *)
      echo "用法: ./start_web.sh docker [sandbox|snowluma|napcat|down|logs|token]"
      exit 1
      ;;
  esac
  port="$(grep -E '^QQBOT_WEB_PORT=' .env 2>/dev/null | cut -d= -f2 || true)"
  port="${port:-39765}"
  echo "Web QQBot 已启动: http://127.0.0.1:${port}/"
  echo "查看管理员令牌:   docker compose exec -T app cat /data/ui_token"
  exit 0
fi

exec python3 run_web.py "$@"
