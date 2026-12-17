"""Shared logging setup: console, file and callback logging with a warning summary at exit."""
from roald_logging.logging_manager import LogEvent, LoggingManager, get_logger

__all__ = ["LogEvent", "LoggingManager", "get_logger"]
