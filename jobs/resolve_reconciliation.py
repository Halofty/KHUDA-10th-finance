"""미해결 잔고 대조 내역을 확인하고 운영자가 확인한 실제 잔고를 해결 기록으로 보존한다."""

import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys

from khuda_quant.execution.risk_gate import integer, valid_ticker
from khuda_quant.kis.kis_broker import KisBroker
from khuda_quant.market_day import KIS_ENV, KST
from khuda_quant.reporting.notifier import redact
from khuda_quant.store import db
from khuda_quant.store.locking import execution_lock, reconciliation_lock_path

ROOT = Path(__file__).resolve().parents[1]


def _normalize_positions(positions):
    if not isinstance(positions, dict) or any(
        not valid_ticker(ticker) or not integer(quantity) for ticker, quantity in positions.items()
    ):
        raise ValueError("6자리 종목코드별 0 이상의 정수 주 수량을 입력하세요")
    return {ticker: int(quantity) for ticker, quantity in positions.items() if quantity}


def _unique_fields(pairs):
    positions = dict(pairs)
    if len(positions) != len(pairs):
        raise ValueError("중복된 종목코드를 입력할 수 없습니다")
    return positions


def resolve(path, reconciliation_id, note, confirmed, *, env, broker_factory, clock):
    """리밸런싱·일일 점검이 진행되지 않을 때 확인한 현재 잔고로 해결한다."""
    with execution_lock(ROOT / "data" / "rebalance.lock") as order_lock:
        if not order_lock:
            raise ValueError("리밸런싱 또는 주문 정리가 진행 중입니다")
        with execution_lock(reconciliation_lock_path(path)) as daily_lock:
            if not daily_lock:
                raise ValueError("일일 점검 또는 잔고 해결이 진행 중입니다")
            with closing(db.connect(path)) as connection:
                record = next((row for row in db.open_reconciliations(connection)
                               if row["reconciliation_id"] == reconciliation_id), None)
                if record is None or record["run_status"] == "running":
                    raise ValueError("해결 가능한 대조 기록이 없거나 실행이 아직 종료되지 않았습니다")
                if db.has_unresolved_orders(connection):
                    raise ValueError("미완료 주문을 먼저 정리하고 체결 여부를 확인하세요")
                # 운영자가 HTS에서 확인한 전 종목 수량을 재조회한 KIS 잔고와 대조한다.
                try:
                    actual = _normalize_positions(broker_factory(KIS_ENV[env]).positions())
                except Exception as error:
                    raise RuntimeError(f"현재 잔고 조회 실패: {type(error).__name__}") from None
                if actual != confirmed:
                    raise ValueError("입력한 보유 수량과 현재 KIS 잔고가 다릅니다. HTS에서 다시 확인하세요")
                with db.transaction(connection):
                    db.resolve_reconciliation(connection, reconciliation_id, redact(note), actual, clock())


def main(argv=None, *, broker_factory=None, clock=lambda: datetime.now(KST)):
    parser = argparse.ArgumentParser(description="잔고 불일치 조회 및 운영자 해결 기록 (주문 전송 없음)")
    parser.add_argument("--env", choices=KIS_ENV, default="paper")
    parser.add_argument("--db", type=Path, help="기존 리밸런싱 SQLite 파일")
    parser.add_argument("--resolve", type=int, metavar="ID", help="해결할 대조 기록 ID. 생략하면 미해결 기록을 조회합니다")
    parser.add_argument("--note", help="HTS·체결 내역을 확인한 해결 사유")
    parser.add_argument("--positions", help='HTS에서 확인한 전체 보유 수량 JSON (예: {"069500": 3})')
    parser.add_argument("--confirm-live", action="store_true")
    args = parser.parse_args(argv)
    path = args.db or ROOT / "data" / f"operations-{args.env}.sqlite3"
    if not path.is_file():
        parser.error("기존 운영 DB 파일이 필요합니다")
    if args.resolve is None and (args.note is not None or args.positions is not None):
        parser.error("--note와 --positions는 --resolve ID와 함께 사용합니다")
    if args.resolve is not None:
        if args.resolve <= 0 or not args.note or not args.note.strip() or args.positions is None:
            parser.error("--resolve에는 양수 ID, --note 및 --positions가 필요합니다")
        if args.env == "live" and not args.confirm_live:
            parser.error("실전 DB를 해결 처리하려면 --confirm-live가 필요합니다")
        try:
            confirmed = _normalize_positions(json.loads(args.positions, object_pairs_hook=_unique_fields))
        except ValueError:
            parser.error("--positions는 중복 없는 종목코드별 정수 수량의 JSON 객체여야 합니다")

    try:
        if args.resolve is None:
            with closing(db.connect(path)) as connection:
                records = db.open_reconciliations(connection)
            for record in records:
                record["differences"] = json.loads(record["differences"])
            print(json.dumps(records, ensure_ascii=False, indent=2))
        else:
            broker_factory = KisBroker if broker_factory is None else broker_factory
            resolve(path, args.resolve, args.note, confirmed, env=args.env,
                    broker_factory=broker_factory, clock=clock)
            print(f"대조 기록 {args.resolve}번 해결 완료")
    except (ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error) as error:
        print(f"잔고 대조 기록 처리 실패: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
