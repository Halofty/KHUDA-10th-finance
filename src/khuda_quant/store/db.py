"""SQLite 연결·트랜잭션·백업과 리밸런싱 단계별 기록을 제공한다.

쓰기 함수는 기존 연결을 받고, 여러 기록을 묶을 때는 호출자가 transaction()을 사용한다.
특히 실제 주문을 호출하기 전에 요청 기록의 트랜잭션을 먼저 완료해야 한다.
"""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, datetime
import json
import math
from numbers import Integral
from pathlib import Path
import sqlite3


def connect(path: str | Path) -> sqlite3.Connection:
    """DB를 열고 스키마를 적용한다. 호출한 쪽에서 close()해야 한다."""
    path = Path(path)
    # :memory:는 파일을 만들지 않는 임시 DB다. 파일 DB라면 저장할 상위 폴더부터 만든다.
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    # 자동 트랜잭션 시작을 끈다. 여러 SQL을 한 작업으로 묶을 때는 아래 transaction()을 사용한다.
    # transaction() 밖에서 실행한 개별 SQL은 바로 반영되는 방식이다.
    connection = sqlite3.connect(str(path), isolation_level=None)
    # 조회한 행을 row[0]뿐 아니라 row['ticker']처럼 컬럼 이름으로도 읽을 수 있게 한다.
    connection.row_factory = sqlite3.Row
    try:
        # 이 파일과 같은 폴더의 SQL을 실행한다. CREATE TABLE IF NOT EXISTS가 기존 기록을 보존한다.
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        connection.executescript(schema)
    except BaseException:
        # 스키마 생성 실패나 사용자 중단 시, 사용할 수 없는 DB 연결이 남지 않도록 닫는다.
        connection.close()
        raise
    return connection


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """블록이 성공하면 커밋하고, 예외가 발생하면 블록 전체를 롤백한다."""
    # @contextmanager 덕분에 'with transaction(connection):' 형태로 사용할 수 있다.
    # 중첩을 허용하면 안쪽 작업이 바깥쪽 작업까지 저장할 수 있으므로 먼저 거부한다.
    if connection.in_transaction:
        raise RuntimeError("이미 트랜잭션이 진행 중입니다")
    # BEGIN부터 commit/rollback까지의 SQL들을 하나의 작업 단위로 묶는다.
    connection.execute("BEGIN")
    try:
        # 여기서 호출한 쪽의 with 블록을 실행한다. 정상 종료하면 아래 commit()으로 돌아온다.
        yield connection
        connection.commit()
    except BaseException:
        # 일부만 저장되지 않도록 전부 되돌린다. KeyboardInterrupt(Ctrl+C)도 포함해 처리한다.
        connection.rollback()
        # 오류는 호출한 쪽에도 전달해 실패를 알아차리고 대응할 수 있게 한다.
        raise


def backup(connection: sqlite3.Connection, path: str | Path) -> Path:
    """SQLite backup API로 백업한다. 원본과 기존 백업 파일은 덮어쓰지 않는다."""
    # 아직 끝나지 않은 트랜잭션에서 백업하면 완료를 기다리며 멈출 수 있으므로 차단한다.
    if connection.in_transaction:
        raise RuntimeError("백업 전에 트랜잭션을 마쳐야 합니다")
    destination = Path(path).resolve()
    # PRAGMA database_list의 각 행은 (번호, DB 이름, 파일 경로)다. 원본 경로를 비교한다.
    databases = connection.execute("PRAGMA database_list").fetchall()
    if any(row[2] and Path(row[2]).resolve() == destination for row in databases):
        raise ValueError("원본 DB 파일에 백업할 수 없습니다")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # x는 파일이 이미 있으면 실패하는 생성 모드다. 기존 백업을 덮어쓰는 일을 막는다.
    with destination.open("xb"):
        pass
    try:
        # 단순 파일 복사 대신 SQLite의 백업 기능으로 내용을 옮긴다.
        # closing은 백업 중 오류가 나도 대상 DB의 연결을 닫아 준다.
        with closing(sqlite3.connect(destination)) as target:
            connection.backup(target)
    except BaseException:
        # 실패한 백업이 정상 파일로 오인되지 않도록 이번 호출에서 만든 파일만 지운다.
        destination.unlink()
        raise
    # 백업된 위치를 호출한 쪽에서 로그에 남기거나 다시 열 수 있도록 반환한다.
    return destination


def start_run(connection, run_id: str, started_at: datetime, job="rebalance") -> None:
    connection.execute(
        "INSERT INTO runs (run_id, job, started_at, status) VALUES (?, ?, ?, 'running')",
        (run_id, job, started_at.isoformat()),
    )


def finish_run(connection, run_id: str, status: str, finished_at: datetime, reason=None) -> None:
    # 이미 종료된 실행과 다른 실행의 기록을 잘못 덮어쓰지 않도록 상태 조건을 둔다.
    if status not in ("ok", "skipped", "failed", "locked"):
        raise ValueError("유효한 종료 상태가 아닙니다")
    result = connection.execute(
        "UPDATE runs SET status=?, finished_at=?, skip_reason=? WHERE run_id=? AND status='running'",
        (status, finished_at.isoformat(), reason, run_id),
    )
    if result.rowcount != 1:
        raise ValueError("종료할 실행 기록이 없습니다")


def save_targets(connection, run_id: str, targets) -> None:
    connection.executemany(
        "INSERT INTO targets (run_id, as_of, execution_date, ticker, target_weight, strategy_version) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [(run_id, str(row["as_of"]), str(row["execution_date"]), row["ticker"],
          float(row["target_weight"]), row["strategy_version"]) for row in targets],
    )


def save_plan(connection, run_id: str, plan) -> str:
    """생성 및 매도 후 매수 재계산을 동일 계획 ID로 저장한다."""
    quantity = plan["quantity"]
    if isinstance(quantity, bool) or not isinstance(quantity, Integral) or quantity < 0:
        raise ValueError("계획 수량은 0 이상의 정수여야 합니다")
    plan_id = f'{run_id}:{plan["ticker"]}:{plan["side"]}'
    # 주문 요청을 남긴 계획은 재계산으로 바꾸지 않는다. 원래 요청 수량을 보존한다.
    result = connection.execute(
        "INSERT INTO order_plans (plan_id, run_id, ticker, side, quantity, limit_price) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(run_id, ticker, side) DO UPDATE SET "
        "quantity=excluded.quantity, limit_price=excluded.limit_price, status='planned', gate_result='[]' "
        "WHERE NOT EXISTS (SELECT 1 FROM orders WHERE orders.plan_id=order_plans.plan_id)",
        (plan_id, run_id, plan["ticker"], plan["side"], int(quantity),
         None if plan.get("limit_price") is None else float(plan["limit_price"])),
    )
    if result.rowcount != 1:
        raise ValueError("이미 주문 요청을 기록한 계획입니다")
    return connection.execute(
        "SELECT plan_id FROM order_plans WHERE run_id=? AND ticker=? AND side=?",
        (run_id, plan["ticker"], plan["side"]),
    ).fetchone()[0]


def set_gate_result(connection, plan_id: str, reasons: list[str], *, no_order=False) -> None:
    status = "blocked" if reasons else ("done" if no_order else "planned")
    result = connection.execute(
        "UPDATE order_plans SET status=?, gate_result=? WHERE plan_id=? "
        "AND NOT EXISTS (SELECT 1 FROM orders WHERE orders.plan_id=order_plans.plan_id)",
        (status, json.dumps(reasons, ensure_ascii=False), plan_id),
    )
    if result.rowcount != 1:
        raise ValueError("점검할 미전송 계획이 없습니다")


def record_order_request(connection, plan_id: str, requested_at: datetime, *, kind="new") -> int:
    """외부 API 요청 전에 내부 주문 ID와 requested 상태를 기록한다."""
    status = "planned" if kind == "new" else "sent"
    # 점검을 통과했고 아직 신규 요청하지 않은 계획만 신규 주문할 수 있다.
    if kind not in ("new", "revise", "cancel"):
        raise ValueError("잘못된 요청 유형")
    if not connection.in_transaction:
        raise RuntimeError("요청 기록은 transaction() 안에서 먼저 확정해야 합니다")
    result = connection.execute(
        "INSERT INTO orders (plan_id, kind, status, requested_at) "
        "SELECT plan_id, ?, 'requested', ? FROM order_plans WHERE plan_id=? AND status=? "
        "AND (? != 'new' OR (quantity > 0 AND gate_result='[]' "
        "AND NOT EXISTS (SELECT 1 FROM orders WHERE orders.plan_id=order_plans.plan_id))) "
        "AND (? = 'new' OR (EXISTS (SELECT 1 FROM orders WHERE orders.plan_id=order_plans.plan_id "
        "AND kind IN ('new','revise') AND status='accepted' AND order_no IS NOT NULL) "
        "AND NOT EXISTS (SELECT 1 FROM orders WHERE orders.plan_id=order_plans.plan_id "
        "AND status IN ('requested','unknown'))))",
        (kind, requested_at.isoformat(), plan_id, status, kind, kind),
    )
    if result.rowcount != 1:
        raise ValueError("요청 가능한 주문 계획이 없습니다")
    connection.execute("UPDATE order_plans SET status='sent' WHERE plan_id=?", (plan_id,))
    return result.lastrowid


def record_order_response(connection, order_id: int, status: str, *, order_no=None, responded_at=None) -> None:
    # 접수와 체결은 별개다. 접수 번호 없이 accepted로 확정하지 않는다.
    if status not in ("accepted", "rejected", "unknown") or (
        status == "accepted" and (not isinstance(order_no, str) or not order_no.strip())
    ):
        raise ValueError("잘못된 주문 응답")
    result = connection.execute(
        "UPDATE orders SET status=?, order_no=?, responded_at=? WHERE id=? AND status IN ('requested','unknown')",
        (status, order_no, None if responded_at is None else responded_at.isoformat(), order_id),
    )
    if result.rowcount != 1:
        raise ValueError("응답을 반영할 주문이 없습니다")


def finish_plan(connection, plan_id: str) -> None:
    # fill_tracker가 체결·취소 결과를 확정한 뒤에만 호출한다.
    result = connection.execute(
        "UPDATE order_plans SET status='done' WHERE plan_id=? AND status='sent' "
        "AND NOT EXISTS (SELECT 1 FROM orders WHERE orders.plan_id=order_plans.plan_id "
        "AND orders.status IN ('requested','unknown'))",
        (plan_id,),
    )
    if result.rowcount != 1:
        raise ValueError("미해결 요청이 있거나 전송되지 않은 계획입니다")


def record_fill(connection, order_id: int, order_no: str, fill) -> None:
    # 같은 체결 순번을 반복 조회해도 한 번만 저장한다. 내용이 달라지면 오류로 중단한다.
    quantity, price = fill["quantity"], float(fill["price"])
    if (isinstance(quantity, bool) or not isinstance(quantity, Integral) or quantity <= 0
            or not math.isfinite(price) or price <= 0
            or fill["fill_seq"] is None or not str(fill["fill_seq"]).strip()):
        raise ValueError("체결 수량, 가격 또는 순번이 잘못됐습니다")
    values = (order_id, order_no, str(fill["fill_seq"]), int(fill["quantity"]),
              price, str(fill["filled_at"]))
    result = connection.execute(
        "INSERT INTO fills (order_id, order_no, fill_seq, quantity, price, filled_at) VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(order_id, fill_seq) DO NOTHING", values,
    )
    if result.rowcount == 0:
        existing = connection.execute(
            "SELECT order_id, order_no, fill_seq, quantity, price, filled_at FROM fills "
            "WHERE order_id=? AND fill_seq=?", (order_id, values[2]),
        ).fetchone()
        if tuple(existing) != values:
            raise ValueError("같은 체결 ID의 데이터가 서로 다릅니다")


def fills_for_run(connection, run_id: str) -> list[dict]:
    rows = connection.execute(
        "SELECT f.*, p.ticker, p.side FROM fills f JOIN orders o ON f.order_id=o.id "
        "JOIN order_plans p ON o.plan_id=p.plan_id WHERE p.run_id=? ORDER BY f.filled_at, f.order_id, f.fill_seq",
        (run_id,),
    )
    return [dict(row) for row in rows]


def save_snapshot(connection, run_id: str, captured_at: datetime, account) -> None:
    # 주문 가능 금액은 계좌 단위 값으로, 종목별 행에 반복되어도 합산하지 않는다.
    positions = account["positions"]
    cash = float(account["cash_available"])
    rows = [(ticker, int(quantity), cash, float(account["market_values"][ticker]))
            for ticker, quantity in positions.items()]
    if not rows:
        rows = [(None, 0, cash, 0)]
    connection.executemany(
        "INSERT INTO snapshots (run_id, captured_at, ticker, quantity, cash_available, market_value) "
        "VALUES (?, ?, ?, ?, ?, ?)", [(run_id, captured_at.isoformat(), *row) for row in rows],
    )


def record_reconciliation(connection, run_id: str, checked_at: datetime, differences: list) -> None:
    connection.execute(
        "INSERT INTO reconciliations (run_id, checked_at, differences, status, resolved_note) VALUES (?, ?, ?, ?, ?)",
        (run_id, checked_at.isoformat(), json.dumps(differences, ensure_ascii=False, allow_nan=False),
         "open" if differences else "resolved", None if differences else "잔고 일치"),
    )


def daily_order_usage(connection, day: date) -> tuple[int, set[str]]:
    # ISO 시각을 한국 날짜로 환산한다 (UTC 기록도 KST 하루 건수에 포함).
    rows = connection.execute(
        "SELECT p.ticker FROM orders o JOIN order_plans p ON o.plan_id=p.plan_id "
        "WHERE date(o.requested_at, '+9 hours')=? OR date(o.requested_at) IS NULL", (day.isoformat(),),
    ).fetchall()
    return len(rows), {row[0] for row in rows}


def has_unresolved_orders(connection) -> bool:
    # 3주차 자동 복원 전까지는 미확정 요청이나 종료되지 않은 접수 주문이 있으면 중단한다.
    return connection.execute(
        "SELECT 1 FROM orders o JOIN order_plans p ON o.plan_id=p.plan_id "
        "WHERE o.status IN ('requested','unknown') OR (o.status='accepted' AND p.status!='done') LIMIT 1"
    ).fetchone() is not None
