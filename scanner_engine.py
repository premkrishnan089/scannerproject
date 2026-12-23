# scanner_engine.py

from datetime import datetime, time as dt_time

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = None

import numpy as np
import pandas as pd

SCANNER_CATALOG = [
    {"id": 1, "name": "First CE", "side": "CE", "needs_15m": True, "needs_day": False},
    {"id": 2, "name": "First PE", "side": "PE", "needs_15m": True, "needs_day": False},
    {"id": 3, "name": "Third CE", "side": "CE", "needs_15m": True, "needs_day": False},
    {"id": 4, "name": "Third PE", "side": "PE", "needs_15m": True, "needs_day": False},
    {"id": 5, "name": "Third CE Plus", "side": "CE", "needs_15m": True, "needs_day": False},
    {"id": 6, "name": "Third PE Plus", "side": "PE", "needs_15m": True, "needs_day": False},
    {"id": 7, "name": "Volume Breaker", "side": "CE", "needs_15m": True, "needs_day": True},
    {"id": 8, "name": "Volume Break Down", "side": "PE", "needs_15m": True, "needs_day": True},
]

PRIMARY_SCANNERS = {
    "First CE",
    "First PE",
    "Third CE Plus",
    "Third PE Plus",
    "Volume Breaker",
    "Volume Break Down",
}
SECONDARY_SCANNERS = {"Third CE", "Third PE"}
FIRST_SCANNERS_CUTOFF = dt_time(11, 0, 59)


def _now_ist_time() -> dt_time:
    if IST is not None:
        return datetime.now(IST).time()
    return datetime.now().time()


def is_first_scanner_window() -> bool:
    return _now_ist_time() <= FIRST_SCANNERS_CUTOFF


def _format_candle_time(raw_dt) -> str:
    if raw_dt is None:
        return ""
    if isinstance(raw_dt, (pd.Timestamp, datetime)):
        return raw_dt.strftime("%H:%M")
    try:
        return pd.to_datetime(raw_dt).strftime("%H:%M")
    except Exception:
        return str(raw_dt)


def _extract_latest_values(
    stock_data: dict, need_day: bool = False
) -> dict | None:
    df_3m = (
        stock_data.get("3m")
        if stock_data.get("3m") is not None
        else stock_data.get("df_3m")
    )
    df_15m = (
        stock_data.get("15m")
        if stock_data.get("15m") is not None
        else stock_data.get("df_15m")
    )

    if not isinstance(df_3m, pd.DataFrame) or len(df_3m) < 2:
        return None
    if not isinstance(df_15m, pd.DataFrame) or len(df_15m) < 2:
        return None

    c3 = df_3m.iloc[-1]
    c15 = df_15m.iloc[-1]

    # Extract 3m candle timestamp (supports 'date' column or DatetimeIndex)
    raw_c3_time = None
    if "date" in df_3m.columns:
        raw_c3_time = c3["date"]
    elif "timestamp" in df_3m.columns:
        raw_c3_time = c3["timestamp"]
    else:
        raw_c3_time = df_3m.index[-1]
    candle_time_3m = _format_candle_time(raw_c3_time)

    close_3m = float(c3["close"])
    ltp = stock_data.get("ltp")
    live_ltp = (
        float(ltp) if (ltp is not None and float(ltp) > 0) else close_3m
    )

    # Pre-filter: skip stocks with LTP of 100 or below
    if live_ltp <= 100.0:
        return None

    required_3m = ["vwap", "ema_9", "ema_21", "vol_sma_20"]
    required_15m = ["vwap", "ema_9", "ema_21"]
    if not all(col in df_3m.columns for col in required_3m):
        return None
    if not all(col in df_15m.columns for col in required_15m):
        return None

    if "vol_sma_20" in df_15m.columns and pd.notna(c15["vol_sma_20"]):
        vsma15 = float(c15["vol_sma_20"])
    else:
        vsma15 = float(df_15m["volume"].tail(20).mean())

    # Prefer cached ORB levels from stock_data (saved at 09:30), fallback to df_3m
    if stock_data.get("orb_high") is not None and stock_data.get("orb_low") is not None:
        orb_high = float(stock_data["orb_high"])
        orb_low = float(stock_data["orb_low"])
    elif "orb_high_15m" in df_3m.columns and pd.notna(c3["orb_high_15m"]):
        orb_high = float(c3["orb_high_15m"])
        orb_low = float(c3["orb_low_15m"])
    else:
        orb_high = float(df_15m.iloc[-1]["high"])
        orb_low = float(df_15m.iloc[-1]["low"])

    close_15m = float(c15["close"])
    vol_3m = float(c3["volume"])
    vol_15m = float(c15["volume"])
    pct_chg = float(stock_data.get("pct_change") or 0.0)

    vals = {
        "live_ltp": live_ltp,
        "pct_change": pct_chg,
        "close_3m": close_3m,
        "candle_time_3m": candle_time_3m,
        "vwap_3m": float(c3["vwap"]),
        "ema9_3m": float(c3["ema_9"]),
        "ema21_3m": float(c3["ema_21"]),
        "vol_3m": vol_3m,
        "vol_sma20_3m": float(c3["vol_sma_20"]),
        "close_15m": close_15m,
        "vwap_15m": float(c15["vwap"]),
        "ema9_15m": float(c15["ema_9"]),
        "ema21_15m": float(c15["ema_21"]),
        "vol_15m": vol_15m,
        "vol_sma20_15m": vsma15,
        "orb_high": orb_high,
        "orb_low": orb_low,
        "has_day": False,
    }

    if any(np.isnan(v) for k, v in vals.items() if k not in ("has_day", "candle_time_3m")):
        return None

    df_day = (
        stock_data.get("day")
        if stock_data.get("day") is not None
        else stock_data.get("df_day")
    )
    if isinstance(df_day, pd.DataFrame) and len(df_day) >= 2:
        c_day = df_day.iloc[-1]
        required_day = ["ema_9", "ema_21", "vol_sma_20", "prev_high", "prev_low"]
        if all(col in df_day.columns for col in required_day):
            day_vol = (
                float(stock_data["day_volume"])
                if stock_data.get("day_volume") is not None
                else float(c_day["volume"])
            )
            day_close = (
                float(ltp)
                if (ltp is not None and float(ltp) > 0)
                else float(c_day["close"])
            )
            day_vals = {
                "close_day": day_close,
                "vol_day": day_vol,
                "vol_sma20_day": float(c_day["vol_sma_20"]),
                "prev_high_day": float(c_day["prev_high"]),
                "prev_low_day": float(c_day["prev_low"]),
                "ema9_day": float(c_day["ema_9"]),
                "ema21_day": float(c_day["ema_21"]),
            }
            if not any(np.isnan(v) for v in day_vals.values()):
                vals.update(day_vals)
                vals["has_day"] = True

    if need_day and not vals["has_day"]:
        return None

    return vals


def evaluate_symbol(vals: dict, selected_ids: set[int]) -> list[str]:
    matches: list[str] = []

    c3 = vals["close_3m"]
    vwap3 = vals["vwap_3m"]
    e9_3 = vals["ema9_3m"]
    e21_3 = vals["ema21_3m"]
    v3 = vals["vol_3m"]
    vsma3 = vals["vol_sma20_3m"]

    c15 = vals["close_15m"]
    vwap15 = vals["vwap_15m"]
    e9_15 = vals["ema9_15m"]
    e21_15 = vals["ema21_15m"]
    v15 = vals["vol_15m"]
    vsma15 = vals["vol_sma20_15m"]

    orb_high = vals["orb_high"]
    orb_low = vals["orb_low"]
    pct_chg = vals["pct_change"]

    ce_pct_ok = pct_chg >= 0.5
    pe_pct_ok = pct_chg <= -0.5
    allow_first = is_first_scanner_window()

    if 1 in selected_ids and allow_first:
        cond_3m = (
            (c3 > vwap3)
            and (vwap3 > e9_3)
            and (e9_3 > e21_3)
            and (c3 < vwap3 * 1.03)
            and (v3 > vsma3 * 1.1)
            and (v3 > 50000)
            and (c3 > orb_high)
        )
        cond_15m = (c15 > vwap15) and (e9_15 > e21_15)
        if cond_3m and cond_15m:
            matches.append("First CE")

    if 2 in selected_ids and allow_first:
        cond_3m = (
            (c3 < vwap3)
            and (vwap3 < e9_3)
            and (e9_3 < e21_3)
            and (c3 > vwap3 * 0.97)
            and (v3 > vsma3 * 1.1)
            and (v3 > 50000)
            and (c3 < orb_low)
        )
        cond_15m = (c15 < vwap15) and (e9_15 < e21_15)
        if cond_3m and cond_15m:
            matches.append("First PE")

    if 3 in selected_ids and ce_pct_ok:
        cond_3m = (
            (e9_3 > e21_3)
            and (c3 > vwap3)
            and (v3 > vsma3 * 1.1)
            and (v3 > 50000)
            and (c3 < e9_3 * 1.03)
            and (c3 > orb_high)
        )
        cond_15m = (c15 > vwap15) and (e9_15 > e21_15)
        if cond_3m and cond_15m:
            matches.append("Third CE")

    if 4 in selected_ids and pe_pct_ok:
        cond_3m = (
            (c3 < vwap3)
            and (e9_3 < e21_3)
            and (v3 > vsma3 * 1.1)
            and (v3 > 50000)
            and (c3 > e9_3 * 0.97)
            and (c3 < orb_low)
        )
        cond_15m = (c15 < vwap15) and (e9_15 < e21_15)
        if cond_3m and cond_15m:
            matches.append("Third PE")

    if 5 in selected_ids and ce_pct_ok:
        cond_3m = (
            (c3 > e9_3)
            and (e9_3 > e21_3)
            and (e21_3 > vwap3)
            and (c3 < e9_3 * 1.03)
            and (v3 > vsma3 * 1.1)
            and (v3 > 50000)
            and (c3 > orb_high)
        )
        cond_15m = (
            (v15 > vsma15 * 1.1) and (c15 > vwap15) and (e9_15 > e21_15)
        )
        if cond_3m and cond_15m:
            matches.append("Third CE Plus")

    if 6 in selected_ids and pe_pct_ok:
        cond_3m = (
            (c3 < e9_3)
            and (e9_3 < e21_3)
            and (e21_3 < vwap3)
            and (c3 > e9_3 * 0.97)
            and (v3 > vsma3 * 1.1)
            and (v3 > 50000)
            and (c3 < orb_low)
        )
        cond_15m = (
            (v15 > vsma15 * 1.1) and (c15 < vwap15) and (e9_15 < e21_15)
        )
        if cond_3m and cond_15m:
            matches.append("Third PE Plus")

    if 7 in selected_ids and vals.get("has_day"):
        c_day = vals["close_day"]
        cond_day = (
            (vals["vol_day"] > vals["vol_sma20_day"])
            and (c_day > vals["prev_high_day"])
            and (vals["ema9_day"] > vals["ema21_day"])
            and (c_day > 100.0)
            and (c_day < 4500.0)
        )
        cond_3m = (
            (e9_3 > e21_3)
            and (c3 > vwap3)
            and (v3 > vsma3 * 1.1)
            and (v3 > 30000)
            and (c3 > orb_high)
        )
        cond_15m = (c15 > vwap15) and (e9_15 > e21_15)
        if cond_day and cond_3m and cond_15m:
            matches.append("Volume Breaker")

    if 8 in selected_ids and vals.get("has_day"):
        c_day = vals["close_day"]
        cond_day = (
            (vals["vol_day"] > vals["vol_sma20_day"])
            and (c_day < vals["prev_low_day"])
            and (vals["ema9_day"] < vals["ema21_day"])
            and (c_day > 150.0)
            and (c_day < 4500.0)
        )
        cond_3m = (
            (c3 < vwap3)
            and (e9_3 < e21_3)
            and (v3 > vsma3 * 1.1)
            and (v3 > 30000)
            and (c3 < orb_low)
        )
        cond_15m = (c15 < vwap15) and (e9_15 < e21_15)
        if cond_day and cond_3m and cond_15m:
            matches.append("Volume Break Down")

    return matches


def apply_scanner_priority(results: list[dict]) -> list[dict]:
    has_primary = any(
        r.get("Scanner") in PRIMARY_SCANNERS for r in results
    )
    if not has_primary:
        return results
    return [
        r for r in results if r.get("Scanner") not in SECONDARY_SCANNERS
    ]


def run_all_scanners(
    market_data: dict[str, dict],
    selected_ids: list[int] | set[int] | None = None,
) -> list[dict]:
    active_ids = (
        set(selected_ids)
        if selected_ids
        else {s["id"] for s in SCANNER_CATALOG}
    )
    if not is_first_scanner_window():
        active_ids -= {1, 2}

    only_day_scanners = active_ids.issubset({7, 8})
    results: list[dict] = []

    for symbol, stock_data in market_data.items():
        if not isinstance(stock_data, dict):
            continue
        vals = _extract_latest_values(stock_data, need_day=only_day_scanners)
        if vals is None:
            continue
        matched_names = evaluate_symbol(vals, active_ids)
        for name in matched_names:
            results.append(
                {
                    "Symbol": symbol,
                    "Scanner": name,
                    "LTP": round(vals["live_ltp"], 2),
                    "% Chg": round(vals["pct_change"], 2),
                    "3m Time": vals["candle_time_3m"],
                    "3m Close": round(vals["close_3m"], 2),
                    "3m Vol": int(vals["vol_3m"]),
                }
            )

    return apply_scanner_priority(results)
