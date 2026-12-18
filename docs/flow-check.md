# 전체 흐름 점검: 구현 현황과 남은 일

시세 수집부터 사후 대조까지 리밸런싱 한 번이 끝까지 이어지는지 점검한 결과다.
기준은 2026-12-18 `main`(`15d0720`)이다. 항목을 고치면 이 문서의 상태를 바꾸고, 실행 결과는 `progress.md`에 남긴다.

## 1. 요약

- **연결은 끝났다.** `jobs/rebalance.py`가 어댑터(`kis/services.py`)를 통해 실제 모듈을 부르고, KIS 대역으로 매도 → 매수 → 대조까지 성공한다.
- **실제 KIS 모의 계좌로는 전체 흐름을 아직 돌리지 않았다.** 12/2에 확인한 것은 1주 주문·체결·정정·취소다.
- 모의 계좌 실행 전에 볼 것은 2개(A1, A2), 실전 전에 필요한 것은 10개(B1~B10)다.
- 전략은 연결 시험용 momentum이다. 확정 전략·종목·한도는 `config/settings.yaml`에 아직 없다.

## 2. 흐름과 구현 현황

```
[언제]   market_day, systemd timer
[무엇을] 시세 수집 → 전략(목표 비중)
[실행]   잔고 조회 → 주문 계획 → 사전 점검 → 매도 → 매수 재계산 → 점검 → 매수
[체결]   주문 1건마다: 접수 → 체결 확인 → 정정·취소
[확인]   사후 대조 → SQLite 기록 → 알림
```

확인 수준: **단위** = 모듈 테스트, **연결** = 실제 모듈을 잇고 KIS·시세 내려받기만 대역, **모의** = 실제 KIS 모의 계좌

| 단계 | 파일 | 담당 | 구현 | 확인 수준 | 남은 일 |
| --- | --- | --- | --- | --- | --- |
| 실행 시점 | `market_day.py`, `deploy/systemd/` | 운영 | 거래일 계산만 | 단위 | B8, C1 |
| 시세 수집·검증 | `data/*`, `kis/services.py` | 데이터, 주문 | 됨 | 연결 (실제 시세도 확인) | C3 |
| 전략 | `strategy/momentum.py` | 전략·백테스트 | 시험용만 | 연결 | B6, C1 |
| 잔고 조회 | `kis/kis_broker.py` | 주문 | 됨 | 연결. 보유 수량은 모의 | A1 |
| 주문 계획 | `execution/order_planner.py` | 데이터 | 됨 | 연결 | C2 |
| 사전 점검 | `execution/risk_gate.py` | 운영 | iNAV 확인 없음 | 연결 | B3 |
| 주문·정정·취소 | `kis/client.py`, `kis/kis_broker.py` | 주문 | 됨 | 모의 (1주) | |
| 체결 확인 | `execution/fill_tracker.py` | 주문 | 됨 | 연결 | B1 |
| 실행 순서 | `jobs/rebalance.py` | 운영 | 됨 | 연결 | A2, B2, B4, B5 |
| 연결 어댑터 | `kis/services.py` | 주문 | 됨 | 연결 | C6 |
| 사후 대조 | `execution/reconcile.py` | 데이터 | 됨 | 연결 | |
| 기록 | `store/*` | 운영 | 됨 | 연결 | B10 |
| 알림 | `reporting/notifier.py` | 운영 | 됨 | 화면 출력만 | B7 |
| 일일 점검 | `jobs/daily.py` | 데이터 | 점검 함수만, 실행부 없음 | 없음 | B9 |

## 3. 확인한 방법과 결과

```bash
uv run python -m pytest -q     # 178개 통과, 예상 실패(xfail) 3개
```

연결 테스트(`tests/test_services.py`)는 시험용 설정 `tests/fixtures/momentum_mock.yaml`을 그대로 읽는다.

| 상황 | 결과 | 알림 |
| --- | --- | --- |
| 정상 plan | `ok`, 계획 2건, 주문 0건 | `[plan] 계획 2건 저장` |
| 정상 trade (탈락 종목 보유) | `ok`, 매도 1 → 매수 2 → 대조 일치 | 주문·체결마다 1건씩 |
| 후보에 없는 종목 보유 | 전량 매도 | |
| 비중 합 1.2 | 주문 계획 **전에** 중단 | `[skip] TARGETS_INVALID` |
| 예산 초과 계획, plan | 점검에서 차단 (`INSUFFICIENT_CASH`) | `[plan] …`, `[skip] PLAN_GATE_BLOCKED` |
| 예산 초과 계획, trade | **매도가 끝난 뒤** 매수 점검에서 차단 | `[error] BUY_GATE_BLOCKED` |
| 직전 거래일 종가 누락 | 점검에서 차단 (`DATA_INVALID`) | `[skip] PLAN_GATE_BLOCKED` |
| KIS가 주문 거절 | 중단, 다음 실행은 가능 | `[error] ORDER_REJECTED` |
| 주문 응답 없음 | 중단, 다음 실행도 차단 | `[error] ORDER_UNKNOWN` |
| 끝까지 미체결 | 정정 → 마감 시각에 취소, 나머지 주문 중단 | `[error] ORDER_NOT_FULLY_FILLED` |
| 잔고 불일치 | `reconciliations`에 `open`으로 기록 | `[mismatch] …` |
| KIS 인증 실패 | `runs`에 `failed`로 기록 | `[error] INTERNAL_ERROR:RuntimeError` |

- 사전 점검은 수량과 금액만 받고 비중은 모른다. 그래서 비중 합 1 초과는 점검이 아니라 그 앞에서 막힌다.
- 알림에는 세부 사유가 없다. `order_plans.gate_result`를 봐야 한다.

## 4. 남은 일

### A. 모의 계좌에서 전체 흐름을 돌리기 전

| 번호 | 내용 | 증상 | 할 일 | 담당 |
| --- | --- | --- | --- | --- |
| A1 | 잔고 응답의 `ord_psbl_qty`(매도 가능 수량), `evlu_amt`(평가금액) 미확인 | 이름이 다르면 첫 매수 직후 `INTERNAL_ERROR`로 멈춤 | 1주 보유 상태에서 잔고 조회 (6장 1~2번) | 주문 |
| A2 | 정정 주문의 체결을 합산하지 않음 | 정정으로 전량 체결돼도 `ORDER_NOT_FULLY_FILLED`, 남은 매수 중단. 체결 알림 수량도 틀림 | `rebalance.py`의 `submit`에서 주문 하나가 아니라 계획(`plan_id`) 전체의 체결을 합산 | 운영 |

A2는 첫 주문이 `fill_wait_sec`(3분) 안에 전량 체결되면 나타나지 않는다.

### B. 실전 전

| 번호 | 내용 | 증상 | 할 일 | 담당 |
| --- | --- | --- | --- | --- |
| B1 | 체결 대기 중 조회 실패를 처리하지 않음 | 조회가 한 번만 실패해도 `INTERNAL_ERROR`로 멈추고, **미체결 주문이 취소되지 않은 채 남음** | `fill_tracker.track`에서 조회 실패는 다음 주기에 다시 조회 | 주문 |
| B2 | `best_limit`(최유리지정가)을 거부 | 전략팀이 정한 방식으로 trade를 시작할 수 없음. 지금은 `market`만 가능 | `rebalance.py`의 `_check_policy`에서 허용 | 운영 |
| B3 | 첫 주문 전에 iNAV ±0.5%를 확인하지 않음 | 괴리 1%에서도 주문이 나감 (정정 직전에는 확인함) | `risk_gate.check_order`에서 `quote["nav_gap"]` 확인 | 운영 |
| B4 | 한 종목이 미체결이면 나머지 주문도 중단 | 전략팀 답변은 "취소하고 현금 보유" (`strategy-requirements.md` 8-4) | 취소가 확정된 미체결은 다음 주문으로 계속 | 운영 |
| B5 | 도중에 마감 시각(15:10)이 지나면 `skipped`로 기록 | 매도만 끝난 상태인데 "건너뜀"으로 알림 | 주문이 한 건이라도 나간 뒤에는 `failed`로 기록 | 운영 |
| B6 | 확정 전략·종목·한도·체결 정책 없음 | `settings.yaml`로는 시작 단계에서 멈춤 | 전략팀 확정 후 입력 | 전략·백테스트, 운영 |
| B7 | Slack 수신 미확인 | 주소가 없어 화면에만 출력됨 | `.env`에 `SLACK_WEBHOOK_URL`, 설정의 `channel: slack` | 운영 |
| B8 | 예약 실행 없음 | systemd 파일 5개가 주석뿐, `market_day`에 실행부 없음 | timer·service 작성, 건너뜀 기록, 휴장일 대조 | 운영 |
| B9 | 일일 점검을 실행할 수 없음 | `daily.py`에 실행부가 없고, 알림 이름이 `Notifier`에 없어 오류. `skipped`로 끝난 날은 누락으로 알리지 않음 | 실행부 작성, 알림 이름 통일 | 데이터 |
| B10 | 미확정 주문 자동 복원 없음 | `UNRESOLVED_ORDERS`로 멈추면 사람이 풀어야 함 | `order-checklist.md` 1-1, 1-2 재현 후 구현 | 운영, 주문 |

### C. 흐름 시험은 막지 않지만 고칠 것

| 번호 | 내용 | 담당 |
| --- | --- | --- |
| C1 | 리밸런싱 요일이 월요일로 고정. 화목 같은 주기는 요일 목록 설정이 필요 (7장) | 전략·백테스트, 운영 |
| C2 | 비중 합이 `1.0000000000000002`여도 거부됨. `core.check_targets`는 허용하지만 `rebalance`와 `order_planner`는 허용하지 않음. 최적화 결과를 넣으면 걸릴 수 있음 | 운영, 데이터 |
| C3 | 기간이 겹치는 시세 파일이 있으면 `jobs/backtest.py`의 `read_prices`가 실패 | 전략·백테스트 |
| C4 | 영문이 섞인 종목코드(`0138D0` RISE 동학개미)를 거부 | 운영, 데이터 |
| C5 | `jobs/fetch_krx_inputs.py` import 실패 (`krx_fetchers.py`가 `data/`가 아니라 `jobs/`에 있음) | 데이터 |
| C6 | 거래대금 필터(`candidates`)가 운용에는 연결되지 않음. 백테스트에만 있음 | 주문, 전략·백테스트 |
| C7 | 백테스트가 `settings.yaml`을 읽지 않아 종목·파라미터가 운용과 어긋날 수 있음 | 전략·백테스트 |
| C8 | `uv run pytest`는 `jobs`를 찾지 못해 실패. `uv run python -m pytest`로 실행 | 운영 |

A2, B2, B3은 `tests/test_services.py`에 `xfail(strict)`로 표시되어 있다. 고치면 테스트가 알려주므로 그때 표시를 지운다.

## 5. 소요 시간과 병목

전략팀이 정한 체결 시간은 15:00~15:10, 10분이다. 아래는 KIS 호출 시간과 체결 대기만 계산한 값이고 시세 내려받기는 뺐다.

KIS 호출 수 = 7 + 2 × (후보 + 후보 밖 보유 종목) + 6 × 주문 수 (모두 바로 체결될 때)

| 상황 | 호출 수 | 호출당 1초 | 호출당 3.7초 |
| --- | --- | --- | --- |
| 후보 3, 주문 3건, 바로 체결 | 31 | 31초 | 115초 |
| 후보 30, 주문 3건, 바로 체결 | 85 | 85초 | 315초 |
| 첫 주문이 끝까지 미체결 | 88 | 608초 | |

1초는 모의 계좌의 최소 호출 간격, 3.7초는 11/30 장 마감 뒤 잔고 조회에서 잰 값이다. 장중 값은 모의 계좌 실행 때 잰다.

- **가장 큰 병목은 미체결 대기다.** 주문을 하나씩 끝까지 기다리므로, 한 종목이 10분을 다 쓰면 나머지는 주문하지 못한다.
- 후보가 많으면 시세 조회가 다음 병목이다. 종목당 2회씩 호출한다.

## 6. 모의 계좌 확인 순서 (12/21 월, 장중)

momentum은 그 주 첫 거래일에만 비중을 낸다. 다른 날 실행하면 `TARGETS_INVALID`가 나온다.

- [ ] 1. 069500을 1주 매수한다.
  ```bash
  uv run --env-file .env python -m khuda_quant.kis.kis_broker demo 069500
  ```
- [ ] 2. 잔고에 `qty`, `sellable`, `value`가 나오는지 본다 (A1).
  ```bash
  uv run --env-file .env python -m khuda_quant.kis.kis_broker demo
  ```
- [ ] 3. plan을 실행한다. 069500 매도 1건과 매수 2건이 나오고 주문은 0건이어야 한다.
  ```bash
  uv run --env-file .env python jobs/rebalance.py --settings tests/fixtures/momentum_mock.yaml --db data/wire-1.sqlite3
  ```
- [ ] 4. 계획 수량이 손계산(총자산 × 40% ÷ 현재가)과 맞는지 본다.
- [ ] 5. 같은 명령에 `--mode trade`를 붙인다. 069500은 후보가 아니므로 매도 → 매수 → 대조를 한 번에 확인한다.
- [ ] 6. `status=ok`, `reconciliations` 일치, HTS 잔고 일치를 확인하고 걸린 시간을 적는다.

주의

- `momentum_mock.yaml`을 `--env live`와 함께 쓰지 않는다. 코드가 막아 주지 않는다.
- 같은 날 같은 DB로 다시 trade하면 `DUPLICATE_TICKER`로 막힌다. 새 `--db` 이름을 쓴다.
- `ORDER_UNKNOWN`, `UNRESOLVED_ORDERS`, `INTERNAL_ERROR`로 멈췄다면 DB를 바꾸기 전에 모의 계좌에 남은 주문부터 확인한다.

## 7. 정할 것

| 항목 | 정할 내용 | 누가 |
| --- | --- | --- |
| 확정 전략 | 전략, 후보 종목코드, 파라미터 | 전략팀 |
| 리밸런싱 요일 | 월 / 화목 / 월수금 등. 요일 목록을 설정 하나로 두고 전략·백테스트·timer·일일 점검이 같이 읽는 방식을 제안 | 전략팀 |
| 휴장으로 실행일이 붙을 때 | 화목이면 9/24(목) 휴장으로 9/28(월), 9/29(화) 연속 실행. 둘 다 할지 하나를 건너뛸지 | 전략팀 |
| 매도에도 iNAV 확인을 적용할지 | 매도를 건너뛰면 매수 자금이 줄어듦 (`strategy-requirements.md` 8-8 4번) | 전략팀 |
| 주문 한도 | `max_order_krw`, `max_daily_orders`. 정정·취소도 건수에 포함되어 주문 1건에 최대 5건 | 팀 전체 |
| 사람의 주문 확인 | 예약 실행은 plan까지만 할지, trade까지 자동으로 할지 | 팀 전체 |
