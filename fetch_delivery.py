import io
import datetime
import pytz
import requests
import pandas as pd

IST = pytz.timezone("Asia/Kolkata")
OUTPUT_FILE = "daily_watchlist.csv"

# Screening thresholds for liquid, high-delivery intraday candidates
MIN_PRICE = 100.0
MIN_TURNOVER_LACS = 5000.0  # INR 50 Cr minimum daily turnover
MIN_DELIV_PCT = 40.0
MIN_DELIV_RATIO = 1.5       # Latest delivery >= 1.5x of 5-day average
MAX_STOCKS = 50


def create_nse_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/csv,application/octet-stream,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/"
    })
    return session


def fetch_bhavcopy(session: requests.Session, date_obj: datetime.date):
    date_str = date_obj.strftime("%d%m%Y")
    url = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{date_str}.csv"

    try:
        resp = session.get(url, timeout=15)
        if resp.status_code != 200 or "SYMBOL" not in resp.text[:250]:
            return None

        df = pd.read_csv(io.StringIO(resp.text))
        df.columns = df.columns.str.strip()

        if "SERIES" in df.columns:
            df["SERIES"] = df["SERIES"].astype(str).str.strip()
            df = df[df["SERIES"] == "EQ"].copy()

        df["SYMBOL"] = df["SYMBOL"].astype(str).str.strip()

        numeric_cols = ["CLOSE_PRICE", "TURNOVER_LACS", "DELIV_QTY", "DELIV_PER"]
        for col in numeric_cols:
            if col not in df.columns:
                return None
            df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(subset=numeric_cols)
        return df[["SYMBOL", "CLOSE_PRICE", "TURNOVER_LACS", "DELIV_QTY", "DELIV_PER"]]
    except Exception as exc:
        print(f"Fetch error for {date_str}: {exc}")
        return None


def main() -> None:
    session = create_nse_session()
    today = datetime.datetime.now(IST).date()
    daily_frames = []

    # Look back up to 20 calendar days to collect 6 valid trading sessions
    for offset in range(0, 20):
        check_date = today - datetime.timedelta(days=offset)
        if check_date.weekday() >= 5:  # Skip Saturday and Sunday
            continue

        df = fetch_bhavcopy(session, check_date)
        if df is not None and not df.empty:
            print(f"Loaded NSE delivery bhavcopy for {check_date} ({len(df)} EQ stocks)")
            daily_frames.append((check_date, df))
            if len(daily_frames) == 6:
                break

    if len(daily_frames) < 2:
        print("Insufficient NSE bhavcopy data fetched. Keeping existing watchlist unchanged.")
        return

    latest_date, latest_df = daily_frames[0]
    oldest_df = daily_frames[-1][1][["SYMBOL", "CLOSE_PRICE"]].rename(
        columns={"CLOSE_PRICE": "BASE_CLOSE"}
    )

    baseline_all = pd.concat([frame for _, frame in daily_frames[1:]], ignore_index=True)
    avg_deliv = (
        baseline_all.groupby("SYMBOL", as_index=False)["DELIV_QTY"]
        .mean()
        .rename(columns={"DELIV_QTY": "AVG_5D_DELIV_QTY"})
    )

    merged = latest_df.merge(avg_deliv, on="SYMBOL", how="inner")
    merged = merged.merge(oldest_df, on="SYMBOL", how="left")
    merged = merged[merged["AVG_5D_DELIV_QTY"] > 0].copy()

    merged["DELIV_RATIO"] = (merged["DELIV_QTY"] / merged["AVG_5D_DELIV_QTY"]).round(2)
    merged["TURNOVER_CR"] = (merged["TURNOVER_LACS"] / 100.0).round(2)
    merged["CHG_5D_PCT"] = (
        ((merged["CLOSE_PRICE"] - merged["BASE_CLOSE"]) / merged["BASE_CLOSE"]) * 100.0
    ).round(2)
    merged["CHG_5D_PCT"] = merged["CHG_5D_PCT"].fillna(0.0)

    # Filter for liquid stocks with strong delivery accumulation/activity
    filtered = merged[
        (merged["CLOSE_PRICE"] >= MIN_PRICE)
        & (merged["TURNOVER_LACS"] >= MIN_TURNOVER_LACS)
        & (merged["DELIV_PER"] >= MIN_DELIV_PCT)
        & (merged["DELIV_RATIO"] >= MIN_DELIV_RATIO)
    ].copy()

    filtered = filtered.sort_values(
        by=["DELIV_RATIO", "DELIV_PER"], ascending=[False, False]
    ).head(MAX_STOCKS)

    if filtered.empty:
        print("No stocks matched delivery criteria today. Keeping existing watchlist.")
        return

    out_cols = [
        "SYMBOL", "CLOSE_PRICE", "DELIV_PER", "DELIV_RATIO", "TURNOVER_CR", "CHG_5D_PCT"
    ]
    filtered[out_cols].to_csv(OUTPUT_FILE, index=False)
    print(f"Saved {len(filtered)} high-delivery stocks from {latest_date} to {OUTPUT_FILE}.")


if __name__ == "__main__":
    main()
