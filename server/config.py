"""All settings in one place. Change them with environment variables, not by editing code."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = BASE_DIR / "web"
DATA_DIR = Path(os.environ.get("OWNVOICE_DATA_DIR", BASE_DIR / "data")).resolve()

# Voice engine: "test" (beeps), "testslow" (slow beeps) or "indicf5" (real voice, Tamil/Hindi)
ENGINE = os.environ.get("OWNVOICE_ENGINE", "test").strip().lower()

# Accounts
ALLOW_SIGNUP = os.environ.get("OWNVOICE_ALLOW_SIGNUP", "1") == "1"
INVITE_CODE = os.environ.get("OWNVOICE_INVITE_CODE", "")  # if set, sign-up needs this code
FORCE_SECURE_COOKIES = os.environ.get("OWNVOICE_SECURE_COOKIES", "0") == "1"
SESSION_DAYS = 14
SESSION_COOKIE = "ov_session"
CSRF_HEADER = "x-ownvoice"

# Limits
MAX_REQUEST_BYTES = 300 * 1024 * 1024   # one uploaded video/audio file
MAX_JSON_BYTES = 64 * 1024
MAX_CLIPS = 40
MAX_INPUT_SECONDS = 3 * 3600            # longest source video/audio accepted
MAX_CLIP_SECONDS = 600                  # speech kept per clip after cleaning
MAX_TOTAL_SECONDS = 3600                # speech kept per account
MIN_CLIP_SECONDS = 2
MAX_TEXT_CHARS = 600
MAX_PHRASES = 40
SAMPLE_RATE = 24000
MAX_LIBRARY_ZIP_BYTES = 100 * 1024 * 1024   # one phrase-library zip from Kaggle
MAX_LIBRARY_FILES = 400                     # files inside one zip
MAX_CANDIDATES = 300                        # versions waiting for review, per account

DEFAULT_PHRASES = [
    "ஆமா", "இல்ல", "ரொம்ப நன்றி", "கொஞ்சம் வெயிட் பண்ணுங்க",
    "எனக்கு உதவி வேணும்", "எனக்கு வலிக்குது", "எனக்கு பசிக்குது", "தண்ணி வேணும்",
]
LOG_DIR = BASE_DIR / "logs"
