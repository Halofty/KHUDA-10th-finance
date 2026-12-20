from datetime import date
from decimal import Decimal

import pandas as pd
import pytest

from khuda_quant.data.fetchers import FdrFetcher
from khuda_quant.strategy.core import TARGET_COLUMNS, check_targets, targets_from_weights


def _targets(*weights):
    return pd.DataFrame([
        dict(as_of="2026-10-02", execution_date="2026-10-06", ticker=ticker,
             target_weight=weight, strategy_version="demo")
        for ticker, weight in zip(("091160", "102970")[:len(weights)], weights, strict=True)
    ])


@pytest.mark.parametrize("weights", [(1.0,), (0.0, 1.0), (0.5, 0.5 + 5e-13)])
def test_valid_target_weights(weights):
    result = check_targets(_targets(*weights))
    assert result.target_weight.tolist() == list(weights)


@pytest.mark.parametrize("weights", [(1 + 5e-13,), (-5e-13,), (0.5, 0.5 + 2e-12)])
def test_invalid_target_weights(weights):
    with pytest.raises(ValueError, match="목표 비중 범위 오류"):
        check_targets(_targets(*weights))


@pytest.fixture
def dict_inputs(monkeypatch):
    tickers = ["091160", "102970", "117700"]
    listing = pd.DataFrame({
        "Symbol": tickers + ["069500", "091160", "102970"],
        "Name": ["KODEX 반도체", "KODEX 증권", "KODEX 건설", "KODEX 200", "동일 이름", "동일 이름"],
    })
    monkeypatch.setattr("khuda_quant.data.fetchers.fdr.StockListing", lambda market: listing)
    return dict(tickers=tickers, as_of=date(2026, 10, 23), execution_date=date(2026, 10, 26),
                strategy_version="named-v1", read_listing=FdrFetcher.etf_listing)


def test_strategy_dict_converts_names_and_preserves_weights(dict_inputs):
    result = targets_from_weights({" KODEX 반도체 ": Decimal("0.2"), "102970": 0.4}, **dict_inputs)
    assert result.columns.tolist() == TARGET_COLUMNS
    assert result.ticker.tolist() == dict_inputs["tickers"]
    assert result.target_weight.tolist() == [Decimal("0.2"), 0.4, 0]
    assert isinstance(result.target_weight.iloc[0], Decimal)
    assert result.as_of.tolist() == [dict_inputs["as_of"]] * 3
    assert result.execution_date.tolist() == [dict_inputs["execution_date"]] * 3
    assert result.strategy_version.tolist() == [dict_inputs["strategy_version"]] * 3


def test_strategy_dict_code_only_skips_lookup(dict_inputs):
    dict_inputs["read_listing"] = lambda: pytest.fail("코드 입력에 종목명 조회가 발생했습니다")
    result = targets_from_weights({"091160": 0.2, "117700": 0.8}, **dict_inputs)
    assert result.target_weight.tolist() == [0.2, 0, 0.8]


@pytest.mark.parametrize("weights", [
    {}, {9160: 0.2}, {" ": 0.2}, {"없는 ETF": 0.2}, {"KODEX 200": 0.2},
    {"KODEX 반도체": 0.2, "091160": 0.2}, {"동일 이름": 0.2},
])
def test_strategy_dict_rejects_invalid_or_ambiguous_names(dict_inputs, weights):
    with pytest.raises(ValueError):
        targets_from_weights(weights, **dict_inputs)


def test_strategy_dict_blocks_when_listing_unavailable(dict_inputs):
    def unavailable():
        raise OSError("연결 실패")

    dict_inputs["read_listing"] = unavailable
    with pytest.raises(ValueError, match="ETF 종목명 목록을 조회할 수 없습니다"):
        targets_from_weights({"KODEX 반도체": 0.2}, **dict_inputs)
