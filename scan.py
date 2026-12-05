import FinanceDataReader as fdr
import pandas as pd
import holidays, requests, html, os, sys, warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
warnings.filterwarnings('ignore')

# ==============================================================================
# [계좌별 운용 원금 설정] 수익/손실 반영 시 각 계좌 금액만 수정하세요
# ==============================================================================
MIRAE_CAPITAL  = 40_000_000  # 미래에셋 계좌 원금 (4,000만 원)
KIWOOM_CAPITAL = 30_000_000  # 키움증권 계좌 원금 (3,000만 원)

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

KST = timezone(timedelta(hours=9))
now_kst = datetime.now(KST)
end_date = now_kst.strftime('%Y-%m-%d')
start_date = (now_kst - timedelta(days=230)).strftime('%Y-%m-%d')
kr_holidays = holidays.KR(years=[now_kst.year, now_kst.year + 1])

def is_krx_holiday(dt):
    return (dt.weekday() >= 5) or (dt.date() in kr_holidays) or (dt.month == 5 and dt.day == 1) or (dt.month == 12 and dt.day == 31)

if is_krx_holiday(now_kst):
    print(f"[{end_date}] 한국 증시 휴장일이므로 종료합니다.")
    sys.exit(0)

def round_to_krx_tick(price):
    if price <= 0: return 0
    tick = 1 if price < 2000 else 5 if price < 5000 else 10 if price < 20000 else 50 if price < 50000 else 100 if price < 200000 else 500 if price < 500000 else 1000
    return int(round(price / tick) * tick)

kospi_df = fdr.DataReader('KS11', start_date, end_date)
kospi_df['MA120'] = kospi_df['Close'].rolling(window=120).mean()
latest_kospi_close = kospi_df['Close'].iloc[-1]
latest_kospi_ma120 = kospi_df['MA120'].iloc[-1]
is_bull = latest_kospi_close > latest_kospi_ma120

MARKET_MODE = "🔥 강세장 (KOSPI 120선 위) → 1종목 집중 (30:70)" if is_bull else "🛡️ 방어장 (KOSPI 120선 아래) → 2종목 분산 (30:70)"
MAX_SLOTS = 1 if is_bull else 2

# 계좌별 종목당 배정 한도 및 1차(30%) / 2차(70%) 금액 자동 계산
M_SLOT = MIRAE_CAPITAL / MAX_SLOTS
M_1ST, M_2ND = M_SLOT * 0.30, M_SLOT * 0.70

K_SLOT = KIWOOM_CAPITAL / MAX_SLOTS
K_1ST, K_2ND = K_SLOT * 0.30, K_SLOT * 0.70

def add_trading_days(start_dt, n_days):
    curr_dt = pd.to_datetime(start_dt)
    added = 0
    while added < n_days:
        curr_dt += timedelta(days=1)
        if not is_krx_holiday(curr_dt): added += 1
    return curr_dt.strftime('%Y-%m-%d')

try:
    df_krx = fdr.StockListing('KRX-DESC')
    if df_krx is None or df_krx.empty: df_krx = fdr.StockListing('KRX')
except Exception:
    df_krx = fdr.StockListing('KRX')

df_krx = df_krx[df_krx['Code'].astype(str).str.endswith('0')][['Code', 'Name']]
name_map = dict(zip(df_krx['Code'], df_krx['Name']))
codes = df_krx['Code'].tolist()

def scan_stock(code):
    try:
        df = fdr.DataReader(code, start_date, end_date)
        if df is None or len(df) < 125: return None
        df['Prev_Close'] = df['Close'].shift(1)
        df['Prev_Volume'] = df['Volume'].shift(1)
        df['Trading_Value'] = df['Close'] * df['Volume']
        df['Pct_Change'] = (df['Close'] - df['Prev_Close']) / df['Prev_Close']
        df['Ichi_120'] = (df['High'].rolling(window=120).max() + df['Low'].rolling(window=120).min()) / 2
        df['Prev_Ichi_120'] = df['Ichi_120'].shift(1)
        df['High_60'] = df['High'].rolling(window=60).max().shift(1)
        df['CL'] = df['High'].rolling(9).max() - df['Low'].rolling(9).min()

        recent = df.iloc[-25:]
        cond = (
            (recent['Open'] > 0) & (recent['Prev_Close'] > 0) & (recent['Trading_Value'] >= 100_000_000_000) &
            (recent['Volume'] > recent['Prev_Volume']) & (recent['Ichi_120'] > recent['Prev_Ichi_120']) &
            (recent['Close'] > recent['Ichi_120']) & (recent['Close'] > recent['Open']) &
            (recent['Pct_Change'] >= 0.295) & (recent['High'] > recent['High_60'])
        )
        matched = recent[cond]
        if matched.empty: return None

        results, latest_date = [], df.index[-1]
        for sig_date, sig_row in matched.iterrows():
            sig_idx = df.index.get_loc(sig_date)
            p_idx, peak_price, curr_idx, first_buy_idx = sig_idx, sig_row['High'], sig_idx + 1, None
            while curr_idx < len(df) and (curr_idx - p_idx) <= 9:
                row = df.iloc[curr_idx]
                if row['Open'] <= 0 or row['Low'] <= 0: curr_idx += 1; continue
                cl_tmp = df.iloc[p_idx]['CL']
                if cl_tmp <= 0: break
                b1_tmp = round_to_krx_tick(peak_price - cl_tmp * 0.618)
                if row['Open'] <= b1_tmp or row['Low'] <= b1_tmp: first_buy_idx = curr_idx; break
                elif row['High'] > peak_price: peak_price, p_idx = row['High'], curr_idx
                curr_idx += 1

            peak_date, cl_val, days_passed = df.index[p_idx], df.iloc[p_idx]['CL'], (len(df) - 1) - p_idx
            if cl_val <= 0: continue
            p_sell_382 = round_to_krx_tick(peak_price - cl_val * 0.382)
            p_buy1 = round_to_krx_tick(peak_price - cl_val * 0.618)
            p_buy2 = round_to_krx_tick(peak_price - cl_val * 0.764)
            if p_buy1 <= 0 or p_buy2 <= 0: continue

            # 미래에셋 / 키움 각각 주문 주수 계산
            m_q1, m_q2 = int(M_1ST // p_buy1), int(M_2ND // p_buy2)
            k_q1, k_q2 = int(K_1ST // p_buy1), int(K_2ND // p_buy2)

            curr_close, buy_expire = int(df.iloc[-1]['Close']), add_trading_days(peak_date, 9)

            if first_buy_idx is not None:
                first_buy_date = df.index[first_buy_idx]
                second_buy_idx, exited = None, False
                for chk_i in range(first_buy_idx, len(df)):
                    r_chk = df.iloc[chk_i]
                    if r_chk['Open'] <= 0 or r_chk['Low'] <= 0: continue
                    just_2nd = False
                    if second_buy_idx is None and r_chk['Low'] <= p_buy2: second_buy_idx, just_2nd = chk_i, True
                    tp = p_buy1 if second_buy_idx is not None else p_sell_382
                    if chk_i == first_buy_idx and ((r_chk['Open'] <= p_buy1 and r_chk['High'] >= tp) or r_chk['Close'] >= tp): exited = True; break
                    elif just_2nd and r_chk['Close'] >= tp: exited = True; break
                    elif chk_i > first_buy_idx and not just_2nd and r_chk['High'] >= tp: exited = True; break
                if exited: continue
                base_idx = second_buy_idx if second_buy_idx is not None else first_buy_idx
                if (len(df) - 1) - base_idx >= 9: continue

                if second_buy_idx is not None:
                    b2_dt = df.index[second_buy_idx]
                    status, rank = f"✅ 2차체결({b2_dt.strftime('%m/%d')}) → 0.618 익절전환", 1
                    tp_str, due_str = f"{p_buy1:,}원 (0.618 하향적용)", f"{add_trading_days(b2_dt, 8)} (2차기준 9일만기)"
                else:
                    status, rank = f"✅ 1차체결({first_buy_date.strftime('%m/%d')})", 2
                    tp_str, due_str = f"{p_sell_382:,}원 (2차시 {p_buy1:,}원)", f"{add_trading_days(first_buy_date, 8)} (1차기준 9일만기)"
                results.append({'정렬순위': rank, '상태': status, '종목코드': code, '종목명': name_map.get(code, code), '기준봉': sig_date.strftime('%Y-%m-%d'), '거래대금': sig_row['Trading_Value'], '고점일': peak_date.strftime('%Y-%m-%d'), '고점': int(peak_price), '현재가': curr_close, '1차': p_buy1, '2차': p_buy2, 'm_q1': m_q1, 'm_q2': m_q2, 'k_q1': k_q1, 'k_q2': k_q2, '익절': tp_str, '마감': buy_expire, '만기': due_str})

            elif days_passed <= 9:
                due_str = f"{add_trading_days(add_trading_days(latest_date, 1), 8)} (미체결·예상)"
                tp_str = f"{p_sell_382:,}원 (2차시 {p_buy1:,}원)"
                status, rank = ("★ 오늘_신규기준봉", 1) if sig_idx == len(df) - 1 else ("🔥 타점근접_감시필수", 1) if curr_close <= p_buy1 else (f"대기중(고점후 {days_passed}일)", 3)
                results.append({'정렬순위': rank, '상태': status, '종목코드': code, '종목명': name_map.get(code, code), '기준봉': sig_date.strftime('%Y-%m-%d'), '거래대금': sig_row['Trading_Value'], '고점일': peak_date.strftime('%Y-%m-%d'), '고점': int(peak_price), '현재가': curr_close, '1차': p_buy1, '2차': p_buy2, 'm_q1': m_q1, 'm_q2': m_q2, 'k_q1': k_q1, 'k_q2': k_q2, '익절': tp_str, '마감': buy_expire, '만기': due_str})
        return results
    except Exception:
        return None

all_picks = []
with ThreadPoolExecutor(max_workers=25) as ex:
    for res in ex.map(scan_stock, codes):
        if res: all_picks.extend(res)

msg = [
    f"📊 <b>[{end_date}] 상한가 눌림목 스캔</b>",
    f"• KOSPI: {latest_kospi_close:,.2f} (120선: {latest_kospi_ma120:,.2f})",
    f"• 운용: {html.escape(MARKET_MODE)}",
    f"• [미래] 종목당 <b>{int(M_SLOT//10_000):,}만</b> (1차 {int(M_1ST//10_000):,}만 / 2차 {int(M_2ND//10_000):,}만)",
    f"• [키움] 종목당 <b>{int(K_SLOT//10_000):,}만</b> (1차 {int(K_1ST//10_000):,}만 / 2차 {int(K_2ND//10_000):,}만)"
]

if all_picks:
    df_out = pd.DataFrame(all_picks).sort_values(by=['정렬순위', '고점일', '거래대금'], ascending=[True, False, False])
    for _, r in df_out.iterrows():
        msg.append(
            f"\n━━━━━━━━━━━━━━\n"
            f"📌 <b>{html.escape(str(r['종목명']))} ({r['종목코드']})</b>\n"
            f"• 상태: {html.escape(str(r['상태']))}\n"
            f"• 기준봉: {r['기준봉']} ({int(r['거래대금']//100_000_000):,}억) | 고점: {r['고점']:,}원 ({r['고점일']})\n"
            f"• [미래] 1차(<b>{r['1차']:,}원</b>): <b>{r['m_q1']:,}주</b> | 2차(<b>{r['2차']:,}원</b>): <b>{r['m_q2']:,}주</b>\n"
            f"• [키움] 1차(<b>{r['1차']:,}원</b>): <b>{r['k_q1']:,}주</b> | 2차(<b>{r['2차']:,}원</b>): <b>{r['k_q2']:,}주</b>\n"
            f"• 목표 익절: <b>{html.escape(str(r['익절']))}</b> (현재가 {r['현재가']:,}원)\n"
            f"• 매수마감: {r['마감']} | 만기청산: {r['만기']}"
        )
else:
    msg.append("\n━━━━━━━━━━━━━━\n현재 조건에 해당하는 감시 대상 종목이 없습니다.")

final_text = "\n".join(msg)
if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
    print(final_text)
else:
    base_url = "https://" + "api." + "telegram.org/" + "bot" + TELEGRAM_TOKEN
    for i in range(0, len(final_text), 4000):
        r = requests.post(f"{base_url}/sendMessage", data={"chat_id": TELEGRAM_CHAT_ID, "text": final_text[i:i+4000], "parse_mode": "HTML"}, timeout=15)
        print("전송 결과:", r.status_code)
