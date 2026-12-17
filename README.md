roald_logging
=============

Shared logging setup for my own projects: console, file and GUI logging, with a summary of warnings and errors at exit.

> Personal project. Not an official NMBU package.

* * *

Usage
-----

In each module:

```python
from roald_logging import get_logger

LOGGER = get_logger(__name__)
```

In the program's entry point:

```python
from roald_logging import LoggingManager

with LoggingManager():
    LOGGER.info("Hello")  # INFO[main]: Hello
```

By default, this logs to the console only. `LoggingManager` takes over the root logger, so use one at a time.

### Log files

```python
with LoggingManager(
    write_to_report_file=True,
    report_file="report.log",
    file_level=logging.INFO,
    extra_log_files=[("report_debug.log", logging.DEBUG)],  # optional
) as manager:
    manager.transfer_log_file("final/report.log")  # moves report_file and continues there
```

`extra_log_files` are written whenever given, and are not moved by `transfer_log_file`.

### GUI or other output

Pass any function that takes a line of text:

```python
def send_to_gui(line: str) -> None:
    root.after(0, append_text, f"{line}\n")

with LoggingManager(log_callback=send_to_gui):
    ...
```

The function is called in whichever thread logged the message, so a GUI must hand the text over to its own thread, as `root.after` does here. It must not log anything itself.

### Other features

- `LOGGER.info("", extra={"clear_format": True})` writes a blank line.
- `manager.warning_and_above_logs` gives the warnings and errors so far, while logging is active.
- Messages from loggers not made with `get_logger`, such as those in third-party libraries, are marked `3P:<logger name>`.

* * *

Development
-----------

```
pip install -e .[dev]
pytest
```
