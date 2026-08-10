# -*- coding: utf-8 -*-
"""
台股波段查詢 — 本機/雲端網頁版
資料源：
  - 即時報價：證交所基本市況報導 API (mis.twse.com.tw)
  - 歷史日線：證交所 STOCK_DAY API (www.twse.com.tw)，用來算 MA5/MA20 與 KD

判斷邏輯：
  趨勢濾網：MA5 > MA20 視為多頭排列
  進場：KD 由低檔(<20)黃金交叉，且符合多頭濾網
  出場：KD 由高檔(>80)死亡交叉，或 MA5 跌破 MA20

執行方式：
    pip install streamlit requests
    streamlit run app.py
"""

import time
from datetime import datetime, timezone, timedelta

import requests
import streamlit as st

st.set_page_config(page_title="台股波段查詢", page_icon="📈", layout="centered")

TAIPEI = timezone(timedelta(hours=8))
HEADERS = {"User-Agent": "Mozilla/5.0"}


# ---------------------------------------------------------------------
# 即時報價
# ---------------------------------------------------------------------
def fetch_realtime(code: str):
    for market, label in [("tse", "上市"), ("otc", "上櫃")]:
        url = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
        params = {"ex_ch": f"{market}_{code}.tw", "json": 1, "delay": 0}
        try:
            res = requests.get(url, params=params, timeout=5, headers=HEADERS)
            data = res.json()
        except Exception:
            continue
        rows = data.get("msgArray") or []
        if rows:
            row = rows[0]

            def f(key):
                v = row.get(key)
                if v in (None, "-", ""):
                    return None
                try:
                    return float(v)
                except ValueError:
                    return None

            return {
                "code": row.get("c"), "name": row.get("n"), "market": label,
                "price": f("z"), "open": f("o"), "high": f("h"), "low": f("l"),
                "prev_close": f("y"), "volume": f("v"),
                "updated_ms": row.get("tlong"),
            }
    return None


# ---------------------------------------------------------------------
# 歷史日線（近 3 個月，供 MA/KD 計算）
# ---------------------------------------------------------------------
def fetch_history(code: str, months: int = 4):
    rows = []
    today = datetime.now(TAIPEI)
    for i in range(months):
        month_date = (today.replace(day=1) - timedelta(days=1)) if i > 0 else today
        # 往回推 i 個月的月份字串
        y, m = today.year, today.month
        m -= i
        while m <= 0:
            m += 12
            y -= 1
        date_str = f"{y}{m:02d}01"
        url = "https://www.twse.com.tw/exchangeReport/STOCK_DAY"
        params = {"response": "json", "date": date_str, "stockNo": code}
        try:
            res = requests.get(url, params=params, timeout=6, headers=HEADERS)
            data = res.json()
        except Exception:
            continue
        for r in data.get("data", []):
            try:
                # 民國年日期轉西元, 格式如 113/01/05
                y_roc, mm, dd = r[0].split("/")
                date = f"{int(y_roc)+1911}-{mm}-{dd}"
                rows.append({
                    "date": date,
                    "open": float(r[3].replace(",", "")),
                    "high": float(r[4].replace(",", "")),
                    "low": float(r[5].replace(",", "")),
                    "close": float(r[6].replace(",", "")),
                })
            except (ValueError, IndexError):
                continue
        time.sleep(0.3)  # 避免過快請求被證交所限流

    rows.sort(key=lambda r: r["date"])
    # 去重（同一天可能重複抓到）
    seen, dedup = set(), []
    for r in rows:
        if r["date"] not in seen:
            seen.add(r["date"])
            dedup.append(r)
    return dedup


# ---------------------------------------------------------------------
# 指標計算
# ---------------------------------------------------------------------
def sma(values, n):
    out = [None] * len(values)
    s = 0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def compute_kd(rows, n=9):
    K = [50.0] * len(rows)
    D = [50.0] * len(rows)
    for i in range(len(rows)):
        start = max(0, i - n + 1)
        window = rows[start:i + 1]
        hi = max(r["high"] for r in window)
        lo = min(r["low"] for r in window)
        rsv = 50.0 if hi == lo else (rows[i]["close"] - lo) / (hi - lo) * 100
        prev_k = K[i - 1] if i > 0 else 50.0
        prev_d = D[i - 1] if i > 0 else 50.0
        K[i] = (prev_k * 2 + rsv) / 3
        D[i] = (prev_d * 2 + K[i]) / 3
    return K, D


def build_analysis(rows):
    closes = [r["close"] for r in rows]
    ma5 = sma(closes, 5)
    ma20 = sma(closes, 20)
    K, D = compute_kd(rows, 9)

    merged = []
    for i, r in enumerate(rows):
        merged.append({**r, "ma5": ma5[i], "ma20": ma20[i], "k": K[i], "d": D[i]})

    for i, cur in enumerate(merged):
        cur["buy"] = cur["sell"] = False
        if i == 0:
            continue
        prev = merged[i - 1]
        if None in (cur["ma5"], cur["ma20"], prev["ma5"], prev["ma20"]):
            continue
        bull = cur["ma5"] > cur["ma20"]
        golden = prev["k"] < prev["d"] and cur["k"] > cur["d"]
        dead = prev["k"] > prev["d"] and cur["k"] < cur["d"]
        trend_break = cur["ma5"] < cur["ma20"] and prev["ma5"] >= prev["ma20"]
        cur["buy"] = golden and prev["k"] < 20 and bull
        cur["sell"] = (dead and prev["k"] > 80) or trend_break

    in_position, entry_idx = False, -1
    for i, r in enumerate(merged):
        if not in_position and r["buy"]:
            in_position, entry_idx = True, i
        elif in_position and r["sell"]:
            in_position, entry_idx = False, -1

    last = merged[-1]
    recent_low10 = min(r["low"] for r in rows[-10:])
    bull_now = last["ma5"] is not None and last["ma20"] is not None and last["ma5"] > last["ma20"]

    reasons = []
    entry_hint = stop_hint = profit_hint = None

    if in_position:
        verdict, color = "持有中", "green"
        reasons.append(f"已於 {merged[entry_idx]['date']} 附近進場，依訊號續抱")
        reasons.append("均線仍多頭排列" if bull_now else "均線轉弱，留意跌破")
        stop_hint = min(last["ma20"] or recent_low10, recent_low10)
        entry_price = merged[entry_idx]["close"]
        if stop_hint:
            profit_hint = entry_price + (entry_price - stop_hint) * 2
    elif last["buy"]:
        verdict, color = "進場訊號", "green"
        reasons.append("KD 低檔黃金交叉")
        reasons.append("均線呈多頭排列（MA5 > MA20）")
        entry_hint = last["close"]
        stop_hint = min(last["ma20"] or recent_low10, recent_low10)
        if stop_hint:
            profit_hint = entry_hint + (entry_hint - stop_hint) * 2
    elif bull_now:
        verdict, color = "觀望", "orange"
        reasons.append("均線多頭排列，但 KD 未出現低檔黃金交叉")
        reasons.append("可等待拉回至 5日均線 或 KD 回落至 20 以下再找進場點")
        entry_hint = last["ma5"]
        stop_hint = last["ma20"]
        if entry_hint and stop_hint:
            profit_hint = entry_hint + (entry_hint - stop_hint) * 2
    else:
        verdict, color = "不建議做多", "red"
        reasons.append("均線呈空頭排列（MA5 < MA20）")
        reasons.append("等待轉強訊號（MA5 重新站上 MA20）再評估")

    return {
        "verdict": verdict, "color": color, "reasons": reasons,
        "entry_hint": entry_hint, "stop_hint": stop_hint, "profit_hint": profit_hint,
        "last": last, "in_position": in_position,
    }


# ---------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------
st.title("📈 台股波段查詢")
st.caption("資料來源：證交所。即時報價約 5 秒更新，歷史日線用於計算 MA5/MA20 與 KD。僅支援台股上市/上櫃代號。")

code = st.text_input("輸入股票代號", placeholder="例如 2330 / 0050")
search = st.button("查詢", type="primary", use_container_width=True)

if search and code:
    with st.spinner("查詢即時報價中…"):
        rt = fetch_realtime(code)
    if not rt:
        st.error("查無此股票代號，請確認是否為台股上市/上櫃代號")
    else:
        with st.spinner("擷取歷史資料並計算指標中…（約需 3-5 秒）"):
            hist = fetch_history(code, months=4)

        if len(hist) < 25:
            st.warning("歷史資料不足，無法計算完整的均線/KD 指標，僅顯示即時報價")
            hist = None

        price = rt["price"] or rt["prev_close"]
        change = (price - rt["prev_close"]) if (price and rt["prev_close"]) else None
        change_pct = (change / rt["prev_close"] * 100) if change else None

        st.subheader(f"{rt['code']} {rt['name']}　·　{rt['market']}")
        if rt["updated_ms"]:
            dt = datetime.fromtimestamp(int(rt["updated_ms"]) / 1000, tz=TAIPEI)
            st.caption(f"更新時間 {dt.strftime('%Y-%m-%d %H:%M:%S')}")

        st.metric(
            "成交價" if rt["price"] is not None else "昨收（尚未開盤成交）",
            f"{price:.2f}" if price else "-",
            f"{change:+.2f} ({change_pct:+.2f}%)" if change is not None else None,
        )

        if hist:
            analysis = build_analysis(hist)
            color = analysis["color"]
            st.markdown(f"### :{color}[● {analysis['verdict']}]")
            for r in analysis["reasons"]:
                st.write(f"- {r}")

            c1, c2, c3 = st.columns(3)
            c1.metric("參考進場價", f"{analysis['entry_hint']:.2f}" if analysis["entry_hint"] else "-")
            c2.metric("參考停損價", f"{analysis['stop_hint']:.2f}" if analysis["stop_hint"] else "-")
            c3.metric("參考停利價", f"{analysis['profit_hint']:.2f}" if analysis["profit_hint"] else "-")

            c4, c5 = st.columns(2)
            last = analysis["last"]
            c4.metric("MA5 / MA20", f"{last['ma5']:.1f} / {last['ma20']:.1f}" if last["ma5"] and last["ma20"] else "-")
            c5.metric("K / D", f"{last['k']:.1f} / {last['d']:.1f}")

        st.caption(
            "本頁根據 MA5/MA20 均線與 KD 指標做規則式技術面判斷，停利以停損距離的 2 倍風報比估算，"
            "皆為歷史資料推算，不構成投資建議，進出場請自行評估風險。"
        )
elif search and not code:
    st.warning("請輸入股票代號")
