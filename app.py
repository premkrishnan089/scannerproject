# app.py
# Fast NFO Scanner Interface (Streamlit Cloud Edition with IST, Cached Engine & Sidebar Login)
from datetime import datetime, time as dt_time, timedelta
from urllib.parse import parse_qs, urlparse
import html
import re
import threading
import time
from contextlib import nullcontext

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = None

import pandas as pd
import streamlit as st
from kiteconnect import KiteConnect
import config
import data_engine
import option_chain
import scanner_engine
import telegram_engine
from ticker_engine import LiveMarketEngine

st.set_page_config(page_title="NFO Stock & Option Scanner", layout="wide")

TRIGGER_SECOND = 15


def now_ist() -> datetime:
    if IST is not None:
        return datetime.now(IST).replace(tzinfo=None)
    return datetime.now()


def log_with_time(msg: str):
    now_str = now_ist().strftime("%H:%M:%S.%f")[:-3]
    print(f"[{now_str}] {msg}", flush=True)


class ScanState:
    """Scan results shared by the background thread and every browser tab."""

    def __init__(self):
        self.market_data = None
        self.quotes_map = {}
        self.raw_results = None
        self.option_results = None
        self.loaded_level = {"15m": False, "day": False, "direction": None}
        self.last_auto_bucket = None
        self.last_scan_time = None
        self.orb_levels = {}
        self.orb_cache_date = None
        self.auto_run = True
        self.token = ""
        self.data_key = None
        self.lock = threading.RLock()


@st.cache_resource
def get_scan_state() -> ScanState:
    return ScanState()


def get_background_token(S: ScanState) -> str:
    """Token for the background thread: set at login, else the saved token file."""
    if S.token:
        return S.token
    try:
        tok = config.get_access_token()
    except Exception:
        tok = ""
    return str(tok or getattr(config, "ACCESS_TOKEN", "") or "").strip()


def _background_loop(S: ScanState):
    log_with_time("Background scanner thread started")
    while True:
        try:
            time.sleep(1)
            if not S.auto_run:
                continue
            now = now_ist()
            ids = get_scheduled_scanner_ids(now)
            if not ids:
                continue
            token = get_background_token(S)
            if not token:
                continue
            bucket = get_current_3m_bucket(now)
            secs_in_bucket = (now.minute % 3) * 60 + now.second
            if secs_in_bucket >= TRIGGER_SECOND and S.last_auto_bucket != bucket:
                S.last_auto_bucket = bucket
                with S.lock:
                    execute_scan_cycle(
                        ids, force_refresh=False, S=S, ui=False, token=token
                    )
        except Exception as e:
            log_with_time(f"BACKGROUND SCAN ERROR: {e}")
            time.sleep(5)


def ensure_background_scanner() -> ScanState:
    S = get_scan_state()
    alive = any(
        t.name == "nfo-bg-scanner" and t.is_alive() for t in threading.enumerate()
    )
    if not alive:
        threading.Thread(
            target=_background_loop, args=(S,), name="nfo-bg-scanner", daemon=True
        ).start()
    return S


def _notify(ui: bool, kind: str, msg: str):
    if ui:
        getattr(st, kind)(msg)
    else:
        log_with_time(f"[{kind}] {msg}")


def get_active_access_token() -> str:
    if st.session_state.get("kite_access_token"):
        return str(st.session_state["kite_access_token"]).strip()
    return str(getattr(config, "ACCESS_TOKEN", "") or "").strip()


@st.cache_resource
def get_cached_live_engine(access_token: str) -> LiveMarketEngine:
    config.ACCESS_TOKEN = access_token
    engine = LiveMarketEngine()
    engine.start()
    return engine


def handle_zerodha_sidebar_login():
    st.sidebar.header("Zerodha Kite Login")
    api_key = str(getattr(config, "API_KEY", "") or "").strip()
    api_secret = str(getattr(config, "API_SECRET", "") or "").strip()
    if not api_key or not api_secret:
        st.sidebar.error(
            "Missing Kite API_KEY or API_SECRET in Streamlit Secrets / config.py."
        )
        return

    query_token = st.query_params.get("request_token")
    if query_token and not st.session_state.get("kite_access_token"):
        try:
            kite_tmp = KiteConnect(api_key=api_key)
            session_data = kite_tmp.generate_session(
                str(query_token).strip(), api_secret=api_secret
            )
            token = session_data["access_token"]
            st.session_state["kite_access_token"] = token
            S.token = token
            config.save_access_token(token)
            config.ACCESS_TOKEN = token
            st.query_params.clear()
            st.sidebar.success("Kite session generated!")
        except Exception as e:
            st.sidebar.error(f"Auto token exchange failed: {e}")

    current_token = get_active_access_token()
    if current_token:
        st.sidebar.success("Kite Access Token Active")
    else:
        st.sidebar.warning("No Active Access Token")

    kite_login = KiteConnect(api_key=api_key)
    st.sidebar.link_button(
        "Open Zerodha Login", kite_login.login_url(), use_container_width=True
    )

    with st.sidebar.expander(
        "Paste Redirect URL or Request Token", expanded=not bool(current_token)
    ):
        redirect_input = st.text_input(
            "Redirect URL or request_token",
            key="kite_redirect_input",
            placeholder="Paste full redirect URL or request_token...",
        )
        if st.button("Generate Session", use_container_width=True):
            raw_val = redirect_input.strip()
            req_token = raw_val
            if "request_token=" in raw_val:
                parsed = urlparse(raw_val)
                req_token = parse_qs(parsed.query).get("request_token", [""])[0]
            if not req_token:
                st.error("Enter a valid redirect URL or request_token.")
            else:
                try:
                    data = kite_login.generate_session(
                        req_token, api_secret=api_secret
                    )
                    new_token = data["access_token"]
                    st.session_state["kite_access_token"] = new_token
                    S.token = new_token
                    config.save_access_token(new_token)
                    config.ACCESS_TOKEN = new_token
                    get_cached_live_engine.clear()
                    get_client_and_universe.clear()
                    st.success("Access token updated!")
                    st.rerun()
                except Exception as e:
                    st.error(f"Session error: {e}")
    st.sidebar.divider()


@st.cache_resource
def get_client_and_universe(access_token: str, cache_day: str):
    config.ACCESS_TOKEN = access_token
    kite = data_engine.get_kite_client(access_token=access_token)
    universe = data_engine.get_nfo_equity_universe(kite)
    options_map = option_chain.load_nfo_options_map(kite)
    return kite, universe, options_map


def get_scheduled_scanner_ids(now: datetime) -> list:
    current_t = now.time()
    active_ids = []
    if dt_time(9, 30) <= current_t <= dt_time(11, 0, 59):
        active_ids.extend([1, 2])
    if dt_time(9, 45) <= current_t <= dt_time(15, 0, 59):
        active_ids.extend([3, 4, 5, 6, 7, 8])
    return active_ids


def get_next_3m_trigger_time(now: datetime) -> datetime:
    floored_minute = (now.minute // 3) * 3
    current_slot = now.replace(
        minute=floored_minute, second=TRIGGER_SECOND, microsecond=0
    )
    if now < current_slot:
        return current_slot
    return current_slot + timedelta(minutes=3)


def get_selected_direction(selected_ids: list) -> str:
    sides = {
        sc["side"]
        for sc in scanner_engine.SCANNER_CATALOG
        if sc["id"] in selected_ids
    }
    if sides == {"CE"}:
        return "CE"
    elif sides == {"PE"}:
        return "PE"
    return "ALL"


def get_current_3m_bucket(now: datetime = None) -> str:
    now = now or now_ist()
    floored_minute = (now.minute // 3) * 3
    return now.replace(minute=floored_minute, second=0, microsecond=0).strftime(
        "%Y-%m-%d %H:%M"
    )


def build_display_table(results: list, quotes_map: dict) -> pd.DataFrame:
    rows = []
    seen = set()
    serial_no = 1
    for item in results:
        sym = item["Symbol"]
        sc_name = item.get("Scanner", "-")
        key = (sym, sc_name)
        if key in seen:
            continue
        seen.add(key)

        q = quotes_map.get(sym, {})
        ltp = q.get("ltp") or item["LTP"]
        pct_change = (
            q.get("pct_change") if "pct_change" in q else item.get("% Chg", 0.0)
        )
        bid_qty = int(q.get("bid_qty", 0))
        offer_qty = int(q.get("offer_qty", 0))

        rows.append({
            "No.": serial_no,
            "Symbol": sym,
            "Scanner": sc_name,
            "LTP": f"{ltp:.2f}",
            "Change %": f"({pct_change:+.2f}%)",
            "Bid Qty": f"{bid_qty:,}",
            "Offer Qty": f"{offer_qty:,}",
            "3m Time": item.get("3m Time", "-"),
            "3m Close": f"{item.get('3m Close', 0.0):.2f}",
            "3m Vol": f"{item.get('3m Vol', 0):,}",
        })
        serial_no += 1
    return pd.DataFrame(rows)


def build_option_table(opt_results: list) -> pd.DataFrame:
    rows = []
    for idx, opt in enumerate(opt_results, start=1):
        rows.append({
            "No.": idx,
            "Stock": opt["Stock"],
            "Scanner": opt["Scanner"],
            "Stock LTP": f"{opt['Stock LTP']:.2f}",
            "Stock Bid Qty": f"{opt.get('Stock Bid Qty', 0):,}",
            "Stock Offer Qty": f"{opt.get('Stock Offer Qty', 0):,}",
            "Option Symbol": opt["Option Symbol"],
            "Strike": opt["Strike"],
            "Type": opt["Type"],
            "Opt LTP": f"{opt['Opt LTP']:.2f}",
            "Opt Bid Qty": f"{opt.get('Opt Bid Qty', 0):,}",
            "Opt Offer Qty": f"{opt.get('Opt Offer Qty', 0):,}",
            "Spread %": f"{opt['Spread %']:.2f}%",
            "OI": f"{opt['OI']:,}",
            "Volume": f"{opt['Volume']:,}",
            "Lot Size": opt["Lot Size"],
        })
    return pd.DataFrame(rows)


def style_change_col(val):
    if isinstance(val, str) and val.startswith("(+"):
        return "color: #00b050; font-weight: 600;"
    elif isinstance(val, str) and val.startswith("(-"):
        return "color: #ff4b4b; font-weight: 600;"
    return ""


def _cache_orb_levels(active_data: dict, S: ScanState):
    today_key = now_ist().strftime("%Y-%m-%d")
    if S.orb_cache_date != today_key:
        S.orb_levels = {}
        S.orb_cache_date = today_key

    orb_levels = S.orb_levels
    for sym, d in active_data.items():
        if sym in orb_levels:
            continue
        df_3m = d.get("3m")
        if isinstance(df_3m, pd.DataFrame) and len(df_3m) > 0:
            if "orb_high_15m" in df_3m.columns and "orb_low_15m" in df_3m.columns:
                c3 = df_3m.iloc[-1]
                if pd.notna(c3["orb_high_15m"]) and pd.notna(c3["orb_low_15m"]):
                    orb_levels[sym] = {
                        "orb_high": float(c3["orb_high_15m"]),
                        "orb_low": float(c3["orb_low_15m"]),
                    }
        if sym in orb_levels:
            d["orb_high"] = orb_levels[sym]["orb_high"]
            d["orb_low"] = orb_levels[sym]["orb_low"]


def execute_scan_cycle(
    target_scanner_ids: list,
    force_refresh: bool = False,
    S: ScanState = None,
    ui: bool = True,
    token: str = "",
):
    S = S or get_scan_state()
    access_token = token or get_active_access_token()
    if not access_token:
        _notify(
            ui,
            "error",
            "Please generate or set a Zerodha Kite Access Token in the sidebar first.",
        )
        return

    today_key = now_ist().strftime("%Y-%m-%d")
    log_with_time(f"--- Scan Triggered | Scanners: {target_scanner_ids} ---")
    kite, universe, options_map = get_client_and_universe(access_token, today_key)
    live_engine = get_cached_live_engine(access_token)
    direction = get_selected_direction(target_scanner_ids)

    # A new day or a new token must start from fresh data, not the last session's
    if S.data_key != (today_key, access_token):
        S.data_key = (today_key, access_token)
        S.market_data = None
        S.raw_results = None
        S.option_results = None

    need_15m = any(
        sc_id in (1, 2, 3, 4, 5, 6, 7, 8) for sc_id in target_scanner_ids
    )
    need_day = any(sc_id in (7, 8) for sc_id in target_scanner_ids)

    if S.market_data is None or force_refresh:
        S.market_data = {}
        S.loaded_level = {
            "15m": False,
            "day": False,
            "direction": direction,
        }

    need_upgrade_15m = need_15m and not S.loaded_level["15m"]
    need_upgrade_day = need_day and not S.loaded_level["day"]

    if (
        not S.market_data
        and not force_refresh
        and live_engine.market_data
    ):
        with live_engine.lock:
            S.market_data = dict(live_engine.market_data)
            S.loaded_level = {
                "15m": any(
                    d.get("15m") is not None
                    for d in S.market_data.values()
                ),
                "day": any(
                    d.get("day") is not None
                    for d in S.market_data.values()
                ),
                "direction": "ALL",
            }

    missing_universe = {
        sym: tok
        for sym, tok in universe.items()
        if sym not in S.market_data
        or (
            need_upgrade_15m
            and S.market_data[sym].get("15m") is None
        )
        or (
            need_upgrade_day
            and S.market_data[sym].get("day") is None
        )
    }

    if missing_universe:
        log_with_time(
            f"Fetching historical snapshot for {len(missing_universe)} symbols..."
        )
        progress_bar = (
            st.progress(0, text="Fetching F&O market data...") if ui else None
        )

        def update_progress(done, total, sym):
            if progress_bar is not None and total > 0 and (done % 5 == 0 or done == total):
                progress_bar.progress(
                    done / total, text=f"Fetching {sym} ({done}/{total})..."
                )

        fetched_data = data_engine.fetch_market_snapshot(
            kite,
            missing_universe,
            direction=direction,
            need_15m=need_15m,
            need_day=need_day,
            max_workers=30,
            progress_callback=update_progress,
        )
        S.market_data.update(fetched_data)
        S.loaded_level["15m"] = (
            S.loaded_level["15m"] or need_15m
        )
        S.loaded_level["day"] = (
            S.loaded_level["day"] or need_day
        )
        if progress_bar is not None:
            progress_bar.empty()
        log_with_time(
            f"Historical snapshot ready ({len(S.market_data)} stocks)."
        )

        if fetched_data:
            filtered_universe = {
                sym: universe[sym]
                for sym in S.market_data
                if sym in universe
            }
            live_engine.update_universe(
                filtered_universe, S.market_data
            )

    if not S.market_data:
        _notify(ui, "info", "No NFO stocks matched the pre-filter criteria.")
        return

    with (
        st.spinner("Scanning NFO stocks & filtering Option Chain...")
        if ui
        else nullcontext()
    ):
        live_snapshot = live_engine.get_snapshot()
        active_data = (
            live_snapshot if live_snapshot else S.market_data
        )

        if now_ist().time() >= dt_time(9, 30):
            _cache_orb_levels(active_data, S)

        sample_sym = next(iter(active_data), None)
        if sample_sym:
            d = active_data[sample_sym]
            sample_info = f"{sample_sym} LTP={d.get('ltp')}, 3mVol={d.get('vol_3m')}"
        else:
            sample_info = "Empty"
        log_with_time(
            f"[App Run] Live snapshot stocks: {len(active_data)} | Sample: {sample_info}"
        )

        S.quotes_map = {
            sym: {
                "ltp": d.get("ltp", 0.0),
                "pct_change": d.get("pct_change", 0.0),
                "bid_qty": d.get("bid_qty", 0),
                "offer_qty": d.get("offer_qty", 0),
                "volume": int(d.get("day_volume") or 0),
            }
            for sym, d in active_data.items()
        }

        initial_matches = scanner_engine.run_all_scanners(
            active_data,
            selected_ids=target_scanner_ids,
        )
        initial_matches = [
            res
            for res in initial_matches
            if float(
                S.quotes_map.get(res["Symbol"], {}).get("ltp")
                or res.get("LTP", 0.0)
            )
            > data_engine.MIN_LTP_GATE
        ]

        if initial_matches:
            matched_syms = list(
                dict.fromkeys(r["Symbol"] for r in initial_matches)
            )
            log_with_time(
                f"Initial matches: {len(initial_matches)} ({len(matched_syms)} stocks). "
                "Re-verifying with Kite Historical API..."
            )
            refreshed_data = data_engine.refresh_matched_symbols(
                kite=kite,
                matched_symbols=matched_syms,
                universe=universe,
                quotes_map=S.quotes_map,
                need_15m=need_15m,
                need_day=need_day,
                max_workers=5,
            )

            if refreshed_data:
                live_engine.sync_official_candles(refreshed_data)
                if now_ist().time() >= dt_time(9, 30):
                    _cache_orb_levels(refreshed_data, S)

                verified_matches = scanner_engine.run_all_scanners(
                    refreshed_data,
                    selected_ids=target_scanner_ids,
                )
                S.raw_results = [
                    res
                    for res in verified_matches
                    if float(
                        S.quotes_map.get(res["Symbol"], {}).get("ltp")
                        or res.get("LTP", 0.0)
                    )
                    > data_engine.MIN_LTP_GATE
                ]
            else:
                S.raw_results = []
                log_with_time(
                    "Historical re-verification returned empty or candle not ready. Skipping alerts."
                )
        else:
            S.raw_results = []

        S.last_scan_time = now_ist().strftime("%H:%M:%S")
        log_with_time(
            f"Scanner finished. Matches found: {len(S.raw_results)}"
        )

        if S.raw_results:
            enriched_results = []
            for res in S.raw_results:
                sym = res["Symbol"]
                q_info = S.quotes_map.get(sym, {})
                res_copy = dict(res)
                res_copy["LTP"] = q_info.get("ltp", res["LTP"])
                enriched_results.append(res_copy)

            S.option_results, underlying_depth = (
                option_chain.fetch_and_filter_options(
                    kite=kite,
                    scanner_results=enriched_results,
                    options_map=options_map,
                    min_oi=600,
                    min_volume=600,
                    max_spread_pct=2.0,
                )
            )
            for sym, u_depth in underlying_depth.items():
                if sym not in S.quotes_map:
                    S.quotes_map[sym] = {}
                S.quotes_map[sym]["bid_qty"] = u_depth.get("bid_qty", 0)
                S.quotes_map[sym]["offer_qty"] = u_depth.get("offer_qty", 0)
                if u_depth.get("ltp"):
                    S.quotes_map[sym]["ltp"] = u_depth["ltp"]

            log_with_time(
                f"Option Chain filter finished. Valid strikes: {len(S.option_results)}"
            )
            telegram_engine.format_and_send_telegram_alerts(
                S.raw_results,
                S.quotes_map,
                S.option_results,
            )
        else:
            S.option_results = []


for key, default in [
    ("market_data", None),
    ("quotes_map", {}),
    ("raw_results", None),
    ("option_results", None),
    ("sent_alerts", set()),
    ("loaded_level", {"15m": False, "day": False, "direction": None}),
    ("last_auto_bucket", None),
    ("last_scan_time", None),
    ("kite_access_token", ""),
    ("orb_levels", {}),
    ("orb_cache_date", None),
]:
    if key not in st.session_state:
        st.session_state[key] = default

S = ensure_background_scanner()
handle_zerodha_sidebar_login()

st.sidebar.header("Auto-Run Scheduler (IST)")
auto_run_enabled = st.sidebar.toggle("Enable Auto-Run (3m Candles)", value=True)
S.auto_run = auto_run_enabled
now_dt = now_ist()
scheduled_ids = get_scheduled_scanner_ids(now_dt)

st.sidebar.caption(
    "**Schedule Rules (3m TF IST):**\n"
    "- **Scanners 1 & 2:** 09:30 - 11:00:59\n"
    "- **Scanners 3 - 8:** 09:45 - 15:00:59"
)

if auto_run_enabled:
    if scheduled_ids:
        st.sidebar.info(f"Active Window Scanners: {scheduled_ids}")
    else:
        st.sidebar.warning("Outside Scheduled Window (09:30 - 15:00 IST)")
    if S.last_scan_time:
        st.sidebar.caption(f"Last Scan (IST): **{S.last_scan_time}**")

st.sidebar.divider()
st.sidebar.header("Manual Scanners")
manual_selected_ids = []
for scanner in scanner_engine.SCANNER_CATALOG:
    default_checked = scanner["id"] in scheduled_ids if auto_run_enabled else False
    if st.sidebar.checkbox(
        scanner["name"], value=default_checked, key=f"sc_{scanner['id']}"
    ):
        manual_selected_ids.append(scanner["id"])

active_tok = get_active_access_token()
if active_tok:
    cached_engine = get_cached_live_engine(active_tok)
    if cached_engine.tokens:
        st.sidebar.success("Live WebSocket Active")

col1, col2, col3 = st.columns([1, 1.3, 4.7])
with col1:
    run_clicked = st.button("Run", type="primary", use_container_width=True)
with col2:
    refresh_clicked = st.button("Refresh Data", use_container_width=True)
with col3:
    if auto_run_enabled:
        next_trigger = get_next_3m_trigger_time(now_dt)
        st.caption(
            f"Background Auto-Run Active | Next 3m Scan at **{next_trigger.strftime('%H:%M:%S')} IST**"
        )

if run_clicked or refresh_clicked:
    ids_to_run = (
        manual_selected_ids
        if manual_selected_ids
        else (scheduled_ids if auto_run_enabled else [])
    )
    if not ids_to_run:
        st.warning("Select at least one scanner from the left sidebar.")
    else:
        try:
            with S.lock:
                execute_scan_cycle(
                    ids_to_run, force_refresh=refresh_clicked, S=S, ui=True
                )
        except Exception as e:
            log_with_time(f"ERROR: {e}")
            st.error(f"Error: {e}")

# Auto-run scans now happen in the background thread (ensure_background_scanner),
# so they keep running even when no browser is open.

if S.raw_results is not None:
    st.subheader("Matched NFO Stocks")
    if len(S.raw_results) > 0:
        df_display = build_display_table(
            S.raw_results,
            S.quotes_map,
        )
        styled_df = df_display.style.map(style_change_col, subset=["Change %"])
        st.dataframe(styled_df, use_container_width=True, hide_index=True)

        st.subheader(
            "Filtered Option Strikes (OI > 600 | Vol > 600 | Spread < 2%)"
        )
        if S.option_results:
            df_opts = build_option_table(S.option_results)
            st.dataframe(df_opts, use_container_width=True, hide_index=True)
        else:
            st.info(
                "No option strikes met the liquidity (OI > 600, Vol > 600) and spread (< 2%) criteria."
            )
    else:
        st.info("No NFO stocks matched the selected scanner conditions.")

if auto_run_enabled:
    now_after = now_ist()
    if dt_time(9, 0) <= now_after.time() <= dt_time(15, 2):
        next_trig = get_next_3m_trigger_time(now_after)
        secs_left = (next_trig - now_after).total_seconds()
        time.sleep(max(0.5, min(2.0, secs_left)))
        st.rerun()
