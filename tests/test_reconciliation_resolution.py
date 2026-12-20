"""운영자가 잔고 불일치를 해결했을 때 주문과 체결 기록, 재실행 차단, 일일 기준을 검증한다."""

from contextlib import closing
from datetime import datetime, timedelta
import json
import sqlite3
from types import SimpleNamespace

import pytest

from jobs import daily, resolve_reconciliation
from khuda_quant.store import db
from khuda_quant.store.locking import execution_lock, reconciliation_lock_path

if __package__:
    from .test_services import flow
else:
    from test_services import flow

NOW = datetime.fromisoformat("2026-12-21T15:16:00+09:00")
TICKER = "069500"
NOTE = "HTS 체결 내역과 실제 보유 수량 확인"


def seed_mismatch(connection, *, pending=False):
    with db.transaction(connection):
        db.start_run(connection, "previous", NOW)
        db.save_snapshot(connection, "previous", NOW,
                         {"positions": {}, "cash_available": 100_000, "market_values": {}})
        plan_id = db.save_plan(connection, "previous", {"ticker": TICKER, "side": "buy", "quantity": 2})
        order_id = db.record_order_request(connection, plan_id, NOW)
        db.record_order_response(connection, order_id, "accepted", order_no="N1", responded_at=NOW)
        if not pending:
            db.record_cumulative_fill(connection, order_id, "N1", 2, 20_000, NOW)
            db.finish_plan(connection, plan_id)
        db.record_reconciliation(connection, "previous", NOW,
                                 [{"ticker": TICKER, "expected": 2, "actual": 1, "difference": -1}])
        db.finish_run(connection, "previous", "failed", NOW, "BALANCE_MISMATCH")
    return db.open_reconciliations(connection)[0]["reconciliation_id"]


@pytest.fixture
def mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(resolve_reconciliation, "ROOT", tmp_path)
    path = tmp_path / "operations-paper.sqlite3"
    with closing(db.connect(path)) as connection:
        identifier = seed_mismatch(connection)
    return path, identifier


def cli(path, identifier, *, confirmed=None, actual=None, factory=None, extra=()):
    confirmed = {TICKER: 1} if confirmed is None else confirmed
    actual = {TICKER: 1} if actual is None else actual
    return resolve_reconciliation.main(
        ["--db", str(path), "--resolve", str(identifier), "--note", NOTE,
         "--positions", json.dumps(confirmed), *extra],
        broker_factory=factory or (lambda _: SimpleNamespace(positions=lambda: actual)),
        clock=lambda: NOW + timedelta(minutes=1),
    )


def test_lists_open_records_without_kis(mismatch, capsys):
    path, identifier = mismatch
    assert resolve_reconciliation.main(["--db", str(path)], broker_factory=lambda _: pytest.fail("KIS 접속 금지")) == 0
    records = json.loads(capsys.readouterr().out)
    assert records[0]["reconciliation_id"] == identifier
    assert records[0]["differences"][0]["actual"] == 1


def test_resolves_reviewed_balance_and_uses_it_until_new_order(mismatch):
    path, identifier = mismatch
    with closing(db.connect(path)) as connection:
        assert db.needs_order_recovery(connection)
        original = connection.execute("SELECT differences FROM reconciliations").fetchone()[0]
    assert cli(path, identifier) == 0
    assert cli(path, identifier, factory=lambda _: pytest.fail("이미 해결한 대조를 다시 처리할 수 없음")) == 1
    with closing(db.connect(path)) as connection:
        assert not db.needs_order_recovery(connection)
        assert tuple(connection.execute("SELECT status,resolved_note,differences FROM reconciliations").fetchone()) == (
            "resolved", NOTE, original,
        )
        assert tuple(connection.execute("SELECT status,order_no FROM orders").fetchone()) == ("accepted", "N1")
        assert connection.execute("SELECT sum(quantity) FROM fills").fetchone()[0] == 2
        resolution = connection.execute("SELECT * FROM reconciliation_resolutions").fetchone()
        assert resolution["reconciliation_id"] == identifier
        assert resolution["resolved_at"] == (NOW + timedelta(minutes=1)).isoformat()
        assert json.loads(resolution["confirmed_positions"]) == {TICKER: 1}
        assert daily.expected_positions(connection) == {TICKER: 1}

        db.start_run(connection, "next", NOW + timedelta(days=1))
        db.save_snapshot(connection, "next", NOW + timedelta(days=1),
                         {"positions": {TICKER: 1}, "cash_available": 50_000, "market_values": {TICKER: 10_000}})
        assert daily.expected_positions(connection) == {TICKER: 1}
        with db.transaction(connection):
            plan = db.save_plan(connection, "next", {"ticker": TICKER, "side": "buy", "quantity": 1})
            order = db.record_order_request(connection, plan, NOW + timedelta(days=1))
            db.record_order_response(connection, order, "accepted", order_no="N2")
            db.record_cumulative_fill(connection, order, "N2", 1, 10_000, NOW + timedelta(days=1))
            db.finish_plan(connection, plan)
        assert db.manually_confirmed_positions(connection) is None
        assert daily.expected_positions(connection) == {TICKER: 2}


def test_cash_only_confirmation_is_a_valid_baseline(mismatch):
    path, identifier = mismatch
    assert cli(path, identifier, confirmed={}, actual={}) == 0
    with closing(db.connect(path)) as connection:
        assert daily.expected_positions(connection) == {}


@pytest.mark.parametrize("actual", [{TICKER: 2}, {TICKER: -1}, {TICKER: 1, "102970": 1}])
def test_different_or_invalid_kis_balance_preserves_open_record(mismatch, actual):
    path, identifier = mismatch
    assert cli(path, identifier, actual=actual) == 1
    with closing(db.connect(path)) as connection:
        assert db.needs_order_recovery(connection)
        assert len(db.open_reconciliations(connection)) == 1
        assert connection.execute("SELECT count(*) FROM reconciliation_resolutions").fetchone()[0] == 0


def test_kis_error_keeps_unresolved_record_without_leaking_api_message(mismatch, capsys):
    path, identifier = mismatch

    def unavailable(_):
        raise RuntimeError("secret-example")

    assert cli(path, identifier, factory=unavailable) == 1
    output = capsys.readouterr().err
    assert "현재 잔고 조회 실패" in output and "secret-example" not in output
    with closing(db.connect(path)) as connection:
        assert db.needs_order_recovery(connection)


def test_live_resolution_requires_confirmation(mismatch):
    path, identifier = mismatch
    with pytest.raises(SystemExit):
        cli(path, identifier, extra=("--env", "live"), factory=lambda _: pytest.fail("확인 없이 실전 잔고 해결 금지"))
    environments = []

    def broker(env):
        environments.append(env)
        return SimpleNamespace(positions=lambda: {TICKER: 1})

    assert cli(path, identifier, extra=("--env", "live", "--confirm-live"), factory=broker) == 0
    assert environments == ["real"]


def test_existing_db_is_extended_without_losing_old_mismatch(mismatch):
    path, identifier = mismatch
    with closing(db.connect(path)) as connection:
        # 이전 버전의 DB에는 수동 해결 기록 테이블이 없다.
        connection.execute("DROP TABLE reconciliation_resolutions")
    assert cli(path, identifier) == 0
    with closing(db.connect(path)) as connection:
        assert connection.execute("SELECT status FROM reconciliations").fetchone()[0] == "resolved"
        assert connection.execute("SELECT sum(quantity) FROM fills").fetchone()[0] == 2


def test_unresolved_orders_cannot_be_released_by_balance_resolution(tmp_path, monkeypatch):
    monkeypatch.setattr(resolve_reconciliation, "ROOT", tmp_path)
    path = tmp_path / "operations.sqlite3"
    with closing(db.connect(path)) as connection:
        identifier = seed_mismatch(connection, pending=True)
    assert cli(path, identifier, factory=lambda _: pytest.fail("미완료 주문이 있는 동안 잔고 해결 금지")) == 1
    with closing(db.connect(path)) as connection:
        assert db.has_unresolved_orders(connection)
        assert len(db.open_reconciliations(connection)) == 1


def test_another_open_record_for_the_same_run_keeps_recovery_blocked(mismatch):
    path, identifier = mismatch
    with closing(db.connect(path)) as connection:
        db.record_reconciliation(connection, "previous", NOW, [{"ticker": TICKER, "difference": -1}])
        other = db.open_reconciliations(connection)[-1]["reconciliation_id"]
    assert cli(path, identifier) == 0
    with closing(db.connect(path)) as connection:
        assert db.needs_order_recovery(connection)
        assert [row["reconciliation_id"] for row in db.open_reconciliations(connection)] == [other]
    assert cli(path, other) == 0
    with closing(db.connect(path)) as connection:
        assert not db.needs_order_recovery(connection)


def test_failed_audit_insert_rolls_back_resolution_status(mismatch):
    path, identifier = mismatch
    with closing(db.connect(path)) as connection:
        connection.execute("CREATE TRIGGER fail_resolution BEFORE INSERT ON reconciliation_resolutions "
                           "BEGIN SELECT RAISE(ABORT, '시험 오류'); END")
        with pytest.raises(sqlite3.IntegrityError):
            with db.transaction(connection):
                db.resolve_reconciliation(connection, identifier, NOTE, {TICKER: 1}, NOW)
        assert db.needs_order_recovery(connection)
        assert len(db.open_reconciliations(connection)) == 1


@pytest.mark.parametrize("kind", ["rebalance", "daily"])
def test_resolution_respects_running_job_locks(mismatch, tmp_path, kind):
    path, identifier = mismatch
    lock = tmp_path / "data" / "rebalance.lock" if kind == "rebalance" else reconciliation_lock_path(path)
    with execution_lock(lock) as acquired:
        assert acquired
        assert cli(path, identifier, factory=lambda _: pytest.fail("실행 중에 잔고 해결 금지")) == 1


def test_daily_does_not_reconcile_while_operator_is_resolving(mismatch, tmp_path, monkeypatch):
    path, _ = mismatch
    settings = tmp_path / "settings.yaml"
    settings.write_text("notify: {channel: stdout}\n", encoding="utf-8")
    monkeypatch.setattr(daily, "KisBroker", lambda _: pytest.fail("잔고 해결 중 일일 조회 금지"))
    with execution_lock(reconciliation_lock_path(path)) as acquired:
        assert acquired
        assert daily.main(["--db", str(path), "--settings", str(settings)]) == 1
    with closing(db.connect(path)) as connection:
        assert tuple(connection.execute("SELECT status,skip_reason FROM runs WHERE job='daily'").fetchone()) == (
            "locked", "RECONCILIATION_LOCKED",
        )


@pytest.mark.parametrize("positions", ['{"069500":true}', '{"069500":1.5}', '{"069500":1,"069500":2}', "[]"])
def test_invalid_confirmed_positions_are_rejected(mismatch, positions):
    path, identifier = mismatch
    with pytest.raises(SystemExit):
        resolve_reconciliation.main(["--db", str(path), "--resolve", str(identifier), "--note", NOTE,
                                     "--positions", positions], broker_factory=lambda _: pytest.fail("KIS 접속 금지"))


def test_resolution_releases_recovery_gate_in_rebalance_flow(flow, tmp_path, monkeypatch):
    monkeypatch.setattr(resolve_reconciliation, "ROOT", tmp_path)
    failed = flow(lost=1)
    assert failed.reason == "BALANCE_MISMATCH"
    assert flow("settle", broker=failed.broker).status == "failed"
    holdings = {ticker: qty for ticker, qty in failed.broker.held.items() if qty}
    path = tmp_path / "t.sqlite3"
    with closing(db.connect(path)) as connection:
        identifier = db.open_reconciliations(connection)[0]["reconciliation_id"]
    assert cli(path, identifier, confirmed=holdings, actual=holdings) == 0
    assert flow("settle", broker=failed.broker).status == "ok"
    # B19의 당일 중복 주문 제한은 유지된다. 해결 절차가 복원 차단만 해제한다.
    order_count = len(failed.broker.orders)
    assert flow("plan", broker=failed.broker).reason == "PLAN_GATE_BLOCKED"
    assert len(failed.broker.orders) == order_count
