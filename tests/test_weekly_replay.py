"""uv run --locked python -m pytest -v tests/test_weekly_replay.py -s
2026년 10월 팀 예시 전용. CSV는 pytest 임시 경로에만 생성하며 주문하지 않는다.
주간 일정 대조는 독립 검사이고 외부 CSV 재생 프로그램의 허용 여부는 관찰만 한다.
"""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path

import pandas as pd
import pytest
import yaml

from jobs import backtest

ROOT = Path(__file__).resolve().parents[1]
CFG = ROOT / "tests/fixtures/momentum_mock.yaml"
PRICES = ROOT / "examples/week2/prices.csv"
# 팀의 10월 독립 검산표. 월요일 5일과 금요일 9일의 휴장을 반영한다.
SCHEDULE = {"2026-10-06": "2026-10-02", "2026-10-12": "2026-10-08",
            "2026-10-19": "2026-10-16", "2026-10-26": "2026-10-23"}
VERSION = yaml.safe_load(CFG.read_text(encoding="utf-8"))["strategy"]["version"]


def run(out, *args):
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
        try:
            backtest.main(["--settings", str(CFG), "--prices", str(PRICES),
                           "--output", str(out), *args])
        except SystemExit as exc:
            if exc.code != 2:
                raise
            return errors.getvalue().strip().splitlines()[-1]
    assert (out / "daily.csv").is_file()
    return None


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    out = tmp_path_factory.mktemp("oct")
    error = run(out)
    assert error is None, error
    return out


def read(out):
    return pd.read_csv(out / "targets.csv", dtype={"ticker": str})


def weekly_issues(table):
    actual = set(table.execution_date)
    issues = set()
    if set(SCHEDULE) - actual:
        issues.add("missing")
    if actual - set(SCHEDULE):
        issues.add("unexpected")
    for day, signal in SCHEDULE.items():
        rows = table[table.execution_date == day]
        if not rows.empty and not rows.as_of.eq(signal).all():
            issues.add("stale")
    if not table.strategy_version.eq(VERSION).all():
        issues.add("version")
    return issues


def replay(tmp_path, table):
    path = tmp_path / "input.csv"
    table.to_csv(path, index=False)
    return run(tmp_path / "out", "--strategy", "targets", "--targets", str(path))


def test_normal_weekly_schedule(baseline, tmp_path):
    rows = read(baseline)
    assert not weekly_issues(rows)
    assert replay(tmp_path, rows) is None
    assert (baseline / "daily.csv").read_bytes() == (tmp_path / "out/daily.csv").read_bytes()


@pytest.mark.parametrize("case", ["missing", "unexpected", "stale"])
def test_schedule_audit(case, baseline, tmp_path):
    rows = read(baseline)
    last = rows.execution_date == "2026-10-26"
    if case == "missing":
        rows = rows[rows.execution_date != "2026-10-12"]
        expected = {"missing"}
    elif case == "unexpected":
        rows.loc[last, "execution_date"] = "2026-10-27"
        expected = {"missing", "unexpected"}
    else:
        rows.loc[last, "as_of"] = "2026-10-02"
        expected = {"stale"}
    assert weekly_issues(rows) == expected
    error = replay(tmp_path, rows)
    if error is None:
        print(f"\n{case} | 주간 대조에서 탐지 | 기존 재생은 허용")
    else:
        print(f"\n{case} | 주간 대조에서 탐지 | 기존 재생 중단: {error}")


def test_pinned_version(baseline, tmp_path):
    rows = read(baseline)
    rows.loc[rows.execution_date == "2026-10-19", "strategy_version"] = "other-v2"
    assert weekly_issues(rows) == {"version"}
    error = replay(tmp_path, rows)
    assert error and "strategy.version" in error, error
    assert not (tmp_path / "out/daily.csv").exists()


@pytest.mark.parametrize("start,end", [("2026-10-01", "2026-10-30"),
                                        ("2026-10-12", "2026-10-30")])
def test_benchmark_dates_and_return(start, end, tmp_path):
    out = tmp_path / "window"
    error = run(out, "--start", start, "--end", end)
    assert error is None, error
    prices = pd.read_csv(PRICES, dtype={"ticker": str})
    index = prices[prices.ticker == "069500"].set_index("date").sort_index().loc[start:end, "close"]
    daily = pd.read_csv(out / "daily.csv", index_col="date")
    metrics = pd.read_csv(out / "metrics.csv", index_col=0)["value"]
    assert daily.index.tolist() == index.index.tolist()
    assert daily.benchmark_close.tolist() == index.tolist()
    assert metrics.benchmark_return == pytest.approx(index.loc[end] / index.loc[start] - 1)
    assert metrics["return"] == pytest.approx(daily.equity.iloc[-1] / 2_000_000 - 1)
    print(f"\n{start} ~ {end} | {len(daily)}거래일 | 전략 {metrics['return']:.4%} | 벤치마크 {metrics.benchmark_return:.4%}")
