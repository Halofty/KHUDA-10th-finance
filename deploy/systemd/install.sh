#!/usr/bin/env bash
# Linux 사용자 systemd에 모의 plan, 주문 정리, 장중 KPI 조회 및 일일 점검 timer를 설치한다.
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
value = project.as_posix()
if any(char in value for char in "\r\n\\\"*?[]"):
    raise SystemExit("systemd 경로에 사용할 수 없는 특수 문자가 있습니다")
# WorkingDirectory/EnvironmentFile은 전체 경로를 읽고 ExecStart는 명령 인자를 구분한다.
escaped = value.replace("%", "%%")
target.mkdir(parents=True, exist_ok=True)
units = {}
for name in ("rebalance.service", "rebalance.timer", "rebalance-settle.service", "rebalance-settle.timer",
             "daily.service", "daily.timer", "kpi-pre-close.service", "kpi-pre-close.timer"):
    template = (project / "deploy" / "systemd" / name).read_text(encoding="utf-8")
    destination = target / name
    rendered = template.replace("@PROJECT@", escaped)
    if destination.exists():
        existing = destination.read_text(encoding="utf-8")
        # 배포했던 기본 unit의 이전 버전도 갱신할 수 있다.
        compatible = {rendered}
        if name in {"rebalance.service", "rebalance-settle.service", "daily.service"}:
            compatible.add(rendered.replace(" --trigger scheduled", "").replace(" --kpi-report", ""))
        if name == "rebalance.service":
            added = {"Wants=network-online.target", "After=network-online.target",
                     "OnFailure=rebalance-settle.service", "TimeoutStopSec=300"}
            previous = rendered.replace(" --trigger scheduled", "")
            compatible.add("".join(line for line in previous.splitlines(keepends=True) if line.rstrip("\n") not in added))
        # 이전 기본 unit도 갱신한다: 15:00 기준이던 것(plan 포함), 12/21 모의 시험 때 10:30 기준으로 옮겼던 것.
        # 지금 기본은 12/22 모의 시험용 12:30 기준이다 (잠깐 쓴 12:00 기준도 갱신). 15:00으로 되돌릴 때는 new/old를 뒤집는다.
        times = {"12:30:00": ("15:00:00", "10:30:00", "12:00:00"), "12:46:00": ("15:16:00", "10:46:00", "12:16:00"),
                 "12:48:30": ("15:18:30", "10:48:30", "12:18:30"), "13:10:00": ("15:40:00", "11:10:00", "12:40:00")}
        compatible |= {text.replace("--mode trade", "--mode plan") for text in compatible}
        for new, olds in times.items():
            compatible |= {text.replace(new, old) for text in compatible for old in olds}
        if existing not in compatible:
            raise SystemExit(f"기존 설정을 먼저 확인하세요: {destination}")
    units[destination] = rendered
for destination, rendered in units.items():
    destination.write_text(rendered, encoding="utf-8")
PY

systemctl --user daemon-reload
systemctl --user enable --now rebalance.timer rebalance-settle.timer daily.timer kpi-pre-close.timer
systemctl --user list-timers rebalance.timer rebalance-settle.timer daily.timer kpi-pre-close.timer
echo "로그아웃 후에도 실행하려면 서버 권한을 확인하고 loginctl enable-linger를 설정하세요."
