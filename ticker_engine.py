# ticker_engine.py — Closed-Candle Indicator Lock &amp; Live Market Depth Volume Engine (IST, Closed-Candle &amp; SMA Safe)
from datetime import datetime, time as dt_time
import threading

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = None

import config
import indicator as indicators
from kiteconnect import KiteTicker
import pandas as pd


def _now_ist() -&gt; datetime:
    if IST is not None:
        return datetime.now(IST).replace(tzinfo=None)
    return datetime.now()


def _to_naive_ist(ts) -&gt; datetime:
    """Normalizes aware/naive timestamps (UTC/GMT or IST) into naive IST wall-clock datetime."""
    dt = pd.to_datetime(ts)
    if getattr(dt, "tzinfo", None) is not None:
        if IST is not None:
            dt = dt.tz_convert(IST)
        dt = dt.tz_localize(None)
    return dt.to_pydatetime()


class LiveMarketEngine:

    def __init__(self, universe: dict, base_data: dict, access_token: str | None = None):
        self.universe = universe
        self.token_to_symbol = {tok: sym for sym, tok in universe.items()}
        self.tokens = list(universe.values())
        self.market_data = base_data
        self.lock = threading.Lock()
        self.candle_start_vol = {}
        self.candle_start_vol_15m = {}

        # Compute initial closed-candle indicators immediately on startup
        self._initialize_closed_indicators()

        token = (access_token or getattr(config, "ACCESS_TOKEN", "") or "").strip()
        self.kws = KiteTicker(config.API_KEY, token)
        self.kws.on_ticks = self._on_ticks
        self.kws.on_connect = self._on_connect
        self.kws.on_close = self._on_close
        self.kws.on_error = self._on_error

    def _normalize_df_dates(self, df: pd.DataFrame) -&gt; pd.DataFrame:
        """Converts all candle timestamps in df['date'] to naive IST so comparisons never mismatch."""
        out = df.copy()
        s = pd.to_datetime(out["date"])
        if getattr(s.dt, "tz", None) is not None:
            if IST is not None:
                s = s.dt.tz_convert(IST)
            s = s.dt.tz_localize(None)
        out["date"] = s
        return out

    def _initialize_closed_indicators(self):
        """
        Ensures indicators and vol_sma_20 on startup are computed strictly up to
        the last COMPLETED candle, dropping any in-progress current candle.
        """
        now = _now_ist()
        curr_3m_time = now.replace(
            minute=(now.minute // 3) * 3, second=0, microsecond=0
        )
        curr_15m_time = now.replace(
            minute=(now.minute // 15) * 15, second=0, microsecond=0
        )

        for sym, data in self.market_data.items():
            data.setdefault("bid_qty", 0)
            data.setdefault("offer_qty", 0)

            df_3m = data.get("df_3m")
            if isinstance(df_3m, pd.DataFrame) and not df_3m.empty:
                df_3m = self._normalize_df_dates(df_3m)
                data["df_3m"] = df_3m
                last_dt = _to_naive_ist(df_3m.iloc[-1]["date"])
                closed_3m = (
                    df_3m.iloc[:-1].copy()
                    if last_dt &gt;= curr_3m_time and len(df_3m) &gt; 1
                    else df_3m.copy()
                )
                data["3m"] = indicators.compute_3m_indicators(closed_3m)
                if not closed_3m.empty:
                    data["vol_3m"] = int(closed_3m.iloc[-1]["volume"])

            df_15m = data.get("df_15m")
            if isinstance(df_15m, pd.DataFrame) and not df_15m.empty:
                df_15m = self._normalize_df_dates(df_15m)
                data["df_15m"] = df_15m
                last_dt_15 = _to_naive_ist(df_15m.iloc[-1]["date"])
                closed_15m = (
                    df_15m.iloc[:-1].copy()
                    if last_dt_15 &gt;= curr_15m_time and len(df_15m) &gt; 1
                    else df_15m.copy()
                )
                if hasattr(indicators, "compute_15m_indicators"):
                    data["15m"] = indicators.compute_15m_indicators(closed_15m)
                else:
                    data["15m"] = indicators.compute_3m_indicators(closed_15m)

    def _flush_closed_candles(self):
        """
        Forces any candle whose time window has ended to close and lock its indicators
        (including vol_sma_20) before a scheduled scan runs, even if a stock had no tick at :00.
        """
        now = _now_ist()
        if not (dt_time(9, 15) &lt;= now.time() &lt;= dt_time(15, 30)):
            return

        curr_3m_time = now.replace(
            minute=(now.minute // 3) * 3, second=0, microsecond=0
        )
        curr_15m_time = now.replace(
            minute=(now.minute // 15) * 15, second=0, microsecond=0
        )

        for sym, data in self.market_data.items():
            ltp = float(data.get("ltp", 0.0))
            day_vol = int(data.get("day_volume", 0))
            if ltp &lt;= 0:
                continue

            df_3m = data.get("df_3m")
            if isinstance(df_3m, pd.DataFrame) and not df_3m.empty:
                last_dt = _to_naive_ist(df_3m.iloc[-1]["date"])
                if last_dt &lt; curr_3m_time:
                    self._update_3m_closed_locked(sym, curr_3m_time, ltp, day_vol)

            df_15m = data.get("df_15m")
            if isinstance(df_15m, pd.DataFrame) and not df_15m.empty:
                last_dt_15 = _to_naive_ist(df_15m.iloc[-1]["date"])
                if last_dt_15 &lt; curr_15m_time:
                    self._update_15m_closed_locked(sym, curr_15m_time, ltp, day_vol)

    def _on_connect(self, ws, response):
        if self.tokens:
            ws.subscribe(self.tokens)
            ws.set_mode(ws.MODE_FULL, self.tokens)

    def _on_ticks(self, ws, ticks):
        now = _now_ist()
        if not (dt_time(9, 15) &lt;= now.time() &lt;= dt_time(15, 30)):
            return

        candle_time_3m = now.replace(
            minute=(now.minute // 3) * 3, second=0, microsecond=0
        )
        candle_time_15m = now.replace(
            minute=(now.minute // 15) * 15, second=0, microsecond=0
        )

        with self.lock:
            for tick in ticks:
                token = tick.get("instrument_token")
                symbol = self.token_to_symbol.get(token)
                if not symbol or symbol not in self.market_data:
                    continue

                ltp = float(tick.get("last_price", 0.0))
                ohlc = tick.get("ohlc", {})
                prev_close = float(ohlc.get("close", 0.0))
                day_vol = int(tick.get("volume_traded", 0))

                total_buy_qty = int(tick.get("total_buy_quantity", 0))
                total_sell_qty = int(tick.get("total_sell_quantity", 0))

                if total_buy_qty == 0 and total_sell_qty == 0:
                    depth = tick.get("depth", {})
                    total_buy_qty = sum(
                        int(lvl.get("quantity", 0)) for lvl in depth.get("buy", [])
                    )
                    total_sell_qty = sum(
                        int(lvl.get("quantity", 0)) for lvl in depth.get("sell", [])
                    )

                pct_chg = (
                    round((ltp - prev_close) / prev_close * 100, 2)
                    if prev_close &gt; 0
                    else 0.0
                )

                self.market_data[symbol]["ltp"] = ltp
                self.market_data[symbol]["pct_change"] = pct_chg
                self.market_data[symbol]["day_volume"] = day_vol
                self.market_data[symbol]["bid_qty"] = total_buy_qty
                self.market_data[symbol]["offer_qty"] = total_sell_qty

                self._update_3m_closed_locked(symbol, candle_time_3m, ltp, day_vol)
                self._update_15m_closed_locked(symbol, candle_time_15m, ltp, day_vol)

    def _update_3m_closed_locked(
        self, symbol: str, candle_time: datetime, ltp: float, day_vol: int
    ):
        df = self.market_data[symbol].get("df_3m")
        if df is None or df.empty:
            return

        last_idx = df.index[-1]
        last_dt = _to_naive_ist(df.loc[last_idx, "date"])

        if last_dt == candle_time:
            df.loc[last_idx, "high"] = max(df.loc[last_idx, "high"], ltp)
            df.loc[last_idx, "low"] = min(df.loc[last_idx, "low"], ltp)
            df.loc[last_idx, "close"] = ltp

            if symbol not in self.candle_start_vol and day_vol &gt; 0:
                existing_vol = int(df.loc[last_idx, "volume"])
                self.candle_start_vol[symbol] = max(0, day_vol - existing_vol)

            if symbol in self.candle_start_vol and day_vol &gt;= self.candle_start_vol[symbol]:
                current_3m_vol = max(0, day_vol - self.candle_start_vol[symbol])
                df.loc[last_idx, "volume"] = current_3m_vol
        elif last_dt &lt; candle_time:
            closed_df = df.copy()
            computed_3m = indicators.compute_3m_indicators(closed_df)
            self.market_data[symbol]["3m"] = computed_3m

            closed_bar = closed_df.iloc[-1]
            closed_vol = int(closed_bar["volume"])
            self.market_data[symbol]["vol_3m"] = closed_vol

            if day_vol &gt; 0:
                self.candle_start_vol[symbol] = day_vol
            else:
                self.candle_start_vol.pop(symbol, None)

            new_row = pd.DataFrame([{
                "date": candle_time,
                "open": ltp,
                "high": ltp,
                "low": ltp,
                "close": ltp,
                "volume": 0,
            }])
            self.market_data[symbol]["df_3m"] = pd.concat(
                [df, new_row], ignore_index=True
            ).iloc[-60:]

    def _update_15m_closed_locked(
        self, symbol: str, candle_time: datetime, ltp: float, day_vol: int
    ):
        df_15 = self.market_data[symbol].get("df_15m")
        if df_15 is None or df_15.empty:
            return

        last_idx = df_15.index[-1]
        last_dt = _to_naive_ist(df_15.loc[last_idx, "date"])

        if last_dt == candle_time:
            df_15.loc[last_idx, "high"] = max(df_15.loc[last_idx, "high"], ltp)
            df_15.loc[last_idx, "low"] = min(df_15.loc[last_idx, "low"], ltp)
            df_15.loc[last_idx, "close"] = ltp

            if symbol not in self.candle_start_vol_15m and day_vol &gt; 0:
                existing_vol = int(df_15.loc[last_idx, "volume"])
                self.candle_start_vol_15m[symbol] = max(0, day_vol - existing_vol)

            if symbol in self.candle_start_vol_15m and day_vol &gt;= self.candle_start_vol_15m[symbol]:
                df_15.loc[last_idx, "volume"] = max(
                    0, day_vol - self.candle_start_vol_15m[symbol]
                )
        elif last_dt &lt; candle_time:
            closed_15 = df_15.copy()
            if hasattr(indicators, "compute_15m_indicators"):
                self.market_data[symbol]["15m"] = indicators.compute_15m_indicators(
                    closed_15
                )
            else:
                self.market_data[symbol]["15m"] = indicators.compute_3m_indicators(
                    closed_15
                )

            if day_vol &gt; 0:
                self.candle_start_vol_15m[symbol] = day_vol
            else:
                self.candle_start_vol_15m.pop(symbol, None)

            new_row = pd.DataFrame([{
                "date": candle_time,
                "open": ltp,
                "high": ltp,
                "low": ltp,
                "close": ltp,
                "volume": 0,
            }])
            self.market_data[symbol]["df_15m"] = pd.concat(
                [df_15, new_row], ignore_index=True
            ).iloc[-60:]

    def _on_close(self, ws, code, reason):
        pass

    def _on_error(self, ws, code, reason):
        pass

    def start(self):
        thread = threading.Thread(
            target=self.kws.connect, kwargs={"threaded": True}, daemon=True
        )
        thread.start()

    def get_snapshot(self) -&gt; dict:
        """
        Flushes closed candles and returns a snapshot where df_3m / df_15m
        end strictly on the last CLOSED candle so downstream scanners never
        read the newly opened 0-volume current candle for vol_3m or vol_sma_20.
        """
        with self.lock:
            self._flush_closed_candles()
            now = _now_ist()
            curr_3m_time = now.replace(
                minute=(now.minute // 3) * 3, second=0, microsecond=0
            )
            curr_15m_time = now.replace(
                minute=(now.minute // 15) * 15, second=0, microsecond=0
            )

            snapshot = {}
            for sym, data in self.market_data.items():
                entry = dict(data)
                df_3m = entry.get("df_3m")
                if isinstance(df_3m, pd.DataFrame) and len(df_3m) &gt; 1:
                    last_dt = _to_naive_ist(df_3m.iloc[-1]["date"])
                    if last_dt &gt;= curr_3m_time:
                        closed_3m = df_3m.iloc[:-1].copy()
                        entry["df_3m"] = closed_3m
                        entry["vol_3m"] = int(closed_3m.iloc[-1]["volume"])
                        entry["3m"] = indicators.compute_3m_indicators(closed_3m)

                df_15m = entry.get("df_15m")
                if isinstance(df_15m, pd.DataFrame) and len(df_15m) &gt; 1:
                    last_dt_15 = _to_naive_ist(df_15m.iloc[-1]["date"])
                    if last_dt_15 &gt;= curr_15m_time:
                        closed_15m = df_15m.iloc[:-1].copy()
                        entry["df_15m"] = closed_15m
                        if hasattr(indicators, "compute_15m_indicators"):
                            entry["15m"] = indicators.compute_15m_indicators(closed_15m)
                        else:
                            entry["15m"] = indicators.compute_3m_indicators(closed_15m)

                snapshot[sym] = entry
            return snapshot
