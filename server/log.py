"""A small private log for the voice engine: timings and reasons only.
It never records what the patient typed. Written to the server window and to logs/voice.log."""
import logging
from logging.handlers import RotatingFileHandler

from .config import LOG_DIR

log = logging.getLogger("ownvoice")
if not log.handlers:
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M:%S")
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    log.addHandler(console)
    try:
        LOG_DIR.mkdir(exist_ok=True)
        f = RotatingFileHandler(LOG_DIR / "voice.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        f.setFormatter(fmt)
        log.addHandler(f)
    except OSError:
        pass
    log.propagate = False


def mmss(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60}m {seconds % 60:02d}s"
