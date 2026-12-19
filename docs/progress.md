# 진행 기록

## 결정 사항 및 다음 할 일


### 26.11.17.
전체 구조 구상 및 그에 빈 폴더 및 파일 생성(코드 구현은 이후 구현)
11.16(월) 세션 발표한 노션 내용 따라 planning.md 작성
기타 초안 

### 26.11.20. 운영 1주차 로컬 구현

- `market_day.py`: `is_trading_day(date)`, `next_trading_day(date)` 구현.
  주말·평일 휴장일을 제외하고, 미등록 연도는 주말이어도 `LookupError`로 멈춘다.
  다음 거래일은 입력 날짜 다음 날부터 찾으며 연도 경계에서도 같은 규칙을 적용한다.
- `config/krx_holidays.toml`: 2026년 평일 휴장일 17개와 출처를 기록.
  우주항공청·한국천문연구원 자료, KRX 노동절·연말 휴장 규칙,
  6/3 지방선거·7/17 제헌절 추가 휴장 공지를 반영했다.
- `store/schema.sql`: runs, targets, order_plans, orders, fills, snapshots,
  reconciliations를 생성. 외래 키, 주문 계획·체결 중복 방지, 정수 수량 조건을 적용.
- `store/db.py`: `connect(path)`, `transaction(connection)`, `backup(connection, path)` 구현.
  연결을 다시 열어도 기록을 유지하고, 예외·중단 시 트랜잭션 전체를 롤백한다.
  백업은 SQLite backup API를 사용하며 진행 중 트랜잭션이나 기존 파일 덮어쓰기를 거부한다.
- `tests/test_market_day.py`, `tests/test_store.py`: 거래일·연도 경계·설정 오류,
  중복 차단·롤백·재접속·백업 복원을 임시 파일로 검증한다. 실제 KIS 키는 사용하지 않는다.
- Python 3.12.4에서 전체 테스트 **69개 통과**. 예시 DB와 백업도 별도로 생성·재접속 검증.
  `data/week1-demo.sqlite3`, `data/backups/week1-demo.sqlite3`는 로컬 확인용이며 Git에서 제외한다.

스키마의 구체화 사항(주문 담당과 PR 검토 시 확인):

- 실행 중 상태 식별을 위해 `runs.status`에 `running`을 추가했다.
- 매매 구분은 `buy`/`sell`, 사전 점검 사유는 JSON 배열 문자열이다.
- 주문번호가 아직 없어도 내부 ID로 요청을 기록할 수 있다.
  체결 키는 `(order_id, fill_seq)`로 두고, 증권사 주문번호는 원본 필드로 보존한다.
  내부 주문과 증권사 주문번호를 함께 외래 키로 확인하며,
  다른 날짜·주문의 같은 증권사 주문번호가 전체 DB에서 충돌하지 않게 했다.
- 한 DB는 한 계좌·한 환경에 사용한다. 모의/실전은 별도 DB 파일로 구분한다.
- DB 경로와 백업 파일명은 호출하는 쪽에서 명시한다. 연결 종료도 호출자가 맡는다.

로컬 확인(PowerShell, 프로젝트 폴더에서):

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

최소 DB 사용 예:

```python
from contextlib import closing
from khuda_quant.store.db import backup, connect, transaction

with closing(connect("data/operations.sqlite3")) as connection:
    with transaction(connection):
        connection.execute(
            "INSERT INTO runs (run_id, job, started_at, status, skip_reason) VALUES (?, ?, ?, ?, ?)",
            ("demo-20261120", "rebalance", "2026-11-20T09:10:00+09:00", "skipped", "로컬 예시"),
        )
    # 백업 경로는 매번 새 이름을 사용한다.
    backup(connection, "data/backups/demo-20261120.sqlite3")
```

후속 범위: KIS `chk_holiday` 대조, 주문 시간대·ExecCondition·건너뜀 기록 연결,
`risk_gate`, 알림, 리밸런싱 실행 잠금·흐름, systemd 배포와 실계좌 대조.
주문 한도·사람의 주문 확인·체결 정책·알림 채널은 팀 합의가 필요한 상태다.

### 26.11.22. 최신 데이터 기능과 운영 코드 통합

- 최신 `origin/main`(`c2bf5bc`)의 데이터 수집·검증·Parquet 저장 관련 14개 커밋을 반영했다.
- 변경 파일이 겹치지 않아 기존 운영 코드와 설명 주석을 그대로 보존했다.
- 예시 시세와 데이터 테스트를 포함한 전체 테스트 **71개 통과**(Python 3.12.4).
- README의 시세 수집 예시를 현재 실행 인자에 맞게 갱신했다.

### 26.11.28. 운영 2주차 로컬 구현

기준: `main`의 `b553f64`, 11/24 전략 요구사항 명세 포함. 작업 브랜치 `codex/week2-operations`.

- `risk_gate.py`: STOP, 시세 검증 결과 및 거래 가능 정보, 일일 주문 건수·주문당 원금,
  종목 중복·정수 수량, 매수 가능 금액·매도 가능 수량을 검사한다. 필요한 정보나 한도가 없으면 차단한다.
- `store/db.py`: 1주차의 7개 테이블을 그대로 사용한다. 실행 시작/종료, 목표·계획 저장,
  사전 점검 사유, 요청 전 기록·응답·체결·잔고·대조, 한국 날짜 기준 일일 요청 건수 조회를 추가했다.
  매수 계획 갱신은 동일 ID로 처리하며 이미 요청한 행은 덮어쓰지 않는다.
- `notifier.py`: 설정 이벤트별 Slack 알림/화면 출력, 인증정보·계좌번호 가리기.
  실제 Slack 주소가 없으면 화면에만 출력하고, 전송 실패 시 비밀 URL이나 원본 예외를 남기지 않는다.
- `jobs/rebalance.py`: Windows/Linux 중복 실행 잠금, 기본 plan 모드, 명시적인 live 확인,
  매도 전 계획 점검 → 매도/체결 → 잔고·현금 재조회 → 매수 재계산 및 재점검 → 매수/체결 → 잔고 대조.
  미확정 요청은 재전송 없이 중단하고 후속 복원 대상으로 남긴다.
- `config/settings.yaml`: 전략 요구사항에 정해진 주문 가능 시간 `09:15~15:10`만 반영했다.
  주문 한도, 구체적인 체결 정책, 알림 채널의 실제 사용 값은 합의 전이라 설정하지 않았다.
- `tests/test_kis_client.py`: Windows에서도 테스트용 임시 홈에만 가짜 설정을 생성하도록 보완했다.
  POSIX의 0600 권한 검사는 POSIX에서 유지하며 Windows ACL 검증은 이번 범위에 포함하지 않는다.

연결할 모듈의 입력/출력 약속 (운영에서 제안한 인터페이스, 각 담당의 실제 함수와 연결 시 검토):

| `jobs/rebalance.py`의 `Services` 메서드 | 받을 값/돌려줄 값 | 담당 |
| --- | --- | --- |
| `refresh_prices(execution_date, settings)` | 시세 관련 자료, `quotes`(티커별 현재가·날짜·halted·상하한가 가격), `data_problems`(검증 사유 목록, 없으면 빈 목록) | 데이터·주문 |
| `target_weights(market, execution_date, settings)` | `as_of, execution_date, ticker, target_weight, strategy_version` 표 | 전략·백테스트 |
| `account(tickers)` | `positions`·`sellable`(티커별 정수 주), `cash_available`(계좌의 보수적인 주문 가능 금액), `market_values`(티커별 평가액) | 주문 |
| `order_plans(targets, market, account, settings, side=None)` | `ticker, side`(`buy`/`sell`), `quantity`, `limit_price`(시장가면 NULL) 표. `side='buy'` 재호출은 매수만 산출 | 데이터 |
| `quote(ticker)`, `place(plan)` | 최신 거래 가능 정보, 요청 응답 `status`, `order_no` | 주문 |
| `track(connection, plan_id, order_id, order_no, plan, policy, may_revise)` | `{complete: bool, fills: [...]}`. 체결은 `fill_seq, quantity, price, filled_at`; 취소/정정 요청 기록은 `db` 함수 사용. `complete`는 잔여 주문이 종료됐음을 의미. `may_revise()`는 정정을 보내기 직전에 부르고 거짓이면 취소 | 주문 |
| `reconcile(before, after, fills)` | 잔고 차이 목록(일치 시 `[]`) | 데이터 |

`--env paper/live`와 KIS 내부 `demo/real`은 `Services.broker_env`로 대응한다.
실제 거래 연결의 `trade`는 해당 환경, 거래일·시간대, 명시적인 운용/체결 설정을 확인한다.
계획은 매도 결과를 가정하지 않고 기록하며, 매수 직전에는 주문 가능 금액·시세·한도를 다시 검사한다.
부분 매도 체결 뒤 매수 여부는 전략팀 합의 전이므로 첫 미완전 체결에서 후속 주문을 중단한다.
이전 미완료 주문의 조회·자동 복원, KIS 휴장일 대조, systemd 실제 설치와 장중 감시는 3주차에 연결한다.

로컬 확인용 명령 (PowerShell):

```powershell
.\.venv\Scripts\python.exe jobs/rebalance.py --mode plan --settings tests/fixtures/week2_operations.yaml --input tests/fixtures/week2_operations.json --db data/week2-demo.sqlite3
.\.venv\Scripts\python.exe -m pytest -q
```

JSON·YAML의 값은 가상 데이터와 테스트 한도이다. 팀의 실제 전략·계좌·체결 정책을 뜻하지 않는다.
주문·체결·취소 순서는 테스트 대역으로만 확인하며 실제 KIS 키를 사용하거나 알림을 보내지 않는다.

- 로컬 검증: Python 3.12.4, pytest **135개 통과**. `data/week2-demo.sqlite3`: 실행 성공, 목표 2건, 계획 2건, 주문 요청·체결 0건.

### 26.11.30. KIS 모의 계좌 연결 확인 (주문 담당)

`.env`의 모의 키(`KIS_PAPER_*`)로 실제 KIS 모의 서버에 붙여 본 결과. 16:40(장 종료 뒤) 실행.

| 단계 | 명령 | 결과 |
| --- | --- | --- |
| 1. 인증 | `uv run --env-file .env python -m khuda_quant.kis.client demo` | 성공. 서버 `openapivts.koreainvestment.com:29443` |
| 2. 조회 | `uv run --env-file .env python -m khuda_quant.kis.kis_broker demo` | 보유 `{}`, 매수 가능 금액 9,998,580원, 069500 시세 정상(현재가 81,665, NAV 82,168.56, 괴리 −0.61%, 상하한가, 거래정지 아님) |
| 3. 주문 | `uv run --env-file .env python -m khuda_quant.kis.kis_broker demo 069500` | 거절 `40580000 모의투자 장종료 입니다.` 접수된 주문 없음 |

- 장 종료 거절이 `KisUnknown`이 아니라 `KisError`(확실한 거절)로 분류됨 → HTTP 200 + `rt_cd=1`을 거절로 보는 가정이 실제 응답과 맞다.
- KIS 모의투자는 시간외(16:00~18:00) 주문을 받지 않는다. 우리 `ORD_DVSN`도 최유리지정가·시장가만 있어 시간외 주문은 범위 밖.
- 잔고 조회 5회가 18.54초(회당 약 3.7초). 우리 간격(demo 0.5초)보다 훨씬 길고 초당 호출 초과 경고는 없었다 → 모의 서버 응답 지연으로 추정, 미확인.
- 괴리 −0.61%는 `max_nav_gap` 0.5%를 넘지만 장 마감 뒤 값이라 판단 보류. 장중에 다시 본다.

남은 것: 장중에 3단계(매수 → 체결 조회 → 정정 → 취소) 확인, 그다음 `order-checklist.md` 1장 재현.

### 26.12.02. KIS 모의 계좌 장중 주문 확인 (주문 담당)

12:48~12:55 장중, 069500(KODEX 200) 1주씩. 시세 83,970, NAV 84,042.81, 괴리 −0.09% (11/30 장 마감 뒤 −0.61%는 장중에는 사라짐).

| 단계 | 결과 |
| --- | --- |
| 최유리 매수 1주 (`0000027508`) | 즉시 전량 체결 83,980. `fills` 조회에서 **오류**: 컬럼명이 `cncl_cfrm_qty`인데 코드가 `cnc_cfrm_qty` → 수정 |
| 하한가 지정가 매수 → 취소 (`27547` → `27553`) | 원주문 `remaining 0, cancelled 1`. 취소 행은 별도 주문번호, `orig_order_no`=원주문 |
| 하한가 지정가 매수 → 최유리 정정 (`27562` → `27582`) | 원주문 `remaining 0`(`cancelled 0`), 정정 주문이 새 번호로 전량 체결 83,915 |
| 이미 체결된 주문 취소 | `KisError` `40330000 모의투자 정정/취소할 수량이 없습니다.` (확실한 거절, `fill_tracker` 가정과 맞음) |

- 지정가 주문은 운영 코드에 없어서(`ORD_DVSN`: 최유리·시장가) 확인용으로 vendor `order_cash`를 직접 불러 넣었다.
- **초당 호출 초과**: 체결 조회(GET) 직후 정정(POST)에서 `EGW00201`(HTTP 500)이 났고 `KisUnknown`으로 분류됨. demo 간격 0.5초 → 1초로 늘림. POST는 재시도하지 않으므로 실전에서 정정 중 이게 나면 `UNRESOLVED_ORDERS`로 멈춘다 (안전하지만 멈춤). `EGW00201`은 게이트웨이 단계 거절이라 `KisError`로 보고 재시도해도 되는지는 팀 판단 필요.
- 정정 후 원주문에 `cancelled_qty`가 0으로 남는다 → 원주문만 보면 잔량·취소가 모두 0이라 "끝났지만 체결 0"처럼 보인다. 정정 주문 번호로 이어서 봐야 한다.
- 최유리 매도 2주 (`0000027756`, 12:54): 즉시 전량 체결 168,380 (주당 84,190). `side`가 `sell`로 나오고 `find_orders(..., "sell")`에도 보임. 매도 후 보유 `{}` → 모의 계좌는 원래대로 비어 있음.
- 로컬: pytest 158개 통과.

남은 것: `order-checklist.md` 1-1(응답 유실), 1-2(재시작), 1-3(부분 체결).

### 26.12.17. 운영 3주차와 단계별 연결 점검 반영

기준 `main` `9c40aef`, 작업 브랜치 `codex/week3-operations`. 12/19 공유된 단계별 추가 검사 32건도 로컬 검증에 적용했다.

- A2/B2/B3: `db.filled_quantity_for_plan`으로 신규·정정의 체결을 함께 센다. 최유리지정가(best_limit) 허용, 최초 주문/정정에서 iNAV 기본 ±0.5%의 같은 검사 사용.
- 정정 안전장치: 정정 직전 STOP·마감·일일 주문 횟수·다른 계획의 종목 중복과 잔량을 검사한다. `recheck_before_retry`가 true일 때 주문 종목의 가용 현금·매도 가능량을 다시 조회한다. 조회가 늦어진 경우 마감·STOP을 다시 판단한다. 한도에 도달했어도 위험을 줄이는 기존 잔량 취소는 허용하며 그 요청 역시 일일 사용 건수에 기록한다.
- B1/B4/B5: 일시적 체결 조회 실패는 대기 기한 안에 다시 조회한다. 잔량이 취소 등으로 종료됐을 때 다음 주문을 재점검하고, 주문 요청 뒤 마감이 지나면 failed와 OUTSIDE_ORDER_WINDOW를 기록한다.
- B8: `market_day` 실행부가 KST 거래일·그 주 첫 거래일·주문창·STOP과 KIS 개장일을 확인하고, 건너뜀 사유를 runs에 저장한다. 날짜별 확인 결과 `market_day_checks` 테이블은 기존 DB 연결 시 자동 생성된다. 예약은 모의 plan 15:00 및 평일 daily 15:40, 설치 스크립트와 LF 유지 설정을 추가했다.
- B10: `recovery.py`에서는 이전 요청에 해당하는 유일한 주문을 조회해 내부 주문을 연결하고 누적 체결 차이만 기록한다. 요청 시각은 KST 초 단위로 비교하며 동일 거래일·종목·방향·수량과 60초 확인 범위(정정·취소는 원주문 및 명시적인 유형 포함)가 맞아야 한다. 조회가 비어 있거나 복수/식별 필드 불명확인 경우 기존 요청은 보류한다.
  같은 날 확인된 잔량이 남았다면 이전 주문의 대기 기한 및 마감 시각을 사용해 잔량 취소 정책으로 처리한다. 새 정정 횟수를 다시 시작하지 않는다. 완료된 계획의 체결과 첫 스냅샷 기준 잔고 대조가 일치해야 복원을 종료하며, 중단된 실행은 failed로 남긴다. 모든 주문이 종료된 직후 프로그램이 중단된 경우에도 대조를 복원한다.
- B7: `notifier.py --check-slack`의 명시적 테스트 명령과 모의 Webhook 전송 검사를 추가했다. 시험용 YAML의 알림 이벤트에 daily_report를 포함하고 paper_only 설정으로 실전 환경 사용을 차단한다.
- 일일 점검의 비교 기준은 실제 주문 기록 또는 대조 기록이 있는 실행의 첫 스냅샷과 그 실행의 체결이다. 후속 plan만 실행해서 잔고 기준이 바뀌지 않으며, 일부 체결 뒤 실패한 거래도 포함한다.
- 데이터 전달: 후보 거래대금 집계일이 as_of 이후면 수집 전에 중단한다. 보유량 양수인 종목의 공란/비정상 평가액·매도 가능 수량은 0으로 바꾸지 않고 오류로 처리한다. 공유 설정 `strategy.candidates_file`이 지정된 경우 연구·운용 모두 동일 신호일 후보표를 적용한다.
- 추가 검사 10~12에 대한 운영 제안: 설정 후보의 목표 비중 행은 0%를 포함해 모두 필요하다. 주문 계획의 매수/매도 수량은 목표 보유량을 각각 올림/내림한 정수 주 범위에서 검산하고 가용 현금·수량 한도도 함께 검사한다. 시세 검증 문제는 전략·수량 계산 전에 중단하여 runs에 DATA_INVALID를 남긴다. 기존 가상 계획 예시에는 실제 전략 후보 목록이 없으므로 별도의 검산 입력으로 유지한다.

로컬 검증: 저장소 테스트 **284개 통과**, 단톡에서 공유된 추가 검사 **32개 통과** (임시 검토 사본, 외부 KIS 주문·Slack 전송 없음). 기존 3개 xfail은 일반 회귀 테스트로 전환했다. 가상 JSON/YAML plan 실행 성공(목표 2건, 계획 2건, 주문·체결 0건). Linux 설치 스크립트의 Bash 구문과 LF 줄바꿈을 확인했다.

팀 확인 및 실제 검증: A1의 잔고 필드와 응답 유실/정정·취소 식별 필드를 모의 계좌에서 확인한다. 특히 정정에 필요한 잔여 수량과 예약된 주문 금액이 KIS의 가용 자원에서 제외되는 경우 현재 검사는 보수적으로 취소할 수 있다. 매도 iNAV 적용, 최종 전략/후보 파일/한도·체결 정책, 예약 실행 모드와 요일은 팀에서 확정한다. 공식 휴장일 자료는 2027년 2월 28일까지 반영했으며, 3월 이후로 연장할 경우 추가 확인이 필요하다. 실제 Slack 메시지 수신, KIS 개장일 조회 지원, 모의 전체 흐름 및 Linux 서버의 설치/재부팅/백업 복원 후 대조는 담당자가 확인할 단계다.

### 26.12.19. 최신 main 통합과 휴장일 검증

- `main` `08bbc6f`까지의 체결 조회 재시도, 오류 시 긴급 취소, `--mode settle`, 실패 알림, 정정 직전 조건 검사와 거부 수량을 포함한 주문 종료 판단을 3주차 주문 안전 점검과 통합했다. 새 trade의 이전 주문 복원에는 주문 시각·유형·수량 확인과 잔고 대조를 적용하며 plan은 잔량 취소 없이 확인한다. 최근 main의 B12 잔고 기준과 C9 신호 기준일 검증도 반영했다.
- 우주항공청 월력요항 및 KRX 일반 휴장 기준에 따라 2027년 1월 1일, 2월 8일, 2월 9일을 등록했다. 지원 종료일은 2027년 2월 28일로 제한한다.
- 통합 검증 결과 저장소 테스트 **377개 통과**, 단톡 추가 검사 **32개 통과** (휴장일 미지원 검증 날짜를 2027년 3월로 변경한 임시 사본). 주문·알림은 테스트 대역으로 검증했다.
- 별도 settle 예약 실행과 실제 모의 계좌·Slack 수신·Linux 서버 검증은 팀의 후속 작업이다.

### 26.12.19. B8·B11 주문 정리 예약 및 장애 알림

- PR #19가 병합된 `main` `68ee902`에서 B8·B11 작업을 시작했다. PR #20·#21이 병합된 `main` `f2bc81c`와 통합해 `codex/week3-operations`에 반영했다.
- B8: 평일 15:16 settle timer, 실패 시 OnFailure 정리 연동, 종료 대기 300초와 네트워크 순서 설정을 추가했다. 설치 스크립트는 신규 timer 및 기존 기본 service 갱신을 지원한다. 정리할 주문·대조와 이전 중단 기록이 없으면 미확정 전략이나 휴장일과 무관하게 KIS 조회·알림 없이 종료하고, 실행 중인 리밸런싱과 잠금이 겹치면 locked로 기록한다.
- B11: 미완료 계획의 신규·정정 체결 수량을 합산해 미확인 수량과 마지막 확인 주문번호를 오류·건너뜀 알림에 붙인다. 주문번호 형식을 조정하여 기존 계좌번호·비밀값 마스킹을 유지한다. 이전 running 리밸런싱은 잠금 취득 후 failed로 전환하고 장애 알림을 한 번 보낸다.
- 저장소 전체 테스트 389개 및 12/19 단톡 점검 테스트 32개 통과(2027년 미지원 기간 검사 날짜를 조정한 임시 사본). 설치 스크립트 렌더링과 Bash 문법을 검증했다. 모의 계좌 장중 강제 종료·자동 정리, Slack 수신, Linux 서버 설치·재부팅은 실제 환경에서 확인할 항목이다.

### 26.12.19. 68ee902 추가 점검 중 운영 사전 검사 보완

- ⑥ 최초 매수 주문 직전 실제 주문 종목을 `account()`에 전달해 주문 가능 금액을 재조회한다. 계획용 계좌 평가와 스냅샷은 기존 계좌 조회 기준을 사용한다. 12/19 팀의 KIS 모의 조회에서 5종목의 `nrcvb_buy_amt`는 같았다.
- ⑧ 현재가와 iNAV가 시세에 포함되면 `abs(price - nav) > nav * limit`을 Decimal로 비교한다. 원자료가 없는 기존 괴리율 입력은 이전 기준으로 검증하며 유효하지 않은 NAV 값은 주문을 차단한다.
- PR #20에서 ①~⑤의 주문 정리·체결 응답·거래정지·잔고 검증 12건을 보완했다. 이번 운영 수정에서 ⑥과 ⑧을 해결했다.
- 최신 main 통합 후 저장소 기본 테스트 **417개 통과**, 공유 검사 86개 중 **84개 통과·2개 실패**. ⑦(B20)은 전략팀과 가격 변경 시 수량 유지·재계산 또는 보류 정책을 확정하고, ⑨(C12)는 전략·백테스트 담당과 개별 목표 비중 상한을 통일한다. 테스트는 KIS 대역과 임시 DB로 진행했다. Linux systemd 기동·모의 주문·Slack 실수신은 별도 확인한다.
