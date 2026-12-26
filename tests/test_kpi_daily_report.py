"""일별·기간별 KPI를 실제 SQLite 스키마와 CLI로 검증한다."""

from contextlib import closing
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace

import yaml

from jobs import kpi_events, kpi_report
from khuda_quant.reporting.kpi_report import KST, METRICS, build_report
from khuda_quant.reporting.notifier import Notifier
from khuda_quant.store import db, kpi

DAY = date(2026, 10, 26)
SELL, BUY = "005930", "069500"


def at(day, hour, minute, second=0):
    return datetime.combine(day, time(hour, minute, second), KST)


# 판정 시각은 여기서 고정한다. config/kpi.yaml의 예약 시각이 바뀌어도 아래 시나리오(15시대)가 달라지지 않게
TIMES = {"order_start": "15:00", "order_end": "15:10", "pre_close_start": "15:16", "pre_close_end": "15:20",
         "daily_start": "15:40", "signal_due": None}


def configuration():
    config = kpi_report.load_config(kpi_report.DEFAULT_CONFIG)
    config["times"] = {**TIMES, "signal_due": "15:01"}
    config.update(max_quote_age_sec=30, portfolio_cash_field="dnca_tot_amt")
    return config


def observation(connection, run_id, kind, stamp, payload):
    kpi.record_observation(connection, run_id, kind, stamp, stamp, payload=payload)


def start(connection, day, mode, stamp, settings=None):
    run_id = f"{day}:{mode}"
    db.start_run(connection, run_id, stamp, job=mode)
    kpi.save_run_context(connection, run_id, day, "paper", mode, settings or {}, trigger="scheduled")
    return run_id


def add_event(connection, kind, key, stamp, *, trial=False, ticker=None, quantity=None):
    connection.execute(
        "INSERT INTO kpi_operator_events (environment, event_key, kind, occurred_at, recorded_at, trial, ticker, quantity) "
        "VALUES ('paper', ?, ?, ?, ?, ?, ?, ?)",
        (key, kind, stamp.isoformat(), stamp.isoformat(), trial, ticker, quantity),
    )


def seed_round(connection, day, quantity=10, bought=None):
    bought = quantity if bought is None else bought
    opened = at(day, 15, 0, 5)
    add_event(connection, "scheduled", str(day), at(day, 15, 0))
    run = start(connection, day, "trade", opened, {"fee_rate": 0, "sell_tax_rate": 0})
    db.save_targets(connection, run, [dict(as_of=day - timedelta(days=1), execution_date=day, ticker=ticker,
                                           target_weight=weight, strategy_version="mock")
                                      for ticker, weight in ((SELL, 0), (BUY, 1))])
    observation(connection, run, "initial_account", opened, {"positions": {SELL: quantity}, "cash_available": 0,
                "market_values": {SELL: quantity * 10000}, "reference_prices": {SELL: 10000, BUY: 10000},
                "cash": {"dnca_tot_amt": 0}})
    broker_rows = []
    for sequence, (ticker, side, filled) in enumerate(((SELL, "sell", quantity), (BUY, "buy", bought)), start=1):
        plan = {"ticker": ticker, "side": side, "quantity": quantity, "limit_price": 10000}
        plan["plan_id"] = db.save_plan(connection, run, plan)
        kpi.save_initial_plans(connection, [plan], {ticker: {"price": 10000}}, opened)
        stamp = at(day, 15, sequence)
        book = {"bid": 9995, "ask": 10005, "received_at": stamp.isoformat()}
        check = kpi.record_order_check(
            connection, plan, stamp, "new", [], {"price": 10000, "nav": 10000,
            "price_updated_at": stamp, "nav_updated_at": stamp}, cash=quantity * 10000, sellable=quantity, filled=0,
        )
        number = str(sequence)
        with db.transaction(connection):
            order = db.record_order_request(connection, plan["plan_id"], stamp)
            kpi.record_dispatch(connection, order, check, stamp, quantity, "ioc_limit", "initial", book=book)
            db.record_order_response(connection, order, "accepted", order_no=number, responded_at=stamp)
            if filled:
                db.record_cumulative_fill(connection, order, number, filled, filled * 10000, stamp)
            db.finish_plan(connection, plan["plan_id"])
        broker_rows.append(dict(order_no=number, orig_order_no="", ticker=ticker, side=side, qty=quantity, remaining_qty=0,
                                filled_qty=filled, filled_amt=filled * 10000, cancelled_qty=quantity - filled, rejected_qty=0,
                                order_date=stamp.strftime("%Y%m%d"), order_time=stamp.strftime("%H%M%S")))
    db.finish_run(connection, run, "ok", at(day, 15, 3))
    settled = start(connection, day, "settle", at(day, 15, 16))
    db.finish_run(connection, settled, "ok", at(day, 15, 17))
    positions = {BUY: bought} if bought else {}
    snapshot = {"positions": positions, "cash": {"dnca_tot_amt": (quantity - bought) * 10000}}
    pre_stamp = at(day, 15, 19)
    pre = start(connection, day, "pre_close", pre_stamp)
    observation(connection, pre, "orders", pre_stamp, broker_rows)
    observation(connection, pre, "positions", pre_stamp, snapshot)
    observation(connection, pre, "valuation", pre_stamp, {SELL: {"price": 10000}, BUY: {"price": 10000}})
    db.finish_run(connection, pre, "ok", pre_stamp)
    close_stamp = at(day, 15, 41)
    close = start(connection, day, "daily", close_stamp)
    observation(connection, close, "orders", close_stamp, broker_rows)
    observation(connection, close, "positions", close_stamp, snapshot)
    observation(connection, close, "position_check", close_stamp, {"expected": positions, "baseline_at": opened.isoformat()})
    db.finish_run(connection, close, "ok", close_stamp)


def test_all_fifteen_metrics_are_read_from_sqlite():
    with closing(db.connect(":memory:")) as connection:
        seed_round(connection, DAY)
        for name in configuration()["required_recovery_cases"]:
            add_event(connection, "recovery_started", name, at(DAY, 15, 10), trial=True)
            add_event(connection, "recovery_passed", name, at(DAY, 15, 19), trial=True)
        for trial, name, second in ((False, "live-paper-incident", 10), (True, "trial-incident", 20)):
            add_event(connection, "incident", name, at(DAY, 15, 10), trial=trial)
            add_event(connection, "slack_received", name, at(DAY, 15, 10, second), trial=trial)
        report = build_report(connection, "paper", DAY, DAY, configuration(), now=at(DAY, 16, 0))
    assert set(report["metrics"]) == set(METRICS)
    assert {key: metric["value"] for key, metric in report["metrics"].items()} == {
        "01": 0, "02": 0, "03": 0, "04": 0, "05": 0, "06": 0, "07": 0, "08": 100, "09": 100,
        "10": 0, "11": 100, "12": 100, "13": 100, "14": 100, "15": 1,
    }
    assert all(metric["status"] == "pass" for key, metric in report["metrics"].items() if key != "15")
    assert report["metrics"]["15"]["status"] == "fail" and report["days"][0]["metrics"]["15"]["status"] == "pass"
    assert report["trial_alerts"]["denominator"] == report["metrics"]["14"]["denominator"] == 1


def test_stock_orders_are_not_inav_checks():
    with closing(db.connect(":memory:")) as connection:
        seed_round(connection, DAY)
        connection.execute("UPDATE kpi_order_checks SET inputs=json_set(inputs, '$.etf', json('false'), '$.nav', NULL)")
        report = build_report(connection, "paper", DAY, DAY, configuration(), now=at(DAY, 16, 0))
    assert report["metrics"]["04"]["status"] == "not_applicable"  # 주식 주문은 iNAV가 없어 위반으로 세지 않는다
    assert report["metrics"]["05"]["denominator"] == report["metrics"]["01"]["denominator"] == 2



def test_order_above_the_planned_quantity_fails_and_saved_plan_passes_without_deadline():
    with closing(db.connect(":memory:")) as connection:
        seed_round(connection, DAY)
        config = {**configuration(), "times": TIMES}  # signal_due 없음: 11은 신호·계획 저장 여부만 본다
        assert build_report(connection, "paper", DAY, DAY, config, now=at(DAY, 16, 0))["metrics"]["11"]["value"] == 100
        connection.execute("UPDATE kpi_order_checks SET inputs=json_set(inputs, '$.approved_quantity', 1)")
        report = build_report(connection, "paper", DAY, DAY, config, now=at(DAY, 16, 0))
    assert report["metrics"]["05"]["status"] == "fail" and report["metrics"]["05"]["value"] == 2


def test_orders_placed_outside_the_system_do_not_hold_back_fill_metrics():
    # 12/22: 계좌에서 직접 낸 385590 매도와 그 정정이 03을 미달, 01·07·08·09를 잠정으로 만들었다
    manual = [dict(order_no="9001", orig_order_no="", ticker="385590", side="sell", qty=5, remaining_qty=5, filled_qty=0,
                   filled_amt=0, cancelled_qty=0, rejected_qty=0),
              dict(order_no="9002", orig_order_no="9001", ticker="385590", side="sell", qty=5, remaining_qty=0, filled_qty=0,
                   filled_amt=0, cancelled_qty=0, rejected_qty=0)]
    with closing(db.connect(":memory:")) as connection:
        seed_round(connection, DAY)
        connection.execute("UPDATE kpi_observations SET payload=json_insert(payload, '$[#]', json(?), '$[#]', json(?)) "
                           "WHERE kind='orders'", [json.dumps(row) for row in manual])
        report = build_report(connection, "paper", DAY, DAY, configuration(), now=at(DAY, 16, 0))
    assert {key: report["metrics"][key]["status"] for key in ("01", "03", "07", "08", "09")} == dict.fromkeys(
        ("01", "03", "07", "08", "09"), "pass")
    assert report["days"][0]["pre_close"]["remaining_qty"] == 0


def test_weight_error_is_half_the_total_absolute_difference():
    # 목표 10주 중 6주만 사면 주식 60%·현금 40%. 계획(주식 100%)에서 40%p가 현금으로 옮겨 갔다 (절댓값 합 80의 절반)
    with closing(db.connect(":memory:")) as connection:
        seed_round(connection, DAY, quantity=10, bought=6)
        report = build_report(connection, "paper", DAY, DAY, configuration(), now=at(DAY, 16, 0))
    assert report["metrics"]["10"]["value"] == 40 and report["metrics"]["10"]["status"] == "fail"


def test_weight_error_uses_buys_recalculated_after_sells():
    # 매도 전 현금 0원이라 최초 매수 계획은 0주, 매도 대금으로 다시 계산한 10주를 전량 매수했다. 계획대로 샀으므로 오차는 0
    with closing(db.connect(":memory:")) as connection:
        seed_round(connection, DAY, quantity=10)
        connection.execute("UPDATE kpi_initial_plans SET quantity=0 "
                           "WHERE plan_id IN (SELECT plan_id FROM order_plans WHERE side='buy')")
        report = build_report(connection, "paper", DAY, DAY, configuration(), now=at(DAY, 16, 0))
    assert report["metrics"]["10"]["value"] == 0 and report["metrics"]["10"]["status"] == "pass"


def test_alert_receipt_has_no_deadline():
    with closing(db.connect(":memory:")) as connection:
        seed_round(connection, DAY)
        add_event(connection, "incident", "late", at(DAY, 15, 5))
        add_event(connection, "slack_received", "late", at(DAY, 15, 55))  # 50분 뒤라도 받은 기록이 있으면 수신
        add_event(connection, "incident", "lost", at(DAY, 15, 6))          # 받은 기록이 없으면 미수신
        report = build_report(connection, "paper", DAY, DAY, configuration(), now=at(DAY, 16, 0))
    metric = report["metrics"]["14"]
    assert (metric["numerator"], metric["denominator"], metric["status"]) == (1, 2, "fail")


def test_unset_quote_age_is_shown_only_when_metric_04_is_unmeasurable():
    with closing(db.connect(":memory:")) as connection:
        seed_round(connection, DAY)
        config = {**configuration(), "max_quote_age_sec": None}
        etf = build_report(connection, "paper", DAY, DAY, config, now=at(DAY, 16, 0))
        connection.execute("UPDATE kpi_order_checks SET inputs=json_set(inputs, '$.etf', json('false'), '$.nav', NULL)")
        stock = build_report(connection, "paper", DAY, DAY, config, now=at(DAY, 16, 0))
    line = "미설정 (config/kpi.yaml, 04 측정 불가 원인): 시세 유효시간"
    assert line in kpi_report._slack_summary(etf, etf["days"][0])           # ETF 주문: 04 측정 불가 → 표시
    assert "미설정" not in kpi_report._slack_summary(stock, stock["days"][0])  # 주식만: 04 해당 없음 → 표시 안 함

def test_week_end_slack_adds_weekly_totals(tmp_path):
    path, friday = tmp_path / "operations-paper.sqlite3", DAY + timedelta(days=4)
    with closing(db.connect(path)) as connection:
        seed_round(connection, DAY)
        seed_round(connection, friday)
    messages = []
    notifier = Notifier({"channel": "slack", "on": ["kpi_report"]},
                        environ={"SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T/B/fake"},
                        post=lambda url, *, json, **kw: messages.append(json["text"]) or SimpleNamespace(status_code=200))
    config = tmp_path / "kpi.yaml"
    config.write_text(yaml.safe_dump({**yaml.safe_load(kpi_report.DEFAULT_CONFIG.read_text(encoding="utf-8")), "times": TIMES, "report_from": None}),
                      encoding="utf-8")
    kpi_report.publish_after_daily(path, "paper", f"{friday}:daily", notifier, config_path=config, now=at(friday, 16, 0))
    assert f"[주간 {DAY}~{friday}]" in messages[0] and "01 중복 전송: 0 / 4건 (통과)" in messages[0]
    assert "15 무인 실행: 최장 2회 · 성공 2/2회" in messages[0] and "[전체" not in messages[0]


def test_period_uses_totals_and_does_not_credit_missing_scheduled_round():
    other = DAY + timedelta(days=7)
    with closing(db.connect(":memory:")) as connection:
        seed_round(connection, DAY, quantity=10, bought=10)
        add_event(connection, "scheduled", "missed", at(DAY + timedelta(days=2), 15, 0))
        seed_round(connection, other, quantity=30, bought=15)
        report = build_report(connection, "paper", DAY, other, configuration(), now=at(other, 16, 0))
    assert report["metrics"]["09"]["status"] == "unmeasurable"
    assert report["metrics"]["09"]["value"] == Decimal("81.25")
    assert report["metrics"]["09"]["numerator"] == 650000 and report["metrics"]["09"]["denominator"] == 800000
    assert report["unattended"] == dict(status="fail", current=1, longest=1, successes=2, scheduled=3)


def test_non_rebalance_daily_checks_and_position_adjustment():
    day = DAY + timedelta(days=1)
    stamp = at(day, 15, 41)
    with closing(db.connect(":memory:")) as connection:
        run = start(connection, day, "daily", stamp)
        observation(connection, run, "orders", stamp, [])
        observation(connection, run, "positions", stamp, {"positions": {BUY: 5}})
        observation(connection, run, "position_check", stamp, {"expected": {BUY: 3}, "baseline_at": at(DAY, 15, 0).isoformat()})
        add_event(connection, "position_adjustment", "transfer-1", at(day, 10, 0), ticker=BUY, quantity=2)
        report = build_report(connection, "paper", day, day, configuration(), now=at(day, 16, 0))
    assert report["metrics"]["02"]["value"] == report["metrics"]["03"]["value"] == 0
    assert report["metrics"]["07"]["status"] == report["metrics"]["15"]["status"] == "not_applicable"


def test_daily_recovery_does_not_erase_pre_close_unconfirmed_order():
    with closing(db.connect(":memory:")) as connection:
        seed_round(connection, DAY)
        connection.execute("UPDATE orders SET responded_at=? WHERE order_no='2'", (at(DAY, 15, 21).isoformat(),))
        observation_row = connection.execute(
            "SELECT observation_id, payload FROM kpi_observations WHERE run_id=? AND kind='orders'", (f"{DAY}:pre_close",)
        ).fetchone()
        snapshot = [row for row in json.loads(observation_row["payload"]) if row["order_no"] != "2"]
        connection.execute("UPDATE kpi_observations SET payload=? WHERE observation_id=?",
                           (json.dumps(snapshot), observation_row["observation_id"]))
        report = build_report(connection, "paper", DAY, DAY, configuration(), now=at(DAY, 16, 0))
    assert report["days"][0]["pre_close"]["unconfirmed_orders"] == 1
    assert report["days"][0]["daily_orders"]["unconfirmed_orders"] == 0
    assert report["metrics"]["03"]["status"] == "fail"
    assert report["metrics"]["09"]["value"] == 100


def test_cli_json_and_save_only_changed_results(tmp_path, capsys):
    path = tmp_path / "operations-paper.sqlite3"
    with closing(db.connect(path)) as connection:
        seed_round(connection, DAY)
    args = ["--date", DAY.isoformat(), "--db", str(path), "--json", "--save"]
    assert kpi_report.main(args) == kpi_report.main(args) == 0
    reports = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert reports[0] == reports[1] and reports[0]["metrics"]["09"]["value"] == "100"
    assert kpi_events.main(["incident", "incident-1", "--at", at(DAY, 15, 0).isoformat(), "--db", str(path)]) == 0
    assert kpi_report.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["metrics"]["14"]["status"] == "fail"  # 수신 기록이 없는 장애는 기한과 상관없이 미수신
    with closing(db.connect(path)) as connection:
        assert [row[0] for row in connection.execute("SELECT revision FROM kpi_report_revisions ORDER BY revision")] == [1, 2]


def test_daily_slack_report_is_saved_before_post_and_skips_identical_revision(tmp_path):
    path = tmp_path / "operations-paper.sqlite3"
    with closing(db.connect(path)) as connection:
        seed_round(connection, DAY)
    messages = []

    def post(url, *, json, **kwargs):
        with closing(db.connect(path)) as connection:
            assert connection.execute("SELECT count(*) FROM kpi_report_revisions").fetchone()[0] == 1
        messages.append(json["text"])
        return SimpleNamespace(status_code=200)

    notifier = Notifier({"channel": "slack", "on": ["kpi_report"]},
                        environ={"SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T/B/fake"}, post=post)
    config = tmp_path / "kpi.yaml"
    config.write_text(yaml.safe_dump({**yaml.safe_load(kpi_report.DEFAULT_CONFIG.read_text(encoding="utf-8")), "times": TIMES}),
                      encoding="utf-8")
    for _ in range(2):
        kpi_report.publish_after_daily(path, "paper", f"{DAY}:daily", notifier, config_path=config, now=at(DAY, 16, 0))
    assert len(messages) == 1 and f"[kpi_report] {DAY}" in messages[0]
    # KPI 표에 옮겨 적는 형태: 15개 지표 한 줄씩
    assert "01 중복 전송: 0 / 2건 (통과)" in messages[0] and "03 미체결 확인: 0주 / 0건 (통과)" in messages[0]
    assert "09 목표 주문 완료율: 100.0% (통과)" in messages[0] and "15 무인 실행: 성공 · 1회" in messages[0]
    assert "[주간" not in messages[0]  # 월요일은 그 주의 마지막 거래일이 아니다
    with closing(db.connect(path)) as connection:
        payload = json.loads(connection.execute("SELECT payload FROM kpi_report_revisions").fetchone()[0])
    assert payload["days"][0]["metrics"]["15"]["status"] == "pass"


def test_report_is_saved_without_webhook_and_pre_close_is_excluded(tmp_path):
    path = tmp_path / "operations-paper.sqlite3"
    with closing(db.connect(path)) as connection:
        seed_round(connection, DAY)
    calls = []
    notifier = Notifier({"channel": "slack", "on": ["kpi_report"]}, environ={}, post=lambda *a, **kw: calls.append(a))
    kpi_report.publish_after_daily(path, "paper", f"{DAY}:pre_close", notifier, now=at(DAY, 16, 0))
    with closing(db.connect(path)) as connection:
        assert connection.execute("SELECT count(*) FROM kpi_report_revisions").fetchone()[0] == 0
    kpi_report.publish_after_daily(path, "paper", f"{DAY}:daily", notifier, now=at(DAY, 16, 0))
    with closing(db.connect(path)) as connection:
        assert connection.execute("SELECT count(*) FROM kpi_report_revisions").fetchone()[0] == 1
    assert calls == []
