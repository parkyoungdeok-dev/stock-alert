import FinanceDataReader as fdr
import pandas as pd
import holidays
import requests
import html
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import warnings
warnings.filterwarnings('ignore')

# ==============================================================================
# [사용자 설정] 현재 운용할 총 계좌 원금 입력 (수익/손실 반영 시 여기만 수정)
# ==============================================================================
TOTAL_CAPITAL = 70_000_000  # 초기 원금 7,000만 원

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
# 1. KOSPI 120일 이동평균선 판별 및 최종 확정 자금 배분 (항상 총 자금 100% 운용)
#    - 강세장(120선 위): 총 자금 100% · 1종목 집중 (30:70)
#    - 방어장(120선 아래): 총 자금 100% · 2종목 분산 (종목당 50%, 30:70)
# ==============================================================================
kospi_df = fdr.DataReader('KS11', start_date, end_date)
kospi_df['MA120'] = kospi_df['Close'].rolling(window=120).mean()

latest_kospi_close = kospi_df['Close'].iloc[-1]
latest_kospi_ma120 = kospi_df['MA120'].iloc[-1]
is_bull_market = latest_kospi_close > latest_kospi_ma120

if is_bull_market:
    MARKET_MODE = "🔥 강세장 (KOSPI 120선 위) → 총 자금 100% · 1종목 집중 (30:70)"
    MAX_SLOTS = 1
else:
    MARKET_MODE = "🛡️ 방어장 (KOSPI 120선 아래) → 총 자금 100% · 2종목 분산 (종목당 50%, 30:70)"
    MAX_SLOTS = 2

SLOT_CAPITAL = TOTAL_CAPITAL / MAX_SLOTS
INVEST_1ST = SLOT_CAPITAL * 0.30
INVEST_2ND = SLOT_CAPITAL * 0.70

def add_trading_days(start_dt, n_days):
    curr_dt = pd.to_datetime(start_dt)
    added = 0
    while added < n_days:
        curr_dt += timedelta(days=1)
        if not is_krx_holiday(curr_dt):
            added += 1
    return curr_dt.strftime('%Y-%m-%d')

# ==============================================================================
# 2. 전종목 리스트 확보 (서버 지연 대비 폴백 처리 포함)
# ==============================================================================
try:
    df_krx = fdr.StockListing('KRX-DESC')
    if df_krx is None or df_krx.empty:
        df_krx = fdr.StockListing('KRX')
except Exception:
    df_krx = fdr.StockListing('KRX')

df_krx = df_krx[df_krx['Code'].astype(str).str.endswith('0')][['Code', 'Name']]
name_map = dict(zip(df_krx['Code'], df_krx['Name']))
codes = df_krx['Code'].tolist()

# ==============================================================================
# 3. 전종목 스캔 및 동적 익절(0.382 -> 0.618)·만기 리셋 추적
# ==============================================================================
def scan_stock(code):
    try:
        df = fdr.DataReader(code, start_date, end_date)
        if df is None or len(df) < 125:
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

        recent_df = df.iloc[-25:]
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
            first_buy_idx = None

            while curr_idx < len(df) and (curr_idx - p_idx) <= 9:
                row = df.iloc[curr_idx]
                if row['Open'] <= 0 or row['Low'] <= 0:
                    curr_idx += 1
                    continue

                cl_tmp = df.iloc[p_idx]['CL']
                if cl_tmp <= 0:
                    break
                b1_tmp = round_to_krx_tick(peak_price - cl_tmp * 0.618)

                if row['Open'] <= b1_tmp:
                    first_buy_idx = curr_idx
                    break
                elif row['High'] > peak_price:
                    peak_price = row['High']
                    p_idx = curr_idx
                elif row['Low'] <= b1_tmp:
                    first_buy_idx = curr_idx
                    break
                curr_idx += 1

            peak_date = df.index[p_idx]
            peak_row = df.iloc[p_idx]
            cl_val = peak_row['CL']
            days_passed = (len(df) - 1) - p_idx

            if cl_val <= 0:
                continue

            p_sell_382 = round_to_krx_tick(peak_price - cl_val * 0.382)
            p_buy1     = round_to_krx_tick(peak_price - cl_val * 0.618)
            p_buy2     = round_to_krx_tick(peak_price - cl_val * 0.764)

            if p_buy1 <= 0 or p_buy2 <= 0:
                continue

            qty1 = int(INVEST_1ST // p_buy1)
            qty2 = int(INVEST_2ND // p_buy2)
            curr_close = int(df.iloc[-1]['Close'])
            buy_expire_date = add_trading_days(peak_date, 9)

            # 케이스 A: 이미 1차 매수(0.618)가 체결된 종목의 이후 상태 추적
            if first_buy_idx is not None:
                first_buy_date = df.index[first_buy_idx]
                second_buy_idx = None
                already_exited = False

                for chk_i in range(first_buy_idx, len(df)):
                    r_chk = df.iloc[chk_i]
                    if r_chk['Open'] <= 0 or r_chk['Low'] <= 0:
                        continue

                    just_bought_2nd = False
                    if second_buy_idx is None and r_chk['Low'] <= p_buy2:
                        second_buy_idx = chk_i
                        just_bought_2nd = True

                    target_tp = p_buy1 if second_buy_idx is not None else p_sell_382

                    # 익절 완료 여부 판정 (백테스트 동일 기준)
                    if chk_i == first_buy_idx:
                        if (r_chk['Open'] <= p_buy1 and r_chk['High'] >= target_tp) or (r_chk['Close'] >= target_tp):
                            already_exited = True
                            break
                    elif just_bought_2nd:
                        if r_chk['Close'] >= target_tp:
                            already_exited = True
                            break
                    else:
                        if r_chk['High'] >= target_tp:
                            already_exited = True
                            break

                # 이미 익절 완료된 종목은 알림 제외
                if already_exited:
                    continue

                # 만기 경과 여부 확인 (2차 체결 시 2차일 포함 9일, 미체결 시 1차일 포함 9일)
                base_hold_idx = second_buy_idx if second_buy_idx is not None else first_buy_idx
                held_days = (len(df) - 1) - base_hold_idx
                if held_days >= 9:
                    continue

                if second_buy_idx is not None:
                    second_buy_date = df.index[second_buy_idx]
                    status = f"✅2차체결({second_buy_date.strftime('%m/%d')})→0.618익절전환"
                    sort_rank = 1
                    active_tp_str = f"{p_buy1:,}원 (0.618 하향적용)"
                    sell_due_date = f"{add_trading_days(second_buy_date, 8)} (2차기준 9일만기)"
                else:
                    status = f"✅1차체결({first_buy_date.strftime('%m/%d')})"
                    sort_rank = 2
                    active_tp_str = f"{p_sell_382:,}원 (0.382 / 2차체결시 {p_buy1:,}원)"
                    sell_due_date = f"{add_trading_days(first_buy_date, 8)} (1차기준 9일만기)"

                results.append({
                    '정렬순위': sort_rank,
                    '상태': status,
                    '종목코드': code,
                    '종목명': name_map.get(code, code),
                    '기준봉': sig_date.strftime('%Y-%m-%d'),
                    '기준봉거래대금': sig_row['Trading_Value'],
                    '기준고점날짜': peak_date.strftime('%Y-%m-%d'),
                    '기준고점': int(peak_price),
                    '현재가': curr_close,
                    '1차_30%(0.618)': p_buy1,
                    '1차_수량': qty1,
                    '2차_70%(0.764)': p_buy2,
'2차_수량': qty2,
                    '적용익절가': active_tp_str, '매수마감일(9일)': buy_expire_date, '만기청산일(9일)': sell_due_date
                })

            elif days_passed <= 9:
                next_biz_day = add_trading_days(latest_date, 1)
                sell_due_date = f"{add_trading_days(next_biz_day, 8)} (미체결·예상)"
                active_tp_str = f"{p_sell_382:,}원 (0.382 / 2차체결시 {p_buy1:,}원)"

                if sig_idx == len(df) - 1:
                    status, sort_rank = "★오늘_신규기준봉", 1
                elif curr_close <= p_buy1:
                    status, sort_rank = "🔥타점근접_감시필수", 1
                else:
                    status, sort_rank = f"대기중(고점후 {days_passed}일)", 3

                results.append({
                    '정렬순위': sort_rank, '상태': status, '종목코드': code, '종목명': name_map.get(code, code),
                    '기준봉': sig_date.strftime('%Y-%m-%d'), '기준봉거래대금': sig_row['Trading_Value'],
                    '기준고점날짜': peak_date.strftime('%Y-%m-%d'), '기준고점': int(peak_price), '현재가': curr_close,
                    '1차_30%(0.618)': p_buy1, '1차_수량': qty1, '2차_70%(0.764)': p_buy2, '2차_수량': qty2,
                    '적용익절가': active_tp_str, '매수마감일(9일)': buy_expire_date, '만기청산일(9일)': sell_due_date
                })
        return results
    except Exception:
        return None

all_picks = []
with ThreadPoolExecutor(max_workers=25) as executor:
    for res in executor.map(scan_stock, codes):
        if res: all_picks.extend(res)

def send_telegram_alert(text_msg):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print(text_msg)
        return
    base_url = "https://" + "api." + "telegram.org/" + "bot" + TELEGRAM_TOKEN
    for i in range(0, len(text_msg), 4000):
        chunk = text_msg[i:i+4000]
        r = requests.post(f"{base_url}/sendMessage", data={"chat_id": TELEGRAM_CHAT_ID, "text": chunk, "parse_mode": "HTML"}, timeout=15)
        print("메시지 전송 응답:", r.status_code)
코드를 사용할 때는 주의가 필요합니다.
r.raise_for_status()
msg_lines = [
f"📊 [{end_date}] 상한가 눌림목 스캔 (최종 확정판)",
f"• KOSPI: {latest_kospi_close:,.2f} (120선: {latest_kospi_ma120:,.2f})",
f"• 운용: {html.escape(MARKET_MODE)}",
f"• 종목당 한도: {int(SLOT_CAPITAL):,}원 (1차 {int(INVEST_1ST):,}원 / 2차 {int(INVEST_2ND):,}원)",
"----------------------------------------"
]
if all_picks:
result_df = pd.DataFrame(all_picks).sort_values(by=['정렬순위', '기준고점날짜', '기준봉거래대금'], ascending=[True, False, False])
for _, r in result_df.iterrows():
tv_eok = int(r['기준봉거래대금'] // 100_000_000)
msg_lines.append(
f"{html.escape(str(r['종목명']))} ({r['종목코드']}) | {html.escape(str(r['상태']))}\n"
f"  - 기준봉: {r['기준봉']} ({tv_eok:,}억) | 고점: {r['기준고점']:,}원 ({r['기준고점날짜']})\n"
f"  - 1차(0.618): {r['1차_30%(0.618)']:,}원 ({r['1차_수량']:,}주)\n"
f"  - 2차(0.764): {r['2차_70%(0.764)']:,}원 ({r['2차_수량']:,}주)\n"
f"  - 목표익절: {html.escape(str(r['적용익절가']))}\n"
f"  - 매수마감: {r['매수마감일(9일)']} | 만기청산: {r['만기청산일(9일)']}"
)
else:
msg_lines.append("현재 조건에 해당하는 감시 대상 종목이 없습니다.")
send_telegram_alert("\n".join(msg_lines))
