# option_chain.py
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
import threading
import time
from zoneinfo import ZoneInfo
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")
_rate_limiter_lock = threading.Lock()
_last_call_time = 0.0

TYPE_PRIORITY = {
    "ATM": 1,
    "ITM-1": 2,
    "ITM-2": 3,
    "OTM-1": 4,
}

# NSE Trading Holidays (2026 & 2027 പ്രധാന അവധി ദിവസങ്ങൾ)
NSE_HOLIDAYS: set[date] = {
    # 2026
    date(2026, 1, 26),   # Republic Day
    date(2026, 12, 25),  # Christmas
    # 2027
    date(2027, 1, 26),   # Republic Day
}


def _rate_limited_call(func, *args, **kwargs):
    global _last_call_time
    with _rate_limiter_lock:
        now = time.perf_counter()
        elapsed = now - _last_call_time
        if elapsed < 0.35:
            time.sleep(0.35 - elapsed)
        _last_call_time = time.perf_counter()
    return func(*args, **kwargs)


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def today_ist() -> date:
    return now_ist().date()


_prev_day_oi_cache: dict[int, int] = {}
_prev_oi_cache_date: str | None = None


def count_trading_days(start_date: date, end_date: date) -> int:
    if end_date <= start_date:
        return 0
    days = 0
    curr = start_date
    while curr < end_date:
        curr += timedelta(days=1)
        if curr.weekday() < 5 and curr not in NSE_HOLIDAYS:
            days += 1
    return days


def load_nfo_options_map(kite) -> dict:
    instruments = kite.instruments("NFO")
    df = pd.DataFrame(instruments)
    df = df[df["segment"] == "NFO-OPT"].copy()
    df["expiry"] = pd.to_datetime(df["expiry"]).dt.date

    today = today_ist()
    df = df[df["expiry"] >= today]

    options_map = {}

    for name, group in df.groupby("name"):
        expiries = sorted(group["expiry"].unique())
        if not expiries:
            continue

        nearest_expiry = expiries[0]
        trading_days_left = count_trading_days(today, nearest_expiry)

        target_expiries = [nearest_expiry]
        # എക്സ്പയറിക്ക് 2 ട്രേഡിംഗ് ദിവസം മുമ്പ് തൊട്ട് എക്സ്പയറി ഡേ വരെ
        if trading_days_left <= 2 and len(expiries) > 1:
            target_expiries.append(expiries[1])

        options_map[name] = {}
        for sel_exp in target_expiries:
            exp_df = group[group["expiry"] == sel_exp]

            ce_dict = {}
            pe_dict = {}
            for _, row in exp_df.iterrows():
                strike = float(row["strike"])
                info = {
                    "tradingsymbol": row["tradingsymbol"],
                    "instrument_token": int(row["instrument_token"]),
                    "lot_size": int(row["lot_size"]),
                    "expiry": sel_exp.strftime("%d %b").upper(),
                }
                if row["instrument_type"] == "CE":
                    ce_dict[strike] = info
                elif row["instrument_type"] == "PE":
                    pe_dict[strike] = info

            strikes = sorted(set(ce_dict.keys()) & set(pe_dict.keys()))
            if strikes:
                options_map[name][str(sel_exp)] = {
                    "expiry": sel_exp.strftime("%d %b").upper(),
                    "strikes": strikes,
                    "CE": ce_dict,
                    "PE": pe_dict,
                }

    return options_map


def select_candidate_strikes(
    strikes: list[float], ltp: float, side: str
) -> list[tuple[float, str]]:
    if not strikes:
        return []

    atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - ltp))
    candidates = []

    if side == "CE":
        offsets = [(0, "ATM"), (-1, "ITM-1"), (-2, "ITM-2"), (1, "OTM-1")]
    else:
        offsets = [(0, "ATM"), (1, "ITM-1"), (2, "ITM-2"), (-1, "OTM-1")]

    for offset, label in offsets:
        idx = atm_idx + offset
        if 0 <= idx < len(strikes):
            candidates.append((strikes[idx], label))

    return candidates


def _fetch_single_oi(kite, token: int, today_date: date) -> tuple[int, int]:
    try:
        now = now_ist()
        records = _rate_limited_call(
            kite.historical_data,
            instrument_token=token,
            from_date=now - timedelta(days=7),
            to_date=now,
            interval="day",
            continuous=False,
            oi=True,
        )
        if records:
            past_records = [
                r for r in records if pd.to_datetime(r["date"]).date() < today_date
            ]
            if past_records:
                return token, int(past_records[-1].get("oi") or 0)
    except Exception:
        pass
    return token, 0


def _preload_all_oi_concurrently(
    kite, tokens: set, today_date: date
) -> dict[int, int]:
    global _prev_day_oi_cache, _prev_oi_cache_date
    today_str = today_date.isoformat()

    if _prev_oi_cache_date != today_str:
        _prev_day_oi_cache.clear()
        _prev_oi_cache_date = today_str

    missing_tokens = [tok for tok in tokens if tok not in _prev_day_oi_cache]
    if missing_tokens:
        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = [
                executor.submit(_fetch_single_oi, kite, tok, today_date)
                for tok in missing_tokens
            ]
            for future in as_completed(futures):
                token, oi_val = future.result()
                _prev_day_oi_cache[token] = oi_val

    return _prev_day_oi_cache


def _apply_strike_priority_filters(filtered_options: list[dict]) -> list[dict]:
    grouped: dict[tuple, list[dict]] = {}
    for row in filtered_options:
        key = (row["Stock"], row["Scanner"], row["Expiry"])
        grouped.setdefault(key, []).append(row)

    cleaned: list[dict] = []
    for _, rows in grouped.items():
        rows.sort(key=lambda r: TYPE_PRIORITY.get(r["Type"], 99))
        has_itm1 = any(r["Type"] == "ITM-1" for r in rows)
        otm_added = False

        for r in rows:
            mtype = r["Type"]
            if mtype == "ITM-2" and has_itm1:
                continue
            if mtype == "OTM-1":
                if otm_added:
                    continue
                otm_added = True
            cleaned.append(r)

    return cleaned


def fetch_and_filter_options(
    kite,
    scanner_results: list[dict],
    options_map: dict,
    min_oi: int = 600,
    min_volume: int = 600,
    max_spread_pct: float = 2.0,
) -> tuple[list[dict], dict]:
    if not scanner_results:
        return [], {}

    opt_quote_keys = []
    stock_quote_keys = []
    meta_lookup: dict[str, list[dict]] = {}
    seen_meta = set()
    all_tokens_to_fetch = set()

    for item in scanner_results:
        sym = item["Symbol"]
        ltp = float(item["LTP"])
        scanner_name = item.get("Scanner", "")
        side = (
            "PE" if "PE" in scanner_name or "Break Down" in scanner_name else "CE"
        )

        stock_quote_keys.append(f"NSE:{sym}")

        sym_opts_per_exp = options_map.get(sym) if options_map else {}
        if not sym_opts_per_exp:
            continue

        for exp_date_str, sym_opts in sym_opts_per_exp.items():
            candidates = select_candidate_strikes(sym_opts["strikes"], ltp, side)
            for strike, moneyness in candidates:
                opt_info = sym_opts[side].get(strike)
                opp_side = "PE" if side == "CE" else "CE"
                opp_info = sym_opts[opp_side].get(strike)

                if not opt_info or not opp_info:
                    continue

                tsym = opt_info["tradingsymbol"]
                opp_tsym = opp_info["tradingsymbol"]
                q_key = f"NFO:{tsym}"
                opp_q_key = f"NFO:{opp_tsym}"

                opt_quote_keys.append(q_key)
                opt_quote_keys.append(opp_q_key)

                active_tok = opt_info["instrument_token"]
                opp_tok = opp_info["instrument_token"]
                all_tokens_to_fetch.add(active_tok)
                all_tokens_to_fetch.add(opp_tok)

                meta_key = (q_key, scanner_name)
                if meta_key in seen_meta:
                    continue
                seen_meta.add(meta_key)

                meta_lookup.setdefault(q_key, []).append({
                    "Stock": sym,
                    "Scanner": scanner_name,
                    "Stock LTP": ltp,
                    "Side": side,
                    "Strike": strike,
                    "Type": moneyness,
                    "Option Symbol": tsym,
                    "Token": active_tok,
                    "Opp Option Key": opp_q_key,
                    "Opp Token": opp_tok,
                    "Lot Size": opt_info["lot_size"],
                    "Expiry": opt_info["expiry"],
                })

    all_keys = list(dict.fromkeys(stock_quote_keys + opt_quote_keys))
    if not all_keys:
        return [], {}

    live_quotes = {}
    for i in range(0, len(all_keys), 200):
        batch = all_keys[i : i + 200]
        live_quotes.update(kite.quote(batch))

    underlying_depth = {}
    for s_key in dict.fromkeys(stock_quote_keys):
        sym = s_key.split(":", 1)[1]
        sq = live_quotes.get(s_key, {})
        s_bid = int(sq.get("buy_quantity") or 0)
        s_offer = int(sq.get("sell_quantity") or 0)
        if s_bid == 0 and s_offer == 0:
            s_depth = sq.get("depth", {})
            s_bid = sum(
                int(lvl.get("quantity") or 0) for lvl in s_depth.get("buy", [])
            )
            s_offer = sum(
                int(lvl.get("quantity") or 0) for lvl in s_depth.get("sell", [])
            )
        underlying_depth[sym] = {
            "bid_qty": s_bid,
            "offer_qty": s_offer,
            "ltp": float(sq.get("last_price") or 0.0),
        }

    # ലിക്വിഡിറ്റി ഫിൽട്ടർ പാസ്സാകുന്ന സ്ട്രൈക്കുകളുടെ മാത്രം മുൻ ദിവസത്തെ OI എടുക്കുന്നു (കൂടുതൽ വേഗതയ്ക്ക്)
    valid_candidates = []
    tokens_needed_for_valid = set()

    for q_key in dict.fromkeys(opt_quote_keys):
        metas = meta_lookup.get(q_key, [])
        if not metas:
            continue

        q = live_quotes.get(q_key)
        if not q:
            continue

        lot_size = max(int(metas[0].get("Lot Size") or 1), 1)
        opt_ltp = float(q.get("last_price") or 0.0)
        oi_qty = int(q.get("oi") or 0)
        volume_qty = int(q.get("volume") or 0)

        oi_lots = oi_qty // lot_size
        volume_lots = volume_qty // lot_size

        if opt_ltp <= 0 or oi_lots <= min_oi or volume_lots <= min_volume:
            continue

        depth = q.get("depth", {})
        buy_depth = depth.get("buy", [])
        sell_depth = depth.get("sell", [])

        best_bid = (
            float(buy_depth[0]["price"])
            if buy_depth and (buy_depth[0].get("price") or 0) > 0
            else 0.0
        )
        best_ask = (
            float(sell_depth[0]["price"])
            if sell_depth and (sell_depth[0].get("price") or 0) > 0
            else 0.0
        )

        if best_ask <= 0 or best_bid <= 0 or best_ask < best_bid:
            continue

        spread_pct = ((best_ask - best_bid) / best_ask) * 100.0
        if spread_pct >= max_spread_pct:
            continue

        opt_bid_qty = int(q.get("buy_quantity") or 0)
        opt_offer_qty = int(q.get("sell_quantity") or 0)
        if opt_bid_qty == 0 and opt_offer_qty == 0:
            opt_bid_qty = sum(int(lvl.get("quantity") or 0) for lvl in buy_depth)
            opt_offer_qty = sum(int(lvl.get("quantity") or 0) for lvl in sell_depth)

        if opt_bid_qty <= 0 or opt_offer_qty <= 0:
            continue

        active_token = metas[0]["Token"]
        opp_token = metas[0]["Opp Token"]
        tokens_needed_for_valid.add(active_token)
        tokens_needed_for_valid.add(opp_token)

        valid_candidates.append({
            "metas": metas,
            "lot_size": lot_size,
            "opt_ltp": opt_ltp,
            "oi_qty": oi_qty,
            "oi_lots": oi_lots,
            "volume_lots": volume_lots,
            "spread_pct": spread_pct,
            "opt_bid_qty": opt_bid_qty,
            "opt_offer_qty": opt_offer_qty,
            "active_token": active_token,
            "opp_token": opp_token,
            "opp_q_key": metas[0]["Opp Option Key"],
        })

    oi_cache = _preload_all_oi_concurrently(kite, tokens_needed_for_valid, today_ist())

    filtered_options = []
    for cand in valid_candidates:
        metas = cand["metas"]
        lot_size = cand["lot_size"]
        oi_qty = cand["oi_qty"]

        opp_q = live_quotes.get(cand["opp_q_key"], {})
        opp_oi_qty = int(opp_q.get("oi") or 0)

        active_prev_oi = oi_cache.get(cand["active_token"], 0)
        opp_prev_oi = oi_cache.get(cand["opp_token"], 0)

        active_chg_oi_lots = (oi_qty - active_prev_oi) // lot_size
        opp_chg_oi_lots = (opp_oi_qty - opp_prev_oi) // lot_size

        side = metas[0]["Side"]
        ce_chg_oi = active_chg_oi_lots if side == "CE" else opp_chg_oi_lots
        pe_chg_oi = active_chg_oi_lots if side == "PE" else opp_chg_oi_lots

        for meta in metas:
            u_info = underlying_depth.get(meta["Stock"], {})
            stock_ltp = u_info.get("ltp") or meta["Stock LTP"]

            filtered_options.append({
                "Stock": meta["Stock"],
                "Scanner": meta["Scanner"],
                "Stock LTP": stock_ltp,
                "Stock Bid Qty": u_info.get("bid_qty", 0),
                "Stock Offer Qty": u_info.get("offer_qty", 0),
                "Option Symbol": meta["Option Symbol"],
                "Strike": meta["Strike"],
                "Side": meta["Side"],
                "Expiry": meta["Expiry"],
                "Type": meta["Type"],
                "Opt LTP": round(cand["opt_ltp"], 2),
                "Opt Bid Qty": cand["opt_bid_qty"],
                "Opt Offer Qty": cand["opt_offer_qty"],
                "Spread %": round(cand["spread_pct"], 2),
                "OI": cand["oi_lots"],
                "Volume": cand["volume_lots"],
                "Lot Size": lot_size,
                "CE Change in OI": ce_chg_oi,
                "PE Change in OI": pe_chg_oi,
            })

    filtered_options = _apply_strike_priority_filters(filtered_options)
    return filtered_options, underlying_depth
