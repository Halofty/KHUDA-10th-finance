#!/usr/bin/env bash
# 보기 전용 대시보드를 켜 둔다. 주문·점검 예약은 건드리지 않는다. 사용법: install-dashboard.sh paper|live
set -euo pipefail

environment="${1:-}"
if [[ "$environment" != paper && "$environment" != live ]]; then echo "사용법: $0 paper|live" >&2; exit 1; fi
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
if [[ ! "$project_dir" =~ ^[A-Za-z0-9._/-]+$ || ! -x "$project_dir/.venv/bin/python" ]]; then
  echo "경로는 영문·숫자·._/-만 쓸 수 있고, uv sync를 먼저 실행해야 합니다: $project_dir" >&2; exit 1
fi
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$unit_dir"
sed -e "s|@PROJECT@|$project_dir|g" -e "s|@ENV@|$environment|g" \
  "$project_dir/deploy/systemd/core-satellite-dashboard.service" >"$unit_dir/core-satellite-dashboard.service"
systemctl --user daemon-reload
systemctl --user enable core-satellite-dashboard.service
systemctl --user restart core-satellite-dashboard.service
echo "http://localhost:8787 (서버 안에서만 열림). 내 컴퓨터: ssh -N -L 8787:localhost:8787 사용자@서버"
