from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
import inspect
import logging
from pathlib import Path
import shutil
from types import CodeType, FrameType
from typing import Any

_CONSOLE_FORMAT: str = "%(levelname)s[%(source_process)s]: %(message)s"
_FILE_FORMAT: str = "%(levelname)s[%(asctime)s][%(source_process)s]: %(message)s"
_DATE_FORMAT: str = "%Y-%m-%d %H:%M:%S"
_SUMMARY_INDENT: str = "        "
_SUMMARY_BULLET: str = "• "


def _get_source_process(record: logging.LogRecord) -> str:
    """
    Return the record's source process. Records from loggers not created with get_logger(),
    typically third-party libraries, have none and are marked '3P:<logger name>' instead.
    """
    return getattr(record, "source_process", f"3P:{record.name}")


@dataclass(frozen=True)
class LogEvent:
    """
    Represents a single log event with level, timestamp, process, and message.
    Used for in-memory storage of warnings and errors.
    """
    level: str
    levelno: int
    timestamp: str
    process_name: str
    message: str


class WarningMemoryHandler(logging.Handler):
    """
    Stores WARNING, ERROR, and CRITICAL log events in memory for the exit summary and programmatic access.
    """
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._events: dict[str, list[LogEvent]] = {
            "WARNING": [],
            "ERROR": [],
            "CRITICAL": [],
        }

    @property
    def events(self) -> dict[str, list[LogEvent]]:
        """Returns all stored log events by level."""
        return self._events

    def emit(self, record: logging.LogRecord) -> None:
        # The summary repeats stored events, so storing its records would duplicate them
        if getattr(record, "_from_summary", False):
            return

        level_name: str = record.levelname if record.levelname in self._events else "CRITICAL"
        self._events[level_name].append(
            LogEvent(
                level=record.levelname,
                levelno=record.levelno,
                timestamp=datetime.fromtimestamp(record.created).strftime(_DATE_FORMAT),
                process_name=_get_source_process(record),
                message=record.getMessage(),
            )
        )


class CallbackHandler(logging.Handler):
    """
    Passes each formatted log line, without a trailing newline, to a function.
    An exception in the function is reported by the logging module and never stops the program.
    """
    def __init__(self, callback: Callable[[str], None]) -> None:
        super().__init__()
        self._callback: Callable[[str], None] = callback

    def handle(self, record: logging.LogRecord) -> Any:
        # Same as logging.Handler.handle(), but without holding the handler lock during the callback.
        # A callback may wait for the GUI thread, which would deadlock if that thread was itself
        # logging and waiting for the lock.
        result: Any = self.filter(record)
        if isinstance(result, logging.LogRecord):
            record = result
        if result:
            self.emit(record)
        return result

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._callback(self.format(record))
        except Exception:
            self.handleError(record)


class SourceProcessAutoFilter(logging.Filter):
    """
    Adds the calling module and function or method to log records as 'source_process'.
    """
    def __init__(self, logger_module_name: str | None = None) -> None:
        super().__init__()
        self._logger_module_name: str | None = logger_module_name

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "source_process"):
            frame: FrameType | None = self._find_calling_frame(self._logger_module_name or record.name)
            if frame is not None:
                record.source_process = self._describe_frame(frame)
        return True

    @staticmethod
    def _find_calling_frame(module_name: str) -> FrameType | None:
        """
        Find the innermost frame in the given module, or else the innermost frame outside the logging code.
        """
        fallback: FrameType | None = None
        frame: FrameType | None = inspect.currentframe()
        while frame:
            code: CodeType = frame.f_code
            frame_module: str = frame.f_globals.get("__name__", "")
            is_filter_frame: bool = frame_module == __name__ and code.co_name in ("filter", "_find_calling_frame")
            if not is_filter_frame:
                if frame_module == module_name:
                    return frame
                if fallback is None and frame_module.split(".")[0] != "logging":
                    fallback = frame
            frame = frame.f_back
        return fallback

    @classmethod
    def _describe_frame(cls, frame: FrameType) -> str:
        """Return 'module.Class.method', 'module.function', or only 'module' for code outside any function."""
        module_name: str = cls._get_short_module_name(frame)
        function_name: str = frame.f_code.co_name
        if function_name == "<module>":
            return module_name
        if "self" in frame.f_locals:
            return f"{module_name}.{type(frame.f_locals['self']).__name__}.{function_name}"
        if isinstance(frame.f_locals.get("cls"), type):
            return f"{module_name}.{frame.f_locals['cls'].__name__}.{function_name}"
        return f"{module_name}.{function_name}"

    @staticmethod
    def _get_short_module_name(frame: FrameType) -> str:
        """Return the last part of the module name, or the file name for a script that is run directly."""
        module_name: str = frame.f_globals.get("__name__", "")
        if module_name != "__main__":
            return module_name.split(".")[-1]
        path: Path = Path(frame.f_code.co_filename)
        # 'python -m package' runs package/__main__.py, where the folder name says more
        return path.parent.name if path.stem == "__main__" else path.stem


class ClearFormatAwareFormatter(logging.Formatter):
    """
    Formatter that outputs the bare message if the record has 'clear_format' set.
    Use LOGGER.info("", extra={"clear_format": True}) to write a blank line.
    """
    def format(self, record: logging.LogRecord) -> str:
        if getattr(record, "clear_format", False):
            message: str = record.getMessage()
            return message if message.strip() else ""

        record.source_process = _get_source_process(record)
        return super().format(record)


class LoggingManager:
    """
    Context manager for setting up and tearing down logging for an application or process.
    Handles console, file and callback logging, and writes a summary of warnings and errors at exit.

    It takes over the root logger: existing root handlers are removed on entry.
    """
    def __init__(
        self,
        write_to_console: bool = True,
        write_to_report_file: bool = False,
        report_file: Path | str | None = None,
        console_level: int | str = logging.INFO,
        file_level: int | str = logging.DEBUG,
        extra_log_files: Sequence[tuple[Path | str, int | str]] | None = None,
        log_callback: Callable[[str], None] | None = None,
        callback_level: int | str = logging.INFO,
    ) -> None:
        """
        Initialize the LoggingManager.

        Args:
            write_to_console: If True, log to console.
            write_to_report_file: If True, log to report_file.
            report_file: Path to the main log file (required if write_to_report_file is True).
            console_level: Logging level for the console.
            file_level: Logging level for report_file.
            extra_log_files: Additional log files as (path, level) pairs. They are written whenever
                given, regardless of write_to_report_file, and are not moved by transfer_log_file().
            log_callback: Function that receives each log line as text, without a trailing newline,
                for example to show it in a GUI. It is called in whichever thread logged the message,
                so a GUI must hand the text over to its own thread (in tkinter with root.after).
                It must not log anything itself, as that would call it again.
            callback_level: Logging level for log_callback.
        """
        if write_to_report_file and report_file is None:
            raise ValueError("report_file must be provided when write_to_report_file is True.")

        self._write_to_console: bool = write_to_console
        self._write_to_report_file: bool = write_to_report_file
        self._report_file: Path | None = Path(report_file) if report_file is not None else None
        self._console_level: int | str = console_level
        self._file_level: int | str = file_level
        self._extra_log_files: list[tuple[Path, int | str]] = [(Path(path), level) for path, level in extra_log_files or []]
        self._log_callback: Callable[[str], None] | None = log_callback
        self._callback_level: int | str = callback_level

        self._console_handler: logging.Handler | None = None
        self._file_handler: logging.Handler | None = None
        self._extra_file_handlers: list[logging.Handler] = []
        self._callback_handler: logging.Handler | None = None
        self._memory_handler: WarningMemoryHandler | None = None  # only set while logging is active

        self._console_formatter: logging.Formatter = ClearFormatAwareFormatter(_CONSOLE_FORMAT)
        self._file_formatter: logging.Formatter = ClearFormatAwareFormatter(_FILE_FORMAT, datefmt=_DATE_FORMAT)

        self._root_logger: logging.Logger = logging.getLogger()

    def __enter__(self) -> LoggingManager:
        """
        Set up logging handlers and return this manager for use in a with-statement.
        """
        try:
            self._setup_handlers()
        except Exception as e:
            self._teardown_handlers()
            raise RuntimeError(f"Failed to set up logging handlers: {e}") from e

        LOGGER.debug(
            "LoggingManager initialized with console_level=%s, file_level=%s, report_file=%s, extra_log_files=%s",
            self._console_level, self._file_level, self._report_file, [str(path) for path, _ in self._extra_log_files],
        )
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """
        Write a summary of warnings/errors and clean up all handlers on exit.
        """
        try:
            self._write_summary()
        finally:
            self._teardown_handlers()

    @property
    def warning_and_above_logs(self) -> dict[str, list[LogEvent]]:
        """Returns all WARNING, ERROR, and CRITICAL log events captured so far. Raises if logging is not active."""
        if self._memory_handler is None:
            raise RuntimeError("Logging is not active, no log events available.")
        return self._memory_handler.events

    @property
    def report_file(self) -> Path:
        """Get the current report file path. Raises if file logging is not enabled."""
        if not self._write_to_report_file or self._report_file is None:
            raise RuntimeError("File logging is not enabled, no report file available.")
        return self._report_file

    def transfer_log_file(self, new_report_file: Path | str) -> None:
        """
        Move the report file to a new location and continue logging there.
        If new_report_file already exists, it will be overwritten. Files in extra_log_files are not moved.
        If the move fails, logging continues in the current file.
        """
        current_report_file: Path = self.report_file
        new_report_file = Path(new_report_file)
        is_logging: bool = self._file_handler is not None

        # The file must be closed before it can be moved on Windows
        self._close_file_handler()
        try:
            if new_report_file.is_dir():
                raise IsADirectoryError(f"{new_report_file} is a directory")
            if new_report_file.resolve() != current_report_file.resolve():
                new_report_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(current_report_file, new_report_file)  # also works between drives
            current_report_file = self._report_file = new_report_file
        except Exception as e:
            raise RuntimeError(f"Failed to transfer log file to {new_report_file}: {e}") from e
        finally:
            if is_logging:
                self._file_handler = self._add_file_handler(current_report_file, self._file_level)

        LOGGER.debug("Log file transferred to %s", new_report_file)

    def _setup_handlers(self) -> None:
        """
        Set up all logging handlers on the root logger.
        """
        self._root_logger.setLevel(logging.NOTSET)  # Pass all logs to handlers and let handlers filter by level
        self._root_logger.filters.clear()
        self._root_logger.handlers.clear()

        if self._write_to_console:
            self._console_handler = self._add_handler(logging.StreamHandler(), self._console_level, self._console_formatter)

        if self._write_to_report_file:
            self._file_handler = self._add_file_handler(self.report_file, self._file_level)

        for path, level in self._extra_log_files:
            self._extra_file_handlers.append(self._add_file_handler(path, level))

        if self._log_callback is not None:
            self._callback_handler = self._add_handler(CallbackHandler(self._log_callback), self._callback_level, self._console_formatter)

        # Always present, as the summary is based on it
        self._memory_handler = WarningMemoryHandler()
        self._root_logger.addHandler(self._memory_handler)

    def _add_handler(self, handler: logging.Handler, level: int | str, formatter: logging.Formatter) -> logging.Handler:
        self._root_logger.addHandler(handler)  # added first, so that teardown closes it if the level is invalid
        handler.setLevel(level)
        handler.setFormatter(formatter)
        return handler

    def _add_file_handler(self, path: Path, level: int | str) -> logging.Handler:
        path.parent.mkdir(parents=True, exist_ok=True)
        return self._add_handler(logging.FileHandler(path, encoding="utf-8"), level, self._file_formatter)

    def _close_file_handler(self) -> None:
        if self._file_handler is not None:
            self._root_logger.removeHandler(self._file_handler)
            self._file_handler.close()
            self._file_handler = None

    def _teardown_handlers(self) -> None:
        """
        Remove and close all handlers on the root logger.
        """
        for handler in list(self._root_logger.handlers):
            handler.flush()
            handler.close()
            self._root_logger.removeHandler(handler)

        self._console_handler = None
        self._file_handler = None
        self._extra_file_handlers = []
        self._callback_handler = None
        self._memory_handler = None

    def _write_summary(self) -> None:
        """
        Write a count and an indented list of all WARNING, ERROR, and CRITICAL log events.
        """
        if self._memory_handler is None:
            return

        events: dict[str, list[LogEvent]] = self._memory_handler.events

        LOGGER.info("", extra={"clear_format": True})

        if not any(events.values()):
            LOGGER.info("No WARNING, ERROR, or CRITICAL logs recorded.", extra={"_from_summary": True})
        else:
            counts: str = ", ".join(f"{level}={len(level_events)}" for level, level_events in events.items())
            LOGGER.info(counts, extra={"_from_summary": True})
            self._write_summary_events(events)

        LOGGER.info("", extra={"clear_format": True})

    def _write_summary_events(self, events: dict[str, list[LogEvent]]) -> None:
        """
        Write the events as an indented list by temporarily replacing the formatter of each handler.
        """
        prefix: str = _SUMMARY_INDENT + _SUMMARY_BULLET
        console_formatter: logging.Formatter = ClearFormatAwareFormatter(prefix + _CONSOLE_FORMAT)
        file_formatter: logging.Formatter = ClearFormatAwareFormatter(prefix + _FILE_FORMAT, datefmt=_DATE_FORMAT)

        console_handlers: list[logging.Handler] = [h for h in (self._console_handler, self._callback_handler) if h is not None]
        file_handlers: list[logging.Handler] = [h for h in (self._file_handler, *self._extra_file_handlers) if h is not None]

        try:
            for handler in console_handlers:
                handler.setFormatter(console_formatter)
            for handler in file_handlers:
                handler.setFormatter(file_formatter)

            for level_events in events.values():
                for event in level_events:
                    # Passed as an argument, so that a % in the message is not treated as formatting
                    LOGGER.log(
                        event.levelno,
                        "%s",
                        event.message.replace("\n", f"\n{_SUMMARY_INDENT}"),
                        extra={"_from_summary": True, "source_process": event.process_name},  # show where it was first logged
                    )
        finally:
            for handler in console_handlers:
                handler.setFormatter(self._console_formatter)
            for handler in file_handlers:
                handler.setFormatter(self._file_formatter)


def get_logger(name: str) -> logging.Logger:
    """
    Get a logger by name and ensure SourceProcessAutoFilter is attached.
    name is typically __name__ of the module requesting the logger, but can be any string to identify the logger's context.
    """
    logger: logging.Logger = logging.getLogger(name)
    if not any(isinstance(f, SourceProcessAutoFilter) for f in logger.filters):
        logger.addFilter(SourceProcessAutoFilter(logger_module_name=name))
    return logger


# Defined after get_logger(), which it depends on. Methods above reference it at call time.
LOGGER: logging.Logger = get_logger(__name__)
