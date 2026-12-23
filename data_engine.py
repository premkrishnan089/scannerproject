# data_engine.py

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
import threading
import time

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = None

import config
import indicator as indicators
from kiteconnect import KiteConnect
import pandas as pd

MIN_LTP_GATE = 100.0
_cached_universe = {}
_cache_date = None


def _now_ist() -> datetime:
    if IST is not None:
        return datetime.now(IST).replace(tzinfo=None)
    return datetime.now()


def _to_naive_ist_ts(ts):
    """Convert a timestamp to a timezone-naive IST timestamp."""
    ts = pd.to_datetime(ts)
    if getattr(ts, "tzinfo", None) is not None:
        if IST is not None:
            ts = ts.tz_convert(IST)
        ts = ts.tz_localize(None)
    return ts


class _RateLimiter:
    def __init__(self, max_per_sec: float = 2.95):
        self.min_interval = 1.0 / max_per_sec
        self.lock = threading.Lock()
        self.last_call = 0.0

    def wait(self):
        with self.lock:
            now = time.perf_counter()
            elapsed = now - self.last_call
            if elapsed < self.min_interval:
                time.sleep(self.min_interval - elapsed)
            self.last_call = time.perf_counter()


_kite_limiter = _RateLimiter(max_per_sec=2.95)


def get_kite_client(access_token: str = None) -> KiteConnect:
    token = access_token or config.get_access_token()
    kite = KiteConnect(api_key=config.API_KEY)
    kite.set_access_token(token)
    return kite


def get_nfo_equity_universe(kite: KiteConnect) -> dict:
    global _cached_universe, _cache_date
    today_str = _now_ist().strftime("%Y-%m-%d")
    if _cached_universe and _cache_date == today_str:
        return _cached_universe

    nfo_instruments = kite.instruments("NFO")
    index_names = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"}
    nfo_stocks = {
        inst["name"]
        for inst in nfo_instruments
        if inst.get("segment") == "NFO-FUT"
        and inst.get("name") not in index_names
    }

    nse_instruments = kite.instruments("NSE")
    universe = {}
    for inst in nse_instruments:
        symbol = inst.get("tradingsymbol")
        if inst.get("segment") == "NSE" and symbol in nfo_stocks:
            universe[symbol] = inst["instrument_token"]

    _cached_universe = dict(sorted(universe.items()))
    _cache_date = today_str
    return _cached_universe


def fetch_bulk_quotes(kite: KiteConnect, symbols: list) -> dict:
    nse_keys = [f"NSE:{sym}" for sym in symbols]
    quotes_map = {}
    for i in range(0, len(nse_keys), 200):
        batch = nse_keys[i : i + 200]
        try:
            raw_quotes = kite.quote(batch)
            for key, q in raw_quotes.items():
                sym = key.replace("NSE:", "")
                ltp = float(q.get("last_price") or 0.0)
                prev_close = float(q.get("ohlc", {}).get("close") or 0.0)
                vol = int(q.get("volume") or 0)
                pct_chg = (
                    round((ltp - prev_close) / prev_close * 100, 2)
                    if prev_close > 0
                    else 0.0
                )
                quotes_map[sym] = {
                    "ltp": ltp,
                    "pct_change": pct_chg,
                    "volume": vol,
                }
        except Exception:
            pass
    return quotes_map


def _fetch_historical_safe(
    kite: KiteConnect,
    token: int,
    from_dt: datetime,
    to_dt: datetime,
    interval: str,
    retries: int = 3,
) -> pd.DataFrame:
    for attempt in range(retries):
        _kite_limiter.wait()
        try:
            records = kite.historical_data(
                instrument_token=token,
                from_date=from_dt,
                to_date=to_dt,
                interval=interval,
                continuous=False,
                oi=False,
            )
            if not records:
                return pd.DataFrame()

            df = pd.DataFrame(records)
            if "date" in df.columns:
                s = pd.to_datetime(df["date"])
                if getattr(s.dt, "tz", None) is not None:
                    if IST is not None:
                        s = s.dt.tz_convert(IST)
                    s = s.dt.tz_localize(None)
                df["date"] = s
                df = df.sort_values("date").reset_index(drop=True)
            return df
        except Exception as e:
            if "Too many requests" in str(e) and attempt < retries - 1:
                time.sleep(0.35 * (attempt + 1))
            else:
                return pd.DataFrame()
    return pd.DataFrame()


def fetch_symbol_data(
    kite: KiteConnect,
    symbol: str,
    token: int,
    quote_info: dict = None,
    need_15m: bool = False,
    need_day: bool = False,
    expected_closed_3m: datetime = None,
) -> dict:
    now = _now_ist()
    quote_info = quote_info or {}
    initial_ltp = float(quote_info.get("ltp") or 0.0)

    result = {
        "symbol": symbol,
        "token": token,
        "ltp": initial_ltp,
        "pct_change": quote_info.get("pct_change", 0.0),
        "day_volume": int(quote_info.get("volume") or 0),
        "df_3m": None,
        "df_15m": None,
        "3m": None,
        "15m": None,
        "day": None,
        "vol_3m": 0,
    }

    if initial_ltp > 0 and initial_ltp <= MIN_LTP_GATE:
        return result

    df_3m = _fetch_historical_safe(
        kite, token, now - timedelta(days=5), now, "3minute"
    )
    if df_3m.empty or len(df_3m) < 26:
        return result

    curr_3m_time = now.replace(
        minute=(now.minute // 3) * 3, second=0, microsecond=0
    )
    last_dt_3m = _to_naive_ist_ts(df_3m.iloc[-1]["date"])

    if last_dt_3m >= curr_3m_time and len(df_3m) > 1:
        closed_df_3m = df_3m.iloc[:-1].copy().reset_index(drop=True)
    else:
        closed_df_3m = df_3m.copy().reset_index(drop=True)

    # Verify the just-closed 3m candle has arrived from Kite if requested
    if expected_closed_3m is not None and not closed_df_3m.empty:
        latest_closed_dt = _to_naive_ist_ts(closed_df_3m.iloc[-1]["date"])
        if latest_closed_dt < expected_closed_3m:
            return result

    latest_close = float(closed_df_3m.iloc[-1].get("close") or 0.0)
    effective_ltp = initial_ltp if initial_ltp > 0 else latest_close
    if effective_ltp <= MIN_LTP_GATE:
        return result

    if result["ltp"] <= 0:
        result["ltp"] = latest_close

    full_3m_ind = indicators.compute_3m_indicators(closed_df_3m)
    if full_3m_ind.empty:
        return result

    latest_3m_vol = int(full_3m_ind.iloc[-1].get("volume", 0))
    result["vol_3m"] = latest_3m_vol
    result["df_3m"] = closed_df_3m.iloc[-150:].reset_index(drop=True)
    result["3m"] = full_3m_ind.iloc[-150:].reset_index(drop=True)

    if need_15m:
        df_15m = _fetch_historical_safe(
            kite, token, now - timedelta(days=7), now, "15minute"
        )
        if not df_15m.empty and len(df_15m) >= 22:
            curr_15m_time = now.replace(
                minute=(now.minute // 15) * 15, second=0, microsecond=0
            )
            last_dt_15m = _to_naive_ist_ts(df_15m.iloc[-1]["date"])

            if last_dt_15m >= curr_15m_time and len(df_15m) > 1:
                closed_df_15m = df_15m.iloc[:-1].copy().reset_index(drop=True)
            else:
                closed_df_15m = df_15m.copy().reset_index(drop=True)

            result["df_15m"] = closed_df_15m.iloc[-60:].reset_index(drop=True)
            result["15m"] = indicators.compute_15m_indicators(closed_df_15m)

    if need_day:
        df_day = _fetch_historical_safe(
            kite, token, now - timedelta(days=35), now, "day"
        )
        if not df_day.empty and len(df_day) >= 22:
            result["day"] = indicators.compute_daily_indicators(df_day)

    return result


def fetch_market_snapshot(
    kite: KiteConnect,
    universe: dict,
    direction: str = "ALL",
    need_15m: bool = False,
    need_day: bool = False,
    max_workers: int = 30,
    progress_callback=None,
) -> dict:
    quotes_map = fetch_bulk_quotes(kite, list(universe.keys()))
    if not quotes_map:
        time.sleep(0.5)
        quotes_map = fetch_bulk_quotes(kite, list(universe.keys()))

    filtered_universe = {}
    if quotes_map:
        for sym, tok in universe.items():
            q = quotes_map.get(sym)
            if not q:
                continue
            ltp = float(q.get("ltp") or 0.0)
            if ltp <= MIN_LTP_GATE:
                continue
            filtered_universe[sym] = tok
    else:
        filtered_universe = universe

    market_data = {}
    total = len(filtered_universe)
    completed = 0

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                fetch_symbol_data,
                kite,
                symbol,
                token,
                quotes_map.get(symbol, {}),
                need_15m,
                need_day,
            ): symbol
            for symbol, token in filtered_universe.items()
        }
        for future in as_completed(futures):
            symbol = futures[future]
            completed += 1
            try:
                data = future.result()
                if (
                    data["3m"] is not None
                    and float(data.get("ltp") or 0.0) > MIN_LTP_GATE
                ):
                    market_data[symbol] = data
            except Exception:
                pass
            if progress_callback:
                progress_callback(completed, total, symbol)

    return market_data


def refresh_matched_symbols(
    kite: KiteConnect,
    matched_symbols: list[str],
    universe: dict,
    quotes_map: dict,
    need_15m: bool = True,
    need_day: bool = False,
    max_workers: int = 5,
) -> dict:
    """
    Re-fetch official 3m/15m/day candles from Kite Historical API for matched
    symbols and verify the just-closed 3m candle has arrived.
    """
    now = _now_ist()
    curr_3m_time = now.replace(minute=(now.minute // 3) * 3, second=0, microsecond=0)
    expected_closed_3m = curr_3m_time - timedelta(minutes=3)

    unique_syms = [s for s in dict.fromkeys(matched_symbols) if s in universe]
    refreshed = {}
    if not unique_syms:
        return refreshed

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                fetch_symbol_data,
                kite,
                sym,
                universe[sym],
                quotes_map.get(sym, {}),
                need_15m,
                need_day,
                expected_closed_3m,
            ): sym
            for sym in unique_syms
        }
        for future in as_completed(futures):
            sym = futures[future]
            try:
                data = future.result()
                if data and data.get("3m") is not None:
                    refreshed[sym] = data
            except Exception:
                pass
    return refreshed
