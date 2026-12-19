"""Bounded, redacted causal hints for restore failures.

Keep translation keys stable while retaining the Borg cause in structured params,
which the operation API and failure reporter already carry.
"""

import json
from typing import Any, Iterable, Optional

from app.utils.redaction import redact_secrets

# How many of Borg's last messages a diagnostic keeps.
DIAGNOSTIC_MESSAGES = 5

# What `parse_line` returns for a line that is not JSON.
NOT_JSON = object()


def parse_line(line: str) -> Any:
    """The JSON value of one line of Borg's output, or `NOT_JSON`."""
    try:
        return json.loads(line)
    except (ValueError, TypeError, RecursionError):
        # RecursionError: nesting deeper than the parser goes, e.g. a
        # line of brackets.
        return NOT_JSON


def diagnostic_message(line: str, value: Any) -> Optional[str]:
    """What a diagnostic takes of one stripped line, given its `parse_line`
    value: plain text whole, of Borg's --log-json only the description of a
    warning or error. Progress and informational records are not the cause."""
    if not line:
        return None
    if value is NOT_JSON:
        return line
    if not isinstance(value, dict):
        return None
    if value.get("type") == "log_message" and value.get("levelname") in (
        "WARNING",
        "ERROR",
        "CRITICAL",
    ):
        message = value.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    return None


def format_diagnostic(messages: Iterable[str]) -> str:
    """The last messages, redacted, then bounded."""
    kept = list(messages)[-DIAGNOSTIC_MESSAGES:]
    diagnostic = redact_secrets("\n".join(kept)) or ""
    if len(diagnostic) > 1000:
        marker = "\n... [truncated] ...\n"
        diagnostic = diagnostic[:200] + marker + diagnostic[-(800 - len(marker)) :]
    return diagnostic


def restore_diagnostic(output: str) -> str:
    messages = []
    for line in output.splitlines():
        line = line.strip()
        message = diagnostic_message(line, parse_line(line))
        if message is not None:
            messages.append(message)
    return format_diagnostic(messages)


def diagnostic_error_detail(
    key: str, diagnostic: str, *, exit_code: int | None = None
) -> dict:
    """`restore_error_detail` for a diagnostic already made."""
    params = {}
    if exit_code is not None:
        params["exitCode"] = exit_code
    if diagnostic:
        params["error"] = diagnostic
        if key in (
            "restoreFailedZeroFiles",
            "restoreFailedZeroFilesPermission",
            "restoreFailedZeroFilesPathNotFound",
            "restoreFailedExitCode",
            "restoreFailed",
        ):
            # New keys leave previously stored errors without params.error
            # readable; only hints we actually have request interpolation.
            key += "Details"
    detail = {"key": f"backend.errors.service.{key}"}
    if params:
        detail["params"] = params
    return detail


def restore_error_detail(
    key: str, output: str, *, exit_code: int | None = None
) -> dict:
    return diagnostic_error_detail(key, restore_diagnostic(output), exit_code=exit_code)


def zero_file_restore_detail(exit_code: int, diagnostic: str) -> dict:
    """The failure of a restore that ended with a warning and wrote no file,
    from the diagnostic of its output."""
    if exit_code == 105 or "permission denied" in diagnostic.lower():
        key = "restoreFailedZeroFilesPermission"
    elif exit_code == 107 or "no such file" in diagnostic.lower():
        key = "restoreFailedZeroFilesPathNotFound"
    elif not diagnostic:
        key = "restoreFailedZeroFilesNoOutput"
    else:
        key = "restoreFailedZeroFiles"
    return diagnostic_error_detail(key, diagnostic, exit_code=exit_code)
