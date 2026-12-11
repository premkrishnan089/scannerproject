# config.py
import os

API_KEY = ""
API_SECRET = ""

_TOKEN_PATH = os.path.join(os.path.dirname(__file__), "access_token.txt")
try:
    with open(_TOKEN_PATH, "r", encoding="utf-8") as f:
        ACCESS_TOKEN = f.read().strip()
except FileNotFoundError:
    ACCESS_TOKEN = ""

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