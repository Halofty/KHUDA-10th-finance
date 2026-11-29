"""10월 예제 독립 검산. 저장된 종가와 신호일로 수량·금액을 다시 계산한다."""
import csv
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
CODES = ("091160", "102970", "117700")
SCHEDULE = {"2026-10-06": "2026-10-02", "2026-10-12": "2026-10-08",
            "2026-10-19": "2026-10-16", "2026-10-26": "2026-10-23"}
RATE = Decimal("0.0005")


def read(path):
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def table(path, records):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=records[0])
        writer.writeheader()
        writer.writerows(records)


def calculate():
    prices = {}
    for row in read(HERE / "prices.csv"):
        prices.setdefault(row["date"], {})[row["ticker"]] = Decimal(row["close"])
    days = sorted(prices)
    cash = Decimal(2_000_000)
    held = dict.fromkeys(CODES, 0)
    records, decisions = [], []
    for day in (d for d in days if d.startswith("2026-10")):
        px = prices[day]
        equity = cash + sum(held[t] * px[t] for t in CODES)
        fees = Decimal(0)
        if day in SCHEDULE:
            signal = SCHEDULE[day]
            past = days[days.index(signal) - 20]
            score = {t: prices[signal][t] / prices[past][t] - 1 for t in CODES}
            winners = sorted(CODES, key=lambda t: (-score[t], t))[:2]
            desired = {t: equity * Decimal("0.4") / px[t] if t in winners else Decimal(0) for t in CODES}
            floors = {t: int(desired[t].to_integral_value(rounding=ROUND_FLOOR)) for t in CODES}
            final = floors.copy()
            buyers = [t for t in CODES if desired[t] > held[t]]
            pool = sum((desired[t] - floors[t]) * px[t] for t in buyers)
            sale = sum(max(held[t] - floors[t], 0) * px[t] for t in CODES)
            normal_buy = sum(max(floors[t] - held[t], 0) * px[t] for t in buyers)
            free = (cash + sale * (1 - RATE)) / (1 + RATE) - normal_buy
            if free < 0:
                raise ValueError("예제의 기본 매수 물량이 예산을 초과합니다")
            left = min(pool, free)
            for t in sorted(buyers, key=lambda t: (-(desired[t] - floors[t]), t)):
                if desired[t] > floors[t] and left >= px[t]:
                    final[t] += 1
                    left -= px[t]
            for t in CODES:
                delta = final[t] - held[t]
                traded = delta * px[t]
                fee = abs(traded) * RATE
                cash -= traded + fee
                fees += fee
                decisions.append(dict(date=day, as_of=signal, ticker=t, momentum=round(score[t], 8),
                                      weight="0.4" if t in winners else "0", close=px[t],
                                      before=held[t], exact=round(desired[t], 6), floor=floors[t],
                                      pool_krw=round(pool, 6), extra=final[t]-floors[t],
                                      after=final[t], trade=delta, fee=fee))
            held = final
        records.append(dict(date=day, **held, cash=cash,
                            equity=cash + sum(held[t] * px[t] for t in CODES), fee=fees))
    return records, decisions


def main():
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("output/week2")
    reference, decisions = calculate()
    actual = read(output / "daily.csv")
    if [r["date"] for r in reference] != [r["date"] for r in actual]:
        raise SystemExit("거래일 불일치")
    scheduled = {(r["date"], r["ticker"]): (r["as_of"], Decimal(r["weight"])) for r in decisions}
    targets = {(r["execution_date"], r["ticker"]): (r["as_of"], Decimal(r["target_weight"]))
               for r in read(output / "targets.csv")}
    if scheduled != targets:
        raise SystemExit("신호일 또는 목표비중 불일치")
    for wanted, got in zip(reference, actual, strict=True):
        for key in [*CODES, "cash", "equity", "fee"]:
            if abs(Decimal(wanted[key]) - Decimal(got[key])) > Decimal("0.000001"):
                raise SystemExit(f"{wanted['date']} {key}: {wanted[key]} != {got[key]}")
    table(output / "reference.csv", reference)
    table(output / "orders_check.csv", decisions)
    print(f"PASS: {len(reference)} sessions, {len(SCHEDULE)} rebalances; weights, shares, fees, cash, equity match.")


if __name__ == "__main__":
    main()
