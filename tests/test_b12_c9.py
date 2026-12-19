"""flow-check.md 9-4·9-6. 예시 시세와 임시 DB만 사용한다."""

from contextlib import closing
from datetime import datetime, timedelta
import sys

import pandas as pd
import pytest

from jobs import daily, fetch_krx_inputs
from khuda_quant.data.fetchers import FdrFetcher
from khuda_quant.data.krx_fetchers import verify_turnover
from khuda_quant.store import db

if __package__:
    from .test_services import MONDAY, WINNERS, flow
else:
    from test_services import MONDAY, WINNERS, flow


@pytest.mark.parametrize("followup", ["plan", "trade"])
def test_b12_later_run_without_orders_preserves_mismatch(flow, tmp_path, monkeypatch, followup):
    """거래 후 잔고가 1주 줄었다. 조회하거나 다음 주문이 차단돼도 알림이 나와야 한다."""
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (MONDAY + timedelta(minutes=40)).astimezone(tz)

    monkeypatch.setattr(daily, "datetime", FixedClock)
    first = flow()
    assert first.status == "ok"
    with closing(db.connect(tmp_path / "t.sqlite3")) as con:
        before = daily.expected_positions(con)
        actual = dict(before)
        actual[WINNERS[0]] -= 1
        last_id = con.execute("SELECT max(snapshot_id) FROM snapshots").fetchone()[0]
        second = flow(followup, held=actual, cash=first.broker.cash, start=MONDAY + timedelta(minutes=5))
        assert not second.broker.orders
        assert con.execute("SELECT max(snapshot_id) FROM snapshots").fetchone()[0] > last_id
        expected = daily.expected_positions(con)
        assert expected == before
        messages = []
        db.start_run(con, "close", MONDAY + timedelta(minutes=40), job="daily")
        prices = {t: FdrFetcher().fetch(t, "2026-10-26", "2026-10-26").data for t in actual}
        daily.run_daily(con, "close", expected, actual, prices, MONDAY.date(), scheduled=True,
                        notify=lambda name, message: messages.append(name))
        assert "mismatch" in messages
        assert con.execute("SELECT status FROM reconciliations WHERE run_id='close'").fetchone()[0] == "open"


def save_run(con, key, minute, qty, filled=0):
    started = MONDAY + timedelta(minutes=minute)
    ticker = WINNERS[0]
    db.start_run(con, key, started)
    db.save_snapshot(con, key, started, dict(positions={ticker: qty}, cash_available=500, market_values={ticker: 100*qty}))
    with db.transaction(con):
        plan = db.save_plan(con, key, dict(ticker=ticker, side="buy", quantity=3))
        if filled:
            order = db.record_order_request(con, plan, started)
            db.record_order_response(con, order, "accepted", order_no=key, responded_at=started)
            db.record_fill(con, order, key, dict(quantity=filled, price=100, fill_seq="1", filled_at=started.isoformat()))
    partial = 0 < filled < 3
    db.finish_run(con, key, "failed" if partial else "ok", started, "PARTIAL" if partial else None)


def test_b12_latest_order_includes_partial_failure():
    with closing(db.connect(":memory:")) as con:
        save_run(con, "first", 0, 2, filled=3)
        save_run(con, "partial", 1, 5, filled=1)
        save_run(con, "plan", 2, 4)
        assert daily.expected_positions(con) == {WINNERS[0]: 6}


def test_b12_no_orders_uses_latest_snapshot():
    with closing(db.connect(":memory:")) as con:
        assert daily.expected_positions(con) is None
        save_run(con, "older", 0, 10)
        save_run(con, "newer", 1, 9)
        assert daily.expected_positions(con) == {WINNERS[0]: 9}


def test_c9_cutoff_day_is_allowed():
    bars = pd.DataFrame({"traded_value": [100, 1000]}, index=pd.to_datetime(["2026-10-23", "2026-10-26"]))
    assert verify_turnover(bars, ["2026-10-23"], 500, "mean", as_of="2026-10-23") == (100, False)


def test_c9_future_dates_reported_even_when_unsorted():
    dates = ["2026-10-27", "2026-10-26", "2026-10-23"]
    bars = pd.DataFrame({"traded_value": [1200, 1000, 100]}, index=pd.to_datetime(dates))
    with pytest.raises(ValueError, match="2026-10-23.*2026-10-26.*2026-10-27"):
        verify_turnover(bars, dates, 500, "mean", as_of="2026-10-23")


def test_c9_command_stops_before_external_calls(tmp_path, monkeypatch, capsys):
    etfs, sessions = tmp_path / "etfs.csv", tmp_path / "sessions.csv"
    etfs.write_text("ticker\n005930\n", encoding="utf-8")
    sessions.write_text("date\n2026-10-23\n2026-10-26\n", encoding="utf-8")
    monkeypatch.setattr(fetch_krx_inputs, "KrxFetcher", lambda: pytest.fail("KRX 호출 전 중단 필요"))
    monkeypatch.setattr(sys, "argv", [
        "fetch_krx_inputs.py", "--start", "2026-10-23", "--end", "2026-10-26",
        "--as-of", "2026-10-23", "--kospi200-code", "1028", "--etfs", str(etfs),
        "--sessions", str(sessions), "--vkospi-csv", str(tmp_path / "v.csv"),
        "--output", str(tmp_path / "out"), "--minimum-won", "500", "--statistic", "mean",
    ])
    with pytest.raises(SystemExit) as exc:
        fetch_krx_inputs.main()
    assert exc.value.code == 2
    assert "2026-10-26" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
