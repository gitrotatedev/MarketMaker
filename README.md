# MarketMaker

A crypto market-making system for Kraken spot markets, written in Python. It finds pairs
worth quoting, measures each market's regime in real time, and runs one asynchronous
trading worker per pair behind a shared risk manager. It was run live with a small
amount of capital on 6 January 2026.

The repository holds two generations of the project:

- **v1** (August to September 2025): screens Kraken's maker-rebate pairs against a
  Shariah-compliance rating list, scans their order books, and backtests a simple
  inventory-skew market maker on historical trades.
- **Apex** (January 2026): the live system. A scanner, an analyser, and a set of
  trading workers coordinated by one entry point.

Apex trades the pairs that came out of the v1 screening: its watch list is the 207
screened pairs plus SOL/USD.

## How Apex works

```mermaid
flowchart LR
    K[(Kraken public API)] --> S[apex.scanner<br/>Hurst, VPIN, entropy,<br/>regime per pair]
    H[(Hyperliquid public API)] --> S
    S -->|appends rows| CSV[(data/apex_scan_*.csv)]
    CSV --> A[apex.analyzer<br/>ranks pairs 0-100]
    A -.->|pick target pairs| M[apex.main]
    CSV -->|latest regime, staleness| W
    M --> W[HarvesterWorker x N<br/>one asyncio task per pair]
    W <--> R[RiskManager<br/>shared kill-switch]
    W <-->|post-only limit orders| KP[(Kraken private API)]
```

The scanner and the trading bot run as two separate processes. They communicate only
through the scanner's CSV file, which keeps the trading side simple and means a scanner
failure is detected as stale data rather than crashing the bot.

### 1. Scanner (`apex/scanner.py`)

Polls Kraken tickers for about 200 pairs, 15 at a time with `asyncio.gather`, pausing
3 seconds between batches and 10 seconds between full scans. ccxt's built-in rate
limiter is enabled on top of the batching. Each pair keeps a rolling window of its last
100 price and volume samples, and needs 20 samples (a warm-up period) before it is
classified. Pairs with spreads under 5 bps are skipped as too competitive.

For each pair it computes:

| Metric | What it measures | How |
| --- | --- | --- |
| Hurst exponent | Mean reversion (< 0.42) versus trending (> 0.58) | Slope of log dispersion of lagged price differences against log lag |
| VPIN-style imbalance | One-sided (possibly informed) order flow | Volume on up-ticks versus down-ticks over the last 50 samples, scaled 0 to 1 |
| Shannon entropy | How unpredictable price moves are | Entropy of a 10-bin histogram of log returns, normalised to 0 to 1 |
| Price gap | Kraken versus Hyperliquid price for USD-quoted pairs | Gap in % weighted by log10 of Kraken volume |

These feed a regime ("mood") that the workers act on, checked in priority order:

| Mood | Condition | Worker behaviour |
| --- | --- | --- |
| BUNKER | entropy > 0.85 or imbalance > 0.80 | Cancel all orders and wait |
| GHOST | Hurst > 0.58 (trending) | Quote normally |
| HARVESTER | Hurst < 0.42 and imbalance < 0.5 | Quote normally; the ideal case |
| CAUTIOUS | anything else | Quote normally |

Every result is appended to a timestamped CSV and the top 25 pairs are shown as a table
in the terminal.

### 2. Analyser (`apex/analyzer.py`)

Reads a scanner CSV, drops warm-up rows, and gives each pair a market-making score out
of 100: Hurst 25, imbalance 25, entropy 15, spread 20 (20 to 50 bps scores best) and
volume 15. It prints the top 20, a category breakdown and a risk list (toxic, trending,
chaotic pairs), and writes the full table to CSV. The live pairs were chosen from this
ranking.

The scores are hand-set thresholds, not a fitted model. The "estimated return" column
assumes a 1 bp maker rebate, which standard Kraken fee tiers do not pay, so treat it as
a relative ranking rather than a forecast.

### 3. Trading workers (`apex/harvester.py`)

One `HarvesterWorker` per pair, all running concurrently on a single ccxt async client.
Every 8 seconds each worker:

1. Fetches its balance and ticker concurrently.
2. Reads the latest regime for its pair from the scanner CSV. If the file has not been
   written for 90 seconds the scanner is assumed dead and the worker treats the market
   as BUNKER. The read runs in a thread (`asyncio.to_thread`) and retries once on a
   Windows file lock.
3. Asks the shared risk manager whether trading may continue.
4. In BUNKER mode, or if the imbalance is above 0.8, cancels its orders and waits 15 s.
5. Records any new fills from `fetch_my_trades`, keeping a cost basis for coins it bought.
6. Computes a reservation price skewed by inventory: neutral at half the per-coin cap,
   moving by 1% for every full cap away from it, so a worker with no coins quotes higher
   (keen to buy) and a full one quotes lower (keen to sell).
7. Pennies the best bid and ask by 1 bp, but never quotes closer than 0.1% to the
   reservation price.
8. Cancels its previous orders and places new **post-only** limit orders: a bid while the
   position is under 85% of the cap, and an ask for the whole holding once it is worth at
   least the exchange minimum. Order sizes and prices are rounded to the market's
   precision with ccxt.

Any exception in a cycle is logged and the worker backs off for 10 seconds rather than
dying, and every worker cancels its orders when it stops.

### 4. Risk manager (`apex/risk_manager.py`)

One instance shared by all workers:

- **Drawdown kill-switch.** The first equity reading sets a baseline, capped at the
  configured capital (so a larger account does not loosen the limit). A fall of 6.48%
  from it sets a shared emergency flag; every worker sees it, cancels its orders and stops.
- **Position cap** per coin (default $25), used for order sizing and the buy limit.
- **Currency conversion** of quote balances to USD, handling Kraken's legacy codes
  (`ZUSD`, `ZEUR`).
- **Bookkeeping** of fills, fees, rebates, wins and losses for the final report.

### 5. Entry point (`apex/main.py`)

Loads the API key from the environment, connects to Kraken with clock-drift adjustment,
checks that every target pair exists, starts the workers and, on Ctrl+C or any exit,
cancels every order, optionally market-sells the traded coins, closes the connection and
prints the session statistics. Everything is logged to the console and to a timestamped
file in `logs/`.

## v1: screening, first scanner and backtest

**Shariah screening** (`v1/screening/process_pairs.py`). The project only trades assets
that pass a Shariah-compliance screen, so the first step filters the universe. The script
parses a saved copy of a third-party Shariah-compliance rating page with BeautifulSoup,
maps Kraken asset codes to the site's tickers (Kraken's public asset API plus a manual
map for cases such as `XBT` to `BTC` and `XDG` to `DOGE`), and keeps only pairs whose base
asset is rated "Comfortable". Of 366 rebate-eligible pairs, 207 passed
(`v1/data/final_halal_rebate_pairs.txt`) and 79 base symbols were not on the rating list
and were set aside for manual review (`v1/data/review_pairs.txt`). The rating page itself
is not included; save your own copy as `v1/screening/halal_crypto.html` to rerun it.

**Order-book scanner** (`v1/scanner.py`). For each screened pair it fetches the ticker and
the top 10 levels of the book, computes the spread and the depth on each side, and converts
volume and depth to USD. Rates come from the direct pair (EUR/USD) with a fallback to the
inverse (USD/CAD, then 1/price); pairs with no rate are skipped and listed. It then ranks
the pairs with a spread of 0.30% to 1.50%, at least $50k daily volume and $2k depth on
each side. A sample output is in `examples/v1_scan_results.csv`.

**Strategy and backtester** (`v1/bot.py`, `v1/backtester.py`). A single-pair market maker
that skews its quotes against inventory and towards recent trade flow, and re-quotes only
when its ideal price has moved more than a threshold. The backtester replays Kraken
time-and-sales data, infers each trade's side with the tick rule, fills resting orders
when the market trades through them, and applies a maker fee or rebate per fill. No
backtest results are included in this repository.

## Live test: 6 January 2026

The logs from that day show the following. Logs are not included in full because they
contain account activity; a masked excerpt is in `examples/apex_live_excerpt.log`.

- Seven pairs (PONKE, STORJ, AIOZ, SNEK, MOVR, GARI and NPC, all against USD) with a $25
  cap per coin and a $170 capital cap for the drawdown baseline.
- The main session ran from 14:15 to 22:50. Between 14:17 and 19:47 the workers recorded
  **158 fills** (90 buys, 68 sells) and **$2.97 in fees**. No rebates were earned: at this
  account's fee tier Kraken charged maker fees rather than paying rebates.
- **72 errors were caught and survived** without a worker stopping: 53 Kraken "Invalid
  nonce" responses (several workers signing requests on one key at the same moment), 10
  orders rejected for being below the minimum size, and 9 failed requests to Kraken's
  private API between 19:46:09 and 19:46:29.
- At about 19:46 the scanner stopped receiving market data. From 19:48 every worker
  reported the scanner file as stale, switched to BUNKER, cancelled its orders and stopped
  quoting for the remaining three hours, as designed.
- A restart at 22:51 found the scanner file still stale, so all seven workers stayed in
  BUNKER from the first cycle. On shutdown it cancelled all orders and market-sold the
  remaining coin balances.
- The drawdown kill-switch did not trigger.
- Two shorter sessions earlier that day (12:58 to 13:33 and 13:34 to 13:50) recorded 15
  and 1 fills. Most of their log lines are missing, most likely because the file logger
  could not write emoji in the messages on Windows. The emoji are gone and log files are
  now written as UTF-8.

The session reported 60 winning and 3 losing sells, but those numbers are not reliable:
the original code valued coins already held when the bot started at zero cost, which
inflated realised profit. That bug is fixed here (see `apply_fill` in
`apex/harvester.py`). The logs do not establish whether the session made or lost money
overall, so no profit is claimed.

## Running it

Requires Python 3.10 or later.

```bash
git clone https://github.com/gitrotatedev/MarketMaker.git
cd MarketMaker
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
pytest
```

All commands run from the repository root. Output goes to `data/` and `logs/`, which are
git-ignored.

```bash
python -m apex.scanner      # terminal 1: public data only, no key needed
python -m apex.analyzer     # after enough scans: ranks pairs from the newest scan CSV
python -m apex.main         # terminal 2: live trading (needs a key, see below)

python -m v1.screening.process_pairs   # needs your saved rating page
python -m v1.scanner                   # public data only
python -m v1.backtester                # needs Kraken trade CSVs in data/kraken_trades/
```

### Using it safely

- **Scanners and the analyser need no API key.** They only read public market data.
- **Live trading needs a Kraken key** with query and trade permissions only: Query Funds,
  Query Open Orders & Trades, Query Closed Orders & Trades, Create & Modify Orders and
  Cancel/Close Orders. **Never enable withdrawals.** A leaked trading key can lose money
  through bad trades; a key with withdrawal rights can empty the account.
- Copy `.env.example` to `.env` and put the key there. `.env` is git-ignored; never put
  keys in code.
- Edit `TARGET_COINS`, `TOTAL_CAPITAL_USD` and `MAX_POSITION_USD` at the top of
  `apex/main.py` before running.
- `CLOSE_POSITIONS_ON_EXIT = True` market-sells the **entire** balance of every traded
  coin on shutdown, including coins you held before starting. Set it to `False` if you
  hold those coins for other reasons.
- Start the scanner first and leave it running. If it stops, the workers stop quoting
  within about 90 seconds.
- This is an experiment, not investment software. Use an amount you can afford to lose.

## Project structure

```text
apex/
  scanner.py        regime scanner (async, batched) -> data/apex_scan_*.csv
  analyzer.py       ranks pairs from a scan CSV
  harvester.py      per-pair trading worker, quoting and cost-basis logic
  risk_manager.py   shared kill-switch, position cap, FX and fee tracking
  main.py           live entry point and clean shutdown
  pairs.txt         watch list (v1 screened pairs plus SOL/USD)
  paths.py          repository-relative data and log folders
v1/
  screening/        Shariah screening script and its input pair list
  data/             screening output (approved pairs, symbols for review)
  scanner.py        order-book scanner with USD conversion
  bot.py            inventory and trade-flow skew strategy
  backtester.py     trade-replay backtester
examples/
  sample_apex_scan.csv    20 rows from the last full scan on 6 Jan 2026
  apex_live_excerpt.log   masked excerpt of the live session
  v1_scan_results.csv     output of the v1 scanner (September 2025)
tests/              pytest suite for the metrics, quoting, risk and screening logic
```

## Built with

Python, asyncio, [ccxt](https://github.com/ccxt/ccxt) (async and sync), pandas, NumPy,
BeautifulSoup, requests, tabulate, python-dotenv and pytest. The Kraken and Hyperliquid
public APIs, and Kraken's private API for trading. Built with help from AI assistants
(Claude and Gemini).

## Status and known limitations

Apex was paused after the January test. Things I would change next:

- **One API key shared by several workers** caused Kraken nonce errors. A lock around
  private calls, or a key per worker, would remove them.
- **Cancel and replace every cycle** is simple but gives up queue position. Amending
  orders only when the price moves (as v1 did) would be better.
- **The scanner CSV only grows**, and each worker re-reads the whole file every cycle. A
  small "latest state" file or a shared in-memory store would scale better.
- **The volume series is Kraken's rolling 24-hour volume**, sampled every scan, so the
  imbalance metric is a proxy rather than true per-trade VPIN, and the Hurst estimate is
  noisy on a 100-sample window.
- **Drawdown is checked per worker** against the shared baseline, using that worker's
  coin plus the shared quote balance, not the whole portfolio.
- **FX rates in the risk manager are static**; the v1 scanner's live conversion would be
  more accurate.
- The original plan also covered cross-venue rebalancing, a reference price from a
  third exchange and adaptive spreads. None of those were built.
