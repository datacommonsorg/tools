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
"""Tests for the log line format and stream in `logging_setup`.

Verifies that `configure_logging`:
1. In the `json` format, writes each record to the current stdout as one
   line of compact JSON with the keys `severity`, `message`, and `logger`,
   and maps every level number to a Cloud Logging severity.
2. Writes the traceback of an exception as `stack_trace` inside the same
   line, and does not write any other attribute of a record.
3. Keeps a line within `MAX_RECORD_LINE_BYTES`, shortening the traceback
   from its start and then the message from its end to the most characters
   that fit, and marks a shortened entry with `is_entry_truncated`. The limit
   also holds for a long logger name.
4. Replaces a code point that UTF-8 cannot encode.
5. Does not raise into the caller when a write fails.
6. Does not wrap or repeat a structured record.
7. Sends Uvicorn's error and access records through the same handler, also
   when a log configuration gives `uvicorn.error` a handler of its own, and
   does not turn on an access log that Uvicorn turned off.
8. Is idempotent, replaces the handler of an earlier call, keeps the root
   handlers of other code, and sets the root level to `INFO`.
9. In the `text` format, writes plain text to stderr and leaves Uvicorn's
   loggers unchanged.

Verifies that `StdoutLineHandler` writes the bare message unless it has a
formatter, and passes a failed write to `handleError`, and that importing the
module does not load the telemetry dependencies.
"""

import copy
import io
import json
import logging
import logging.config
import subprocess
import sys
from collections.abc import Iterator

import pytest
import uvicorn
from uvicorn.config import LOGGING_CONFIG

from narratives_agent import logging_setup, telemetry
from narratives_agent.logging_setup import (
    MAX_RECORD_LINE_BYTES,
    StdoutLineHandler,
    configure_logging,
)
from narratives_agent.settings import LogFormat

pytestmark = pytest.mark.usefixtures("restore_logging_state")

_LOGGER_NAME = "narratives_agent.logging_setup_test"

# The line of an entry whose message is empty, which the size tests use to
# build a message of an exact length.
_EMPTY_MESSAGE_LINE = (
    f'{{"severity":"INFO","message":"","logger":"{_LOGGER_NAME}"}}'
)

# A character outside the Basic Multilingual Plane, and the bytes that it
# takes in a line, where JSON writes it as two `\uXXXX` escapes.
_NON_BMP_CHARACTER = "\U0001f600"
_NON_BMP_CHARACTER_LINE_BYTES = 12

# The modules that `logging_setup` must not load, so that the local
# development entry point starts without them.
_TELEMETRY_MODULES = ("narratives_agent.telemetry", "fastapi", "opentelemetry")

# The subprocess that imports the module is stopped after this long.
_IMPORT_TIMEOUT_SECONDS = 60

# The format string and the arguments of a Uvicorn access log call.
_ACCESS_LOG_FORMAT = '%s - "%s %s HTTP/%s" %d'
_ACCESS_LOG_ARGUMENTS = (
    "203.0.113.7:50000",
    "GET",
    "/agent/health",
    "1.1",
    200,
)


@pytest.fixture
def any_level_logger() -> Iterator[logging.Logger]:
    """Returns a logger that passes every level, and resets it afterward."""
    logger = logging.getLogger(_LOGGER_NAME)
    logger.setLevel(1)
    yield logger
    logger.setLevel(logging.NOTSET)


@pytest.fixture
def structured_record_stdout() -> Iterator[None]:
    """Sends structured records to stdout, as `configure_telemetry` does.

    The logger for structured records gets the stdout handler and the level
    that `configure_telemetry` sets. The handler is removed and the earlier
    level is restored afterward.
    """
    logger = telemetry._turn_logger
    handler = StdoutLineHandler()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield
    logger.removeHandler(handler)
    logger.setLevel(previous_level)


def _read_stdout_lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    """Returns the lines written to stdout, after checking stderr is empty."""
    captured = capsys.readouterr()
    assert captured.err == ""
    return captured.out.splitlines()


def _raise_chained_error(cause_message: str) -> None:
    """Raises a `RuntimeError` whose cause is a `ValueError`."""
    try:
        raise ValueError(cause_message)
    except ValueError as error:
        raise RuntimeError("final failure") from error


@pytest.mark.parametrize(
    ("level", "severity"),
    [
        (logging.DEBUG, "DEBUG"),
        (logging.INFO, "INFO"),
        (logging.WARNING, "WARNING"),
        (logging.ERROR, "ERROR"),
        (logging.CRITICAL, "CRITICAL"),
    ],
)
def test_a_standard_level_is_written_as_one_compact_json_line(
    level: int,
    severity: str,
    any_level_logger: logging.Logger,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Test: The line of a record at each standard level.
    # Situation: Logging is configured in the `json` format, and a record
    #   with a format argument is logged at the parametrized level.
    # Expectation: stdout holds exactly one line, without whitespace between
    #   its JSON tokens. Its keys are `severity` (the name of the level),
    #   `message` (the formatted message), and `logger`, in that order.
    #   stderr is empty.
    configure_logging("json")

    any_level_logger.log(level, "value is %d", 3)

    assert _read_stdout_lines(capsys) == [
        f'{{"severity":"{severity}","message":"value is 3",'
        f'"logger":"{_LOGGER_NAME}"}}'
    ]


@pytest.mark.parametrize(
    ("level", "severity"),
    [
        pytest.param(5, "DEBUG", id="below-debug"),
        pytest.param(25, "INFO", id="between-info-and-warning"),
        pytest.param(35, "WARNING", id="between-warning-and-error"),
        pytest.param(45, "ERROR", id="between-error-and-critical"),
        pytest.param(60, "CRITICAL", id="above-critical"),
    ],
)
def test_a_nonstandard_level_maps_to_the_severity_at_or_below_it(
    level: int,
    severity: str,
    any_level_logger: logging.Logger,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Test: The severity of a level number that is not a standard level.
    # Situation: A record is logged at a level below `DEBUG` (the number of
    #   Uvicorn's `TRACE`), between two standard levels, or above `CRITICAL`.
    # Expectation: The entry has the standard severity at or below the level,
    #   and `DEBUG` for a level below `DEBUG`.
    configure_logging("json")

    any_level_logger.log(level, "custom level")

    (line,) = _read_stdout_lines(capsys)
    assert json.loads(line)["severity"] == severity


def test_a_traceback_is_written_inside_the_one_line(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: The entry of a record that has exception information.
    # Situation: A record is logged with `logger.exception` while a
    #   `ValueError` is handled.
    # Expectation: stdout holds one line. `stack_trace` is the last key, it
    #   starts with the traceback header, and it ends with the line that
    #   names the exception. stderr is empty.
    configure_logging("json")

    try:
        raise ValueError("boom")
    except ValueError:
        any_level_logger.exception("Chat turn failed")

    (line,) = _read_stdout_lines(capsys)
    entry = json.loads(line)
    assert list(entry) == ["severity", "message", "logger", "stack_trace"]
    assert entry["severity"] == "ERROR"
    assert entry["message"] == "Chat turn failed"
    assert entry["stack_trace"].startswith("Traceback (most recent call last):")
    assert entry["stack_trace"].endswith("ValueError: boom")


def test_exception_information_without_an_exception_is_not_written(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: A record logged with `exc_info=True` while no exception is
    #   handled.
    # Situation: `logger.error` is called with `exc_info=True` outside an
    #   `except` block, so the exception information of the record does not
    #   hold an exception.
    # Expectation: The entry has only the keys `severity`, `message`, and
    #   `logger`.
    configure_logging("json")

    any_level_logger.error("no exception here", exc_info=True)

    (line,) = _read_stdout_lines(capsys)
    assert list(json.loads(line)) == ["severity", "message", "logger"]


def test_a_multi_line_message_is_one_line(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: A message that holds line breaks and a control character.
    # Situation: The message holds a line feed, a carriage return with a
    #   line feed, a NUL character, and the Unicode line separator.
    # Expectation: stdout holds one line, and its `message` parses back to
    #   the original text.
    message = "first\nsecond\r\nthird\x00fourth\u2028fifth"
    configure_logging("json")

    any_level_logger.info(message)

    (line,) = _read_stdout_lines(capsys)
    assert json.loads(line)["message"] == message


def test_extra_fields_are_not_written(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: The keys of an entry whose record has `extra` fields.
    # Situation: A record is logged with two `extra` fields, one of which
    #   holds a client address.
    # Expectation: The entry has only the keys `severity`, `message`, and
    #   `logger`, and the line does not hold the client address.
    configure_logging("json")

    any_level_logger.info(
        "request served",
        extra={"client_addr": "203.0.113.7", "color_message": "colored"},
    )

    (line,) = _read_stdout_lines(capsys)
    assert list(json.loads(line)) == ["severity", "message", "logger"]
    assert "203.0.113.7" not in line


def test_an_entry_is_marked_truncated_only_past_the_size_limit(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: The size limit at its boundary.
    # Situation: One record has a message that makes its line exactly
    #   `MAX_RECORD_LINE_BYTES` long. A second record has one character more.
    # Expectation: The first line has the whole message and does not have
    #   the `is_entry_truncated` key. The second line is also exactly at the
    #   limit, has `is_entry_truncated` set to `true` as its last key, and
    #   holds the start of the message.
    fitting = "x" * (MAX_RECORD_LINE_BYTES - len(_EMPTY_MESSAGE_LINE))
    configure_logging("json")

    any_level_logger.info(fitting)
    any_level_logger.info(fitting + "x")

    at_limit, over_limit = _read_stdout_lines(capsys)
    assert len(at_limit.encode("utf-8")) == MAX_RECORD_LINE_BYTES
    assert json.loads(at_limit)["message"] == fitting
    assert "is_entry_truncated" not in json.loads(at_limit)
    shortened = json.loads(over_limit)
    assert len(over_limit.encode("utf-8")) == MAX_RECORD_LINE_BYTES
    assert list(shortened) == [
        "severity",
        "message",
        "logger",
        "is_entry_truncated",
    ]
    assert shortened["is_entry_truncated"] is True
    assert fitting.startswith(shortened["message"])


def test_an_oversized_message_of_escaped_characters_fits_the_size_limit(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: The size limit for characters that JSON writes as escapes.
    # Situation: The message holds about `MAX_RECORD_LINE_BYTES` characters,
    #   each of which takes several bytes of the line: a non-ASCII letter, a
    #   line feed, and a character outside the Basic Multilingual Plane.
    # Expectation: The line is at most `MAX_RECORD_LINE_BYTES` bytes in
    #   UTF-8, is marked truncated, and holds a non-empty start of the
    #   message.
    message = "é\n\U0001f600" * (MAX_RECORD_LINE_BYTES // 3)
    configure_logging("json")

    any_level_logger.info(message)

    (line,) = _read_stdout_lines(capsys)
    entry = json.loads(line)
    assert len(line.encode("utf-8")) <= MAX_RECORD_LINE_BYTES
    assert entry["is_entry_truncated"] is True
    assert entry["message"]
    assert message.startswith(entry["message"])


def test_an_oversized_traceback_keeps_its_final_line(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: The size limit for a record with a long traceback.
    # Situation: The handled exception has a cause whose message is longer
    #   than `MAX_RECORD_LINE_BYTES`, so the traceback starts with that
    #   message and ends with the line of the final exception.
    # Expectation: The line is at most `MAX_RECORD_LINE_BYTES` bytes and is
    #   marked truncated. The message is whole, and `stack_trace` lost its
    #   start and still ends with the line of the final exception.
    configure_logging("json")

    try:
        _raise_chained_error("c" * (MAX_RECORD_LINE_BYTES + 1))
    except RuntimeError:
        any_level_logger.exception("Chat turn failed")

    (line,) = _read_stdout_lines(capsys)
    entry = json.loads(line)
    assert len(line.encode("utf-8")) <= MAX_RECORD_LINE_BYTES
    assert entry["is_entry_truncated"] is True
    assert entry["message"] == "Chat turn failed"
    assert not entry["stack_trace"].startswith("Traceback")
    assert entry["stack_trace"].endswith("RuntimeError: final failure")


def test_an_oversized_message_does_not_remove_the_end_of_the_traceback(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: The size limit when the message and the traceback are both long.
    # Situation: The message alone is longer than `MAX_RECORD_LINE_BYTES`,
    #   and the traceback of the handled exception is longer too.
    # Expectation: The line is at most `MAX_RECORD_LINE_BYTES` bytes and is
    #   marked truncated. `stack_trace` still ends with the line of the final
    #   exception, and `message` holds a non-empty start of the message.
    message = "m" * (MAX_RECORD_LINE_BYTES + 1)
    configure_logging("json")

    try:
        _raise_chained_error("c" * (MAX_RECORD_LINE_BYTES + 1))
    except RuntimeError:
        any_level_logger.exception(message)

    (line,) = _read_stdout_lines(capsys)
    entry = json.loads(line)
    assert len(line.encode("utf-8")) <= MAX_RECORD_LINE_BYTES
    assert entry["is_entry_truncated"] is True
    assert entry["stack_trace"].endswith("RuntimeError: final failure")
    assert entry["message"]
    assert message.startswith(entry["message"])


def test_an_oversized_mixed_message_keeps_the_most_that_fits(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: How much of an oversized message the entry keeps.
    # Situation: The message starts with ASCII characters, which take one
    #   byte of the line each, and ends with characters that take twelve.
    #   The whole message is longer than the limit.
    # Expectation: The line is within `MAX_RECORD_LINE_BYTES` and less than
    #   one twelve-byte character short of it, so the entry keeps the
    #   longest start of the message that fits.
    message = "a" * 10_000 + _NON_BMP_CHARACTER * 1_000
    configure_logging("json")

    any_level_logger.info(message)

    (line,) = _read_stdout_lines(capsys)
    entry = json.loads(line)
    assert len(line) <= MAX_RECORD_LINE_BYTES
    assert len(line) > MAX_RECORD_LINE_BYTES - _NON_BMP_CHARACTER_LINE_BYTES
    assert entry["is_entry_truncated"] is True
    assert message.startswith(entry["message"])


def test_a_long_logger_name_fits_the_size_limit(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: The size limit when the logger name alone is too long.
    # Situation: The name of the logger is longer than
    #   `MAX_RECORD_LINE_BYTES`. The record has a long message and a
    #   traceback whose last 1,000 characters take twelve bytes each.
    # Expectation: The line is within `MAX_RECORD_LINE_BYTES` and is marked
    #   truncated, and `logger` holds an end of the name.
    logger = any_level_logger.getChild("n" * (MAX_RECORD_LINE_BYTES + 1))
    configure_logging("json")

    try:
        raise ValueError(_NON_BMP_CHARACTER * 2_000)
    except ValueError:
        logger.exception("m" * (MAX_RECORD_LINE_BYTES + 1))

    (line,) = _read_stdout_lines(capsys)
    entry = json.loads(line)
    assert len(line.encode("utf-8")) <= MAX_RECORD_LINE_BYTES
    assert entry["is_entry_truncated"] is True
    assert logger.name.endswith(entry["logger"])


def test_a_lone_surrogate_is_replaced(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: A code point that UTF-8 cannot encode.
    # Situation: The name of the logger, the message, and the message of the
    #   handled exception each hold a lone surrogate.
    # Expectation: One line is written. It encodes as UTF-8 and parses as
    #   JSON, and `logger`, `message`, and `stack_trace` hold `?` in place of
    #   the surrogate.
    logger = any_level_logger.getChild("odd \udfff name")
    configure_logging("json")

    try:
        raise ValueError("bad \udc80 byte")
    except ValueError:
        logger.exception("name \ud800 here")

    (line,) = _read_stdout_lines(capsys)
    entry = json.loads(line.encode("utf-8"))
    assert entry["logger"] == f"{_LOGGER_NAME}.odd ? name"
    assert entry["message"] == "name ? here"
    assert entry["stack_trace"].endswith("ValueError: bad ? byte")


def test_the_handler_writes_to_the_current_stdout(
    any_level_logger: logging.Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Test: The stream that the `json` handler writes to.
    # Situation: Logging is configured, and `sys.stdout` is then replaced, as
    #   a test runner does.
    # Expectation: The entry is written to the stream that is `sys.stdout`
    #   when the record is logged.
    configure_logging("json")
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)

    any_level_logger.info("after replacement")

    assert json.loads(stdout.getvalue())["message"] == "after replacement"


def test_a_failing_write_does_not_raise_into_the_caller(
    any_level_logger: logging.Logger,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Test: A write failure in the `json` handler.
    # Situation: `sys.stdout` is closed, so writing to it raises
    #   `ValueError`.
    # Expectation: The logging call returns normally, and the failure is
    #   reported on stderr, as `logging.Handler.handleError` does.
    configure_logging("json")
    stdout = io.StringIO()
    stdout.close()
    monkeypatch.setattr(sys, "stdout", stdout)

    any_level_logger.error("stdout is closed")

    assert "ValueError" in capsys.readouterr().err


@pytest.mark.usefixtures("structured_record_stdout")
def test_a_structured_record_is_written_once_and_unwrapped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Test: A structured record while `json` logging is configured.
    # Situation: The logger for structured records has the stdout handler
    #   that `configure_telemetry` installs, at level `INFO`, and one record
    #   is written with `write_structured_record`.
    # Expectation: stdout holds exactly one line, which is the text that
    #   `serialize_record_json` returns for the record.
    record = telemetry.StructuredRecord(
        severity="WARNING",
        message="transcript rejected",
        event="transcript_rejected",
        schema_version=1,
    )
    configure_logging("json")

    telemetry.write_structured_record(record)

    assert _read_stdout_lines(capsys) == [
        telemetry.serialize_record_json(record)
    ]


def test_uvicorn_records_are_written_once_as_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Test: Uvicorn's error and access records in the `json` format.
    # Situation: Uvicorn's own logging configuration is applied, as Uvicorn
    #   does before it imports the application, and `configure_logging` then
    #   runs. One record is logged on `uvicorn.error`, and one on
    #   `uvicorn.access` with Uvicorn's format string and its five arguments.
    # Expectation: stdout holds exactly two lines, one JSON entry for each
    #   record, with the message text that Uvicorn formats. stderr is
    #   empty.
    logging.config.dictConfig(LOGGING_CONFIG)
    configure_logging("json")

    logging.getLogger("uvicorn.error").info("Started server process [%d]", 7)
    logging.getLogger("uvicorn.access").info(
        _ACCESS_LOG_FORMAT, *_ACCESS_LOG_ARGUMENTS
    )

    assert [json.loads(line) for line in _read_stdout_lines(capsys)] == [
        {
            "severity": "INFO",
            "message": "Started server process [7]",
            "logger": "uvicorn.error",
        },
        {
            "severity": "INFO",
            "message": '203.0.113.7:50000 - "GET /agent/health HTTP/1.1" 200',
            "logger": "uvicorn.access",
        },
    ]


def test_a_handler_on_the_uvicorn_error_logger_is_replaced(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Test: A log configuration that gives `uvicorn.error` its own handler.
    # Situation: Uvicorn's logging configuration is applied with one change:
    #   `uvicorn.error` has the stderr text handler and does not propagate.
    #   `configure_logging("json")` then runs, and one record is logged on
    #   `uvicorn.error`.
    # Expectation: stdout holds exactly one line, the JSON entry of the
    #   record. stderr is empty.
    log_config = copy.deepcopy(LOGGING_CONFIG)
    log_config["loggers"]["uvicorn.error"] = {
        "handlers": ["default"],
        "level": "INFO",
        "propagate": False,
    }
    logging.config.dictConfig(log_config)
    configure_logging("json")

    logging.getLogger("uvicorn.error").info("Started server process [%d]", 7)

    (line,) = _read_stdout_lines(capsys)
    assert json.loads(line)["logger"] == "uvicorn.error"


def test_an_access_log_that_uvicorn_turned_off_stays_off(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Test: The access log under Uvicorn's `--no-access-log` option.
    # Situation: A Uvicorn configuration with the access log turned off
    #   applies Uvicorn's logging configuration, which leaves
    #   `uvicorn.access` without a handler and without propagation.
    #   `configure_logging("json")` then runs, and one record is logged on
    #   `uvicorn.error`.
    # Expectation: `uvicorn.access` still cannot reach a handler, which is
    #   the condition under which Uvicorn skips its access log. The
    #   `uvicorn.error` record is written once as JSON.
    uvicorn.Config("narratives_agent.server.app:app", access_log=False)
    configure_logging("json")

    logging.getLogger("uvicorn.error").info("Started server process [%d]", 7)

    assert not logging.getLogger("uvicorn.access").hasHandlers()
    (line,) = _read_stdout_lines(capsys)
    assert json.loads(line)["logger"] == "uvicorn.error"


def test_a_second_call_does_not_add_a_second_handler(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: Idempotence of `configure_logging`.
    # Situation: `configure_logging("json")` runs twice, and one record is
    #   logged.
    # Expectation: stdout holds one line for the record.
    configure_logging("json")
    configure_logging("json")

    any_level_logger.info("logged once")

    assert len(_read_stdout_lines(capsys)) == 1


def test_a_call_with_the_other_format_replaces_the_handler(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: A `json` call after a `text` call.
    # Situation: `configure_logging("text")` runs, then
    #   `configure_logging("json")`, and one record is logged.
    # Expectation: stdout holds the JSON entry, and stderr is empty. The
    #   `text` handler writes to stderr.
    configure_logging("text")
    configure_logging("json")

    any_level_logger.info("json only")

    (line,) = _read_stdout_lines(capsys)
    assert json.loads(line)["message"] == "json only"


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_handler_of_other_code_stays_on_the_root_logger(
    log_format: LogFormat,
) -> None:
    # Test: A root handler that `configure_logging` did not install.
    # Situation: Another handler is attached to the root logger, and
    #   `configure_logging` then runs twice in the parametrized format.
    # Expectation: The other handler is still attached to the root logger.
    other_handler = logging.NullHandler()
    logging.getLogger().addHandler(other_handler)

    configure_logging(log_format)
    configure_logging(log_format)

    assert other_handler in logging.getLogger().handlers


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_the_root_level_is_info(
    log_format: LogFormat, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: The level that `configure_logging` gives the root logger.
    # Situation: The root level is `WARNING`. `configure_logging` runs in
    #   the parametrized format, and a logger without a level of its own
    #   logs one record at `DEBUG` and one at `INFO`.
    # Expectation: The `INFO` record is written, and the `DEBUG` record is
    #   not.
    logging.getLogger().setLevel(logging.WARNING)
    configure_logging(log_format)
    logger = logging.getLogger(f"{_LOGGER_NAME}.inherits_level")

    logger.debug("below the root level")
    logger.info("at the root level")

    captured = capsys.readouterr()
    written = captured.out + captured.err
    assert "at the root level" in written
    assert "below the root level" not in written


def test_the_text_format_writes_plain_text_to_stderr(
    any_level_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    # Test: The line of a record in the `text` format.
    # Situation: Logging is configured in the `text` format, and one record
    #   is logged at `WARNING`.
    # Expectation: stderr holds one line that ends with the level name and
    #   the message, separated by " - ", after the timestamp. stdout is
    #   empty.
    configure_logging("text")

    any_level_logger.warning("value is %d", 3)

    captured = capsys.readouterr()
    assert captured.out == ""
    (line,) = captured.err.splitlines()
    timestamp, level_name, message = line.split(" - ")
    assert timestamp
    assert (level_name, message) == ("WARNING", "value is 3")


def test_the_text_format_keeps_the_handlers_of_the_uvicorn_loggers() -> None:
    # Test: Uvicorn's loggers in the `text` format.
    # Situation: Uvicorn's own logging configuration is applied, and
    #   `configure_logging("text")` then runs.
    # Expectation: The `uvicorn` and `uvicorn.access` loggers keep the
    #   handlers that Uvicorn gave them and still do not propagate.
    logging.config.dictConfig(LOGGING_CONFIG)
    uvicorn_loggers = [
        logging.getLogger(name) for name in ("uvicorn", "uvicorn.access")
    ]
    handlers_before = [list(logger.handlers) for logger in uvicorn_loggers]

    configure_logging("text")

    assert all(handlers_before)
    assert [logger.handlers for logger in uvicorn_loggers] == handlers_before
    assert not any(logger.propagate for logger in uvicorn_loggers)


def test_the_stdout_line_handler_without_a_formatter_writes_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: `StdoutLineHandler` without a formatter writes only the message.
    # Situation: The handler is created, `sys.stdout` is then replaced, and
    #   a record with a formatted message is emitted.
    # Expectation: The new stream holds the formatted message followed by a
    #   newline, with no timestamp or level prefix.
    handler = StdoutLineHandler()
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)

    handler.emit(logging.makeLogRecord({"msg": '{"turn": %d}', "args": (1,)}))

    assert stdout.getvalue() == '{"turn": 1}\n'


def test_the_stdout_line_handler_writes_the_formatted_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: `StdoutLineHandler` with a formatter.
    # Situation: The handler has a formatter that puts the level name before
    #   the message, and a record at `WARNING` is emitted.
    # Expectation: stdout holds the formatted line followed by a newline.
    handler = StdoutLineHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)

    handler.emit(
        logging.makeLogRecord({"msg": "summary", "levelname": "WARNING"})
    )

    assert stdout.getvalue() == "WARNING summary\n"


def test_the_stdout_line_handler_does_not_raise_when_writing_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Test: A write failure in `StdoutLineHandler` does not reach the
    #   caller.
    # Situation: Writing to stdout raises, as it does when the stream has
    #   been closed.
    # Expectation: `emit` returns normally and passes the record to
    #   `handleError`, as `logging.StreamHandler` does.
    def raise_on_write(line: str) -> None:
        raise ValueError("I/O operation on closed file.")

    handled: list[logging.LogRecord] = []
    handler = StdoutLineHandler()
    monkeypatch.setattr(logging_setup, "write_stdout_line", raise_on_write)
    monkeypatch.setattr(handler, "handleError", handled.append)
    record = logging.makeLogRecord({"msg": "summary"})

    handler.emit(record)

    assert handled == [record]


def test_importing_the_module_does_not_load_the_telemetry_dependencies() -> (
    None
):
    # Test: The modules that importing `logging_setup` loads.
    # Situation: A subprocess imports `narratives_agent.logging_setup` and
    #   prints which of the telemetry module, FastAPI, and OpenTelemetry are
    #   loaded.
    # Expectation: None of them is loaded.
    script = (
        "import sys, narratives_agent.logging_setup\n"
        f"loaded = [name for name in {_TELEMETRY_MODULES!r}"
        " if name in sys.modules]\n"
        "print(loaded)"
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=_IMPORT_TIMEOUT_SECONDS,
        check=True,
    )

    assert result.stdout.strip() == "[]"
