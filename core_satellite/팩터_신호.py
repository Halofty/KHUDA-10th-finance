"""3팩터 신호 공급 파일: 데이터·유니버스·모멘텀·저변동성·퀄리티 신호와 결합 점수를 한곳에서 만든다.
다른 파일은 여기서 가져다 쓴다.  예) from 팩터_신호 import FactorSignals

유니버스(t일): t-1에 코스피 보통주(스팩·리츠·인프라·선박투자 제외), t-1 시가총액 1,000억 원 이상,
              t-1과 t 모두 거래대금 > 0.

신호 (모두 t일 아침에 아는 정보만 쓴다)
- 모멘텀  : t-84 ~ t-22 의 63거래일 로그수익률 합 = log(누적수익률). 최근 21거래일은 단기 반전이 섞여 뺀다.
- 저변동성: -(t-60 ~ t-1 의 60거래일 일별 수익률 표준편차).  출발점 vol = ts_std_dev(returns, 60); rank(-vol)
- 퀄리티  : 수익성만 본다(안정성은 저변동성이 맡고, 부채비율 감점은 없다). 세 지표를 업종 안에서 순위 매겨 평균 → 전체 백분위.
            ROE = 당기순이익 TTM / 자본총계 (자본잠식이면 최하위), 영업이익/자산 = 영업이익 TTM / 자산총계,
            영업이익률 = 영업이익 TTM / 매출액 TTM. 없는 지표는 빼고 평균, 셋 다 없으면 중립(0.5).
            재무 값은 t-1까지 공시된 최신 값(결산일이 460일 이내, 연결 우선). 공시 전에는 못 쓴다:
            분기 45일·사업보고서 90일 뒤와 실제 접수일 중 늦은 날부터 사용. 업종은 KRX 업종분류(5종목 미만 업종은 '기타').
- 가치(참고): 자본총계 / t-1 시가총액 (B/M). 결합에는 넣지 않는다(가격이 내려야 좋아져 모멘텀과 방향이 반대).

점수 대상: 유니버스 중 모멘텀·저변동성 신호가 모두 있는 종목(common). 세 팩터 모두 이 같은 종목 집합에서 순위를 매긴다.
점수: 팩터별 0~1 백분위 순위 (클수록 좋음). 순위는 극단값 크기를 보지 않으므로 극단값 자르기는 하지 않는다.
상위 50: 팩터별로 자기 점수만 보고 고른다. 점수 큰 순, 동점은 t-1 시가총액 큰 순 → 종목코드 순.
         세 팩터의 상위 50 합집합이 후보군(candidates), 후보군에서 최종 비중을 만드는 방법은 weights().
결합: 모멘텀·저변동성·퀄리티 백분위 순위의 평균(후보군 비교용).

거래정지: 정지일 수익률이 0으로 들어 있어 정지가 낀 종목은 변동성이 인위적으로 낮아진다.
exclude_halt=True(기본)면 저변동성 측정 구간에 거래대금 0인 날이 있는 종목을 뺀다.
"""
import os
import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
# 데이터 위치: 이 파일 옆 data/ 폴더(배포 패키지)가 있으면 그것을, 없으면 프로젝트 원래 위치를 쓴다
_PKG = os.path.join(ROOT, 'data')
DATA = _PKG if os.path.isdir(_PKG) else os.path.join(ROOT, '코스피전체_백테스트', 'data')
DART = os.path.join(_PKG, 'dart_분기실적.csv') if os.path.isdir(_PKG) else os.path.join(ROOT, 'DART_실적', 'dart_분기실적.csv')
EXCLUDE_NAMES = ('스팩', '리츠', '인프라', '선박투자')
L90_2023 = pd.Timestamp(2023, 12, 31) + pd.Timedelta(days=90)      # 2023 사업보고서 제출 기한


# ── 데이터와 유니버스 ───────────────────────────────────────────
def load_data(data_dir=DATA):
    """수익률·시가총액·거래대금·시장 구분·종목명 (날짜 x 종목)."""
    rd = lambda f: pd.read_csv(os.path.join(data_dir, f), index_col=0, parse_dates=True, float_precision='round_trip')
    ret = rd('수익률.csv'); days, codes = ret.index, ret.columns
    mcap = rd('시가총액.csv').reindex(index=days, columns=codes)
    trd = rd('거래대금.csv').reindex(index=days, columns=codes).fillna(0)
    # 시장 구분(STK = 코스피). pandas 버전과 무관하게 읽히도록 csv가 있으면 csv를 쓴다
    mpath = os.path.join(data_dir, '시장.csv')
    mkt = (pd.read_csv(mpath, index_col=0, parse_dates=True, dtype=str) if os.path.exists(mpath)
           else pd.read_pickle(os.path.join(data_dir, '시장.pkl'))).reindex(index=days, columns=codes)
    name = pd.read_csv(os.path.join(data_dir, '종목명.csv'), dtype=str).set_index('code').name
    return ret, mcap, trd, mkt, name


def load_equity(data_dir=DATA):
    """DART 자본총계 표: code, end(결산일), avail(사용 가능일), v(자본총계)."""
    s = pd.read_csv(os.path.join(data_dir, '실적.csv'), dtype=str); s = s[s.currency == 'KRW'].copy()
    for c in ('thstrm_amount', 'frmtrm_amount', 'bfefrmtrm_amount', 'ord'):
        s[c] = pd.to_numeric(s[c].str.replace(',', ''), errors='coerce')
    s['end'] = pd.to_datetime(s.thstrm_dt.str.extract(r'(\d{4}\.\d{2}\.\d{2})\s*(?:현재)?\s*$')[0], format='%Y.%m.%d', errors='coerce')
    s['filed'] = pd.to_datetime(s.rcept_no.str[:8]); s['y'] = s.bsns_year.astype(int)
    s['k'] = s.reprt_code.map({'11013': 1, '11012': 2, '11014': 3, '11011': 4})        # 1·2·3분기, 4 = 사업보고서
    s['item'] = np.where(s.account_nm == '매출액', 'rev', 'eq')
    # 연결(CFS)이 개별(OFS)보다 먼저 오게 정렬 → 같은 보고서면 연결 우선
    s = s.dropna(subset=['end']).sort_values(['fs_div', 'ord']).drop_duplicates(['stock_code', 'y', 'k', 'fs_div', 'item'])
    s['avail'] = pd.concat([s.end + pd.to_timedelta(np.where(s.k == 4, 90, 45), unit='D'), s.filed], axis=1).max(axis=1)
    e = s[s.item == 'eq'].dropna(subset=['thstrm_amount']).drop_duplicates(['stock_code', 'y', 'k'])
    out = [e[['stock_code', 'end', 'avail', 'thstrm_amount']].set_axis(['code', 'end', 'avail', 'v'], axis=1)]
    # 2024년 이전 연말 자본총계는 2024년 보고서의 전기·전전기 값으로 채운다
    for q, col, y in (((2024, 1), 'frmtrm_amount', 2023), ((2024, 4), 'bfefrmtrm_amount', 2022)):
        x = e[(e.y == q[0]) & (e.k == q[1])].dropna(subset=[col])
        out.append(pd.DataFrame({'code': x.stock_code, 'end': pd.Timestamp(y, 12, 31), 'avail': pd.Timestamp(y, 12, 31) + pd.Timedelta(days=90), 'v': x[col]}))
    return pd.concat(out).sort_values(['end', 'avail'])


def load_dart(path=DART):
    """DART 분기 재무 원자료. 금액 숫자화, end(결산일), k(1·2·3분기, 4 = 사업보고서), avail(사용 가능일)을 붙인다."""
    s = pd.read_csv(path, dtype=str); s = s[s.currency == 'KRW'].copy()
    for c in ('thstrm_amount', 'frmtrm_amount', 'thstrm_add_amount', 'frmtrm_add_amount', 'ord'):
        s[c] = pd.to_numeric(s[c].str.replace(',', ''), errors='coerce')
    s['end'] = pd.to_datetime(s.thstrm_dt.str.extract(r'(\d{4}\.\d{2}\.\d{2})\s*(?:현재)?\s*$')[0], format='%Y.%m.%d', errors='coerce')
    s['filed'] = pd.to_datetime(s.rcept_no.str[:8]); s['y'] = s.bsns_year.astype(int)
    s['k'] = s.reprt_code.map({'11013': 1, '11012': 2, '11014': 3, '11011': 4})
    s = s.dropna(subset=['end'])
    s['avail'] = pd.concat([s.end + pd.to_timedelta(np.where(s.k == 4, 90, 45), unit='D'), s.filed], axis=1).max(axis=1)
    return s


def ttm_table(s, accounts):
    """손익 계정의 최근 4개 분기 합(TTM) 표: code, fs, end, avail, v. 연결 우선.
    분기 값 = 보고서의 3개월 값, 4분기 = 연간 − 3분기 누적. 2024년 1~3분기 TTM은 2023 연간 − 전년 누적 + 당년 누적으로 근사."""
    s = s[s.sj_div.isin(['IS', 'CIS']) & s.account_nm.isin(accounts)].sort_values(['fs_div', 'sj_div', 'ord']).drop_duplicates(['stock_code', 'y', 'k', 'fs_div'])
    rows = []
    for (code, fs), g in s.groupby(['stock_code', 'fs_div']):
        g = g.set_index(['y', 'k']); q = {}
        for (y, k), x in g.iterrows():
            if k < 4:
                q[y, k] = (x.thstrm_amount, x.frmtrm_amount, x.end, x.avail)
            elif (y, 3) in g.index:
                z = g.loc[(y, 3)]; q[y, 4] = (x.thstrm_amount - z.thstrm_add_amount, x.frmtrm_amount - z.frmtrm_add_amount, x.end, max(x.avail, z.avail))
        q = {a: b for a, b in q.items() if np.isfinite(b[0])}
        for (y, k) in q:                                     # 4개 분기가 다 있을 때 정확한 TTM
            w = [(y, k - i) if k - i > 0 else (y - 1, k - i + 4) for i in range(4)]
            if all(a in q for a in w):
                rows.append((code, fs, q[y, k][2], max(q[a][3] for a in w), sum(q[a][0] for a in w)))
        if (2024, 4) in g.index and np.isfinite(g.loc[(2024, 4)].frmtrm_amount):
            F1 = g.loc[(2024, 4)].frmtrm_amount; rows.append((code, fs, pd.Timestamp(2023, 12, 31), L90_2023, F1))
            for k in (1, 2, 3):
                if all((2024, i) in q and np.isfinite(q[2024, i][1]) for i in range(1, k + 1)):
                    cur = sum(q[2024, i][0] for i in range(1, k + 1)); prv = sum(q[2024, i][1] for i in range(1, k + 1))
                    rows.append((code, fs, q[2024, k][2], max([L90_2023] + [q[2024, i][3] for i in range(1, k + 1)]), F1 - prv + cur))
    t = pd.DataFrame(rows, columns=['code', 'fs', 'end', 'avail', 'v']).sort_values('fs').drop_duplicates(['code', 'end'])
    return t.sort_values(['end', 'avail'])


def bs_table(s, account):
    """재무상태표 분기말 값 표. 2023-12-31 값은 2024 1분기 보고서의 전기말 값(사용 가능일 = 2023 사업보고서 기한). 연결 우선."""
    x = s[(s.sj_div == 'BS') & (s.account_nm == account)].sort_values(['fs_div', 'ord']).drop_duplicates(['stock_code', 'y', 'k', 'fs_div'])
    a = x.dropna(subset=['thstrm_amount'])[['stock_code', 'fs_div', 'end', 'avail', 'thstrm_amount']].set_axis(['code', 'fs', 'end', 'avail', 'v'], axis=1)
    p = x[(x.y == 2024) & (x.k == 1)].dropna(subset=['frmtrm_amount'])
    b = pd.DataFrame({'code': p.stock_code, 'fs': p.fs_div, 'end': pd.Timestamp(2023, 12, 31), 'avail': L90_2023, 'v': p.frmtrm_amount})
    t = pd.concat([a, b]).sort_values('fs').drop_duplicates(['code', 'end'])
    return t.sort_values(['end', 'avail'])


def load_industry(data_dir=DATA):
    """KRX 업종분류 (종목코드 → 업종). 상장폐지 종목은 유사기업 기준으로 채운 표."""
    return pd.read_csv(os.path.join(data_dir, '업종_KRX.csv'), dtype=str).set_index('code').industry


def kospi_universe(t, mcap, trd, mkt, name, min_cap=1e11):
    """t일 유니버스: t-1 코스피 보통주(스팩·리츠·인프라·선박투자 제외), t-1 시총 ≥ min_cap, t-1·t 거래대금 > 0."""
    i = mcap.index.get_loc(t); p = mcap.index[i - 1]; codes = mcap.columns
    common = np.array([c.endswith('0') and not any(x in str(name.get(c, '')) for x in EXCLUDE_NAMES) for c in codes])
    ok = (mkt.loc[p].eq('STK').to_numpy() & common & (mcap.loc[p] >= min_cap).to_numpy()
          & (trd.loc[p] > 0).to_numpy() & (trd.loc[t] > 0).to_numpy())
    return codes[ok]


def _rank(raw):
    """0~1 백분위 순위. 계산 순서 오차로 동점이 갈리지 않게 소수 12자리 반올림 후, 동점은 평균 순위."""
    return raw.round(12).rank(pct=True)


def _top(score, n, mcap):
    """점수 큰 순 → t-1 시가총액 큰 순 → 종목코드 순으로 상위 n종목."""
    cap = mcap.reindex(score.index).fillna(0).to_numpy() if mcap is not None else np.zeros(len(score))
    order = np.lexsort((score.index.to_numpy(), -cap, -score.round(12).to_numpy()))
    return score.index[order[:n]]


# ── 팩터별 신호 ─────────────────────────────────────────────────
class MomentumSignal:
    """모멘텀: t-(lookback+skip) ~ t-(skip+1) 의 로그수익률 합 (기본 3-1: t-84 ~ t-22)."""

    def __init__(self, returns, lookback=63, skip=21):
        # returns: 날짜 x 종목 일별 수익률 (0.01 = 1%)
        if not 0 <= skip < lookback:
            raise ValueError('0 <= skip < lookback 이어야 합니다.')
        self.returns = returns
        self.lookback = lookback
        self.skip = skip

        # 점수를 매기려면 측정 구간 + 제외 구간 + 1 거래일 이상 상장돼 있어야 함
        self.min_age = lookback + skip + 1

        # t일 아침 기준 상장 거래일 수 (t-1까지 수익률이 있는 날의 수)
        self.age = returns.notna().cumsum().shift(1)

        # 날짜 x 종목 모멘텀 원신호
        self.signal = self.compute_signal(returns)

    # 원신호: 로그수익률 합 (일평균과 달리 변동성이 큰 종목에 보너스가 없다)
    def compute_signal(self, returns):
        log_ret = np.log1p(returns)
        # shift(1 + skip): t일 아침에 아는 정보만, 최근 skip일은 제외
        # 측정 구간에 하루라도 결측이 있으면 NaN
        return log_ret.rolling(self.lookback).sum().shift(1 + self.skip)

    # t일 점수 대상 종목: 상장 기간 충족 + 신호 있음
    def eligible(self, t, universe):
        age = self.age.loc[t, universe]
        universe = age.index[age >= self.min_age]
        return self.signal.loc[t, universe].dropna().index

    # t일 점수: 0~1 백분위 순위 (클수록 좋음)
    def score(self, t, universe):
        return _rank(self.signal.loc[t, self.eligible(t, universe)])

    # t일 상위 n종목. 동점은 시가총액 큰 순 → 종목코드 순
    def top(self, t, universe, n=50, mcap=None):
        return _top(self.score(t, universe), n, mcap)

    def __repr__(self):
        a, b = self.lookback + self.skip, self.skip + 1
        return f'MomentumSignal(lookback={self.lookback}, skip={self.skip}: t-{a} ~ t-{b})'


class LowVolSignal:
    """저변동성: -(t-window ~ t-1 의 일별 수익률 표준편차) (기본 60일). 출발점 vol = ts_std_dev(returns, 60); rank(-vol)"""

    def __init__(self, returns, window=60, min_age=None, trading_value=None, exclude_halt=True):
        # returns: 날짜 x 종목 일별 수익률 (0.01 = 1%)
        # trading_value: 날짜 x 종목 거래대금 (exclude_halt=True일 때 필요)
        if window < 2:
            raise ValueError('window는 2 이상이어야 합니다.')
        if exclude_halt and trading_value is None:
            raise ValueError('exclude_halt=True면 trading_value(거래대금)를 넘겨야 합니다.')
        self.returns = returns
        self.window = window
        self.exclude_halt = exclude_halt

        # 점수를 매기려면 측정 구간 + 1 거래일 이상 상장돼 있어야 함 (더 길게 요구하려면 min_age 지정)
        self.min_age = window + 1 if min_age is None else max(min_age, window + 1)

        # t일 아침 기준 상장 거래일 수 (t-1까지 수익률이 있는 날의 수)
        self.age = returns.notna().cumsum().shift(1)

        # 날짜 x 종목 저변동성 원신호
        self.signal = self.compute_signal(returns)

        # 측정 구간(t-window ~ t-1)에 거래정지일(거래대금 0)이 있었는지
        # 정지일 수익률은 0으로 들어 있어 변동성이 인위적으로 낮아지므로 점수 대상에서 뺀다
        if exclude_halt:
            halt = (trading_value.reindex_like(returns).fillna(0) <= 0) & returns.notna()
            self.halted = halt.astype(float).rolling(window).sum().shift(1) > 0
        else:
            self.halted = None

    # 원신호: 일별 수익률 표준편차의 반대 부호 (변동성이 낮을수록 큼)
    def compute_signal(self, returns):
        # shift(1): t일 아침에 아는 정보만
        # 측정 구간에 하루라도 결측이 있으면 NaN
        return -returns.rolling(self.window).std(ddof=1).shift(1)

    # t일 점수 대상 종목: 상장 기간 충족 + 신호 있음 (+ 측정 구간에 거래정지 없음)
    def eligible(self, t, universe):
        age = self.age.loc[t, universe]
        universe = age.index[age >= self.min_age]
        if self.halted is not None:
            universe = universe[~self.halted.loc[t, universe].to_numpy()]
        return self.signal.loc[t, universe].dropna().index

    # t일 점수: 0~1 백분위 순위 = rank(-vol) (클수록 좋음)
    def score(self, t, universe):
        return _rank(self.signal.loc[t, self.eligible(t, universe)])

    # 원래 식 형태: sign(rank(-vol) - 0.5) → 변동성 낮은 절반 +1, 높은 절반 -1
    def binary(self, t, universe):
        return np.sign(self.score(t, universe) - 0.5)

    # t일 상위 n종목. 동점은 시가총액 큰 순 → 종목코드 순
    def top(self, t, universe, n=50, mcap=None):
        return _top(self.score(t, universe), n, mcap)

    def __repr__(self):
        return f'LowVolSignal(window={self.window}: t-{self.window} ~ t-1, min_age={self.min_age}, exclude_halt={self.exclude_halt})'


class QualitySignal:
    """퀄리티(수익성): ROE·영업이익/자산·영업이익률을 업종 안에서 순위 매겨 평균 → 전체 백분위. 부채비율 감점 없음."""

    METRICS = ('ROE', '영업이익/자산', '영업이익률')

    def __init__(self, dart, industry, days, fresh=460, min_group=5):
        # dart: load_dart() 결과, industry: 종목코드 → 업종, days: 거래일 인덱스
        self.fresh = fresh
        self.min_group = min_group
        self.industry = industry
        self.days = days

        # 재무 표 (code, end, avail, v): 손익은 최근 4개 분기 합(TTM), 재무상태표는 분기말 값
        self.net_income = ttm_table(dart, ['당기순이익(손실)'])
        self.op_income = ttm_table(dart, ['영업이익', '영업이익(손실)'])
        self.revenue = ttm_table(dart, ['매출액'])
        self.equity = bs_table(dart, '자본총계')
        self.assets = bs_table(dart, '자산총계')

    # t-1까지 공시된 최신 값 (결산일이 fresh일 이내)
    def latest(self, table, t, codes):
        p = self.days[self.days.get_loc(t) - 1]
        x = table[(table.avail <= p) & (table.end >= p - pd.Timedelta(days=self.fresh))]
        return x.drop_duplicates('code', keep='last').set_index('code')['v'].reindex(codes)

    # 순위를 매길 종목 집합 안의 업종. min_group 미만 업종과 미분류는 '기타'로 묶는다
    def groups(self, universe):
        g = self.industry.reindex(universe).fillna('미분류')
        n = g.map(g.value_counts())
        return g.where((n >= self.min_group) & (g != '미분류'), '기타')

    # 세 수익성 지표 원값 (종목 x 지표)
    def raw(self, t, universe):
        ni, oi, rv = (self.latest(x, t, universe) for x in (self.net_income, self.op_income, self.revenue))
        eq, at = (self.latest(x, t, universe) for x in (self.equity, self.assets))
        roe = (ni / eq).where(eq > 0)
        roe = roe.where(~(eq <= 0), roe.min() - 1 if roe.notna().any() else -1)   # 자본잠식 → 최하위
        opa = (oi / at).where(at > 0)
        margin = (oi / rv).where(rv > 0)                                          # 금융업은 매출액 계정이 없어 결측
        return pd.DataFrame({'ROE': roe, '영업이익/자산': opa, '영업이익률': margin})

    def eligible(self, t, universe):
        return pd.Index(universe)

    # t일 점수: 업종 내 순위 평균(있는 지표만) → 전체 0~1 백분위 순위
    def score(self, t, universe):
        raw = self.raw(t, universe); g = self.groups(raw.index)
        ranks = pd.concat([raw[m].round(12).groupby(g).rank(pct=True) for m in self.METRICS], axis=1)
        return _rank(ranks.mean(axis=1, skipna=True).fillna(0.5))

    def top(self, t, universe, n=50, mcap=None):
        return _top(self.score(t, universe), n, mcap)

    def __repr__(self):
        return f'QualitySignal(수익성: {"·".join(self.METRICS)}, 업종 내 순위, 결산 {self.fresh}일 이내)'


class ValueSignal:
    """가치: 자본총계 / t-1 시가총액. 자료 없음 → 중앙값, 자본잠식 → 최하위."""

    def __init__(self, equity, mcap, fresh=460):
        self.equity, self.fresh = equity, fresh
        self.cap1 = mcap.shift(1)                                # t-1 시가총액
        self.days = mcap.index

    def book(self, t, codes):
        """t-1까지 공시된 최신 자본총계 (결산일이 fresh일 이내)."""
        p = self.days[self.days.get_loc(t) - 1]
        x = self.equity[(self.equity.avail <= p) & (self.equity.end >= p - pd.Timedelta(days=self.fresh))]
        return x.drop_duplicates('code', keep='last').set_index('code')['v'].reindex(codes)

    def raw(self, t, universe):
        """B/M 원값. 순위를 매길 종목 집합 universe 안에서 결측·자본잠식을 처리한다."""
        b = self.book(t, universe); m = self.cap1.loc[t, universe]
        v = (b / m).where(b > 0).round(12)
        return v.fillna(v.median()).where(~(b <= 0), v.min() - 1)

    def eligible(self, t, universe):
        return pd.Index(universe)

    def score(self, t, universe):
        return _rank(self.raw(t, universe))

    def top(self, t, universe, n=50, mcap=None):
        return _top(self.score(t, universe), n, mcap)

    def __repr__(self):
        return f'ValueSignal(자본총계/시총, 결산 {self.fresh}일 이내)'


# ── 세 신호를 한 번에 주는 창구 ─────────────────────────────────
class FactorSignals:
    """데이터를 한 번 읽어 세 팩터 점수와 결합 점수를 준다.

    sig = FactorSignals()
    sig.scores(t)               # 날짜 t의 종목별 모멘텀·저변동성·퀄리티·결합(+가치 참고) 점수 (같은 종목 집합)
    sig.top(t, '저변동성', 50)   # 팩터별 상위 n종목 (각 팩터만 볼 때의 종목 집합)
    sig.top(t, '결합', 50)
    """
    FACTORS = ('모멘텀', '저변동성', '퀄리티')       # 결합에 들어가는 팩터
    EXTRA = ('가치',)                             # 참고로만 계산

    def __init__(self, data_dir=DATA, dart_path=DART, min_cap=1e11, lookback=63, skip=21, vol_window=60, fresh=460, exclude_halt=True):
        self.ret, self.mcap, self.trd, self.mkt, self.name = load_data(data_dir)
        self.min_cap = min_cap
        self.cap1 = self.mcap.shift(1)
        self.days = self.ret.index
        self.mom = MomentumSignal(self.ret, lookback, skip)
        # 저변동성도 모멘텀과 같은 상장 기간을 요구해 세 팩터의 종목 집합을 맞춘다
        self.lowvol = LowVolSignal(self.ret, vol_window, min_age=self.mom.min_age, trading_value=self.trd, exclude_halt=exclude_halt)
        self.quality = QualitySignal(load_dart(dart_path), load_industry(data_dir), self.days, fresh)
        self.value = ValueSignal(load_equity(data_dir), self.mcap, fresh)
        self.signals = {'모멘텀': self.mom, '저변동성': self.lowvol, '퀄리티': self.quality, '가치': self.value}

    def universe(self, t):
        return kospi_universe(t, self.mcap, self.trd, self.mkt, self.name, self.min_cap)

    def common(self, t):
        """세 팩터를 함께 순위 매길 종목 집합: 유니버스 중 모멘텀·저변동성 신호가 모두 있는 종목."""
        need = self.lowvol.min_age  # 모멘텀·저변동성 중 더 긴 상장 기간 (기본 85거래일)
        if self.days.get_loc(t) < need:
            raise ValueError(f'{t.date()}은 데이터가 부족합니다. {self.days[need].date()}부터 가능합니다.')
        u = self.universe(t)
        return self.mom.eligible(t, u).intersection(self.lowvol.eligible(t, u), sort=False)

    def scores(self, t):
        """같은 종목 집합에서 매긴 팩터별 백분위 순위와 결합 점수(모멘텀·저변동성·퀄리티 순위의 평균). 가치는 참고 열."""
        c = self.common(t)
        s = pd.DataFrame({f: self.signals[f].score(t, c) for f in (*self.FACTORS, *self.EXTRA)})
        s['결합'] = s[list(self.FACTORS)].mean(axis=1)
        s['시가총액'] = self.cap1.loc[t, s.index]
        return s

    def score(self, t, factor):
        """팩터 하나의 점수 (0~1 백분위 순위). 세 팩터 모두 같은 종목 집합 common(t)에서 매긴다.
        factor='결합'이면 scores(t)['결합']."""
        if factor == '결합':
            return self.scores(t)['결합']
        return self.signals[factor].score(t, self.common(t))

    def top(self, t, factor, n=50):
        return _top(self.score(t, factor), n, self.cap1.loc[t])

    # ── 팩터별 상위 n 후보군과 최종 포트폴리오 ──────────────────
    def candidates(self, t, n=50):
        """팩터별 상위 n(같은 종목 집합 common 기준)의 합집합. 세 팩터 점수·결합 점수와 어느 상위 n에 들었는지 표시.
        반환: 종목 x [모멘텀, 저변동성, 퀄리티, 결합, 시가총액, in_모멘텀, in_저변동성, in_퀄리티, 소속수]"""
        if getattr(self, '_cand_key', None) != (t, n):
            s = self.scores(t); cap = s['시가총액']
            top = {f: _top(s[f], n, cap) for f in self.FACTORS}
            u = pd.Index(sorted(set().union(*map(set, top.values()))))
            c = s.loc[u, [*self.FACTORS, '결합', '시가총액']].copy()
            for f in self.FACTORS:
                c[f'in_{f}'] = c.index.isin(top[f])
            c['소속수'] = c[[f'in_{f}' for f in self.FACTORS]].sum(axis=1)
            self._cand_key, self._cand = (t, n), c
        return self._cand

    def weights(self, t, method='혼합', n=50, k=30):
        """최종 포트폴리오 비중(합 1, 종목코드 → 비중).
        '혼합'      : 팩터별 상위 n을 1/3씩 바구니로, 바구니 안 동일가중. 겹치면 비중을 더한다.
        '합집합'    : 후보군 전체 동일가중.
        '결합상위'  : 후보군 안 결합 점수 상위 k 동일가중 (그림 1은 k=5).
        '통합'      : 후보군 없이 전체 결합 점수 상위 20% 동일가중."""
        if method == '통합':
            s = self.scores(t); pick = _top(s['결합'], int(len(s) * .2), s['시가총액'])
            return pd.Series(1 / len(pick), index=pick)
        c = self.candidates(t, n)
        if method == '혼합':
            w = sum(c[f'in_{f}'].astype(float) / c[f'in_{f}'].sum() for f in self.FACTORS) / len(self.FACTORS)
            return w[w > 0]
        if method == '합집합':
            return pd.Series(1 / len(c), index=c.index)
        if method == '결합상위':
            pick = _top(c['결합'], k, c['시가총액'])
            return pd.Series(1 / len(pick), index=pick)
        raise ValueError(f'method: 혼합·합집합·결합상위·통합 중 하나 ({method})')

    def latest(self):
        return self.days[-1]


if __name__ == '__main__':
    sig = FactorSignals()
    t = sig.latest()
    print(sig.mom, sig.lowvol, sig.quality, sep='\n')
    S = sig.scores(t)
    print(f'{t.date()} 유니버스 {len(sig.universe(t))}종목 → 세 팩터 공통 {len(S)}종목')
    for f in (*FactorSignals.FACTORS, '결합'):
        top = sig.top(t, f, 10)
        print(f'\n[{f}] 상위 10:', ', '.join(f'{sig.name.get(c, c)}({sig.score(t, f)[c]:.3f})' for c in top))
