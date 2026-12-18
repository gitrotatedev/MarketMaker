"""
Screen Kraken maker-rebate pairs against a Shariah-compliance rating list.

Inputs (in this folder):
    rebate_pairs.txt    Kraken pairs eligible for maker rebates, one per line (e.g. AERO/EUR).
    halal_crypto.html   A saved copy of a third-party rating page. Not included in the
                        repository; save your own copy here before running.

Outputs (in v1/data/):
    final_halal_rebate_pairs.txt   pairs whose base asset is rated "Comfortable"
    review_pairs.txt               base symbols not found on the rating list (check by hand)

Run from the repository root:
    python -m v1.screening.process_pairs
"""
import sys
from pathlib import Path

import requests
from bs4 import BeautifulSoup

SCREENING_DIR = Path(__file__).resolve().parent
DATA_DIR = SCREENING_DIR.parent / "data"

HALAL_HTML_FILE = SCREENING_DIR / "halal_crypto.html"
REBATE_PAIRS_FILE = SCREENING_DIR / "rebate_pairs.txt"
FINAL_PAIRS_OUTPUT_FILE = DATA_DIR / "final_halal_rebate_pairs.txt"
UNMATCHED_SYMBOLS_OUTPUT_FILE = DATA_DIR / "review_pairs.txt"

KRAKEN_ASSETS_URL = "https://api.kraken.com/0/public/Assets"
NOT_FOUND = "N/A (Not found on rating site)"

# Known symbol differences the Kraken asset API does not resolve.
# Key: symbol as Kraken shows it (usually the altname). Value: symbol used by the rating site.
MANUAL_SYMBOL_MAP = {
    "XBT": "BTC",
    "XDG": "DOGE",
    "ETH": "ETH",
    "LTC": "LTC",
    "XRP": "XRP",
    "XLM": "XLM",
    "ETC": "ETC",
    "REP": "REP",
    "MLN": "MLN",
    "ZEC": "ZEC",
    "XMR": "XMR",
}


def get_kraken_asset_data():
    """Fetch Kraken's public asset list and map each asset key to its altname."""
    print("Fetching asset data from Kraken API...")
    try:
        response = requests.get(KRAKEN_ASSETS_URL, timeout=10)
        response.raise_for_status()
        data = response.json()
    except requests.exceptions.RequestException as e:
        print(f"Error fetching Kraken asset data: {e}")
        return {}

    if data.get("error"):
        print(f"Kraken API error: {data['error']}")
        return {}

    asset_map = {key: info.get("altname") for key, info in data.get("result", {}).items()}
    print(f"Mapped {len(asset_map)} assets from Kraken.")
    return asset_map


def parse_ratings_html(html):
    """
    Extract ratings from the rating page's HTML.

    Each table row holds the ticker in a <small> tag and the rating in a <span>.
    Returns (comfortable_symbols, {symbol: rating}).
    """
    soup = BeautifulSoup(html, "html.parser")
    comfortable_assets = set()
    all_rated_assets = {}

    for row in soup.find_all("tr"):
        symbol_tag = row.find("small")
        rating_tag = row.find("span")
        if not (symbol_tag and rating_tag):
            continue
        symbol = symbol_tag.text.strip().upper()
        rating = rating_tag.text.strip().lower()
        all_rated_assets[symbol] = rating
        if rating == "comfortable":
            comfortable_assets.add(symbol)

    return comfortable_assets, all_rated_assets


def parse_halal_ratings(file_path):
    """Read the saved rating page and return (comfortable_symbols, all_ratings), or (None, None)."""
    print(f"Parsing ratings from '{file_path}'...")
    try:
        html = Path(file_path).read_text(encoding="utf-8")
    except FileNotFoundError:
        print(f"Error: '{file_path}' was not found.")
        return None, None

    comfortable_assets, all_rated_assets = parse_ratings_html(html)
    if not all_rated_assets:
        print("Warning: no asset ratings were found in the HTML.")
        return None, None

    print(f"Found {len(all_rated_assets)} rated assets, {len(comfortable_assets)} rated 'Comfortable'.")
    return comfortable_assets, all_rated_assets


def load_rebate_pairs(file_path):
    """Load the rebate-eligible pairs, upper-cased, de-duplicated and sorted."""
    print(f"Loading rebate pairs from '{file_path}'...")
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            pairs = sorted({line.strip().upper() for line in f if line.strip()})
    except FileNotFoundError:
        print(f"Error: '{file_path}' was not found.")
        return []
    print(f"Loaded {len(pairs)} unique rebate-eligible pairs.")
    return pairs


def normalise_symbol(base, kraken_api_map):
    """Translate a Kraken base asset into the symbol the rating site uses."""
    altname = kraken_api_map.get(base, base)
    return MANUAL_SYMBOL_MAP.get(altname, altname)


def screen_pairs(pairs, comfortable_set, all_ratings, kraken_api_map):
    """
    Split pairs into those whose base asset is rated 'Comfortable' and the set of
    base symbols that the rating list does not cover.
    """
    approved = []
    unmatched = set()
    for pair in pairs:
        if "/" not in pair:
            continue
        symbol = normalise_symbol(pair.split("/")[0], kraken_api_map)
        if symbol in comfortable_set:
            approved.append(pair)
        elif all_ratings.get(symbol, NOT_FOUND) == NOT_FOUND:
            unmatched.add(symbol)
    return sorted(approved), sorted(unmatched)


def write_lines(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def main():
    comfortable_set, all_ratings = parse_halal_ratings(HALAL_HTML_FILE)
    if comfortable_set is None:
        sys.exit(1)

    kraken_api_map = get_kraken_asset_data()
    rebate_pairs = load_rebate_pairs(REBATE_PAIRS_FILE)
    if not rebate_pairs:
        sys.exit(1)

    approved, unmatched = screen_pairs(rebate_pairs, comfortable_set, all_ratings, kraken_api_map)

    print(f"\nFound {len(approved)} Shariah-screened, rebate-eligible pairs.")
    write_lines(FINAL_PAIRS_OUTPUT_FILE, approved)
    print(f"Saved to '{FINAL_PAIRS_OUTPUT_FILE}'")

    if unmatched:
        write_lines(UNMATCHED_SYMBOLS_OUTPUT_FILE, unmatched)
        print(f"{len(unmatched)} symbols were not on the rating list; "
              f"saved to '{UNMATCHED_SYMBOLS_OUTPUT_FILE}' for manual review.")
    else:
        print("Every symbol was found on the rating list.")


if __name__ == "__main__":
    main()
