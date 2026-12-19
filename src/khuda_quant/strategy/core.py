"""전략 출력 계약과 등록된 연구 전략."""
import numpy as np
import pandas as pd

TARGET_COLUMNS = ["as_of", "execution_date", "ticker", "target_weight", "strategy_version"]


def check_targets(rows):
    missing = set(TARGET_COLUMNS) - set(rows.columns)
    if missing:
        raise ValueError(f"누락된 목표비중 열: {sorted(missing)}")
    targets = rows[TARGET_COLUMNS].copy()
    if targets.empty or targets.isna().any().any():
        raise ValueError("비어 있는 전략 출력 또는 누락 값")
    for column in ("as_of", "execution_date"):
        targets[column] = pd.to_datetime(targets[column], format="%Y-%m-%d")
    weights = pd.to_numeric(targets.target_weight, errors="raise")
    targets["target_weight"] = weights
    # 개별 종목은 0~1로 제한하고, 합계에만 부동소수점 오차를 허용한다.
    if (not np.isfinite(weights).all() or (weights < 0).any() or (weights > 1).any()
            or (targets.groupby("execution_date").target_weight.sum() > 1 + 1e-12).any()):
        raise ValueError("목표 비중 범위 오류")
    if (targets.as_of >= targets.execution_date).any():
        raise ValueError("신호 기준일은 체결일보다 앞서야 합니다")
    if targets.duplicated(["execution_date", "ticker"]).any():
        raise ValueError("하루에 같은 종목의 목표 비중이 두 개입니다")
    if (targets.groupby("execution_date")[["as_of", "strategy_version"]].nunique() > 1).any().any():
        raise ValueError("리밸런싱마다 기준일과 버전은 하나여야 합니다")
    return targets.sort_values(["execution_date", "ticker"])


def load_strategy(name):
    if name == "momentum":
        from .momentum import generate_targets
        return generate_targets
    raise ValueError(f"등록되지 않은 전략: {name}")
