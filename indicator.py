# indicator.py
import numpy as np
import pandas as pd


def add_ema(df: pd.DataFrame, period: int, col: str = "close") -> pd.Series:
    return df[col].ewm(span=period, adjust=False).mean()


def add_sma(df: pd.DataFrame, period: int, col: str = "volume") -> pd.Series:
    return df[col].rolling(window=period, min_periods=period).mean()


def add_intraday_vwap(df: pd.DataFrame) -> pd.Series:
    typical_price = (df["high"] + df["low"] + df["close"]) / 3.0
    tp_volume = typical_price * df["volume"]
    session_date = pd.to_datetime(df["date"]).dt.date

    cum_tp_vol = tp_volume.groupby(session_date).cumsum()
    cum_vol = df["volume"].groupby(session_date).cumsum()

    vwap = np.where(cum_vol > 0, cum_tp_vol / cum_vol, np.nan)
    return pd.Series(vwap, index=df.index)


def add_opening_range_15m(df_3m: pd.DataFrame) -> pd.DataFrame:
    df = df_3m.copy()
    dt = pd.to_datetime(df["date"])
    df["_session_date"] = dt.dt.date
    df["_time_str"] = dt.dt.strftime("%H:%M")

    orb_mask = (df["_time_str"] >= "09:15") & (df["_time_str"] < "09:30")
    orb_levels = (
        df[orb_mask]
        .groupby("_session_date")
        .agg(orb_high_15m=("high", "max"), orb_low_15m=("low", "min"))
    )

    df = df.merge(orb_levels, on="_session_date", how="left")
    df.drop(columns=["_session_date", "_time_str"], inplace=True)
    return df


def compute_3m_indicators(df_3m: pd.DataFrame) -> pd.DataFrame:
    df = df_3m.copy()
    df["ema_9"] = add_ema(df, 9, "close").round(2)
    df["ema_21"] = add_ema(df, 21, "close").round(2)
    df["vwap"] = add_intraday_vwap(df).round(2)
    df["vol_sma_20"] = add_sma(df, 20, "volume").round(0)
    df = add_opening_range_15m(df)
    return df


def compute_15m_indicators(df_15m: pd.DataFrame) -> pd.DataFrame:
    df = df_15m.copy()
    df["ema_9"] = add_ema(df, 9, "close").round(2)
    df["ema_21"] = add_ema(df, 21, "close").round(2)
    df["vwap"] = add_intraday_vwap(df).round(2)
    return df


def compute_daily_indicators(df_day: pd.DataFrame) -> pd.DataFrame:
    df = df_day.copy()
    df["ema_9"] = add_ema(df, 9, "close").round(2)
    df["ema_21"] = add_ema(df, 21, "close").round(2)
    df["vol_sma_20"] = add_sma(df, 20, "volume").round(0)
    df["prev_high"] = df["high"].shift(1)
    df["prev_low"] = df["low"].shift(1)
    return df