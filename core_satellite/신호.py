"""오늘 살 순서(순위)를 만든다. 점수 계산은 백테스트와 같은 팩터_신호.py를 그대로 쓴다.

백테스트와 다른 점은 하나: 당일 거래대금 > 0 조건을 뺐다. 장 마감 전에는 알 수 없는 값이기 때문이다."""
import os
import numpy as np
import pandas as pd
import 설정 as 값
from 팩터_신호 import (EXCLUDE_NAMES, LowVolSignal, MomentumSignal, _rank, _top, load_dart, load_data, ttm_table)

폴더 = os.path.dirname(os.path.abspath(__file__))
데이터폴더 = os.path.join(폴더, 'data')


class 데이터오류(ValueError):
    """데이터가 없거나 비었을 때의 오류. 주문을 만들지 않으며, 보유 종목과 저장된 상태는 그대로 남는다.
    E01 파일을 못 읽음·전날까지 갱신 안 됨 / E02 데이터 빈칸 / E03 보유 종목의 데이터 없음 / E04 현재가 없음"""

    def __init__(self, 코드, 내용):
        self.코드 = 코드
        super().__init__(f'[{코드}] {내용} 주문을 내지 않고 모든 포지션을 그대로 유지합니다.')


def 직전거래일(날짜):
    d = pd.Timestamp(날짜) - pd.Timedelta(days=1)
    while d.weekday() >= 5 or str(d.date()) in 값.휴장일:
        d -= pd.Timedelta(days=1)
    return d


class 신호:
    """날짜 하나의 신호. 그 날짜 전날까지의 데이터만 쓴다."""

    def __init__(self, 날짜, 데이터=None):
        self.오늘 = t = pd.Timestamp(날짜).normalize()
        try:
            수익률, 시총, 대금, 시장, self.종목명 = 데이터 or load_data(데이터폴더)
            # load_data는 빈 거래대금을 0(거래정지와 같은 값)으로 채우므로 빈칸은 원본 파일에서 본다
            원본 = 대금 if 데이터 else pd.read_csv(os.path.join(데이터폴더, '거래대금.csv'), index_col=0, parse_dates=True).reindex(index=대금.index, columns=대금.columns)
        except (OSError, ValueError, KeyError, AttributeError) as e:
            raise 데이터오류('E01', f'데이터 파일을 읽지 못했습니다 ({type(e).__name__}: {e}).') from e
        self._점검(수익률, t)
        self._코스피, self._대금, self._빈대금 = 시장.eq('STK'), 대금, 원본.isna()
        붙임 = lambda x: pd.concat([x[x.index < t], pd.DataFrame(np.nan, index=[t], columns=x.columns)])   # 오늘 행은 빈칸
        self.거래일 = 수익률.index[수익률.index < t].append(pd.DatetimeIndex([t]))
        self.전날 = p = self.거래일[-2]
        r, v = 붙임(수익률), 붙임(대금)
        self.전날시총 = 시총.loc[p]; self._시총, self._수익률 = 시총, 수익률
        # 전날 기준 대상: 코스피 보통주, 시총 1,000억 이상, 거래대금 있음, 스팩·리츠 등 제외
        보통주 = np.array([c.endswith('0') and not any(x in str(self.종목명.get(c, '')) for x in EXCLUDE_NAMES) for c in 시총.columns])
        대상 = 시총.columns[시장.loc[p].eq('STK').to_numpy() & 보통주 & (self.전날시총 >= 값.최소_시총).to_numpy() & (대금.loc[p] > 0).to_numpy()]
        self.모멘텀 = MomentumSignal(r, 값.모멘텀_기간, 값.모멘텀_제외)
        self.저변동성 = LowVolSignal(r, 값.변동성_기간, min_age=self.모멘텀.min_age, trading_value=v, exclude_halt=True)
        self.종목 = self.모멘텀.eligible(t, 대상).intersection(self.저변동성.eligible(t, 대상), sort=False)

    @staticmethod
    def _점검(수익률, t):
        if t.weekday() >= 5 or str(t.date()) in 값.휴장일:
            raise ValueError(f'{t.date()}은 휴장일입니다.')
        days = 수익률.index; 끝 = days[-1]
        if t <= 끝:                                             # 과거 날짜(점검용)
            if t not in days:
                raise ValueError(f'{t.date()}은 거래일이 아닙니다.')
        else:
            d = 직전거래일(t)
            if 끝 != d:
                raise 데이터오류('E01', f'데이터가 {끝.date()}까지입니다. {d.date()}까지 갱신한 뒤 실행하세요.')
        if (days < t).sum() < 90:
            raise ValueError('이력이 부족합니다 (90거래일 이상 필요).')

    def 빈칸검사(self, 보유=()):
        """신호 계산에 쓰는 기간(전날까지 85거래일)에 코스피 종목의 빈칸이 하나라도 있으면 데이터오류를 낸다.
        빈칸을 그대로 두면 종목이 대상에서 빠져 보유 종목을 파는 주문이 나온다."""
        i = len(self.거래일) - 1; 창 = self.거래일[max(i - (값.모멘텀_기간 + 값.모멘텀_제외 + 1), 0):i]
        k = self._코스피.loc[창]; 수 = k.sum(axis=1); 적음 = 수 < 수.median() * 0.95
        if not 수.max() or 적음.any():
            raise 데이터오류('E02', f'{(창[적음][-1] if 적음.any() else 창[-1]).date()} 시장 구분이 비어 있습니다.')
        빈칸 = {'시가총액': k & ~(self._시총.loc[창] > 0), '거래대금': k & self._빈대금.loc[창],
              '등락률': k & self._수익률.loc[창].isna() & self._시총.shift(1).loc[창].notna()}      # 상장 첫날의 빈칸은 정상
        for 이름, x in 빈칸.items():
            if x.any(axis=None):
                d = x.index[x.any(axis=1)][-1]; c = list(x.columns[x.loc[d]])
                raise 데이터오류('E02', f"{d.date()} {이름}이 빈 종목이 {len(c)}개 있습니다 ({', '.join(str(self.종목명.get(a, a)) for a in c[:3])}{' 등' if len(c) > 3 else ''}).")
        거래 = ((self._대금.loc[창] > 0) & k).sum(axis=1) / 수
        if (거래 < 0.5).any():
            raise 데이터오류('E02', f'{거래.index[거래 < 0.5][-1].date()} 거래대금이 0인 종목이 절반을 넘습니다.')
        없음 = [c for c in 보유 if c not in k.columns or not k[c].iloc[-1]]
        if 없음:
            raise 데이터오류('E03', f"{self.전날.date()} 보유 종목의 데이터가 없습니다 ({', '.join(f'{self.종목명.get(c, c)} {c}' for c in 없음)}).")

    def 주식수변동(self, 코드들, 시작):
        """시작일부터 전날까지 시총 변화와 등락률이 0.5%p 넘게 어긋난 (날짜, 종목). 권리락·주식배당·분할 등으로 보유 주식 수가 달라질 수 있다."""
        d = self.거래일[(self.거래일 >= pd.Timestamp(시작)) & (self.거래일 <= self.전날)]
        if not len(d) or not 코드들:
            return []
        i = self.거래일.get_loc(d[0]); 구간 = self.거래일[i - 1:-1]
        x = (self._시총.loc[구간, 코드들].pct_change(fill_method=None) - self._수익률.loc[구간, 코드들]).iloc[1:].abs() > 0.005
        return [(str(a.date()), c) for a in x.index for c in x.columns if x.at[a, c]]

    def 가치계산(self, 영업이익표=None):
        """영업이익(최근 4분기 합) / 전날 시총. 시작할 때 한 번만 부르고 저장해 둔다."""
        x = 영업이익표 if 영업이익표 is not None else ttm_table(load_dart(os.path.join(데이터폴더, 'dart_분기실적.csv')), ['영업이익', '영업이익(손실)'])
        x = x[(x.avail <= self.전날) & (x.end >= self.전날 - pd.Timedelta(days=값.실적_유효일))]
        return (x.drop_duplicates('code', keep='last').set_index('code')['v'].reindex(self.전날시총.index) / self.전날시총).rename('가치')

    def 순위(self, 가치):
        """결합 점수가 높은 순서의 종목코드(최대 200개). 가치 = 시작할 때 고정한 값."""
        t, c, cap = self.오늘, self.종목, self.전날시총
        낮은변동성 = _top(self.저변동성.score(t, c), 값.저변동성_종목수, cap)
        v = 가치.reindex(c).round(12)
        점수 = 값.모멘텀_비율 * self.모멘텀.score(t, c)[낮은변동성] + (1 - 값.모멘텀_비율) * _rank(v.fillna(v.median()))[낮은변동성]
        return list(_top(점수, len(점수), cap))
