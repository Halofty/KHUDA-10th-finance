"""코어-새틀라이트의 예약·데이터 갱신·일일 점검·KPI 연결을 확인한다."""

from contextlib import closing
from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from jobs import core_satellite_data, daily, rebalance
from jobs.kpi_report import load_config
from khuda_quant.market_day import KST, _load_calendar
from khuda_quant.reporting.kpi_report import build_report
from khuda_quant.store import db, kpi
from khuda_quant.strategy.core_satellite import _strategy

if __package__:
    from .test_core_satellite import DAY1, DAY2, DAY3
    from .test_core_satellite_job import SETTINGS, World
else:
    from test_core_satellite import DAY1, DAY2, DAY3
    from test_core_satellite_job import SETTINGS, World

ROOT = Path(__file__).resolve().parents[1]
CONFIG = load_config(ROOT / "config" / "kpi_core_satellite.yaml")


class Ops(World):
    def __init__(self, folder):
        super().__init__(folder)
        self.broker.order_observation = self.order_rows
        self.broker.position_observation = lambda: {
            "positions": {t: row["qty"] for t, row in self.broker.holdings().items()}, "cash": self.cash()}
        self.broker.holdings_observation = lambda: (self.broker.holdings(), self.cash())

    def cash(self):
        return {"prvs_rcdl_excc_amt": self.broker.cash}

    def order_rows(self, day):
        self.broker._auction()
        return [{**row, "order_kind": None} for row in self.broker.orders.values() if row["order_date"] == f"{day:%Y%m%d}"]

    def day(self, day, mode="trade"):
        """예약대로 하루를 돌리고 그날 KPI를 돌려준다."""
        self.run(day, mode)
        alerts = []
        with closing(db.connect(self.folder / "t.sqlite3")) as connection:
            for at, mode_ in ((time(15, 36), "pre_close"), (time(15, 45), "daily")):
                self.now, run_id = datetime.combine(day.date(), at, KST), f"{day:%m%d}{mode_}"
                db.start_run(connection, run_id, self.now, job="daily" if mode_ == "daily" else "kpi_capture")
                kpi.save_run_context(connection, run_id, day.date(), "paper", mode_, SETTINGS, trigger="scheduled")
                if mode_ == "pre_close":
                    assert daily.capture_pre_close(connection, run_id, self.broker, day.date())
                else:
                    kpi.record_schedule(connection, "paper", day.date(), datetime.combine(day.date(), time(15), KST), self.now)
                    daily.check_runs(connection, day.date(), daily.scheduled_today(day.date(), SETTINGS),
                                     lambda event, text: alerts.append(text))
                    expected, baseline = daily.position_baseline(connection)
                    daily.capture_orders(connection, run_id, self.broker, day.date())
                    actual = daily.capture_positions(connection, run_id, self.broker)
                    differences = daily.reconcile(connection, run_id, expected or {}, actual, notify=lambda *_: None)
                    kpi.record_observation(connection, run_id, "position_check", self.now, self.now, payload={
                        "expected": expected or {}, "differences": len(differences), "baseline_at": baseline})
                db.finish_run(connection, run_id, "ok", self.now)
            report = build_report(connection, "paper", day.date(), day.date(), CONFIG, now=self.now + timedelta(minutes=1))
        metrics = report["days"][0]["metrics"]
        return {key: row["status"] for key, row in metrics.items()}, metrics, alerts


@pytest.fixture
def ops(tmp_path, monkeypatch):
    world = Ops(tmp_path)
    monkeypatch.setattr(daily, "datetime", SimpleNamespace(now=lambda _: world.now, fromisoformat=datetime.fromisoformat))
    original = world.run

    def scheduled(day, mode="trade", at=time(15, 0, 5)):
        result = original(day, mode, at)
        with closing(db.connect(tmp_path / "t.sqlite3")) as connection:
            connection.execute("UPDATE kpi_run_contexts SET policy=json_set(policy, '$.trigger', 'scheduled')")
        return result
    monkeypatch.setattr(world, "run", scheduled)
    return world


def test_kpi_covers_start_quiet_day_and_exchange_day(ops):
    status, metrics, alerts = ops.day(DAY1, "start")
    assert not alerts and {status[key] for key in ("01", "02", "03", "05", "06", "09", "10", "11", "12", "15")} == {"pass"}, metrics
    assert metrics["09"]["value"] == 100 and status["08"] == "not_applicable"
    assert status["07"] == "pass" and metrics["07"]["value"] == 0  # 장중에 산 KODEX 200만 잰다

    status, metrics, alerts = ops.day(DAY2)  # 주문이 없는 날
    assert not alerts and {status[key] for key in ("01", "02", "03", "11")} == {"pass"}, metrics
    assert {status[key] for key in ("08", "09", "10", "12", "15")} == {"not_applicable"}, metrics

    leaving = list(ops.state()["보유"])[1]
    ops.data[1].loc[DAY2, leaving] = 5e10
    status, metrics, alerts = ops.day(DAY3)  # 매도 실행과 매수 실행이 하루에 따로 남는다
    assert not alerts and {status[key] for key in ("01", "02", "03", "05", "08", "09", "10", "11", "12", "15")} == {"pass"}, metrics
    assert metrics["10"]["value"] < 1


def test_kpi_reports_unfilled_auction_order(ops):
    ops.broker.reject = {ops.picked()}
    status, metrics, _ = ops.day(DAY1, "start")
    assert metrics["09"]["value"] < 100 and metrics["10"]["value"] > 2 and status["10"] == "fail"


def test_failed_decision_is_reported_as_missed(ops):
    ops.day(DAY1, "start")
    ops.data[1].loc[DAY1, list(ops.state()["보유"])[0]] = np.nan
    status, _, alerts = ops.day(DAY2)
    assert status["15"] == status["11"] == "fail" and any("rebalance_missed" in alert for alert in alerts)


def test_rerun_on_the_same_day_does_not_change_kpi(ops):
    status, metrics, alerts = ops.day(DAY1, "start")
    assert ops.run(DAY1, at=time(15, 33)) == ("ok", None)
    with closing(db.connect(ops.folder / "t.sqlite3")) as connection:
        again = build_report(connection, "paper", DAY1.date(), DAY1.date(), CONFIG, now=ops.now + timedelta(hours=1))
    assert {key: row["value"] for key, row in again["days"][0]["metrics"].items() if key in ("01", "09", "10")} == {
        key: metrics[key]["value"] for key in ("01", "09", "10")}


def test_momentum_refuses_to_trade_while_core_satellite_is_running(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rebalance, "ROOT", tmp_path)
    monkeypatch.setattr(rebalance, "run_rebalance", lambda *_, **__: pytest.fail("주문 실행까지 가면 안 된다"))
    state = tmp_path / "core_satellite" / "상태" / "paper"
    state.mkdir(parents=True)
    (state / Path(_strategy().운용(str(state)).파일).name).write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit):
        rebalance.main(["--mode", "trade", "--settings", str(ROOT / "config" / "settings.yaml")], services=object())
    assert "코어-새틀라이트" in capsys.readouterr().err


def test_strategy_holidays_match_calendar():
    _, closed, _ = _load_calendar(ROOT / "config" / "krx_holidays.toml")
    assert {date.fromisoformat(day) for day in _strategy().값.휴장일} == {day for day in closed if day >= date(2026, 12, 25)}


def test_data_refresh_backs_up_once_and_hides_login(tmp_path, monkeypatch):
    code, backups, alerts = tmp_path / "code", tmp_path / "backups", []
    (code / "상태" / "paper").mkdir(parents=True)
    (code / "data").mkdir()
    (code / "data" / "a.csv").write_text("before")
    monkeypatch.setenv("KRX_ID", "my-login")

    def run(command, **options):
        (code / "data" / "a.csv").write_text("after")
        assert options["cwd"] == code and command[1] == "데이터.py"
        return subprocess.CompletedProcess(command, run.code, "ok", "Traceback\nRuntimeError: my-login 거부")
    run.code = 1
    notify = lambda event, text: alerts.append((event, text))
    assert core_satellite_data.refresh(notify, code=code, backups=backups, day=DAY1.date(), run=run) == 1
    assert alerts[0][0] == "error" and "RuntimeError" in alerts[0][1] and "my-login" not in alerts[0][1]
    run.code = 0
    assert core_satellite_data.refresh(notify, code=code, backups=backups, day=DAY1.date(), run=run) == 0 and len(alerts) == 1
    saved = backups / DAY1.date().isoformat()
    assert (saved / "data" / "a.csv").read_text() == "before" and (saved / "상태" / "paper").is_dir()


@pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="Linux 전용 설치 스크립트")
@pytest.mark.parametrize("environment", ["paper", "live"])
def test_installer_turns_old_timers_off_before_new_ones(tmp_path, environment):
    project, units, bin_ = tmp_path / "project", tmp_path / "config" / "systemd" / "user", tmp_path / "bin"
    shutil.copytree(ROOT / "deploy", project / "deploy")
    (project / "config").mkdir()
    shutil.copy(ROOT / "config" / "core_satellite.yaml", project / "config")
    for path in (project / ".venv/bin/python", project / "core_satellite/.venv/bin/python", bin_ / "systemctl", bin_ / "uv"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'#!/bin/sh\necho "{path.name} $*" >> "{tmp_path}/calls"\n')
        path.chmod(0o755)
    (project / "core_satellite" / "data").mkdir()
    units.mkdir(parents=True)
    (units / "rebalance.timer").write_text("old")
    command = ["bash", str(project / "deploy/systemd/install-core-satellite.sh"), environment]
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "XDG_CONFIG_HOME": str(tmp_path / "config")}
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    if environment == "live":  # 모의 전용 설정 그대로는 실전 예약을 만들지 않는다
        assert result.returncode and "paper_only" in result.stderr and not (tmp_path / "calls").exists()
        settings = project / "config" / "core_satellite.yaml"
        settings.write_text(settings.read_text(encoding="utf-8").replace("paper_only: true", ""), encoding="utf-8")
        result = subprocess.run(command, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text()
    assert calls.index("disable --now rebalance.timer") < calls.index("enable --now core-satellite.timer")
    service = (units / "core-satellite.service").read_text(encoding="utf-8")
    assert "@" not in service and f"--env {environment}" in service and ("--confirm-live" in service) == (environment == "live")
    assert len(list(units.glob("core-satellite*"))) == 8
