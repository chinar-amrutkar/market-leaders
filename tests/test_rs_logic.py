from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

import rs_new_high_scan as scan
from rs_new_high_scan import (
    apply_liquidity_filters,
    calculate_signals,
    calculate_weekly_lead_signal,
    derive_liquidity_metrics,
    select_screener_universe,
)

def _universe(symbol="TEST"):
    return pd.DataFrame([{
        "name": symbol,
        "description": "Test company",
        "exchange": "NASDAQ",
    }])


def test_recent_rs_breakout_is_detected_on_aligned_dates():
    dates = pd.bdate_range("2025-01-01", periods=263)
    spy = pd.Series(100.0, index=dates)
    stock = pd.Series(100.0, index=dates)
    stock.iloc[-1] = 101.0

    result = calculate_signals(_universe(), {"TEST": stock}, spy)

    assert result["symbol"].tolist() == ["TEST"]
    assert result.iloc[0]["sessions_ago"] == 0


def test_breakout_older_than_ten_sessions_is_excluded():
    dates = pd.bdate_range("2025-01-01", periods=264)
    spy = pd.Series(100.0, index=dates)
    stock = pd.Series(100.0, index=dates)
    stock.iloc[-11] = 101.0
    result = calculate_signals(_universe(), {"TEST": stock}, spy)
    if not result.empty:
        assert not bool(result.iloc[0]["signal_12m"])


def test_missing_stock_session_is_not_positionally_paired_to_spy():
    dates = pd.bdate_range("2025-01-01", periods=264)
    spy = pd.Series(100.0, index=dates)
    stock = pd.Series(100.0, index=dates)
    stock.iloc[-20] = float("nan")
    stock.iloc[-1] = 110.0
    assert calculate_signals(_universe(), {"TEST": stock}, spy).empty


def test_flat_relative_strength_has_no_breakout():
    dates = pd.bdate_range("2025-01-01", periods=263)
    spy = pd.Series(100.0, index=dates)
    stock = pd.Series(100.0, index=dates)
    assert calculate_signals(_universe(), {"TEST": stock}, spy).empty


def test_common_and_adr_universe_are_selected_from_yahoo_quotes():
    quotes = [
        {"symbol": "AAPL", "longName": "Apple Inc.", "exchange": "NMS", "typeDisp": "Equity"},
        {"symbol": "BRK-B", "longName": "Berkshire", "exchange": "NYQ", "typeDisp": "Equity"},
        {"symbol": "SPY", "longName": "SPDR", "exchange": "PCX", "typeDisp": "ETF"},
        {"symbol": "PNKCO", "longName": "Pink", "exchange": "PNK", "typeDisp": "Equity"},
        {"symbol": "AMEXCO", "longName": "Amex", "exchange": "ASE", "typeDisp": "Equity"},
        {"symbol": "JPM-PC", "longName": "Preferred", "exchange": "NYQ", "typeDisp": "Equity"},
    ]
    result = select_screener_universe(quotes)
    assert result["name"].tolist() == ["AAPL", "BRK-B", "AMEXCO"]
    assert result["exchange"].tolist() == ["NASDAQ", "NYSE", "AMEX"]
    assert result["description"].tolist() == ["Apple Inc.", "Berkshire", "Amex"]


def test_select_universe_rejects_missing_or_unknown_fields():
    result = select_screener_universe([
        {"symbol": "", "longName": "Bad", "exchange": "NMS", "typeDisp": "Equity"},
        {"symbol": "GOOD", "shortName": "Good Co", "exchange": "NCM", "typeDisp": "Equity"},
        {"symbol": "NOEX", "shortName": "No ex", "typeDisp": "Equity"},
    ])
    assert result["name"].tolist() == ["GOOD"]
    assert result.iloc[0]["description"] == "Good Co"
    assert result.iloc[0]["exchange"] == "NASDAQ"


FIXTURE_BARS = Path(__file__).parent / "fixtures" / "derived_bars.csv"


@pytest.mark.skipif(not FIXTURE_BARS.exists(), reason="fixture not available")
def test_derived_columns_match_archived_tradingview_values():
    bars = pd.read_csv(FIXTURE_BARS, parse_dates=["date"])
    archived = {
        "SMMT": {"close": 20.41, "adr_pct": 6.115314621684041,
                 "vol10": 14918014.6, "dollar30": 117875188.2475},
        "REPL": {"close": 24.32, "adr_pct": 5.5810914003759375,
                 "vol10": 2144413.7, "dollar30": 55683024.23621112},
    }
    universe = pd.DataFrame([
        {"name": symbol, "description": symbol, "exchange": "NASDAQ"}
        for symbol in archived
    ])
    closes = {s: _series(bars, s, "close") for s in archived}
    highs = {s: _series(bars, s, "high") for s in archived}
    lows = {s: _series(bars, s, "low") for s in archived}
    volumes = {s: _series(bars, s, "volume") for s in archived}

    result = derive_liquidity_metrics(universe, closes, highs, lows, volumes)

    for _, row in result.iterrows():
        expected = archived[row["name"]]
        dollar_volume = (
            row["SMA30"] * row["average_volume_30d_calc"]
        )
        assert row["close"] == pytest.approx(expected["close"], rel=0.001)
        assert row["ADRP"] == pytest.approx(expected["adr_pct"], rel=0.01)
        assert row["average_volume_10d_calc"] == pytest.approx(expected["vol10"], rel=0.01)
        assert dollar_volume == pytest.approx(expected["dollar30"], rel=0.01)


def _series(bars, symbol, field):
    subset = bars[bars["symbol"] == symbol].sort_values("date")
    return pd.Series(subset[field].to_numpy(dtype=float), index=pd.DatetimeIndex(subset["date"]))


def test_price_and_nel_liquidity_filters_include_biotech():
    rows = pd.DataFrame([
        {"name": "PASS", "close": 25, "SMA30": 24, "ADRP": 5,
         "average_volume_10d_calc": 500_000, "average_volume_30d_calc": 2_000_000},
        {"name": "LOW_ADR", "close": 25, "SMA30": 24, "ADRP": 4,
         "average_volume_10d_calc": 500_000, "average_volume_30d_calc": 2_000_000},
    ])
    result = apply_liquidity_filters(rows)
    assert result["name"].tolist() == ["PASS"]


def test_liquidity_filters_reject_missing_or_invalid_values():
    rows = pd.DataFrame([
        {"name": "PASS", "close": 25, "SMA30": 24, "ADRP": None,
         "average_volume_10d_calc": 500_000, "average_volume_30d_calc": 2_000_000},
    ])
    assert apply_liquidity_filters(rows).empty


def _weekly_test_series(weeks=80):
    dates = pd.bdate_range("2019-01-07", periods=weeks * 5)
    spy = pd.Series(100.0, index=dates)
    stock = pd.Series(110.0, index=dates)
    high = pd.Series(110.0, index=dates)
    high.iloc[30 * 5:33 * 5] = 120.0
    stock.iloc[30 * 5:33 * 5] = 120.0
    return dates, stock, high, spy


def test_weekly_rs_lead_persists_for_up_to_20_weeks():
    dates, stock, high, spy = _weekly_test_series()
    spy.iloc[55 * 5:56 * 5] = 80.0
    signal = calculate_weekly_lead_signal(stock.iloc[:56 * 5], spy.iloc[:56 * 5], high.iloc[:56 * 5])
    assert signal is not None and signal["age_weeks"] == 0
    signal = calculate_weekly_lead_signal(stock.iloc[:60 * 5], spy.iloc[:60 * 5], high.iloc[:60 * 5])
    assert signal is not None and signal["age_weeks"] == 4


def test_weekly_rs_lead_expires_after_20_completed_weeks():
    dates, stock, high, spy = _weekly_test_series(weeks=80)
    spy.iloc[55 * 5:56 * 5] = 80.0
    assert calculate_weekly_lead_signal(stock.iloc[:75 * 5], spy.iloc[:75 * 5], high.iloc[:75 * 5]) is not None
    assert calculate_weekly_lead_signal(stock, spy, high) is None


def test_weekly_rs_lead_exits_when_price_breaks_52_week_high():
    dates, stock, high, spy = _weekly_test_series()
    spy.iloc[55 * 5:56 * 5] = 80.0
    high.iloc[60 * 5:61 * 5] = 120.0
    assert calculate_weekly_lead_signal(stock.iloc[:61 * 5], spy.iloc[:61 * 5], high.iloc[:61 * 5]) is None


def test_newer_weekly_rs_event_resets_signal_age():
    dates, stock, high, spy = _weekly_test_series()
    spy.iloc[55 * 5:56 * 5] = 80.0
    spy.iloc[60 * 5:61 * 5] = 70.0
    signal = calculate_weekly_lead_signal(stock.iloc[:61 * 5], spy.iloc[:61 * 5], high.iloc[:61 * 5])
    assert signal is not None and signal["date"] == dates[60 * 5 + 4].strftime("%Y-%m-%d")


def test_weekly_signal_is_false_if_trigger_week_also_makes_price_high():
    dates, stock, high, spy = _weekly_test_series()
    spy.iloc[55 * 5:56 * 5] = 80.0
    high.iloc[55 * 5:56 * 5] = 120.0
    assert calculate_weekly_lead_signal(stock.iloc[:56 * 5], spy.iloc[:56 * 5], high.iloc[:56 * 5]) is None


def test_weekly_rs_equal_to_prior_52_week_max_counts_as_lead():
    dates, stock, high, spy = _weekly_test_series()
    spy.iloc[30 * 5:31 * 5] = 100.0
    spy.iloc[55 * 5:56 * 5] = 110.0 / 1.2
    assert calculate_weekly_lead_signal(stock.iloc[:56 * 5], spy.iloc[:56 * 5], high.iloc[:56 * 5]) is not None


def test_weekly_signal_ignores_incomplete_current_week():
    dates, stock, high, spy = _weekly_test_series()
    spy.iloc[-5:] = 80.0
    assert calculate_weekly_lead_signal(stock.iloc[:-1], spy.iloc[:-1], high.iloc[:-1]) is None


def test_weekly_signal_requires_53_completed_bars_for_prior_window():
    dates, stock, high, spy = _weekly_test_series(weeks=52)
    assert calculate_weekly_lead_signal(stock, spy, high) is None


def _cache_quotes(count=1600):
    return [
        {
            "symbol": f"STK{i:04d}",
            "longName": f"Company {i}",
            "exchange": "NMS",
            "typeDisp": "Equity",
        }
        for i in range(count)
    ]


def test_universe_cache_loads_fresh_quotes(tmp_path):
    cache = tmp_path / "universe_cache.json"
    scan._save_cached_universe(_cache_quotes(1600), cache, today=date(2026, 12, 30))
    universe = scan._load_cached_universe(cache, today=date(2026, 12, 30))
    assert len(universe) == 1600
    assert universe.iloc[0]["name"] == "STK0000"
    assert universe.iloc[0]["exchange"] == "NASDAQ"


def test_universe_cache_rejects_stale_or_tiny_snapshots(tmp_path):
    cache = tmp_path / "universe_cache.json"
    scan._save_cached_universe(_cache_quotes(1600), cache, today=date(2026, 12, 30))
    with pytest.raises(RuntimeError, match="stale"):
        scan._load_cached_universe(cache, today=date(2026, 12, 30) + timedelta(days=31))
    scan._save_cached_universe(_cache_quotes(100), cache, today=date(2026, 12, 30))
    with pytest.raises(RuntimeError, match="too small"):
        scan._load_cached_universe(cache, today=date(2026, 12, 30))


def test_screener_retry_resets_crumb_after_401(monkeypatch):
    class FakeData:
        def __init__(self):
            self._crumb = "stale-crumb"
            self.calls = 0

        def post(self, url, data=None, params=None):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("HTTP 401: Bad crumb")
            return type("Resp", (), {
                "raise_for_status": lambda s: None,
                "json": lambda s: {"finance": {"result": [{"quotes": [{"symbol": "AAA"}], "total": 1}]}},
            })()

    data = FakeData()
    monkeypatch.setattr(scan.time, "sleep", lambda _: None)
    result = scan._screen_with_retry(data, scan._universe_query(), 1)
    assert data.calls == 2
    assert data._crumb is None
    assert result["quotes"] == [{"symbol": "AAA"}]


def test_get_screener_universe_falls_back_to_fresh_cache(tmp_path, monkeypatch):
    cache = tmp_path / "universe_cache.json"
    today = date.today()
    scan._save_cached_universe(_cache_quotes(1600), cache, today=today)
    monkeypatch.setattr(scan, "_create_screener_data", lambda: (_ for _ in ()).throw(RuntimeError("rate limited")))
    universe = scan.get_screener_universe(cache_path=cache)
    assert len(universe) == 1600


def test_liquidity_universe_floor_allows_quiet_market():
    assert 100 <= scan.MIN_LIQUIDITY_UNIVERSE <= 290

