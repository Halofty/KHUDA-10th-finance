"""팀이 신호 기준일별로 수집한 candidates.csv를 읽는다."""
from pathlib import Path

import numpy as np
import pandas as pd


def configured_candidates_path(value) -> Path:
    """설정에 들어 있는 상대 경로는 연구와 운용이 공유하는 프로젝트 기준으로 해석한다."""
    path = Path(value)
    return path if path.is_absolute() else Path(__file__).resolve().parents[3] / path


def read_candidates(path):
    rows = pd.read_csv(path, dtype={"ticker": str, "passes": str}, parse_dates=["as_of"])
    flag = rows.passes.str.lower().map({"true": True, "false": False})
    mega = pd.to_numeric(rows.megacap_weight, errors="raise")
    if (rows.duplicated(["as_of", "ticker"]).any() or flag.isna().any()
            or rows[["as_of", "ticker"]].isna().any().any()
            or not np.isfinite(mega).all() or not mega.between(0, 1).all()):
        raise ValueError("후보 표 날짜·종목 중복 또는 passes/megacap_weight 오류")
    return rows.assign(passes=flag, megacap_weight=mega).set_index(["as_of", "ticker"])


def snapshot(candidates, signal, tickers):
    if signal not in candidates.index.get_level_values("as_of"):
        raise ValueError(f"{signal.date()} 기준 후보 스냅샷이 필요합니다")
    rows = candidates.loc[signal].reindex(tickers)
    if rows.passes.isna().any():
        raise ValueError("해당 기준일에 가격 후보와 매칭되지 않는 종목이 있습니다")
    return rows
