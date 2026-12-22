"""전략 입력과 백테스트 결과 저장 검사. 실제 주문 없이 임시 경로만 사용한다."""
from pathlib import Path

import pandas as pd
import pytest

from jobs import backtest
from khuda_quant.strategy.momentum import generate_targets

ROOT = Path(__file__).resolve().parents[1]
MOCK = ROOT / "tests/fixtures/momentum_mock.yaml"
PRICES = ROOT / "examples/week2/prices.csv"


@pytest.mark.parametrize("field,value", [
    ("lookback", True), ("lookback", 1.5), ("lookback", 0),
    ("top_n", True), ("top_n", 1.5), ("top_n", 0),
    ("invested", True), ("invested", False), ("invested", 1.01),
    ("invested", float("nan")), ("invested", "0.8"),
])
def test_bad_param(field, value):
    prices = pd.DataFrame(columns=["091160", "102970"])
    with pytest.raises(ValueError, match=field):
        generate_targets(prices, [], **{field: value})


def test_full_investment():
    prices = backtest.read_prices(PRICES)[["091160", "102970"]]
    rows = generate_targets(prices, [pd.Timestamp("2026-10-26")], invested=1, top_n=1)
    assert sorted(rows.target_weight) == [0, 1]


def test_daily_rebalance_uses_previous_session_on_any_trading_day():
    prices = backtest.read_prices(PRICES)[["091160", "102970", "117700"]]
    monday, tuesday = pd.Timestamp("2026-10-26"), pd.Timestamp("2026-10-27")
    assert generate_targets(prices, [tuesday]).empty  # 주간(기본)은 그 주 첫 거래일에만 낸다
    daily = generate_targets(prices, [monday, tuesday], rebalance="daily")
    assert sorted(set(zip(daily.as_of, daily.execution_date))) == [
        (pd.Timestamp("2026-10-23"), monday), (monday, tuesday)]  # 실행일 직전 거래일까지만 본다
    assert set(daily.strategy_version) == {"momentum-20-2-0.8-daily-v1"}
    weekly = generate_targets(prices, [monday])  # 주 첫 거래일에는 주간과 같은 종목·비중
    assert list(weekly.target_weight) == list(daily[daily.execution_date == monday].target_weight)
    with pytest.raises(ValueError, match="rebalance"):
        generate_targets(prices, [monday], rebalance="monthly")


@pytest.mark.parametrize("mode", [[], ["--strategy", "momentum"]])
def test_targets_need_replay_mode(tmp_path, capsys, mode):
    out = tmp_path / "output"
    args = ["--settings", str(MOCK), "--prices", str(PRICES), "--output", str(out)]
    with pytest.raises(SystemExit) as exc:
        backtest.main(args + mode + ["--targets", str(tmp_path / "ignored.csv")])
    assert exc.value.code == 2
    assert "--strategy targets" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize("header", [
    'ticker,target_weight,"target_weight"',
    'ticker,target_weight, target_weight ',
    'target_weight,ticker,ticker',
])
def test_repeated_headers(tmp_path, header):
    path = tmp_path / "weights.csv"
    path.write_text("\n" + header + "\n091160,0.4,0.0\n", encoding="utf-8-sig")
    with pytest.raises(ValueError, match="중복 열"):
        backtest.read_targets(path)


def test_ticker_leading_zero(tmp_path):
    path = tmp_path / "weights.csv"
    path.write_text("ticker,target_weight\n091160,0.4\n", encoding="utf-8-sig")
    assert backtest.read_targets(path).ticker.iloc[0] == "091160"


def _write(out, marker, exposure):
    targets = pd.DataFrame({"target_weight": [marker]})
    daily = pd.DataFrame({"equity": [marker]})
    metrics = pd.Series({"return": marker}, name="value")
    backtest.save_results(out, targets, daily, metrics, exposure)


def _files(out):
    return {p.name: p.read_bytes() for p in out.iterdir() if p.is_file()}


@pytest.mark.parametrize("existing", [False, True])
def test_replace_failure_rolls_back(tmp_path, monkeypatch, existing):
    if existing:
        _write(tmp_path, 0.1, [("2026-10-06", 0.1)])
    (tmp_path / "notes.txt").write_text("keep", encoding="utf-8")
    before = _files(tmp_path)
    original = Path.replace

    def interrupt(path, dest):
        if Path(dest) == tmp_path / "metrics.csv":
            raise PermissionError("locked file")
        return original(path, dest)

    monkeypatch.setattr(Path, "replace", interrupt)
    with pytest.raises(PermissionError, match="locked file"):
        _write(tmp_path, 0.4, [])
    assert _files(tmp_path) == before


def test_write_failure_keeps_previous_results(tmp_path, monkeypatch):
    _write(tmp_path, 0.1, [("2026-10-06", 0.1)])
    before = _files(tmp_path)

    def interrupt(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(pd.Series, "to_csv", interrupt)
    with pytest.raises(OSError, match="disk full"):
        _write(tmp_path, 0.5, [])
    assert _files(tmp_path) == before


def test_preserve_unrelated_exposure_file(tmp_path):
    other = tmp_path / "exposure.csv"
    other.write_bytes(b"personal,notes\n1,keep\n")
    _write(tmp_path, 0.4, [])
    assert other.read_bytes() == b"personal,notes\n1,keep\n"
