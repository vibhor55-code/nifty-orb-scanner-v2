import os
import datetime
import pytz
import requests
import yfinance as yf
import pandas as pd

IST = pytz.timezone("Asia/Kolkata")
WATCHLIST_FILE = "daily_watchlist.csv"

# Load credentials from GitHub Actions Secrets
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

# Stop-loss risk guardrails (percentage of entry price)
MIN_RISK_PCT = 0.15
MAX_RISK_PCT = 2.00

# Fallback universe used if daily_watchlist.csv is missing or empty
FALLBACK_WATCHLIST = [
    "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "BHARTIARTL.NS",
    "SBIN.NS", "INFY.NS", "LICI.NS", "ITC.NS", "HINDUNILVR.NS",
    "LT.NS", "BAJFINANCE.NS", "HCLTECH.NS", "MARUTI.NS", "SUNPHARMA.NS",
    "ADANIENT.NS", "KOTAKBANK.NS", "TITAN.NS", "ONGC.NS", "TATAMOTORS.NS",
    "NTPC.NS", "AXISBANK.NS", "DMART.NS", "ADANIPORTS.NS", "ULTRACEMCO.NS",
    "ASIANPAINT.NS", "COALINDIA.NS", "BAJAJFINSV.NS", "BAJAJ-AUTO.NS", "POWERGRID.NS",
    "NESTLEIND.NS", "WIPRO.NS", "M&M.NS", "IOC.NS", "JIOFIN.NS",
    "HAL.NS", "DLF.NS", "VBL.NS", "TRENT.NS", "BEL.NS",
    "SIEMENS.NS", "INDIGO.NS", "PIDILITIND.NS", "GRASIM.NS", "SBILIFE.NS",
    "HDFCLIFE.NS", "TECHM.NS", "HINDALCO.NS", "CIPLA.NS", "DRREDDY.NS",
    "TATACONSUM.NS", "BRITANNIA.NS", "EICHERMOT.NS", "APOLLOHOSP.NS", "DIVISLAB.NS",
    "BPCL.NS", "HEROMOTOCO.NS", "BANKBARODA.NS", "PNB.NS", "CANBK.NS",
    "TVSMOTOR.NS", "CHOLAFIN.NS", "SHRIRAMFIN.NS", "PFC.NS", "RECLTD.NS",
    "GAIL.NS", "VEDL.NS", "TATASTEEL.NS", "JSWSTEEL.NS"
]


def load_watchlist():
    """Load daily high-delivery stocks from CSV, or fall back to default universe."""
    metadata = {}
    if os.path.exists(WATCHLIST_FILE):
        try:
            df = pd.read_csv(WATCHLIST_FILE)
            if not df.empty and "SYMBOL" in df.columns:
                tickers = []
                for _, row in df.iterrows():
                    raw_sym = str(row["SYMBOL"]).strip().upper()
                    if not raw_sym:
                        continue
                    ticker = raw_sym if raw_sym.endswith(".NS") else f"{raw_sym}.NS"
                    tickers.append(ticker)
                    metadata[ticker] = {
                        "deliv_pct": row.get("DELIV_PER"),
                        "deliv_ratio": row.get("DELIV_RATIO"),
                        "chg_5d": row.get("CHG_5D_PCT"),
                        "turnover_cr": row.get("TURNOVER_CR")
                    }
                if tickers:
                    print(f"Loaded {len(tickers)} high-delivery stocks from {WATCHLIST_FILE}.")
                    return tickers, metadata, "NSE Delivery"
        except Exception as exc:
            print(f"Failed to read {WATCHLIST_FILE}: {exc}")

    print(f"Using fallback watchlist ({len(FALLBACK_WATCHLIST)} stocks).")
    return FALLBACK_WATCHLIST, metadata, "Fallback F&O"


def send_telegram_alert(message: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Error: Telegram secrets are missing.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "Markdown"
    }
    try:
        response = requests.post(url, json=payload, timeout=10)
        response.raise_for_status()
    except Exception as exc:
        print(f"Telegram request failed: {exc}")


def analyze_stock(symbol: str, df: pd.DataFrame, now_ist: datetime.datetime):
    if df is None or df.empty:
        return None

    df = df.dropna(subset=["Open", "High", "Low", "Close"]).copy()
    if df.empty:
        return None

    # Convert timestamps to IST
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC").tz_convert(IST)
    else:
        df.index = df.index.tz_convert(IST)

    # Keep only today's session data to prevent stale or holiday alerts
    df = df[df.index.date == now_ist.date()]
    if df.empty:
        return None

    # First 15-minute Opening Range (09:15, 09:20, 09:25 candles)
    orb_df = df.between_time("09:15", "09:29")
    if len(orb_df) < 3:
        return None

    orb_high = float(orb_df["High"].max())
    orb_low = float(orb_df["Low"].min())

    # Use only completed 5-minute candles (exclude currently forming bar)
    current_bar_start = now_ist.replace(
        minute=(now_ist.minute // 5) * 5, second=0, microsecond=0
    )
    post_orb = df.between_time("09:30", "12:35")
    completed = post_orb[post_orb.index < current_bar_start]

    if completed.empty:
        return None

    # Check the last 2 completed candles (10-minute window) to handle cron delays
    start_idx = max(0, len(completed) - 2)
    signal = None

    for i in range(start_idx, len(completed)):
        curr = completed.iloc[i]
        prev = completed.iloc[i - 1] if i > 0 else orb_df.iloc[-1]
        prior_post_orb = completed.iloc[:i]

        curr_close = float(curr["Close"])
        prev_close = float(prev["Close"])
        candle_time = completed.index[i].strftime("%H:%M")

        # Compare breakout candle volume against the trailing 5-bar average
        recent_bars = pd.concat([orb_df, prior_post_orb]).tail(5)
        avg_vol = float(recent_bars["Volume"].mean()) if "Volume" in recent_bars else 0.0
        curr_vol = float(curr["Volume"]) if "Volume" in curr else 0.0
        vol_ratio = round(curr_vol / avg_vol, 1) if avg_vol > 0 else 1.0

        # Trigger only on the first breakout per direction for the day
        already_broke_up = (
            (prior_post_orb["Close"] > orb_high).any()
            if not prior_post_orb.empty
            else False
        )
        already_broke_down = (
            (prior_post_orb["Close"] < orb_low).any()
            if not prior_post_orb.empty
            else False
        )

        # Fresh LONG breakout
        if not already_broke_up and prev_close <= orb_high and curr_close > orb_high:
            entry = curr_close
            stop_loss = min(float(curr["Low"]), float(prev["Low"]))
            risk = entry - stop_loss
            risk_pct = (risk / entry) * 100.0 if entry > 0 else 0.0

            if MIN_RISK_PCT <= risk_pct <= MAX_RISK_PCT:
                signal = {
                    "symbol": symbol.replace(".NS", ""),
                    "side": "LONG 🟢",
                    "time": candle_time,
                    "orb_level": orb_high,
                    "entry": round(entry, 2),
                    "sl": round(stop_loss, 2),
                    "target": round(entry + 1.5 * risk, 2),
                    "risk_pct": round(risk_pct, 2),
                    "vol_ratio": vol_ratio
                }

        # Fresh SHORT breakdown
        elif not already_broke_down and prev_close >= orb_low and curr_close < orb_low:
            entry = curr_close
            stop_loss = max(float(curr["High"]), float(prev["High"]))
            risk = stop_loss - entry
            risk_pct = (risk / entry) * 100.0 if entry > 0 else 0.0

            if MIN_RISK_PCT <= risk_pct <= MAX_RISK_PCT:
                signal = {
                    "symbol": symbol.replace(".NS", ""),
                    "side": "SHORT 🔴",
                    "time": candle_time,
                    "orb_level": orb_low,
                    "entry": round(entry, 2),
                    "sl": round(stop_loss, 2),
                    "target": round(entry - 1.5 * risk, 2),
                    "risk_pct": round(risk_pct, 2),
                    "vol_ratio": vol_ratio
                }

    return signal


def format_alert(res: dict, meta: dict, source_tag: str) -> str:
    delivery_line = ""
    if meta and pd.notna(meta.get("deliv_pct")) and pd.notna(meta.get("deliv_ratio")):
        chg_str = ""
        if pd.notna(meta.get("chg_5d")):
            chg_val = float(meta["chg_5d"])
            chg_str = f" | 5D: {chg_val:+.1f}%"
        delivery_line = (
            f"📦 *Delivery:* {float(meta['deliv_pct']):.1f}% "
            f"({float(meta['deliv_ratio']):.1f}x 5D Avg{chg_str})\n"
        )

    return (
        f"🚀 *[ORB V2 - {source_tag}] 15m ORB + 5m Breakout*\n\n"
        f"📌 *Stock:* `{res['symbol']}`\n"
        f"📊 *Direction:* {res['side']}\n"
        f"🕒 *Candle:* {res['time']} IST\n"
        f"🎯 *ORB Level:* ₹{res['orb_level']:.2f}\n"
        f"📈 *Volume:* {res['vol_ratio']}x (5-bar avg)\n"
        f"{delivery_line}\n"
        f"💰 *Entry:* ₹{res['entry']}\n"
        f"🛑 *Stop-Loss:* ₹{res['sl']} ({res['risk_pct']}%)\n"
        f"✅ *Target (1:1.5):* ₹{res['target']}"
    )


def main() -> None:
    now_ist = datetime.datetime.now(IST)
    current_time = now_ist.time()

    # Active morning session window: 09:35 to 12:35 IST
    if not (datetime.time(9, 35) <= current_time <= datetime.time(12, 35)):
        print(f"Outside active scan window ({now_ist.strftime('%H:%M')} IST). Exiting.")
        return

    watchlist, metadata, source_tag = load_watchlist()
    print(f"Scanning {len(watchlist)} stocks ({source_tag}) at {now_ist.strftime('%H:%M:%S')} IST...")

    raw_data = yf.download(
        tickers=watchlist,
        period="1d",
        interval="5m",
        group_by="ticker",
        threads=True,
        progress=False
    )

    if raw_data is None or raw_data.empty:
        print("No intraday data available (possible market holiday or feed delay).")
        return

    is_multi = isinstance(raw_data.columns, pd.MultiIndex)
    available_tickers = set(raw_data.columns.get_level_values(0)) if is_multi else set()

    alerts_sent = 0
    for ticker in watchlist:
        try:
            if is_multi and ticker not in available_tickers:
                continue

            stock_df = raw_data[ticker] if is_multi else raw_data
            res = analyze_stock(ticker, stock_df, now_ist)

            if res:
                alerts_sent += 1
                msg = format_alert(res, metadata.get(ticker, {}), source_tag)
                send_telegram_alert(msg)
                print(f"Alert sent: {res['symbol']} | {res['side']} | {res['time']} IST")
        except Exception as exc:
            print(f"Skipped {ticker}: {exc}")

    print(f"Scan complete. Total alerts sent: {alerts_sent}")


if __name__ == "__main__":
    main()
