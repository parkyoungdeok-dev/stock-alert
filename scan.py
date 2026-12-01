import FinanceDataReader as fdr
import pandas as pd
import holidays
import requests
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import warnings
warnings.filterwarnings('ignore')

# GitHub Secrets에서 토큰 자동 불러오기
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# 한국 표준시(KST) 기준 날짜 설정
KST = timezone(timedelta(hours=9))
now_kst = datetime.now(KST)
end_date = now_kst.strftime('%Y-%m-%d')
start_date = (now_kst - timedelta(days=230)).strftime('%Y-%m-%d')

curr_year = now_kst.year
kr_holidays = holidays.KR(years=[curr_year, curr_year + 1])

# ==============================================================================
# [기능 추가 1] 한국 증시 휴장일(주말·법정공휴일·근로자의 날·연말 휴장) 실행 스킵
# ==============================================================================
def is_krx_holiday(dt):
    is_weekend = dt.weekday() >= 5
    is_holiday = dt.date() in kr_holidays
    is_labor_day = (dt.month == 5 and dt.day == 1)
    is_year_end = (dt.month == 12 and dt.day == 31)
    return is_weekend or is_holiday or is_labor_day or is_year_end

if is_krx_holiday(now_kst):
    print(f"[{end_date}] 오늘은 한국 증시 휴장일이므로 스캔 및 알림을 건너뜁니다.")
    sys.exit(0)

# ==============================================================================
# [기능 추가 2] KRX 통합 호가단위(틱 사이즈) 자동 보정 함수 (반올림)
# ==============================================================================
def round_to_krx_tick(price):
    if price <= 0:
        return 0
    if price < 2000:
        tick = 1
    elif price < 5000:
        tick = 5
    elif price < 20000:
        tick = 10
    elif price < 50000:
        tick = 50
    elif price < 200000:
        tick = 100
    elif price < 500000:
        tick = 500
    else:
        tick = 1000
    return int(round(price / tick) * tick)

# ==============================================================================
# 1. KOSPI 120일 이동평균선 자동 판별 및 시장 모드 결정
# ==============================================================================
kospi_df = fdr.DataReader('KS11', start_date, end_date)
kospi_df['MA120'] = kospi_df['Close'].rolling(window=120).mean()

latest_kospi_close = kospi_df['Close'].iloc[-1]
latest_kospi_ma120 = kospi_df['MA120'].iloc[-1]
is_bull_market = latest_kospi_close > latest_kospi_ma120

if is_bull_market:
    MARKET_MODE = "🔥 강세장 모드 (KOSPI 120선 위) → 1종목 집중 (50:50)"
    W1, W2 = 0.50, 0.50
else:
    MARKET_MODE = "🛡️ 방어장 모드 (KOSPI 120선 아래) → 2종목 분할 (30:70)"
    W1, W2 = 0.30, 0.70

def add_trading_days(start_dt, n_days):
    curr_dt = pd.to_datetime(start_dt)
    added = 0
    while added < n_days:
        curr_dt += timedelta(days=1)
        if not is_krx_holiday(curr_dt):
            added += 1
    return curr_dt.strftime('%Y-%m-%d')

# ==============================================================================
# 2. 전종목 스캔 및 타점 자동 산출
# ==============================================================================
df_krx = fdr.StockListing('KRX')
df_krx = df_krx[df_krx['Code'].str.endswith('0')][['Code', 'Name']]
name_map = dict(zip(df_krx['Code'], df_krx['Name']))
codes = df_krx['Code'].tolist()

def scan_stock(code):
    try:
        df = fdr.DataReader(code, start_date, end_date)
        if len(df) < 125:
            return None

        df['Prev_Close'] = df['Close'].shift(1)
        df['Prev_Volume'] = df['Volume'].shift(1)
        df['Trading_Value'] = df['Close'] * df['Volume']
        df['Pct_Change'] = (df['Close'] - df['Prev_Close']) / df['Prev_Close']
        df['Ichi_120'] = (df['High'].rolling(window=120).max() + df['Low'].rolling(window=120).min()) / 2
        df['Prev_Ichi_120'] = df['Ichi_120'].shift(1)
        df['High_60'] = df['High'].rolling(window=60).max()
        df['Highest_9'] = df['High'].rolling(window=9).max()
        df['Lowest_9'] = df['Low'].rolling(window=9).min()
        df['CL'] = df['Highest_9'] - df['Lowest_9']

        recent_df = df.iloc[-15:]
        cond = (
            (recent_df['Trading_Value'] >= 100_000_000_000) &
            (recent_df['Volume'] > recent_df['Prev_Volume']) &
            (recent_df['Ichi_120'] > recent_df['Prev_Ichi_120']) &
            (recent_df['Close'] > recent_df['Ichi_120']) &
            (recent_df['Close'] > recent_df['Open']) &
            (recent_df['Pct_Change'] >= 0.295) &
            (recent_df['High'] >= recent_df['High_60'])
        )
        matched = recent_df[cond]
        if matched.empty:
            return None

        results = []
        latest_date = df.index[-1]

        for sig_date, sig_row in matched.iterrows():
            sig_idx = df.index.get_loc(sig_date)
            sig_vol = int(sig_row['Volume'])
            max_allow_vol = int(sig_vol * 0.50)

            post_sig = df.iloc[sig_idx + 1 : min(sig_idx + 10, len(df))]

            if post_sig.empty:
                results.append({
                    '정렬순위': 2,
                    '상태': '★오늘_신규상한가',
                    '종목코드': code,
                    '종목명': name_map.get(code, code),
                    '기준봉': sig_date.strftime('%Y-%m-%d'),
                    '현재가': int(df.iloc[-1]['Close']),
                    '기준고점': '-',
                    f'1차_{int(W1*100)}%(0.618)': '-',
                    f'2차_{int(W2*100)}%(0.764)': '-',
                    '목표익절(0.382)': '-',
                    '매수마감일(9일)': '내일 고점형성 후 산출',
                    '청산예정일(11일)': '-',
                    '매수일_허용거래량': f"{max_allow_vol:,}주 이하"
                })
            else:
                peak_date = post_sig['High'].idxmax()
                peak_row = df.loc[peak_date]
                peak_price = peak_row['High']
                cl_val = peak_row['CL']
                peak_idx = df.index.get_loc(peak_date)
                days_passed = (len(df) - 1) - peak_idx

                if days_passed <= 9 and cl_val > 0:
                    # KRX 호가단위 자동 보정 적용
                    p_sell = round_to_krx_tick(peak_price - cl_val * 0.382)
                    p_buy1 = round_to_krx_tick(peak_price - cl_val * 0.618)
                    p_buy2 = round_to_krx_tick(peak_price - cl_val * 0.764)

                    curr_close = int(df.iloc[-1]['Close'])
                    curr_vol = int(df.iloc[-1]['Volume'])
                    buy_expire_date = add_trading_days(peak_date, 9)

                    after_peak_df = df.iloc[peak_idx + 1:]
                    touched_days = after_peak_df[after_peak_df['Low'] <= p_buy1]

                    if not touched_days.empty:
                        first_buy_date = touched_days.index.min()
                        sell_due_date = f"{add_trading_days(first_buy_date, 10)} (체결기준)"
                    else:
                        next_biz_day = add_trading_days(latest_date, 1)
                        sell_due_date = f"{add_trading_days(next_biz_day, 10)} (미체결·예상)"

                    status = f"대기중(고점후 {days_passed}일)"
                    sort_rank = 3
                    if curr_close <= p_buy1:
                        if curr_vol <= max_allow_vol:
                            status = "🔥매수적격_거래량통과"
                            sort_rank = 1
                        else:
                            status = "⚠️주의_거래량과다"
                            sort_rank = 4

                    results.append({
                        '정렬순위': sort_rank,
                        '상태': status,
                        '종목코드': code,
                        '종목명': name_map.get(code, code),
                        '기준봉': sig_date.strftime('%Y-%m-%d'),
                        '현재가': curr_close,
                        '기준고점': int(peak_price),
                        f'1차_{int(W1*100)}%(0.618)': p_buy1,
                        f'2차_{int(W2*100)}%(0.764)': p_buy2,
                        '목표익절(0.382)': p_sell,
                        '매수마감일(9일)': buy_expire_date,
                        '청산예정일(11일)': sell_due_date,
                        '매수일_허용거래량': f"{max_allow_vol:,}주 이하"
                    })
        return results
    except:
        return None

all_picks = []
with ThreadPoolExecutor(max_workers=30) as executor:
    for res in executor.map(scan_stock, codes):
        if res:
            all_picks.extend(res)

# ==============================================================================
# 3. 텔레그램 전송 실행 (기준고점 및 허용거래량 요약 포함)
# ==============================================================================
def send_telegram_alert(text_msg, file_path=None):
    base_url = "https://" + "api." + "telegram.org/" + "bot" + TELEGRAM_TOKEN
    r1 = requests.post(f"{base_url}/sendMessage", data={"chat_id": TELEGRAM_CHAT_ID, "text": text_msg})
    print("메시지 전송 응답:", r1.status_code, r1.text)
    r1.raise_for_status()
    if file_path and os.path.exists(file_path):
        with open(file_path, "rb") as f:
            r2 = requests.post(f"{base_url}/sendDocument", data={"chat_id": TELEGRAM_CHAT_ID}, files={"document": f})
            r2.raise_for_status()


msg_lines = [
    f"📊 [{end_date}] 상한가 스위칭 스캔 결과",
    f"• KOSPI: {latest_kospi_close:,.2f} (120선: {latest_kospi_ma120:,.2f})",
    f"• 전략: {MARKET_MODE}",
    "-" * 30
]

if all_picks:
    result_df = pd.DataFrame(all_picks)
    result_df = result_df.sort_values(by=['정렬순위', '기준봉'], ascending=[True, False]).drop(columns=['정렬순위'])
    
    col_b1 = f'1차_{int(W1*100)}%(0.618)'
    col_b2 = f'2차_{int(W2*100)}%(0.764)'
    
    for _, row in result_df.iterrows():
        peak_str = f"{row['기준고점']:,}원" if isinstance(row['기준고점'], int) else row['기준고점']
        sell_str = f"{row['목표익절(0.382)']:,}원" if isinstance(row['목표익절(0.382)'], int) else row['목표익절(0.382)']
        b1_str = f"{row[col_b1]:,}원" if isinstance(row[col_b1], int) else row[col_b1]
        b2_str = f"{row[col_b2]:,}원" if isinstance(row[col_b2], int) else row[col_b2]

        msg_lines.append(f"[{row['상태']}] {row['종목명']}({row['종목코드']})")
        msg_lines.append(f"  현재가: {row['현재가']:,}원 | 기준고점: {peak_str}")
        msg_lines.append(f"  1차({int(W1*100)}%): {b1_str} | 2차({int(W2*100)}%): {b2_str}")
