# 평일 점검 [운용] — systemd daily.timer가 장 마감 뒤 실행, 주문은 내지 않음
# - 사후 대조(reconcile): KIS 잔고와 SQLite 비교, 불일치는 reconciliations에 open으로 기록
# - 감시: 오늘 예정된 리밸런싱에서 성공한 trade가 없으면 알림 (미실행·failed·skipped, plan만 성공한 경우 포함)
# - 일일 보고: 보유·평가금액·당일 주문·체결·미해결 불일치를 notifier로 전송

import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

from khuda_quant.data.fetchers import FdrFetcher
from khuda_quant.data.validators import validate_prices
from khuda_quant.execution.reconcile import reconcile
from khuda_quant.kis.kis_broker import KisBroker
from khuda_quant.market_day import is_rebalance_day, is_trading_day
from khuda_quant.reporting.notifier import Notifier
from khuda_quant.store import db
from khuda_quant.store.locking import execution_lock, reconciliation_lock_path

ROOT = Path(__file__).resolve().parents[1]
KST = ZoneInfo("Asia/Seoul")
KIS_ENV = {"paper": "demo", "live": "real"}


def scheduled_today(day):
    """현재 momentum과 같은 주 첫 거래일. 월요일이 휴장이면 다음 거래일로 넘어간다."""
    return is_rebalance_day(day)


def expected_positions(connection):
    """주문 전 수량에 해당 실행의 체결만 한 번 반영한다."""
    # B18. 운영자가 확인한 실잔고는 그 이후 새 주문이 생기기 전까지 대조 기준으로 사용한다.
    confirmed = db.manually_confirmed_positions(connection)
    if confirmed is not None:
        return confirmed
    # B12. 주문 요청이 있는 실행을 우선한다. 일부 체결 후 실패한 실행도 포함한다.
    # 주문 기록이 없으면 대조한 리밸런싱 잔고를 우선하고, 그 기록도 없으면 최근 잔고를 쓴다.
    last = connection.execute("""
        SELECT s.run_id
        FROM snapshots AS s
        JOIN runs AS r ON r.run_id = s.run_id
        WHERE r.job = 'rebalance'
        ORDER BY CASE
            WHEN EXISTS (SELECT 1 FROM order_plans AS p JOIN orders AS o ON o.plan_id = p.plan_id
                         WHERE p.run_id = s.run_id) THEN 2
            WHEN EXISTS (SELECT 1 FROM reconciliations AS c WHERE c.run_id = s.run_id) THEN 1
            ELSE 0
        END DESC, s.snapshot_id DESC
        LIMIT 1
    """).fetchone()
    if last is None:
        return None  # 이전 기록이 없다는 뜻이다. 보유 0주와 구분한다.
    run_id = last[0]
    positions = db.initial_positions(connection, run_id)
    if positions is None:
        return None
    for fill in db.fills_for_run(connection, run_id):
        ticker = fill["ticker"]
        change = fill["quantity"] if fill["side"] == "buy" else -fill["quantity"]
        positions[ticker] = positions.get(ticker, 0) + change
    return positions


def check_runs(connection, today, scheduled, notify):
    prefix = today.isoformat()
    # runs에는 시간대 포함 ISO 문자열을 저장하므로 한국 날짜로 변환해 비교한다.
    # plan 모드도 성공하면 ok다. 성공한 trade만 사후 대조 기록을 남기므로 그 유무로 구별한다.
    runs = [row[0] for row in connection.execute(
        "SELECT CASE WHEN status='ok' AND run_id NOT IN (SELECT run_id FROM reconciliations) "
        "THEN 'plan_ok' ELSE status END FROM runs WHERE job='rebalance' AND date(started_at, '+09:00')=?",
        (prefix,),
    )]
    if scheduled and "ok" not in runs:
        notify("error", f"rebalance_missed {prefix} {runs or ['not_run']}")
    return runs


def run_daily(connection, run_id, expected, actual, prices, expected_session, *, scheduled, notify, runs=None):
    """장 마감 뒤 계좌 수량·시세·실행 상태를 점검하고 보고한다."""
    today = datetime.now(KST).date()
    if not is_trading_day(today):
        return None
    prefix = today.isoformat()
    if runs is None:
        runs = check_runs(connection, today, scheduled, notify)

    if expected is None:
        notify("error", "잔고 대조 생략. SQLite에 기준 잔고 기록이 없습니다.")
    else:
        # reconcile이 넘기는 목록을 Notifier가 받는 이벤트와 문자열로 바꾼다.
        def mismatch(_event, details):
            notify("mismatch", json.dumps(details, ensure_ascii=False))
        reconcile(connection, run_id, expected, actual, notify=mismatch)

    latest = {}
    session = pd.Timestamp(expected_session)
    for ticker, bars in prices.items():
        problems = validate_prices(bars, end=session)
        if not problems and (not bars["ticker"].eq(ticker).all()
                             or pd.Timestamp(bars["date"].max()) != session):
            problems = ["wrong ticker or stale data"]
        if problems:
            notify("error", f"price_data_issue {ticker} {', '.join(problems)}")
        else:
            latest[ticker] = float(bars.loc[pd.to_datetime(bars["date"]).eq(session), "close"].iloc[0])
    for ticker in sorted(set(actual) - prices.keys()):
        notify("error", f"price_data_issue {ticker} no data")

    count_orders = connection.execute(
        "SELECT count(*) FROM orders WHERE date(requested_at, '+09:00') = ?", (prefix,),
    ).fetchone()[0]
    count_fills = connection.execute(
        "SELECT count(*) FROM fills WHERE date(filled_at, '+09:00') = ?", (prefix,),
    ).fetchone()[0]
    pending = connection.execute("SELECT count(*) FROM reconciliations WHERE status='open'").fetchone()[0]
    report = {
        "date": prefix, "positions": actual, "rebalance_statuses": runs or ["not_run"],
        "market_value": sum(qty * latest[t] for t, qty in actual.items()) if actual.keys() <= latest.keys() else None,
        "orders": count_orders, "fills": count_fills, "open_reconciliations": pending,
    }
    # 알림 모듈이 8자리 금액을 계좌번호로 가리지 않도록 표시할 때만 천 단위로 구분한다.
    message = report.copy()
    if message["market_value"] is not None:
        message["market_value"] = f'{message["market_value"]:,.0f}원'
    notify("daily_report", json.dumps(message, ensure_ascii=False))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="장 마감 후 잔고 대조와 일일 보고. 주문은 내지 않습니다.")
    parser.add_argument("--env", choices=KIS_ENV, default="paper")
    parser.add_argument("--settings", type=Path, default=ROOT / "config" / "settings.yaml")
    parser.add_argument("--db", type=Path, help="리밸런싱에 사용한 SQLite 파일")
    args = parser.parse_args(argv)
    settings = yaml.safe_load(args.settings.read_text(encoding="utf-8")) or {}
    if settings.get("paper_only") and args.env == "live":
        parser.error("모의 전용 설정을 실전 환경에서 사용할 수 없습니다")
    notify = Notifier(settings.get("notify")).send
    path = args.db or ROOT / "data" / f"operations-{args.env}.sqlite3"
    # 수동 잔고 해결 도중 이전 기준으로 새 불일치를 기록하지 않게 같은 DB의 잠금을 사용한다.
    with execution_lock(reconciliation_lock_path(path)) as acquired, closing(db.connect(path)) as connection:
        started = datetime.now(KST)
        day, run_id = started.date(), uuid4().hex
        db.start_run(connection, run_id, started, job="daily")
        if not acquired:
            db.finish_run(connection, run_id, "locked", datetime.now(KST), "RECONCILIATION_LOCKED")
            notify("error", "DAILY_RECONCILIATION_LOCKED")
            return 1
        try:
            if not is_trading_day(day):
                db.finish_run(connection, run_id, "skipped", datetime.now(KST), "MARKET_CLOSED")
                return 0
            scheduled = scheduled_today(day)
            # KIS가 응답하지 않는 날에도 실행 누락은 먼저 알린다.
            runs = check_runs(connection, day, scheduled, notify)
            expected = expected_positions(connection)
            # 잔고 수량만 조회한다. 매도 가능 수량이나 주문 API는 필요하지 않다.
            actual = KisBroker(KIS_ENV[args.env]).positions()
            prices = {}
            fetcher = FdrFetcher()
            for ticker in actual:
                try:
                    prices[ticker] = fetcher.fetch(ticker, day.isoformat(), day.isoformat()).data
                except Exception:
                    # 한 종목의 조회 실패가 다른 보유 종목의 점검을 막지 않도록 한다.
                    # 누락된 종목은 run_daily에서 알리고 평가금액은 미확인으로 남긴다.
                    continue
            report = run_daily(connection, run_id, expected, actual, prices, day,
                               scheduled=scheduled, notify=notify, runs=runs)
            if expected is None or report["market_value"] is None:
                db.finish_run(connection, run_id, "failed", datetime.now(KST), "DAILY_DATA_MISSING")
                return 1
        except Exception as exc:
            # API 응답·계좌 정보는 알림과 DB에 남기지 않는다.
            reason = f"DAILY_ERROR:{type(exc).__name__}"
            db.finish_run(connection, run_id, "failed", datetime.now(KST), reason)
            notify("error", reason)
            return 1
        db.finish_run(connection, run_id, "ok", datetime.now(KST))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
