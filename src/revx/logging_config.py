"""Structured logging configuration for REVX Studio."""

import logging
import logging.handlers
import sys

from revx.constants import LOG_DIR


def setup_logging(level: str = "INFO", log_to_file: bool = True) -> logging.Logger:
    """Configure structured logging for the application.

    Args:
        level: Logging level (DEBUG, INFO, WARNING, ERROR).
        log_to_file: Whether to also log to a rotating file.

    Returns:
        The root REVX logger.
    """
    logger = logging.getLogger("revx")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.handlers.clear()

    # Console handler
    console_fmt = logging.Formatter(
        "%(asctime)s [%(levelname)-8s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(console_fmt)
    logger.addHandler(console_handler)

    # Rotating file handler
    if log_to_file:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        file_fmt = logging.Formatter(
            "%(asctime)s [%(levelname)-8s] %(name)s (%(filename)s:%(lineno)d): %(message)s",
        )
        file_handler = logging.handlers.RotatingFileHandler(
            LOG_DIR / "revx_studio.log",
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(file_fmt)
        logger.addHandler(file_handler)

    return logger
