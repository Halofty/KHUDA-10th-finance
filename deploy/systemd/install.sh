#!/usr/bin/env bash
# Linux 사용자 systemd에 모의 계좌 plan 및 일일 조회 timer를 설치한다.
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
python="$project_dir/.venv/bin/python"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
if [[ ! -x "$python" ]]; then
  echo "프로젝트 폴더에서 uv sync를 먼저 실행하세요." >&2
  exit 1
fi
if ! systemctl --user show-environment >/dev/null; then
  echo "사용자 systemd 세션이 필요합니다." >&2
  exit 1
fi

"$python" - "$project_dir" "$unit_dir" <<'PY'
from pathlib import Path
import sys

project, target = map(Path, sys.argv[1:])
value = str(project)
if any(char in value for char in "\r\n\\\"*?[]"):
    raise SystemExit("systemd 경로에 사용할 수 없는 특수 문자가 있습니다")
# WorkingDirectory/EnvironmentFile은 전체 경로를 읽고 ExecStart는 명령 인자를 구분한다.
escaped = value.replace("%", "%%")
target.mkdir(parents=True, exist_ok=True)
units = {}
for name in ("rebalance.service", "rebalance.timer", "daily.service", "daily.timer"):
    template = (project / "deploy" / "systemd" / name).read_text(encoding="utf-8")
    destination = target / name
    rendered = template.replace("@PROJECT@", escaped)
    if destination.exists() and destination.read_text(encoding="utf-8") != rendered:
        raise SystemExit(f"기존 설정을 먼저 확인하세요: {destination}")
    units[destination] = rendered
for destination, rendered in units.items():
    destination.write_text(rendered, encoding="utf-8")
PY

systemctl --user daemon-reload
systemctl --user enable --now rebalance.timer daily.timer
systemctl --user list-timers rebalance.timer daily.timer
echo "로그아웃 후에도 실행하려면 서버 권한을 확인하고 loginctl enable-linger를 설정하세요."
