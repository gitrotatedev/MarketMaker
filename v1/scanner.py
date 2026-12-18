"""
Order-book scanner for the screened pairs (first version, September 2025).

Reads v1/data/final_halal_rebate_pairs.txt, fetches each pair's ticker and top-10
order book from Kraken, converts volume and depth to USD and ranks the pairs that
fall inside the spread, volume and depth limits below.

Uses public market data only, so no API key is needed.

Run from the repository root:
    python -m v1.scanner
"""
import sys
import time
from pathlib import Path

import ccxt
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INPUT_FILE_PATH = PROJECT_ROOT / "v1" / "data" / "final_halal_rebate_pairs.txt"
OUTPUT_DIR = PROJECT_ROOT / "data" / "v1"

MIN_USD_VOLUME = 50_000
MIN_SPREAD = 0.0030   # 0.30%
MAX_SPREAD = 0.0150   # 1.50%
MIN_USD_DEPTH = 2_000

STABLE_USD = {"USD": 1.0, "USDT": 1.0, "USDC": 1.0}
OUTPUT_COLUMNS = ["Pair", "Spread (%)", "Volume (USD)", "Bid Depth (USD)", "Ask Depth (USD)"]


def load_pairs(path):
    with open(path, "r", encoding="utf-8") as f:
        return sorted({line.strip() for line in f if line.strip()})


def get_usd_conversion_rates(client, pairs):
    """
    Find a USD rate for every quote currency in `pairs`.

    Tries the direct pair first (EUR/USD) and falls back to the inverse (USD/CAD -> 1 / price).
    Currencies with no rate are left out; callers skip pairs quoted in them.
    """
    quote_currencies = sorted({pair.split("/")[-1] for pair in pairs if "/" in pair})
    rates = dict(STABLE_USD)

    print("Fetching USD conversion rates for:", ", ".join(quote_currencies))
    for currency in quote_currencies:
        if currency in rates:
            continue

        direct_pair = f"{currency}/USD"
        inverse_pair = f"USD/{currency}"
        try:
            rate = client.fetch_ticker(direct_pair)["last"]
            rates[currency] = rate
            print(f"  1 {currency} = ${rate:.4f} (from {direct_pair})")
        except ccxt.BadSymbol:
            try:
                inverse_last = client.fetch_ticker(inverse_pair)["last"]
                if inverse_last and inverse_last > 0:
                    rates[currency] = 1 / inverse_last
                    print(f"  1 {currency} = ${rates[currency]:.4f} (from inverse {inverse_pair})")
                else:
                    print(f"  Inverse rate for {inverse_pair} is zero; no rate for {currency}.")
            except Exception as e:
                print(f"  No USD rate for {currency} (direct or inverse): {e}")
        except Exception as e:
            print(f"  Unexpected error fetching {direct_pair}: {e}")

        # Kraken also uses XBT for bitcoin.
        if currency == "BTC" and "BTC" in rates:
            rates["XBT"] = rates["BTC"]

    return rates


def book_metrics(order_book):
    """
    Return (spread_fraction, mid_price, bid_depth_quote, ask_depth_quote) for an L2 book,
    or None if either side is empty.
    """
    bids, asks = order_book["bids"], order_book["asks"]
    if not bids or not asks:
        return None
    best_bid, best_ask = bids[0][0], asks[0][0]
    mid_price = (best_bid + best_ask) / 2
    spread = (best_ask - best_bid) / mid_price
    bid_depth = sum(price * size for price, size in bids)
    ask_depth = sum(price * size for price, size in asks)
    return spread, mid_price, bid_depth, ask_depth


def format_for_display(df):
    out = df.copy()
    out["Spread (%)"] = (out["SpreadRaw"] * 100).map("{:.3f}".format)
    out["Volume (USD)"] = out["VolumeRawUSD"].map("${:,.0f}".format)
    out["Bid Depth (USD)"] = out["BidDepthRawUSD"].map("${:,.0f}".format)
    out["Ask Depth (USD)"] = out["AskDepthRawUSD"].map("${:,.0f}".format)
    return out[OUTPUT_COLUMNS]


def filter_opportunities(df):
    return df[
        (df["SpreadRaw"] >= MIN_SPREAD)
        & (df["SpreadRaw"] <= MAX_SPREAD)
        & (df["VolumeRawUSD"] >= MIN_USD_VOLUME)
        & (df["BidDepthRawUSD"] >= MIN_USD_DEPTH)
        & (df["AskDepthRawUSD"] >= MIN_USD_DEPTH)
    ].sort_values(by="SpreadRaw", ascending=False)


def analyze_pairs(pairs):
    print("Connecting to Kraken...")
    kraken = ccxt.kraken({"enableRateLimit": True})
    conversion_rates = get_usd_conversion_rates(kraken, pairs)

    rows = []
    error_logs = []
    print(f"\nScanning {len(pairs)} pairs...")

    for i, pair in enumerate(pairs):
        print(f"  ({i + 1}/{len(pairs)}) Scanning {pair}...".ljust(50), end="\r")
        try:
            ticker = kraken.fetch_ticker(pair)
            metrics = book_metrics(kraken.fetch_l2_order_book(pair, limit=10))
            if metrics is None:
                continue
            spread, mid_price, bid_depth, ask_depth = metrics

            quote_currency = pair.split("/")[-1]
            rate = conversion_rates.get(quote_currency)
            if rate is None:
                error_logs.append(f"Skipping {pair}: no USD rate for '{quote_currency}'.")
                continue

            quote_volume = ticker.get("quoteVolume") or (ticker.get("baseVolume") or 0) * mid_price
            rows.append({
                "Pair": pair,
                "SpreadRaw": spread,
                "VolumeRawUSD": quote_volume * rate,
                "BidDepthRawUSD": bid_depth * rate,
                "AskDepthRawUSD": ask_depth * rate,
            })
            time.sleep(0.4)
        except ccxt.BadSymbol:
            error_logs.append(f"Could not fetch {pair}: symbol not found on Kraken.")
        except Exception as e:
            error_logs.append(f"Unexpected error for {pair}: {e}")

    print("\n\nScan complete.".ljust(50))
    if not rows:
        print("No data could be fetched for any pair.")
    else:
        df = pd.DataFrame(rows)
        reference = format_for_display(df.sort_values(by="Pair"))

        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        output_file_path = OUTPUT_DIR / "full_scan_results.csv"
        reference.to_csv(output_file_path, index=False)
        print(f"Full scan results saved to: {output_file_path}")

        print("\n--- Full scan results ---")
        print(reference.to_string(index=False))

        opportunities = filter_opportunities(df)
        if opportunities.empty:
            print("\n--- No pairs matched the opportunity criteria ---")
        else:
            print("\n--- Top opportunities (filtered and ranked by spread) ---")
            print(format_for_display(opportunities).to_string(index=False))

    if error_logs:
        print("\n--- Skipped pairs ---")
        for error in error_logs:
            print(error)


def main():
    try:
        pairs = load_pairs(INPUT_FILE_PATH)
    except FileNotFoundError:
        print(f"Error: '{INPUT_FILE_PATH}' not found. Run v1.screening.process_pairs first.")
        sys.exit(1)
    pd.set_option("display.max_rows", None)
    analyze_pairs(pairs)


if __name__ == "__main__":
    main()
