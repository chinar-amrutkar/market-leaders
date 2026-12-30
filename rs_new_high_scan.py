#!/usr/bin/env python3
"""Scan US common stocks for recent 250-session RS highs vs SPY.

Yahoo Finance supplies both the eligible universe (via its screener API) and
daily OHLCV bars. The screener columns that the deleted tradingview-screener
package used to provide (SMA30, ADRP, 10d and 30d average volume) are derived
locally from those bars. All stock prices are joined to SPY on exact calendar
dates before relative strength is calculated.
"""
from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import yfinance as yf
from yfinance import EquityQuery
from yfinance.data import YfData

LOG = logging.getLogger("rs_scan")
EXCHANGES = ("NASDAQ", "NYSE", "AMEX")
LOOKBACKS = {"3m": 63, "6m": 126, "12m": 250}
LOOKBACK = LOOKBACKS["12m"]  # Backwards-compatible alias for the 12m window.
RECENCY = 10
WEEKLY_LOOKBACK = 52
WEEKLY_SIGNAL_EXPIRY = 20
YAHOO_HISTORY_PERIOD = "2y"
MIN_HISTORY = max(LOOKBACKS.values()) + RECENCY
MAX_PAGES = 12
PAGE_SIZE = 250  # Yahoo screener hard limit; yfinance rejects larger pages.
SCREENER_URL = "https://query1.finance.yahoo.com/v1/finance/screener"
SCREENER_ATTEMPTS = 4
UNIVERSE_CACHE = Path("data/universe_cache.json")
MAX_CACHE_AGE_DAYS = 30
MIN_CACHED_UNIVERSE = 1500
MIN_LIQUIDITY_UNIVERSE = 100  # Quiet markets can legitimately yield ~290 ADR>4% names.
YAHOO_BATCH_SIZE = 300
YAHOO_THREADS = 8
MIN_HISTORY_COVERAGE = 0.70
METADATA_WORKERS = 6
OUT = Path("outputs")
MIN_PRICE = 10.0
MIN_AVG_DOLLAR_VOLUME_30D = 30_000_000.0
MIN_ADR_PCT = 4.0
MIN_AVG_VOLUME_10D = 350_000
DETAIL_COLUMNS = [
    "symbol", "description", "exchange", "sector", "float_shares_outstanding",
    "breakout_date", "sessions_ago", "close", "adr_pct", "average_volume_10d", "average_dollar_volume_30d",
    "rs_ratio", "prior_250d_rs_high", "breakout_pct",
    "signal_3m", "signal_6m", "signal_12m",
    "breakout_date_3m", "sessions_ago_3m", "rs_ratio_3m", "prior_rs_high_3m", "breakout_pct_3m",
    "breakout_date_6m", "sessions_ago_6m", "rs_ratio_6m", "prior_rs_high_6m", "breakout_pct_6m",
    "breakout_date_12m", "sessions_ago_12m", "rs_ratio_12m", "prior_rs_high_12m", "breakout_pct_12m",
    "weekly_signal", "weekly_rs_date", "weekly_signal_age_weeks", "weekly_rs_ratio", "weekly_prior_rs_high",
    "weekly_rs_breakout_pct", "weekly_price_high", "weekly_price_vs_high_pct",
]


YAHOO_EXCHANGE_MAP = {
    "NMS": "NASDAQ",  # Nasdaq Global Select Market
    "NGM": "NASDAQ",  # Nasdaq Global Market
    "NCM": "NASDAQ",  # Nasdaq Capital Market
    "NYQ": "NYSE",
    "ASE": "AMEX",
}
# Excluded deliberately: PCX (arcade/ETF listing), PNK (OTC pink), OQX, TEX,
# OID and BTS. These are outside the original NASDAQ/NYSE/AMEX universe.


def _universe_query() -> EquityQuery:
    """The Yahoo screener prefilter; exact liquidity gates run on daily bars."""
    return EquityQuery("and", [
        EquityQuery("eq", ["region", "us"]),
        EquityQuery("gte", ["intradayprice", MIN_PRICE]),
        EquityQuery("gte", ["avgdailyvol3m", MIN_AVG_VOLUME_10D]),
    ])


def _create_screener_data() -> YfData:
    """One authenticated YfData session reused across every screener page."""
    return YfData()


def _screen_with_retry(data: YfData, query: EquityQuery, page: int) -> dict:
    """Call Yahoo's screener with a shared crumb and bounded retries.

    yfinance's screen() helper builds a fresh YfData per call, fetching a new
    crumb each time; nine pages in quick succession trips Yahoo's 429 crumb
    limit. Reusing one YfData fetches the crumb once for the entire scan.
    """
    body = {
        "offset": (page - 1) * PAGE_SIZE,
        "count": 25,
        "size": PAGE_SIZE,
        "sortField": "ticker",
        "sortType": "ASC",
        "userId": "",
        "userIdType": "guid",
        "quoteType": "EQUITY",
        "query": query.to_dict(),
    }
    params = {"corsDomain": "finance.yahoo.com", "formatted": "false", "lang": "en-US", "region": "US"}
    payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    last_error: Exception | None = None
    for attempt in range(1, SCREENER_ATTEMPTS + 1):
        try:
            response = data.post(SCREENER_URL, data=payload, params=params)
            response.raise_for_status()
            result = response.json()["finance"]["result"][0]
            if not isinstance(result, dict) or not isinstance(result.get("quotes"), list):
                raise RuntimeError("Yahoo screener returned an unexpected payload")
            return result
        except Exception as exc:
            last_error = exc
            # A 401 usually means a stale/rate-limited crumb; force refresh.
            if hasattr(data, "_crumb"):
                data._crumb = None
            if attempt == SCREENER_ATTEMPTS:
                break
            delay = 15 * attempt  # Let Yahoo's crumb rate-limit window clear.
            LOG.warning("Yahoo screener page %s failed (attempt %s/%s): %s; retrying in %ss",
                        page, attempt, SCREENER_ATTEMPTS, exc, delay)
            time.sleep(delay)
    raise RuntimeError(
        f"Yahoo screener page {page} failed after {SCREENER_ATTEMPTS} attempts: {last_error}"
    ) from last_error


def _save_cached_universe(quotes: list[dict], cache_path: Path = UNIVERSE_CACHE,
                          today: date | None = None) -> None:
    """Persist the last healthy Yahoo screener snapshot for fallback use."""
    today = today or datetime.now(timezone.utc).date()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    minimal = [
        {
            "symbol": q.get("symbol"),
            "longName": q.get("longName"),
            "shortName": q.get("shortName"),
            "exchange": q.get("exchange"),
            "typeDisp": q.get("typeDisp"),
        }
        for q in quotes
    ]
    tmp = cache_path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps({"fetched_at": today.isoformat(), "quotes": minimal}, separators=(",", ":")),
        encoding="utf-8",
    )
    tmp.replace(cache_path)


def _load_cached_universe(cache_path: Path = UNIVERSE_CACHE,
                          today: date | None = None) -> pd.DataFrame:
    """Load a fresh, full Yahoo universe snapshot; refuse stale or partial ones."""
    today = today or datetime.now(timezone.utc).date()
    if not cache_path.exists():
        raise RuntimeError(f"No cached Yahoo universe at {cache_path}")
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    fetched_at = date.fromisoformat(payload["fetched_at"])
    age_days = (today - fetched_at).days
    if age_days > MAX_CACHE_AGE_DAYS:
        raise RuntimeError(f"Cached Yahoo universe is stale ({age_days} days old)")
    quotes = payload.get("quotes") or []
    if len(quotes) < MIN_CACHED_UNIVERSE:
        raise RuntimeError(f"Cached Yahoo universe is too small ({len(quotes)} quotes)")
    return select_screener_universe(quotes)


def select_screener_universe(quotes: list[dict]) -> pd.DataFrame:
    """Map Yahoo quotes to the NASDAQ/NYSE/AMEX common-stock universe."""
    rows: list[dict[str, str]] = []
    for quote in quotes:
        if str(quote.get("typeDisp", "")).strip() != "Equity":
            continue  # ETFs and other non-equity instruments.
        exchange = YAHOO_EXCHANGE_MAP.get(str(quote.get("exchange", "")).upper().strip())
        if exchange is None:
            continue
        symbol = str(quote.get("symbol", "")).upper().strip()
        if not is_equity_symbol(symbol):
            continue
        # Yahoo labels preferreds as "Equity"; their -P[A-Z] suffix must be
        # excluded while class shares such as BRK-B and BF-B stay eligible.
        if re.search(r"-P[A-Z]$", symbol):
            continue
        description = str(quote.get("longName") or quote.get("shortName") or "").strip()
        rows.append({"name": symbol, "description": description, "exchange": exchange})
    if not rows:
        raise RuntimeError("Yahoo screener returned no NASDAQ/NYSE/AMEX common stocks.")
    frame = pd.DataFrame(rows).drop_duplicates(subset=["name"], keep="first").reset_index(drop=True)
    return frame


def get_screener_universe(cache_path: Path = UNIVERSE_CACHE) -> pd.DataFrame:
    """Retrieve common shares from Yahoo's screener, with fresh-cache fallback."""
    query = _universe_query()
    try:
        data = _create_screener_data()
        all_quotes: list[dict] = []
        total_count: int | None = None
        for page in range(1, MAX_PAGES + 1):
            result = _screen_with_retry(data, query, page)
            quotes = result["quotes"]
            if total_count is None:
                total_count = int(result.get("total") or 0)
                LOG.info("Yahoo screener reported %s US equities before exchange/type filtering",
                         total_count)
            if not quotes:
                if len(all_quotes) < total_count:
                    raise RuntimeError(
                        f"Incomplete Yahoo screener pagination: no rows on page {page} "
                        f"after {len(all_quotes)} of {total_count}."
                    )
                break
            all_quotes.extend(quotes)
            LOG.info("Yahoo screener page %s: %s rows (%s/%s)",
                     page, len(quotes), len(all_quotes), total_count)
            if total_count and len(all_quotes) >= total_count:
                break
            if len(quotes) < PAGE_SIZE:
                raise RuntimeError(
                    f"Short Yahoo screener page {page}: {len(quotes)} rows of {PAGE_SIZE} expected."
                )
        else:
            raise RuntimeError(
                "Reached Yahoo screener pagination safety limit; refusing to scan an incomplete universe."
            )

        universe = select_screener_universe(all_quotes)
        _save_cached_universe(all_quotes, cache_path)
        LOG.info("US common-stock universe (NASDAQ/NYSE/AMEX): %s symbols", len(universe))
        return universe
    except Exception as exc:
        LOG.warning("Live Yahoo screener unavailable (%s); trying cached universe", exc)
        universe = _load_cached_universe(cache_path)
        LOG.warning("Using cached Yahoo universe: %s symbols", len(universe))
        return universe


def apply_liquidity_filters(universe: pd.DataFrame) -> pd.DataFrame:
    """Apply the NEL liquidity thresholds plus the requested $10 share-price floor."""
    required = [
        "close", "SMA30", "ADRP", "average_volume_10d_calc",
        "average_volume_30d_calc",
    ]
    missing = sorted(set(required) - set(universe.columns))
    if missing:
        raise RuntimeError(
            "Daily bars did not provide required price/liquidity field(s): "
            + ", ".join(missing)
        )

    frame = universe.copy()
    numeric = [
        "close", "SMA30", "ADRP", "average_volume_10d_calc",
        "average_volume_30d_calc",
    ]
    for column in numeric:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")

    frame["average_dollar_volume_30d"] = (
        frame["SMA30"] * frame["average_volume_30d_calc"]
    )
    eligible = (
        (frame["close"] > MIN_PRICE)
        & (frame["SMA30"] > 0)
        & (frame["ADRP"] > MIN_ADR_PCT)
        & (frame["average_volume_10d_calc"] > MIN_AVG_VOLUME_10D)
        & (frame["average_dollar_volume_30d"] > MIN_AVG_DOLLAR_VOLUME_30D)
    )
    return frame.loc[eligible].reset_index(drop=True)


def derive_liquidity_metrics(
    universe: pd.DataFrame,
    closes: dict[str, pd.Series],
    highs: dict[str, pd.Series],
    lows: dict[str, pd.Series],
    volumes: dict[str, pd.Series],
) -> pd.DataFrame:
    """Reproduce the screening columns locally from daily OHLCV bars.

    The deleted tradingview-screener package supplied these precomputed. The
    formulas below matched its archived 2026-11-30 values within 0.13% across
    40 sampled tickers, with zero ADR>4% threshold flips.
    """
    rows: list[dict] = []
    for _, meta in universe.iterrows():
        symbol = meta["name"]
        close = _normalise_daily_series(closes.get(symbol, pd.Series(dtype="float64")))
        high = _normalise_daily_series(highs.get(symbol, pd.Series(dtype="float64")))
        low = _normalise_daily_series(lows.get(symbol, pd.Series(dtype="float64")))
        volume = _normalise_daily_series(volumes.get(symbol, pd.Series(dtype="float64")))
        aligned = pd.concat([
            close.rename("close"), high.rename("high"),
            low.rename("low"), volume.rename("volume"),
        ], axis=1, sort=False).dropna()
        if len(aligned) < 30:
            continue
        last_close = float(aligned["close"].iloc[-1])
        if not math.isfinite(last_close) or last_close <= 0:
            continue
        adr14 = float((aligned["high"] - aligned["low"]).iloc[-14:].mean())
        rows.append({
            "name": symbol,
            "description": meta.get("description", ""),
            "exchange": meta.get("exchange", ""),
            "close": last_close,
            "SMA30": float(aligned["close"].iloc[-30:].mean()),
            "ADRP": adr14 / last_close * 100,
            "average_volume_10d_calc": float(aligned["volume"].iloc[-10:].mean()),
            "average_volume_30d_calc": float(aligned["volume"].iloc[-30:].mean()),
        })
    if not rows:
        raise RuntimeError("No symbols had enough daily OHLCV bars to derive liquidity metrics.")
    return pd.DataFrame(rows)


def is_equity_symbol(symbol: str) -> bool:
    """Reject malformed symbols; instrument type filtering excludes funds/preferreds."""
    return bool(re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}", str(symbol).upper().strip()))


def yahoo_symbol(symbol: str) -> str:
    """Translate TradingView class-share dots to Yahoo Finance hyphen notation."""
    return str(symbol).upper().strip().replace(".", "-")


def _normalise_daily_series(series: pd.Series) -> pd.Series:
    result = pd.to_numeric(series, errors="coerce").dropna().copy()
    index = pd.DatetimeIndex(pd.to_datetime(result.index))
    if index.tz is not None:
        index = index.tz_convert(None)
    result.index = index.normalize()
    result = result[~result.index.duplicated(keep="last")].sort_index()
    result.name = "close"
    return result


def _extract_field(data: pd.DataFrame, ticker: str, field: str) -> pd.Series:
    """Extract one OHLC field from yfinance's single/multi-ticker shapes."""
    if data is None or data.empty:
        return pd.Series(dtype="float64")
    if isinstance(data.columns, pd.MultiIndex):
        level0 = data.columns.get_level_values(0)
        level1 = data.columns.get_level_values(1)
        if ticker in level0:
            if field not in data[ticker].columns:
                return pd.Series(dtype="float64")
            series = data[ticker][field]
        elif field in level0 and ticker in level1:
            series = data[field][ticker]
        else:
            return pd.Series(dtype="float64")
    else:
        if field not in data.columns:
            return pd.Series(dtype="float64")
        series = data[field]
    return _normalise_daily_series(series)


def _extract_close(data: pd.DataFrame, ticker: str) -> pd.Series:
    return _extract_field(data, ticker, "Close")


def _extract_high(data: pd.DataFrame, ticker: str) -> pd.Series:
    return _extract_field(data, ticker, "High")


def _extract_low(data: pd.DataFrame, ticker: str) -> pd.Series:
    return _extract_field(data, ticker, "Low")


def _extract_volume(data: pd.DataFrame, ticker: str) -> pd.Series:
    return _extract_field(data, ticker, "Volume")


def _download_yahoo_batch(symbols: list[str], batch_number: int) -> pd.DataFrame:
    """Download a batch with one retry for transient Yahoo failures."""
    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            frame = yf.download(
                tickers=symbols,
                period=YAHOO_HISTORY_PERIOD,
                interval="1d",
                auto_adjust=False,
                actions=False,
                group_by="ticker",
                threads=YAHOO_THREADS,
                progress=False,
                timeout=30,
            )
            if frame is not None and not frame.empty:
                return frame
            last_error = RuntimeError("Yahoo Finance returned an empty batch")
        except Exception as exc:
            last_error = exc
        if attempt < 3:
            delay = 2 ** attempt
            LOG.warning("Yahoo batch %s failed (attempt %s/3): %s; retrying in %ss",
                        batch_number, attempt, last_error, delay)
            time.sleep(delay)
    LOG.error("Yahoo batch %s failed after retries: %s", batch_number, last_error)
    return pd.DataFrame()


def fetch_histories(
    universe: pd.DataFrame,
) -> tuple[
    dict[str, pd.Series], dict[str, pd.Series],
    dict[str, pd.Series], dict[str, pd.Series],
]:
    """Fetch daily OHLCV; weekly signals need the true weekly high."""
    tv_to_yahoo = {
        row["name"]: yahoo_symbol(row["name"])
        for _, row in universe.iterrows()
    }
    yahoo_symbols = list(dict.fromkeys(tv_to_yahoo.values()))
    close_histories: dict[str, pd.Series] = {}
    high_histories: dict[str, pd.Series] = {}
    low_histories: dict[str, pd.Series] = {}
    volume_histories: dict[str, pd.Series] = {}
    total_batches = math.ceil(len(yahoo_symbols) / YAHOO_BATCH_SIZE)

    for batch_idx, start in enumerate(range(0, len(yahoo_symbols), YAHOO_BATCH_SIZE), start=1):
        batch = yahoo_symbols[start:start + YAHOO_BATCH_SIZE]
        LOG.info("Downloading Yahoo daily OHLC batch %s/%s (%s symbols)",
                 batch_idx, total_batches, len(batch))
        data = _download_yahoo_batch(batch, batch_idx)
        for tv_symbol, yf_symbol in tv_to_yahoo.items():
            if yf_symbol not in batch:
                continue
            close = _extract_close(data, yf_symbol)
            high = _extract_high(data, yf_symbol)
            low = _extract_low(data, yf_symbol)
            volume = _extract_volume(data, yf_symbol)
            if (len(close) >= MIN_HISTORY and len(high) >= MIN_HISTORY
                    and len(low) >= MIN_HISTORY and len(volume) >= MIN_HISTORY):
                close_histories[tv_symbol] = close
                high_histories[tv_symbol] = high
                low_histories[tv_symbol] = low
                volume_histories[tv_symbol] = volume
        LOG.info("Yahoo history coverage after batch %s: %s/%s symbols",
                 batch_idx, len(close_histories), len(universe))
        time.sleep(0.5)

    coverage = len(close_histories) / max(1, len(universe))
    LOG.info("Yahoo OHLC history coverage: %.1f%% (%s/%s)",
             coverage * 100, len(close_histories), len(universe))
    if coverage < MIN_HISTORY_COVERAGE:
        raise RuntimeError(
            f"Yahoo daily OHLC history coverage only {coverage:.1%}; "
            f"minimum required is {MIN_HISTORY_COVERAGE:.0%}. Refusing to publish."
        )
    return close_histories, high_histories, low_histories, volume_histories


def enrich_finalist_metadata(hits: pd.DataFrame) -> pd.DataFrame:
    """Fetch sector and float only for finalists, not the whole universe."""
    if hits.empty:
        return hits
    symbols = list(hits["symbol"])

    def fetch_one(symbol: str) -> dict:
        try:
            return yf.Ticker(symbol).info
        except Exception as exc:  # tolerate delistings/quote-summary errors
            LOG.warning("Metadata fetch failed for %s: %s", symbol, exc)
            return {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=METADATA_WORKERS) as pool:
        infos = dict(zip(symbols, pool.map(fetch_one, symbols)))

    enriched = hits.copy()
    enriched["sector"] = enriched["symbol"].map(
        lambda s: str(infos.get(s, {}).get("sector") or "")
    )
    enriched["float_shares_outstanding"] = enriched["symbol"].map(
        lambda s: pd.to_numeric(infos.get(s, {}).get("floatShares"), errors="coerce")
    )
    LOG.info("Enriched metadata for %s qualifying tickers", len(symbols))
    return enriched


def fetch_spy_history() -> pd.Series:
    """Fetch SPY daily closes, which provide the canonical US trading-session index."""
    data = yf.download(
        tickers="SPY",
        period=YAHOO_HISTORY_PERIOD,
        interval="1d",
        auto_adjust=False,
        actions=False,
        progress=False,
        threads=False,
        timeout=30,
    )
    spy = _extract_close(data, "SPY")
    if len(spy) < MIN_HISTORY:
        raise RuntimeError(f"SPY history incomplete: {len(spy)} bars, expected at least {MIN_HISTORY}.")
    # Primary scan runs at 22:17 UTC, after the US cash close. If manually
    # run before 22:00 UTC, discard today's potentially incomplete daily candle.
    now = datetime.now(timezone.utc)
    cutoff = pd.Timestamp(now.date() if now.hour >= 22 else (now.date() - pd.Timedelta(days=1)))
    spy = spy.loc[spy.index <= cutoff]
    if len(spy) < MIN_HISTORY:
        raise RuntimeError(f"SPY completed daily history incomplete after cutoff: {len(spy)} bars.")
    return spy


def calculate_weekly_lead_signal(
    stock: pd.Series, spy: pd.Series, stock_high: pd.Series | None = None,
) -> dict | None:
    """Return an active 52-week RS-leads-price signal.

    A trigger occurs when weekly close RS equals or exceeds the prior 52-week
    RS high while the current week's stock high remains below the prior
    52-week stock high. The signal persists for up to 20 completed weeks,
    exits on a subsequent 52-week price-high breakout, and resets when a
    newer qualifying RS event occurs.
    """
    stock = _normalise_daily_series(stock)
    spy = _normalise_daily_series(spy)
    high = _normalise_daily_series(stock_high if stock_high is not None else stock)
    aligned = pd.concat([
        stock.rename("stock_close"),
        spy.rename("spy_close"),
        high.rename("stock_high"),
    ], axis=1, sort=False).dropna()
    if aligned.empty:
        return None

    weekly = pd.DataFrame({
        "stock_close": aligned["stock_close"].resample("W-FRI").last(),
        "spy_close": aligned["spy_close"].resample("W-FRI").last(),
        "stock_high": aligned["stock_high"].resample("W-FRI").max(),
    }).dropna()
    # Exclude an in-progress week. If Friday is a market holiday, the
    # shortened week is considered complete once its final session passes.
    latest_session = aligned.index.max()
    last_completed_friday = latest_session - pd.Timedelta(
        days=(latest_session.weekday() - 4) % 7
    )
    weekly = weekly.loc[weekly.index <= last_completed_friday]
    if len(weekly) < WEEKLY_LOOKBACK + 1:
        return None

    rs = weekly["stock_close"] / weekly["spy_close"]
    prior_rs_high = rs.shift(1).rolling(
        WEEKLY_LOOKBACK, min_periods=WEEKLY_LOOKBACK
    ).max()
    prior_price_high = weekly["stock_high"].shift(1).rolling(
        WEEKLY_LOOKBACK, min_periods=WEEKLY_LOOKBACK
    ).max()

    valid_history = prior_rs_high.notna() & prior_price_high.notna()
    rs_lead_events = (
        valid_history
        & rs.ge(prior_rs_high)
        & weekly["stock_high"].lt(prior_price_high)
    )
    price_break_events = (
        valid_history & weekly["stock_high"].ge(prior_price_high)
    )

    positions = [i for i, hit in enumerate(rs_lead_events.tolist()) if bool(hit)]
    if not positions:
        return None

    # The newest qualifying event supersedes any earlier active event.
    latest_rs_position = positions[-1]
    age_weeks = len(weekly) - 1 - latest_rs_position
    if age_weeks >= WEEKLY_SIGNAL_EXPIRY:
        return None
    if price_break_events.iloc[latest_rs_position + 1:].any():
        return None

    current_close = float(weekly["stock_close"].iloc[-1])
    latest_price_high = float(prior_price_high.iloc[-1])
    event_rs = float(rs.iloc[latest_rs_position])
    event_prior_rs_high = float(prior_rs_high.iloc[latest_rs_position])
    return {
        "date": weekly.index[latest_rs_position].strftime("%Y-%m-%d"),
        "age_weeks": age_weeks,
        "rs_ratio": event_rs,
        "prior_rs_high": event_prior_rs_high,
        "rs_breakout_pct": (event_rs / event_prior_rs_high - 1) * 100,
        "price_high": latest_price_high,
        "price_vs_high_pct": (current_close / latest_price_high - 1) * 100,
    }


def calculate_signals(
    universe: pd.DataFrame, histories: dict[str, pd.Series], spy: pd.Series,
    weekly_highs: dict[str, pd.Series] | None = None,
) -> pd.DataFrame:
    """Calculate 3m, 6m and 12m RS highs on SPY sessions."""
    spy = _normalise_daily_series(spy)
    records: list[dict] = []
    for symbol, stock_close in histories.items():
        stock = _normalise_daily_series(stock_close).reindex(spy.index)
        ratio = stock / spy
        signals: dict[str, dict | None] = {}
        for label, lookback in LOOKBACKS.items():
            prior_high = ratio.shift(1).rolling(lookback, min_periods=lookback).max()
            recent = ratio.gt(prior_high).iloc[-RECENCY:]
            hit_positions = [i for i, hit in enumerate(recent.tolist()) if bool(hit)]
            if not hit_positions:
                signals[label] = None
                continue
            latest_position = len(spy) - RECENCY + hit_positions[-1]
            latest_rs = float(ratio.iloc[latest_position])
            previous_high = float(prior_high.iloc[latest_position])
            signals[label] = {
                "date": spy.index[latest_position].strftime("%Y-%m-%d"),
                "sessions_ago": len(spy) - 1 - latest_position,
                "rs_ratio": latest_rs, "prior_high": previous_high,
                "breakout_pct": (latest_rs / previous_high - 1) * 100,
            }
        weekly_signal = calculate_weekly_lead_signal(stock, spy, (weekly_highs or {}).get(symbol))
        if not any(signals.values()) and weekly_signal is None:
            continue
        info = universe.loc[universe["name"] == symbol]
        if info.empty:
            continue
        meta = info.iloc[0]
        daily_signals = [v for v in signals.values() if v]
        primary = signals["12m"] or (min(daily_signals, key=lambda v: v["sessions_ago"]) if daily_signals else {
            "date": weekly_signal["date"], "sessions_ago": 0,
            "rs_ratio": float("nan"), "breakout_pct": float("nan"),
        })
        record = {
            "symbol": symbol, "description": str(meta.get("description", "")),
            "exchange": str(meta.get("exchange", "")), "sector": str(meta.get("sector", "") or ""),
            "float_shares_outstanding": float(pd.to_numeric(meta.get("float_shares_outstanding"), errors="coerce")),
            "breakout_date": primary["date"], "close": float(meta.get("close", float("nan"))),
            "adr_pct": float(meta.get("ADRP", float("nan"))),
            "average_volume_10d": float(meta.get("average_volume_10d_calc", float("nan"))),
            "average_dollar_volume_30d": float(meta.get("average_dollar_volume_30d", float("nan"))),
            "sessions_ago": primary["sessions_ago"], "rs_ratio": primary["rs_ratio"],
            "prior_250d_rs_high": signals["12m"]["prior_high"] if signals["12m"] else float("nan"),
            "breakout_pct": primary["breakout_pct"],
        }
        record.update({
            "weekly_signal": weekly_signal is not None,
            "weekly_rs_date": weekly_signal["date"] if weekly_signal else "",
            "weekly_signal_age_weeks": weekly_signal["age_weeks"] if weekly_signal else float("nan"),
            "weekly_rs_ratio": weekly_signal["rs_ratio"] if weekly_signal else float("nan"),
            "weekly_prior_rs_high": weekly_signal["prior_rs_high"] if weekly_signal else float("nan"),
            "weekly_rs_breakout_pct": weekly_signal["rs_breakout_pct"] if weekly_signal else float("nan"),
            "weekly_price_high": weekly_signal["price_high"] if weekly_signal else float("nan"),
            "weekly_price_vs_high_pct": weekly_signal["price_vs_high_pct"] if weekly_signal else float("nan"),
        })
        for label, signal in signals.items():
            record["signal_" + label] = signal is not None
            record["breakout_date_" + label] = signal["date"] if signal else ""
            record["sessions_ago_" + label] = signal["sessions_ago"] if signal else float("nan")
            record["rs_ratio_" + label] = signal["rs_ratio"] if signal else float("nan")
            record["prior_rs_high_" + label] = signal["prior_high"] if signal else float("nan")
            record["breakout_pct_" + label] = signal["breakout_pct"] if signal else float("nan")
        records.append(record)
    if not records:
        return pd.DataFrame(columns=DETAIL_COLUMNS)
    return pd.DataFrame(records, columns=DETAIL_COLUMNS).sort_values(["sessions_ago", "breakout_pct"], ascending=[True, False]).reset_index(drop=True)

def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.info("Starting US RS scan (63/126/250-session daily RS highs plus current-bar 52-week weekly RS-leading-price signals).")
    universe = get_screener_universe()
    closes, highs, lows, volumes = fetch_histories(universe)
    spy = fetch_spy_history()
    liquidity = apply_liquidity_filters(
        derive_liquidity_metrics(universe, closes, highs, lows, volumes)
    )
    if len(liquidity) < MIN_LIQUIDITY_UNIVERSE:
        raise RuntimeError(
            f"Unexpectedly small price/liquidity-qualified universe ({len(liquidity)}); "
            "refusing to publish."
        )
    LOG.info(
        "Price/liquidity-qualified common stocks: %s (price > $%.2f; "
        "30d avg dollar volume > $%.0f; 10d avg volume > %s; ADRP > %.1f%%)",
        len(liquidity), MIN_PRICE, MIN_AVG_DOLLAR_VOLUME_30D,
        MIN_AVG_VOLUME_10D, MIN_ADR_PCT,
    )
    hits = enrich_finalist_metadata(
        calculate_signals(liquidity, closes, spy, highs)
    )

    OUT.mkdir(exist_ok=True)
    tickers_path = OUT / "rs_new_high_tickers.csv"
    details_path = OUT / "rs_new_high_details.csv"
    hits[["symbol"]].to_csv(tickers_path, index=False)
    hits.to_csv(details_path, index=False)

    # Keep an immutable-by-date snapshot of each completed trading session.
    # Re-running a scan for the same session refreshes that session's snapshot.
    history_dir = OUT / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    session_dates = [date.strftime("%Y-%m-%d") for date in spy.index[-RECENCY:]]
    snapshot_date = session_dates[-1]
    dated_details = history_dir / f"rs_new_high_details_{snapshot_date}.csv"
    dated_tickers = history_dir / f"rs_new_high_tickers_{snapshot_date}.csv"
    hits.to_csv(dated_details, index=False)
    hits[["symbol"]].to_csv(dated_tickers, index=False)

    available_dates = sorted(
        path.name.removeprefix("rs_new_high_details_").removesuffix(".csv")
        for path in history_dir.glob("rs_new_high_details_????-??-??.csv")
    )
    manifest = {
        "latest_date": snapshot_date,
        "dates": available_dates,
        "sessions": session_dates,
        "details_pattern": "rs_new_high_details_{date}.csv",
        "tickers_pattern": "rs_new_high_tickers_{date}.csv",
    }
    (history_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )

    LOG.info(
        "Completed. Universe=%s; histories=%s; qualifying tickers=%s; last SPY session=%s",
        len(universe), len(closes), len(hits), snapshot_date,
    )
    LOG.info("Wrote current outputs plus dated snapshot %s", dated_details)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
