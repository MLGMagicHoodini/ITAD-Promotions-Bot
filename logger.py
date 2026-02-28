"""
logger.py - Centralised logging setup for the ITAD bot.

All modules share a single log file (logs/bot_YYYYMMDD.log) so output
is easy to follow in one place. Console shows INFO and above with colours;
the file captures everything including DEBUG.

Usage:
    from logger import setup_logger
    log = setup_logger("module_name")
"""

import logging
import sys
from datetime import datetime
from pathlib import Path

LOGS_DIR = Path("logs")
LOGS_DIR.mkdir(exist_ok=True)

# Single shared log file for all modules
_LOG_FILE = LOGS_DIR / f"bot_{datetime.now().strftime('%Y%m%d')}.log"

# File handler shared across all loggers so we only open the file once
_file_handler: logging.FileHandler | None = None


def _get_file_handler() -> logging.FileHandler:
    global _file_handler
    if _file_handler is None:
        _file_handler = logging.FileHandler(_LOG_FILE, encoding="utf-8")
        _file_handler.setLevel(logging.DEBUG)
        _file_handler.setFormatter(logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        ))
    return _file_handler


# ---------------------------------------------------------------------------
# Coloured console formatter
# ---------------------------------------------------------------------------

class _ColoredFormatter(logging.Formatter):
    _COLORS = {
        "DEBUG":    "\033[36m",   # Cyan
        "INFO":     "\033[32m",   # Green
        "WARNING":  "\033[33m",   # Yellow
        "ERROR":    "\033[31m",   # Red
        "CRITICAL": "\033[35m",   # Magenta
        "RESET":    "\033[0m",
    }
    _EMOJIS = {
        "DEBUG":    "🔍",
        "INFO":     "✅",
        "WARNING":  "⚠️",
        "ERROR":    "❌",
        "CRITICAL": "🚨",
    }

    def format(self, record):
        # Work on a copy so we don't mutate the original record
        record    = logging.makeLogRecord(record.__dict__)
        levelname = record.levelname
        color     = self._COLORS.get(levelname, "")
        emoji     = self._EMOJIS.get(levelname, "")
        reset     = self._COLORS["RESET"]
        record.levelname = f"{color}{emoji} {levelname}{reset}"
        return super().format(record)


_console_handler = logging.StreamHandler(sys.stdout)
_console_handler.setLevel(logging.INFO)
_console_handler.setFormatter(_ColoredFormatter("%(levelname)s | %(name)s | %(message)s"))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def setup_logger(name: str) -> logging.Logger:
    """
    Return a named logger that writes to both console and the shared log file.

    Safe to call multiple times with the same name — handlers are only
    attached once, so there's no risk of duplicate log lines.

    Args:
        name: Module name, e.g. "deal_tracker", "auto_tag"

    Returns:
        Configured logger instance
    """
    logger = logging.getLogger(name)

    # Already configured — return as-is
    if logger.handlers:
        return logger

    logger.setLevel(logging.DEBUG)
    logger.addHandler(_console_handler)
    logger.addHandler(_get_file_handler())

    # Don't propagate to root logger to avoid duplicate output
    logger.propagate = False

    return logger
