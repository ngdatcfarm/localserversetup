"""Daily rotating error log file at logs/errors_YYYY-MM-DD.log.

Mirrors the timezone convention from src/utils/timezone.py — filenames use
HCM date so a 23:59 HCM error rolls to a new file at the HCM-day boundary,
not UTC-day.

The active file always has today's date in the name — there is no
`errors.log` base file. On midnight HCM the handler closes today's file
and opens tomorrow's on the next emit.

Levels
------
The default attach_daily_error_log() helper filters to ERROR only — WARNING
and INFO continue to flow to stderr.log. ERROR-only keeps the daily file
focused on actionable failures; WARNINGs still appear in the unified
stderr.log for grep.
"""

import logging
from logging.handlers import BaseRotatingHandler
from pathlib import Path

from src.utils.timezone import now_hcm


class DailyFileHandler(BaseRotatingHandler):
    """Writes today's records to logs/errors_YYYY-MM-DD.log.

    Self-contained handler — no base filename needed. On rollover (midnight
    HCM, or whenever the date string changes between emits), closes the
    current stream and opens a new file for the current date.

    Args:
        log_dir: Directory to write the daily file in. Created if missing.
        encoding: File encoding (default utf-8).

    Usage:
        handler = DailyFileHandler(Path("/path/to/logs"))
        handler.setLevel(logging.ERROR)
        logger.addHandler(handler)
    """

    def __init__(self, log_dir: Path, encoding: str = "utf-8"):
        log_dir.mkdir(parents=True, exist_ok=True)
        self._log_dir = log_dir
        self._encoding = encoding
        self._current_date: str = ""
        # BaseRotatingHandler expects a baseFilename; we override emit() so the
        # value is only used as a starting hint. delay=True defers opening
        # until the first emit().
        super().__init__(
            filename=self._today_path(),
            mode="a",
            encoding=encoding,
            delay=True,
        )

    def _today_path(self) -> str:
        return str(self._log_dir / f"errors_{now_hcm().strftime('%Y-%m-%d')}.log")

    def _rollover_if_needed(self) -> None:
        """If HCM date has changed since last open, close current stream and
        open the new file."""
        today = now_hcm().strftime("%Y-%m-%d")
        if today != self._current_date:
            if self.stream is not None:
                try:
                    self.stream.close()
                except Exception:
                    pass
            self.baseFilename = self._today_path()
            self.stream = self._open()
            self._current_date = today

    def emit(self, record: logging.LogRecord) -> None:
        self._rollover_if_needed()
        super().emit(record)

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        """BaseRotatingHandler calls this from emit(). We handle date rollover
        inline in _rollover_if_needed() before super().emit(), so this
        always returns False."""
        return False

    def doRollover(self) -> None:
        """Called by BaseRotatingHandler.shouldRollover(); we handle date
        rollover inline in emit() so this is a no-op."""
        self._rollover_if_needed()


def attach_daily_error_log(logger: logging.Logger, log_dir: Path) -> None:
    """Attach an ERROR-only daily-rotating file handler to the given logger.

    Idempotent: removes any previously-attached DailyFileHandler first so
    repeated calls (e.g. uvicorn reload) don't pile up handlers.

    Args:
        logger: Root or named logger to attach to. Typically ``logging.getLogger()``.
        log_dir: Where to write ``errors_YYYY-MM-DD.log`` files.
    """
    # Remove any prior instance so we don't double-log on reload
    for h in list(logger.handlers):
        if isinstance(h, DailyFileHandler):
            logger.removeHandler(h)

    handler = DailyFileHandler(log_dir)
    handler.setLevel(logging.ERROR)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    logger.addHandler(handler)