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

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

KST = timezone(timedelta(hours=9))
now_kst = datetime.now(KST)
end_date = now_kst.strftime('%Y-%m-%d')
start_date = (now_kst - timedelta(days=230)).strftime('%Y-%m-%d')

curr_year = now_kst.year
kr_holidays = holidays.KR(years=[curr_year, curr_year + 1])

def is_krx_holiday(dt):
    is_weekend = dt.weekday() >= 5
    is_holiday = dt.date() in kr_holidays
    is_labor_day = (dt.month == 5 and dt.day == 1)
    is_year_end = (dt.month == 12 and dt.day == 31)
    return is_weekend or is_holiday or is_labor_day or is_year_end

if is_krx_holiday(now_kst):
    print(f"[{end_date}] 오늘은 한국 증시 휴장일이므로 스캔 및 알림을 건너뜁니다.")
    sys.exit(0)

# 한국거래소(KRX) 통합 가격대별 호가 단위(Tick Size) 반영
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

# KOSPI 120일선 시장 상태 판별 (최종 확정 비율 30:70 적용)
kospi_df = fdr.DataReader('KS11', start_date, end_date)
kospi_df['MA120'] = kospi_df['Close'].rolling(window=120).mean()

latest_kospi_close = kospi_df['Close'].iloc[-1]
latest_kospi_ma120 = kospi_df['MA120'].iloc[-1]
is_bull_market = latest_kospi_close > latest_kospi_ma120

if is_bull_market:
    MARKET_MODE = "🔥 강세장 (KOSPI 120선 위) → 1종목 집중 (30:70)"
else:
    MARKET_MODE = "🛡️ 방어장 (KOSPI 120선 아래) → 2종목 분산 (30:70)"

W1, W2 = 0.30, 0.70

# 실제 증권사 영업일(공휴일·주말·휴장일 제외) 기준 N거래일 뒤 날짜 계산
def add_trading_days(start_dt, n_days):
    curr_dt = pd.to_datetime(start_dt)
    added = 0
    while added < n_days:
        curr_dt += timedelta(days=1)
        if not is_krx_holiday(curr_dt):
            added += 1
    return curr_dt.strftime('%Y-%m-%d')

df_krx = fdr.StockListing('KRX-DESC')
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
        df['High_60'] = df['High'].rolling(window=60).max().shift(1)
        df['Highest_9'] = df['High'].rolling(window=9).max()
        df['Lowest_9'] = df['Low'].rolling(window=9).min()
        df['CL'] = df['Highest_9'] - df['Lowest_9']

        # 최근 18거래일 내 발생한 기준봉 탐색 (고점 갱신 기간 포함)
        recent_df = df.iloc[-18:]
        cond = (
            (recent_df['Open'] > 0) &
            (recent_df['Prev_Close'] > 0) &
            (recent_df['Trading_Value'] >= 100_000_000_000) &
            (recent_df['Volume'] > recent_df['Prev_Volume']) &
            (recent_df['Ichi_120'] > recent_df['Prev_Ichi_120']) &
            (recent_df['Close'] > recent_df['Ichi_120']) &
            (recent_df['Close'] > recent_df['Open']) &
            (recent_df['Pct_Change'] >= 0.295) &
            (recent_df['High'] > recent_df['High_60'])
        )
        matched = recent_df[cond]
        if matched.empty:
            return None

        results = []
        latest_date = df.index[-1]

        for sig_date, sig_row in matched.iterrows():
            sig_idx = df.index.get_loc(sig_date)
            
            # 기준봉 당일을 포함하여 고점 갱신 시마다 9거래일 유효기간 연장 추적
            p_idx = sig_idx
            peak_price = sig_row['High']
            curr_idx = sig_idx + 1
            first_buy_date = None

            while curr_idx < len(df) and (curr_idx - p_idx) <= 9:
                row = df.iloc[curr_idx]
                cl_tmp = df.iloc[p_idx]['CL']
                if cl_tmp <= 0:
                    break
                b1_tmp = round_to_krx_tick(peak_price - cl_tmp * 0.618)

                # 고점 경신 전에 이미 1차 매수가(0.618) 도달 시 체결 기록
                if row['Open'] <= b1_tmp:
                    first_buy_date = df.index[curr_idx]
                    break
                elif row['High'] > peak_price:
                    peak_price = row['High']
                    p_idx = curr_idx
                elif row['Low'] <= b1_tmp:
                    first_buy_date = df.index[curr_idx]
                    break
                curr_idx += 1

            peak_date = df.index[p_idx]
            peak_row = df.iloc[p_idx]
            cl_val = peak_row['CL']
            days_passed = (len(df) - 1) - p_idx

            # 최고점 이후 9거래일 이내 유효 종목만 출력
            if days_passed <= 9 and cl_val > 0:
                p_sell = round_to_krx_tick(peak_price - cl_val * 0.382)
                p_buy1 = round_to_krx_tick(peak_price - cl_val * 0.618)
                p_buy2 = round_to_krx_tick(peak_price - cl_val * 0.764)

                curr_close = int(df.iloc[-1]['Close'])
                buy_expire_date = add_trading_days(peak_date, 9)

                # 상태 및 9거래일 만기 청산일 판별
                if sig_idx == len(df) - 1:
                    status = "★오늘_신규기준봉"
                    sort_rank = 1
                    next_biz_day = add_trading_days(latest_date, 1)
                    sell_due_date = f"{add_trading_days(next_biz_day, 8)} (미체결·예상)"
                elif first_buy_date is not None:
                    # 1차 체결일 포함 9거래일째 청산 (체결일 + 8영업일)
                    sell_due_date = f"{add_trading_days(first_buy_date, 8)} (체결확정)"
                    status = f"✅1차체결완료({first_buy_date.strftime('%m/%d')})"
                    sort_rank = 2
                elif curr_close <= p_buy1:
                    status = "🔥타점근접_감시필수"
                    sort_rank = 1
                    next_biz_day = add_trading_days(latest_date, 1)
                    sell_due_date = f"{add_trading_days(next_biz_day, 8)} (미체결·예상)"
                else:
                    status = f"대기중(고점후 {days_passed}일)"
                    sort_rank = 3
                    next_biz_day = add_trading_days(latest_date, 1)
                    sell_due_date = f"{add_trading_days(next_biz_day, 8)} (미체결·예상)"

                results.append({
                    '정렬순위': sort_rank,
                    '상태': status,
                    '종목코드': code,
                    '종목명': name_map.get(code, code),
                    '기준봉날짜': sig_date.strftime('%Y-%m-%d'),
                    '기준고점날짜': peak_date.strftime('%Y-%m-%d'),
                    '기준고점가격': int(peak_price),
                    '현재가': curr_close,
                    '1차매수_30%(0.618)': p_buy1,
                    '2차매수_70%(0.764)': p_buy2,
                    '목표익절(0.382)': p_sell,
                    '매수마감일(9일)': buy_expire_date,
                    '만기청산일(9일)': sell_due_date
                })
        return results
    except Exception:
        return None

all_picks = []
with ThreadPoolExecutor(max_workers=30) as executor:
    for res in executor.map(scan_stock, codes):
        if res:
            all_picks.extend(res)

def send_telegram_alert(text_msg, file_path=None):
    # 토큰에 실수로 들어간 줄바꿈, 따옴표, 'bot' 접두어 자동 제거
    clean_token = TELEGRAM_TOKEN.replace("\n", "").replace("\r", "").replace('"', '').replace("'", "").strip()
    if clean_token.startswith("bot"):
        clean_token = clean_token[3:]
    clean_chat_id = TELEGRAM_CHAT_ID.replace("\n", "").replace("\r", "").replace('"', '').replace("'", "").strip()

    if not clean_token or not clean_chat_id:
        print("텔레그램 토큰 또는 채팅 ID가 설정되지 않아 콘솔 출력만 진행합니다.")
        print(text_msg)
        return

    base_url = f"https://telegram.org{clean_token}"
    r1 = requests.post(f"{base_url}/sendMessage", data={"chat_id": clean_chat_id, "text": text_msg})
    print("메시지 전송 응답:", r1.status_code)
    r1.raise_for_status()
    if file_path and os.path.exists(file_path):
        with open(file_path, "rb") as f:
            r2 = requests.post(f"{base_url}/sendDocument", data={"chat_id": clean_chat_id}, files={"document": f})
            r2.raise_for_status()

msg_lines = [
    f"📊 [{end_date}] 상한가 눌림목 스캔 (거래량무관·9일만기)",
    f"• KOSPI: {latest_kospi_close:,.2f} (120선: {latest_kospi_ma120:,.2f})",
    f"• 운용: {MARKET_MODE}",
    "-" * 32
]

csv_path = f"krx_scan_{end_date}.csv"

if all_picks:
    result_df = pd.DataFrame(all_picks)
    result_df = result_df.sort_values(by=['정렬순위', '기준고점날짜'], ascending=[True, False]).drop(columns=['정렬순위'])
    result_df.to_csv(csv_path, index=False, encoding='utf-8-sig')

    for _, r in result_df.iterrows():
        msg_lines.append(
            f"[{r['상태']}] {r['종목명']}({r['종목코드']})\n"
            f"  ├ 기준봉: {r['기준봉날짜']} | 기준고점: {r['기준고점가격']:,}원 ({r['기준고점날짜']})\n"
            f"  ├ 1차(30%): {r['1차매수_30%(0.618)']:,}원 | 2차(70%): {r['2차매수_70%(0.764)']:,}원\n"
            f"  ├ 목표익절: {r['목표익절(0.382)']:,}원 (현재가: {r['현재가']:,}원)\n"
            f"  └ 매수마감: {r['매수마감일(9일)']} | 만기청산: {r['만기청산일(9일)']}"
        )
    final_msg = "\n".join(msg_lines)
    # 텔레그램 단일 메시지 길이 제한(4096자) 대비 분할 전송
    if len(final_msg) > 4000:
        send_telegram_alert(final_msg[:4000] + "\n...(이하 CSV 참조)", csv_path)
    else:
        send_telegram_alert(final_msg, csv_path)
else:
    msg_lines.append("오늘은 조건에 부합하는 매수 감시 대상 종목이 없습니다.")
    send_telegram_alert("\n".join(msg_lines))
