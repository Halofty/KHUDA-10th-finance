# 주문 장애 재현과 실전 전환 점검표

주문 담당이 정리한다. 1장은 3주차 장애 처리(`unknown` 주문, 부분 체결, 취소 중 추가 체결, 재시작)를 KIS 모의 계좌에서 재현하는 방법이고, 2장은 12/21 첫 실전 전에 확인할 항목이다. 확인한 항목에는 날짜를 적었다.

- 재현은 모두 **모의 계좌(demo), 장중(09:15~15:10)**에만 한다. 실전 키로 하지 않는다.
- 코드 수준의 경우는 이미 가짜 broker 테스트로 확인한다 (`tests/test_fill_tracker.py`, `tests/test_kis_client.py`, `tests/test_services.py`). 여기서는 실제 KIS가 그 가정대로 응답하는지를 본다.
- 결과(응답 원문, DB `orders`·`fills` 상태)는 `docs/progress.md`에 날짜와 함께 남긴다.

## 1. 모의 계좌 장애 재현

### 1-1. 응답 유실: 주문은 접수됐는데 응답을 못 받음

가장 위험한 경우다. 재전송하면 같은 주문이 두 번 나간다.

**방법 (확실히 재현됨)**: 주문 POST는 실제로 보내고, 응답을 받은 뒤 버리고 연결 오류를 낸다.

```python
# uv run --env-file .env python  (모의, 장중)
import requests
from khuda_quant.kis import client
from khuda_quant.kis.kis_broker import KisBroker
import kis_auth as ka  # KisBroker가 connect한 뒤에 import

broker = KisBroker("demo")
real_fetch = ka._url_fetch

def lose_order_response(api_url, *args, postFlag=False, **kwargs):
    res = real_fetch(api_url, *args, postFlag=postFlag, **kwargs)  # 서버에는 도착
    if postFlag and "order-cash" in api_url:
        raise requests.ConnectionError("응답 유실 재현")
    return res

ka._url_fetch = lose_order_response
try:
    broker.place("069500", "buy", 1)
except client.KisUnknown as e:
    print("unknown:", e)
ka._url_fetch = real_fetch
print(broker.find_orders("069500", "buy"))  # 주문번호를 몰라도 여기서 보여야 한다
```

확인할 것

- [ ] `place`가 `KisUnknown`을 낸다 (`KisError`가 아니라)
- [ ] `find_orders`로 방금 주문이 보인다 → 재전송하지 않고 이 주문번호로 이어 간다
  - 정리(`settle`)는 종목·방향·수량이 같고 주문 시각이 요청과 30초 안인 주문만 우리 것으로 본다. 신규 주문의 원주문번호는 `0000000000`으로 온다 (12/19 확인)
- [ ] 주문 직후 몇 초 안에 조회하면 아직 안 보일 수 있는지 (보일 때까지 걸린 시간 기록)

**반대 경우 (보내기 전 끊김)**: 와이파이를 끄거나 `sudo ip link set <iface> down` 뒤 `place` → `KisUnknown`, 다시 연결 후 `find_orders`가 비어 있음. 프로그램은 재전송하지 않는다. 요청 5분 뒤 `--mode settle`이 미접수로 정하며, 같은 DB에서는 그날 그 종목이 `DUPLICATE_TICKER`로 막힌다. 복원 및 잔고 대조가 완료된 IOC 재실행은 아직 요청하지 않은 다른 종목을 진행할 수 있다 (`flow-check.md` B19).

- [ ] 끊긴 상태에서 10초 안에 `KisUnknown`이 나는지 (`client.TIMEOUT`)

### 1-2. 재시작: 주문 도중 프로세스가 죽음

`rebalance`를 모의 계좌에서 `--mode trade`로 실행하고, 단계별로 `kill -9`한다.

| 죽이는 시점 | 남는 DB 상태 | 다음 실행(또는 `--mode settle`)이 하는 일 |
| --- | --- | --- |
| 주문 요청 기록 뒤, KIS 응답 전 | `orders.status = requested` | `find_orders`에서 종목·방향·수량이 같고 주문 시각이 요청과 30초 안인 주문을 찾음. 하나면 이어받아 잔량 취소, 5분이 지나도 없으면 미접수(그 전에는 다음 실행이 막히므로 5분 뒤 `--mode settle`) |
| 접수 뒤, 체결 확인 중 | `accepted`, 계획은 `sent` | 체결을 기록하고 잔량 취소 |
| 정정 요청 기록 뒤, 응답 전 | `revise`가 `requested` | 원주문번호로 정정 주문을 찾아 원주문·정정 주문의 체결을 기록하고 잔량 취소 |

- [ ] 각 경우 `--mode settle`이 `ok`로 끝나고 HTS에 남은 주문이 없는지
- [ ] `--mode plan`은 취소하지 않고 `UNRESOLVED_ORDERS`로 멈추는지
- [ ] 다음 날 실행해도 전날 주문의 체결이 기록되는지 (지난 날짜 주문 조회가 되는 것은 12/19에 12/2 주문으로 확인)

주문 조회 응답에 정정·취소 구분(`rvse_cncl_dvsn_cd`)이 없다 (12/19 확인). 그래서 응답이 끊긴 정정·취소는 새 trade나 plan이 이어받지 못하고 `UNRESOLVED_ORDERS`로 멈춘다. 이때는 `--mode settle`로 정리한다.

`kill` 시점을 맞추기 어렵다면 `fill_tracker.POLL_SEC` 사이(10초)에 죽이면 "체결 확인 중"이 된다.

### 1-3. 부분 체결

실전 체결 방식인 IOC지정가는 주문을 낸 순간에만 체결된다. 그때 닿는 호가까지만 체결되고 남은 수량은 바로 취소된다. 아래 절차는 최유리지정가(모의 계좌용 시험 설정)에서 부분 체결을 보는 방법이다.

한 주문이 나눠 체결돼야 하므로 **재현이 보장되지 않는다**. 모의투자가 실제 호가 잔량을 따라 나눠 체결하는지부터 확인한다.

1. 거래량이 적은 ETF를 고른다 (호가 한 단계 잔량이 수십 주 수준)
2. 매수 1호가 잔량보다 많은 수량을 최유리지정가로 매수 (`broker.place(종목, "buy", 수량)`)
3. 10초마다 `broker.fills(주문번호)`로 `filled_qty`가 0 → 일부 → 전부로 바뀌는지 본다

- [ ] 모의투자에서 부분 체결이 생기는지 (안 생기면 실전 첫날 로그로 확인하고, 그 전까지는 가짜 broker 테스트로 대신)
- [ ] 부분 체결 상태에서 `remaining_qty`와 `filled_amt`가 맞게 나오는지
- [ ] IOC지정가로 일부만 체결된 주문이 `remaining_qty` 0, `filled_qty + cancelled_qty = qty`로 조회되는지 (`flow-check.md` B22)

### 1-4. 취소·정정 중 추가 체결

취소를 보내는 사이에 남은 수량이 체결되는 경우다. 거래량이 많은 ETF에서 주문 직후 바로 취소를 여러 번 반복하면 한 번쯤 걸린다.

```python
order = broker.place("069500", "buy", 1)
print(broker.cancel(order["order_no"], order["org_no"]))  # 곧바로
print(broker.fills(order["order_no"]))
```

- [ ] 이미 전량 체결된 주문을 취소하면 KIS가 거절하는지(`KisError`), 그때 오류 코드·메시지 기록 → `fill_tracker`는 거절 뒤 다시 조회해 잔량 0이면 완료로 본다
- [ ] 일부 체결 뒤 취소되면 `filled_qty + cancelled_qty = qty`인지. 다르면 끝난 주문으로 보지 않아 `ORDER_NOT_FULLY_FILLED`로 멈춘다 (전량 취소는 체결 0 + 취소 1 = 주문 1로 12/19 확인)
- [ ] 정정(`revise`)에서도 같은 상황이 생길 때 원주문·정정 주문의 수량이 맞는지 (정정 주문에 원주문번호가 들어 있는 것은 12/19 확인)

## 2. 실전 전환 점검표 (12/21 첫 실전 전)

| # | 항목 | 확인 방법 | 담당 | 상태 |
| --- | --- | --- | --- | --- |
| 1 | 실전 계좌 입금 (운용금 약 200만원) | `uv run --env-file .env python -m khuda_quant.kis.kis_broker real` → 잔고·매수 가능 금액 (조회만, 주문 안 나감) | 주문 | 조회 성공 (12/19). 추가 입금 뒤 다시 조회 |
| 2 | 실전 앱키 발급, `.env`에 `KIS_APP_KEY`, `KIS_APP_SECRET`, `KIS_ACCT_STOCK`(앞 8자리), `KIS_ACCT_PROD` | 위 명령으로 인증 성공. 토큰 발급은 1분 1회, 발급마다 알림톡 | 주문 | 완료 (12/19) |
| 3 | `.env` 권한과 커밋 제외 | `ls -l .env`, `git check-ignore .env` | 주문 | 커밋 제외 확인 (12/19). 권한은 `chmod 600 .env` 권장 |
| 4 | 실전 호출 간격 | `client.INTERVAL["real"]` = 1/15초. 1번 명령의 "잔고 조회 5회" 시간에 초당 호출 초과 경고가 없는지 | 주문 | 완료 (12/19, 5회 0.33초, 경고 없음) |
| 5 | 실전 잔고·시세 응답 | 1번 명령에서 시세의 `halted`가 `False`로 나오는지. 보유 종목이 있으면 `sellable`, `value`가 채워지는지 | 주문 | 시세 확인 (12/19). 보유가 없어 잔고 필드는 모의 계좌 확인으로 대신함 |
| 6 | 체결 정책 확정값 | `settings.yaml` `execution`: `order_type: ioc_limit`, `limit_band: 0.01`, `fill_wait_sec: 30`, `on_unfilled: cancel`, `max_retries: 0`, `max_nav_gap: 0.005`, `ioc_max_reorders: 3`, `ioc_reorder_interval_sec: 10` (당일 종목별 최초·재주문 포함 최대 4회) | 주문 + 운영 | 코드는 됨. KIS에서 IOC지정가·B19 잔량 재주문 확인 남음 (`flow-check.md` B22). `settings.yaml` 입력 남음 |
| 7 | 확정 전략·종목과 주문 한도 | `settings.yaml`의 `strategy`, `max_order_krw`, `max_daily_orders` 확정값 입력. 한도는 입금액에 맞춘다 | 전략·백테스트, 운영 | 남음 (`flow-check.md` B6) |
| 8 | 실전용 DB 파일 분리 | 모의와 다른 `--db` 경로 (한 DB는 한 계좌·환경) | 운영 | 남음 |
| 9 | timer 시각과 실행 인자 | 지금 `rebalance.timer`는 평일 10:30에 그 주 첫 거래일만 `--env paper --mode trade`를 실행한다 (모의 자동 주문 시험). 실전은 `--env live --mode trade --confirm-live` (예약할지 사람이 실행할지는 팀 결정). 모의 계좌는 개장일 조회를 지원하지 않아 예약 실행이 건너뛴다 (B17) | 운영 | 남음 |
| 10 | 모의 계좌에서 전체 흐름과 1장 재현 | `flow-check.md` 6장, 이 문서 1-1, 1-2, 1-4 | 주문 + 운영 | 12/21 장중 |
| 11 | 실전 계획만 실행 (주문 없음) | 확정 설정을 넣은 뒤 12/21 장중에 `--env live --mode plan`으로 실전 잔고·시세로 계획이 나오는지. 휴장일에는 `NON_TRADING_DAY`로 건너뛴다 | 운영 + 주문 | 12/21 장중 |
| 12 | 긴급 정지 | 프로젝트 폴더에 `STOP` 파일을 만든다. 주문 전이면 멈추고, 체결을 기다리는 중이면 약 10초 안에 남은 수량을 취소한다. 이미 체결된 수량은 그대로다 | 전원 | 대역으로 확인. 12/21 모의에서 한 번 실행 |
| 13 | 멈췄을 때의 정리 명령 | `--mode settle` (실전은 `--env live --confirm-live`). 새 주문 없이 남은 수량만 취소하고, 주문 시간이 지나도 동작한다. 응답이 없던 신규 주문은 요청 5분 뒤에 실행해야 미접수로 정해진다. 그래도 `UNRESOLVED_ORDERS`면 HTS/MTS에서 직접 확인·취소 | 전원 | 12/21 모의에서 한 번 실행 |
| 14 | 첫 실전 당일(12/21) 대기 | 15:00~15:20 담당자가 로그·알림·HTS 체결 내역을 함께 본다 | 주문 | 12/21 |
