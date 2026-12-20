import pandas as pd
import pytest

from khuda_quant.strategy.core import check_targets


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
