# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Configures the server's log lines and holds the stdout line they share.

In the `json` format, each application and Uvicorn log record is one line of
compact JSON on stdout. Its keys are `severity`, `message`, `logger`,
`stack_trace` (when the record has an exception), and `is_entry_truncated`
(only when `true`), in that order. Cloud Logging reads `severity` as the level
of the entry. The formatter does not read any other attribute of a record,
and a line is at most `MAX_RECORD_LINE_BYTES` long. The `text` format writes
plain text to stderr and does not change Uvicorn's loggers.

`telemetry.py` writes its structured records and spans through
`StdoutLineHandler` and `write_stdout_line`. This module imports only the
standard library and `settings.py`, so the local development entry point
configures logging without loading the telemetry dependencies.
"""

import json
import logging
import sys

from narratives_agent.settings import LogFormat

# `MAX_RECORD_LINE_BYTES` is the size that one structured line must stay
# under. Container runtimes split a stdout line at 16 KiB, and Cloud Logging
# cannot parse a split line as one JSON entry.
MAX_RECORD_LINE_BYTES = 14 * 1024

_TEXT_FORMAT = "%(asctime)s - %(levelname)s - %(message)s"

# The lowest level number of each Cloud Logging severity above `DEBUG`, which
# is the severity of every level below `INFO`, such as Uvicorn's `TRACE`.
_SEVERITIES: tuple[tuple[int, str], ...] = (
    (logging.CRITICAL, "CRITICAL"),
    (logging.ERROR, "ERROR"),
    (logging.WARNING, "WARNING"),
    (logging.INFO, "INFO"),
)

# The texts that an entry over the size limit loses, in order, as (key, least
# characters kept, whether the end is kept). The end of a traceback names the
# exception, so the message is shortened before the last
# `_MIN_STACK_TRACE_CHARS` characters of the traceback. The last two rows keep
# the limit when those characters or the logger name alone exceed it.
_MIN_STACK_TRACE_CHARS = 1000
_SHORTENED_TEXTS = (
    ("stack_trace", _MIN_STACK_TRACE_CHARS, True),
    ("message", 0, False),
    ("stack_trace", 0, True),
    ("logger", 0, True),
)

# `configure_logging` finds the root handler of an earlier call by this name.
_HANDLER_NAME = __name__


def write_stdout_line(line: str) -> None:
    """Writes `line` to the current `sys.stdout`.

    `sys.stdout` is looked up on every write rather than bound once, because
    the span exporter runs on a background thread for the life of the
    process and the stream it was handed may since have been replaced (as a
    test runner does) or closed.

    Args:
        line: The text line to write and flush to stdout.
    """
    sys.stdout.write(line)
    sys.stdout.flush()


class StdoutLineHandler(logging.Handler):
    """Writes each formatted log record as one stdout line."""

    def emit(self, record: logging.LogRecord) -> None:
        """Writes the formatted record followed by a newline.

        Args:
            record: The log record to write.
        """
        try:
            write_stdout_line(self.format(record) + "\n")
        # A logging handler must not propagate exceptions to the caller; this
        # mirrors `logging.StreamHandler.emit`.
        except Exception:
            self.handleError(record)


def _replace_lone_surrogates(text: str) -> str:
    """Returns `text` with each code point that UTF-8 cannot encode as `?`."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _serialize_entry(entry: dict[str, str], *, is_truncated: bool) -> str:
    """Returns `entry` as compact JSON, ending with the truncation flag if set.

    `json.dumps` escapes line breaks and non-ASCII text, so the result is one
    line and its length is its size in bytes.
    """
    flag: dict[str, bool] = {"is_entry_truncated": True} if is_truncated else {}
    return json.dumps(entry | flag, separators=(",", ":"))


def _cut_text(text: str, kept: int, *, is_end_kept: bool) -> str:
    """Returns the last or the first `kept` characters of `text`."""
    return text[len(text) - kept :] if is_end_kept else text[:kept]


class _CloudLoggingFormatter(logging.Formatter):
    """Formats a record as one line of compact JSON for Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        """Returns the entry of `record`, within `MAX_RECORD_LINE_BYTES`."""
        severity = next(
            (name for level, name in _SEVERITIES if record.levelno >= level),
            "DEBUG",
        )
        entry = {
            "severity": severity,
            "message": _replace_lone_surrogates(record.getMessage()),
            "logger": _replace_lone_surrogates(record.name),
        }
        if record.exc_info and record.exc_info[0] is not None:
            stack_trace = self.formatException(record.exc_info)
            entry["stack_trace"] = _replace_lone_surrogates(stack_trace)
        line = _serialize_entry(entry, is_truncated=False)
        for key, min_chars, is_end_kept in _SHORTENED_TEXTS:
            text = entry.get(key, "")
            if len(line) <= MAX_RECORD_LINE_BYTES or len(text) <= min_chars:
                continue
            # A binary search finds the most characters that fit. The line
            # grows with each character kept, and the whole text does not fit.
            fewest, most = min_chars, len(text) - 1
            while fewest < most:
                kept = (fewest + most + 1) // 2
                entry[key] = _cut_text(text, kept, is_end_kept=is_end_kept)
                line = _serialize_entry(entry, is_truncated=True)
                if len(line) <= MAX_RECORD_LINE_BYTES:
                    fewest = kept
                else:
                    most = kept - 1
            entry[key] = _cut_text(text, fewest, is_end_kept=is_end_kept)
            line = _serialize_entry(entry, is_truncated=True)
        return line


def _install_root_handler(handler: logging.Handler) -> None:
    """Replaces the root handler of an earlier call with `handler`."""
    handler.set_name(_HANDLER_NAME)
    root = logging.getLogger()
    for installed in root.handlers[:]:
        if installed.name == _HANDLER_NAME:
            root.removeHandler(installed)
    root.addHandler(handler)


def _reroute_uvicorn_loggers() -> None:
    """Moves Uvicorn's loggers from their own text handlers to the root one."""
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        # A logger without a handler, as under `--no-access-log`, is unchanged.
        if uvicorn_logger.handlers:
            uvicorn_logger.handlers = []
            uvicorn_logger.propagate = True


def configure_logging(log_format: LogFormat) -> None:
    """Installs the root handler for `log_format` at level `INFO`.

    The function is idempotent and keeps the root handlers of other code. In
    the `json` format it also moves Uvicorn's loggers to the root handler, so
    it must run after Uvicorn has applied its own logging configuration.

    Args:
        log_format: `json` for one JSON object per line on stdout, or `text`
            for plain text on stderr.
    """
    if log_format == "json":
        handler: logging.Handler = StdoutLineHandler()
        handler.setFormatter(_CloudLoggingFormatter())
        _reroute_uvicorn_loggers()
    else:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_TEXT_FORMAT))
    _install_root_handler(handler)
    logging.getLogger().setLevel(logging.INFO)


__all__ = [
    "MAX_RECORD_LINE_BYTES",
    "StdoutLineHandler",
    "configure_logging",
    "write_stdout_line",
]
