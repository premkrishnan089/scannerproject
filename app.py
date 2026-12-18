# app.py — Fast NFO Scanner Interface (Streamlit Cloud Edition with IST &amp; Sidebar Login)
from datetime import datetime, time as dt_time, timedelta
from urllib.parse import parse_qs, urlparse
import html
import re
import time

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

st.set_page_config(page_title="NFO Stock &amp; Option Scanner", layout="wide")

TRIGGER_SECOND = 2


def now_ist() -&gt; datetime:
    if IST is not None:
        return datetime.now(IST).replace(tzinfo=None)
    return datetime.now()


def log_with_time(msg: str):
    now_str = now_ist().strftime("%H:%M:%S.%f")[:-3]
    print(f"[{now_str}] {msg}", flush=True)


def get_active_access_token() -&gt; str:
    if st.session_state.get("kite_access_token"):
        return str(st.session_state["kite_access_token"]).strip()
    return str(getattr(config, "ACCESS_TOKEN", "") or "").strip()


def handle_zerodha_sidebar_login():
    st.sidebar.header("🔐 Zerodha Kite Login")
    api_key = str(getattr(config, "API_KEY", "") or "").strip()
    api_secret = str(getattr(config, "API_SECRET", "") or "").strip()

    if not api_key or not api_secret:
        st.sidebar.error("Missing Kite API_KEY or API_SECRET in Streamlit Secrets / config.py.")
        return

    # Auto-capture request_token if redirected back with ?request_token=...
    query_token = st.query_params.get("request_token")
    if query_token and not st.session_state.get("kite_access_token"):
        try:
            kite_tmp = KiteConnect(api_key=api_key)
            session_data = kite_tmp.generate_session(str(query_token).strip(), api_secret=api_secret)
            token = session_data["access_token"]
            st.session_state["kite_access_token"] = token
            config.ACCESS_TOKEN = token
            st.query_params.clear()
            st.sidebar.success("✅ Kite session generated!")
        except Exception as e:
            st.sidebar.error(f"Auto token exchange failed: {e}")

    current_token = get_active_access_token()
    if current_token:
        st.sidebar.success("🟢 Kite Access Token Active")
    else:
        st.sidebar.warning("⚠️ No Active Access Token")

    kite_login = KiteConnect(api_key=api_key)
    st.sidebar.link_button("1️⃣ Open Zerodha Login", kite_login.login_url(), use_container_width=True)

    with st.sidebar.expander("2️⃣ Paste Redirect URL or Request Token", expanded=not bool(current_token)):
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
                    data = kite_login.generate_session(req_token, api_secret=api_secret)
                    new_token = data["access_token"]
                    st.session_state["kite_access_token"] = new_token
                    config.ACCESS_TOKEN = new_token
                    st.cache_resource.clear()
                    if st.session_state.get("live_engine") is not None:
                        st.session_state["live_engine"] = None
                    st.success("Access token updated!")
                    st.rerun()
                except Exception as e:
                    st.error(f"Session error: {e}")

    st.sidebar.divider()


@st.cache_resource
def get_client_and_universe(access_token: str, cache_day: str):
    config.ACCESS_TOKEN = access_token
    kite = data_engine.get_kite_client()
    kite.set_access_token(access_token)
    universe = data_engine.get_nfo_equity_universe(kite)
    options_map = option_chain.load_nfo_options_map(kite)
    return kite, universe, options_map


def get_scheduled_scanner_ids(now: datetime) -&gt; list:
    """
    Returns active scanner IDs based on exact IST market schedule:
    - Scanners 1 &amp; 2: 09:30 to 11:00:59 (inclusive)
    - Scanners 3 to 8: 09:45 to 15:00:59 (inclusive)
    """
    current_t = now.time()
    active_ids = []

    if dt_time(9, 30) &lt;= current_t &lt;= dt_time(11, 0, 59):
        active_ids.extend([1, 2])

    if dt_time(9, 45) &lt;= current_t &lt;= dt_time(15, 0, 59):
        active_ids.extend([3, 4, 5, 6, 7, 8])

    return active_ids


def get_next_3m_trigger_time(now: datetime) -&gt; datetime:
    """Calculates the exact next 3-minute boundary (+TRIGGER_SECOND buffer for candle close)."""
    floored_minute = (now.minute // 3) * 3
    current_slot = now.replace(minute=floored_minute, second=TRIGGER_SECOND, microsecond=0)
    if now &lt; current_slot:
        return current_slot
    return current_slot + timedelta(minutes=3)


def get_selected_direction(selected_ids: list) -&gt; str:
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


def get_current_3m_bucket(now: datetime = None) -&gt; str:
    now = now or now_ist()
    floored_minute = (now.minute // 3) * 3
    return now.replace(minute=floored_minute, second=0, microsecond=0).strftime(
        "%Y-%m-%d %H:%M"
    )


def format_option_display(sym: str, opt: dict) -&gt; str:
    """Formats option strike cleanly as 'TCS 26 DEC 2640 CE'"""
    if "Expiry" in opt and "Strike" in opt and "Side" in opt:
        strike_val = (
            int(opt["Strike"])
            if float(opt["Strike"]).is_integer()
            else opt["Strike"]
        )
        return f"{sym} {str(opt['Expiry']).upper()} {strike_val} {opt['Side']}"

    raw_sym = opt.get("Option Symbol", "")
    match = re.match(
        r"^([A-Z0-9&amp;-]+?)(\d{2}[A-Z]{3}|\d{5})(\d+(?:\.\d+)?)(CE|PE)$", raw_sym
    )
    if match:
        s_name, exp, strike, opt_type = match.groups()
        return f"{s_name} {exp} {strike} {opt_type}"
    return raw_sym


def format_and_send_telegram_alerts(
    raw_results: list, quotes_map: dict, option_results: list
):
    candle_bucket = get_current_3m_bucket()

    opts_by_stock_scanner = {}
    for opt in option_results or []:
        key = (opt["Stock"], opt["Scanner"])
        opts_by_stock_scanner.setdefault(key, []).append(opt)

    seen = set()
    for item in raw_results:
        sym = item["Symbol"]
        sc_name = item.get("Scanner", "-")
        key = (sym, sc_name)
        if key in seen:
            continue
        seen.add(key)

        alert_key = (sym, sc_name, candle_bucket)
        if alert_key in st.session_state.sent_alerts:
            continue

        q = quotes_map.get(sym, {})
        ltp = q.get("ltp") or item.get("LTP", 0.0)
        bid_qty = int(q.get("bid_qty", 0))
        offer_qty = int(q.get("offer_qty", 0))

        safe_sym = html.escape(str(sym))
        safe_sc = html.escape(str(sc_name))

        lines = [
            f"&lt;b&gt;{safe_sym}&lt;/b&gt; | LTP: {ltp:.2f} | {safe_sc}",
            f"Bid: {bid_qty:,} | Offer: {offer_qty:,}",
        ]

        matched_opts = opts_by_stock_scanner.get(key, [])
        if matched_opts:
            strike_lines = []
            for opt in matched_opts:
                clean_strike_name = html.escape(format_option_display(sym, opt))
                opt_bid = opt.get("Opt Bid Qty", 0)
                opt_offer = opt.get("Opt Offer Qty", 0)
                opt_type = str(opt.get("Type", "")).strip().upper()

                if "ATM" in opt_type:
                    strike_lines.append(
                        f"&lt;b&gt;{clean_strike_name} - Bid: {opt_bid:,} | Offer:"
                        f" {opt_offer:,}&lt;/b&gt;"
                    )
                else:
                    strike_lines.append(
                        f"{clean_strike_name} - Bid: {opt_bid:,} | Offer: {opt_offer:,}"
                    )

            lines.append("\nOption Strikes:\n\n" + "\n\n".join(strike_lines))

        msg_text = "\n".join(lines)
        telegram_engine.send_telegram_alert(msg_text)
        st.session_state.sent_alerts.add(alert_key)


def build_display_table(results: list, quotes_map: dict) -&gt; pd.DataFrame:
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
            "3m Vol": f"{item.get('3m Vol', 0):,}",
        })
        serial_no += 1

    return pd.DataFrame(rows)


def build_option_table(opt_results: list) -&gt; pd.DataFrame:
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


def execute_scan_cycle(target_scanner_ids: list, force_refresh: bool = False):
    """Executes one complete fetch -&gt; scan -&gt; option filter -&gt; telegram alert cycle."""
    access_token = get_active_access_token()
    if not access_token:
        st.error("Please generate or set a Zerodha Kite Access Token in the sidebar first.")
        return

    today_key = now_ist().strftime("%Y-%m-%d")
    log_with_time(f"--- Scan Triggered | Scanners: {target_scanner_ids} ---")
    kite, universe, options_map = get_client_and_universe(access_token, today_key)
    direction = get_selected_direction(target_scanner_ids)

    need_15m = any(
        sc_id in (1, 2, 3, 4, 5, 6, 7, 8) for sc_id in target_scanner_ids
    )
    need_day = any(sc_id in (7, 8) for sc_id in target_scanner_ids)

    prev_dir = st.session_state.loaded_level.get("direction")
    direction_mismatch = prev_dir != direction and prev_dir != "ALL"

    must_fetch = (
        st.session_state.market_data is None
        or len(st.session_state.market_data) == 0
        or force_refresh
        or direction_mismatch
        or (need_15m and not st.session_state.loaded_level["15m"])
        or (need_day and not st.session_state.loaded_level["day"])
    )

    if must_fetch:
        log_with_time("Fetching historical snapshot...")
        progress_bar = st.progress(0, text="Fetching F&amp;O market data...")

        def update_progress(done, total, sym):
            if total &gt; 0 and (done % 5 == 0 or done == total):
                progress_bar.progress(
                    done / total, text=f"Fetching {sym} ({done}/{total})..."
                )

        st.session_state.market_data = data_engine.fetch_market_snapshot(
            kite,
            universe,
            direction=direction,
            need_15m=need_15m,
            need_day=need_day,
            max_workers=30,
            progress_callback=update_progress,
        )
        st.session_state.loaded_level = {
            "15m": need_15m,
            "day": need_day,
            "direction": direction,
        }
        progress_bar.empty()
        log_with_time(
            "Historical snapshot fetched for"
            f" {len(st.session_state.market_data or {})} stocks."
        )

        if st.session_state.market_data:
            filtered_universe = {
                sym: universe[sym]
                for sym in st.session_state.market_data
                if sym in universe
            }
            if st.session_state.live_engine is None:
                log_with_time("Starting LiveMarketEngine...")
                st.session_state.live_engine = LiveMarketEngine(
                    filtered_universe,
                    st.session_state.market_data,
                    access_token=access_token,
                )
                st.session_state.live_engine.start()
                log_with_time("LiveMarketEngine started.")
            else:
                log_with_time("Updating LiveMarketEngine subscriptions...")
                with st.session_state.live_engine.lock:
                    st.session_state.live_engine.market_data = (
                        st.session_state.market_data
                    )
                    st.session_state.live_engine.universe = filtered_universe
                    st.session_state.live_engine.token_to_symbol = {
                        tok: sym for sym, tok in filtered_universe.items()
                    }
                    st.session_state.live_engine.tokens = list(filtered_universe.values())
                    st.session_state.live_engine.candle_start_vol.clear()
                    st.session_state.live_engine.candle_start_vol_15m.clear()
                    st.session_state.live_engine._initialize_closed_indicators()
                    if getattr(st.session_state.live_engine, "kws", None) is not None:
                        st.session_state.live_engine.kws.subscribe(
                            st.session_state.live_engine.tokens
                        )
                        st.session_state.live_engine.kws.set_mode(
                            st.session_state.live_engine.kws.MODE_FULL,
                            st.session_state.live_engine.tokens,
                        )

    if not st.session_state.market_data:
        st.info("No NFO stocks matched the pre-filter criteria.")
        return

    with st.spinner("Scanning NFO stocks &amp; filtering Option Chain..."):
        if st.session_state.live_engine is not None:
            live_snapshot = st.session_state.live_engine.get_snapshot()

            sample_sym = next(iter(live_snapshot), None)
            if sample_sym:
                d = live_snapshot[sample_sym]
                sample_info = (
                    f"{sample_sym} LTP={d.get('ltp')}, 3mVol={d.get('vol_3m')}"
                )
            else:
                sample_info = "Empty"
            log_with_time(
                f"[App Run] Live snapshot stocks: {len(live_snapshot)} | Sample:"
                f" {sample_info}"
            )

            st.session_state.market_data = live_snapshot
            st.session_state.quotes_map = {
                sym: {
                    "ltp": d.get("ltp", 0.0),
                    "pct_change": d.get("pct_change", 0.0),
                    "bid_qty": d.get("bid_qty", 0),
                    "offer_qty": d.get("offer_qty", 0),
                }
                for sym, d in live_snapshot.items()
            }
        else:
            st.session_state.quotes_map = {
                sym: {
                    "ltp": d["ltp"],
                    "pct_change": d["pct_change"],
                    "bid_qty": d.get("bid_qty", 0),
                    "offer_qty": d.get("offer_qty", 0),
                }
                for sym, d in st.session_state.market_data.items()
            }

        st.session_state.raw_results = scanner_engine.run_all_scanners(
            st.session_state.market_data,
            selected_ids=target_scanner_ids,
        )
        st.session_state.last_scan_time = now_ist().strftime("%H:%M:%S")
        log_with_time(
            f"Scanner finished. Matches found: {len(st.session_state.raw_results)}"
        )

        if st.session_state.raw_results:
            enriched_results = []
            for res in st.session_state.raw_results:
                sym = res["Symbol"]
                q_info = st.session_state.quotes_map.get(sym, {})
                res_copy = dict(res)
                res_copy["LTP"] = q_info.get("ltp", res["LTP"])
                enriched_results.append(res_copy)

            st.session_state.option_results, underlying_depth = (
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
                if sym not in st.session_state.quotes_map:
                    st.session_state.quotes_map[sym] = {}
                st.session_state.quotes_map[sym]["bid_qty"] = u_depth.get("bid_qty", 0)
                st.session_state.quotes_map[sym]["offer_qty"] = u_depth.get(
                    "offer_qty", 0
                )
                if u_depth.get("ltp"):
                    st.session_state.quotes_map[sym]["ltp"] = u_depth["ltp"]

            log_with_time(
                "Option Chain filter finished. Valid strikes:"
                f" {len(st.session_state.option_results)}"
            )

            if hasattr(telegram_engine, "format_and_send_telegram_alerts"):
                telegram_engine.format_and_send_telegram_alerts(
                    st.session_state.raw_results,
                    st.session_state.quotes_map,
                    st.session_state.option_results,
                )
            else:
                format_and_send_telegram_alerts(
                    st.session_state.raw_results,
                    st.session_state.quotes_map,
                    st.session_state.option_results,
                )
        else:
            st.session_state.option_results = []


# --- Session State Initialization ---
for key, default in [
    ("market_data", None),
    ("quotes_map", {}),
    ("raw_results", None),
    ("option_results", None),
    ("live_engine", None),
    ("sent_alerts", set()),
    ("loaded_level", {"15m": False, "day": False, "direction": None}),
    ("last_auto_bucket", None),
    ("last_scan_time", None),
    ("kite_access_token", ""),
]:
    if key not in st.session_state:
        st.session_state[key] = default

# --- Sidebar Login &amp; Controls ---
handle_zerodha_sidebar_login()

st.sidebar.header("⏱️ Auto-Run Scheduler (IST)")
auto_run_enabled = st.sidebar.toggle("Enable Auto-Run (3m Candles)", value=True)

now_dt = now_ist()
scheduled_ids = get_scheduled_scanner_ids(now_dt)

st.sidebar.caption(
    "**Schedule Rules (3m TF - IST):**\n"
    "- **Scanners 1 &amp; 2:** 09:30 – 11:00:59\n"
    "- **Scanners 3 – 8:** 09:45 – 15:00:59"
)

if auto_run_enabled:
    if scheduled_ids:
        st.sidebar.info(f"🕒 Active Window Scanners: {scheduled_ids}")
    else:
        st.sidebar.warning("⏸️ Outside Scheduled Window (09:30 – 15:00 IST)")

if st.session_state.last_scan_time:
    st.sidebar.caption(f"Last Scan (IST): **{st.session_state.last_scan_time}**")

st.sidebar.divider()
st.sidebar.header("Manual Scanners")
manual_selected_ids = []
for scanner in scanner_engine.SCANNER_CATALOG:
    default_checked = scanner["id"] in scheduled_ids if auto_run_enabled else False
    if st.sidebar.checkbox(
        scanner["name"], value=default_checked, key=f"sc_{scanner['id']}"
    ):
        manual_selected_ids.append(scanner["id"])

if st.session_state.live_engine is not None:
    st.sidebar.success("🟢 Live WebSocket Active")

col1, col2, col3 = st.columns([1, 1.3, 4.7])
with col1:
    run_clicked = st.button("🚀 Run", type="primary", use_container_width=True)
with col2:
    refresh_clicked = st.button("🔄 Refresh Data", use_container_width=True)
with col3:
    if auto_run_enabled:
        next_trigger = get_next_3m_trigger_time(now_dt)
        st.caption(
            f"⏳ Auto-Run Active | Next 3m Scan at **{next_trigger.strftime('%H:%M:%S')} IST**"
        )

# --- 1. Manual Trigger Handling ---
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
            execute_scan_cycle(ids_to_run, force_refresh=refresh_clicked)
        except Exception as e:
            log_with_time(f"ERROR: {e}")
            st.error(f"Error: {e}")

# --- 2. Automatic 3-Minute Candle Close Trigger ---
elif auto_run_enabled and scheduled_ids:
    current_bucket = get_current_3m_bucket(now_dt)
    # Wait TRIGGER_SECOND (2s) past the 3-minute boundary so closed candle ticks settle
    if now_dt.second &gt;= TRIGGER_SECOND and st.session_state.last_auto_bucket != current_bucket:
        st.session_state.last_auto_bucket = current_bucket
        try:
            execute_scan_cycle(scheduled_ids, force_refresh=False)
        except Exception as e:
            log_with_time(f"AUTO-RUN ERROR: {e}")
            st.error(f"Auto-Run Error: {e}")

# --- Display Results ---
if st.session_state.raw_results is not None:
    st.subheader("📊 Matched NFO Stocks")
    if len(st.session_state.raw_results) &gt; 0:
        df_display = build_display_table(
            st.session_state.raw_results, st.session_state.quotes_map
        )
        styled_df = df_display.style.map(style_change_col, subset=["Change %"])
        st.dataframe(styled_df, use_container_width=True, hide_index=True)

        st.subheader(
            "🎯 Filtered Option Strikes (OI &gt; 600 | Vol &gt; 600 | Spread &lt; 2%)"
        )
        if st.session_state.option_results:
            df_opts = build_option_table(st.session_state.option_results)
            st.dataframe(df_opts, use_container_width=True, hide_index=True)
        else:
            st.info(
                "No option strikes met the liquidity (OI &gt; 600, Vol &gt; 600) and spread"
                " (&lt; 2%) criteria."
            )
    else:
        st.info("No NFO stocks matched the selected scanner conditions.")

# --- Non-Blocking Auto-Refresh Loop for Scheduled Execution ---
if auto_run_enabled:
    now_after = now_ist()
    # Keep polling between 09:29 and 15:02 IST so 09:30:02 and 15:00:02 are never missed
    if dt_time(9, 29) &lt;= now_after.time() &lt;= dt_time(15, 2):
        time.sleep(1)
        st.rerun()
