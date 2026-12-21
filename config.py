# config.py

import os
import streamlit as st


def _get_secret_or_default(key: str, default: str = "") -> str:
    try:
        return str(st.secrets.get(key, default)).strip()
    except Exception:
        return default


API_KEY = _get_secret_or_default("API_KEY", "")
API_SECRET = _get_secret_or_default("API_SECRET", "")

_TOKEN_PATH = os.path.join(os.path.dirname(__file__), "access_token.txt")


def get_access_token() -> str:
    # 1. ആദ്യം ബ്രൗസർ സെഷനിൽ (Session State) പുതിയ ടോക്കൺ ഉണ്ടോ എന്ന് നോക്കുന്നു
    try:
        if "access_token" in st.session_state and st.session_state["access_token"]:
            return str(st.session_state["access_token"]).strip()
    except Exception:
        pass

    # 2. അടുത്തതായി ലോക്കൽ access_token.txt ഫയലിൽ നോക്കുന്നു
    try:
        with open(_TOKEN_PATH, "r", encoding="utf-8") as f:
            token = f.read().strip()
            if token:
                return token
    except FileNotFoundError:
        pass

    # 3. അവസാനമായി Streamlit Secrets-ൽ നോക്കുന്നു
    return _get_secret_or_default("ACCESS_TOKEN", "")


def save_access_token(token: str):
    clean_token = str(token).strip()
    try:
        st.session_state["access_token"] = clean_token
    except Exception:
        pass

    try:
        with open(_TOKEN_PATH, "w", encoding="utf-8") as f:
            f.write(clean_token)
    except Exception:
        pass


ACCESS_TOKEN = get_access_token()

PRIORITY_WINDOW = ("09:15", "11:00")
CONTINGENCY_START = "09:45"
POST_11_START = "11:00"
CONTINUOUS_WINDOW = ("09:30", "15:15")
MARKET_CLOSE = "15:15"

SCANNERS = {
    "First CE": {
        "group": "priority",
        "side": "CE",
        "timeframes": ["3minute"],
    },
    "First PE": {
        "group": "priority",
        "side": "PE",
        "timeframes": ["3minute"],
    },
    "Third CE": {
        "group": "contingency",
        "side": "CE",
        "timeframes": ["3minute", "15minute"],
    },
    "Third CE Plus": {
        "group": "contingency",
        "side": "CE",
        "timeframes": ["3minute", "15minute"],
    },
    "Third PE": {
        "group": "contingency",
        "side": "PE",
        "timeframes": ["3minute", "15minute"],
    },
    "Third PE Plus": {
        "group": "contingency",
        "side": "PE",
        "timeframes": ["3minute", "15minute"],
    },
    "Volume Breaker": {
        "group": "continuous",
        "side": "CE",
        "timeframes": ["3minute", "15minute", "day"],
    },
    "Volume Break Down": {
        "group": "continuous",
        "side": "PE",
        "timeframes": ["3minute", "15minute", "day"],
    },
}
