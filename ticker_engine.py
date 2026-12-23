# ticker_engine.py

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


def _now_ist() -> datetime:
    if IST is not None:
        return datetime.now(IST).replace(tzinfo=None)
    return datetime.now()


def _to_naive_ist(ts) -> datetime:
    dt = pd.to_datetime(ts)
    if getattr(dt, "tzinfo", None) is not None:
        if IST is not None:
            dt = dt.tz_convert(IST)
        dt = dt.tz_localize(None)
    return dt.to_pydatetime()


class LiveMarketEngine:
    def __init__(self):
        self.universe: dict[str, int] = {}
        self.token_to_symbol: dict[int, str] = {}
        self.tokens: list[int] = []
        self.market_data: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.candle_start_vol: dict[str, int] = {}
        self.candle_start_vol_15m: dict[str, int] = {}
        self._is_connected = False
        self._started = False

        self.kws = KiteTicker(config.API_KEY, config.ACCESS_TOKEN)
        self.kws.on_ticks = self._on_ticks
        self.kws.on_connect = self._on_connect
        self.kws.on_close = self._on_close
        self.kws.on_error = self._on_error

    def start(self):
        if self._started:
            return
        self._started = True
        thread = threading.Thread(
            target=self.kws.connect, kwargs={"threaded": True}, daemon=True
        )
        thread.start()

    def _normalize_df_dates(self, df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        s = pd.to_datetime(out["date"])
        if getattr(s.dt, "tz", None) is not None:
            if IST is not None:
                s = s.dt.tz_convert(IST)
            s = s.dt.tz_localize(None)
        out["date"] = s
        return out

    def update_universe(self, new_universe: dict, new_market_data: dict):
        to_init = {}
        for sym, data in new_market_data.items():
            if (
                sym not in self.market_data
                or data.get("3m") is None
                or data.get("15m") is None
            ):
                to_init[sym] = data
        if to_init:
            self._initialize_closed_indicators(to_init)

        with self.lock:
            old_tokens = set(self.tokens)
            new_tokens = set(new_universe.values())
            to_unsubscribe = list(old_tokens - new_tokens)
            to_subscribe = list(new_tokens - old_tokens)

            for sym, data in new_market_data.items():
                old = self.market_data.get(sym)
                if old is not None:
                    if old is not data:
                        self.candle_start_vol.pop(sym, None)
                        self.candle_start_vol_15m.pop(sym, None)
                    data.setdefault("ltp", old.get("ltp", 0.0))
                    data.setdefault("pct_change", old.get("pct_change", 0.0))
                    data.setdefault("bid_qty", old.get("bid_qty", 0))
                    data.setdefault("offer_qty", old.get("offer_qty", 0))
                self.market_data[sym] = data

            stale_syms = set(self.market_data.keys()) - set(new_universe.keys())
            for sym in stale_syms:
                self.market_data.pop(sym, None)
                self.candle_start_vol.pop(sym, None)
                self.candle_start_vol_15m.pop(sym, None)

            self.universe = dict(new_universe)
            self.token_to_symbol = {tok: sym for sym, tok in new_universe.items()}
            self.tokens = list(new_tokens)

            if self._is_connected:
                try:
                    if to_unsubscribe:
                        self.kws.unsubscribe(to_unsubscribe)
                    if to_subscribe:
                        self.kws.subscribe(to_subscribe)
                        self.kws.set_mode(self.kws.MODE_FULL, to_subscribe)
                except Exception:
                    pass

    def _initialize_closed_indicators(self, target_data: dict):
        now = _now_ist()
        curr_3m_time = now.replace(minute=(now.minute // 3) * 3, second=0, microsecond=0)
        curr_15m_time = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)

        for sym, data in target_data.items():
            data.setdefault("bid_qty", 0)
            data.setdefault("offer_qty", 0)

            df_3m = data.get("df_3m")
            if isinstance(df_3m, pd.DataFrame) and not df_3m.empty:
                df_3m = self._normalize_df_dates(df_3m)
                data["df_3m"] = df_3m
                last_dt = df_3m.iloc[-1]["date"]
                if hasattr(last_dt, "to_pydatetime"):
                    last_dt = last_dt.to_pydatetime()
                closed_3m = (
                    df_3m.iloc[:-1].copy()
                    if last_dt >= curr_3m_time and len(df_3m) > 1
                    else df_3m.copy()
                )
                data["3m"] = indicators.compute_3m_indicators(closed_3m)
                if not closed_3m.empty:
                    data["vol_3m"] = int(closed_3m.iloc[-1]["volume"])

            df_15m = data.get("df_15m")
            if isinstance(df_15m, pd.DataFrame) and not df_15m.empty:
                df_15m = self._normalize_df_dates(df_15m)
                data["df_15m"] = df_15m
                last_dt_15 = df_15m.iloc[-1]["date"]
                if hasattr(last_dt_15, "to_pydatetime"):
                    last_dt_15 = last_dt_15.to_pydatetime()
                closed_15m = (
                    df_15m.iloc[:-1].copy()
                    if last_dt_15 >= curr_15m_time and len(df_15m) > 1
                    else df_15m.copy()
                )
                if hasattr(indicators, "compute_15m_indicators"):
                    data["15m"] = indicators.compute_15m_indicators(closed_15m)
                else:
                    data["15m"] = indicators.compute_3m_indicators(closed_15m)

    def _flush_closed_candles_locked(self, now: datetime):
        if not (dt_time(9, 15) <= now.time() <= dt_time(15, 30)):
            return
        curr_3m_time = now.replace(minute=(now.minute // 3) * 3, second=0, microsecond=0)
        curr_15m_time = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)

        for sym, data in self.market_data.items():
            ltp = float(data.get("ltp", 0.0))
            day_vol = int(data.get("day_volume", 0))
            if ltp <= 0:
                continue

            df_3m = data.get("df_3m")
            if isinstance(df_3m, pd.DataFrame) and not df_3m.empty:
                last_dt = df_3m.iloc[-1]["date"]
                if hasattr(last_dt, "to_pydatetime"):
                    last_dt = last_dt.to_pydatetime()
                if last_dt < curr_3m_time:
                    self._update_3m_closed_locked(sym, curr_3m_time, ltp, day_vol)

            df_15m = data.get("df_15m")
            if isinstance(df_15m, pd.DataFrame) and not df_15m.empty:
                last_dt_15 = df_15m.iloc[-1]["date"]
                if hasattr(last_dt_15, "to_pydatetime"):
                    last_dt_15 = last_dt_15.to_pydatetime()
                if last_dt_15 < curr_15m_time:
                    self._update_15m_closed_locked(sym, curr_15m_time, ltp, day_vol)

    def _on_connect(self, ws, response):
        self._is_connected = True
        with self.lock:
            tokens_snapshot = list(self.tokens)
        if tokens_snapshot:
            ws.subscribe(tokens_snapshot)
            ws.set_mode(ws.MODE_FULL, tokens_snapshot)

    def _on_ticks(self, ws, ticks):
        fallback_now = _now_ist()
        if not (dt_time(9, 15) <= fallback_now.time() <= dt_time(15, 30)):
            return

        with self.lock:
            for tick in ticks:
                token = tick.get("instrument_token")
                symbol = self.token_to_symbol.get(token)
                if not symbol or symbol not in self.market_data:
                    continue

                raw_ts = tick.get("exchange_timestamp") or tick.get("last_trade_time")
                if raw_ts is not None and IST is not None:
                    tick_dt = raw_ts.astimezone(IST).replace(tzinfo=None)
                elif raw_ts is not None:
                    tick_dt = _to_naive_ist(raw_ts)
                else:
                    tick_dt = fallback_now

                if not (dt_time(9, 15) <= tick_dt.time() <= dt_time(15, 30)):
                    continue

                candle_time_3m = tick_dt.replace(
                    minute=(tick_dt.minute // 3) * 3, second=0, microsecond=0
                )
                candle_time_15m = tick_dt.replace(
                    minute=(tick_dt.minute // 15) * 15, second=0, microsecond=0
                )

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
                    if prev_close > 0
                    else 0.0
                )

                entry = self.market_data[symbol]
                entry["ltp"] = ltp
                entry["pct_change"] = pct_chg
                if day_vol > 0:
                    entry["day_volume"] = day_vol
                entry["bid_qty"] = total_buy_qty
                entry["offer_qty"] = total_sell_qty

                self._update_3m_closed_locked(
                    symbol, candle_time_3m, ltp, entry.get("day_volume", 0)
                )
                self._update_15m_closed_locked(
                    symbol, candle_time_15m, ltp, entry.get("day_volume", 0)
                )

    def _update_3m_closed_locked(
        self, symbol: str, candle_time: datetime, ltp: float, day_vol: int
    ):
        df = self.market_data[symbol].get("df_3m")
        if df is None or df.empty:
            return
        last_idx = df.index[-1]
        last_dt = df.loc[last_idx, "date"]
        if hasattr(last_dt, "to_pydatetime"):
            last_dt = last_dt.to_pydatetime()

        if last_dt == candle_time:
            df.loc[last_idx, "high"] = max(df.loc[last_idx, "high"], ltp)
            df.loc[last_idx, "low"] = min(df.loc[last_idx, "low"], ltp)
            df.loc[last_idx, "close"] = ltp
            if day_vol > 0:
                if (
                    symbol not in self.candle_start_vol
                    or self.candle_start_vol[symbol] <= 0
                ):
                    existing_vol = int(df.loc[last_idx, "volume"])
                    self.candle_start_vol[symbol] = max(0, day_vol - existing_vol)
                df.loc[last_idx, "volume"] = max(
                    0, day_vol - self.candle_start_vol[symbol]
                )
        elif last_dt < candle_time:
            closed_df = df.copy()
            self.market_data[symbol]["vol_3m"] = int(closed_df.iloc[-1]["volume"])
            self.market_data[symbol]["3m"] = indicators.compute_3m_indicators(closed_df)
            if day_vol > 0:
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
            ).iloc[-150:]

    def _update_15m_closed_locked(
        self, symbol: str, candle_time: datetime, ltp: float, day_vol: int
    ):
        df_15 = self.market_data[symbol].get("df_15m")
        if df_15 is None or df_15.empty:
            return
        last_idx = df_15.index[-1]
        last_dt = df_15.loc[last_idx, "date"]
        if hasattr(last_dt, "to_pydatetime"):
            last_dt = last_dt.to_pydatetime()

        if last_dt == candle_time:
            df_15.loc[last_idx, "high"] = max(df_15.loc[last_idx, "high"], ltp)
            df_15.loc[last_idx, "low"] = min(df_15.loc[last_idx, "low"], ltp)
            df_15.loc[last_idx, "close"] = ltp
            if day_vol > 0:
                if (
                    symbol not in self.candle_start_vol_15m
                    or self.candle_start_vol_15m[symbol] <= 0
                ):
                    existing_vol = int(df_15.loc[last_idx, "volume"])
                    self.candle_start_vol_15m[symbol] = max(0, day_vol - existing_vol)
                df_15.loc[last_idx, "volume"] = max(
                    0, day_vol - self.candle_start_vol_15m[symbol]
                )
        elif last_dt < candle_time:
            closed_15 = df_15.copy()
            if hasattr(indicators, "compute_15m_indicators"):
                self.market_data[symbol]["15m"] = indicators.compute_15m_indicators(
                    closed_15
                )
            else:
                self.market_data[symbol]["15m"] = indicators.compute_3m_indicators(
                    closed_15
                )
            if day_vol > 0:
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
        self._is_connected = False

    def _on_error(self, ws, code, reason):
        pass

    def _merge_keeping_forming(
        self,
        old_df: pd.DataFrame,
        official_closed_df: pd.DataFrame,
        curr_bucket_time: datetime,
        max_len: int,
    ) -> pd.DataFrame:
        """Replace closed candles with official data while keeping the currently forming candle."""
        if old_df is None or old_df.empty:
            return official_closed_df.iloc[-max_len:].reset_index(drop=True)
        forming_rows = old_df[old_df["date"] >= curr_bucket_time]
        if not forming_rows.empty:
            merged = pd.concat([official_closed_df, forming_rows], ignore_index=True)
            return merged.iloc[-max_len:].reset_index(drop=True)
        return official_closed_df.iloc[-max_len:].reset_index(drop=True)

    def sync_official_candles(self, refreshed_data: dict[str, dict]):
        """Update closed candles from Historical API while preserving forming candles & volumes."""
        now = _now_ist()
        curr_3m_time = now.replace(minute=(now.minute // 3) * 3, second=0, microsecond=0)
        curr_15m_time = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)

        with self.lock:
            for sym, new_entry in refreshed_data.items():
                if sym not in self.market_data:
                    continue
                old = self.market_data[sym]

                if new_entry.get("df_3m") is not None:
                    old["df_3m"] = self._merge_keeping_forming(
                        old.get("df_3m"), new_entry["df_3m"], curr_3m_time, 150
                    )
                if new_entry.get("df_15m") is not None:
                    old["df_15m"] = self._merge_keeping_forming(
                        old.get("df_15m"), new_entry["df_15m"], curr_15m_time, 60
                    )

                for k in ("3m", "15m", "day", "vol_3m"):
                    if new_entry.get(k) is not None:
                        old[k] = new_entry[k]

    def get_snapshot(self) -> dict[str, dict]:
        now = _now_ist()
        curr_3m_time = now.replace(minute=(now.minute // 3) * 3, second=0, microsecond=0)
        curr_15m_time = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)

        with self.lock:
            self._flush_closed_candles_locked(now)
            raw_copy = {}
            for sym, data in self.market_data.items():
                entry = dict(data)
                if isinstance(entry.get("df_3m"), pd.DataFrame):
                    entry["df_3m"] = entry["df_3m"].copy()
                if isinstance(entry.get("df_15m"), pd.DataFrame):
                    entry["df_15m"] = entry["df_15m"].copy()
                raw_copy[sym] = entry

        snapshot = {}
        for sym, entry in raw_copy.items():
            df_3m = entry.get("df_3m")
            if isinstance(df_3m, pd.DataFrame) and len(df_3m) > 1:
                last_dt = df_3m.iloc[-1]["date"]
                if hasattr(last_dt, "to_pydatetime"):
                    last_dt = last_dt.to_pydatetime()
                if last_dt >= curr_3m_time:
                    closed_3m = df_3m.iloc[:-1].copy()
                    ind = entry.get("3m")
                    if not (
                        isinstance(ind, pd.DataFrame)
                        and len(ind) > 0
                        and ind.iloc[-1]["date"] == closed_3m.iloc[-1]["date"]
                    ):
                        ind = indicators.compute_3m_indicators(closed_3m)
                    entry["df_3m"] = closed_3m
                    entry["vol_3m"] = int(closed_3m.iloc[-1]["volume"])
                    entry["3m"] = ind

            df_15m = entry.get("df_15m")
            if isinstance(df_15m, pd.DataFrame) and len(df_15m) > 1:
                last_dt_15 = df_15m.iloc[-1]["date"]
                if hasattr(last_dt_15, "to_pydatetime"):
                    last_dt_15 = last_dt_15.to_pydatetime()
                if last_dt_15 >= curr_15m_time:
                    closed_15m = df_15m.iloc[:-1].copy()
                    ind_15 = entry.get("15m")
                    if not (
                        isinstance(ind_15, pd.DataFrame)
                        and len(ind_15) > 0
                        and ind_15.iloc[-1]["date"] == closed_15m.iloc[-1]["date"]
                    ):
                        if hasattr(indicators, "compute_15m_indicators"):
                            ind_15 = indicators.compute_15m_indicators(closed_15m)
                        else:
                            ind_15 = indicators.compute_3m_indicators(closed_15m)
                    entry["df_15m"] = closed_15m
                    entry["15m"] = ind_15

            snapshot[sym] = entry
        return snapshot
