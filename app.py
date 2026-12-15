# app.py
from datetime import datetime, time as dt_time, timedelta
import time
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo
import config
import data_engine
from kiteconnect import KiteConnect
import option_chain
import pandas as pd
import scanner_engine
import streamlit as st
import telegram_engine
from ticker_engine import LiveMarketEngine

IST = ZoneInfo("Asia/Kolkata")
TRIGGER_SECOND = 2  # ക്യാൻഡിൽ ക്ലോസ് ചെയ്ത് കൃത്യം 2-ാം സെക്കൻഡിൽ സ്കാൻ തുടങ്ങുന്നു


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


st.set_page_config(page_title="NFO Stock & Option Scanner", layout="wide")


def log_with_time(msg: str):
    now_str = now_ist().strftime("%H:%M:%S.%f")[:-3]
    print(f"[{now_str}] {msg}", flush=True)


def handle_zerodha_sidebar_login():
    st.sidebar.header("🔐 Zerodha Login")
    kite_auth = KiteConnect(api_key=config.API_KEY)

    query_params = st.query_params
    if "request_token" in query_params:
        req_token = query_params["request_token"]
        try:
            session_data = kite_auth.generate_session(
                req_token, api_secret=config.API_SECRET
            )
            config.save_access_token(session_data["access_token"])
            st.cache_resource.clear()
            st.query_params.clear()
            st.sidebar.success("✅ Login Successful! Token Saved.")
            st.rerun()
        except Exception as e:
            st.query_params.clear()
            st.sidebar.error(f"Auto-Login Failed: {e}")

    current_token = config.get_access_token()
    if current_token:
        st.sidebar.caption(f"Token Status: 🟢 Active (`...{current_token[-6:]}`)")
    else:
        st.sidebar.warning("⚠️ No Active Token. Please Login.")

    with st.sidebar.expander(
        "🔄 Generate / Refresh Token", expanded=not bool(current_token)
    ):
        st.link_button(
            "1. Open Kite Login",
            kite_auth.login_url(),
            use_container_width=True,
        )
        redirect_input = st.text_input(
            "2. Paste Redirect URL or Request Token:",
            placeholder="https://127.0.0.1/?request_token=...",
            key="kite_redirect_input",
        )
        if st.button("Generate Token", use_container_width=True):
            if redirect_input:
                try:
                    raw_val = redirect_input.strip()
                    if "request_token=" in raw_val:
                        parsed = urlparse(raw_val)
                        req_token = parse_qs(parsed.query).get(
                            "request_token", [None]
                        )[0]
                    else:
                        req_token = raw_val

                    if req_token:
                        session_data = kite_auth.generate_session(
                            req_token, api_secret=config.API_SECRET
                        )
                        config.save_access_token(session_data["access_token"])
                        st.cache_resource.clear()
                        st.sidebar.success("✅ Access Token Updated!")
                        st.rerun()
                    else:
                        st.error("Invalid Redirect URL or Request Token.")
                except Exception as e:
                    st.error(f"Token Error: {e}")
            else:
                st.warning("Paste the Redirect URL first.")


@st.cache_resource
def get_client_and_universe(access_token: str):
    kite = data_engine.get_kite_client(access_token)
    universe = data_engine.get_nfo_equity_universe(kite)
    options_map = option_chain.load_nfo_options_map(kite)
    return kite, universe, options_map


@st.cache_resource
def get_live_engine(access_token: str) -> LiveMarketEngine:
    engine = LiveMarketEngine(access_token=access_token)
    engine.start()
    return engine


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
        ltp = float(q.get("ltp") or item["LTP"])
        pct_change = float(
            q.get("pct_change") if "pct_change" in q else item.get("% Chg", 0.0)
        )
        bid_qty = int(q.get("bid_qty", 0))
        offer_qty = int(q.get("offer_qty", 0))

        rows.append({
            "No.": serial_no,
            "Symbol": sym,
            "Scanner": sc_name,
            "LTP": round(ltp, 2),
            "Change %": round(pct_change, 2),
            "Bid Qty": bid_qty,
            "Offer Qty": offer_qty,
            "3m Vol": int(item.get("3m Vol", 0)),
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
            "Stock LTP": round(float(opt["Stock LTP"]), 2),
            "Stock Bid Qty": int(opt.get("Stock Bid Qty", 0)),
            "Stock Offer Qty": int(opt.get("Stock Offer Qty", 0)),
            "Option Symbol": opt["Option Symbol"],
            "Strike": float(opt["Strike"]),
            "Type": opt["Type"],
            "Opt LTP": round(float(opt["Opt LTP"]), 2),
            "Opt Bid Qty": int(opt.get("Opt Bid Qty", 0)),
            "Opt Offer Qty": int(opt.get("Opt Offer Qty", 0)),
            "Spread %": round(float(opt["Spread %"]), 2),
            "OI": int(opt["OI"]),
            "Volume": int(opt["Volume"]),
            "Lot Size": int(opt["Lot Size"]),
        })
    return pd.DataFrame(rows)


def style_change_col(val):
    if isinstance(val, (int, float)):
        if val > 0:
            return "color: #00b050; font-weight: 600;"
        elif val < 0:
            return "color: #ff4b4b; font-weight: 600;"
    return ""


def execute_scan_cycle(target_scanner_ids: list, force_refresh: bool = False):
    active_token = config.get_access_token()
    if not active_token:
        st.error("⚠️ Zerodha Access Token ലഭ്യമല്ല. ഇടതുവശത്തെ സൈഡ്‌ബാറിൽ ലോഗിൻ ചെയ്യുക.")
        return

    log_with_time(f"--- Scan Triggered | Scanners: {target_scanner_ids} ---")
    kite, universe, options_map = get_client_and_universe(active_token)
    live_engine = get_live_engine(active_token)
    direction = get_selected_direction(target_scanner_ids)

    catalog_by_id = {sc["id"]: sc for sc in scanner_engine.SCANNER_CATALOG}
    need_15m = any(
        catalog_by_id.get(sc_id, {}).get("needs_15m", True)
        for sc_id in target_scanner_ids
    )
    need_day = any(
        catalog_by_id.get(sc_id, {}).get("needs_day", sc_id in (7, 8))
        for sc_id in target_scanner_ids
    )

    ws_connected = getattr(live_engine, "_is_connected", False)
    if st.session_state.market_data is None or force_refresh or not ws_connected:
        st.session_state.market_data = {}
        st.session_state.loaded_level = {"15m": False, "day": False}

    need_upgrade_15m = need_15m and not st.session_state.loaded_level["15m"]
    need_upgrade_day = need_day and not st.session_state.loaded_level["day"]

    missing_universe = {
        sym: tok
        for sym, tok in universe.items()
        if sym not in st.session_state.market_data
        or (need_upgrade_15m and st.session_state.market_data[sym].get("15m") is None)
        or (need_upgrade_day and st.session_state.market_data[sym].get("day") is None)
    }

    if missing_universe:
        log_with_time(
            f"Fetching historical snapshot for {len(missing_universe)} symbols..."
        )
        progress_bar = st.progress(0, text="Fetching F&O market data...")

        def update_progress(done, total, sym):
            if total > 0 and (done % 5 == 0 or done == total):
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
        st.session_state.market_data.update(fetched_data)
        st.session_state.loaded_level["15m"] = (
            st.session_state.loaded_level["15m"] or need_15m
        )
        st.session_state.loaded_level["day"] = (
            st.session_state.loaded_level["day"] or need_day
        )
        progress_bar.empty()
        log_with_time(
            f"Historical snapshot ready ({len(st.session_state.market_data)} total stocks)."
        )

        if st.session_state.market_data:
            filtered_universe = {
                sym: universe[sym]
                for sym in st.session_state.market_data
                if sym in universe
            }
            live_engine.update_universe(
                filtered_universe, st.session_state.market_data
            )

    if not st.session_state.market_data:
        st.info("No NFO stocks matched the pre-filter criteria.")
        return

    with st.spinner("Scanning NFO stocks & filtering Option Chain..."):
        live_snapshot = (
            live_engine.get_snapshot()
            if getattr(live_engine, "_is_connected", False)
            else {}
        )
        active_data = live_snapshot if live_snapshot else st.session_state.market_data

        sample_sym = next(iter(active_data), None)
        if sample_sym:
            d = active_data[sample_sym]
            sample_info = f"{sample_sym} LTP={d.get('ltp')}, 3mVol={d.get('vol_3m')}"
        else:
            sample_info = "Empty"
        log_with_time(
            f"[App Run] Live snapshot stocks: {len(active_data)} | Sample: {sample_info}"
        )

        st.session_state.quotes_map = {
            sym: {
                "ltp": d.get("ltp", 0.0),
                "pct_change": d.get("pct_change", 0.0),
                "bid_qty": d.get("bid_qty", 0),
                "offer_qty": d.get("offer_qty", 0),
            }
            for sym, d in active_data.items()
        }

        raw_matches = scanner_engine.run_all_scanners(
            active_data,
            selected_ids=target_scanner_ids,
        )

        st.session_state.raw_results = [
            res
            for res in raw_matches
            if float(
                st.session_state.quotes_map.get(res["Symbol"], {}).get("ltp")
                or res.get("LTP", 0.0)
            )
            > data_engine.MIN_LTP_GATE
        ]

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

            telegram_engine.format_and_send_telegram_alerts(
                st.session_state.raw_results,
                st.session_state.quotes_map,
                st.session_state.option_results,
            )
        else:
            st.session_state.option_results = []


for key, default in [
    ("market_data", None),
    ("quotes_map", {}),
    ("raw_results", None),
    ("option_results", None),
    ("sent_alerts", set()),
    ("loaded_level", {"15m": False, "day": False}),
    ("last_auto_bucket", None),
    ("last_scan_time", None),
    ("prev_scheduled_ids", None),
]:
    if key not in st.session_state:
        st.session_state[key] = default

handle_zerodha_sidebar_login()
st.sidebar.divider()

active_access_token = config.get_access_token()
live_engine_instance = (
    get_live_engine(active_access_token) if active_access_token else None
)

st.sidebar.header("⏱️ Auto-Run Scheduler")
auto_run_enabled = st.sidebar.toggle("Enable Auto-Run (3m Candles)", value=True)

now_dt = now_ist()
scheduled_ids = get_scheduled_scanner_ids(now_dt)

if auto_run_enabled and st.session_state.prev_scheduled_ids != scheduled_ids:
    for scanner in scanner_engine.SCANNER_CATALOG:
        st.session_state[f"sc_{scanner['id']}"] = scanner["id"] in scheduled_ids
    st.session_state.prev_scheduled_ids = list(scheduled_ids)

st.sidebar.caption(
    "**Schedule Rules (3m TF):**\n"
    "- **Scanners 1 & 2:** 09:30 – 11:00\n"
    "- **Scanners 3 – 8:** 09:45 – 15:00"
)

if auto_run_enabled:
    if scheduled_ids:
        st.sidebar.info(f"🕒 Active Window Scanners: {scheduled_ids}")
    else:
        st.sidebar.warning("⏸️ Outside Scheduled Window (09:30 – 15:00)")

if st.session_state.last_scan_time:
    st.sidebar.caption(f"Last Scan: **{st.session_state.last_scan_time}**")

st.sidebar.divider()
st.sidebar.header("Manual Scanners")
manual_selected_ids = []
for scanner in scanner_engine.SCANNER_CATALOG:
    cb_key = f"sc_{scanner['id']}"
    if cb_key not in st.session_state:
        st.session_state[cb_key] = (
            scanner["id"] in scheduled_ids if auto_run_enabled else False
        )
    if st.sidebar.checkbox(scanner["name"], key=cb_key):
        manual_selected_ids.append(scanner["id"])

if live_engine_instance and live_engine_instance.tokens:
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
            f"⏳ Auto-Run Active | Next 3m Scan at **{next_trigger.strftime('%H:%M:%S')}**"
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
            execute_scan_cycle(ids_to_run, force_refresh=refresh_clicked)
        except Exception as e:
            log_with_time(f"ERROR: {e}")
            st.error(f"Error: {e}")

elif auto_run_enabled and scheduled_ids:
    current_bucket = get_current_3m_bucket(now_dt)
    if (
        now_dt.second >= TRIGGER_SECOND
        and st.session_state.last_auto_bucket != current_bucket
    ):
        st.session_state.last_auto_bucket = current_bucket
        try:
            execute_scan_cycle(scheduled_ids, force_refresh=False)
        except Exception as e:
            log_with_time(f"AUTO-RUN ERROR: {e}")
            st.error(f"Auto-Run Error: {e}")

if st.session_state.raw_results is not None:
    st.subheader("📊 Matched NFO Stocks")
    if len(st.session_state.raw_results) > 0:
        df_display = build_display_table(
            st.session_state.raw_results, st.session_state.quotes_map
        )
        styled_df = df_display.style.map(style_change_col, subset=["Change %"])
        st.dataframe(
            styled_df,
            use_container_width=True,
            hide_index=True,
            column_config={
                "No.": st.column_config.NumberColumn(format="%d"),
                "LTP": st.column_config.NumberColumn(format="%.2f"),
                "Change %": st.column_config.NumberColumn(format="%+.2f%%"),
                "Bid Qty": st.column_config.NumberColumn(format="%d"),
                "Offer Qty": st.column_config.NumberColumn(format="%d"),
                "3m Vol": st.column_config.NumberColumn(format="%d"),
            },
        )

        st.subheader(
            "🎯 Filtered Option Strikes (OI > 600 | Vol > 600 | Spread < 2%)"
        )
        if st.session_state.option_results:
            df_opts = build_option_table(st.session_state.option_results)
            st.dataframe(
                df_opts,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "No.": st.column_config.NumberColumn(format="%d"),
                    "Stock LTP": st.column_config.NumberColumn(format="%.2f"),
                    "Stock Bid Qty": st.column_config.NumberColumn(format="%d"),
                    "Stock Offer Qty": st.column_config.NumberColumn(format="%d"),
                    "Strike": st.column_config.NumberColumn(format="%.2f"),
                    "Opt LTP": st.column_config.NumberColumn(format="%.2f"),
                    "Opt Bid Qty": st.column_config.NumberColumn(format="%d"),
                    "Opt Offer Qty": st.column_config.NumberColumn(format="%d"),
                    "Spread %": st.column_config.NumberColumn(format="%.2f%%"),
                    "OI": st.column_config.NumberColumn(format="%d"),
                    "Volume": st.column_config.NumberColumn(format="%d"),
                    "Lot Size": st.column_config.NumberColumn(format="%d"),
                },
            )
        else:
            st.info(
                "No option strikes met the liquidity (OI > 600, Vol > 600) and spread"
                " (< 2%) criteria."
            )
    else:
        st.info("No NFO stocks matched the selected scanner conditions.")

if auto_run_enabled:
    now_after = now_ist()
    if dt_time(9, 29) <= now_after.time() <= dt_time(15, 2):
        next_trigger_dt = get_next_3m_trigger_time(now_after)
        sleep_seconds = (next_trigger_dt - now_after).total_seconds()
        if sleep_seconds > 0:
            time.sleep(sleep_seconds)
        st.rerun()
