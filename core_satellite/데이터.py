"""data/ 폴더를 전날 거래일까지 갱신한다 (pykrx, 환경 변수 KRX_ID·KRX_PW 필요).
    python 데이터.py              # 어제까지
    python 데이터.py 2026-12-28   # 지정한 날까지
개발팀이 다른 데이터 소스를 쓰면 같은 형식의 csv만 맞추면 된다 (README '데이터')."""
import os, sys, time
import pandas as pd
import 설정 as 값
from 신호 import 데이터폴더

파일들 = {'수익률': '등락률', '시가총액': '시가총액', '거래대금': '거래대금', '시장': None}


def 갱신(끝=None, stock=None, 폴더=데이터폴더, 쉬기=1.0):
    if stock is None:
        from pykrx import stock
    끝 = pd.Timestamp(끝) if 끝 is not None else pd.Timestamp.now(tz='Asia/Seoul').tz_localize(None).normalize() - pd.Timedelta(days=1)
    표 = {k: pd.read_csv(os.path.join(폴더, k + '.csv'), index_col=0, parse_dates=True, float_precision='round_trip', dtype=str if k == '시장' else None) for k in 파일들}
    이름 = pd.read_csv(os.path.join(폴더, '종목명.csv'), dtype=str)
    마지막 = 표['수익률'].index[-1]
    if 끝 < 마지막:
        raise ValueError(f'이미 {마지막.date()}까지 있습니다.')
    f = lambda d: d.strftime('%Y%m%d')
    거래일 = pd.DatetimeIndex(stock.get_market_ohlcv_by_date(f(마지막), f(끝), '005930').index)     # 삼성전자가 거래된 날 = 거래일
    if not len(거래일) or 거래일[0] != 마지막:
        raise RuntimeError('KRX에서 거래일을 받지 못했습니다. 로그인 정보와 네트워크를 확인하세요.')
    예상 = [d for d in pd.bdate_range(마지막, 끝) if str(d.date()) not in 값.휴장일]
    if list(거래일) != 예상:
        raise RuntimeError(f'받은 거래일이 예상과 다릅니다. 설정.py 휴장일을 확인하세요. 받은 날: {[str(d.date()) for d in 거래일]}')
    새 = {k: [] for k in 파일들}
    for d in 거래일:                                          # 마지막 날부터 받아 겹치는 하루를 대조
        x = stock.get_market_ohlcv_by_ticker(f(d), market='KOSPI')
        if len(x) < 700 or (x['종가'] > 0).sum() < 700:
            raise RuntimeError(f'{d.date()} 데이터가 비어 있거나 종목 수가 너무 적습니다: {len(x)}')
        빈칸 = ~(x['시가총액'] > 0) | x['거래대금'].isna() | x['등락률'].isna()
        if d != 마지막 and (빈칸.any() or (x['거래대금'] > 0).mean() < 0.5):      # 빈 값은 저장하지 않는다
            raise RuntimeError(f'[E02] KRX가 {d.date()} 데이터를 빈 값으로 보냈습니다 (빈 종목 {int(빈칸.sum())}개). 저장하지 않았습니다. 잠시 뒤 다시 실행하세요.')
        x = x.assign(등락률=(x['등락률'].astype(float).round(2) / 100).round(6))
        if d == 마지막:
            for k, 허용 in (('수익률', 1e-4), ('시가총액', 1e-4)):
                a = 표[k].loc[d].dropna(); b = x[파일들[k]].astype(float).reindex(a.index)
                다름 = ((a - b).abs() > (허용 * 1.01 if k == '수익률' else 허용 * a.abs())) | b.isna()
                if 다름[표['시장'].loc[d].reindex(a.index).eq('STK')].mean() > 0.01:
                    raise RuntimeError(f'{d.date()} {k}이 저장된 값과 다릅니다. 데이터 소스를 확인하세요.')
        else:
            for k, 열 in 파일들.items():
                새[k].append((x[열].astype(float) if 열 else pd.Series('STK', index=x.index)).rename(d))
        종가 = x['종가']; time.sleep(쉬기)
    etf = stock.get_etf_ohlcv_by_date(f(거래일[-1]), f(거래일[-1]), 값.인덱스_코드)
    종가 = pd.concat([종가[종가 > 0], pd.Series({값.인덱스_코드: int(etf['종가'].iloc[-1])})])
    완성 = {}
    if 새['수익률']:
        새코드 = [c for c in 새['수익률'][-1].index if c not in set(표['수익률'].columns)]
        for k in 파일들:
            y = pd.DataFrame(새[k]); 열 = list(표[k].columns) + [c for c in y.columns if c not in set(표[k].columns)]
            완성[k] = pd.concat([표[k].reindex(columns=열), y.reindex(columns=열)]).rename_axis('date')
        if 새코드:
            이름 = pd.concat([이름, pd.DataFrame({'code': 새코드, 'name': [str(stock.get_market_ticker_name(c)) for c in 새코드]})]).drop_duplicates('code')
    for k, y in 완성.items():
        y.to_csv(os.path.join(폴더, k + '.csv.tmp'))
    이름.to_csv(os.path.join(폴더, '종목명.csv.tmp'), index=False)
    종가.rename('가격').rename_axis('종목코드').to_csv(os.path.join(폴더, '전일종가.csv.tmp'))
    for k in [*완성, '종목명', '전일종가']:                      # 다 만든 뒤 한꺼번에 바꿈
        os.replace(os.path.join(폴더, k + '.csv.tmp'), os.path.join(폴더, k + '.csv'))
    print(f'{마지막.date()} → {거래일[-1].date()} ({len(거래일) - 1}거래일 추가)')


if __name__ == '__main__':
    갱신(sys.argv[1] if len(sys.argv) > 1 else None)
