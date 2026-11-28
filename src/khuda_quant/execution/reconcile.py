# 사후 대조 — 체결이 끝난 뒤 KIS 잔고와 내부 기록(SQLite)을 비교
# - 잔고는 inquire_balance로 조회 (하루치 체결 조회는 모의 15건 초과 시 연속조회 버그에 걸림)
# - 결과는 store의 reconciliations에 기록, 불일치면 알림

import json
from datetime import datetime, timezone

import pandas as pd


def compare_positions(expected, actual):
    """체결을 반영한 내부 수량과 조회된 계좌 수량을 종목별로 비교한다."""
    positions = pd.DataFrame({
        "expected": pd.Series(expected, dtype="int64"),
        "actual": pd.Series(actual, dtype="int64"),
    }).fillna(0).astype("int64")
    positions["difference"] = positions["actual"] - positions["expected"]
    return positions.loc[positions["difference"].ne(0)].rename_axis("ticker").reset_index()


def reconcile(connection, run_id, expected, actual, *, notify=None):
    """불일치를 SQLite에 기록하고 호출자가 제공한 알림으로 전달한다."""
    differences = compare_positions(expected, actual)
    if differences.empty:
        return differences
    details = differences.to_json(orient="records")
    connection.execute(
        "INSERT INTO reconciliations (run_id, checked_at, differences) VALUES (?, ?, ?)",
        (run_id, datetime.now(timezone.utc).isoformat(), details),
    )
    if notify is not None:
        notify("reconciliation_mismatch", json.loads(details))
    return differences
