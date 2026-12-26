#!/usr/bin/env bash
# 기존 모멘텀 예약을 끄고 코어-새틀라이트 예약을 켠다. 사용법: install-core-satellite.sh paper|live
set -euo pipefail

environment="${1:-}"
case "$environment" in
  paper) live="" ;;
  live) live=" --confirm-live" ;;
  *) echo "사용법: $0 paper|live" >&2; exit 1 ;;
esac
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
if [[ ! "$project_dir" =~ ^[A-Za-z0-9._/-]+$ ]]; then
  echo "프로젝트 경로에는 영문·숫자·._/-만 쓸 수 있습니다: $project_dir" >&2
  exit 1
fi
if [[ ! -x "$project_dir/.venv/bin/python" || ! -d "$project_dir/core_satellite/data" ]]; then
  echo "uv sync를 실행하고 core_satellite/data를 먼저 준비하세요." >&2
  exit 1
fi
if [[ "$environment" == live ]] && grep -q '^paper_only: true' "$project_dir/config/core_satellite.yaml"; then
  echo "config/core_satellite.yaml이 모의 전용(paper_only)입니다." >&2
  exit 1
fi
systemctl --user show-environment >/dev/null

# 데이터.py는 pandas 3 미만이 필요해 별도 가상환경을 쓴다.
[[ -x "$project_dir/core_satellite/.venv/bin/python" ]] || uv venv --python 3.12 "$project_dir/core_satellite/.venv"
uv pip install --python "$project_dir/core_satellite/.venv/bin/python" -r "$project_dir/core_satellite/requirements.txt"

mkdir -p "$unit_dir"
rendered="$(mktemp -d)"
trap 'rm -rf "$rendered"' EXIT
timers=(core-satellite.timer core-satellite-data.timer core-satellite-capture.timer core-satellite-daily.timer)
for timer in "${timers[@]}"; do
  for name in "$timer" "${timer%.timer}.service"; do
    sed -e "s|@PROJECT@|$project_dir|g" -e "s|@ENV@|$environment|g" -e "s|@LIVE@|$live|g" \
      "$project_dir/deploy/systemd/$name" >"$rendered/$name"
    cp --backup=numbered "$rendered/$name" "$unit_dir/$name"  # 고쳐 쓰던 파일이 있으면 name.~1~로 남긴다
  done
done
systemctl --user daemon-reload
# 기존 모멘텀은 목표에 없는 보유 종목을 모두 판다. 먼저 끄고, 끄지 못하면 새 예약도 켜지 않는다.
for timer in rebalance.timer rebalance-settle.timer kpi-pre-close.timer daily.timer; do
  if [[ -e "$unit_dir/$timer" ]]; then systemctl --user disable --now "$timer"; fi
done
systemctl --user enable --now "${timers[@]}"
systemctl --user list-timers --all "${timers[@]}"
echo "로그아웃 후에도 실행하려면 loginctl enable-linger를 설정하세요."
