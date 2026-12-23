# telegram_engine.py

from datetime import datetime
import html
import os
import re
import time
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
_fallback_alert_cooldown: dict[tuple[str, str], float] = {}
LAST_SENT_TIME_STR = ""
COOLDOWN_SECONDS = 0  # 15-minute cooldown disabled

PRIMARY_SCANNERS = {
    "First CE",
    "First PE",
    "Third CE Plus",
    "Third PE Plus",
    "Volume Breaker",
    "Volume Break Down",
}
SECONDARY_SCANNERS = {"Third CE", "Third PE"}

SCANNERS_3_TO_8 = {
    "Third CE",
    "Third PE",
    "Third CE Plus",
    "Third PE Plus",
    "Volume Breaker",
    "Volume Break Down",
}

TYPE_PRIORITY = {
    "ATM": 1,
    "ITM-1": 2,
    "OTM-1": 3,
    "ITM-2": 4,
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


def _get_cooldown_dict() -> dict[tuple[str, str], float]:
    if _in_streamlit_runtime():
        if "alert_cooldown" not in st.session_state:
            st.session_state.alert_cooldown = {}
        return st.session_state.alert_cooldown
    return _fallback_alert_cooldown


def _get_side(scanner_name: str) -> str:
    return "PE" if "PE" in scanner_name or "Break Down" in scanner_name else "CE"


def _is_stock_a_plus(side: str, bid_qty: int, offer_qty: int) -> bool:
    if side == "CE":
        return bid_qty > offer_qty
    return offer_qty > bid_qty


def compute_option_grade(opt: dict) -> str:
    side = opt.get("Side", "CE")
    s_bid = int(opt.get("Stock Bid Qty", 0))
    s_offer = int(opt.get("Stock Offer Qty", 0))
    o_bid = int(opt.get("Opt Bid Qty", 0))
    o_offer = int(opt.get("Opt Offer Qty", 0))
    ce_chg = int(opt.get("CE Change in OI", 0))
    pe_chg = int(opt.get("PE Change in OI", 0))

    if side == "CE":
        stock_ok = s_bid > s_offer
        opt_ok = o_bid > o_offer
        oi_ok = pe_chg > ce_chg
    else:
        stock_ok = s_offer > s_bid
        opt_ok = o_bid > o_offer
        oi_ok = ce_chg > pe_chg

    if stock_ok and opt_ok and oi_ok:
        return "A++"
    if (stock_ok and oi_ok) or (stock_ok and opt_ok) or (opt_ok and oi_ok):
        return "A+"
    return ""


def is_valid_grade(grade: str) -> bool:
    return grade in ("A+", "A++")


def can_send_alert(scanner_name: str, symbol: str, now_ts: float | None = None) -> bool:
    # 15-minute cooldown disabled — send every time the scanner triggers
    return True


def mark_alert_sent(scanner_name: str, symbol: str, now_ts: float | None = None):
    if now_ts is None:
        now_ts = time.time()
    cooldown = _get_cooldown_dict()
    key = (scanner_name.strip().lower(), symbol.strip().upper())
    cooldown[key] = now_ts


def get_active_chat_id() -> str:
    return _get_secret("DEFAULT_CHAT_ID") or DEFAULT_CHAT_ID


def send_telegram_alert(message: str) -> bool:
    token = _get_secret("BOT_TOKEN") or BOT_TOKEN
    chat_id = get_active_chat_id()
    if not token or not chat_id:
        print("Telegram Error: Missing BOT_TOKEN or DEFAULT_CHAT_ID in secrets.", flush=True)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        response = requests.post(url, data=payload, timeout=10)
        if response.status_code != 200:
            print(f"Telegram Error: {response.status_code} - {response.text}", flush=True)
            return False
        return True
    except Exception as e:
        print(f"Telegram Exception: {e}", flush=True)
        return False


def get_current_3m_bucket() -> str:
    now = now_ist()
    floored_minute = (now.minute // 3) * 3
    return now.replace(minute=floored_minute, second=0, microsecond=0).strftime(
        "%Y-%m-%d %H:%M"
    )


def _format_option_symbol(raw_sym: str) -> str:
    # Matches patterns like RVNL26DEC185CE -> RVNL DEC 185 CE
    match = re.match(
        r"^([A-Za-z0-9&-]+?)\d{2}(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d+(?:\.\d+)?)(CE|PE)$",
        raw_sym,
        re.IGNORECASE,
    )
    if match:
        stock, month, strike, side = match.groups()
        return f"{stock.upper()} {month.upper()} {strike} {side.upper()}"
    return raw_sym


def format_option_display(sym: str, opt: dict) -> str:
    raw_sym = opt.get("Option Symbol", "")
    formatted = _format_option_symbol(raw_sym)
    if formatted != raw_sym:
        return formatted
    if "Expiry" in opt and "Strike" in opt and "Side" in opt:
        strike_val = (
            int(opt["Strike"])
            if float(opt["Strike"]).is_integer()
            else opt["Strike"]
        )
        return f"{sym} {str(opt['Expiry']).upper()} {strike_val} {opt['Side']}"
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


def select_best_strikes_for_alert(opts: list[dict]) -> list[dict]:
    """
    Rules:
    - Minimum grade required: A+ (or A++). Otherwise skip.
    - Priority order: ATM, ITM-1, OTM-1.
    - Only 1 strike per category.
    - ITM-2 is considered ONLY if NONE of ATM, ITM-1, or OTM-1 have A+ / A++.
    """
    graded = []
    for opt in opts:
        grade = opt.get("Grade") or compute_option_grade(opt)
        if is_valid_grade(grade):
            opt_copy = dict(opt)
            opt_copy["Grade"] = grade
            graded.append(opt_copy)

    if not graded:
        return []

    graded.sort(key=lambda o: TYPE_PRIORITY.get(o.get("Type", ""), 99))

    by_type: dict[str, dict] = {}
    for o in graded:
        mtype = o.get("Type", "")
        if mtype not in by_type:
            by_type[mtype] = o

    selected: list[dict] = []

    # 1. ATM, ITM-1, OTM-1
    for ptype in ("ATM", "ITM-1", "OTM-1"):
        if ptype in by_type:
            selected.append(by_type[ptype])

    # 2. ITM-2 only if NONE of ATM, ITM-1, or OTM-1 qualified
    if not selected and "ITM-2" in by_type:
        selected.append(by_type["ITM-2"])

    return selected


def format_alert_message(
    scanner: str,
    symbol: str,
    ltp: float,
    pct_chg: float,
    strikes: list[dict],
    stock_ok: bool,
    candle_time: str | None = None,
    candle_close: float | None = None,
    candle_vol: int | None = None,
) -> str:
    safe_sym = html.escape(str(symbol))
    safe_sc = html.escape(str(scanner))
    grade_suffix = " [<b>A+</b>]" if stock_ok else ""

    lines = [
        f"<b>{safe_sc}</b>",
        f"Stock: <b>{safe_sym}</b> | LTP: {ltp:.2f} ({pct_chg:+.2f}%){grade_suffix}",
    ]

    # Add 3m candle details if available
    c_parts = []
    if candle_time:
        c_parts.append(f"3m Time: {html.escape(str(candle_time))}")
    if candle_close is not None:
        c_parts.append(f"3m Close: {float(candle_close):.2f}")
    if candle_vol is not None:
        c_parts.append(f"3m Vol: {int(candle_vol):,}")

    if c_parts:
        lines.append(" | ".join(c_parts))

    if strikes:
        lines.append("━━━━━━━━━━━━━━━━━━━")
        for s in strikes:
            mtype = html.escape(str(s["Type"]))
            grade = html.escape(str(s["Grade"]))
            raw_sym = s["Option Symbol"]
            opt_sym = html.escape(_format_option_symbol(raw_sym))
            opt_ltp = float(s["Opt LTP"])
            lot_size = s.get("Lot Size") or s.get("lot_size") or "-"

            lines.append(
                f"• <b>{mtype}</b>: {opt_sym} | LTP: {opt_ltp:.2f} | Lot Size: {lot_size} [<b>{grade}</b>]"
            )

    lines.append("                         <b>🔄 NEXT ALERT</b>")
    return "\n".join(lines)


def format_and_send_telegram_alerts(
    raw_results: list, quotes_map: dict, option_results: list
) -> int:
    global LAST_SENT_TIME_STR

    if not raw_results:
        return 0

    sent_alerts = _get_sent_alerts_set()
    now_ts = time.time()

    # Group valid liquid option results by (Symbol, Scanner)
    opts_by_key: dict[tuple[str, str], list[dict]] = {}
    for opt in option_results or []:
        if not _is_valid_liquid_strike(opt):
            continue
        key = (opt["Stock"], opt["Scanner"])
        opts_by_key.setdefault(key, []).append(opt)

    primary_alerts = []
    secondary_alerts = []

    for res in raw_results:
        sym = res["Symbol"]
        scanner = res.get("Scanner", "")
        opts = opts_by_key.get((sym, scanner), [])
        best_strikes = select_best_strikes_for_alert(opts)

        side = _get_side(scanner)
        if best_strikes:
            sample = best_strikes[0]
            s_bid = int(sample.get("Stock Bid Qty", 0))
            s_offer = int(sample.get("Stock Offer Qty", 0))
        else:
            q_info = quotes_map.get(sym, {})
            s_bid = int(q_info.get("bid_qty", 0))
            s_offer = int(q_info.get("offer_qty", 0))

        stock_ok = _is_stock_a_plus(side, s_bid, s_offer)

        # Skip only if NO valid strikes AND underlying stock is NOT A+
        if not best_strikes and not stock_ok:
            continue

        entry = (res, best_strikes, stock_ok)
        if scanner in PRIMARY_SCANNERS:
            primary_alerts.append(entry)
        elif scanner in SECONDARY_SCANNERS:
            secondary_alerts.append(entry)

    # Priority: Primary 6 scanners first; fallback to Third CE / PE only if none
    candidates = primary_alerts if primary_alerts else secondary_alerts

    sent_count = 0
    for res, best_strikes, stock_ok in candidates:
        sym = res["Symbol"]
        scanner = res.get("Scanner", "")

        if not can_send_alert(scanner, sym, now_ts):
            continue

        current_time_str = now_ist().strftime("%I:%M %p")
        if current_time_str != LAST_SENT_TIME_STR:
            time_msg = f"<b>{current_time_str}</b>"
            if send_telegram_alert(time_msg):
                LAST_SENT_TIME_STR = current_time_str

        q = quotes_map.get(sym, {})
        ltp = float(q.get("ltp") or res.get("LTP", 0.0))
        pct_chg = float(
            q.get("pct_change") if "pct_change" in q else res.get("% Chg", 0.0)
        )

        # Extract 3-minute candle data from scanner result dictionary
        candle_time = res.get("3m Time") or res.get("Candle Time")
        raw_close = res.get("3m Close") if "3m Close" in res else res.get("Close")
        raw_vol = res.get("3m Vol") if "3m Vol" in res else res.get("Volume")

        candle_close = float(raw_close) if raw_close is not None else None
        candle_vol = int(raw_vol) if raw_vol is not None else None

        msg = format_alert_message(
            scanner,
            sym,
            ltp,
            pct_chg,
            best_strikes,
            stock_ok,
            candle_time=candle_time,
            candle_close=candle_close,
            candle_vol=candle_vol,
        )
        if send_telegram_alert(msg):
            mark_alert_sent(scanner, sym, now_ts)
            sent_alerts.add((sym, scanner, get_current_3m_bucket()))
            sent_count += 1

    return sent_count
