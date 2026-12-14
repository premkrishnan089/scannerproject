# telegram_engine.py
from datetime import datetime
import html
import os
import re
from zoneinfo import ZoneInfo
import requests

try:
    import streamlit as st
    from streamlit.runtime.scriptrunner import get_script_run_ctx

    _HAS_ST = True
except Exception:
    _HAS_ST = False

IST = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def _get_secret(key: str, default: str = "") -> str:
    if _HAS_ST:
        try:
            if key in st.secrets:
                return str(st.secrets[key]).strip()
        except Exception:
            pass
    return os.environ.get(key, default).strip()


BOT_TOKEN = _get_secret("BOT_TOKEN")
DEFAULT_CHAT_ID = _get_secret("DEFAULT_CHAT_ID")

_fallback_sent_alerts = set()
_fallback_chat_id = None

SCANNERS_3_TO_8 = {
    "Third CE",
    "Third PE",
    "Third CE Plus",
    "Third PE Plus",
    "Volume Breaker",
    "Volume Break Down",
}

MIN_OPTION_OI = 600
MIN_OPTION_VOLUME = 600
MAX_OPTION_SPREAD_PCT = 2.0


def _in_streamlit_runtime() -> bool:
    if not _HAS_ST:
        return False
    try:
        return get_script_run_ctx() is not None
    except Exception:
        return False


def _get_sent_alerts_set() -> set:
    if _in_streamlit_runtime():
        if "sent_alerts" not in st.session_state:
            st.session_state.sent_alerts = set()
        return st.session_state.sent_alerts
    return _fallback_sent_alerts


def get_active_chat_id() -> str:
    global _fallback_chat_id
    in_st = _in_streamlit_runtime()

    if in_st and "active_tg_chat_id" in st.session_state:
        return st.session_state.active_tg_chat_id
    if not in_st and _fallback_chat_id:
        return _fallback_chat_id

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates"
    try:
        response = requests.get(url, timeout=8).json()
        if response.get("ok") and response.get("result"):
            for entry in reversed(response["result"]):
                for key in ("message", "channel_post", "my_chat_member"):
                    if key in entry and "chat" in entry[key]:
                        latest_id = str(entry[key]["chat"]["id"])
                        if in_st:
                            st.session_state.active_tg_chat_id = latest_id
                        else:
                            _fallback_chat_id = latest_id
                        return latest_id
    except Exception:
        pass

    return DEFAULT_CHAT_ID


def send_telegram_alert(message: str):
    global _fallback_chat_id
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    chat_id = get_active_chat_id()
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
    }
    try:
        response = requests.post(url, data=payload, timeout=10)
        if response.status_code != 200:
            if _in_streamlit_runtime() and "active_tg_chat_id" in st.session_state:
                del st.session_state["active_tg_chat_id"]
            else:
                _fallback_chat_id = None
        response.raise_for_status()
    except Exception:
        pass


def get_current_3m_bucket() -> str:
    now = now_ist()
    floored_minute = (now.minute // 3) * 3
    return now.replace(minute=floored_minute, second=0, microsecond=0).strftime(
        "%Y-%m-%d %H:%M"
    )


def format_option_display(sym: str, opt: dict) -> str:
    if "Expiry" in opt and "Strike" in opt and "Side" in opt:
        strike_val = (
            int(opt["Strike"])
            if float(opt["Strike"]).is_integer()
            else opt["Strike"]
        )
        return f"{sym} {str(opt['Expiry']).upper()} {strike_val} {opt['Side']}"

    raw_sym = opt.get("Option Symbol", "")
    match = re.match(
        r"^([A-Z0-9&-]+?)(\d{2}[A-Z]{3}|\d{5})(\d+(?:\.\d+)?)(CE|PE)$", raw_sym
    )
    if match:
        s_name, exp, strike, opt_type = match.groups()
        return f"{s_name} {exp} {strike} {opt_type}"
    return raw_sym


def _is_valid_liquid_strike(opt: dict) -> bool:
    try:
        oi = int(opt.get("OI") if opt.get("OI") is not None else 0)
        volume = int(opt.get("Volume") if opt.get("Volume") is not None else 0)
        raw_spread = opt.get("Spread %")
        if raw_spread is None:
            return False
        spread_pct = float(raw_spread)
        opt_ltp = float(
            opt.get("Opt LTP") if opt.get("Opt LTP") is not None else 0.0
        )
        opt_bid = int(
            opt.get("Opt Bid Qty") if opt.get("Opt Bid Qty") is not None else 0
        )
        opt_offer = int(
            opt.get("Opt Offer Qty") if opt.get("Opt Offer Qty") is not None else 0
        )
    except (TypeError, ValueError):
        return False

    return (
        opt_ltp > 0
        and opt_bid > 0
        and opt_offer > 0
        and oi > MIN_OPTION_OI
        and volume > MIN_OPTION_VOLUME
        and 0.0 <= spread_pct < MAX_OPTION_SPREAD_PCT
    )


def format_and_send_telegram_alerts(
    raw_results: list, quotes_map: dict, option_results: list
):
    if not raw_results:
        return

    sent_alerts = _get_sent_alerts_set()
    candle_bucket = get_current_3m_bucket()

    independent_items = []
    sc_3_to_8_items = []

    for item in raw_results:
        sc_name = item.get("Scanner", "-")
        if sc_name in SCANNERS_3_TO_8:
            sc_3_to_8_items.append(item)
        else:
            independent_items.append(item)

    qualifying_3_to_8 = []
    for item in sc_3_to_8_items:
        sym = item["Symbol"]
        sc_name = item.get("Scanner", "-")
        side = "PE" if "PE" in sc_name or "Break Down" in sc_name else "CE"

        q = quotes_map.get(sym, {})
        bid_qty = int(q.get("bid_qty") or 0)
        offer_qty = int(q.get("offer_qty") or 0)

        if side == "CE" and bid_qty > offer_qty:
            qualifying_3_to_8.append(item)
        elif side == "PE" and bid_qty < offer_qty:
            qualifying_3_to_8.append(item)

    final_3_to_8 = (
        qualifying_3_to_8 if len(qualifying_3_to_8) > 0 else sc_3_to_8_items
    )

    items_to_process = independent_items + final_3_to_8

    opts_by_stock_scanner = {}
    for opt in option_results or []:
        if not _is_valid_liquid_strike(opt):
            continue
        key = (opt["Stock"], opt["Scanner"])
        opts_by_stock_scanner.setdefault(key, []).append(opt)

    seen = set()
    for item in items_to_process:
        sym = item["Symbol"]
        sc_name = item.get("Scanner", "-")
        key = (sym, sc_name)
        if key in seen:
            continue
        seen.add(key)

        alert_key = (sym, sc_name, candle_bucket)
        if alert_key in sent_alerts:
            continue

        q = quotes_map.get(sym, {})
        ltp = q.get("ltp") or item.get("LTP", 0.0)
        bid_qty = int(q.get("bid_qty") or 0)
        offer_qty = int(q.get("offer_qty") or 0)

        side = "PE" if "PE" in sc_name or "Break Down" in sc_name else "CE"

        underlying_a_plus = (side == "CE" and bid_qty > offer_qty) or (
            side == "PE" and bid_qty < offer_qty
        )
        underlying_tag = " <b>A+</b>" if underlying_a_plus else ""

        safe_sym = html.escape(str(sym))
        safe_sc = html.escape(str(sc_name))

        lines = [
            f"<b>{safe_sym}</b> | LTP: {ltp:.2f} | {safe_sc}",
            f"Bid: {bid_qty:,} | Offer: {offer_qty:,}{underlying_tag}",
        ]

        matched_opts = opts_by_stock_scanner.get(key, [])
        if matched_opts:
            strike_lines = []
            for opt in matched_opts:
                clean_strike_name = html.escape(format_option_display(sym, opt))
                opt_ltp = float(opt.get("Opt LTP") or 0.0)
                lot_size = int(opt.get("Lot Size") or 0)
                opt_bid = int(opt.get("Opt Bid Qty") or 0)
                opt_offer = int(opt.get("Opt Offer Qty") or 0)
                opt_type = str(opt.get("Type", "")).strip().upper()
                opt_side = str(opt.get("Side", side)).strip().upper()

                ce_chg_oi = int(opt.get("CE Change in OI") or 0)
                pe_chg_oi = int(opt.get("PE Change in OI") or 0)

                opt_a_plus = opt_bid > opt_offer

                grade = ""
                if opt_a_plus:
                    if opt_side == "CE" and pe_chg_oi > ce_chg_oi:
                        grade = "A++"
                    elif opt_side == "PE" and ce_chg_oi > pe_chg_oi:
                        grade = "A++"
                    else:
                        grade = "A+"

                if "ATM" in opt_type:
                    opt_tag = f" {grade}" if grade else ""
                    strike_lines.append(
                        f"<b>{clean_strike_name} | LTP: {opt_ltp:.2f} | Lot: {lot_size:,}\n"
                        f"Bid: {opt_bid:,} | Offer: {opt_offer:,}{opt_tag}</b>"
                    )
                else:
                    opt_tag_html = f" <b>{grade}</b>" if grade else ""
                    strike_lines.append(
                        f"{clean_strike_name} | LTP: {opt_ltp:.2f} | Lot: {lot_size:,}\n"
                        f"Bid: {opt_bid:,} | Offer: {opt_offer:,}{opt_tag_html}"
                    )

            lines.append("\nOption Strikes:\n\n" + "\n\n\n".join(strike_lines))

        msg_text = "\n".join(lines)
        send_telegram_alert(msg_text)
        sent_alerts.add(alert_key)
