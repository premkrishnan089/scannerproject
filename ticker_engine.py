# ticker_engine.py
from datetime import datetime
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


class LiveMarketEngine:
    def __init__(self, access_token: str = None):
        self.universe: dict[str, int] = {}
        self.token_to_symbol: dict[int, str] = {}
        self.tokens: list[int] = []
        self.market_data: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.candle_start_vol: dict[str, int] = {}
        self.candle_start_vol_15m: dict[str, int] = {}
        self._is_connected = False
        self._started = False

        token = access_token or config.get_access_token()
        self.kws = KiteTicker(config.API_KEY, token)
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

    def stop(self):
        try:
            self.kws.close()
        except Exception:
            pass
        self._is_connected = False
        self._started = False

    def update_universe(self, new_universe: dict, new_market_data: dict):
        self._initialize_closed_indicators(new_market_data)

        with self.lock:
            old_tokens = set(self.tokens)
            new_tokens = set(new_universe.values())

            to_unsubscribe = list(old_tokens - new_tokens)
            to_subscribe = list(new_tokens - old_tokens)

            for sym, data in new_market_data.items():
                if sym in self.market_data:
                    existing = self.market_data[sym]
                    data.setdefault("ltp", existing.get("ltp", 0.0))
                    data.setdefault("pct_change", existing.get("pct_change", 0.0))
                    data.setdefault("bid_qty", existing.get("bid_qty", 0))
                    data.setdefault("offer_qty", existing.get("offer_qty", 0))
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
        curr_3m_time = now.replace(
            minute=(now.minute // 3) * 3, second=0, microsecond=0
        )
        curr_15m_time = now.replace(
            minute=(now.minute // 15) * 15, second=0, microsecond=0
        )

        for sym, data in target_data.items():
            data.setdefault("bid_qty", 0)
            data.setdefault("offer_qty", 0)

            df_3m = data.get("df_3m")
            if isinstance(df_3m, pd.DataFrame) and not df_3m.empty:
                last_dt = pd.to_datetime(df_3m.iloc[-1]["date"]).replace(tzinfo=None)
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
                last_dt_15 = pd.to_datetime(df_15m.iloc[-1]["date"]).replace(tzinfo=None)
                closed_15m = (
                    df_15m.iloc[:-1].copy()
                    if last_dt_15 >= curr_15m_time and len(df_15m) > 1
                    else df_15m.copy()
                )
                if hasattr(indicators, "compute_15m_indicators"):
                    data["15m"] = indicators.compute_15m_indicators(closed_15m)
                else:
                    data["15m"] = indicators.compute_3m_indicators(closed_15m)

    def _flush_closed_candles(self):
        now = _now_ist()
        curr_3m_time = now.replace(
            minute=(now.minute // 3) * 3, second=0, microsecond=0
        )
        curr_15m_time = now.replace(
            minute=(now.minute // 15) * 15, second=0, microsecond=0
        )

        for sym, data in self.market_data.items():
            ltp = float(data.get("ltp", 0.0))
            day_vol = int(data.get("day_volume", 0))
            if ltp <= 0:
                continue

            df_3m = data.get("df_3m")
            if isinstance(df_3m, pd.DataFrame) and not df_3m.empty:
                last_dt = pd.to_datetime(df_3m.iloc[-1]["date"]).replace(tzinfo=None)
                if last_dt < curr_3m_time:
                    self._update_3m_closed_locked(sym, curr_3m_time, ltp, day_vol)

            df_15m = data.get("df_15m")
            if isinstance(df_15m, pd.DataFrame) and not df_15m.empty:
                last_dt_15 = pd.to_datetime(df_15m.iloc[-1]["date"]).replace(tzinfo=None)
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
        now = _now_ist()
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
                    if prev_close > 0
                    else 0.0
                )

                entry = self.market_data[symbol]
                entry["ltp"] = ltp
                entry["pct_change"] = pct_chg
                entry["day_volume"] = day_vol
                entry["bid_qty"] = total_buy_qty
                entry["offer_qty"] = total_sell_qty

                self._update_3m_closed_locked(symbol, candle_time_3m, ltp, day_vol)
                self._update_15m_closed_locked(symbol, candle_time_15m, ltp, day_vol)

    def _update_3m_closed_locked(
        self, symbol: str, candle_time: datetime, ltp: float, day_vol: int
    ):
        df = self.market_data[symbol].get("df_3m")
        if df is None or df.empty:
            return

        last_idx = df.index[-1]
        last_dt = pd.to_datetime(df.loc[last_idx, "date"]).replace(tzinfo=None)

        if last_dt == candle_time:
            df.loc[last_idx, "high"] = max(df.loc[last_idx, "high"], ltp)
            df.loc[last_idx, "low"] = min(df.loc[last_idx, "low"], ltp)
            df.loc[last_idx, "close"] = ltp

            if symbol not in self.candle_start_vol:
                existing_vol = int(df.loc[last_idx, "volume"])
                self.candle_start_vol[symbol] = max(0, day_vol - existing_vol)

            current_3m_vol = max(0, day_vol - self.candle_start_vol[symbol])
            df.loc[last_idx, "volume"] = current_3m_vol
        else:
            closed_df = df.copy()
            self.market_data[symbol]["3m"] = indicators.compute_3m_indicators(
                closed_df
            )
            self.market_data[symbol]["vol_3m"] = int(closed_df.iloc[-1]["volume"])

            self.candle_start_vol[symbol] = day_vol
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
        last_dt = pd.to_datetime(df_15.loc[last_idx, "date"]).replace(tzinfo=None)

        if last_dt == candle_time:
            df_15.loc[last_idx, "high"] = max(df_15.loc[last_idx, "high"], ltp)
            df_15.loc[last_idx, "low"] = min(df_15.loc[last_idx, "low"], ltp)
            df_15.loc[last_idx, "close"] = ltp

            if symbol not in self.candle_start_vol_15m:
                existing_vol = int(df_15.loc[last_idx, "volume"])
                self.candle_start_vol_15m[symbol] = max(0, day_vol - existing_vol)

            df_15.loc[last_idx, "volume"] = max(
                0, day_vol - self.candle_start_vol_15m[symbol]
            )
        else:
            closed_15 = df_15.copy()
            if hasattr(indicators, "compute_15m_indicators"):
                self.market_data[symbol]["15m"] = indicators.compute_15m_indicators(
                    closed_15
                )
            else:
                self.market_data[symbol]["15m"] = indicators.compute_3m_indicators(
                    closed_15
                )

            self.candle_start_vol_15m[symbol] = day_vol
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

    def get_snapshot(self) -> dict[str, dict]:
        with self.lock:
            self._flush_closed_candles()
            return {
                sym: {
                    "ltp": d.get("ltp", 0.0),
                    "pct_change": d.get("pct_change", 0.0),
                    "day_volume": d.get("day_volume", 0),
                    "bid_qty": d.get("bid_qty", 0),
                    "offer_qty": d.get("offer_qty", 0),
                    "vol_3m": d.get("vol_3m", 0),
                    "3m": d.get("3m"),
                    "15m": d.get("15m"),
                    "day": d.get("day"),
                }
                for sym, d in self.market_data.items()
            }
