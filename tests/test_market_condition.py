"""예약 실행 조건은 가상 KIS 응답과 임시 SQLite로만 확인한다."""

from contextlib import closing
from datetime import date, datetime, timedelta

import pytest

from khuda_quant.market_day import is_rebalance_day, main
from khuda_quant.reporting.notifier import Notifier
from khuda_quant.store import db


@pytest.fixture
def condition(tmp_path):
    settings = tmp_path / "settings.yaml"
    settings.write_text('order_window: "09:15~15:10"\n', encoding="utf-8")
    database = tmp_path / "operations-paper.sqlite3"
    alerts, calls = [], []

    def run(job, stamp, *, answer=True, env="live"):
        def holiday(day):
            calls.append(day)
            if isinstance(answer, Exception):
                raise answer
            return answer
        args = [job, "--settings", str(settings), "--db", str(database), "--stop-path", str(tmp_path / "STOP")]
        if env is not None:
            args += ["--env", env]
        return main(
            args,
            clock=lambda: datetime.fromisoformat(stamp), holiday_check=holiday,
            notifier=Notifier(environ={}, output=alerts.append),
        )

    def records():
        with closing(db.connect(database)) as connection:
            return [tuple(row) for row in connection.execute(
                "SELECT job,status,skip_reason FROM runs ORDER BY rowid")]
    return run, records, calls, alerts


@pytest.mark.parametrize("session", [
    date(2026, 3, 3), date(2027, 2, 10), date(2027, 3, 2), date(2027, 5, 4),
    date(2027, 7, 20), date(2027, 8, 17), date(2027, 10, 5), date(2027, 10, 12),
    date(2027, 12, 28),
])
def test_first_session_after_holiday_and_daily_share_cache(condition, session):
    run, records, calls, _ = condition
    assert is_rebalance_day(session)
    assert not is_rebalance_day(session + timedelta(days=1))
    assert run("rebalance", f"{session}T15:00:00+09:00") == 0
    assert run("daily", f"{session}T15:40:00+09:00") == 0
    assert calls == [session] and not records()


def test_daily_cadence_runs_on_every_trading_day(condition, tmp_path):
    run, records, _, _ = condition
    assert run("rebalance", "2026-03-04T15:00:00+09:00", env="paper") == 1  # 주간(기본): 수요일은 실행일이 아니다
    (tmp_path / "settings.yaml").write_text(
        'order_window: "09:15~15:10"\nstrategy:\n  params: {rebalance: daily}\n', encoding="utf-8")
    assert run("rebalance", "2026-03-04T15:00:00+09:00", env="paper") == 0
    assert run("rebalance", "2026-03-02T15:00:00+09:00", env="paper") == 1  # 휴장일은 여전히 건너뛴다
    assert [row[2] for row in records()] == ["NOT_REBALANCE_DAY", "NON_TRADING_DAY"]
    assert is_rebalance_day(date(2026, 3, 4), cadence="daily") and not is_rebalance_day(date(2026, 3, 4))


@pytest.mark.parametrize(("job", "stamp", "code", "reason"), [
    ("rebalance", "2026-03-02T15:00:00+09:00", 1, "NON_TRADING_DAY"),
    ("rebalance", "2026-03-04T15:00:00+09:00", 1, "NOT_REBALANCE_DAY"),
    ("rebalance", "2026-03-03T15:10:00+09:00", 1, "OUTSIDE_ORDER_WINDOW"),
    ("daily", "2027-01-01T15:40:00+09:00", 1, "NON_TRADING_DAY"),
    ("rebalance", "2027-02-08T15:00:00+09:00", 1, "NON_TRADING_DAY"),
    ("daily", "2027-02-09T15:40:00+09:00", 1, "NON_TRADING_DAY"),
    ("daily", "2027-03-01T15:40:00+09:00", 1, "NON_TRADING_DAY"),
    ("rebalance", "2027-05-03T15:00:00+09:00", 1, "NON_TRADING_DAY"),
    ("rebalance", "2027-07-19T15:00:00+09:00", 1, "NON_TRADING_DAY"),
    ("daily", "2027-09-15T15:40:00+09:00", 1, "NON_TRADING_DAY"),
    ("daily", "2027-12-31T15:40:00+09:00", 1, "NON_TRADING_DAY"),
    ("daily", "2028-01-03T15:40:00+09:00", 255, "HOLIDAY_YEAR_UNSUPPORTED"),
    ("rebalance", "2028-01-03T15:00:00+09:00", 255, "HOLIDAY_YEAR_UNSUPPORTED"),
])
@pytest.mark.parametrize("env", ["paper", "live"])
def test_skips_are_saved_without_kis_call(condition, job, stamp, code, reason, env):
    run, records, calls, alerts = condition
    assert run(job, stamp, env=env) == code
    assert records() == [(job, "skipped", reason)] and not calls
    assert reason in alerts[0]


def test_kis_mismatch_is_cached_and_both_jobs_skip(condition):
    run, records, calls, alerts = condition
    assert run("rebalance", "2026-10-26T15:00:00+09:00", answer=False) == 1
    assert run("daily", "2026-10-26T15:40:00+09:00") == 1
    assert len(calls) == 1
    assert records() == [("rebalance", "skipped", "KIS_HOLIDAY_MISMATCH"),
                         ("daily", "skipped", "KIS_HOLIDAY_MISMATCH")]
    assert len(alerts) == 2


def test_unconfirmed_holiday_can_be_rechecked_without_leaking_error(condition):
    run, records, calls, alerts = condition
    assert run("rebalance", "2026-10-26T15:00:00+09:00", answer=RuntimeError("secret")) == 1
    assert run("daily", "2026-10-26T15:40:00+09:00") == 0
    assert records() == [("rebalance", "skipped", "KIS_HOLIDAY_UNAVAILABLE")]
    assert len(calls) == 2 and "secret" not in alerts[0]


@pytest.mark.parametrize("env", [None, "paper"])
@pytest.mark.parametrize("session", [date(2026, 10, 26), date(2027, 5, 4)])
def test_paper_reservations_use_calendar_without_kis(condition, tmp_path, env, session):
    run, records, calls, alerts = condition
    assert run("rebalance", f"{session}T15:00:00+09:00", answer=RuntimeError(), env=env) == 0
    assert run("daily", f"{session}T15:40:00+09:00", answer=RuntimeError(), env=env) == 0
    assert not records() and not calls and not alerts
    with closing(db.connect(tmp_path / "operations-paper.sqlite3")) as connection:
        assert connection.execute("SELECT count(*) FROM market_day_checks").fetchone()[0] == 0


def test_paper_rebalance_still_checks_stop(condition, tmp_path):
    (tmp_path / "STOP").touch()
    run, records, calls, _ = condition
    assert run("rebalance", "2026-10-26T15:00:00+09:00", env="paper") == 1
    assert records() == [("rebalance", "skipped", "STOP_FILE")] and not calls
