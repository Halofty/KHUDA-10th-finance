"""코어-새틀라이트의 KRX 데이터를 전 거래일까지 갱신한다 [운용]. 주문은 내지 않는다.

데이터.py는 pandas 3 미만이 필요해 전용 가상환경(core_satellite/.venv)에서 실행한다.
갱신 전에 상태/와 data/를 data/backups/core_satellite/날짜/에 하루 한 번 복사한다."""

import argparse
from datetime import datetime
import os
from pathlib import Path
import shutil
import subprocess

import yaml

from khuda_quant.market_day import KIS_ENV, KST, ROOT, is_trading_day
from khuda_quant.reporting.notifier import Notifier
from khuda_quant.store import kpi
from khuda_quant.store.locking import execution_lock

CODE = ROOT / "core_satellite"


def backup(code: Path, target: Path):
    # ponytail: 하루 약 48MB씩 쌓이고 지우지 않는다. 오래 운용하면 지난 날짜를 정리한다
    if target.exists():
        return
    partial = target.with_name(target.name + ".tmp")
    for name in ("상태", "data"):
        if (code / name).exists():
            shutil.copytree(code / name, partial / name, dirs_exist_ok=True)
    partial.rename(target)


def refresh(notify, *, code=CODE, backups=ROOT / "data" / "backups" / "core_satellite", day, run=subprocess.run):
    try:
        backup(code, backups / day.isoformat())
        done = run([str(code / ".venv" / "bin" / "python"), "데이터.py"], cwd=code, capture_output=True, text=True, timeout=600)
        lines = (done.stdout if done.returncode == 0 else done.stderr).strip().splitlines()
        message, failed = lines[-1] if lines else "출력 없음", done.returncode != 0
    except (OSError, subprocess.SubprocessError, shutil.Error) as error:
        message, failed = type(error).__name__, True
    for key in ("KRX_ID", "KRX_PW"):  # pykrx는 로그인 ID를 출력한다
        if os.environ.get(key):
            message = message.replace(os.environ[key], "[REDACTED]")
    if failed:
        notify("error", f"코어-새틀라이트 데이터 갱신 실패. 15:00 전에 다시 실행하세요: {message}")
        return 1
    print(message)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="코어-새틀라이트 KRX 데이터 갱신")
    parser.add_argument("--env", choices=KIS_ENV, default="paper", help="실패 기록을 남길 운용 DB")
    args = parser.parse_args(argv)
    day = datetime.now(KST).date()
    if not is_trading_day(day):
        return 0
    settings = yaml.safe_load((ROOT / "config" / "core_satellite.yaml").read_text(encoding="utf-8"))
    notifier = Notifier(settings.get("notify"), incidents=kpi.incident_recorder(
        ROOT / "data" / f"operations-{args.env}.sqlite3", args.env))
    with execution_lock(ROOT / "data" / "rebalance.lock") as acquired:  # 주문 실행이 읽는 동안 바꾸지 않는다
        if not acquired:
            notifier.send("skip", "코어-새틀라이트 데이터 갱신: 다른 실행이 진행 중")
            return 1
        return refresh(notifier.send, day=day)


if __name__ == "__main__":
    raise SystemExit(main())
