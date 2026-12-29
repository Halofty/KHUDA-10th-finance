"""코어-새틀라이트 운용 현황 대시보드 [운용, 보기 전용]. 운용 DB와 전략 상태를 읽어 성과·위험·보유·운영 KPI를 보여 준다.

  uv run python -m jobs.dashboard --env paper     → http://localhost:8787 (이 컴퓨터에서만 열린다)

- 주문·KIS 호출·파일 쓰기 기능이 없다. DB는 읽기 전용으로 열고 실행 잠금을 쓰지 않으므로 15:00 주문과 함께 켜 두어도 된다.
- 장중 현재가와 KOSPI 200은 네이버 공개 시세로 받는다. 운용의 KIS 호출 한도를 쓰지 않는다.
- 일별 종가는 15:36 조회(kpi_observations의 valuation)를 쓴다. 전략 기록에 없는 배당·분배금은 수익률에 넣지 않는다."""
import argparse, csv, json, math, re, sqlite3, statistics as st, threading, time, urllib.request
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote as urlquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
PAGE = Path(__file__).with_name("dashboard.html")
KST = timezone(timedelta(hours=9))
CORE, BENCH = "069500", "KPI200"
YEAR, MIN_DAYS, ROLL = 252, 20, 10      # 연율화 지표는 일간 수익률 20개부터 보여 준다
KPI_NAMES = ["중복 전송", "잔고 불일치", "미체결 확인", "시세 위반 전송", "수량·예산 초과", "STOP 중 전송", "평균 슬리피지", "매도 대금 확보율",
             "목표 주문 완료율", "비중 오차", "신호·계획 저장", "시간 내 처리", "장애 복구 시험", "중요 알림 수신", "무인 실행"]


# ── 외부 시세: 네이버 공개 시세. sample은 테스트용 {종목: {날짜: 종가}} ──
class Market:
    def __init__(self, sample=None):
        self.sample, self.cache = sample, {}

    def _get(self, url, keep):
        at, text = self.cache.get(url, (0, None))
        if text is None or time.time() - at > keep:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=8) as reply:
                text = reply.read().decode("utf-8", "replace")
            self.cache[url] = time.time(), text
        return text

    def history(self, symbol, first, last):
        """{날짜: 종가}. 종목은 배당·분할이 소급 반영된 수정주가라 DB에 종가가 없을 때만 쓴다."""
        if self.sample:
            return {d: v for d, v in self.sample.get(symbol, {}).items() if first <= d <= last}
        a, b = first.replace("-", ""), last.replace("-", "")
        text = self._get(f"https://api.finance.naver.com/siseJson.naver?symbol={symbol}&requestType=1&startTime={a}&endTime={b}&timeframe=day", 60)
        rows = re.findall(r'\["(\d{8})",\s*[\d.]+,\s*[\d.]+,\s*[\d.]+,\s*([\d.]+)', text)
        return {f"{d[:4]}-{d[4:6]}-{d[6:]}": float(v) for d, v in rows}

    def quotes(self, codes):
        """{코드: (가격, 전일 대비 %, 체결시각)}"""
        if self.sample or not codes:
            return {}
        out = {}
        for kind, names in (("stock", sorted(set(codes) - {BENCH})), ("index", [BENCH])):
            if names:
                text = self._get(f"https://polling.finance.naver.com/api/realtime/domestic/{kind}/{','.join(names)}", 30)
                for row in json.loads(text)["datas"]:
                    out[row["itemCode"]] = (float(row["closePriceRaw"]), float(row["fluctuationsRatioRaw"]), row["localTradedAt"])
        return out


# ── 운용 기록 읽기 ──
def read_csv(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    for row in rows:
        if "종목코드" in row:
            row["종목코드"] = row["종목코드"].zfill(6)
    return rows


def open_readonly(path):
    connection = sqlite3.connect(f"file:{urlquote(str(path))}?mode=ro", uri=True, timeout=3, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def strategy_values(repo):
    """설정.py에서 화면에 필요한 값만 읽는다 (실행하지 않음)."""
    values = {"인덱스_비중": 0.65, "종목수": 7, "버퍼": 20, "손절": 0.15, "거래주기": 2, "수수료": 0.00015, "슬리피지": 0.001}
    path = repo / "core_satellite" / "설정.py"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    for key in values:
        found = re.search(rf"^{key}\s*=\s*([\d.]+)", text, re.M)
        if found:
            values[key] = float(found[1])
    return values


def folders(repo, env):
    """{이름: 상태 폴더}. 진행 중인 운용이 먼저, 끝난 운용은 최근 순."""
    base = repo / "core_satellite" / "상태"
    found = {"current": base / env} if (base / env / "운용상태.json").exists() else {}
    past = [p for p in (base / "지난운용").glob("*") if (p / "운용상태.json").exists()] if (base / "지난운용").exists() else []
    return found | {p.name: p for p in sorted(past, reverse=True)}


def read_db(path, env, first, last):
    """DB 잠금을 오래 잡지 않도록 짧은 조회만 하고 바로 닫는다."""
    out = {"closes": defaultdict(dict), "broker": None, "runs": [], "kpi": None, "open": 0, "unknown": 0}
    with closing(open_readonly(path)) as db:
        seen = "FROM kpi_observations o JOIN kpi_run_contexts c USING(run_id) WHERE c.environment=? AND c.execution_date BETWEEN ? AND ?"
        key = (env, first, last)
        for row in db.execute(f"SELECT c.execution_date d, o.payload p {seen} AND o.kind='valuation' AND c.mode='pre_close' "
                              "AND o.payload IS NOT NULL ORDER BY o.observation_id", key):
            for ticker, value in json.loads(row["p"]).items():
                if (value.get("price") or 0) > 0:
                    out["closes"][row["d"]][ticker] = float(value["price"])
        row = db.execute(f"SELECT o.observed_at t, o.payload p {seen} AND o.kind='positions' AND o.payload IS NOT NULL "
                         "ORDER BY o.observation_id DESC LIMIT 1", key).fetchone()
        if row:
            out["broker"] = {"at": row["t"], "positions": json.loads(row["p"]).get("positions", {})}
        out["runs"] = [dict(row) for row in db.execute(
            "SELECT r.job, c.mode, r.started_at, r.finished_at, r.status, r.skip_reason reason, json_extract(c.policy,'$.trigger') trigger_by "
            "FROM runs r JOIN kpi_run_contexts c USING(run_id) WHERE c.environment=? AND c.execution_date BETWEEN ? AND ? "
            "ORDER BY r.started_at DESC LIMIT 12", key)]
        out["open"] = db.execute("SELECT count(*) FROM reconciliations WHERE status='open'").fetchone()[0]
        out["unknown"] = db.execute("SELECT count(*) FROM orders WHERE status IN ('requested','unknown')").fetchone()[0]
        row = db.execute("SELECT payload FROM kpi_report_revisions WHERE environment=? AND last_day BETWEEN ? AND ? "
                         "ORDER BY last_day DESC, first_day, revision DESC LIMIT 1", key).fetchone()
        if row:
            report = json.loads(row["payload"])
            days = [day for day in report["days"] if day["scheduled"] and day["date"] >= first]
            out["kpi"] = {"from": report["from"], "to": report["to"], "days": [day["date"] for day in days], "rows": [
                {"id": f"{i:02d}", "name": name, "status": report["metrics"][f"{i:02d}"]["status"],
                 "value": report["metrics"][f"{i:02d}"]["value"],
                 "days": [day["metrics"][f"{i:02d}"]["status"] for day in days]} for i, name in enumerate(KPI_NAMES, 1)]}
    return out


# ── 계산 ──
def compound(values):
    total = 1.0
    for value in values:
        total *= 1 + value
    return total - 1


def drawdowns(levels):
    peak, out = levels[0], []
    for level in levels:
        peak = max(peak, level)
        out.append(level / peak - 1)
    return out


def risk(strategy, bench, rf=0.0):
    """일간 수익률 두 줄 → 위험 지표. 표본이 부족한 연율화 지표는 None."""
    n, out = len(strategy), {}
    out["n"], out["need"] = n, MIN_DAYS
    if n:
        out.update(best=max(strategy), worst=min(strategy), up_days=sum(r > 0 for r in strategy) / n)
    paired = bench is not None and len(bench) == n
    if paired and n:
        out["beat_days"] = sum(a > b for a, b in zip(strategy, bench)) / n
    if n < MIN_DAYS:
        return out
    root, daily_rf = math.sqrt(YEAR), rf / YEAR
    vol, mean = st.stdev(strategy) * root, st.fmean(strategy) * YEAR
    down = math.sqrt(st.fmean(min(r - daily_rf, 0) ** 2 for r in strategy)) * root
    out.update(vol=vol, sharpe=(mean - rf) / vol if vol else None, sortino=(mean - rf) / down if down else None,
               var95=sorted(strategy)[max(math.ceil(n * 0.05) - 1, 0)])
    if paired:
        gap = [a - b for a, b in zip(strategy, bench)]
        te, variance = st.stdev(gap) * root, st.variance(bench)
        beta = st.covariance(strategy, bench) / variance if variance else None
        out.update(bench_vol=st.stdev(bench) * root, te=te, ir=st.fmean(gap) * YEAR / te if te else None, beta=beta,
                   corr=st.correlation(strategy, bench) if vol and variance else None,
                   alpha=None if beta is None else mean - rf - beta * (st.fmean(bench) * YEAR - rf))
    return out


def rolling_vol(returns):
    return [None if i < ROLL - 1 else st.stdev(returns[i - ROLL + 1:i + 1]) * math.sqrt(YEAR) for i in range(len(returns))]


def build(repo, env, run, market, today, now_text, rf=0.0):
    runs = folders(repo, env)
    if not runs:
        raise LookupError(f"운용 기록이 없습니다: {repo / 'core_satellite' / '상태' / env}")
    run = run if run in runs else next(iter(runs))
    folder, live_run, notes = runs[run], run == "current", []
    s, v = json.loads((folder / "운용상태.json").read_text(encoding="utf-8")), strategy_values(repo)
    fills, orders = read_csv(folder / "체결기록.csv"), read_csv(folder / "주문기록.csv")
    amount, first, names = float(s["금액"]), s["시작일"], s["종목명"]
    last = today if live_run else s["오늘"]
    path = repo / "data" / f"operations-{env}.sqlite3"
    ops = None
    try:
        ops = read_db(path, env, first, last)
    except (sqlite3.Error, ValueError, KeyError) as error:
        notes.append(f"운용 DB를 읽지 못해 종가·운영 점검이 빠졌습니다 ({type(error).__name__})")
    closes = ops["closes"] if ops else defaultdict(dict)

    # 체결을 날짜순으로 쌓는다. 보유수정(분할 등)은 수량만 바뀐다
    events = defaultdict(list)
    for row in fills:
        q = int(float(row["체결수량"]))
        if q:
            sign = 1 if row["구분"] == "매수" else -1
            events[row["날짜"]].append((row["종목코드"], sign * q, float(row["체결가"]), float(row["비용"])))
    for row in read_csv(folder / "보유수정기록.csv"):
        events[row["날짜"]].append((row["종목코드"], int(row["수정수량"]) - int(row["이전수량"]), None, 0.0))

    try:
        bench = market.history(BENCH, first, last)
    except Exception as error:
        bench = {}
        notes.append(f"KOSPI 200 시세를 받지 못해 벤치마크 비교가 빠졌습니다 ({type(error).__name__})")
    quotes = {}
    held_now = {c for c, q in {CORE: s["인덱스수량"], **s["보유"]}.items() if q}
    if live_run:
        try:
            quotes = market.quotes({*held_now, BENCH})
        except Exception as error:
            notes.append(f"현재가를 받지 못해 마지막 종가로 표시합니다 ({type(error).__name__})")
    marks = {row["날짜"]: float(row["평가금액"]) for row in read_csv(folder / "일별평가.csv")}
    is_live = live_run and any(t[:10] == today for c, (_, _, t) in quotes.items() if c != BENCH)
    dates = sorted(d for d in {first, *bench, *closes, *marks, *events, *([today] if is_live else [])} if first <= d <= last)

    # 첫 배분: 전략의 _첫매수와 같은 식
    start_order = next((o for o in orders if o["종목코드"] == CORE), None)
    buy_cost = 1 + v["수수료"] + v["슬리피지"]
    core_plan = int(float(start_order["수량"])) * float(start_order["기준가"]) * buy_cost if start_order else amount * v["인덱스_비중"]
    sat0 = min((1 - v["인덱스_비중"]) * amount, amount - core_plan)
    cash = {"core": amount - sat0, "sat": sat0}
    qty, flow, last_price, series, adjusted, missing = defaultdict(int), defaultdict(float), {}, [], set(), []
    cost = traded = 0.0
    history = {}
    for d in dates:
        for code, q, price, fee in events.get(d, []):
            qty[code] += q
            if price is not None:
                cash["core" if code == CORE else "sat"] -= q * price + fee
                flow[code] -= q * price + fee
                cost, traded = cost + fee, traded + abs(q) * price
        held, price_of, live_day = {c: q for c, q in qty.items() if q}, {}, is_live and d == today
        for code in held:
            price = closes.get(d, {}).get(code)
            if price is None and live_day and code in quotes:
                price = quotes[code][0]
            if price is None:
                try:
                    if code not in history:
                        history[code] = market.history(code, first, last)
                    price = history[code].get(d)
                    if price is not None:
                        adjusted.add(d)
                except Exception:
                    history[code] = {}
            if price is None:
                break
            price_of[code] = price
        if len(price_of) < len(held):
            missing.append(d)
            continue
        last_price.update(price_of)
        core = held.get(CORE, 0) * price_of.get(CORE, 0)
        sat = sum(q * price_of[c] for c, q in held.items() if c != CORE)
        complete = all(c in closes.get(d, {}) for c in held)
        series.append({"d": d, "nav": core + sat + sum(cash.values()), "core": core, "sat": sat, "cash": sum(cash.values()),
                       "core_total": core + cash["core"], "sat_total": sat + cash["sat"],
                       "bench": quotes[BENCH][0] if live_day and BENCH in quotes else bench.get(d), "live": live_day and not complete})
    if not series:
        raise LookupError("평가할 수 있는 날이 없습니다. 첫 체결이 반영된 뒤 다시 확인하세요.")
    if adjusted:
        notes.append(f"DB에 종가가 없는 {len(adjusted)}일은 네이버 수정주가로 평가했습니다: {', '.join(sorted(adjusted))}")
    if missing:
        notes.append(f"가격이 없어 뺀 날: {', '.join(missing)}")

    # 수익률. 벤치마크는 시작일 종가 = 0%, 전략은 투자금 = 0% (첫날에 매수 비용이 들어간다)
    base_bench = series[0]["bench"] if series[0]["d"] == first else None
    if any(row["bench"] is None for row in series):
        base_bench = None
        if bench:
            notes.append("KOSPI 200 종가가 빠진 날이 있어 벤치마크 비교를 표시하지 않습니다")
    core0, before, before_bench = amount - sat0, amount, base_bench
    for row in series:
        row["ret"], row["cum"] = row["nav"] / before - 1, row["nav"] / amount - 1
        row["core_cum"], row["sat_cum"] = row["core_total"] / core0 - 1, row["sat_total"] / sat0 - 1
        row["bret"] = row["bench"] / before_bench - 1 if base_bench else None
        row["bcum"] = row["bench"] / base_bench - 1 if base_bench else None
        before, before_bench = row["nav"], row["bench"]
    for key, levels in (("dd", [amount] + [r["nav"] for r in series]), ("bdd", [r["bench"] for r in series] if base_bench else None)):
        values = drawdowns(levels) if levels else [None] * len(series)
        for row, value in zip(series, values[-len(series):]):
            row[key] = value
    body = series[1:]                       # 위험 지표는 하루를 온전히 보유한 둘째 날부터
    ours, theirs = [r["ret"] for r in body], [r["bret"] for r in body] if base_bench else None
    for key, values in (("vol", rolling_vol(ours)), ("bvol", rolling_vol(theirs) if theirs else [None] * len(body))):
        series[0][key] = None
        for row, value in zip(body, values):
            row[key] = value

    now = series[-1]
    def period(label, keep):
        rows = [r for r in series if keep(r["d"])]
        a = compound(r["ret"] for r in rows)
        b = compound(r["bret"] for r in rows) if base_bench else None
        return {"label": label, "ret": a, "bench": b, "days": len(rows)}
    end = datetime.fromisoformat(now["d"])
    week = (end - timedelta(days=end.weekday())).date().isoformat()
    periods = [period("당일", lambda d: d == now["d"]), period("이번 주", lambda d: d >= week), period("이번 달", lambda d: d[:7] == now["d"][:7]),
               period("올해", lambda d: d[:4] == now["d"][:4]), period("설정 이후", lambda d: True)]
    months = [period(m, lambda d, m=m: d[:7] == m) for m in sorted({r["d"][:7] for r in series})]

    # 보유 종목과 종목별 손익
    ranking = {c: i for i, c in enumerate(s.get("순위", []), 1)}
    bought = {}
    for row in fills:
        if row["구분"] == "매수" and float(row["체결수량"]):
            bought[row["종목코드"]] = row["날짜"]
    core_buys = [(int(float(r["체결수량"])), float(r["체결가"])) for r in fills if r["종목코드"] == CORE and r["구분"] == "매수"]
    core_qty = sum(q for q, _ in core_buys)
    previous = series[-2]["d"] if len(series) > 1 else None
    holdings, contributions = [], []
    for code, total in flow.items():
        q = qty[code]
        value = q * last_price[code] if q else 0.0
        pnl = value + total
        contributions.append({"code": code, "name": names.get(code, code), "pnl": pnl, "contrib": pnl / amount, "held": bool(q)})
        if not q:
            continue
        average = sum(a * b for a, b in core_buys) / core_qty if code == CORE and core_qty else s["산값"].get(code)
        prior = closes.get(previous, {}).get(code) if previous else None
        # 배당락 다음날 네이버의 전일 대비는 조정된 값이라 DB의 실제 종가를 먼저 쓴다
        change = last_price[code] / prior - 1 if prior else quotes[code][1] / 100 if now["live"] and code in quotes else None
        gain = last_price[code] / average - 1 if average else None
        holdings.append({"code": code, "name": names.get(code, code), "core": code == CORE, "qty": q, "avg": average, "price": last_price[code],
                         "value": value, "weight": value / now["nav"], "day": change, "gain": gain, "contrib": pnl / amount,
                         "stop_room": None if code == CORE or gain is None else 1 - (1 - v["손절"]) / (1 + gain),
                         "since": bought.get(code), "rank": ranking.get(code)})
    holdings.sort(key=lambda h: (not h["core"], -h["value"]))
    contributions.sort(key=lambda c: -c["pnl"])

    # 거래: 전략 기준가 대비 체결가 (불리하면 +)
    reference = {(o["날짜"], o["구분"], o["종목코드"]): float(o["기준가"]) for o in orders}
    trades, paid, compared = [], 0.0, 0.0
    for row in fills:
        q, price, ref = int(float(row["체결수량"])), float(row["체결가"]), reference.get((row["날짜"], row["구분"], row["종목코드"]))
        slip = None
        if q and ref:
            gap = (price - ref) * (1 if row["구분"] == "매수" else -1)
            slip, paid, compared = gap / ref * 1e4, paid + gap * q, compared + ref * q
        trades.append({"d": row["날짜"], "side": row["구분"], "code": row["종목코드"], "name": row["종목명"], "ordered": int(float(row["주문수량"])),
                       "filled": q, "price": price, "value": q * price, "cost": float(row["비용"]), "slip": slip})
    ordered = sum(t["ordered"] for t in trades)

    # 기록끼리 맞는지
    checks = []
    mine = {c: q for c, q in qty.items() if q}
    state = {c: q for c, q in {CORE: s["인덱스수량"], **s["보유"]}.items() if q}
    checks.append({"name": "체결 누적 수량 = 전략 상태 수량", "ok": mine == state, "detail": "" if mine == state else "수량 차이 있음"})
    state_cash = s["인덱스현금"] + s["새틀라이트현금"]
    gap = sum(cash.values()) - state_cash
    checks.append({"name": "체결 누적 현금 = 전략 상태 현금", "ok": abs(gap) < 5, "detail": f"차이 {round(gap):,}원"})
    if ops:
        broker = ops["broker"]
        if live_run and broker:
            same = {c: q for c, q in broker["positions"].items() if q} == state
            checks.append({"name": "증권사 잔고 수량 = 전략 상태 수량", "ok": same, "detail": f"잔고 조회 {broker['at'][5:16].replace('T', ' ')}"})
        checks.append({"name": "해결되지 않은 잔고 불일치", "ok": not ops["open"], "detail": f"{ops['open']}건"})
        checks.append({"name": "접수 여부를 모르는 주문", "ok": not ops["unknown"], "detail": f"{ops['unknown']}건"})
    nav = now["nav"]
    average_nav = st.fmean(r["nav"] for r in series)
    wait = v["거래주기"] - (s["일차"] - s["마지막교체일차"])
    return {
        "env": env, "sample": bool(market.sample), "run": run, "runs": list(runs), "built_at": now_text, "as_of": now["d"], "live": now["live"],
        "quote_at": max((q[2] for c, q in quotes.items() if c != BENCH), default=None) if now["live"] else None,
        "start": first, "day_no": len(series), "stage": s["단계"], "paused": s["일시정지"], "pending": len(s["대기주문"]),
        "next_rebalance": max(int(wait), 1) if live_run else None, "amount": amount, "nav": nav, "pnl": nav - amount,
        "day_pnl": nav - (series[-2]["nav"] if len(series) > 1 else amount), "has_bench": bool(base_bench),
        "mdd": min(r["dd"] for r in series), "bench_mdd": min(r["bdd"] for r in series) if base_bench else None,
        "allocation": [{"key": "core", "name": "코어 (KODEX 200)", "value": now["core"], "target": v["인덱스_비중"]},
                       {"key": "sat", "name": "새틀라이트", "value": now["sat"], "target": 1 - v["인덱스_비중"]},
                       {"key": "cash", "name": "현금", "value": now["cash"], "target": 0}],
        "series": series, "periods": periods, "months": months, "risk": risk(ours, theirs, rf), "rf": rf, "roll": ROLL,
        "sleeves": [{"key": "core", "name": "코어", "ret": now["core_cum"], "contrib": (now["core_total"] - core0) / amount},
                    {"key": "sat", "name": "새틀라이트", "ret": now["sat_cum"], "contrib": (now["sat_total"] - sat0) / amount}],
        "holdings": holdings, "contributions": contributions, "trades": trades[::-1], "stop": v["손절"], "buffer": int(v["버퍼"]),
        "cost": {"total": cost, "ratio": cost / amount, "traded": traded, "turnover": traded / average_nav,
                 "slip": paid / compared * 1e4 if compared else None, "fill_rate": sum(t["filled"] for t in trades) / ordered if ordered else None},
        "checks": checks, "kpi": ops["kpi"] if ops else None, "ops_runs": ops["runs"] if ops else [], "notes": notes}


# ── 화면 서버: GET만 받는다 ──
def handler(repo, env, market, rf):
    lock, cache = threading.Lock(), {}

    class Handler(BaseHTTPRequestHandler):
        def send(self, status, kind, body):
            self.send_response(status)
            for key, value in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
                               ("Content-Security-Policy", "default-src 'self' 'unsafe-inline'")):
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if (self.headers.get("Host") or "").rsplit(":", 1)[0] not in ("localhost", "127.0.0.1"):
                return self.send(403, "text/plain", b"localhost only")
            url = urlparse(self.path)
            if url.path == "/":
                return self.send(200, "text/html; charset=utf-8", PAGE.read_bytes())
            if url.path != "/api":
                return self.send(404, "text/plain", b"not found")
            run = parse_qs(url.query).get("run", [""])[0]
            with lock:                       # 창을 여러 개 열어도 기록은 20초에 한 번만 읽는다
                at, status, body = cache.get(run, (0, 0, b""))
                if time.time() - at > 20:
                    now = datetime.now(KST)
                    try:
                        data = build(repo, env, run, market, now.date().isoformat(), now.isoformat(timespec="seconds"), rf)
                        status, body = 200, json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
                    except LookupError as error:
                        status, body = 404, json.dumps({"error": str(error.args[0])}, ensure_ascii=False).encode()
                    except Exception as error:
                        status, body = 500, json.dumps({"error": f"기록을 계산하지 못했습니다: {type(error).__name__}: {error}"}, ensure_ascii=False).encode()
                    if len(cache) > 20:
                        cache.clear()
                    cache[run] = time.time(), status, body
            self.send(status, "application/json; charset=utf-8", body)

        def log_message(self, *_):
            pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description="코어-새틀라이트 운용 현황 (보기 전용)")
    parser.add_argument("--repo", type=Path, default=ROOT, help="data/와 core_satellite/상태/가 있는 폴더. 생략하면 이 저장소")
    parser.add_argument("--env", choices=("paper", "live"), default="paper", help="paper=모의, live=실계좌")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--rf", type=float, default=0.0, help="샤프 등에 쓸 연 무위험수익률. 예: 0.025")
    args = parser.parse_args()
    repo, market = args.repo.expanduser().resolve(), Market()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler(repo, args.env, market, args.rf))
    print(f"http://localhost:{args.port}  (보기 전용, 끝내기 Ctrl+C)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
