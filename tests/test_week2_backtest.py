import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from khuda_quant.strategy.core import check_targets

ROOT = Path(__file__).resolve().parents[1]
# 예제 검증은 시험용 설정으로 고정한다. config/settings.yaml의 확정 전략이 바뀌어도 결과가 달라지지 않게
SETTINGS = ["--settings", "tests/fixtures/momentum_mock.yaml"]


def test_month_matches_independent_check(tmp_path):
    for args in (["jobs/backtest.py", *SETTINGS, "--output", str(tmp_path)],
                 ["examples/week2/check_month.py", str(tmp_path)],
                 ["jobs/backtest.py", *SETTINGS, "--strategy", "targets", "--targets",
                  str(tmp_path / "targets.csv"), "--output", str(tmp_path / "replay")]):
        subprocess.run([sys.executable, *args], cwd=ROOT, check=True)
    assert (tmp_path / "daily.csv").read_bytes() == (tmp_path / "replay/daily.csv").read_bytes()


@pytest.mark.parametrize("day,weight", [("2026-10-06", 0.4), ("2026-10-02", -0.1),
                                        ("2026-10-02", 1.01)])
def test_invalid_targets(day, weight):
    row = dict(as_of=day, execution_date="2026-10-06", ticker="091160",
               target_weight=weight, strategy_version="demo")
    with pytest.raises(ValueError):
        check_targets(pd.DataFrame([row]))


def test_candidate_data_must_be_from_signal_date(tmp_path):
    from khuda_quant.strategy.universe import read_candidates, snapshot
    path = tmp_path / "candidates.csv"
    path.write_text("as_of,ticker,passes,megacap_weight\n2026-10-02,091160,True,0.25\n")
    table = read_candidates(path)
    assert snapshot(table, pd.Timestamp("2026-10-02"), ["091160"]).megacap_weight.iloc[0] == 0.25
    with pytest.raises(ValueError):
        snapshot(table, pd.Timestamp("2026-09-30"), ["091160"])
