"""
config.py - XIRUS MODZ V1 Ultra-Fast Auto Runner Configuration
Edit values directly here. Run directly with: python main.py
"""

from pathlib import Path

APP_NAME = "XIRUS MODZ V1"
APP_VERSION = "V1"

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

# ---------------------------------------------------------------------------
# WEB DASHBOARD & LOGGING TOGGLES
# ---------------------------------------------------------------------------
HOST = "0.0.0.0"
PORT = 8080

AUTO_START_ON_BOOT = True
ENDPOINT_LOGS = False
GUEST_GEN_LOGS = False
MATCH_LOGS = False
DEBUG = False

TIMEZONE_LABEL = "IST"
TIMEZONE_OFFSET_SECONDS = 5 * 3600 + 30 * 60  # UTC+05:30

# ---------------------------------------------------------------------------
# ULTRA-FAST GUEST GENERATOR SETTINGS
# ---------------------------------------------------------------------------
GUEST_GEN_ENABLED = True
REGION = "IND"
NAME_PREFIX = "xɪʀᴜꜱ"
GUEST_GEN_WORKERS = 16        # Fast parallel guest generation
MAX_REMAIN_BUFFER = 25        # Extra ready IDs buffer in data/remain.json
PROXY_PREFETCH_CHECK = 600    # Fast initial proxy scan

# ---------------------------------------------------------------------------
# ULTRA-FAST 4-SLOT CRAFTLAND BATCH RUNNER SETTINGS
# ---------------------------------------------------------------------------
SLOT_IDS = ["SLOT 01", "SLOT 02", "SLOT 03"]
MAP_CODE = "869EA244A27C5CD2B4EDECDFB374752BQ034"
MATCHES_PER_ID = 20
MAX_LOGIN_RETRIES = 2
MAX_CONSECUTIVE_MATCH_FAILS = 5

WAIT_0E00_TIMEOUT = 25.0      # Quick retry on stuck match-start
JOIN_TIMEOUT = 15.0           # Fast dead-handshake skip
IDLE_TIMEOUT = 8.0            # Fast close after match end
MAX_MATCH_DURATION = 20.0     # Hard cap per match
NEXT_MATCH_DELAY = 0.2        # Near-instant next match start

SEND_LIKE_ON_END = True
FOLLOW_TARGET_UID = 9818388034

# ---------------------------------------------------------------------------
# TELEGRAM BATCH NOTIFICATIONS
# ---------------------------------------------------------------------------
TELEGRAM_ENABLED = True
TELEGRAM_BOT_TOKEN = "8830390239:AAEJJ4tlz8LnYVWeipjAZ0Rw7Pq76MBTrvM"
TELEGRAM_ADMIN_IDS = [7692008537]
