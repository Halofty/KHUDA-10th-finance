"""정리 예약과 장애 알림을 임시 DB 및 가상 서비스로 점검한다."""

from configparser import ConfigParser
from contextlib import closing
from datetime import datetime
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from jobs import rebalance
from khuda_quant.kis import services as services_module
from khuda_quant.reporting.notifier import Notifier, format_order_number, redact
from khuda_quant.store import db
from khuda_quant.store.locking import execution_lock


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime.fromisoformat("2026-12-21T15:16:00+09:00")


@pytest.fixture
def options(tmp_path):
    messages = []
    return dict(settings={}, db_path=tmp_path / "operations.sqlite3", lock_path=tmp_path / "rebalance.lock",
                stop_path=tmp_path / "STOP", clock=lambda: NOW,
                notifier=Notifier(environ={}, output=messages.append)), messages


@pytest.mark.parametrize("stamp", ["2026-12-21T15:16:00+09:00", "2026-12-20T15:16:00+09:00",
                                  "2028-01-03T15:16:00+09:00"])
def test_settle_without_pending_orders_needs_no_service_or_calendar(options, stamp):
    args, messages = options
    result = rebalance.run_rebalance(None, **{**args, "clock": lambda: datetime.fromisoformat(stamp)}, mode="settle")
    assert result.status == "ok" and not messages


def test_cli_settle_works_before_strategy_is_configured(tmp_path, monkeypatch, capsys):
    settings = tmp_path / "settings.yaml"
    settings.write_text('order_window: "09:15~15:10"\n', encoding="utf-8")
    monkeypatch.setattr(rebalance, "ROOT", tmp_path)
    monkeypatch.setattr(services_module, "KisBroker", lambda *_: pytest.fail("KIS 호출 금지"))
    assert rebalance.main(["--mode", "settle", "--settings", str(settings)]) == 0
    assert "status=ok" in capsys.readouterr().out


def test_persistent_settle_recovers_previous_day_even_outside_calendar(options):
    args, messages = options
    with closing(db.connect(args["db_path"])) as connection, db.transaction(connection):
        db.start_run(connection, "prior", NOW)
        db.save_snapshot(connection, "prior", NOW,
                         {"positions": {}, "cash_available": 20000, "market_values": {}})
        plan_id = db.save_plan(connection, "prior", {"ticker": "069500", "side": "buy", "quantity": 2})
        order_id = db.record_order_request(connection, plan_id, NOW)
        db.record_order_response(connection, order_id, "accepted", order_no="0000027562")

    class PriorDayBroker:
        def find_orders(self, ticker, side, day):
            assert (ticker, side, day) == ("069500", "buy", "20261221")
            return [{"order_no": "0000027562", "orig_order_no": "", "org_no": "12345", "qty": 2,
                     "filled_qty": 1, "filled_amt": 10000, "remaining_qty": 1,
                     "cancelled_qty": 0, "rejected_qty": 0}]

        def holdings(self):
            return {"069500": {"qty": 1}}

    later = datetime.fromisoformat("2028-01-03T10:00:00+09:00")
    adapter = services_module.KisServices("demo", {}, settle_only=True, broker=PriorDayBroker(),
                                           clock=lambda: later, sleep=lambda _: None)
    result = rebalance.run_rebalance(adapter, **{**args, "clock": lambda: later}, mode="settle")
    assert result.status == "ok"
    with closing(db.connect(args["db_path"])) as connection:
        assert not db.needs_order_recovery(connection)
        assert db.filled_quantity_for_plan(connection, plan_id) == 1
        assert connection.execute("SELECT status FROM reconciliations WHERE run_id='prior'").fetchone()[0] == "resolved"
    assert any("INTERRUPTED_PREVIOUS_RUN" in message for message in messages)


def test_locked_settle_does_not_mark_active_run_as_interrupted(options):
    args, messages = options
    with closing(db.connect(args["db_path"])) as connection:
        db.start_run(connection, "active-run", NOW)
    with execution_lock(args["lock_path"]) as acquired:
        assert acquired
        result = rebalance.run_rebalance(None, **args, mode="settle")
    assert result.status == "locked" and result.reason == "EXECUTION_LOCKED" and not messages
    with closing(db.connect(args["db_path"])) as connection:
        assert connection.execute("SELECT status FROM runs WHERE run_id='active-run'").fetchone()[0] == "running"


def test_interrupted_runs_are_reported_once_after_lock_is_acquired(options):
    args, messages = options
    with closing(db.connect(args["db_path"])) as connection:
        db.start_run(connection, "dead-1", NOW)
        db.start_run(connection, "dead-2", NOW)
        db.start_run(connection, "daily", NOW, job="daily")
    assert rebalance.run_rebalance(None, **args, mode="settle").status == "ok"
    assert messages == ["[error] INTERRUPTED_PREVIOUS_RUN 이전 실행 2건 강제 종료 확인"]
    assert rebalance.run_rebalance(None, **args, mode="settle").status == "ok"
    assert len(messages) == 1
    with closing(db.connect(args["db_path"])) as connection:
        assert [tuple(row) for row in connection.execute(
            "SELECT run_id,status,skip_reason FROM runs WHERE run_id IN ('dead-1','dead-2','daily') ORDER BY run_id"
        )] == [("daily", "running", None), ("dead-1", "failed", "INTERRUPTED_PREVIOUS_RUN"),
               ("dead-2", "failed", "INTERRUPTED_PREVIOUS_RUN")]


def seed_pending_orders(path):
    with closing(db.connect(path)) as connection, db.transaction(connection):
        db.start_run(connection, "previous", NOW)
        plan = db.save_plan(connection, "previous", {"ticker": "069500", "side": "buy", "quantity": 10})
        order = db.record_order_request(connection, plan, NOW)
        db.record_order_response(connection, order, "accepted", order_no="0000027562")
        db.record_cumulative_fill(connection, order, "0000027562", 3, 30000, NOW)
        revised = db.record_order_request(connection, plan, NOW, kind="revise")
        db.record_order_response(connection, revised, "accepted", order_no="9876543210")
        db.record_cumulative_fill(connection, revised, "9876543210", 1, 10000, NOW)
        cancel = db.record_order_request(connection, plan, NOW, kind="cancel")
        db.record_order_response(connection, cancel, "accepted", order_no="0000099999")
        unknown = db.save_plan(connection, "previous", {"ticker": "102970", "side": "sell", "quantity": 2})
        request = db.record_order_request(connection, unknown, NOW)
        db.record_order_response(connection, request, "unknown")
        completed = db.save_plan(connection, "previous", {"ticker": "091160", "side": "buy", "quantity": 1})
        request = db.record_order_request(connection, completed, NOW)
        db.record_order_response(connection, request, "accepted", order_no="0000020000")
        db.record_cumulative_fill(connection, request, "0000020000", 1, 10000, NOW)
        db.finish_plan(connection, completed)
        db.finish_run(connection, "previous", "failed", NOW, "UNRESOLVED_ORDERS")


@pytest.mark.parametrize(("mode", "status", "event"), [("settle", "failed", "error"), ("plan", "skipped", "skip")])
def test_unresolved_alert_includes_plan_total_and_latest_execution_order(options, mode, status, event):
    args, messages = options
    seed_pending_orders(args["db_path"])
    services = SimpleNamespace(broker_env="demo", settle=lambda *_a, **_kw: None,
                               refresh_prices=lambda *_: pytest.fail("전략 계산 금지"),
                               target_weights=lambda *_: None, account=lambda *_: None, order_plans=lambda *_: None)
    result = rebalance.run_rebalance(services, **args, mode=mode)
    assert (result.status, result.reason) == (status, "UNRESOLVED_ORDERS")
    assert messages == [f"[{event}] UNRESOLVED_ORDERS\n"
                        "069500 매수 10주 중 4주 체결 기록, 6주 미확인. 주문번호 98765-43210 → HTS에서 확인·취소\n"
                        "102970 매도 2주 중 0주 체결 기록, 2주 미확인. 주문번호 접수 여부 모름 → HTS에서 확인·취소"]


def test_order_number_format_does_not_change_general_secret_masking():
    assert format_order_number("0000027562", {}) == "27562"
    assert redact(format_order_number("9876543210", {}), {}) == "98765-43210"
    assert format_order_number("1234567890", {"KIS_ACCT_STOCK": "1234567890"}) == "[REDACTED]"
    assert redact("계좌 1234567890", {}) == "계좌 [REDACTED]"


def test_systemd_settle_units_share_rebalance_config_and_schedule():
    units = ROOT / "deploy" / "systemd"
    parsed = ConfigParser(interpolation=None)
    parsed.read(units / "rebalance.service", encoding="utf-8")
    original = parsed["Service"]
    assert parsed["Unit"]["OnFailure"] == "rebalance-settle.service"
    assert original["TimeoutStopSec"] == "300"
    for unit in ("rebalance.service", "rebalance-settle.service"):
        parsed = ConfigParser(interpolation=None)
        parsed.read(units / unit, encoding="utf-8")
        assert parsed["Unit"]["Wants"] == parsed["Unit"]["After"] == "network-online.target"
    settle = parsed["Service"]
    assert settle["Type"] == "oneshot"
    assert settle["WorkingDirectory"] == original["WorkingDirectory"]
    assert settle["EnvironmentFile"] == original["EnvironmentFile"]
    assert settle["ExecStart"] == original["ExecStart"].replace("--mode trade", "--mode settle")
    parsed = ConfigParser(interpolation=None)
    parsed.read(units / "rebalance-settle.timer", encoding="utf-8")
    timer = parsed["Timer"]
    assert timer["OnCalendar"] == "Mon..Fri *-*-* 15:16:00 Asia/Seoul"
    assert timer["AccuracySec"] == "1s" and timer["Persistent"] == "true"
    assert timer["Unit"] == "rebalance-settle.service"


def test_systemd_collects_kpi_before_close_and_reports_after_daily():
    units = ROOT / "deploy" / "systemd"
    capture = ConfigParser(interpolation=None)
    capture.read(units / "kpi-pre-close.service", encoding="utf-8")
    assert "rebalance-settle.service" in capture["Unit"]["After"].split()
    assert "--trigger scheduled --capture pre-close" in capture["Service"]["ExecStart"]
    timer = ConfigParser(interpolation=None)
    timer.read(units / "kpi-pre-close.timer", encoding="utf-8")
    assert timer["Timer"]["OnCalendar"] == "Mon..Fri *-*-* 15:18:30 Asia/Seoul"
    assert timer["Timer"]["Persistent"] == "false"
    daily = ConfigParser(interpolation=None)
    daily.read(units / "daily.service", encoding="utf-8")
    assert "--trigger scheduled --kpi-report" in daily["Service"]["ExecStart"]


def test_install_updates_previous_default_and_preserves_custom_units(tmp_path):
    installer = (ROOT / "deploy/systemd/install.sh").read_text(encoding="utf-8")
    renderer = installer.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    assert "systemctl --user enable --now rebalance.timer rebalance-settle.timer daily.timer" in installer
    target = tmp_path / "units"
    target.mkdir()
    previous = """[Unit]
Description=KHUDA weekly rebalance plan

[Service]
Type=oneshot
WorkingDirectory=@PROJECT@
EnvironmentFile=-@PROJECT@/.env
ExecCondition="@PROJECT@/.venv/bin/python" -m khuda_quant.market_day rebalance --env paper
ExecStart="@PROJECT@/.venv/bin/python" -m jobs.rebalance --env paper --mode plan
"""
    (target / "rebalance.service").write_text(previous.replace("@PROJECT@", ROOT.as_posix()), encoding="utf-8")
    daily = (ROOT / "deploy/systemd/daily.service").read_text(encoding="utf-8").replace("@PROJECT@", ROOT.as_posix())
    (target / "daily.service").write_text(daily.replace(" --trigger scheduled --kpi-report", ""), encoding="utf-8")
    timer = (ROOT / "deploy/systemd/rebalance.timer").read_text(encoding="utf-8")
    (target / "rebalance.timer").write_text(timer.replace("15:00:00", "12:30:00"), encoding="utf-8")  # 서버에 깔려 있는 12/22 시험용 12:30 예약
    command = [sys.executable, "-X", "utf8", "-", ROOT.as_posix(), str(target)]
    # 실제 서버의 unit 설치 및 활성화 대신 렌더러만 실행한다.
    # Windows 경로는 설치 스크립트의 Linux 경로와 같은 슬래시 표현을 사용한다.
    expected = (ROOT / "deploy/systemd/rebalance.service").read_text(encoding="utf-8")
    subprocess.run(command, input=renderer, encoding="utf-8", check=True, capture_output=True)
    assert (target / "rebalance-settle.timer").exists()
    assert (target / "kpi-pre-close.timer").exists()
    assert (target / "rebalance.timer").read_text(encoding="utf-8") == timer
    assert (target / "daily.service").read_text(encoding="utf-8") == daily
    assert (target / "rebalance.service").read_text(encoding="utf-8") == expected.replace("@PROJECT@", ROOT.as_posix())
    customized = target / "rebalance.service"
    customized.write_text("custom unit\n", encoding="utf-8")
    result = subprocess.run(command, input=renderer, encoding="utf-8", capture_output=True)
    assert result.returncode != 0 and customized.read_text(encoding="utf-8") == "custom unit\n"
