"""대시보드가 실제 실행 코드(jobs.core_satellite)가 남긴 DB·전략 상태를 그대로 읽는지 확인한다. 외부 시세는 쓰지 않는다."""

from contextlib import closing
from datetime import datetime, time
import hashlib
import json
import math
import sqlite3
import statistics
from types import SimpleNamespace
import threading
import urllib.error
import urllib.request

import pandas as pd
import pytest

from jobs import daily, dashboard
from khuda_quant.market_day import KST
from khuda_quant.reporting.kpi_report import METRICS
from khuda_quant.store import db, kpi

if __package__:
    from .test_core_satellite import CORE, DAY1, DAY2, DAY3
    from .test_core_satellite_job import World
else:
    from test_core_satellite import CORE, DAY1, DAY2, DAY3
    from test_core_satellite_job import World

BENCH = {str(day.date()): value for day, value in ((DAY1, 800.0), (DAY2, 808.0), (DAY3, 792.0))}


@pytest.fixture
def operated(tmp_path, monkeypatch):
    """시작 → 손절 → 교체 3거래일. 폴더 이름만 실제 배치와 같게 두고 15:36 조회도 실제 코드로 남긴다."""
    world = World(tmp_path)
    broker = world.broker
    broker.positions = lambda: {t: row["qty"] for t, row in broker.holdings().items()}
    broker.order_observation = lambda day: []
    broker.position_observation = lambda: {"positions": broker.positions(), "cash": {"prvs_rcdl_excc_amt": broker.cash}}
    monkeypatch.setattr(daily, "datetime", SimpleNamespace(now=lambda tz=None: world.now))
    (tmp_path / "data").mkdir()
    (tmp_path / "core_satellite" / "상태").mkdir(parents=True)

    def day(stamp, mode="trade"):
        assert world.run(stamp, mode) == ("ok", None), world.alerts
        world.now = datetime.combine(stamp.date(), time(15, 36), KST)
        with closing(db.connect(tmp_path / "t.sqlite3")) as connection:
            db.start_run(connection, f"c{stamp.date()}", world.now, job="kpi_capture")
            kpi.save_run_context(connection, f"c{stamp.date()}", stamp.date(), "paper", "pre_close", {})
            assert daily.capture_pre_close(connection, f"c{stamp.date()}", broker, stamp.date())

    day(DAY1, "start")
    stop = next(iter(world.state()["보유"]))
    world.market.update({stop: 8500, CORE: 82000})
    day(DAY2)
    world.market[CORE] = 81000
    day(DAY3)
    (tmp_path / "t.sqlite3").rename(tmp_path / "data" / "operations-paper.sqlite3")
    (tmp_path / "상태").rename(tmp_path / "core_satellite" / "상태" / "paper")
    return SimpleNamespace(root=tmp_path, broker=broker, stop=stop)


def build(root, day=DAY3, bench=BENCH):
    return dashboard.build(root, "paper", "", dashboard.Market({"KPI200": bench}), str(day.date()), "2026-12-23T16:00:00+09:00")


def test_reads_records_written_by_the_real_job(operated):
    result, broker = build(operated.root), operated.broker
    assert [row["d"] for row in result["series"]] == list(BENCH) and not result["notes"]
    assert all(check["ok"] for check in result["checks"]) and len(result["checks"]) == 5, result["checks"]
    # 증권사 계좌(현금 200만원 중 160만원 운용)와 비교. 대역은 비용을 떼지 않으므로 기록된 비용만큼 차이 난다
    account = broker.cash + sum(q * broker.market[t] for t, q in broker.positions().items())
    assert result["nav"] + result["cost"]["total"] == pytest.approx(account - 400_000, abs=1)
    assert {h["code"]: h["qty"] for h in result["holdings"]} == broker.positions()
    lost = next(row for row in result["contributions"] if row["code"] == operated.stop)
    assert not lost["held"] and lost["contrib"] < 0
    assert {trade["side"] for trade in result["trades"]} == {"매수", "매도"}


def test_parts_add_up_to_total_return(operated):
    result = build(operated.root)
    total = result["series"][-1]["cum"]
    for parts in (result["contributions"], result["sleeves"]):
        assert sum(row["contrib"] for row in parts) == pytest.approx(total)
    assert dashboard.compound(row["ret"] for row in result["series"]) == pytest.approx(total)
    assert sum(row["value"] for row in result["allocation"]) == pytest.approx(result["nav"])
    assert result["periods"][-1]["bench"] == pytest.approx(792 / 800 - 1)
    assert "sharpe" not in result["risk"]  # 이틀치로 연율화하지 않는다


def test_missing_benchmark_or_records_is_reported(operated, tmp_path_factory):
    result = build(operated.root, bench={})
    assert not result["has_bench"] and result["nav"] > 0
    with pytest.raises(LookupError):
        build(tmp_path_factory.mktemp("empty"))


def test_read_only(operated):
    def hashes():
        return {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in operated.root.rglob("*") if path.is_file()}
    before = hashes()
    build(operated.root)
    assert hashes() == before
    with closing(dashboard.open_readonly(operated.root / "data" / "operations-paper.sqlite3")) as connection:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM runs")


def test_server_accepts_only_local_get(operated):
    server = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.handler(
        operated.root, "paper", dashboard.Market({"KPI200": BENCH}), 0.0))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        assert "코어-새틀라이트" in urllib.request.urlopen(url + "/").read().decode()
        assert json.load(urllib.request.urlopen(url + "/api"))["env"] == "paper"
        for request, code in ((urllib.request.Request(url + "/api", method="POST"), 501),
                              (urllib.request.Request(url + "/api", headers={"Host": "example.com"}), 403)):
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(request)
            assert error.value.code == code
    finally:
        server.shutdown()
        server.server_close()


def test_risk_metrics():
    ours, theirs = [0.01, -0.02, 0.015, 0.0] * 6, [0.005, -0.01, 0.01, 0.002] * 6
    result = dashboard.risk(ours, theirs)
    assert result["vol"] == pytest.approx(statistics.stdev(ours) * math.sqrt(252))
    assert result["beta"] == pytest.approx(pd.Series(ours).cov(pd.Series(theirs)) / pd.Series(theirs).var())
    assert dashboard.drawdowns([100, 120, 90, 130]) == pytest.approx([0, 0, -0.25, 0])
    assert len(dashboard.KPI_NAMES) == len(METRICS)
