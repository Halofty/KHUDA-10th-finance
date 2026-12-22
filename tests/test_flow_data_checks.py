"""B9, C2, C4, C5. 예시 거래일과 가짜 계좌로 확인하며 주문과 외부 통신은 하지 않는다."""

from contextlib import closing
from datetime import date, datetime, timedelta
import json
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

from jobs import daily, fetch_prices, kpi_events
from khuda_quant.data.fetchers import FdrFetcher
from khuda_quant.execution.order_planner import plan_orders
from khuda_quant.reporting.notifier import Notifier
from khuda_quant.store import db

if __package__:
    from .test_services import MONDAY, flow
else:
    from test_services import MONDAY, flow


NOW = datetime.fromisoformat("2026-10-26T15:40:00+09:00")
A, B = "005930", "0138D0"


@pytest.mark.parametrize("b", ["0.5", "0.5000000000000002", "0.500000000001"])
def test_c2_sum_tolerance(b):
    rows = plan_orders("test", {A: 0.5, B: b}, {}, {A: 100, B: 100}, 1000, 1000)
    assert {r[2]: r[4] for r in rows} == {A: 5, B: 5}


@pytest.mark.parametrize("weights", [{A: 0.5, B: "0.5000000000011"}, {A: 1.0000000000000002},
                                      {A: 0.7, B: 0.5}, {A: -0.2}, {A: float("nan")}])
def test_c2_invalid_weights(weights):
    with pytest.raises(ValueError):
        plan_orders("test", weights, {}, {A: 100, B: 100}, 1000, 1000)


@pytest.mark.parametrize("ticker", ["0138d0", "0138D", "0138D00", "0138-0", "０１３８Ｄ０"])
def test_c4_invalid_ticker(ticker):
    with pytest.raises(ValueError):
        FdrFetcher.transform_query(ticker, "2026-10-26", "2026-10-26")


def raw(ticker, start, end):
    return pd.DataFrame([[100, 110, 90, 105, 20]], index=pd.to_datetime([end]),
                        columns=["Open", "High", "Low", "Close", "Volume"])


def test_c4_price_command(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["fetch_prices.py", A, B, "--start", "2026-10-26",
                                      "--end", "2026-10-26", "--output", str(tmp_path)])
    monkeypatch.setattr("khuda_quant.data.fetchers.fdr.DataReader", raw)
    fetch_prices.main()
    for ticker in (A, B):
        bars = pd.read_parquet(tmp_path / "std" / f"{ticker}_2026-10-26_2026-10-26.parquet")
        assert bars.ticker.tolist() == [ticker]


def test_c5_import():
    from jobs import fetch_krx_inputs
    from khuda_quant.data.krx_fetchers import KrxFetcher
    assert fetch_krx_inputs.KrxFetcher is KrxFetcher


def test_turnover_sessions_are_cut_off_at_signal_date():
    from khuda_quant.data.krx_fetchers import verify_turnover
    bars = pd.DataFrame({"traded_value": [100, 1000]},
                        index=pd.to_datetime(["2026-10-23", "2026-10-26"]))
    assert verify_turnover(bars, ["2026-10-23"], 500, "mean", as_of="2026-10-23") == (100, False)
    with pytest.raises(ValueError, match="기준일"):
        verify_turnover(bars, ["2026-10-23", "2026-10-26"], 500, "mean", as_of="2026-10-23")


def test_daily_baseline_preserves_partial_trade_after_plan(tmp_path):
    with closing(db.connect(tmp_path / "baseline.sqlite3")) as con:
        with db.transaction(con):
            db.start_run(con, "trade", NOW)
            db.save_snapshot(con, "trade", NOW,
                             {"positions": {A: 3}, "cash_available": 1000, "market_values": {A: 300}})
            plan_id = db.save_plan(con, "trade", {"ticker": A, "side": "buy", "quantity": 2})
            order_id = db.record_order_request(con, plan_id, NOW)
            db.record_order_response(con, order_id, "accepted", order_no="N1")
            db.record_cumulative_fill(con, order_id, "N1", 1, 100, NOW)
            db.finish_run(con, "trade", "failed", NOW, "PARTIAL_FILL")
            db.start_run(con, "plan-only", NOW)
            db.save_snapshot(con, "plan-only", NOW,
                             {"positions": {A: 2}, "cash_available": 1000, "market_values": {A: 200}})
            db.finish_run(con, "plan-only", "skipped", NOW, "PLAN_GATE_BLOCKED")
        assert daily.expected_positions(con) == {A: 4}


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz)


@pytest.fixture
def account(monkeypatch, tmp_path):
    class Broker:
        def __init__(self, env):
            assert env == "demo"

        def positions(self):
            return {A: 3}

        def order_observation(self, day):
            return []

        def quote(self, ticker):
            return {"price": 105, "quote_received_at": Clock.now(daily.KST).isoformat()}

    monkeypatch.setattr(daily, "datetime", Clock)
    monkeypatch.setattr(daily, "KisBroker", Broker)
    monkeypatch.setattr("khuda_quant.data.fetchers.fdr.DataReader", raw)
    path = tmp_path / "paper.sqlite3"
    settings = tmp_path / "settings.yaml"
    settings.write_text("notify: {channel: stdout}", encoding="utf-8")
    with closing(db.connect(path)) as con:
        yield con, ["--db", str(path), "--settings", str(settings)]


@pytest.mark.parametrize("statuses,scheduled,alert", [
    ([], True, True), (["failed"], True, True), (["ok"], True, False),
    (["skipped", "ok"], True, False), (["skipped"], False, False), (["skipped"], True, True),
])
def test_b9_missing_run(account, statuses, scheduled, alert):
    con, _ = account
    messages = []
    for i, status in enumerate(statuses):
        db.start_run(con, str(i), NOW)
        db.finish_run(con, str(i), status, NOW, "TEST" if status == "skipped" else None)
        if status == "ok":  # 성공한 trade는 사후 대조 기록을 남긴다
            db.record_reconciliation(con, str(i), NOW, [])
    daily.check_runs(con, NOW.date(), scheduled, Notifier(environ={}, output=messages.append).send)
    assert bool(messages) == alert
    if alert:
        assert messages[0].startswith("[error] rebalance_missed")


@pytest.mark.parametrize("runs,alert", [
    ([("plan", MONDAY)], True), ([("plan", MONDAY), ("trade", MONDAY.replace(hour=15, minute=20))], True),
    ([("plan", MONDAY), ("trade", MONDAY)], False),
])
def test_b9_plan_is_not_a_rebalance(flow, tmp_path, runs, alert):
    # 실제 리밸런싱이 남긴 기록으로 확인한다. 15:20의 trade는 주문 시간이 지나 건너뛴다.
    for mode, start in runs:
        flow(mode, start=start)
    messages = []
    with closing(db.connect(tmp_path / "t.sqlite3")) as con:
        daily.check_runs(con, MONDAY.date(), True, Notifier(environ={}, output=messages.append).send)
    assert bool(messages) == alert


def seed(con):
    before = NOW - timedelta(minutes=40)
    db.start_run(con, "r", before)
    db.save_snapshot(con, "r", before, dict(positions={A: 1}, cash_available=500, market_values={A: 100}))
    with db.transaction(con):
        plan = db.save_plan(con, "r", dict(ticker=A, side="buy", quantity=2))
        for kind, number in [("new", "001"), ("revise", "002")]:
            order = db.record_order_request(con, plan, before, kind=kind)
            db.record_order_response(con, order, "accepted", order_no=number, responded_at=before)
            db.record_fill(con, order, number, dict(quantity=1, price=100, fill_seq="1", filled_at=before.isoformat()))
    db.save_snapshot(con, "r", NOW, dict(positions={A: 3}, cash_available=300, market_values={A: 315}))
    db.record_reconciliation(con, "r", NOW, [])
    db.finish_run(con, "r", "ok", NOW)


def test_b9_entry_point_and_two_fills(account, capsys):
    con, args = account
    seed(con)
    assert daily.main(args) == 0
    output = capsys.readouterr().out.strip()
    assert output.startswith("[daily_report] ")
    report = json.loads(output.removeprefix("[daily_report] "))
    assert report["market_value"] == "315원" and report["positions"] == {A: 3}
    assert report["open_reconciliations"] == 0
    assert report["orders"] == report["fills"] == 2
    assert con.execute("SELECT status FROM runs WHERE job='daily'").fetchone()[0] == "ok"
    evidence = {row[0]: json.loads(row[1]) for row in con.execute("SELECT kind, payload FROM kpi_observations")}
    assert evidence == {"orders": [], "positions": {"positions": {A: 3}},
                        "position_check": {"expected": {A: 3}, "differences": 0, "baseline_at": MONDAY.isoformat()}}


@pytest.mark.parametrize("daily_failed, slack_status", [(False, 200), (True, 200), (False, 500)])
def test_daily_finishes_before_kpi_slack_publication(account, monkeypatch, daily_failed, slack_status):
    con, args = account
    seed(con)
    posts = []
    outcome = "failed" if daily_failed else "ok"

    def post(url, *, json, **kwargs):
        assert con.execute("SELECT status FROM runs WHERE job='daily'").fetchone()[0] == outcome
        assert con.execute("SELECT count(*) FROM kpi_report_revisions").fetchone()[0] == 1
        posts.append(json["text"])
        return SimpleNamespace(status_code=slack_status)

    def make_notifier(config, **_):  # incidents 등 추가 인자는 이 시험과 무관
        return Notifier({"channel": "slack", "on": ["kpi_report"]},
                        environ={"SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T/B/fake"}, post=post)

    monkeypatch.setattr(daily, "Notifier", make_notifier)
    if daily_failed:
        def failed_positions(self):
            raise RuntimeError("가상 조회 실패")

        monkeypatch.setattr(daily.KisBroker, "positions", failed_positions)
    assert daily.main([*args, "--kpi-report"]) == int(daily_failed)
    assert len(posts) == 1 and "[kpi_report]" in posts[0]
    assert con.execute("SELECT status FROM runs WHERE job='daily'").fetchone()[0] == outcome


def test_pre_close_capture_distinguishes_empty_orders_from_failed_query(account, monkeypatch):
    con, args = account
    monkeypatch.setattr(Clock, "now", staticmethod(lambda tz: NOW.replace(hour=15, minute=19)))
    assert daily.main([*args, "--capture", "pre-close"]) == 0

    def failed(*args):
        raise RuntimeError("응답 원문에 계좌가 있을 수 있음")

    monkeypatch.setattr(daily.KisBroker, "order_observation", failed)
    assert daily.main([*args, "--capture", "pre-close"]) == 1
    rows = con.execute(
        "SELECT o.payload, o.error_code, o.observed_at FROM kpi_observations o "
        "JOIN kpi_run_contexts c USING (run_id) WHERE c.mode='pre_close' AND o.kind='orders' ORDER BY observation_id"
    )
    assert [tuple(row) for row in rows] == [("[]", None, "2026-10-26T15:19:00+09:00"),
                                          (None, "RuntimeError", "2026-10-26T15:19:00+09:00")]


def test_kpi_operator_events_keep_independent_incident_and_slack_times(tmp_path):
    path = tmp_path / "paper.sqlite3"
    incident = ["incident", "test-1", "--at", "2026-10-26T06:12:00Z", "--trial", "--db", str(path)]
    received = ["slack_received", "test-1", "--at", "2026-10-26T15:12:03+09:00", "--trial", "--db", str(path)]
    assert kpi_events.main(incident) == kpi_events.main(received) == kpi_events.main(incident) == 0
    with pytest.raises(SystemExit):
        kpi_events.main([*incident, "--at", "2026-10-26T15:12:01+09:00"])
    with closing(db.connect(path)) as con:
        assert [tuple(row) for row in con.execute(
            "SELECT kind, occurred_at, trial FROM kpi_operator_events ORDER BY occurred_at"
        )] == [("incident", "2026-10-26T15:12:00+09:00", 1), ("slack_received", "2026-10-26T15:12:03+09:00", 1)]


def test_b9_mismatch_and_stale_price(account):
    con, _ = account
    db.start_run(con, "daily", NOW, "daily")
    output = []
    old = FdrFetcher().fetch(A, "2026-10-23", "2026-10-23").data
    report = daily.run_daily(con, "daily", {A: 2}, {A: 3}, {A: old}, NOW.date(),
                             scheduled=False, notify=Notifier(environ={}, output=output.append).send)
    assert report["market_value"] is None
    assert [m.split()[0] for m in output] == ["[mismatch]", "[error]", "[daily_report]"]
    assert con.execute("SELECT status FROM reconciliations").fetchone()[0] == "open"


def test_b9_no_snapshot(account, capsys):
    con, args = account
    assert daily.main(args) == 1
    assert "기준 잔고" in capsys.readouterr().out
    assert con.execute("SELECT count(*) FROM reconciliations").fetchone()[0] == 0


def test_b9_missing_price(account, monkeypatch, capsys):
    con, args = account
    seed(con)
    def failed(*args):
        raise RuntimeError("secret")
    monkeypatch.setattr(FdrFetcher, "fetch", failed)
    assert daily.main(args) == 1
    output = capsys.readouterr().out
    assert "secret" not in output and "price_data_issue" in output and '"market_value": null' in output


def test_b9_failed_broker(account, monkeypatch, capsys):
    con, args = account
    def failed(*args):
        raise RuntimeError("secret")
    monkeypatch.setattr(daily, "KisBroker", failed)
    assert daily.main(args) == 1
    output = capsys.readouterr().out
    assert "secret" not in output and "rebalance_missed" in output and "DAILY_ERROR" in output
    assert con.execute("SELECT status FROM runs WHERE job='daily'").fetchone()[0] == "failed"


def test_b9_market_closed(account, monkeypatch):
    con, args = account
    monkeypatch.setattr(Clock, "now", staticmethod(lambda tz: NOW - timedelta(days=1)))
    monkeypatch.setattr(daily, "KisBroker", lambda *args: pytest.fail("휴장일에는 잔고 조회 금지"))
    assert daily.main(args) == 0
    assert con.execute("SELECT status FROM runs WHERE job='daily'").fetchone()[0] == "skipped"


def test_b9_after_holiday():
    assert daily.scheduled_today(date(2026, 3, 3))
    assert not daily.scheduled_today(date(2026, 3, 4))
    assert daily.scheduled_today(date(2026, 3, 4), {"strategy": {"params": {"rebalance": "daily"}}})  # 주기가 daily면 매 거래일


def test_b9_value_not_redacted(account):
    con, _ = account
    output = []
    bars = FdrFetcher().transform_data(raw(A, "", "2026-10-26"), A).data
    daily.run_daily(con, "test", {A: 100000}, {A: 100000}, {A: bars}, NOW.date(),
                    scheduled=False, notify=Notifier(environ={}, output=output.append).send)
    assert "10,500,000원" in output[-1]
