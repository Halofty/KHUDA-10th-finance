# KHUDA 10th finance — khuda-quant

국내 주식·ETF를 일봉 기준으로 주간 리밸런싱 하는 것으로 잡음.
운용금 약 200만원, 주문·체결은 한국투자증권 KIS Open API를 활용함.



## 규칙

1. 새 파일(.py, .sql)은 처음 작성할 때 30줄 이하로 시작한다. 기능을 늘리며 길어지는 것은 괜찮다.
2. KIS 호출은 [open-trading-api](https://github.com/koreainvestment/open-trading-api) 예제에서 시작한다.
   예제는 `src/khuda_quant/kis/vendor/`에 원본 그대로 두고, 우리 코드는 vendor 밖(`kis/client.py`, `kis/kis_broker.py`)에서 호출한다.
3. 환경변수(KIS 키·계좌번호, KRX 로그인, Slack 주소)는 모두 `.env` 하나로 관리하고 커밋하지 않는다. 항목은 `.env.example` 참고.
   vendor의 `kis_auth.py`는 `~/KIS/config/kis_devlp.yaml`을 읽으므로 `kis/client.py`가 `.env` 값으로 그 파일을 만들어 준다.
4. 실제 KIS 키로 실행하는 것은 담당자가 직접 한다.

## 흐름

연구와 운용은 따로 실행된다. 둘이 공유하는 것은 `strategy/`의 전략 코드뿐이다.

```
[연구] 사람이 필요할 때 반복 실행
  jobs/fetch_prices.py : 시세 수집(FinanceDataReader) → 검증 → Parquet 저장
  jobs/backtest.py     : 전략 선택 → 목표 비중(target_weight) → bt 백테스트 → 비교·검증
                         → 확정되면 config/settings.yaml의 strategy 항목을 고쳐 커밋

[운용] systemd timer가 평일 15:00에 조건 검사, 그 주 첫 거래일에 모의 계좌 trade 실행 (모의 주문)
  market_day (ExecCondition) : 휴장일 파일로 거래일·시간 판단 + 실전에서 KIS 개장일 대조, 건너뛰면 사유를 SQLite에 기록
  jobs/rebalance.py    : 실행 잠금 → 미체결·이전 상태 정리 → 시세 갱신 → 확정 전략으로 목표 비중
                         → 잔고 조회 → 정수 주 주문 계획 → 사전 점검 → 매도 → 체결 확인
                         → 주문 가능 금액 재조회 → 매수 재계산 → 사전 점검 → 매수 → 체결 확인
                         → 미체결 처리 → 사후 대조 → SQLite 기록 → 알림

[운용] systemd timer가 평일 장 마감 뒤 실행 (주문 없음)
  jobs/daily.py        : 사후 대조 → 리밸런싱 누락 감시 → 일일 보고
```

주문은 응답이 없어도 접수됐을 수 있으므로 자동으로 다시 보내지 않는다. 요청 전에 SQLite에 먼저 기록하고, 체결 조회로 미접수를 확인한 뒤에만 재전송한다.

처음 운용을 시작할 때도 `rebalance.py`를 그대로 씀(보유 0 → 목표 비중만큼 매수하는 식으로 동작).

## 폴더 구조

```
config/                 휴장일(krx_holidays.toml), 운용 설정·확정 전략(settings.yaml)
deploy/systemd/         service, timer, 설치 스크립트
docs/                   구현 계획(planning.md), 진행 기록(progress.md), 전체 흐름 점검·남은 일(flow-check.md), 전략 요구사항(strategy-requirements.md), 주문 장애 재현·실전 전환 점검표(order-checklist.md), architecture/(구조도·설계 문서)
jobs/                   실행 진입점: fetch_prices·backtest(연구), rebalance·daily·resolve_reconciliation(운용), dashboard(운용 현황 화면, 보기 전용)
tests/                  pytest
data/market/            Parquet 시세 raw/(원본)·std/(표준) (커밋 안 함)
src/khuda_quant/
  market_day.py         거래일 판단
  data/                 schema, fetchers, validators, storage
  strategy/             core(공통 규칙), universe·risk(공통 단계), momentum 등 전략 후보 파일
  backtest/             run_bt (bt), metrics (성과·검증)
  execution/            order_planner, risk_gate, broker, fill_tracker, reconcile
  kis/                  client, kis_broker, services(리밸런싱 연결), vendor/(open-trading-api 예제 원본)
  store/                schema.sql, db (SQLite)
  reporting/            notifier (Slack)
```

## 구성 요소 ↔ 파일

| 구성 요소 | 파일 |
|---|---|
| 시세 표준 스키마 | `src/khuda_quant/data/schema.py` |
| 시세 수집 | `src/khuda_quant/data/fetchers.py` |
| 검증 | `src/khuda_quant/data/validators.py` |
| Parquet 저장 | `src/khuda_quant/data/storage.py` |
| 전략 공통 규칙 | `src/khuda_quant/strategy/core.py` |
| 투자 대상·비중 조정 (공통 단계) | `src/khuda_quant/strategy/universe.py`, `risk.py` |
| 전략 후보 (alpha·portfolio → target_weight) | `src/khuda_quant/strategy/momentum.py` 등 `strategy/<이름>.py` |
| 확정 전략 지정 | `config/settings.yaml`의 `strategy` |
| bt 백테스트 | `src/khuda_quant/backtest/run_bt.py` |
| 성과·검증 | `src/khuda_quant/backtest/metrics.py` |
| systemd timer | `deploy/systemd/rebalance.timer`·`.service`(주간), `daily.timer`·`.service`(평일), `install.sh` |
| 거래일 판단 | `src/khuda_quant/market_day.py`, `config/krx_holidays.toml` |
| 잔고 조회·주문 | `src/khuda_quant/execution/broker.py`, `src/khuda_quant/kis/kis_broker.py` |
| 리밸런싱 ↔ 각 모듈 연결 (어댑터) | `src/khuda_quant/kis/services.py` |
| 체결 확인·미체결 처리 | `src/khuda_quant/execution/fill_tracker.py` (정책은 `settings.yaml`의 `execution`) |
| 사후 대조 | `src/khuda_quant/execution/reconcile.py` |
| KIS 호출 | `src/khuda_quant/kis/client.py`, `src/khuda_quant/kis/vendor/` |
| 정수 주 주문 계획 | `src/khuda_quant/execution/order_planner.py` |
| 사전 점검 | `src/khuda_quant/execution/risk_gate.py` |
| SQLite 기록 | `src/khuda_quant/store/schema.sql`, `src/khuda_quant/store/db.py` |
| 알림 | `src/khuda_quant/reporting/notifier.py` |
| 시세 수집 실행 [연구] | `jobs/fetch_prices.py` |
| 백테스트 실행 [연구] | `jobs/backtest.py` |
| 리밸런싱 실행 [운용] | `jobs/rebalance.py` |
| 사후 대조·누락 감시·일일 보고 [운용] | `jobs/daily.py` |
| 잔고 불일치 확인 및 해결 [운용] | `jobs/resolve_reconciliation.py` |
| 운용 설정 (한도·비용·확정 전략·체결 정책·알림 대상) | `config/settings.yaml`, `.env.example` |

## 시작하기 (uv)

```bash
uv sync                    # .venv 생성, 의존성 설치
cp .env.example .env       # 키·계좌·Slack 주소 입력
uv run pytest              # 테스트 (python -m pytest도 지원)
uv run python jobs/fetch_prices.py 005930 --start 2026-11-19 --end 2026-11-20  # 시세 수집
uv run python jobs/backtest.py --settings tests/fixtures/momentum_mock.yaml  # 전략 검증 (예제 시세 + 시험용 설정)
uv run python jobs/rebalance.py --mode plan --settings tests/fixtures/week2_operations.yaml --input tests/fixtures/week2_operations.json --db data/week2-demo.sqlite3  # 로컬 계획 검증
```

## 1주차 운영 기능 확인

거래일 계산(`is_trading_day`, `next_trading_day`), 2026년 휴장일,
SQLite 스키마 적용·트랜잭션·백업을 로컬에서 검증할 수 있다.
거래일 함수는 `datetime.date`를 받으며 목록이 없는 연도는 `LookupError`로 멈춘다.
테스트는 임시 DB를 사용하고 외부 API를 호출하지 않는다.

```bash
uv run python -m pytest -q tests/test_market_day.py tests/test_store.py
```

현재 PC에 준비한 환경에서는 PowerShell로 다음 명령을 실행해도 된다.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

DB 사용법과 스키마 결정 사항은 `docs/progress.md`의 26.11.20. 기록을 참고한다.

## 2주차 운영 기능 확인

- `execution/risk_gate.py`: 주문별 사전 점검과 차단 사유 반환.
- `store/db.py`: 실행, 목표 비중, 계획, 요청·응답, 체결, 잔고, 대조 기록 함수.
- `reporting/notifier.py`: 설정한 이벤트의 알림, 비밀값 가리기, Slack 또는 화면 출력.
- `jobs/rebalance.py`: 실행 잠금, 사전 점검, 매도 후 매수 재계산, DB 기록과 대조의 순서.

위 로컬 계획 검증 명령은 테스트용 JSON과 YAML을 사용하며 증권사에 접속하거나 주문하지 않는다.
`data/week2-demo.sqlite3`의 `runs`, `order_plans`, `targets`에서 계획과 차단 사유를 확인할 수 있고,
`orders`에는 실제 요청 기록이 생성되지 않는다. 전체 검증은 다음과 같다.

```bash
uv run python -m pytest -q
```

운용 흐름에 연결할 팀 모듈의 인터페이스와 미확정 설정은 `docs/progress.md`의 26.11.28. 기록을 참고한다.
`--input` 없이 plan 또는 trade를 실행하면 `kis/services.py`가 실제 시세·전략·KIS 계좌를 연결한다. `settings.yaml`에 `strategy`(`name`, `tickers`)와 주문 한도가 있어야 한다.
실행이 도중에 멈춰 주문이 남았으면 `--mode settle`로 정리한다. 기존 주문과 잔고 기록을 확인하고 체결 정책대로 잔량을 취소한다. 정리할 주문·대조와 이전 중단 기록이 없으면 KIS 접속과 알림 없이 종료한다.

## 3주차 운영 기능 확인

- 최초 및 정정 주문을 사전 점검하며 정정 직전 잔고, STOP, 주문 한도, 마감 시각을 다시 확인한다.
- 매수·매도 주문의 iNAV 괴리율이 ±0.5%를 넘으면 해당 종목만 그 실행에서 보류하고 DB와 알림에 이유를 남긴다. 나머지 종목의 목표 비중을 유지하며, 매도가 보류된 경우 실제 주문 가능 금액 안에서 매수 수량을 다시 계산한다.
- 접수된 신규·정정 주문의 체결량은 계획 ID 단위로 합산한다. 잔량 종료가 확정되면 다음 계획을 재점검한다.
- 이전 요청의 유일한 증권사 주문이 확인되면 체결을 복원하고 잔고가 일치할 때 실행을 이어 간다.
- 시세 검증 문제는 전략·계획 계산 전에 DATA_INVALID로 중단한다. 설정 후보의 모든 목표 행(0 포함)과 목표 정수 수량 범위를 검사한다.
- `strategy.candidates_file`을 지정하면 백테스트와 실제 모듈 연결에 같은 후보 스냅샷을 사용할 수 있다.
- 일일 대조는 거래 실행의 주문 전 잔고와 체결을 기준으로 삼는다. 이후 plan의 조회 잔고는 기준을 바꾸지 않는다. 운영자가 잔고 불일치를 확인하고 해결하면 다음 새 주문까지 확인한 실제 잔고를 기준으로 사용한다.

잔고 불일치로 실행이 차단됐으면 같은 계좌·DB의 미해결 대조 기록부터 조회한다.

```bash
uv run python -m jobs.resolve_reconciliation --env paper --db data/operations-paper.sqlite3
```

HTS에서 체결 내역과 미체결 주문의 정리 여부, 전체 보유 수량을 확인한 뒤 해당 ID와 해결 사유를 명시한다. 아래 값은 사용 형식 예시다. `--positions`에는 확인한 계좌의 전체 보유 수량을 입력한다(현금만 있으면 `{}`).

```bash
uv run --env-file .env python -m jobs.resolve_reconciliation --env paper --db data/operations-paper.sqlite3 --resolve 1 --note 'HTS 체결 및 잔고 확인' --positions '{"069500":10}'
```

입력한 수량이 KIS의 현재 잔고와 일치하고, DB에 미완료 주문이 없을 때 해결 기록을 저장한다. 실전 DB를 해결 처리할 때는 `--env live --confirm-live`를 사용한다. 자세한 절차는 `docs/flow-check.md`의 B18 항목을 참고한다.

운영자가 Slack 수신을 확인할 때는 `.env`에 합의된 Webhook 주소를 넣고 다음 명령을 직접 실행한다.

```bash
uv run --env-file .env python -m khuda_quant.reporting.notifier --check-slack
```

Linux 서버에서 `uv sync`, `.env`와 모의 운용 설정을 준비한 뒤 사용자 systemd에 예약 실행을 설치한다.
기본 예약은 그 주 첫 거래일 15:00 모의 trade(주문), 평일 15:16 미완료 주문 정리, 15:18:30 KPI 조회, 15:40 일일 점검이다. 실전 예약은 없다. 예약 시각을 옮길 때는 timer와 `config/kpi.yaml`의 times를 함께 고친다. ExecCondition은 모의 환경의 거래일을 지원 범위의 휴장일 파일로 확인하고, 실전 환경에서는 KIS 개장일도 대조한다. 실행 조건을 충족하지 못한 사유는 DB에 기록한다.
리밸런싱 service 실패 시 OnFailure가 주문 정리 service를 실행한다. 두 service의 환경·설정·DB는 동일해야 하며, 기본값을 변경할 때 함께 맞춘다. 오류·건너뜀 알림에는 DB에 남은 미확인 수량과 마지막 확인 주문번호가 포함된다. 종료되지 않은 이전 실행은 잠금을 얻은 다음 실행에서 failed로 기록하고 알린다.
일일 점검 종료 뒤 KPI 결과를 SQLite에 저장한다. Slack 요약을 받으려면 `notify.channel`을 `slack`으로 두고 `notify.on`에 `kpi_report`를 추가한다. `.env`의 `SLACK_WEBHOOK_URL`을 사용한다. [KPI 예약·알림 절차](docs/flow-check.md#8-9-kpi-예약-실행과-slack-보고)

```bash
bash deploy/systemd/install.sh
systemctl --user list-timers rebalance.timer rebalance-settle.timer kpi-pre-close.timer daily.timer
journalctl --user -u rebalance.service -n 30
journalctl --user -u rebalance-settle.service -n 30
```

코어-새틀라이트 전략으로 바꿀 때는 아래 순서로 한다. 설치 스크립트가 기존 예약을 끈다.
시장가 매수는 상한가만큼 돈이 묶이므로 계좌에는 투자금보다 약 10% 더 넣는다. 모자라면 개별주를 종목당 같은 금액으로 줄여 사고 알린다.

```bash
bash deploy/systemd/install-core-satellite.sh paper                                      # 예약 교체
uv run --env-file .env python -m jobs.core_satellite_data                                 # 전 거래일까지 데이터 갱신
uv run --env-file .env python -m jobs.core_satellite --mode start --amount 1600000        # 거래일 14:50쯤. KODEX 200은 15:00 지정가, 개별주는 종가
uv run --env-file .env python -m jobs.core_satellite --mode liquidate                     # 종료할 때 (같은 시간대)
systemctl --user disable --now core-satellite{,-data,-capture,-daily}.timer               # 종료 다음 날, 예약 끄기
```

모의에서 실계좌로 바꿀 때는 `.env`에 실계좌 값(`KIS_APP_KEY`, `KIS_APP_SECRET`, `KIS_ACCT_STOCK`)을 넣고 입금한 뒤 아래 순서로 한다. 하기 전까지는 모의 운용이 그대로 이어진다.
DB(`data/operations-live.sqlite3`)와 전략 상태(`core_satellite/상태/live`)는 새로 만들어지므로 옮기지 않는다. 모의 보유는 넘어가지 않고 실계좌에서 처음부터 산다.
예약은 한 환경만 켤 수 있어 모의 예약은 실계좌 예약으로 바뀐다. 모의로 되돌리려면 `paper`로 다시 설치한다.

```bash
uv run --env-file .env python -m khuda_quant.kis.kis_broker real                          # 조회만. 잔고와 매수 가능 금액 확인
bash deploy/systemd/install-core-satellite.sh live                                        # 예약을 실계좌로 교체
uv run --env-file .env python -m jobs.core_satellite --env live --confirm-live --mode start --amount 금액   # 거래일 15:00 전. 실제 주문
```

성과는 보기 전용 대시보드로 본다. 주문·KIS 호출·기록 수정 기능이 없고, 서버의 localhost에서만 열린다.

```bash
bash deploy/systemd/install-dashboard.sh paper                                            # 서버에서 켜 두기 (실계좌는 live)
ssh -N -L 8787:localhost:8787 사용자@서버                                                  # 내 컴퓨터에서 연결한 뒤 http://localhost:8787
```

로그아웃 후 실행 및 재부팅 검증, 최종 전략·한도와 실전 전환은 팀의 후속 확인 범위다.
연결 점검의 상세 수정 사항은 `docs/flow-check.md`와 `docs/progress.md`를 참고한다.

## 아직 구현하지 않은 것

단계별 구현 현황과 남은 일은 `docs/flow-check.md`에 정리한다. KIS 모의 계좌에서 전체 흐름·예약 실행·재시작 장애를 재현하고, 실전에서 KIS 개장일 대조를 확인해야 한다.
실제 알림 수신과 Linux 서버 설치·강제 종료 후 자동 정리·재부팅을 검증해야 한다. 확정 전략·운용 한도 및 실전 전환은 후속 작업이다.
