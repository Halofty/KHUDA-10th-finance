# 평일 점검 [운용] — systemd daily.timer가 장 마감 뒤 실행, 주문은 내지 않음
# - 사후 대조(reconcile): KIS 잔고와 SQLite 비교, 불일치는 reconciliations에 open으로 기록
# - 감시: 오늘 예정된 리밸런싱이 runs에 없거나 failed면 알림 (예정 시각에 실행되지 않은 것을 잡는다)
# - 일일 보고: 보유·평가금액·당일 주문·체결·미해결 불일치를 notifier로 전송

from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from khuda_quant.data.validators import validate_prices
from khuda_quant.execution.reconcile import reconcile
from khuda_quant.market_day import is_trading_day


def run_daily(connection, run_id, expected, actual, prices, expected_session, *, scheduled, notify):
    """장 마감 뒤 계좌 수량·시세·실행 상태를 점검하고 보고한다."""
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    if not is_trading_day(today):
        return None
    reconcile(connection, run_id, expected, actual, notify=notify)
    latest = {}
    session = pd.Timestamp(expected_session)
    for ticker, bars in prices.items():
        problems = validate_prices(bars, end=session)
        if problems or pd.Timestamp(bars["date"].max()) != session:
            notify("price_data_issue", {"ticker": ticker, "problems": problems or ["stale data"]})
        else:
            latest[ticker] = float(bars.loc[pd.to_datetime(bars["date"]).eq(session), "close"].iloc[0])
    for ticker in sorted(set(actual) - prices.keys()):
        notify("price_data_issue", {"ticker": ticker, "problems": ["no data"]})

    prefix = today.isoformat()
    # runs에는 시간대 포함 ISO 문자열을 저장하므로 한국 날짜로 변환해 비교한다.
    day_filter = "date(STARTED_AT, '+09:00') = ?"
    runs = [row[0] for row in connection.execute(
        f"SELECT status FROM runs WHERE job='rebalance' AND {day_filter}", (prefix,),
    )]
    if scheduled and (not runs or ("ok" not in runs and "failed" in runs)):
        notify("rebalance_missed", {"date": prefix, "statuses": runs or ["not_run"]})
    count_orders = connection.execute(
        "SELECT count(*) FROM orders WHERE date(requested_at, '+09:00') = ?", (prefix,),
    ).fetchone()[0]
    count_fills = connection.execute(
        "SELECT count(*) FROM fills WHERE date(filled_at, '+09:00') = ?", (prefix,),
    ).fetchone()[0]
    pending = connection.execute("SELECT count(*) FROM reconciliations WHERE status='open'").fetchone()[0]
    report = {
        "date": prefix, "positions": actual, "rebalance_statuses": runs or ["not_run"],
        "market_value": sum(quantity * latest[t] for t, quantity in actual.items()) if actual.keys() <= latest.keys() else None,
        "orders": count_orders, "fills": count_fills, "open_reconciliations": pending,
    }
    notify("daily_report", report)
    return report
