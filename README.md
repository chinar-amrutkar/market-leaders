# RS Leaders Watchlist

A daily watchlist scanner for US-listed stocks and depositary receipts (ADRs) showing strong relative strength versus SPY. It is designed to surface candidates for further chart review and potential pullback entries—not to generate buy signals.

## What this watchlist is for

The scanner identifies stocks making fresh relative-strength highs versus SPY. These are candidates to monitor for pullbacks towards support or moving averages. The scan does not assess entry timing, support quality, trend structure or risk/reward; those decisions require separate chart analysis.

## Signal definition

For each stock and US trading session:

`RS = stock daily close / SPY daily close`

A breakout occurs when a session's RS is strictly greater than the maximum RS over the **preceding 250 completed trading sessions** (the current session is excluded from the comparison). The output includes instruments with at least one such breakout in the latest 10 completed US trading sessions.

## Data sources and universe

- **Universe discovery:** Yahoo Finance's public screener, via `yfinance` `EquityQuery`. The scanner requests US equities and keeps NASDAQ, NYSE and NYSE American (AMEX) common shares. One authenticated `YfData` session serves every page so the crumb is fetched once, and `data/universe_cache.json` holds the last healthy full snapshot (up to 30 days old) for fallback if Yahoo's crumb endpoint is rate-limited.
- **Daily prices:** Yahoo Finance's public daily-history feed, via `yfinance`. No API key is required.
- **Benchmark:** SPY daily closes from the same Yahoo Finance history source.

The `tradingview-screener` package was removed from PyPI in December 2025, so the scanner no longer depends on it. SMA30, ADRP (14-period average daily range %), 10-day average volume and 30-day average volume are derived locally from the daily bars. A 40-ticker spike against the archived 30 Nov 2026 scan matched close exactly, ADR% within 0.01% mean error and volumes within 0.04%, with no ADR>4% threshold flips. Every stock series is reindexed to SPY's exact US trading-session dates before calculating RS. Missing stock sessions remain missing; they are never paired positionally with another date.

The universe excludes ETFs/funds, OTC listings, preferreds, warrants, units, rights and other non-common-equity instruments via the screener's equity/type filter and an exchange allow-list. Biotech companies are included; the scanner tracks relative strength across sectors rather than applying a sector exclusion. Sector and float shares are fetched from `Ticker.info` for finalists only.

## Price and liquidity eligibility

The scan requires a share price above $10, 30-day average dollar volume above $30 million (30-day SMA multiplied by 30-day average share volume), 10-day average share volume above 350,000 shares, and 14-period ADR% above 4%. These filters are applied uniformly, including to biotech stocks.

## Outputs

- `outputs/rs_new_high_tickers.csv` — one column, `symbol`
- `outputs/rs_new_high_details.csv` — latest symbol, company, exchange, sector, float shares outstanding, breakout date, sessions ago, price/liquidity metrics, RS ratio, prior 250-session RS high and breakout margin
- `outputs/history/rs_new_high_details_YYYY-MM-DD.csv` — dated end-of-session snapshots, retained in the repository
- `outputs/history/manifest.json` — available snapshot dates and the latest 10 completed SPY trading sessions

## Run locally

```bash
python -m pip install -r requirements.txt
python rs_new_high_scan.py
```

Run the regression suite with:

```bash
python -m pip install pytest
python -m pytest -q
```

## Automation

GitHub Actions runs at 00:40 UTC Monday to Friday and can also be started manually from the Actions tab. It runs regression tests, scans the latest completed daily bars, commits the CSV outputs, and deploys the updated dashboard to GitHub Pages.

## Data coverage caveat

Yahoo Finance is a public, unofficial data interface and does not provide an institutional market-data SLA. Availability, symbol mapping and historical coverage can change or be rate-limited. Yahoo Finance history coverage must be at least 70% of the discovered universe or the scan refuses to publish. Newly listed shares without 260 daily observations cannot qualify. "All US-listed" means the common stocks discoverable through the configured Yahoo screener query on NASDAQ, NYSE and AMEX and available through Yahoo Finance.

## Dashboard

The static dashboard is published through GitHub Pages:

`https://chinar-amrutkar.github.io/market-leaders/`

The dashboard reads `outputs/rs_new_high_details.csv` and provides search, sortable columns (including sector and float shares outstanding), copy-tickers and CSV download. A date dropdown loads archived end-of-session lists. The sector distribution chart groups the latest scan's leaders by their most recent breakout date and sector across the latest 10 completed SPY sessions; dates with no qualifying breakouts show zero. Float is sourced from TradingView's screener and displayed as a compact share count (K/M/B); unavailable values are shown as an em dash. To enable Pages, go to **Settings → Pages → Build and deployment** and select **GitHub Actions** as the source.

### Discoverability assets

`index.html` carries the canonical URL, Open Graph and Twitter card metadata, and `WebApplication` JSON-LD. `robots.txt`, `sitemap.xml` and `og-image.png` are published alongside it, and both Pages workflows copy them into the site artifact. If the header copy or design changes, regenerate the share image with `python scripts/generate_og_image.py` (requires Pillow, a dev-only dependency not used by the scanner).
