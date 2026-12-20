"""운영자가 확인한 KPI 원자료를 운용 SQLite에 추가한다."""

import argparse
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from khuda_quant.execution.risk_gate import valid_ticker
from khuda_quant.store import db

ROOT = Path(__file__).resolve().parents[1]
KST = ZoneInfo("Asia/Seoul")
KINDS = ("scheduled", "stop_created", "stop_cleared", "incident", "slack_received", "manual_intervention",
         "recovery_started", "recovery_passed", "recovery_failed", "position_adjustment")


def main(argv=None):
    parser = argparse.ArgumentParser(description="예약, STOP, 장애, Slack 수신, 복구 시험 및 잔고 이동 시각 기록")
    parser.add_argument("kind", choices=KINDS)
    parser.add_argument("event_key", help="같은 예정 회차, 장애, STOP 구간 등을 연결하는 식별자")
    parser.add_argument("--at", required=True, help="시간대가 포함된 실제 발생 시각 또는 예정 실행 시각")
    parser.add_argument("--env", choices=("paper", "live"), default="paper")
    parser.add_argument("--db", type=Path, help="운용 SQLite 파일")
    parser.add_argument("--trial", action="store_true", help="별도 모의 시험에서 발생한 이벤트")
    parser.add_argument("--ticker", help="입출고 종목코드")
    parser.add_argument("--quantity", type=int, help="순입고 수량. 출고는 음수")
    args = parser.parse_args(argv)
    try:
        occurred = datetime.fromisoformat(args.at)
        if occurred.utcoffset() is None:
            raise ValueError
    except ValueError:
        parser.error("--at은 2026-12-21T15:00:00+09:00처럼 시간대를 포함해야 합니다")
    if not args.event_key.strip():
        parser.error("이벤트 식별자가 필요합니다")
    if args.kind == "position_adjustment":
        if not valid_ticker(args.ticker) or not args.quantity:
            parser.error("입출고에는 유효한 --ticker와 0이 아닌 --quantity가 필요합니다")
    elif args.ticker is not None or args.quantity is not None:
        parser.error("--ticker와 --quantity는 position_adjustment에 사용합니다")

    key = (args.env, args.event_key.strip(), args.kind)
    evidence = (occurred.astimezone(KST).isoformat(), int(args.trial), args.ticker, args.quantity)
    path = args.db or ROOT / "data" / f"operations-{args.env}.sqlite3"
    with closing(db.connect(path)) as connection, db.transaction(connection):
        connection.execute(
            "INSERT INTO kpi_operator_events "
            "(environment, event_key, kind, occurred_at, trial, ticker, quantity, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(environment, event_key, kind) DO NOTHING",
            (*key, *evidence, datetime.now(KST).isoformat()),
        )
        recorded = connection.execute(
            "SELECT occurred_at, trial, ticker, quantity FROM kpi_operator_events "
            "WHERE environment=? AND event_key=? AND kind=?", key,
        ).fetchone()
        if tuple(recorded) != evidence:
            parser.error("같은 식별자에 다른 근거가 이미 저장되어 있습니다")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
