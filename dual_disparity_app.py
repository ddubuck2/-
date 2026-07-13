# -*- coding: utf-8 -*-
"""
장중 실시간 듀얼 이격도 진단기 (개선판)
- 5-20 / 20-50 이평선 이격도 기반 매수 타이밍 진단 (코스피 + 삼성전자)
개선 사항:
  1) 한국시간(KST) 기준 처리 — 해외 서버 배포 시 날짜 어긋남 방지
  2) 거래일·장중 여부 체크 — 주말/휴장일에 가짜 행이 추가돼 이평선이 왜곡되는 버그 수정
  3) 실시간가 API를 네이버 polling API로 통일 + 실패 시 전일 종가 폴백
  4) 과거 데이터 10분 캐싱(st.cache_data) — 새로고침 속도 개선
  5) 골든/데드크로스 감지 (5-20, 20-50)
  6) 과거 매수신호 발생 지점을 차트에 마커로 표시 (간이 검증용)
  7) 이격도 서브차트 + 기준 밴드 시각화
  8) 진단 임계값을 사이드바에서 조정 가능
  9) 자동 새로고침 (streamlit-autorefresh 설치 시)
필요 패키지: streamlit, finance-datareader, plotly, requests
선택 패키지: streamlit-autorefresh  (pip install streamlit-autorefresh)
"""

import streamlit as st
import FinanceDataReader as fdr
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo
import requests

KST = ZoneInfo("Asia/Seoul")

# ──────────────────────────────────────────────
# 0. 기본 설정
# ──────────────────────────────────────────────
st.set_page_config(page_title="장중 실시간 듀얼 이격도 진단기", layout="wide")
st.title("⚡ 실시간 5-20 / 20-50 듀얼 이격도 진단 시스템")
st.caption("정규장 중에는 실시간 현재가를 반영해 이평선·이격도를 재계산합니다. (한국시간 기준)")

# 진단 대상 자산 목록 — 종목을 추가하고 싶으면 여기만 수정하면 됨
ASSETS = [
    {"name": "코스피",   "icon": "🏛️", "symbol": "KS11",   "rt_kind": "index", "rt_code": "KOSPI",  "unit": "pt"},
    {"name": "삼성전자", "icon": "📱", "symbol": "005930", "rt_kind": "stock", "rt_code": "005930", "unit": "원"},
]

# ──────────────────────────────────────────────
# 1. 사이드바 — 진단 기준 및 새로고침 설정
# ──────────────────────────────────────────────
with st.sidebar:
    st.header("⚙️ 진단 기준 설정")
    short_hot = st.slider("단기(5-20) 과열 기준 %", 101.0, 106.0, 103.0, 0.1)
    mid_hot = st.slider("중기(20-50) 과열 기준 %", 101.0, 107.0, 103.5, 0.1)
    st.caption("이격도 100% 이상 ~ 과열 기준 이하 구간을 '적정(눌림목)'으로 판정합니다.")

    st.divider()
    st.header("🔄 새로고침")
    auto_refresh = st.toggle("자동 새로고침 사용", value=False)
    refresh_sec = st.number_input("갱신 주기(초)", min_value=10, max_value=300, value=30, step=10)

# 자동 새로고침 (선택 패키지 — 없으면 수동 버튼만 사용)
if auto_refresh:
    try:
        from streamlit_autorefresh import st_autorefresh
        st_autorefresh(interval=int(refresh_sec) * 1000, key="rt_refresh")
    except ImportError:
        st.sidebar.warning("`pip install streamlit-autorefresh` 설치 시 자동 갱신이 활성화됩니다.")

if st.button("🔄 실시간 현재가 즉시 갱신"):
    st.cache_data.clear()  # 캐시도 함께 비워 완전 갱신
    st.rerun()

st.divider()


# ──────────────────────────────────────────────
# 2. 시간 유틸 — KST 기준 거래일/장중 판별
# ──────────────────────────────────────────────
def now_kst() -> datetime:
    return datetime.now(KST)


def is_weekday(dt: datetime) -> bool:
    return dt.weekday() < 5  # 월~금


def market_session(dt: datetime) -> str:
    """'pre'(개장 전) / 'open'(정규장) / 'closed'(장 마감 후) / 'holiday'(주말)"""
    if not is_weekday(dt):
        return "holiday"
    t = dt.time()
    if t < dtime(9, 0):
        return "pre"
    if t <= dtime(15, 30):
        return "open"
    return "closed"


# ──────────────────────────────────────────────
# 3. 실시간 현재가 (네이버 polling API로 통일)
#    ※ 비공식 API이므로 실패 시 None 반환 → 전일 종가로 폴백
# ──────────────────────────────────────────────
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
}


def get_realtime_price(rt_kind: str, rt_code: str):
    """지수/종목 모두 동일한 응답 구조(datas[0].closePrice)를 쓰는 polling API 사용"""
    url = f"https://polling.finance.naver.com/api/realtime/domestic/{rt_kind}/{rt_code}"
    try:
        res = requests.get(url, headers=HEADERS, timeout=3)
        res.raise_for_status()
        price_str = res.json()["datas"][0]["closePrice"]
        price = float(str(price_str).replace(",", ""))
        return price if price > 0 else None
    except Exception as e:
        print(f"[실시간 수집 실패] {rt_kind}/{rt_code}: {e}")
        return None


# ──────────────────────────────────────────────
# 4. 과거 데이터 (10분 캐시) + 실시간가 병합
# ──────────────────────────────────────────────
@st.cache_data(ttl=600, show_spinner=False)
def load_history(symbol: str, start: str) -> pd.DataFrame:
    df = fdr.DataReader(symbol, start)
    return df[["Close"]].copy()


def build_processed(asset: dict):
    """과거 종가 + (거래일이면) 실시간가 반영 → 이평선/이격도/크로스 계산"""
    now = now_kst()
    session = market_session(now)

    # 50일선 계산에 충분하도록 약 400일 전부터 조회
    start = (now - timedelta(days=400)).strftime("%Y-%m-%d")
    df = load_history(asset["symbol"], start)

    now_price = None
    # ★ 핵심 수정: 거래일(정규장 또는 마감 직후)에만 오늘 행을 반영.
    #   주말/개장 전에 오늘 행을 추가하면 5일선·이격도가 왜곡됨.
    if session in ("open", "closed"):
        now_price = get_realtime_price(asset["rt_kind"], asset["rt_code"])
        if now_price:
            today = pd.Timestamp(now.date())
            if today in df.index.normalize():
                df.loc[df.index.normalize() == today, "Close"] = now_price
            else:
                df = pd.concat([df, pd.DataFrame({"Close": [now_price]}, index=[today])])

    # 이동평균선
    df["5일선"] = df["Close"].rolling(5).mean()
    df["20일선"] = df["Close"].rolling(20).mean()
    df["50일선"] = df["Close"].rolling(50).mean()

    # 이격도 (%)
    df["이격도_5_20"] = df["5일선"] / df["20일선"] * 100
    df["이격도_20_50"] = df["20일선"] / df["50일선"] * 100
    # 참고용: 종가/20일선 이격도 (고전적 눌림목 판단 보조)
    df["이격도_P_20"] = df["Close"] / df["20일선"] * 100

    # 과거 매수신호 (현재 임계값 기준) — 차트 마커용
    df["매수신호"] = (
        df["이격도_5_20"].between(100.0, short_hot)
        & (df["이격도_20_50"] >= 100.0)
    )

    return df, now_price, session


def detect_cross(df: pd.DataFrame, fast: str, slow: str, lookback: int = 5):
    """최근 lookback 거래일 내 골든/데드크로스 발생 여부"""
    diff = (df[fast] - df[slow]).dropna()
    if len(diff) < lookback + 1:
        return None, None
    recent = diff.iloc[-(lookback + 1):]
    for i in range(1, len(recent)):
        prev, cur = recent.iloc[i - 1], recent.iloc[i]
        if prev <= 0 < cur:
            return "golden", recent.index[i]
        if prev >= 0 > cur:
            return "dead", recent.index[i]
    return None, None


# ──────────────────────────────────────────────
# 5. 데이터 로드
# ──────────────────────────────────────────────
try:
    with st.spinner("최신 데이터를 불러와 연산하는 중입니다..."):
        results = {}
        for a in ASSETS:
            df, now_price, session = build_processed(a)
            results[a["name"]] = {"asset": a, "df": df, "now_price": now_price, "session": session}
except Exception as e:
    st.error(f"데이터를 처리하는 중 오류가 발생했습니다: {e}")
    st.stop()

session_label = {"open": "🟢 정규장 진행 중 (실시간가 반영)",
                 "closed": "🌙 장 마감 (당일 종가 반영)",
                 "pre": "🌅 개장 전 (전일 종가 기준)",
                 "holiday": "📅 휴장일 (직전 거래일 종가 기준)"}
any_session = next(iter(results.values()))["session"]
st.subheader(f"📊 핵심 지표 현황 — {now_kst().strftime('%m/%d %H:%M:%S')} KST · {session_label[any_session]}")

# ──────────────────────────────────────────────
# 6. 상단 현황판
# ──────────────────────────────────────────────
for name, r in results.items():
    a, df = r["asset"], r["df"]
    today = df.iloc[-1]
    prev = df.iloc[-2]
    price = r["now_price"] if r["now_price"] else today["Close"]
    delta = price - prev["Close"]
    delta_pct = delta / prev["Close"] * 100

    c1, c2, c3, c4 = st.columns(4)
    price_fmt = f"{price:,.2f}" if a["unit"] == "pt" else f"{price:,.0f}{a['unit']}"
    with c1:
        st.metric(f"{a['icon']} {name} 현재가", price_fmt, f"{delta:+,.2f} ({delta_pct:+.2f}%)")
    with c2:
        st.metric(f"단기이격 (5-20)", f"{today['이격도_5_20']:.2f}%",
                  f"{today['이격도_5_20'] - prev['이격도_5_20']:+.2f}%p")
    with c3:
        st.metric(f"중기이격 (20-50)", f"{today['이격도_20_50']:.2f}%",
                  f"{today['이격도_20_50'] - prev['이격도_20_50']:+.2f}%p")
    with c4:
        st.metric(f"종가/20일선", f"{today['이격도_P_20']:.2f}%",
                  f"{today['이격도_P_20'] - prev['이격도_P_20']:+.2f}%p")

st.divider()

# ──────────────────────────────────────────────
# 7. 종합 진단
# ──────────────────────────────────────────────
st.subheader("🚨 현재가 기준 매수 타이밍 및 추세 진단")


def eval_text(i520: float, i2050: float) -> str:
    txt = ""
    if 100.0 <= i520 <= short_hot:
        txt += "🔸 **단기(5-20):** 🟢 [적정] 강세장 속 눌림목 구간\n\n"
    elif i520 > short_hot:
        txt += "🔸 **단기(5-20):** 🟡 [과열] 단기 급등 구간 (추격 금지)\n\n"
    else:
        txt += "🔸 **단기(5-20):** 🔴 [추세이탈] 5일선이 20일선 아래 (단기 하락세)\n\n"

    if 100.0 <= i2050 <= mid_hot:
        txt += "🔸 **중기(20-50):** 🔵 [정배열 안정] 중기 추세가 지지 중"
    elif i2050 > mid_hot:
        txt += "🔸 **중기(20-50):** ⚠️ [중기 과열] 중기적으로도 많이 올라온 자리"
    else:
        txt += "🔸 **중기(20-50):** 📉 [역배열 위험] 20일선이 50일선 아래로 꺾임 (주의)"
    return txt


def is_ok(i520, i2050):
    return (100.0 <= i520 <= short_hot) and (i2050 >= 100.0)


vals = {}
for name, r in results.items():
    t = r["df"].iloc[-1]
    vals[name] = (t["이격도_5_20"], t["이격도_20_50"])

all_ok = all(is_ok(*v) for v in vals.values())
any_hot = any(v[0] > short_hot for v in vals.values())
any_break = any(v[0] < 100.0 for v in vals.values())

if all_ok:
    st.success("🔥 **[강력 공통 매수 신호]** 코스피와 삼성전자 모두 단기 눌림목 안착 + 중기 정배열 지지 상태입니다. "
               "설정하신 기준상 매수 적기입니다. (분할 매수 권장)")
elif any_hot:
    st.warning("⚠️ **[관망: 단기 과열]** 5일선이 20일선 위로 크게 벌어져 있습니다. 추격 매수보다 단기 숨고르기를 기다리세요.")
elif any_break:
    st.error("📉 **[관망: 단기 추세 이탈]** 5일선이 20일선 아래로 꺾였습니다. 바닥 확인(재차 골든크로스) 후 진입하세요.")
else:
    st.info("📊 **[보통]** 지수·종목 간 숨고르기 장세입니다.")

# 크로스 알림
cross_msgs = []
for name, r in results.items():
    for fast, slow, label in [("5일선", "20일선", "5-20"), ("20일선", "50일선", "20-50")]:
        kind, when = detect_cross(r["df"], fast, slow)
        if kind == "golden":
            cross_msgs.append(f"✨ **{name} {label} 골든크로스** 발생 ({when.strftime('%m/%d')}) — 상승 전환 신호")
        elif kind == "dead":
            cross_msgs.append(f"💀 **{name} {label} 데드크로스** 발생 ({when.strftime('%m/%d')}) — 하락 전환 주의")
if cross_msgs:
    st.markdown("#### 🔔 최근 5거래일 내 이평선 교차")
    for m in cross_msgs:
        st.markdown(m)

# 자산별 상세
st.markdown("#### 🔍 자산별 단기·중기 이격 상태 상세")
cols = st.columns(len(results))
for col, (name, r) in zip(cols, results.items()):
    a = r["asset"]
    i520, i2050 = vals[name]
    with col:
        st.info(f"{a['icon']} **{name} 현황**\n\n{eval_text(i520, i2050)}\n\n"
                f"*(5-20: {i520:.2f}% / 20-50: {i2050:.2f}%)*")

st.divider()

# ──────────────────────────────────────────────
# 8. 차트 — 가격+이평선(상단) / 이격도(하단), 과거 매수신호 마커
# ──────────────────────────────────────────────
st.subheader("📈 이평선 + 이격도 차트 (▲ = 과거 매수신호 구간)")
tabs = st.tabs([f"{r['asset']['icon']} {name}" for name, r in results.items()])

for tab, (name, r) in zip(tabs, results.items()):
    df = r["df"].dropna(subset=["20일선"])  # 초기 결측 구간 제거
    with tab:
        fig = make_subplots(rows=2, cols=1, shared_xaxes=True,
                            row_heights=[0.65, 0.35], vertical_spacing=0.06,
                            subplot_titles=("가격 · 이동평균선", "이격도 (%)"))

        # 상단: 가격 + 이평선
        fig.add_trace(go.Scatter(x=df.index, y=df["Close"], name="현재가(종가)",
                                 line=dict(color="#1f77b4", width=2.5)), row=1, col=1)
        fig.add_trace(go.Scatter(x=df.index, y=df["5일선"], name="5일선",
                                 line=dict(color="#e31a1c", width=1.2)), row=1, col=1)
        fig.add_trace(go.Scatter(x=df.index, y=df["20일선"], name="20일선",
                                 line=dict(color="#33a02c", width=1.5)), row=1, col=1)
        fig.add_trace(go.Scatter(x=df.index, y=df["50일선"], name="50일선",
                                 line=dict(color="#ff7f00", width=1.5)), row=1, col=1)

        # 과거 매수신호 마커
        sig = df[df["매수신호"]]
        if not sig.empty:
            fig.add_trace(go.Scatter(x=sig.index, y=sig["Close"] * 0.995,
                                     mode="markers", name="매수신호(과거)",
                                     marker=dict(symbol="triangle-up", size=8, color="#2ca02c"),
                                     hovertemplate="매수신호<br>%{x|%Y-%m-%d}<br>%{y:,.0f}<extra></extra>"),
                          row=1, col=1)

        # 하단: 이격도 + 기준선
        fig.add_trace(go.Scatter(x=df.index, y=df["이격도_5_20"], name="이격도 5-20",
                                 line=dict(color="#9467bd", width=1.6)), row=2, col=1)
        fig.add_trace(go.Scatter(x=df.index, y=df["이격도_20_50"], name="이격도 20-50",
                                 line=dict(color="#8c564b", width=1.6)), row=2, col=1)
        fig.add_hline(y=100.0, line=dict(color="gray", dash="dot"), row=2, col=1)
        fig.add_hline(y=short_hot, line=dict(color="#e0a800", dash="dash"),
                      annotation_text=f"단기 과열 {short_hot}%", row=2, col=1)

        fig.update_layout(hovermode="x unified", height=650,
                          legend=dict(orientation="h", y=1.06),
                          margin=dict(l=20, r=20, t=50, b=20))
        st.plotly_chart(fig, use_container_width=True)

st.caption("※ 본 도구는 개인 참고용 보조지표이며 투자 판단의 책임은 본인에게 있습니다. "
           "네이버 실시간 API는 비공식이므로 수집 실패 시 직전 거래일 종가로 표시됩니다.")
