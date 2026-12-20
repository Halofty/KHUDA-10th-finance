"""전략 출력 계약과 등록된 연구 전략."""
import numpy as np
import pandas as pd

from khuda_quant.data.schema import valid_price_ticker

TARGET_COLUMNS = ["as_of", "execution_date", "ticker", "target_weight", "strategy_version"]


def targets_from_weights(weights, *, tickers, as_of, execution_date, strategy_version, read_listing):
    """종목명 또는 코드별 비중을 단일 실행일의 목표 비중 표로 변환한다."""
    if not weights or any(not isinstance(name, str) or not name.strip() for name in weights):
        raise ValueError("전략 dict에 유효한 종목명 또는 코드가 필요합니다")

    configured = set(tickers)
    named_codes = {}
    if any(name.strip() not in configured for name in weights):
        try:
            listing = read_listing()
            named_codes = listing.groupby(listing["name"].str.strip())["ticker"].agg(set).to_dict()
        except Exception:
            raise ValueError("ETF 종목명 목록을 조회할 수 없습니다") from None

    resolved = {}
    for name, weight in weights.items():
        key = name.strip()
        codes = {key} if key in configured else named_codes.get(key, set())
        if len(codes) != 1:
            raise ValueError("ETF 종목명을 하나의 종목코드로 확인할 수 없습니다")
        ticker = next(iter(codes))
        if ticker not in configured or ticker in resolved:
            raise ValueError("설정 후보에 없는 종목이거나 같은 종목코드가 중복되었습니다")
        resolved[ticker] = weight

    # 선택하지 않은 후보는 0%로 명시하고 비중 검증은 기존 주문 검사에 맡긴다.
    return pd.DataFrame(
        [(as_of, execution_date, ticker, resolved.get(ticker, 0), strategy_version) for ticker in tickers],
        columns=TARGET_COLUMNS,
    )


def check_targets(rows):
    missing = set(TARGET_COLUMNS) - set(rows.columns)
    if missing:
        raise ValueError(f"누락된 목표비중 열: {sorted(missing)}")
    targets = rows[TARGET_COLUMNS].copy()
    if targets.empty or targets.isna().any().any():
        raise ValueError("비어 있는 전략 출력 또는 누락 값")
    for column in ("as_of", "execution_date"):
        targets[column] = pd.to_datetime(targets[column], format="%Y-%m-%d")
    # 문자열 NaT는 날짜로 변환한 뒤에야 결측값이 된다.
    if targets[["as_of", "execution_date"]].isna().any().any():
        raise ValueError("신호 기준일 또는 체결일이 비어 있습니다")
    if not targets.ticker.map(valid_price_ticker).all():
        raise ValueError("목표 종목코드는 대문자 또는 숫자로 된 6자리 문자열이어야 합니다")
    if not targets.strategy_version.map(lambda v: isinstance(v, str) and bool(v.strip())).all():
        raise ValueError("전략 버전은 공백이 아닌 문자열이어야 합니다")
    if targets.target_weight.map(lambda v: isinstance(v, (bool, np.bool_))).any():
        raise ValueError("목표 비중에는 참·거짓을 사용할 수 없습니다")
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
