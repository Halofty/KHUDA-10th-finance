# 전체 흐름 점검: 구현 현황과 남은 일

시세 수집부터 사후 대조까지 리밸런싱 한 번이 끝까지 이어지는지 점검한 결과다.
기준은 2026-12-18 `main`(`15d0720`)이다. 항목을 고치면 이 문서의 상태를 바꾸고, 실행 결과는 `progress.md`에 남긴다.

## 1. 요약

- **연결은 끝났다.** `jobs/rebalance.py`가 어댑터(`kis/services.py`)를 통해 실제 모듈을 부르고, KIS 대역으로 매도 → 매수 → 대조까지 성공한다.
- **실제 KIS 모의 계좌로는 전체 흐름을 아직 돌리지 않았다.** 12/2에 확인한 것은 1주 주문·체결·정정·취소다.
- 모의 계좌 실행 전에 볼 것은 2개(A1, A2), 실전 전에 필요한 것은 10개(B2~B11)다.
- 전략은 연결 시험용 momentum이다. 확정 전략·종목·한도는 `config/settings.yaml`에 아직 없다.

## 2. 흐름과 구현 현황

```
[언제]   market_day, systemd timer
[무엇을] 시세 수집 → 전략(목표 비중)
[실행]   잔고 조회 → 주문 계획 → 사전 점검 → 매도 → 매수 재계산 → 점검 → 매수
[체결]   주문 1건마다: 접수 → 체결 확인 → 정정·취소
[정리]   멈췄을 때, 다음 실행을 시작할 때: KIS에서 접수·체결 확인 → 남은 수량 취소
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
| 체결 확인 | `execution/fill_tracker.py` | 주문 | 됨 | 연결 | B10 |
| 실행 순서 | `jobs/rebalance.py` | 운영 | 됨 | 연결 | A2, B2, B4, B5 |
| 연결 어댑터 | `kis/services.py` | 주문 | 됨 | 연결 | C6 |
| 사후 대조 | `execution/reconcile.py` | 데이터 | 됨 | 연결 | |
| 기록 | `store/*` | 운영 | 됨 | 연결 | B10 |
| 알림 | `reporting/notifier.py` | 운영 | 됨 | 화면 출력만 | B7 |
| 일일 점검 | `jobs/daily.py` | 데이터 | 됨 | 연결 | B8, B9 |

## 3. 확인한 방법과 결과

```bash
uv run python -m pytest -q     # 274개 통과, 예상 실패(xfail) 3개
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
| 주문 응답 없음 | 중단. KIS 주문 목록에서 접수 여부를 확인해 남은 수량을 취소 | `[order] 미완료 주문 정리 완료`, `[error] ORDER_UNKNOWN` |
| 정정·취소 응답 없음, 취소 거절, 예상 못 한 오류, Ctrl+C, 종료 신호 | 중단하기 전에 같은 방법으로 정리 | `[order] 미완료 주문 정리 완료`, `[error] 사유` |
| DB에 쓸 수 없음 | 기록하지 못해도 취소는 보냄. 다음 정리가 KIS 주문 목록을 보고 체결과 취소를 채움 | `[error] 사유` |
| 정리를 확인하지 못함 (조회 실패, 취소가 계속 거절됨) | 다음 실행 차단. 다음 실행이 시작할 때 다시 정리 | `[error] 사유`, 다음 실행은 `UNRESOLVED_ORDERS` |
| 강제 종료(`kill -9`), 정전 | 정리하지 못한 채 끝남. 다음 실행이나 `--mode settle`이 정리 | **없음** (8장) |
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
| B1 | (완료) 체결 대기 중 조회 실패 | 실패하면 다음 주기에 다시 조회하고, 계속 실패하면 취소한다. KIS 호출은 10초가 넘으면 응답 없음으로 처리 | 정정·취소가 거절되거나 응답이 없는 경우는 B10에서 처리 | 주문 |
| B2 | `best_limit`(최유리지정가)을 거부 | 전략팀이 정한 방식으로 trade를 시작할 수 없음. 지금은 `market`만 가능 | `rebalance.py`의 `_check_policy`에서 허용 | 운영 |
| B3 | 첫 주문 전에 iNAV ±0.5%를 확인하지 않음 | 괴리 1%에서도 주문이 나감 (정정 직전에는 확인함) | `risk_gate.check_order`에서 `quote["nav_gap"]` 확인 | 운영 |
| B4 | 한 종목이 미체결이면 나머지 주문도 중단 | 전략팀 답변은 "취소하고 현금 보유" (`strategy-requirements.md` 8-4) | 취소가 확정된 미체결은 다음 주문으로 계속 | 운영 |
| B5 | 도중에 마감 시각(15:10)이 지나면 `skipped`로 기록 | 매도만 끝난 상태인데 "건너뜀"으로 알림 | 주문이 한 건이라도 나간 뒤에는 `failed`로 기록 | 운영 |
| B6 | 확정 전략·종목·한도·체결 정책 없음 | `settings.yaml`로는 시작 단계에서 멈춤 | 전략팀 확정 후 입력 | 전략·백테스트, 운영 |
| B7 | Slack 수신 미확인 | 주소가 없어 화면에만 출력됨 | `.env`에 `SLACK_WEBHOOK_URL`, 설정의 `channel: slack` | 운영 |
| B8 | 예약 실행 없음 | systemd 파일 5개가 주석뿐, `market_day`에 실행부 없음 | timer·service 작성(**정리 실행 포함, 8-1**), 건너뜀 기록, 휴장일 대조 | 운영 |
| B9 | 일일 점검을 모의 계좌로 확인하지 않음 | 실행부·알림은 연결됨. 예정일에 성공한 trade가 없으면(`plan`만 성공, `skipped` 포함) 알림 | 모의 계좌 잔고와 Slack 수신 확인 | 데이터 |
| B10 | 남은 주문 정리를 모의 계좌로 확인하지 않음 | 구현과 대역 테스트는 됨. 실제 KIS 목록이 가정과 다르면 정리하지 못하고 멈춤 | 6장 7~9번 확인 | 주문 |
| B11 | 알림에 남은 수량과 주문번호가 없음 | 정리하지 못했을 때 HTS에서 무엇을 취소할지 알 수 없음. 강제 종료는 알림도 없음 | 8-2, 8-3 | 운영 |

### C. 흐름 시험은 막지 않지만 고칠 것

| 번호 | 내용 | 담당 |
| --- | --- | --- |
| C1 | 리밸런싱 요일이 월요일로 고정. 화목 같은 주기는 요일 목록 설정이 필요 (7장) | 전략·백테스트, 운영 |
| C2 | (완료) 비중 합의 허용 오차를 전략·리밸런싱·주문 계획 모두 1e-12로 통일. 개별 비중과 현금 한도 검사는 그대로 | 운영, 데이터 |
| C3 | 기간이 겹치는 시세 파일이 있으면 `jobs/backtest.py`의 `read_prices`가 실패 | 전략·백테스트 |
| C4 | (완료) 시세 수집과 주문 점검에서 영문 대문자가 섞인 종목코드(`0138D0` RISE 동학개미)를 허용 | 운영, 데이터 |
| C5 | (완료) `krx_fetchers.py`를 `src/khuda_quant/data/`로 옮겨 `jobs/fetch_krx_inputs.py`가 실행됨. 실제 KRX 다운로드는 미확인 | 데이터 |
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
- [ ] 7. 정정 주문의 `orig_order_no`가 원주문번호인지 본다. 12/2에는 취소 주문만 확인했다 (B10).
- [ ] 8. 일부 체결된 뒤 취소된 주문에서 `filled_qty + cancelled_qty = qty`인지 본다. 다르면 정리가 끝났다고 판단하지 못한다 (B10).
- [ ] 9. 체결을 기다리는 동안 `kill -9`로 죽이고 위 정리 명령으로 남은 주문이 취소되는지 본다 (`order-checklist.md` 1-2, B10).

주의

- `momentum_mock.yaml`을 `--env live`와 함께 쓰지 않는다. 코드가 막아 주지 않는다.
- 같은 날 같은 DB로 다시 trade하면 `DUPLICATE_TICKER`로 막힌다. 새 `--db` 이름을 쓴다.
- 멈췄는데 `미완료 주문 정리 완료` 알림이 없다면, DB를 바꾸기 전에 같은 `--db`로 정리 명령을 실행한다. 그래도 `UNRESOLVED_ORDERS`면 HTS에서 남은 주문을 확인한다.
  ```bash
  uv run --env-file .env python jobs/rebalance.py --settings tests/fixtures/momentum_mock.yaml --db data/wire-1.sqlite3 --mode settle
  ```
- 실행 중에는 HTS로 같은 종목을 주문하지 않는다. 신규 주문의 응답이 없을 때 종목·방향·수량이 같은 주문을 우리 것으로 보고 취소한다.

## 7. 정할 것

| 항목 | 정할 내용 | 누가 |
| --- | --- | --- |
| 확정 전략 | 전략, 후보 종목코드, 파라미터 | 전략팀 |
| 리밸런싱 요일 | 월 / 화목 / 월수금 등. 요일 목록을 설정 하나로 두고 전략·백테스트·timer·일일 점검이 같이 읽는 방식을 제안 | 전략팀 |
| 휴장으로 실행일이 붙을 때 | 화목이면 9/24(목) 휴장으로 9/28(월), 9/29(화) 연속 실행. 둘 다 할지 하나를 건너뛸지 | 전략팀 |
| 매도에도 iNAV 확인을 적용할지 | 매도를 건너뛰면 매수 자금이 줄어듦 (`strategy-requirements.md` 8-8 4번) | 전략팀 |
| 주문 한도 | `max_order_krw`, `max_daily_orders`. 정정·취소도 건수에 포함되어 주문 1건에 최대 5건, 멈춘 뒤 정리하면 취소 최대 3건 추가 | 팀 전체 |
| 사람의 주문 확인 | 예약 실행은 plan까지만 할지, trade까지 자동으로 할지 | 팀 전체 |

## 8. 운영 담당에게 넘기는 작업 (B8, B11)

남은 주문 정리는 `jobs/rebalance.py`까지 구현되어 있다. 아래는 이를 예약 실행과 알림에 잇는 일이다.

### 8-1. 정리 예약 실행 (`deploy/systemd/`)

강제 종료(`kill -9`)나 정전으로 죽으면 프로그램이 스스로 정리할 수 없다. systemd가 정리 명령을 대신 실행해야 한다.

```bash
python jobs/rebalance.py --env paper --mode settle    # 실전은 --env live --confirm-live
```

이 명령은 새 주문을 내지 않고, 주문 시간(15:00~15:10)이 지나도 동작한다. 정리할 것이 없으면 KIS에 접속하지 않고 알림 없이 끝난다. 지난 날짜의 주문은 체결만 기록한다.

| 할 일 | 내용 | 이유 |
| --- | --- | --- |
| `rebalance-settle.service` | `Type=oneshot`, 위 명령. `--env`, `--settings`, `--db`는 `rebalance.service`와 같게 | DB가 다르면 남은 주문을 찾지 못함 |
| `rebalance-settle.timer` | `OnCalendar=Mon..Fri *-*-* 15:16:00 Asia/Seoul`, `AccuracySec=1s`, `Persistent=true` | 리밸런싱은 늦어도 15:15쯤 끝나고, 15:20부터 종가 동시호가. 새 주문을 내지 않으므로 꺼져 있던 동안의 실행을 보충해도 됨 |
| `rebalance.service`에 추가 | `OnFailure=rebalance-settle.service` | 죽은 직후 바로 정리 |
| `rebalance.service`에 추가 | `TimeoutStopSec=300` | 종료 신호를 받으면 정리하고 끝내는 데 2분 남짓 걸림. 기본값 90초면 도중에 강제 종료됨 |
| 두 service에 추가 | `Wants=network-online.target`, `After=network-online.target` | 부팅 직후 실행과 종료 중 정리에 네트워크가 필요 |
| `install.sh` | 새 timer도 설치·enable | |

- 리밸런싱이 아직 실행 중이면 잠금 때문에 `EXECUTION_LOCKED`로 끝난다. 정상이다.
- 일일 보고의 `rebalance_statuses`에는 정리 성공도 `plan_ok`로 나온다.

완료 기준 (모의 계좌, 장중)

- [ ] 체결을 기다리는 동안 `systemctl --user kill -s KILL rebalance.service` → 정리가 자동으로 실행되고 HTS에 남은 주문이 없다
- [ ] 체결을 기다리는 동안 `systemctl --user stop rebalance.service` → `INTERRUPTED`로 기록되고 남은 주문이 없다
- [ ] 정리할 것이 없는 날에는 알림이 오지 않는다

### 8-2. 알림에 남은 수량과 주문번호 (`jobs/rebalance.py`)

`run_rebalance` 마지막의 `error`·`skip` 알림은 사유만 보낸다. 그 시점에 `db.has_unresolved_orders`가 참이면 종목마다 한 줄을 덧붙인다.

```
[error] ORDER_NOT_FULLY_FILLED
069500 매수 10주 중 4주 체결 기록, 6주 미확인. 주문번호 0000027562 → HTS에서 확인·취소
```

| 항목 | DB에서 얻는 법 |
| --- | --- |
| 대상 | `order_plans.status = 'sent'` |
| 체결 수량 | 그 계획의 모든 `orders`에 연결된 `fills.quantity` 합 (정정 주문 포함) |
| 미확인 수량 | `order_plans.quantity` − 체결 수량. KIS를 조회한 값이 아니므로 "미확인"으로 적는다 |
| 주문번호 | `kind`가 `new`·`revise`이고 `accepted`인 마지막 `orders.order_no`. 없으면 "접수 여부 모름" |

- 주문번호는 10자리라 `notifier.redact`가 계좌번호로 보고 가린다. `27562`처럼 앞의 0을 빼거나 나눠 적고, 가려지지 않는지 테스트한다.

### 8-3. 강제 종료된 실행 알리기

강제 종료되면 `runs`가 `running`으로 남고 알림이 없다. 예정일이라면 일일 점검의 `rebalance_missed`에서야 드러난다.

- 실행 잠금을 얻은 뒤에도 `job='rebalance'`이고 `running`인 이전 기록이 있으면 죽은 실행이다. `failed`로 바꾸고 `error` 알림을 보낸다.
- 잠금을 얻지 못한 실행도 잠깐 `running`으로 기록되므로, 방금 시작한 기록은 건드리지 않게 한다.

### 8-4. 트랜잭션 시작 위치 (`store/db.py`)

`transaction()`이 `BEGIN`을 `try` 밖에서 실행한다. 그 직후 아주 짧은 순간에 Ctrl+C가 들어오면 트랜잭션이 열린 채 남아 이후 기록이 모두 실패한다. 지금은 `fill_tracker`와 `rebalance`가 멈출 때 `rollback()`으로 대부분 막는다.

- `connection.execute("BEGIN")`을 `try` 안으로 옮긴다. 그러면 두 파일의 `rollback()`은 지워도 된다.
