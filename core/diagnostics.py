"""Timing diagnostics shared by the agent, LLM, and skills."""

import logging
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterator

from core.config import config


_trace_id: ContextVar[str] = ContextVar("skillagent_trace_id", default="-")
_configured = False


def setup_logging() -> None:
    """Configure the SkillAgent logger for console and rotating file output."""
    global _configured
    if _configured:
        return

    logger = logging.getLogger("skillagent")
    logger.setLevel(getattr(logging, str(config.get("logging.level", "INFO")).upper(), logging.INFO))
    logger.propagate = False

    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03d %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if config.get("logging.console", True):
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

    log_path = config.get("logging.file", "./data/logs/skillagent.log")
    if log_path:
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            path,
            maxBytes=int(config.get("logging.max_bytes", 5_000_000)),
            backupCount=int(config.get("logging.backup_count", 3)),
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    _configured = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"skillagent.{name}")


def get_trace_id() -> str:
    return _trace_id.get()


@contextmanager
def request_trace(operation: str, **fields) -> Iterator[str]:
    """Create a correlation ID and log a complete request timeline."""
    trace_id = uuid.uuid4().hex[:12]
    token = _trace_id.set(trace_id)
    logger = get_logger("request")
    started = time.perf_counter()
    details = _format_fields(fields)
    logger.info("trace=%s event=%s.start%s", trace_id, operation, details)
    try:
        yield trace_id
    except Exception:
        logger.exception(
            "trace=%s event=%s.error duration_ms=%.1f%s",
            trace_id,
            operation,
            (time.perf_counter() - started) * 1000,
            details,
        )
        raise
    else:
        logger.info(
            "trace=%s event=%s.complete duration_ms=%.1f%s",
            trace_id,
            operation,
            (time.perf_counter() - started) * 1000,
            details,
        )
    finally:
        _trace_id.reset(token)


@contextmanager
def timing_event(logger: logging.Logger, event: str, **fields) -> Iterator[None]:
    """Log start, completion, and failure with elapsed wall-clock time."""
    started = time.perf_counter()
    trace = get_trace_id()
    details = _format_fields(fields)
    logger.info("trace=%s event=%s.start%s", trace, event, details)
    try:
        yield
    except Exception:
        logger.exception(
            "trace=%s event=%s.error duration_ms=%.1f%s",
            trace,
            event,
            (time.perf_counter() - started) * 1000,
            details,
        )
        raise
    else:
        logger.info(
            "trace=%s event=%s.complete duration_ms=%.1f%s",
            trace,
            event,
            (time.perf_counter() - started) * 1000,
            details,
        )


def _format_fields(fields: dict) -> str:
    if not fields:
        return ""
    return " " + " ".join(f"{key}={_format_value(value)}" for key, value in fields.items())


def _format_value(value) -> str:
    text = str(value).replace("\n", r"\n")
    if any(char.isspace() for char in text):
        return f'"{text}"'
    return text
