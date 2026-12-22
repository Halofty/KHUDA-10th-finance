"""SQLite 연결·트랜잭션·백업과 리밸런싱 단계별 기록을 제공한다.

쓰기 함수는 기존 연결을 받고, 여러 기록을 묶을 때는 호출자가 transaction()을 사용한다.
특히 실제 주문을 호출하기 전에 요청 기록의 트랜잭션을 먼저 완료해야 한다.
"""

from collections.abc import Iterator
from collections import defaultdict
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
        _migrate_order_columns(connection)
    except BaseException:
        # 스키마 생성 실패나 사용자 중단 시, 사용할 수 없는 DB 연결이 남지 않도록 닫는다.
        connection.close()
        raise
    return connection


def _migrate_order_columns(connection):
    # 기존 운용 DB에서도 주문·체결 이력을 보존하면서 B19의 요청 수량과 거절 근거를 기록한다.
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(orders)")}
    if {"requested_quantity", "broker_rejected"} <= columns:
        return
    try:
        # 두 프로세스가 오래된 DB를 동시에 열어도 하나씩 스키마를 갱신한다.
        connection.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(orders)")}
        if "requested_quantity" not in columns:
            connection.execute("ALTER TABLE orders ADD COLUMN requested_quantity INTEGER "
                               "CHECK (requested_quantity IS NULL OR "
                               "(typeof(requested_quantity) = 'integer' AND requested_quantity > 0))")
        if "broker_rejected" not in columns:
            connection.execute("ALTER TABLE orders ADD COLUMN broker_rejected INTEGER NOT NULL "
                               "DEFAULT 0 CHECK (broker_rejected IN (0, 1))")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """블록이 성공하면 커밋하고, 예외가 발생하면 블록 전체를 롤백한다."""
    # @contextmanager 덕분에 'with transaction(connection):' 형태로 사용할 수 있다.
    # 중첩을 허용하면 안쪽 작업이 바깥쪽 작업까지 저장할 수 있으므로 먼저 거부한다.
    if connection.in_transaction:
        raise RuntimeError("이미 트랜잭션이 진행 중입니다")
    # BEGIN부터 commit/rollback까지의 SQL들을 하나의 작업 단위로 묶는다.
    try:
        # BEGIN 직후 중단되어도 같은 예외 처리에서 열린 트랜잭션을 되돌린다.
        connection.execute("BEGIN")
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


def market_open_on(connection, day: date) -> bool | None:
    row = connection.execute(
        "SELECT is_open FROM market_day_checks WHERE day=?", (day.isoformat(),),
    ).fetchone()
    return bool(row[0]) if row is not None else None


def save_market_open(connection, day: date, is_open: bool, checked_at: datetime) -> None:
    if type(is_open) is not bool:
        raise ValueError("KIS 개장 여부가 명확해야 합니다")
    connection.execute(
        "INSERT INTO market_day_checks(day, is_open, checked_at) VALUES (?, ?, ?) "
        "ON CONFLICT(day) DO NOTHING", (day.isoformat(), int(is_open), checked_at.isoformat()),
    )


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
        "INSERT INTO orders (plan_id, kind, status, requested_at, requested_quantity) "
        "SELECT plan_id, ?, 'requested', ?, CASE WHEN ?='new' THEN quantity END "
        "FROM order_plans WHERE plan_id=? AND status=? "
        "AND (? != 'new' OR (quantity > 0 AND gate_result='[]' "
        "AND NOT EXISTS (SELECT 1 FROM orders WHERE orders.plan_id=order_plans.plan_id))) "
        "AND (? = 'new' OR (EXISTS (SELECT 1 FROM orders WHERE orders.plan_id=order_plans.plan_id "
        "AND kind IN ('new','revise') AND status='accepted' AND order_no IS NOT NULL) "
        "AND NOT EXISTS (SELECT 1 FROM orders WHERE orders.plan_id=order_plans.plan_id "
        "AND status IN ('requested','unknown'))))",
        (kind, requested_at.isoformat(), kind, plan_id, status, kind, kind),
    )
    if result.rowcount != 1:
        raise ValueError("요청 가능한 주문 계획이 없습니다")
    connection.execute("UPDATE order_plans SET status='sent' WHERE plan_id=?", (plan_id,))
    return result.lastrowid


def record_ioc_reorder_request(connection, plan_id: str, requested_at: datetime, quantity: int) -> int:
    """종료된 IOC 주문과 동일한 계획에서 확인된 미체결 수량만 신규 요청으로 기록한다."""
    if not connection.in_transaction:
        raise RuntimeError("요청 기록은 transaction() 안에서 먼저 확정해야 합니다")
    plan = connection.execute(
        "SELECT p.quantity,p.limit_price FROM order_plans p JOIN runs r USING(run_id) "
        "WHERE p.plan_id=? AND p.status='done' AND r.status='running' AND p.gate_result='[]'",
        (plan_id,),
    ).fetchone()
    orders = orders_for_plan(connection, plan_id)
    # 모의 계좌는 지정가를 우리가 취소한 뒤 재주문하므로 마지막 요청이 취소일 수 있다. 취소 앞의 신규 주문을 본다
    sent = [o for o in orders if o["kind"] != "cancel"]
    if (plan is None or plan["limit_price"] is None or not sent
            or sent[-1]["kind"] != "new" or sent[-1]["status"] != "accepted"
            or sent[-1]["broker_rejected"]
            or any(o["status"] in ("requested", "unknown") for o in orders)
            or isinstance(quantity, bool) or not isinstance(quantity, Integral) or quantity <= 0
            or quantity != plan["quantity"] - filled_quantity_for_plan(connection, plan_id)):
        raise ValueError("재주문 가능한 IOC 계획이 없습니다")
    result = connection.execute(
        "INSERT INTO orders (plan_id,kind,status,requested_at,requested_quantity) "
        "VALUES (?,'new','requested',?,?)", (plan_id, requested_at.isoformat(), int(quantity)),
    )
    connection.execute("UPDATE order_plans SET status='sent' WHERE plan_id=?", (plan_id,))
    return result.lastrowid


def record_order_response(connection, order_id: int, status: str, *, order_no=None, responded_at=None,
                          broker_rejected=False) -> None:
    # 접수와 체결은 별개다. 접수 번호 없이 accepted로 확정하지 않는다.
    if status not in ("accepted", "rejected", "unknown") or (
        status == "accepted" and (not isinstance(order_no, str) or not order_no.strip())
    ):
        raise ValueError("잘못된 주문 응답")
    if broker_rejected and status != "rejected":
        raise ValueError("명시적 거절의 주문 상태가 잘못됐습니다")
    result = connection.execute(
        "UPDATE orders SET status=?, order_no=?, responded_at=?, broker_rejected=? "
        "WHERE id=? AND status IN ('requested','unknown')",
        (status, order_no, None if responded_at is None else responded_at.isoformat(), int(broker_rejected), order_id),
    )
    if result.rowcount != 1:
        raise ValueError("응답을 반영할 주문이 없습니다")


def mark_broker_rejected(connection, order_id: int) -> None:
    """접수 이후 체결 조회에서 확인된 거절도 별도 표시한다."""
    result = connection.execute(
        "UPDATE orders SET broker_rejected=1 WHERE id=? AND kind='new' AND status='accepted'", (order_id,),
    )
    if result.rowcount != 1:
        raise ValueError("거절을 확인할 신규 주문이 없습니다")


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


def record_cumulative_fill(connection, order_id, order_no, quantity, amount, observed_at) -> None:
    """누적 조회 수량·금액에서 이미 저장된 몫을 빼 새 체결만 저장한다."""
    if not connection.in_transaction:
        raise RuntimeError("체결 기록은 transaction 안에서 저장해야 합니다")
    qty, recorded_amount = connection.execute(
        "SELECT coalesce(sum(quantity),0), coalesce(sum(quantity * price),0) FROM fills WHERE order_id=?",
        (order_id,),
    ).fetchone()
    if isinstance(amount, bool):
        raise ValueError("누적 체결 금액이 유효하지 않습니다")
    amount = float(amount)
    if (isinstance(quantity, bool) or not isinstance(quantity, Integral) or quantity < qty
            or not math.isfinite(amount) or amount < 0):
        raise ValueError("누적 체결 정보가 유효하지 않습니다")
    delta = quantity - qty
    if delta == 0:
        if not math.isclose(amount, recorded_amount, rel_tol=0, abs_tol=0.01):
            raise ValueError("기록된 누적 체결 금액과 다릅니다")
        return
    delta_amount = amount - recorded_amount
    if delta_amount <= 0:
        raise ValueError("신규 체결 금액이 유효하지 않습니다")
    record_fill(connection, order_id, order_no, {
        "fill_seq": str(quantity), "quantity": delta, "price": delta_amount / delta,
        "filled_at": observed_at.isoformat(),
    })


def fills_for_run(connection, run_id: str) -> list[dict]:
    rows = connection.execute(
        "SELECT f.*, p.ticker, p.side FROM fills f JOIN orders o ON f.order_id=o.id "
        "JOIN order_plans p ON o.plan_id=p.plan_id WHERE p.run_id=? ORDER BY f.filled_at, f.order_id, f.fill_seq",
        (run_id,),
    )
    return [dict(row) for row in rows]


def filled_quantity_for_plan(connection, plan_id: str) -> int:
    """신규와 정정 주문번호가 달라져도 같은 계획의 체결 수량을 합산한다."""
    return connection.execute(
        "SELECT coalesce(sum(f.quantity), 0) FROM fills f JOIN orders o ON f.order_id=o.id "
        "WHERE o.plan_id=? AND o.kind IN ('new','revise')", (plan_id,),
    ).fetchone()[0]


def run_has_order_requests(connection, run_id: str) -> bool:
    """주문 요청이 한 건이라도 있었다면 장 마감 후 건너뜀과 실패를 구분한다."""
    return connection.execute(
        "SELECT 1 FROM orders o JOIN order_plans p ON o.plan_id=p.plan_id WHERE p.run_id=? LIMIT 1",
        (run_id,),
    ).fetchone() is not None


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


def initial_positions(connection, run_id: str) -> dict[str, int] | None:
    """첫 잔고 스냅샷만 복원한다. 기록이 아예 없으면 None, 현금만 있으면 빈 dict다."""
    rows = connection.execute(
        "SELECT captured_at,ticker,quantity FROM snapshots WHERE run_id=? ORDER BY snapshot_id",
        (run_id,),
    ).fetchall()
    if not rows:
        return None
    positions = {}
    for captured_at, ticker, quantity in rows:
        if captured_at != rows[0][0] or ticker is None or ticker in positions:
            break
        positions[ticker] = quantity
    return positions


def record_reconciliation(connection, run_id: str, checked_at: datetime, differences: list) -> None:
    connection.execute(
        "INSERT INTO reconciliations (run_id, checked_at, differences, status, resolved_note) VALUES (?, ?, ?, ?, ?)",
        (run_id, checked_at.isoformat(), json.dumps(differences, ensure_ascii=False, allow_nan=False),
         "open" if differences else "resolved", None if differences else "잔고 일치"),
    )


def record_recovery_check(connection, run_id: str, checked_at: datetime, differences: list) -> None:
    """반복 복원 시 미해결 잔고 차이 하나를 갱신하고, 일치하면 해결 상태로 기록한다."""
    if differences:
        row = connection.execute(
            "SELECT reconciliation_id FROM reconciliations WHERE run_id=? AND status='open' "
            "ORDER BY reconciliation_id DESC LIMIT 1", (run_id,),
        ).fetchone()
        if row is not None:
            connection.execute(
                "UPDATE reconciliations SET checked_at=?, differences=? WHERE reconciliation_id=?",
                (checked_at.isoformat(), json.dumps(differences, ensure_ascii=False, allow_nan=False), row[0]),
            )
            return
    else:
        connection.execute(
            "UPDATE reconciliations SET status='resolved', resolved_note='재시작 복원 후 잔고 일치' "
            "WHERE run_id=? AND status='open'", (run_id,),
        )
    record_reconciliation(connection, run_id, checked_at, differences)


def open_reconciliations(connection) -> list[dict]:
    """운영자가 확인해야 하는 잔고 대조 기록을 조회한다."""
    rows = connection.execute(
        "SELECT c.reconciliation_id,c.run_id,c.checked_at,c.differences,r.job,r.status AS run_status "
        "FROM reconciliations c JOIN runs r ON r.run_id=c.run_id "
        "WHERE c.status='open' ORDER BY c.reconciliation_id"
    )
    return [dict(row) for row in rows]


def resolve_reconciliation(connection, reconciliation_id: int, note: str,
                           confirmed_positions: dict[str, int], resolved_at: datetime) -> None:
    """사람이 확인한 잔고와 해결 사유를 함께 기록한다. 주문·체결 기록은 보존한다."""
    if not connection.in_transaction:
        raise RuntimeError("잔고 해결 기록은 transaction 안에서 저장해야 합니다")
    if not isinstance(note, str) or not note.strip():
        raise ValueError("해결 사유를 입력해야 합니다")
    if not isinstance(confirmed_positions, dict) or any(
        not isinstance(ticker, str) or type(quantity) is not int or quantity <= 0
        for ticker, quantity in confirmed_positions.items()
    ):
        raise ValueError("확인한 보유 수량이 유효하지 않습니다")
    # 정리되지 않은 주문을 잔고 차이 해결만으로 통과시키지 않는다.
    if has_unresolved_orders(connection):
        raise ValueError("미완료 주문을 먼저 정리하고 체결 여부를 확인하세요")
    result = connection.execute(
        "UPDATE reconciliations SET status='resolved', resolved_note=? "
        "WHERE reconciliation_id=? AND status='open' AND EXISTS ("
        "SELECT 1 FROM runs r WHERE r.run_id=reconciliations.run_id AND r.status!='running')",
        (note.strip(), reconciliation_id),
    )
    if result.rowcount != 1:
        raise ValueError("해결 가능한 대조 기록이 없거나 실행이 아직 종료되지 않았습니다")
    # 기존 차이 내역과 해결 당시 잔고를 구별해 보관하고 현재까지 기록된 주문 ID를 남긴다.
    connection.execute(
        "INSERT INTO reconciliation_resolutions(reconciliation_id,resolved_at,confirmed_positions,last_order_id) "
        "SELECT ?,?,?,coalesce(max(id),0) FROM orders",
        (reconciliation_id, resolved_at.isoformat(), json.dumps(confirmed_positions, ensure_ascii=False)),
    )


def manually_confirmed_positions(connection, *, with_time=False):
    """수동 대조 이후 새 주문이 없는 동안 확인한 실제 잔고를 기준으로 반환한다."""
    row = connection.execute(
        "SELECT confirmed_positions, resolved_at FROM reconciliation_resolutions "
        "WHERE resolution_id=(SELECT max(resolution_id) FROM reconciliation_resolutions) "
        "AND last_order_id=(SELECT coalesce(max(id),0) FROM orders)"
    ).fetchone()
    if row is None:
        return None
    positions = json.loads(row[0])
    return (positions, row[1]) if with_time else positions


def daily_order_usage(connection, day: date, *, same_plan_id=None) -> tuple[int, set[str]]:
    # 같은 계획의 정정에서도 건수는 모두 세고, 중복 종목 검사에서만 해당 계획을 제외한다.
    rows = connection.execute(
        "SELECT p.ticker,p.plan_id FROM orders o JOIN order_plans p ON o.plan_id=p.plan_id "
        "WHERE date(o.requested_at, '+9 hours')=? OR date(o.requested_at) IS NULL", (day.isoformat(),),
    ).fetchall()
    return len(rows), {row[0] for row in rows if row[1] != same_plan_id}


def daily_new_order_count(connection, day: date, ticker: str) -> int:
    # IOC 신규 재주문 한도에는 거절·미확인 요청도 포함한다. 일일 전체 한도는 daily_order_usage가 따로 센다.
    return connection.execute(
        "SELECT count(*) FROM orders o JOIN order_plans p USING(plan_id) "
        "WHERE p.ticker=? AND o.kind='new' AND "
        "(date(o.requested_at,'+9 hours')=? OR date(o.requested_at) IS NULL)", (ticker, day.isoformat()),
    ).fetchone()[0]


def last_order_run_was_unknown(connection, day: date) -> bool:
    """당일 마지막 신규 요청이 있던 실행에서 주문 응답 유실로 실패했는지 확인한다."""
    row = connection.execute(
        "SELECT r.status,r.skip_reason FROM orders o JOIN order_plans p USING(plan_id) "
        "JOIN runs r USING(run_id) "
        "WHERE o.kind='new' AND date(o.requested_at,'+9 hours')=? ORDER BY o.id DESC LIMIT 1",
        (day.isoformat(),),
    ).fetchone()
    return row is not None and row["status"] == "failed" and row["skip_reason"] == "ORDER_UNKNOWN"


def rejected_reorder_plans(connection, day: date) -> dict[str, dict]:
    """명시적으로 거절된 종목의 최초 계획, 당일 누적 체결과 시도 횟수를 복원한다."""
    history = defaultdict(list)
    rows = connection.execute(
        "SELECT o.*, p.ticker,p.side,p.quantity,p.limit_price,p.status AS plan_status, "
        "r.status AS run_status,r.skip_reason,date(o.requested_at,'+9 hours') AS request_day "
        "FROM orders o JOIN order_plans p USING(plan_id) JOIN runs r USING(run_id) "
        "WHERE date(o.requested_at,'+9 hours')=? OR date(o.requested_at) IS NULL ORDER BY o.id",
        (day.isoformat(),),
    ).fetchall()
    for row in rows:
        history[row["ticker"]].append(row)
    eligible = {}
    for ticker, requests in history.items():
        first, last = requests[0], requests[-1]
        # 이전 버전의 DB는 최초 주문이 확실히 거절된 실행(ORDER_REJECTED)으로 구별한다.
        explicit = last["broker_rejected"] or (last["status"] == "rejected" and last["skip_reason"] == "ORDER_REJECTED")
        if (last["kind"] != "new" or not explicit or last["run_status"] != "failed"
                or any(r["status"] in ("requested", "unknown") or r["plan_status"] != "done"
                       or r["request_day"] is None or r["side"] != first["side"] for r in requests)):
            continue
        filled = sum(filled_quantity_for_plan(connection, plan_id) for plan_id in {r["plan_id"] for r in requests})
        eligible[ticker] = {"side": first["side"], "quantity": max(0, first["quantity"] - filled),
                            "limit_price": first["limit_price"],
                            "order_id": last["id"],
                            "attempts": sum(r["kind"] == "new" for r in requests)}
    return eligible


def pending_order_plans(connection) -> list[dict]:
    rows = connection.execute(
        "SELECT p.* FROM order_plans p WHERE p.status='sent' OR EXISTS ("
        "SELECT 1 FROM orders o WHERE o.plan_id=p.plan_id AND "
        "(o.status IN ('requested','unknown') OR (o.status='accepted' AND p.status!='done'))) "
        "ORDER BY p.run_id, p.plan_id"
    )
    return [dict(row) for row in rows]


def has_unresolved_orders(connection) -> bool:
    return bool(pending_order_plans(connection))


def interrupted_unreconciled_runs(connection) -> set[str]:
    # 중단되거나 실패한 실행의 주문을 나중에 정리해도 잔고 대조가 남을 수 있다.
    # 과거에 해결한 기록이 있더라도 새 미해결 대조가 남은 실행은 계속 차단한다.
    return {row[0] for row in connection.execute(
        "SELECT r.run_id FROM runs r WHERE r.job='rebalance' AND r.status='failed' "
        "AND (EXISTS (SELECT 1 FROM reconciliations c WHERE c.run_id=r.run_id AND c.status='open') "
        "OR (EXISTS (SELECT 1 FROM orders o JOIN order_plans p ON o.plan_id=p.plan_id "
        "WHERE p.run_id=r.run_id AND (r.skip_reason='INTERRUPTED_PREVIOUS_RUN' OR o.status='accepted')) "
        "AND NOT EXISTS (SELECT 1 FROM reconciliations c WHERE c.run_id=r.run_id AND c.status='resolved')))"
    )}


def needs_order_recovery(connection) -> bool:
    return has_unresolved_orders(connection) or bool(interrupted_unreconciled_runs(connection))


def orders_for_plan(connection, plan_id: str) -> list[dict]:
    return [dict(row) for row in connection.execute(
        "SELECT * FROM orders WHERE plan_id=? ORDER BY id", (plan_id,),
    )]


def new_order_quantity(order, plan_quantity):
    # 기존 DB는 신규 주문이 계획당 한 번이라 계획 수량을 사용했다. 정정·취소는 잔량 전체 요청이다.
    return (order["requested_quantity"] or plan_quantity) if order["kind"] == "new" else None


def order_number_used(connection, day: date, order_no: str) -> bool:
    # 증권사 주문번호는 날짜별로 재사용될 수 있으므로 한국 날짜도 비교한다.
    return connection.execute(
        "SELECT 1 FROM orders WHERE order_no=? AND "
        "(date(requested_at,'+9 hours')=? OR date(requested_at) IS NULL) LIMIT 1",
        (order_no, day.isoformat()),
    ).fetchone() is not None


def fail_interrupted_runs(connection, current_run_id: str, finished_at: datetime) -> int:
    """실행 잠금을 새로 얻은 프로세스가 종료되지 못한 이전 리밸런싱 기록을 정리한다."""
    return connection.execute(
        "UPDATE runs SET status='failed', finished_at=?, skip_reason='INTERRUPTED_PREVIOUS_RUN' "
        "WHERE job='rebalance' AND status='running' AND run_id!=?",
        (finished_at.isoformat(), current_run_id),
    ).rowcount
