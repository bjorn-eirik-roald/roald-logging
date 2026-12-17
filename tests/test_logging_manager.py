import logging
import subprocess
import sys
import threading

import pytest

from roald_logging import LoggingManager, get_logger

LOGGER = get_logger(__name__)


@pytest.fixture(autouse=True)
def restore_root_logger():
    """LoggingManager takes over the root logger, so give pytest its handlers back afterwards."""
    root = logging.getLogger()
    handlers, filters, level = root.handlers[:], root.filters[:], root.level
    yield
    root.handlers[:], root.filters[:] = handlers, filters
    root.setLevel(level)


def read(path):
    return path.read_text(encoding="utf-8")


class Worker:
    def run(self):
        LOGGER.info("from method")

    @classmethod
    def build(cls):
        LOGGER.info("from classmethod")


def log_from_function():
    LOGGER.info("from function")


def test_default_logs_to_console_only(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with LoggingManager() as manager:
        assert isinstance(manager, LoggingManager)
        log_from_function()
        LOGGER.debug("hidden")
    output = capsys.readouterr().err
    assert "INFO[test_logging_manager.log_from_function]: from function\n" in output
    assert "hidden" not in output
    assert list(tmp_path.iterdir()) == []


def test_source_process_names():
    lines = []
    with LoggingManager(write_to_console=False, log_callback=lines.append):
        Worker().run()
        Worker.build()
        get_logger("custom name").info("other")
    assert "INFO[test_logging_manager.Worker.run]: from method" in lines
    assert "INFO[test_logging_manager.Worker.build]: from classmethod" in lines
    assert "INFO[test_logging_manager.test_source_process_names]: other" in lines


SCRIPT = """
from roald_logging import LoggingManager, get_logger
LOGGER = get_logger(__name__)
def main():
    LOGGER.info("in function")
with LoggingManager():
    LOGGER.info("top level")
    main()
"""


@pytest.mark.parametrize(
    "file, command, name",
    [
        ("my_script.py", ["my_script.py"], "my_script"),
        ("pkg/sub/mod.py", ["-c", "import pkg.sub.mod"], "mod"),
        ("pkg/sub/mod.py", ["-m", "pkg.sub.mod"], "mod"),
        ("my_app/__main__.py", ["-m", "my_app"], "my_app"),
    ],
)
def test_module_names(tmp_path, file, command, name):
    path = tmp_path / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SCRIPT, encoding="utf-8")
    result = subprocess.run([sys.executable, *command], cwd=tmp_path, capture_output=True, text=True, check=True)
    assert f"INFO[{name}]: top level" in result.stderr
    assert f"INFO[{name}.main]: in function" in result.stderr


def test_report_file_requires_path():
    with pytest.raises(ValueError, match="report_file must be provided"):
        LoggingManager(write_to_report_file=True)


def test_levels_can_be_names(capsys):
    with LoggingManager(console_level="ERROR"):
        LOGGER.info("quiet")
    assert "quiet" not in capsys.readouterr().err


def test_files_have_their_own_levels(tmp_path):
    report, debug = tmp_path / "sub" / "report.txt", tmp_path / "other" / "debug.txt"
    with LoggingManager(
        write_to_report_file=True,
        report_file=report,
        file_level=logging.INFO,
        extra_log_files=[(debug, logging.DEBUG)],
    ):
        LOGGER.debug("detail")
        LOGGER.warning("problem")
    assert "detail" not in read(report)
    assert "detail" in read(debug)
    for path in (report, debug):
        assert read(path).count("problem") == 2  # once when logged and once in the summary


def test_extra_files_do_not_need_a_report_file(tmp_path):
    with LoggingManager(extra_log_files=[(str(tmp_path / "extra.log"), "INFO")]):
        LOGGER.info("hello")
    assert "hello" in read(tmp_path / "extra.log")


def test_summary(capsys):
    lines = []
    with LoggingManager(log_callback=lines.append) as manager:
        LOGGER.warning("100%% of %s", "first\nsecond")
        LOGGER.error("bad")
        assert [e.message for e in manager.warning_and_above_logs["ERROR"]] == ["bad"]
    summary = lines[2:]  # after the two messages above
    assert summary[0] == ""
    assert summary[1].endswith("WARNING=1, ERROR=1, CRITICAL=0")
    assert summary[2].startswith("        • WARNING[test_logging_manager.test_summary]: ") and summary[2].endswith("100% of first\n        second")
    assert summary[3].startswith("        • ERROR[test_logging_manager.test_summary]: ") and summary[3].endswith("bad")
    assert summary[4:] == [""]
    assert "Logging error" not in capsys.readouterr().err


def test_summary_without_warnings():
    lines = []
    with LoggingManager(write_to_console=False, log_callback=lines.append):
        pass
    assert any("No WARNING, ERROR, or CRITICAL logs recorded." in line for line in lines)


def test_clear_format():
    lines = []
    with LoggingManager(write_to_console=False, log_callback=lines.append):
        LOGGER.info("", extra={"clear_format": True})
        LOGGER.info("bare", extra={"clear_format": True})
    assert lines[:2] == ["", "bare"]


def test_third_party_records_are_marked(capsys):
    with LoggingManager() as manager:
        logging.getLogger("somelib").warning("hi")
        assert manager.warning_and_above_logs["WARNING"][0].process_name == "3P:somelib"
    output = capsys.readouterr().err
    assert output.count("WARNING[3P:somelib]: hi") == 2  # once when logged and once in the summary
    assert "Logging error" not in output


def test_no_callback_handler_by_default():
    with LoggingManager():
        names = [type(h).__name__ for h in logging.getLogger().handlers]
    assert "CallbackHandler" not in names


def test_callback_level():
    lines = []
    with LoggingManager(write_to_console=False, log_callback=lines.append, callback_level=logging.DEBUG):
        LOGGER.debug("detail")
    assert any("detail" in line for line in lines)


def test_failing_callback_does_not_stop_the_program(tmp_path, capsys):
    def fail(line):
        raise RuntimeError("window closed")

    with LoggingManager(write_to_report_file=True, report_file=tmp_path / "a.log", log_callback=fail):
        LOGGER.info("still logged")
    assert "still logged" in read(tmp_path / "a.log")
    assert "window closed" in capsys.readouterr().err


def test_waiting_callback_does_not_block_other_threads():
    """A worker waiting for the GUI thread must not deadlock with the GUI thread logging."""
    entered, release = threading.Event(), threading.Event()

    def callback(line):
        if "from worker" in line:
            entered.set()
            release.wait(10)

    with LoggingManager(write_to_console=False, log_callback=callback):
        worker = threading.Thread(target=lambda: LOGGER.info("from worker"))
        worker.start()
        assert entered.wait(5)
        gui = threading.Thread(target=lambda: LOGGER.info("from gui"), daemon=True)
        gui.start()
        gui.join(3)
        blocked = gui.is_alive()
        release.set()
        worker.join()
        gui.join()
    assert not blocked


@pytest.mark.parametrize("as_type", [str, lambda p: p])
def test_transfer_log_file(tmp_path, as_type):
    old, new = tmp_path / "old.log", tmp_path / "new" / "new.log"
    with LoggingManager(write_to_report_file=True, report_file=old) as manager:
        LOGGER.info("before")
        manager.transfer_log_file(as_type(new))
        LOGGER.info("after")
        assert manager.report_file == new
    assert not old.exists()
    assert "before" in read(new) and read(new).count("after") == 1


def test_transfer_overwrites_existing_file(tmp_path):
    new = tmp_path / "new.log"
    new.write_text("stale", encoding="utf-8")
    with LoggingManager(write_to_report_file=True, report_file=tmp_path / "old.log") as manager:
        LOGGER.info("before")
        manager.transfer_log_file(new)
    assert "before" in read(new) and "stale" not in read(new)


def test_failed_transfer_keeps_logging_to_the_old_file(tmp_path):
    old = tmp_path / "old.log"
    with LoggingManager(write_to_report_file=True, report_file=old) as manager:
        with pytest.raises(RuntimeError, match="is a directory"):
            manager.transfer_log_file(tmp_path)
        LOGGER.info("after failure")
        assert manager.report_file == old
    assert "after failure" in read(old)


def test_transfer_requires_file_logging():
    with LoggingManager() as manager:
        with pytest.raises(RuntimeError, match="File logging is not enabled"):
            manager.transfer_log_file("x.log")


def test_setup_failure_shows_the_real_error_and_cleans_up(tmp_path):
    (tmp_path / "file").write_text("")
    with pytest.raises(RuntimeError, match="Failed to set up logging handlers") as error:
        with LoggingManager(write_to_report_file=True, report_file=tmp_path / "file" / "a.log"):
            pass
    assert isinstance(error.value.__cause__, OSError)
    assert logging.getLogger().handlers == []


def test_reuse_after_exit(tmp_path):
    manager = LoggingManager(write_to_report_file=True, report_file=tmp_path / "a.log")
    with manager:
        LOGGER.warning("first")
    with pytest.raises(RuntimeError, match="not active"):
        manager.warning_and_above_logs
    with manager:
        LOGGER.info("second")
        assert manager.warning_and_above_logs["WARNING"] == []
    assert "second" in read(tmp_path / "a.log")


def test_exceptions_propagate():
    with pytest.raises(KeyError):
        with LoggingManager():
            raise KeyError("x")
    assert logging.getLogger().handlers == []
