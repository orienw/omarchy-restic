#!/usr/bin/env python3

"""Collect read-only restic and systemd health as a single JSON report."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any, Callable, Iterator


REPORT_SCHEMA_VERSION = 1
CONFIG_SCHEMA_VERSION = 1
DISCOVERY_CACHE_SCHEMA_VERSION = 2

UNIT_STARTING = "7d4958e842da4a758f6c1cdc7b36dcc5"
UNIT_STARTED = "39f53479d3a045ac8e11786248231fbf"
UNIT_FAILED = "be02cf6855d2428ba40df7e9d022f03d"
UNIT_SUCCESS = "7ad2d189f7e94e70a38c781354912448"
UNIT_FAILURE_RESULT = "d9b373ed55a64feb8242e02dbe79a49c"
UNIT_PROCESS_EXIT = "98e322203f7a4ed290d09fe03c09fe15"

# restic's documented exit codes, which a wrapper script usually passes on.
# {} names what ran: the backup or its integrity check.
RESTIC_EXIT_MESSAGES = {
    3: "Some files could not be read, or snapshots could not be removed",
    10: "Repository does not exist",
    11: "Could not lock the repository",
    12: "Wrong repository password",
    130: "{} was cancelled",
}
RESTIC_EXIT_ERRORS = {
    10: "Repository not found",
    11: "Repository is locked by another operation",
    12: "Wrong repository password",
}
UNIT_RESULT_MESSAGES = {
    "timeout": "{} timed out",
    "oom-kill": "{} ran out of memory",
    "watchdog": "{} stopped responding",
}
REMAINS_ACTIVE = "{} stays active after each run, so its timer cannot start it again"
# Results that come from the main process ending. Others, such as
# start-limit-hit, mean no process ran, so any exit status is left over from
# an earlier run.
PROCESS_RESULTS = {"", "exit-code", "signal", "core-dump"}

# systemd-escape writes other characters, such as spaces, as \xHH.
UNIT_PATTERN = re.compile(r"^(?:[A-Za-z0-9_.:@-]|\\x[0-9a-f]{2})+\.(?:service|timer)$")
RESTIC_SOURCE_VARIABLES = {
    "RESTIC_REPOSITORY_FILE", "RESTIC_REPOSITORY", "RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND",
}
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
# Start only once per possible scheme, even in long error messages without a URL.
# After a possible user:password, consume the token once, even if no @ follows.
# A quote can be in the password, but stop at the end of a JSON string value.
URI_USERINFO = re.compile(
    r"""(?<![a-z0-9+.-])([a-z0-9+.-]+://)"""
    r"""(?:[^/?#\s:"]*:[^\s"]*(?:"(?![,}\]])[^\s"]*)*|[^/?#\s"]+@)""",
    re.IGNORECASE,
)
# Restic then reports the part of the password before the "/" as a port.
URI_INVALID_PORT = re.compile(r"""(://)[^\s"]{1,1024}?(\\*": invalid port \\*":)[^\s"\\]*""")
# Match from the key itself, including any escaped closing quote.
ASSIGNMENT_KEY = re.compile(
    r"""(?P<name>\b[A-Za-z0-9_][A-Za-z0-9_-]{0,127})(?:\\*["'])?\s*[:=]\s*"""
)
QUOTE = re.compile(r"""(?<!\\)\\*["']""")
# An unquoted value ends at "&" only where another query parameter starts.
UNQUOTED_VALUE = re.compile(r"(?:[^\s,;&]|&(?![A-Za-z0-9_-]+=))+")
AUTHORIZATION = re.compile(r"(?:proxy[_-]?)?authorization", re.IGNORECASE)
AUTH_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9-]*)\s+")
# Any other word before the value may be part of the credential.
AUTHORIZATION_SCHEMES = {"basic", "bearer", "digest", "negotiate", "token"}
BEARER_TOKEN = re.compile(
    r"(?i)\b(?P<scheme>bearer)\s+(?P<value>[A-Za-z0-9._~+/=-]+)"
)
FUNCTION_HEADER = re.compile(
    r"^\s*(?:function\s+([^\s(){}]+)(?:\s*\(\s*\))?|([A-Za-z_][A-Za-z0-9_-]*)\s*\(\s*\))\s*(?=\{|$)"
)
SHELL_PARAMETER = re.compile(r"\$\{([^{}]+)\}")
SHELL_VARIABLE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
SHELL_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SHELL_SUBSTITUTION = re.compile(r"\$\([^()]*\)|`[^`]*`")
HELD_SUBSTITUTION = re.compile(r"\0(\d+)\0")
HERE_DOCUMENT = re.compile(r"""(?<!<)<<(-?)[ \t]*["'\\]?([^\s"'\\<>|;&()]+)""")
EXEC_PATH = re.compile(r"(?:^|[ {;])path=([^ ;}]+)")
EXEC_ARGV = re.compile(r"argv\[\]=(.*?)\s+;\s+(?:ignore_errors|start_time)=")
EXEC_ENTRY = re.compile(
    r"\{\s*path=(?P<path>[^ ;}]+)\s*;\s*"
    r"argv\[\]=(?P<argv>.*?)\s+;\s+(?:ignore_errors|start_time)=",
    re.DOTALL,
)
ENVIRONMENT_FILE = re.compile(
    r'(?:"([^"]+)"|(\S+))\s+\(ignore_errors=(?:yes|no)\)'
)
SYSTEMD_TIMESPAN_TOKEN = re.compile(
    r"\s*(?P<value>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>usec|us|µs|msec|ms|seconds?|sec|s|minutes?|min|hours?|hr|h|days?|d|weeks?|w|months?|years?|yr|y)",
    re.IGNORECASE,
)
SYSTEMD_TIMESPAN_SECONDS = {
    "usec": 0.000001,
    "us": 0.000001,
    "µs": 0.000001,
    "msec": 0.001,
    "ms": 0.001,
    "second": 1,
    "seconds": 1,
    "sec": 1,
    "s": 1,
    "minute": 60,
    "minutes": 60,
    "min": 60,
    "hour": 3600,
    "hours": 3600,
    "hr": 3600,
    "h": 3600,
    "day": 86400,
    "days": 86400,
    "d": 86400,
    "week": 604800,
    "weeks": 604800,
    "w": 604800,
    "month": 2629800,
    "months": 2629800,
    "year": 31557600,
    "years": 31557600,
    "yr": 31557600,
    "y": 31557600,
}

RESTIC_FLAGS_WITH_VALUE = {
    "--cache-dir",
    "--cacert",
    "--compression",
    "--http-user-agent",
    "--key-hint",
    "--limit-download",
    "--limit-upload",
    "--option",
    "--pack-size",
    "--password-command",
    "--password-file",
    "--repo",
    "--repository-file",
    "--retry-lock",
    "--stuck-request-timeout",
    "--tls-client-cert",
    "--exclude",
    "--exclude-file",
    "--exclude-if-present",
    "--exclude-larger-than",
    "--files-from",
    "--files-from-raw",
    "--files-from-verbatim",
    "--group-by",
    "--host",
    "--iexclude",
    "--iexclude-file",
    "--parent",
    "--read-concurrency",
    "--stdin-filename",
    "--tag",
    "--time",
}
RESTIC_SHORT_FLAGS = {
    "e": "--exclude",
    "f": "--force",
    "g": "--group-by",
    "h": "--help",
    "H": "--host",
    "n": "--dry-run",
    "o": "--option",
    "p": "--password-file",
    "q": "--quiet",
    "r": "--repo",
    "v": "--verbose",
    "x": "--one-file-system",
}

COMMAND_WRAPPERS = {
    "env": (
        {
            "-a",
            "--argv0",
            "-u",
            "--unset",
            "-C",
            "--chdir",
            "-S",
            "--split-string",
        },
        0,
    ),
    "nice": ({"-n", "--adjustment"}, 0),
    "ionice": (
        {
            "-c",
            "--class",
            "-n",
            "--classdata",
            "-p",
            "--pid",
            "-P",
            "--pgid",
            "-u",
            "--uid",
        },
        0,
    ),
    "chrt": (
        {
            "-T",
            "--sched-runtime",
            "-P",
            "--sched-period",
            "-D",
            "--sched-deadline",
        },
        1,
    ),
    "timeout": ({"-k", "--kill-after", "-s", "--signal"}, 1),
    "flock": (
        {
            "-w",
            "--timeout",
            "--wait",
            "-E",
            "--conflict-exit-code",
            "-c",
            "--command",
            "--start",
            "--length",
        },
        1,
    ),
    "systemd-inhibit": (
        {"--json", "--what", "--who", "--why", "--mode"},
        0,
    ),
}
SHELL_INTERPRETERS = {"ash", "bash", "dash", "ksh", "sh", "zsh"}
SHELL_OPTIONS_WITH_VALUE = {"--init-file", "--rcfile"}


class ConfigError(ValueError):
    pass


class DiscoveryError(RuntimeError):
    pass


class RepositoryUnavailable(RuntimeError):
    pass


PR_SET_PDEATHSIG = 1
LIBC = ctypes.CDLL(None, use_errno=True)


def stop_with_parent(parent: int) -> Callable[[], None]:
    def configure() -> None:
        LIBC.prctl(PR_SET_PDEATHSIG, signal.SIGTERM)
        if os.getppid() != parent:
            os._exit(1)
    return configure


# Children write to files rather than pipes and receive SIGTERM if this
# process dies. When the shell kills a helper, restic then shuts down through
# its own signal handling and releases its repository lock, instead of dying
# on SIGPIPE with the lock still in place.
def spawn(
    command: list[str],
    *,
    env: dict[str, str] | None,
    stdout: IO[bytes],
    stderr: IO[bytes] | int,
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        env=env,
        start_new_session=True,
        preexec_fn=stop_with_parent(os.getpid()),
    )


def signal_group(process: subprocess.Popen[bytes], sig: int) -> None:
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def group_alive(process: subprocess.Popen[bytes]) -> bool:
    process.poll()  # Reap the leader so its zombie does not count.
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


# Waits for every process in the group, not just the leader: a wrapper can
# exit at once while the restic it started is still releasing its lock.
def wait_for_group(process: subprocess.Popen[bytes], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while group_alive(process):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


# One SIGTERM only: restic treats a second signal as "stop cleaning up".
def stop_process_group(process: subprocess.Popen[bytes], grace: float) -> None:
    signal_group(process, signal.SIGTERM)
    if not wait_for_group(process, grace):
        signal_group(process, signal.SIGKILL)
        wait_for_group(process, 5)


def read_output(handle: IO[bytes]) -> str:
    handle.seek(0)
    return handle.read().decode("utf-8", errors="replace")


class Runner:
    def run(
        self,
        command: list[str],
        *,
        timeout: int,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            process = spawn(command, env=env, stdout=stdout, stderr=stderr)
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                stop_process_group(process, 5)
                raise
            return subprocess.CompletedProcess(
                command, process.returncode, read_output(stdout), read_output(stderr)
            )


def utc_now() -> datetime:
    return datetime.now(UTC)


def isoformat(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def iso_from_microseconds(value: Any) -> str | None:
    try:
        micros = int(str(value))
    except (TypeError, ValueError):
        return None
    if micros <= 0:
        return None
    return isoformat(datetime.fromtimestamp(micros / 1_000_000, tz=UTC))


def iso_from_systemd_timestamp(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text or text in {"n/a", "[not set]"}:
        return None
    if text.startswith("@"):
        try:
            return isoformat(datetime.fromtimestamp(float(text[1:]), tz=UTC))
        except (OverflowError, ValueError):
            return None
    return iso_from_microseconds(text)


def systemd_timespan_seconds(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text or text in {"0", "n/a", "[not set]", "infinity", "∞"}:
        return None
    if re.fullmatch(r"\d+", text):
        return int(text) / 1_000_000

    position = 0
    total = 0.0
    matched = False
    for match in SYSTEMD_TIMESPAN_TOKEN.finditer(text):
        if text[position : match.start()].strip():
            return None
        total += float(match.group("value")) * SYSTEMD_TIMESPAN_SECONDS[match.group("unit").lower()]
        position = match.end()
        matched = True
    if not matched or text[position:].strip():
        return None
    return total if total > 0 else None


def iso_from_monotonic_deadline(
    value: Any,
    now: datetime,
    wake_system: bool,
) -> str | None:
    deadline = systemd_timespan_seconds(value)
    if deadline is None:
        return None
    clock = time.CLOCK_MONOTONIC
    if wake_system and hasattr(time, "CLOCK_BOOTTIME"):
        clock = time.CLOCK_BOOTTIME
    try:
        remaining = deadline - time.clock_gettime(clock)
    except (OSError, ValueError):
        return None
    return isoformat(now + timedelta(seconds=max(0.0, remaining)))


def elapsed_seconds(start: str | None, end: str | None) -> float | None:
    started = parse_iso(start)
    finished = parse_iso(end)
    if not started or not finished:
        return None
    return max(0.0, round((finished - started).total_seconds(), 3))


def credential_name(value: str) -> bool:
    lowered = value.lower()
    parts = [part for part in re.split(r"[_-]+", lowered) if part]
    compact = "".join(parts)
    return (
        any(
            part in {
                "password",
                "passwords",
                "passwd",
                "passwds",
                "pass",
                "passphrase",
                "passphrases",
                "credential",
                "credentials",
                "sas",
                "sig",
                "signature",
                "secret",
                "secrets",
                "token",
                "tokens",
                "key",
                "keys",
            }
            for part in parts
        )
        or bool(re.search(r"(?:password|passwd|passphrase|secret|token|key|credential|sas)s?$", compact))
    )


def credential_end(value: str, start: int) -> int:
    opening = QUOTE.match(value, start)
    if not opening:
        match = UNQUOTED_VALUE.match(value, start)
        return match.end() if match else start

    # Each layer of JSON escaping doubles the delimiter width (1, 2, 4...).
    # A literal backslash adds two widths, an embedded quote adds one.
    width = len(opening[0])
    for closing in QUOTE.finditer(value, opening.end()):
        if closing[0][-1] == opening[0][-1] and len(closing[0]) % (2 * width) == width:
            return closing.end()
    return len(value)


# Only a credential's value is consumed, so a credential nested in a URL, a
# quoted message, or JSON under an ordinary key is still found.
def redact_assignments(value: str) -> str:
    parts = []
    position = 0
    while key := ASSIGNMENT_KEY.search(value, position):
        parts.append(value[position:key.end()])
        position = key.end()
        name = key.group("name")
        authorization = AUTHORIZATION.fullmatch(name)
        if not authorization and not credential_name(name):
            continue
        # A scheme and its token form one credential, also under keys like
        # X-Auth-Token. Hiding just "Bearer" would leave the token visible.
        scheme = AUTH_SCHEME.match(value, position)
        if scheme and (authorization or scheme[1].lower() in AUTHORIZATION_SCHEMES):
            if scheme[1].lower() in AUTHORIZATION_SCHEMES:
                parts.append(scheme[0])
            position = scheme.end()
        position = credential_end(value, position)
        parts.append("[redacted]")
    parts.append(value[position:])
    return "".join(parts)


def redact_userinfo(match: re.Match[str]) -> str:
    # A password like 12/sec@ret looks like a port and a path. Prefer hiding
    # an ambiguous path over exposing any of the password.
    _, separator, host = match[0].rpartition("@")
    return match[1] + "[redacted]@" + host if separator else match[0]


def redact_bearer(match: re.Match[str]) -> str:
    return match.group("scheme") + " [redacted]"


def sanitize(text: Any, limit: int = 360) -> str:
    value = " ".join(str(text or "").split())
    value = URI_USERINFO.sub(redact_userinfo, value)
    value = URI_INVALID_PORT.sub(r"\1[redacted]\2[redacted]", value)
    value = redact_assignments(value)
    value = BEARER_TOKEN.sub(redact_bearer, value)
    if len(value) > limit:
        return value[: limit - 3] + "..."
    return value


def restic_error(returncode: int, output: str) -> str:
    if returncode in RESTIC_EXIT_ERRORS:
        return RESTIC_EXIT_ERRORS[returncode]
    for line in reversed(output.split("\n")):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and entry.get("message_type") == "exit_error":
            return sanitize(entry.get("message"))
    return sanitize(output) or f"Restic exited with status {returncode}"


def expanded_path(value: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(value))).resolve()


def number(
    value: Any,
    fallback: float,
    minimum: float,
    maximum: float,
    context: str,
) -> float:
    if value is None:
        return fallback
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{context} must be a number")
    if result < minimum or result > maximum:
        raise ConfigError(f"{context} must be between {minimum:g} and {maximum:g}")
    return result


def require_string(source: dict[str, Any], key: str, context: str) -> str:
    value = source.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{context}.{key} must be a non-empty string")
    return value.strip()


def optional_string(source: dict[str, Any], key: str, context: str) -> str:
    value = source.get(key, "")
    if not isinstance(value, str):
        raise ConfigError(f"{context}.{key} must be a string")
    return value.strip()


def optional_unit(source: dict[str, Any], key: str, suffix: str, context: str) -> str | None:
    value = source.get(key)
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not UNIT_PATTERN.fullmatch(value) or not value.endswith(suffix):
        raise ConfigError(f"{context}.{key} must be a {suffix} unit name")
    return value


def normalize_job(raw: Any, index: int) -> dict[str, Any]:
    context = f"jobs[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{context} must be an object")

    job_id = require_string(raw, "id", context)
    if not ID_PATTERN.fullmatch(job_id):
        raise ConfigError(f"{context}.id must use lowercase letters, digits, dots, dashes, or underscores")

    service = require_string(raw, "service", context)
    timer = require_string(raw, "timer", context)
    if not UNIT_PATTERN.fullmatch(service) or not service.endswith(".service"):
        raise ConfigError(f"{context}.service must be a .service unit name")
    if not UNIT_PATTERN.fullmatch(timer) or not timer.endswith(".timer"):
        raise ConfigError(f"{context}.timer must be a .timer unit name")

    restic = raw.get("restic", "restic")
    if not isinstance(restic, str) or not restic.strip():
        raise ConfigError(f"{context}.restic must be a command name or path")

    tag = raw.get("tag", "")
    if not isinstance(tag, str):
        raise ConfigError(f"{context}.tag must be a string")

    repository_file = optional_string(raw, "repositoryFile", context)
    repository = optional_string(raw, "repository", context)
    if not repository_file and not repository:
        raise ConfigError(f"{context} must set repositoryFile or repository")
    if repository_file and repository:
        raise ConfigError(f"{context} must set only one of repositoryFile and repository")
    password_file = optional_string(raw, "passwordFile", context)
    password_command = optional_string(raw, "passwordCommand", context)
    if not password_file and not password_command:
        raise ConfigError(f"{context} must set passwordFile or passwordCommand")
    if password_file and password_command:
        raise ConfigError(f"{context} must set only one of passwordFile and passwordCommand")

    return {
        "id": job_id,
        "name": str(raw.get("name") or job_id).strip(),
        "service": service,
        "timer": timer,
        "repositoryFile": str(expanded_path(repository_file)) if repository_file else "",
        "repository": repository,
        "passwordFile": str(expanded_path(password_file)) if password_file else "",
        "passwordCommand": password_command,
        "restic": restic.strip(),
        "tag": tag.strip(),
        "maxRunAgeHours": number(
            raw.get("maxRunAgeHours"), 36, 1, 8760, f"{context}.maxRunAgeHours"
        ),
        "maxRunAgeExplicit": "maxRunAgeHours" in raw,
        "checkService": optional_unit(raw, "checkService", ".service", context),
        "checkTimer": optional_unit(raw, "checkTimer", ".timer", context),
        "checkMaxAgeHours": number(
            raw.get("checkMaxAgeHours"), 720, 1, 8760, f"{context}.checkMaxAgeHours"
        ),
    }


def load_config(path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ConfigError(f"Jobs file not found: {path}") from error
    except OSError as error:
        raise ConfigError(f"Jobs file is not readable: {path}: {sanitize(error)}") from error
    except UnicodeDecodeError as error:
        raise ConfigError(f"Jobs file is not valid UTF-8: {path}") from error
    except json.JSONDecodeError as error:
        raise ConfigError(f"Jobs file is not valid JSON: line {error.lineno}, column {error.colno}") from error

    if not isinstance(raw, dict):
        raise ConfigError("Jobs file must contain a JSON object")
    if raw.get("schemaVersion") != CONFIG_SCHEMA_VERSION:
        raise ConfigError(f"Jobs file schemaVersion must be {CONFIG_SCHEMA_VERSION}")
    jobs = raw.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise ConfigError("Jobs file must contain at least one job")

    normalized = [normalize_job(job, index) for index, job in enumerate(jobs)]
    ids = [job["id"] for job in normalized]
    if len(ids) != len(set(ids)):
        raise ConfigError("Job ids must be unique")
    services = [job["service"] for job in normalized]
    if len(services) != len(set(services)):
        raise ConfigError("Job services must be unique")
    return normalized


def shell_token(raw: str) -> str | None:
    try:
        tokens = shlex.split(raw, comments=True, posix=True)
    except ValueError:
        return None
    return tokens[0] if len(tokens) == 1 else None


# None marks a declared value that cannot be resolved without executing code.
Variables = dict[str, str | None]


def expand_static_value(raw: str, variables: Variables) -> str | None:
    value = shell_token(raw)
    if value is None or "$(" in value or "`" in value:
        return None

    for _ in range(16):
        match = SHELL_PARAMETER.search(value)
        if not match:
            break
        expression = match.group(1)
        name, separator, fallback = expression.partition(":-")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            return None
        replacement = variables.get(name, "")
        if replacement is None:
            return None
        if separator and not replacement:
            replacement = fallback
        elif not separator and name not in variables:
            return None
        value = value[: match.start()] + replacement + value[match.end() :]
    if "${" in value:
        return None

    unresolved = False

    def replace_variable(match: re.Match[str]) -> str:
        nonlocal unresolved
        name = match.group(1)
        replacement = variables.get(name)
        if replacement is None:
            unresolved = True
            return match.group(0)
        return replacement

    value = SHELL_VARIABLE.sub(replace_variable, value)
    if unresolved or "$" in value:
        return None
    return os.path.expanduser(value.replace("%h", str(Path.home())))


def static_variables() -> dict[str, str]:
    variables = dict(os.environ)
    variables.setdefault("HOME", str(Path.home()))
    variables.setdefault("XDG_CONFIG_HOME", str(Path.home() / ".config"))
    return variables


ENVIRONMENT_FILE_ESCAPES = "\\\"$`"


def parse_environment_file(text: str, variables: Variables) -> None:
    # systemd's rules rather than the shell's: no variable expansion, quotes
    # only open at the start of a value, a backslash escapes the next
    # character and joins lines, an unquoted value runs to the end of the
    # line, and a line whose key is not a plain name (export KEY=...) is
    # ignored.
    state = "pre_key"
    key: list[str] = []
    value: list[str] = []
    trailing: int | None = None

    def push() -> None:
        nonlocal trailing
        name = "".join(key).rstrip(" \t\r\n")
        content = "".join(value if trailing is None else value[:trailing])
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            variables[name] = content
        key.clear()
        value.clear()
        trailing = None

    for character in text:
        newline = character in "\r\n"
        if state == "pre_key":
            if character in "#;":
                state = "comment"
            elif character not in " \t\r\n":
                key.append(character)
                state = "key"
        elif state == "key":
            if newline:
                key.clear()
                state = "pre_key"
            elif character == "=":
                state = "pre_value"
            else:
                key.append(character)
        elif state == "pre_value":
            if newline:
                push()
                state = "pre_key"
            elif character == "'":
                state = "single_quote"
            elif character == '"':
                state = "double_quote"
            elif character == "\\":
                state = "value_escape"
            elif character not in " \t":
                value.append(character)
                state = "value"
        elif state == "value":
            if newline:
                push()
                state = "pre_key"
            elif character == "\\":
                state = "value_escape"
                trailing = None
            else:
                if character not in " \t":
                    trailing = None
                elif trailing is None:
                    trailing = len(value)
                value.append(character)
        elif state == "value_escape":
            if not newline:
                value.append(character)
                trailing = None
            state = "value"
        elif state == "single_quote":
            if character == "'":
                state = "pre_value"
            else:
                value.append(character)
        elif state == "double_quote":
            if character == '"':
                state = "pre_value"
            elif character == "\\":
                state = "double_quote_escape"
            else:
                value.append(character)
        elif state == "double_quote_escape":
            if character in ENVIRONMENT_FILE_ESCAPES:
                value.append(character)
            elif character != "\n":
                value.extend(("\\", character))
            state = "double_quote"
        elif state == "comment":
            if character == "\\":
                state = "comment_escape"
            elif newline:
                state = "pre_key"
        elif state == "comment_escape":
            state = "pre_key" if newline else "comment"
    if state not in {"pre_key", "key", "comment", "comment_escape"}:
        push()


def parse_environment(value: str, variables: Variables) -> None:
    try:
        entries = shlex.split(value, comments=False, posix=True)
    except ValueError:
        return
    for entry in entries:
        key, separator, raw = entry.partition("=")
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        variables[key] = expand_static_value(shlex.quote(raw), variables)


def read_static_text(path: Path) -> str:
    try:
        if not path.is_file() or path.stat().st_size > 1_048_576:
            return ""
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    return "" if "\0" in text else text


def environment_file_paths(value: str, variables: Variables) -> list[Path]:
    paths: list[Path] = []
    for match in ENVIRONMENT_FILE.finditer(value):
        raw = match.group(1) or match.group(2) or ""
        expanded = expand_static_value(shlex.quote(raw.lstrip("-")), variables)
        if expanded:
            paths.append(expanded_path(expanded))
    return paths


def exec_entries(value: str) -> list[tuple[str, str]]:
    entries = [
        (match.group("path"), match.group("argv"))
        for match in EXEC_ENTRY.finditer(value)
    ]
    if entries:
        return entries

    path_match = EXEC_PATH.search(value)
    argv_match = EXEC_ARGV.search(value)
    return [
        (
            path_match.group(1) if path_match else "",
            argv_match.group(1) if argv_match else value,
        )
    ]


def read_wrapper_script(path: Path) -> str:
    try:
        with path.open("rb") as candidate:
            if candidate.read(2) != b"#!":
                return ""
    except OSError as error:
        raise DiscoveryError(f"Could not inspect executable {path}: {sanitize(error)}") from error
    text = read_static_text(path)
    if not text:
        raise DiscoveryError(f"Could not read wrapper script {path}")
    return text


def wrapper_scripts(tokens: list[str]) -> dict[str, str]:
    candidates = [(tokens[0], False)]
    index = command_index(tokens)
    if index is not None:
        candidates.append((tokens[index], False))
        operand = shell_operand(tokens, index)
        if operand and operand[0] == "script":
            candidates.append((tokens[operand[1]], False))
        elif operand:
            # A shell command can run its wrapper after setup or guard commands,
            # and a guard may skip a command whose file does not exist.
            for nested in shell_commands(tokens[operand[1]]):
                nested_index = command_index(nested)
                if nested_index is not None:
                    script = shell_operand(nested, nested_index)
                    if script and script[0] == "script":
                        nested_index = script[1]
                    candidates.append((nested[nested_index], True))

    scripts = {}
    seen: set[Path] = set()
    for raw, optional in candidates:
        if not raw.startswith("/"):
            continue
        path = Path(raw)
        if path in seen or path.name == "restic" or (optional and not path.exists()):
            continue
        seen.add(path)
        if text := read_wrapper_script(path):
            scripts[raw] = text
    return scripts


# A script's lines without the here-documents it passes to other commands. That
# text can look like assignments or an unfinished "if".
def script_lines(text: str) -> Iterator[str]:
    lines = text.replace("\\\n", " ").split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        yield line
        # A shell runs its here-document as commands.
        words = re.split(r"[\s;&|()\"'`]+", line)
        if any(Path(word).name in SHELL_INTERPRETERS for word in words):
            continue
        for document in HERE_DOCUMENT.finditer(line):
            if re.search(r"(?:^|\s)#", line[: document.start()]):
                break
            for end in range(index, len(lines)):
                last = lines[end].lstrip("\t") if document.group(1) else lines[end]
                if last == document.group(2):
                    index = end + 1
                    break


# The quote a line leaves open for the next one, if any.
def open_quote(line: str) -> str:
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split = True
    try:
        list(lexer)
    except ValueError:
        return lexer.state if lexer.state in {"'", '"'} else ""
    return ""


# Each command's operator, its words, and the commands substituted into them.
def shell_command_segments(text: str) -> list[tuple[str, list[str], list[str]]]:
    segments: list[tuple[str, list[str], list[str]]] = []
    for line in text.replace("\\\n", " ").split("\n"):
        # Hold each substitution as one part of a word. Otherwise its
        # parentheses split off later arguments such as --dry-run.
        held: list[str] = []

        def hold(match: re.Match[str]) -> str:
            held.append(match.group(0))
            return f"\0{len(held) - 1}\0"

        def restore(value: str) -> str:
            while HELD_SUBSTITUTION.search(value):
                value = HELD_SUBSTITUTION.sub(lambda match: held[int(match.group(1))], value)
            return value

        for _ in range(16):
            line, replaced = SHELL_SUBSTITUTION.subn(hold, line)
            if not replaced:
                break
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        lexer.commenters = "#"
        try:
            tokens = list(lexer)
        except ValueError:
            continue

        commands: list[tuple[str, list[str]]] = []
        segment: list[str] = []
        operator = ""
        for token in tokens:
            if token and all(character in ";&|()" for character in token):
                if segment:
                    commands.append((operator, segment))
                    segment = []
                operator = token
            else:
                segment.append(token)
        if segment:
            commands.append((operator, segment))
        for operator, words in commands:
            # Without its $ or backticks, a substitution is an ordinary command.
            substituted = [
                restore(held[int(number)])[1:].removesuffix("`")
                for number in HELD_SUBSTITUTION.findall(" ".join(words))
            ]
            segments.append((operator, [restore(word) for word in words], substituted))
    return segments


def shell_commands(text: str) -> Iterator[list[str]]:
    for _, tokens, substituted in shell_command_segments(text):
        yield tokens
        for command in substituted:
            yield from shell_commands(command)


def option_end(
    tokens: list[str], index: int, options_with_values: set[str]
) -> int:
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if token == "-" or not token.startswith("-"):
            break
        option = token.split("=", 1)[0]
        index += 1
        if option in options_with_values and "=" not in token:
            index += 1
    return index


def command_index(tokens: list[str]) -> int | None:
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if SHELL_ASSIGNMENT.match(token):
            index += 1
            continue
        if token in {"!", "command", "do", "elif", "else", "exec", "if", "then", "time", "until", "while"}:
            index += 1
            continue

        wrapper = COMMAND_WRAPPERS.get(Path(token).name)
        if wrapper is None:
            break
        options_with_values, positional_arguments = wrapper
        index = option_end(tokens, index + 1, options_with_values)
        if Path(token).name == "env":
            while index < len(tokens) and SHELL_ASSIGNMENT.match(tokens[index]):
                index += 1
        else:
            index += positional_arguments
        if index < len(tokens) and tokens[index] == "--":
            index += 1
    return index if index < len(tokens) else None


def restic_command_token(value: str) -> bool:
    return Path(value).name == "restic" or bool(
        re.fullmatch(r"\$(?:RESTIC|\{RESTIC\})", value)
    )


# The index of the shell's command string (-c) or script path.
def shell_operand(tokens: list[str], index: int | None) -> tuple[str, int] | None:
    if index is None or Path(tokens[index]).name not in SHELL_INTERPRETERS:
        return None
    index += 1

    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return ("script", index + 1) if index + 1 < len(tokens) else None
        if token.startswith("--"):
            option = token.split("=", 1)[0]
            index += 1
            if option in SHELL_OPTIONS_WITH_VALUE and "=" not in token:
                index += 1
            continue
        if token[:1] in "-+" and token not in {"-", "+"}:
            # Each o or O in a cluster like -euo takes the next argument.
            index += 1 + sum(character in "oO" for character in token[1:])
            if token[0] == "-" and "c" in token[1:]:
                return "command", index
            continue
        return ("script", index)
    return None


# Assignments in effect, executable and flags for a backup that writes snapshots.
BackupInvocation = tuple[list[str], str, dict[str, str]]


def snapshot_backup(tokens: list[str], index: int) -> BackupInvocation | None:
    args = iter(tokens[index + 1:])
    backup = False
    flags: dict[str, str] = {}
    for token in args:
        if token == "--":
            backup = backup or next(args, None) == "backup"
            break
        if not token.startswith("-") or token == "-":
            if not backup and token != "backup":
                return None
            backup = True
            continue

        if token.startswith("--"):
            flag, separator, value = token.partition("=")
            if not separator:
                value = next(args, "") if flag in RESTIC_FLAGS_WITH_VALUE else "true"
        else:
            # A value-taking flag ends a cluster: -qr/path is -q -r /path.
            for offset, letter in enumerate(token[1:], 2):
                flag = RESTIC_SHORT_FLAGS.get(letter)
                if not flag:
                    return None
                rest = token[offset:]
                if rest.startswith("=") or flag in RESTIC_FLAGS_WITH_VALUE:
                    value = rest.removeprefix("=") if rest else next(args, "")
                    break
                flags[flag] = "true"
            else:
                continue
        # Backup adds every tag. One comma-separated filter requires all of
        # them when listing snapshots, whereas repeated filters mean "or".
        if flag == "--tag" and flags.get(flag):
            value = flags[flag] + "," + value
        flags[flag] = value

    if not backup or any(
        flags.get(flag, "").lower() in {"true", "t", "1"}
        for flag in ("--dry-run", "--help", "--version")
    ):
        return None
    return leading_assignments(tokens, index), tokens[index], flags


def leading_assignments(tokens: list[str], index: int) -> list[str]:
    return [token for token in tokens[:index] if SHELL_ASSIGNMENT.match(token)]


def backup_segment(
    tokens: list[str], scripts: dict[str, str], allow_shell: bool,
    functions: dict[str, BackupInvocation] | None = None,
) -> BackupInvocation | None:
    index = command_index(tokens)
    if index is None:
        return None
    if restic_command_token(tokens[index]):
        return snapshot_backup(tokens, index)
    operand = shell_operand(tokens, index)
    if functions and tokens[index] in functions:
        found = functions[tokens[index]]
    elif allow_shell and operand and operand[0] == "command" and operand[1] < len(tokens):
        found = script_backup(tokens[operand[1]], scripts, allow_shell=False)
    else:
        path = tokens[operand[1]] if operand and operand[0] == "script" else tokens[index]
        if path not in scripts:
            return None
        # Only the calling shell's environment reaches a wrapper. Assignments
        # in a separate setup script do not carry over to the next script.
        found = script_backup(scripts[path])
    if not found:
        return None
    assignments, executable, flags = found
    return leading_assignments(tokens, index) + assignments, executable, flags


SHELL_DECLARATIONS = {"declare", "export", "local", "readonly", "typeset"}


def shell_assignments(tokens: list[str]) -> list[str]:
    if tokens[0] == "unset":
        # An explicitly cleared source must not fall back to the session.
        return [name + "=" for name in tokens[1:] if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)]
    if tokens[0] in SHELL_DECLARATIONS:
        return [token for token in tokens[1:] if SHELL_ASSIGNMENT.match(token)]
    return tokens if all(SHELL_ASSIGNMENT.match(token) for token in tokens) else []


def script_backup(
    text: str, scripts: dict[str, str] | None = None, *, allow_shell: bool = True,
    caller_functions: dict[str, BackupInvocation] | None = None,
) -> BackupInvocation | None:
    # Walk the same commands for both assignments and the backup. A line can
    # contain several commands, and a quoted value can contain a semicolon.
    assignments: list[str] = []
    functions = dict(caller_functions or {})
    setup: dict[str, list[str]] = {}
    function = ""
    depth = 0
    branches = 0
    quote = ""
    branches_before_quote = 0
    local: list[str] = []
    for line in script_lines(text):
        # Quoted text over several lines, such as an awk program, can hold an
        # "if" that no "fi" closes. It ends with the quote.
        quoted, quote = quote, open_quote(quote + line)
        if quoted and not quote:
            branches = min(branches, branches_before_quote)
        elif quote and not quoted:
            branches_before_quote = branches
        if header := FUNCTION_HEADER.match(line):
            function = header.group(1) or header.group(2)
            setup[function] = []
            depth = 0
            local = []
            line = line[header.end():]
        simple_assignment = False
        for operator, tokens, substituted in shell_command_segments(line):
            while tokens and tokens[0] in {"then", "else", "do", "{", "}"}:
                prefix = tokens.pop(0)
                if function and prefix == "{":
                    depth += 1
                elif function and prefix == "}":
                    depth -= 1
                    if depth <= 0:
                        function = ""
            if not tokens:
                continue
            if tokens[0] in {"if", "for", "while", "until", "case"}:
                branches += 1
            elif tokens[0] in {"fi", "done", "esac"}:
                branches = max(0, branches - 1)
            conditional = branches or operator == "||" or (operator == "&&" and not simple_assignment)
            # Setting variables succeeds, so a command chained to it with && runs.
            changes = shell_assignments(tokens)
            simple_assignment = not conditional and (bool(changes) or tokens[0] in SHELL_DECLARATIONS)
            found = backup_segment(tokens, scripts or {}, allow_shell, functions)
            # A script may capture the output, as in log=$(restic backup /home).
            for command in substituted:
                found = found or script_backup(
                    command, scripts, allow_shell=allow_shell, caller_functions=functions
                )
            if found:
                inline, executable, flags = found
                if function:
                    functions.setdefault(function, (local + inline, executable, flags))
                    continue
                return assignments + inline, executable, flags
            if tokens[0] in setup and tokens[0] not in functions:
                # A setup function changes the caller's environment at its call
                # site. Its local variables stay inside the function.
                changes = setup[tokens[0]]
            if changes:
                # We cannot know which branch ran. Invalidate only the names it
                # can change, so an unrelated conditional doesn't hide the job.
                if conditional:
                    changes = [entry.partition("=")[0] + "=$?" for entry in changes]
                if function:
                    local.extend(changes)
                    if tokens[0] not in {"local", "declare", "typeset"} or "-g" in tokens:
                        setup[function].extend(changes)
                else:
                    assignments.extend(changes)
    # A call inside more complex shell control flow may not be recognizable.
    if functions and caller_functions is None:
        inline, executable, flags = next(iter(functions.values()))
        return assignments + inline, executable, flags
    return None


def exec_backup(path: str, argv: str) -> BackupInvocation | None:
    # systemctl joins argv without quoting the operand of sh -c. Stop lexing
    # at that option, before comments or quotes in its body can affect argv.
    lexer = shlex.shlex(argv, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens: list[str] = []
    try:
        for token in lexer:
            tokens.append(path if not tokens and path else token)
            if token.startswith("-") and "c" in token:
                operand = shell_operand(tokens, command_index(tokens))
                if operand and operand[0] == "command":
                    while len(tokens) < operand[1]:
                        tokens.append(next(lexer))
                    body = lexer.instream.read().lstrip()
                    tokens.append(shell_token(body) or body)
                    break
    except (ValueError, StopIteration):
        return None
    if not tokens:
        return None
    return backup_segment(tokens, wrapper_scripts(tokens), True)


def discovered_name(description: str, service: str) -> str:
    match = re.search(r"\brestic\s+backup\s+of\s+(.+?)(?:\s+to\b|$)", description, re.IGNORECASE)
    if match:
        value = match.group(1).strip()
        return value[:1].upper() + value[1:]

    stem = service.removesuffix(".service")
    words = [word for word in re.split(r"[-_.]+", stem) if word.lower() not in {"restic", "backup"}]
    return " ".join(word[:1].upper() + word[1:] for word in words) or "Restic backup"


def slug(value: str) -> str:
    result = re.sub(r"[^a-z0-9._-]+", "-", value.lower()).strip("-._")
    return result or "restic-backup"


def discovered_id(service: str) -> str:
    stem = service.removesuffix(".service")
    base = slug(stem)
    if stem == base:
        return base
    digest = hashlib.sha256(service.encode()).hexdigest()[:8]
    return f"{base}-{digest}"


def parse_properties(output: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in output.split("\n"):
        key, separator, value = line.partition("=")
        if separator:
            if key in {"ExecStart", "EnvironmentFiles", "TimersCalendar", "TimersMonotonic"} and key in result:
                result[key] += "\n" + value
            else:
                result[key] = value
    return result


def show_units(
    units: list[str],
    properties: list[str],
    runner: Runner,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    command = ["systemctl", "--user", "--timestamp=unix", "show", "--no-pager"]
    for prop in properties:
        command.extend(["--property", prop])
    command.extend(["--", *units])
    return runner.run(command, timeout=timeout)


def systemd_show(
    unit: str, properties: list[str], runner: Runner, timeout: int
) -> dict[str, Any]:
    try:
        result = show_units([unit], properties, runner, timeout)
    except subprocess.TimeoutExpired:
        return {"available": False, "error": "The systemd user manager did not respond in time"}
    except OSError as error:
        return {"available": False, "error": sanitize(error)}
    if result.returncode != 0:
        return {"available": False, "error": sanitize(result.stderr or result.stdout)}
    return {"available": True, "properties": parse_properties(result.stdout)}


def discovery_properties(
    units: list[str], properties: list[str], runner: Runner, timeout: int
) -> dict[str, dict[str, str]]:
    records: dict[str, dict[str, str]] = {}
    try:
        if len(units) > 1:
            result = show_units(units, ["Id", "Names", *properties], runner, timeout)
            # Even a failed batch can return complete records for other units.
            for block in result.stdout.split("\n\n"):
                record = parse_properties(block)
                if "Id" in record:
                    records[record["Id"]] = record
                    for alias in record.get("Names", "").split():
                        records[alias] = record
        for unit in units:
            if unit not in records:
                result = show_units([unit], properties, runner, timeout)
                if result.returncode == 0:
                    records[unit] = parse_properties(result.stdout)
    except (OSError, subprocess.TimeoutExpired):
        # A missing client or hung manager cannot be fixed by retrying N times.
        pass
    return records


def list_user_timers(runner: Runner, timeout: int) -> list[str]:
    timers: set[str] = set()
    for arguments in (["list-unit-files"], ["list-units", "--all", "--plain"]):
        command = [
            "systemctl",
            "--user",
            *arguments,
            "--type=timer",
            "--no-legend",
            "--no-pager",
        ]
        try:
            result = runner.run(command, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise DiscoveryError("Could not list user timers: the systemd user manager did not respond in time") from error
        except OSError as error:
            raise DiscoveryError(f"Could not list user timers: {sanitize(error)}") from error
        if result.returncode != 0:
            raise DiscoveryError(
                "Could not list user timers: " + sanitize(result.stderr or result.stdout)
            )
        timers.update(
            line.split()[0]
            for line in result.stdout.split("\n")
            if line.split() and UNIT_PATTERN.fullmatch(line.split()[0]) and line.split()[0].endswith(".timer")
            and not line.split()[0].endswith("@.timer")
        )
    return sorted(timers)


def timer_services(timer: str, properties: dict[str, str]) -> list[str]:
    services = [
        unit
        for unit in properties.get("Triggers", "").split()
        if UNIT_PATTERN.fullmatch(unit) and unit.endswith(".service")
    ]
    if services:
        return services
    return [timer.removesuffix(".timer") + ".service"]


def discovered_source(
    flags: dict[str, str],
    variables: Variables,
    file_flag: str,
    other_flag: str,
    file_variable: str,
    other_variable: str,
) -> tuple[str, str]:
    # Flags on the restic command beat the unit's environment, and the
    # session's own RESTIC_* variables apply only to a job that declares
    # neither. Within each, the file wins over its alternative.
    if file_flag in flags:
        return expand_static_value(shlex.quote(flags[file_flag]), variables) or "", ""
    if other_flag in flags:
        return "", expand_static_value(shlex.quote(flags[other_flag]), variables) or ""
    # Even an empty or dynamic assignment supersedes the session value.
    scope = variables if file_variable in variables or other_variable in variables else os.environ
    file = scope.get(file_variable, "")
    if file != "":
        return file or "", ""
    return "", scope.get(other_variable) or ""


def discovered_job(
    service: str,
    timer: str,
    properties: dict[str, str],
) -> dict[str, Any] | None:
    description = properties.get("Description", "")
    exec_text = properties.get("ExecStart", "")
    entries = exec_entries(exec_text)
    invocation = next((found for path, argv in entries if (found := exec_backup(path, argv))), None)
    if invocation is None:
        return None
    assignments, command, flags = invocation

    variables: Variables = {
        name: value for name, value in static_variables().items() if name not in RESTIC_SOURCE_VARIABLES
    }
    parse_environment(properties.get("Environment", ""), variables)
    environment_files = environment_file_paths(properties.get("EnvironmentFiles", ""), variables)
    for path in environment_files:
        parse_environment_file(read_static_text(path), variables)
    parse_environment(shlex.join(assignments), variables)

    repository, repository_location = discovered_source(
        flags, variables, "--repository-file", "--repo",
        "RESTIC_REPOSITORY_FILE", "RESTIC_REPOSITORY",
    )
    password, password_command = discovered_source(
        flags, variables, "--password-file", "--password-command",
        "RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND",
    )
    tag = expand_static_value(shlex.quote(flags.get("--tag", "")), variables)

    # The restic the backup command names, or the one systemd resolved for a
    # bare name in ExecStart.
    executable = expand_static_value(shlex.quote(command), variables) or ""
    if "/" not in executable:
        executable = next(
            (path for path, _ in entries if Path(path).name == "restic"), ""
        ) or executable or "restic"

    name = discovered_name(description, service)
    missing = []
    if not repository and not repository_location:
        missing.append("RESTIC_REPOSITORY_FILE or RESTIC_REPOSITORY")
    if not password and not password_command:
        missing.append("RESTIC_PASSWORD_FILE or RESTIC_PASSWORD_COMMAND")
    if tag is None:
        missing.append("all backup tags")
    discovery_error = ""
    if missing:
        discovery_error = "Automatic discovery could not find " + " and ".join(missing)

    return {
        "id": discovered_id(service),
        "name": name,
        "service": service,
        "timer": timer,
        "repositoryFile": str(expanded_path(repository)) if repository else "",
        "repository": repository_location,
        "passwordFile": str(expanded_path(password)) if password else "",
        "passwordCommand": password_command,
        "restic": executable,
        "tag": tag or "",
        "maxRunAgeHours": 36,
        "maxRunAgeExplicit": False,
        "checkService": None,
        "checkTimer": None,
        "checkMaxAgeHours": 720,
        "source": "systemd",
        "discoveryError": discovery_error,
    }


def discover_jobs(runner: Runner, timeout: int) -> tuple[list[dict[str, Any]], dict[str, str | None]]:
    jobs: list[dict[str, Any]] = []
    # A known load state belongs on the job card. Only an inspection failure
    # (None) leaves us unable to verify discovery.
    unavailable: dict[str, str | None] = {}
    timers = list_user_timers(runner, timeout)
    timer_props = discovery_properties(timers, ["LoadState", "Triggers"], runner, timeout)
    services: dict[str, str] = {}
    for timer in timers:
        props = timer_props.get(timer)
        if props is None:
            unavailable[timer] = None
            continue
        # Masking removes Triggers. A same-named backup service is still
        # discoverable on first use, and a custom trigger may be cached.
        if props.get("LoadState", "loaded") != "loaded":
            unavailable[timer] = props["LoadState"]
        for service in timer_services(timer, props):
            services.setdefault(service, timer)

    service_props = discovery_properties(
        list(services), ["LoadState", "Description", "ExecStart", "Environment", "EnvironmentFiles"],
        runner, timeout,
    )
    for service, timer in services.items():
        props = service_props.get(service)
        # systemctl show succeeds even for a masked or missing unit. Keep a
        # known job so the health check can report its actual load state.
        if props is None or props.get("LoadState", "loaded") != "loaded":
            unavailable[service] = props["LoadState"] if props else None
            continue
        try:
            job = discovered_job(service, timer, props)
        except DiscoveryError:
            unavailable[service] = None
            continue
        if job:
            jobs.append(job)
            unavailable.pop(timer, None)
    return jobs, unavailable


def merge_jobs(
    discovered_jobs: list[dict[str, Any]],
    configured_jobs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    configured_services = {job["service"] for job in configured_jobs}
    merged = [dict(job, source="config") for job in configured_jobs]
    used_ids = {job["id"] for job in configured_jobs}
    for discovered in discovered_jobs:
        if discovered["service"] in configured_services:
            continue
        job = dict(discovered)
        if job["id"] in used_ids:
            base = job["id"]
            digest = hashlib.sha256(job["service"].encode()).hexdigest()[:8]
            job["id"] = f"{base}-{digest}"
            suffix = 2
            while job["id"] in used_ids:
                job["id"] = f"{base}-{digest}-{suffix}"
                suffix += 1
        merged.append(job)
        used_ids.add(job["id"])
    return merged


def service_state(unit: str, runner: Runner, timeout: int) -> dict[str, Any]:
    shown = systemd_show(
        unit,
        [
            "LoadState",
            "Type",
            "ActiveState",
            "SubState",
            "Result",
            "ExecMainCode",
            "ExecMainStatus",
            "ExecMainStartTimestamp",
            "ExecMainExitTimestamp",
            "StateChangeTimestamp",
            "InvocationID",
            "SuccessExitStatus",
        ],
        runner,
        timeout,
    )
    if not shown["available"]:
        return {
            "unit": unit,
            "available": False,
            "active": False,
            "error": shown.get("error", "systemd user manager unavailable"),
        }

    props = shown["properties"]
    active_state = props.get("ActiveState", "unknown")
    try:
        exit_status = int(props.get("ExecMainStatus", "0") or 0)
    except (TypeError, ValueError):
        exit_status = 0
    return {
        "unit": unit,
        "available": True,
        "loadState": props.get("LoadState", "unknown"),
        "type": props.get("Type", ""),
        "activeState": active_state,
        "subState": props.get("SubState", "unknown"),
        "result": props.get("Result", ""),
        "exitCode": props.get("ExecMainCode", ""),
        "exitStatus": exit_status,
        "startedAt": iso_from_systemd_timestamp(props.get("ExecMainStartTimestamp")),
        "finishedAt": iso_from_systemd_timestamp(props.get("ExecMainExitTimestamp")),
        "stateChangedAt": iso_from_systemd_timestamp(props.get("StateChangeTimestamp")),
        "invocationId": props.get("InvocationID", ""),
        "successExitStatuses": [int(value) for value in props.get("SuccessExitStatus", "").split() if value.isdigit()],
        # With RemainAfterExit=yes a finished run leaves the unit active, which
        # no timer or start request can run again until it is stopped.
        "active": active_state in {"active", "activating", "reloading"} and props.get("SubState") != "exited",
        "remainsActive": active_state == "active" and props.get("SubState") == "exited",
    }


def timer_state(
    unit: str,
    runner: Runner,
    timeout: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    shown = systemd_show(
        unit,
        [
            "LoadState",
            "ActiveState",
            "SubState",
            "UnitFileState",
            "LastTriggerUSec",
            "NextElapseUSecMonotonic",
            "NextElapseUSecRealtime",
            "Persistent",
            "WakeSystem",
            "TimersCalendar",
            "TimersMonotonic",
            "RandomizedDelayUSec",
        ],
        runner,
        timeout,
    )
    if not shown["available"]:
        return {
            "unit": unit,
            "available": False,
            "error": shown.get("error", "systemd user manager unavailable"),
        }

    props = shown["properties"]
    wake_system = props.get("WakeSystem", "").lower() == "yes"
    next_run = iso_from_systemd_timestamp(props.get("NextElapseUSecRealtime"))
    if not next_run:
        next_run = iso_from_monotonic_deadline(
            props.get("NextElapseUSecMonotonic"), now or utc_now(), wake_system
        )
    return {
        "unit": unit,
        "available": True,
        "loadState": props.get("LoadState", "unknown"),
        "activeState": props.get("ActiveState", "unknown"),
        "subState": props.get("SubState", "unknown"),
        "unitFileState": props.get("UnitFileState", "unknown"),
        "lastTriggerAt": iso_from_systemd_timestamp(props.get("LastTriggerUSec")),
        "nextRunAt": next_run,
        "persistent": props.get("Persistent", "").lower() == "yes",
        "wakeSystem": wake_system,
        "calendar": re.findall(r"OnCalendar=(.*?)\s+;\s+next_elapse=", props.get("TimersCalendar", "")),
        "intervalsSec": [
            seconds
            for value in re.findall(
                r"OnUnit(?:Active|Inactive)USec=(.*?)\s+;",
                props.get("TimersMonotonic", ""),
            )
            if (seconds := systemd_timespan_seconds(value)) is not None
        ],
        "randomizedDelaySec": systemd_timespan_seconds(props.get("RandomizedDelayUSec")) or 0,
    }


def parse_journal_lines(output: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for line in output.split("\n"):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


# journald writes a message holding non-printable bytes as an array of byte
# values, and a field set more than once as an array of its values.
def journal_message(value: Any, limit: int = 360) -> str:
    if isinstance(value, list):
        try:
            value = bytes(value).decode("utf-8", errors="replace")
        except (TypeError, ValueError):
            value = " ".join(journal_message(item, limit) for item in value)
    text = "".join(character for character in str(value or "") if character.isprintable() or character.isspace())
    return sanitize(text, limit)


# Runs keep the journal's order rather than their wall-clock times, so a
# clock stepped backwards cannot make a newer run look older. Within one
# boot the journal records a unit's runs in the order systemd reported them.
# Failure messages assume the journal holds every lifecycle entry systemd
# wrote for the unit. Those come from the user manager, well inside journald's
# rate limit; if some were lost, a message can name an earlier attempt's exit.
def parse_journal_runs(output: str, subject: str = "Backup", service_type: str = "") -> list[dict[str, Any]]:
    invocations: dict[str, dict[str, Any]] = {}
    completions: dict[str, dict[str, Any]] = {}
    exits: dict[str, dict[str, Any]] = {}
    closed: set[str] = set()
    open_starts: set[str] = set()

    for order, entry in enumerate(parse_journal_lines(output)):
        message_id = str(entry.get("MESSAGE_ID") or "")
        invocation_id = str(entry.get("USER_INVOCATION_ID") or "")
        timestamp = iso_from_microseconds(entry.get("__REALTIME_TIMESTAMP"))
        if not timestamp:
            continue
        if not invocation_id:
            invocation_id = f"journal-{entry.get('__CURSOR', timestamp)}"
        invocation = invocations.setdefault(
            invocation_id, {"invocationId": invocation_id}
        )

        if message_id == UNIT_STARTING:
            invocation["startedAt"] = timestamp
            open_starts.add(invocation_id)
            continue
        # A oneshot's start job finishes after its commands exit. Other
        # service types finish starting while the backup is still running.
        if message_id == UNIT_STARTED and service_type != "oneshot":
            invocation.setdefault("startedAt", timestamp)
            continue
        # Failed conditions also finish the start job successfully, without
        # starting the service or assigning a new invocation.
        if message_id == UNIT_STARTED and invocation_id not in open_starts:
            continue

        # A failing ExecStartPre logs the same message, but then the main
        # command never ran and systemd's own wording is right.
        if message_id == UNIT_PROCESS_EXIT:
            if entry.get("COMMAND") == "ExecStart":
                exits[invocation_id] = {"code": str(entry.get("EXIT_CODE") or ""), "status": entry.get("EXIT_STATUS")}
                closed.discard(invocation_id)
            continue

        # Each attempt ends with one failure result. Another under the same
        # invocation is an attempt that never ran the main command, such as a
        # restart refused by the start limit, where older systemd repeats the
        # earlier result.
        if message_id == UNIT_FAILURE_RESULT:
            if invocation_id in closed or "result" in exits.get(invocation_id, {}):
                exits.pop(invocation_id, None)
                closed.add(invocation_id)
            else:
                exits.setdefault(invocation_id, {})["result"] = str(entry.get("UNIT_RESULT") or "")

        if message_id in {
            UNIT_STARTED,
            UNIT_SUCCESS,
            UNIT_FAILED,
            UNIT_FAILURE_RESULT,
        }:
            open_starts.discard(invocation_id)
            successful = (
                message_id in {UNIT_STARTED, UNIT_SUCCESS}
                and entry.get("JOB_RESULT", "done") == "done"
            )
            message = None
            process = exits.get(invocation_id, {})
            # Only a failed job ran the main command; the failure-result entry
            # carries no job result. A dependency or cancelled job never did.
            if not successful and process and entry.get("JOB_RESULT", "failed") == "failed":
                try:
                    status = int(str(process.get("status")))
                except ValueError:
                    status = 0
                message = failure_message(process.get("result", ""), process.get("code", ""), status, subject)
            # The job's end closes the attempt too.
            if message_id != UNIT_FAILURE_RESULT:
                exits.pop(invocation_id, None)
                closed.add(invocation_id)
            invocation.update(
                {
                    "finishedAt": timestamp,
                    "result": "success" if successful else "failed",
                    "message": message or journal_message(entry.get("MESSAGE")),
                }
            )
            invocation["durationSec"] = elapsed_seconds(
                invocation.get("startedAt"), timestamp
            )
            try:
                seqnum: int | None = int(str(entry.get("__SEQNUM")))
            except ValueError:
                seqnum = None
            completions[invocation_id] = dict(
                invocation, order=order, sequence=(str(entry.get("__SEQNUM_ID") or ""), seqnum)
            )

    return sorted(completions.values(), key=lambda run: run["order"])


# Only systemd's own start, finish and failed-exit messages, so reading a
# unit's whole history stays small.
LIFECYCLE_MATCHES = [
    f"MESSAGE_ID={message_id}"
    for message_id in (UNIT_STARTING, UNIT_STARTED, UNIT_SUCCESS, UNIT_FAILED, UNIT_FAILURE_RESULT, UNIT_PROCESS_EXIT)
]


def journal_runs(
    unit: str, runner: Runner, timeout: int, scope: list[str], subject: str = "Backup", service_type: str = ""
) -> tuple[list[dict[str, Any]] | None, str]:
    command = [
        "journalctl",
        "--user",
        f"USER_UNIT={unit}",
        *LIFECYCLE_MATCHES,
        *scope,
        "--no-pager",
        "--output=json",
    ]
    try:
        result = runner.run(command, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "The journal did not respond in time"
    except OSError as error:
        return None, sanitize(error)
    if result.returncode != 0:
        return None, sanitize(result.stderr or result.stdout)
    return parse_journal_runs(result.stdout, subject, service_type), ""


# This boot's own latest entry names the journal being written. The latest
# entry across all boots would not: journalctl can merge another journal's
# clock-skewed entries after it.
def active_journal(runner: Runner, timeout: int) -> str | None:
    try:
        result = runner.run(
            ["journalctl", "--user", "--boot=0", "--lines=1", "--no-pager", "--output=json"], timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    entries = parse_journal_lines(result.stdout) if result.returncode == 0 else []
    return str(entries[-1].get("__SEQNUM_ID") or "") if entries else None


def by_sequence(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if all(run["sequence"][1] is not None for run in runs):
        return sorted(runs, key=lambda run: run["sequence"][1])
    return runs


# Journal sequence numbers follow write order across reboots whatever the
# clock did, but only within one journal. The journal being written now is
# the newest, so its runs come last. Runs spread over several older journals
# cannot be put in order, so they are not guessed at: None when nothing newer
# settles it, otherwise only the current journal's runs.
def sequenced(runs: list[dict[str, Any]], active: str | None) -> list[dict[str, Any]] | None:
    journals: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        journals.setdefault(run["sequence"][0], []).append(run)
    newest = by_sequence(journals.pop(active, [])) if active is not None else []
    if len(journals) > 1:
        return newest or None
    return by_sequence(next(iter(journals.values()), [])) + newest


def bare_run(run: dict[str, Any] | None) -> dict[str, Any] | None:
    return {key: value for key, value in run.items() if key not in {"order", "sequence"}} if run else None


# The current boot decides the latest run: within a boot the journal keeps a
# unit's runs in order, while boots' clocks can disagree. Older boots are read
# only when this boot has no run or no success yet.
def journal_history(
    unit: str, runner: Runner, timeout: int, subject: str = "Backup", service_type: str = ""
) -> dict[str, Any]:
    current, error = journal_runs(unit, runner, timeout, ["--boot=0", "--lines=80"], subject, service_type)
    runs = current or []
    successful = [run for run in runs if run.get("result") == "success"]
    if not runs or not successful:
        # The whole history: a line limit could cut off the newest run when
        # journalctl lists another journal's entries after it.
        earlier, earlier_error = journal_runs(unit, runner, timeout, [], subject, service_type)
        ordered = None if earlier is None else sequenced(earlier, active_journal(runner, timeout))
        if not runs and ordered is None:
            reason = error or earlier_error or "Run order across reboots is unclear"
            return {"available": False, "lastRun": None, "lastSuccessAt": None, "error": reason}
        runs = runs or ordered or []
        successful = successful or [run for run in ordered or [] if run.get("result") == "success"]
    return {
        "available": True,
        "lastRun": bare_run(runs[-1]) if runs else None,
        "lastSuccessAt": successful[-1]["finishedAt"] if successful else None,
        "error": "",
    }


# systemd words any failed run of a oneshot service as "Failed to start",
# though it ran. What ended the main process says what went wrong.
def failure_message(result: str, exit_code: str, exit_status: int, subject: str) -> str | None:
    if result in UNIT_RESULT_MESSAGES:
        return UNIT_RESULT_MESSAGES[result].format(subject)
    if result not in PROCESS_RESULTS:
        return None
    if exit_code == "exited" and exit_status:
        known = RESTIC_EXIT_MESSAGES.get(exit_status)
        return known.format(subject) if known else f"{subject} exited with status {exit_status}"
    if exit_code in {"killed", "dumped"} and exit_status:
        try:
            name = signal.Signals(exit_status).name
        except ValueError:
            name = f"signal {exit_status}"
        return f"{subject} crashed ({name})" if exit_code == "dumped" else f"{subject} was stopped by {name}"
    return None


# systemd keeps the last exit status, and on some versions the last result,
# through a restart refused by the start limit, and nothing here dates the
# exit to the failure. So only systemd's own words are repeated.
def fallback_run_from_systemd(state: dict[str, Any]) -> dict[str, Any] | None:
    if not state.get("available") or state.get("active"):
        return None

    result = str(state.get("result") or "")
    exit_status = state.get("exitStatus", 0)
    # SuccessExitStatus= makes systemd count these exits as success too.
    if state.get("exitCode") == "1" and exit_status in state.get("successExitStatuses", []):
        exit_status = 0
    successful = (
        state.get("activeState") != "failed"
        and result in {"", "success"}
        and exit_status == 0
    )
    finished = state.get("finishedAt")
    if not successful:
        # StateChangeTimestamp dates a failure only while the unit is still
        # failed. After `systemctl reset-failed` the state change is the reset
        # itself, so the failed invocation's own timestamps stay authoritative.
        if state.get("activeState") == "failed":
            finished = max(finished or "", state.get("stateChangedAt") or "") or None
        elif not finished:
            return None
        if result not in {"", "success"}:
            message = f"Service result: {result}"
        elif exit_status != 0:
            message = f"Last run exited with status {exit_status}"
        else:
            message = "Service result: failed"
        return {
            "invocationId": state.get("invocationId", ""),
            "startedAt": state.get("startedAt"),
            "finishedAt": finished,
            "durationSec": elapsed_seconds(state.get("startedAt"), finished),
            "result": "failed",
            "message": message,
        }

    if not finished:
        return None
    return {
        "invocationId": state.get("invocationId", ""),
        "startedAt": state.get("startedAt"),
        "finishedAt": finished,
        "durationSec": elapsed_seconds(state.get("startedAt"), finished),
        "result": "success",
        "message": "Completed successfully",
    }


# The unit's own state names its latest invocation, so when systemd reports an
# invocation id it wins over any other journal run, whatever the clocks say.
# The journal adds its message when both describe the same run. Wall clock is
# only the fallback when systemd gives no id; a failure wins the same run or a tie.
def later_run(journal: dict[str, Any] | None, systemd: dict[str, Any] | None) -> dict[str, Any] | None:
    if not journal or not systemd:
        return journal or systemd
    if not systemd.get("finishedAt"):
        return systemd
    if systemd.get("invocationId"):
        if journal.get("invocationId") != systemd["invocationId"]:
            return systemd
    elif (journal.get("finishedAt") or "") != systemd["finishedAt"]:
        return max(journal, systemd, key=lambda run: run.get("finishedAt") or "")
    if systemd.get("result") == "failed" and journal.get("result") != "failed":
        return systemd
    return journal


def run_identity(run: dict[str, Any] | None) -> str | None:
    return (run.get("invocationId") or run.get("finishedAt")) if run else None


def collect_unit(unit: str, runner: Runner, timeout: int, subject: str = "Backup") -> dict[str, Any]:
    state = service_state(unit, runner, timeout)
    history = journal_history(unit, runner, timeout, subject, state.get("type", ""))
    last_run = later_run(history.get("lastRun"), fallback_run_from_systemd(state))
    last_success = history.get("lastSuccessAt")
    if last_run and last_run.get("result") == "success":
        last_success = last_run.get("finishedAt") or last_success
    state.update(
        {
            "historyAvailable": history.get("available", False),
            "historyError": history.get("error", ""),
            "lastRun": last_run,
            "lastSuccessAt": last_success,
        }
    )
    return state


def journal_tail(unit: str, lines: int, runner: Runner, timeout: int) -> list[str]:
    command = [
        "journalctl",
        "--user",
        "--unit",
        unit,
        "--no-pager",
        "--output=json",
        f"--lines={lines}",
    ]
    try:
        result = runner.run(command, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    messages = [journal_message(entry.get("MESSAGE"), 240) for entry in parse_journal_lines(result.stdout)]
    return [message for message in messages if message][-lines:]


def resolve_restic(command: str) -> str | None:
    if "/" in command:
        candidate = expanded_path(command)
        return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None
    return shutil.which(command)


def restic_environment(job: dict[str, Any] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "RESTIC_REPOSITORY",
        "RESTIC_REPOSITORY_FILE",
        "RESTIC_PASSWORD",
        "RESTIC_PASSWORD_FILE",
        "RESTIC_PASSWORD_COMMAND",
    ):
        env.pop(key, None)
    env["LC_ALL"] = "C"
    # A repository location can embed credentials, so it goes through the
    # environment rather than the command line other users can read.
    if job and not job.get("repositoryFile") and job.get("repository"):
        env["RESTIC_REPOSITORY"] = job["repository"]
    if job and not job.get("passwordFile") and job.get("passwordCommand"):
        env["RESTIC_PASSWORD_COMMAND"] = job["passwordCommand"]
    return env


def restic_command(job: dict[str, Any], restic: str, cache_dir: Path) -> list[str]:
    command = [restic, "--json", "--cache-dir", str(cache_dir)]
    if job["repositoryFile"]:
        command += ["--repository-file", job["repositoryFile"]]
    if job["passwordFile"]:
        command += ["--password-file", job["passwordFile"]]
    return command


def restic_base(job: dict[str, Any], config_path: Path, cache_dir: Path) -> list[str]:
    if job.get("discoveryError"):
        raise RepositoryUnavailable(
            job["discoveryError"] + ". Add a jobs.json override for this service."
        )
    if job["repositoryFile"] and not Path(job["repositoryFile"]).is_file():
        raise RepositoryUnavailable(f"Repository file not found: {job['repositoryFile']}")
    if not job["repositoryFile"] and not job.get("repository"):
        raise RepositoryUnavailable("No repository configured")
    if job["passwordFile"] and not Path(job["passwordFile"]).is_file():
        raise RepositoryUnavailable(f"Password file not found: {job['passwordFile']}")
    if not job["passwordFile"] and not job.get("passwordCommand"):
        raise RepositoryUnavailable("No password file or password command configured")
    restic = resolve_restic(job["restic"])
    if not restic:
        raise RepositoryUnavailable(f"Restic command not found: {job['restic']}")

    restic_cache_dir = cache_file(cache_dir, config_path, job["id"]).parent / "restic" / job["id"]
    try:
        ensure_private_cache_directory(cache_dir, restic_cache_dir)
    except OSError as error:
        raise RepositoryUnavailable(f"Could not create restic cache: {sanitize(error)}") from error
    return restic_command(job, restic, restic_cache_dir)


def normalized_summary(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    keys = {
        "files_new": "filesNew",
        "files_changed": "filesChanged",
        "files_unmodified": "filesUnmodified",
        "total_files_processed": "totalFilesProcessed",
        "total_bytes_processed": "totalBytesProcessed",
        "data_added": "dataAdded",
        "data_added_packed": "dataAddedPacked",
        "total_duration": "totalDurationSec",
        "backup_start": "backupStartedAt",
        "backup_end": "backupFinishedAt",
    }
    return {target: raw[source] for source, target in keys.items() if source in raw}


def normalized_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    snapshot_id = str(raw.get("short_id") or raw.get("id") or "")
    if len(snapshot_id) > 8:
        snapshot_id = snapshot_id[:8]
    return {
        "id": snapshot_id,
        "time": raw.get("time"),
        "hostname": str(raw.get("hostname") or ""),
        "paths": raw.get("paths") if isinstance(raw.get("paths"), list) else [],
        "tags": raw.get("tags") if isinstance(raw.get("tags"), list) else [],
        "summary": normalized_summary(raw.get("summary")),
    }


def normalized_stats(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    keys = {
        "total_size": "totalSize",
        "total_uncompressed_size": "totalUncompressedSize",
        "total_file_count": "totalFileCount",
        "snapshots_count": "snapshotsCount",
        "compression_ratio": "compressionRatio",
        "compression_progress": "compressionProgress",
        "compression_space_saving": "compressionSpaceSaving",
    }
    return {target: raw[source] for source, target in keys.items() if source in raw}


def cache_key(job: dict[str, Any]) -> str:
    relevant = {
        "repositoryFile": job["repositoryFile"],
        "passwordFile": job["passwordFile"],
        "restic": job["restic"],
        "tag": job["tag"],
    }
    # Only present when set, so file-based jobs keep the key they had before
    # repository locations and password commands existed.
    for key in ("repository", "passwordCommand", "discoveryError"):
        if job.get(key):
            relevant[key] = job[key]
    return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()


def config_cache_directory(cache_dir: Path, config_path: Path) -> Path:
    config_hash = hashlib.sha256(str(config_path).encode()).hexdigest()[:12]
    return cache_dir / config_hash


def cache_file(cache_dir: Path, config_path: Path, job_id: str) -> Path:
    return config_cache_directory(cache_dir, config_path) / f"{job_id}.json"


def discovery_cache_file(cache_dir: Path, config_path: Path) -> Path:
    return config_cache_directory(cache_dir, config_path) / ".discovered-jobs.json"


def ensure_private_cache_directory(cache_dir: Path, directory: Path) -> None:
    relative = directory.relative_to(cache_dir)
    current = cache_dir
    current.mkdir(parents=True, exist_ok=True, mode=0o700)
    current.chmod(0o700)
    for part in relative.parts:
        current /= part
        current.mkdir(exist_ok=True, mode=0o700)
        current.chmod(0o700)


def load_cache(path: Path, expected_key: str) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict) or value.get("cacheKey") != expected_key:
        return None
    # Older collectors could cache repository errors containing credentials.
    if value.get("error"):
        value["error"] = sanitize(value["error"])
    return value


def write_cache(path: Path, value: dict[str, Any]) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, separators=(",", ":"), sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def read_discovery_cache(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("schemaVersion") != DISCOVERY_CACHE_SCHEMA_VERSION
        or not isinstance(value.get("jobs"), list)
    ):
        return None

    required = {
        "id", "name", "service", "timer", "repositoryFile", "repository",
        "passwordFile", "passwordCommand", "restic", "tag", "maxRunAgeHours", "checkService", "checkTimer",
        "checkMaxAgeHours", "discoveryError",
    }
    if any(
        not isinstance(job, dict) or not required.issubset(job)
        for job in value["jobs"]
    ):
        return None
    return value


def load_discovery_cache(path: Path) -> list[dict[str, Any]] | None:
    value = read_discovery_cache(path)
    if value is None:
        return None
    return [dict(job, source="systemd-cache") for job in value["jobs"]]


def save_discovery_cache(
    path: Path,
    jobs: list[dict[str, Any]],
    cache_dir: Path,
) -> None:
    payload = {"schemaVersion": DISCOVERY_CACHE_SCHEMA_VERSION, "jobs": jobs}
    ensure_private_cache_directory(cache_dir, path.parent)
    current = read_discovery_cache(path)
    if current is not None and (current == payload or (not jobs and current["jobs"])):
        path.chmod(0o600)
        return
    write_cache(path, payload)


def cache_is_fresh(
    cache: dict[str, Any] | None,
    now: datetime,
    max_age_seconds: int,
    last_run: str | None = None,
) -> bool:
    if not cache:
        return False
    checked = parse_iso(cache.get("checkedAt"))
    return bool(
        checked
        and (now - checked).total_seconds() <= max_age_seconds
        and handled_run(cache, last_run)
    )


# Identity, not clock order: a completed run the cache has not seen yet
# triggers one refresh even if the clock has since moved backwards.
def handled_run(cache: dict[str, Any], last_run: str | None) -> bool:
    return cache.get("handledRun") == last_run


def repository_from_cache(cache: dict[str, Any], status: str, source: str, error: str = "") -> dict[str, Any]:
    return {
        "status": status,
        "source": source,
        "checkedAt": cache.get("checkedAt"),
        "snapshotCount": cache.get("snapshotCount", 0),
        "latestSnapshot": cache.get("latestSnapshot"),
        "stats": cache.get("stats", {}),
        "error": error,
    }


def repository_cache_failure(
    path: Path,
    cached: dict[str, Any],
    status: str,
    error: str,
    now: datetime,
    last_run: str | None = None,
) -> dict[str, Any]:
    updated = dict(cached)
    updated.update({
        "status": status,
        "error": error,
        "lastAttemptAt": isoformat(now),
        "handledRun": last_run,
    })
    try:
        write_cache(path, updated)
    except OSError:
        pass
    return repository_from_cache(updated, status, "cache", error)


def repository_none(status: str, error: str) -> dict[str, Any]:
    return {
        "status": status,
        "source": "none",
        "checkedAt": None,
        "snapshotCount": 0,
        "latestSnapshot": None,
        "stats": {},
        "error": error,
    }


def repository_uncached_failure(
    path: Path,
    key: str,
    status: str,
    error: str,
    now: datetime,
    last_run: str | None = None,
) -> dict[str, Any]:
    try:
        write_cache(
            path,
            {
                "cacheKey": key,
                "checkedAt": None,
                "lastAttemptAt": isoformat(now),
                "handledRun": last_run,
                "status": status,
                "error": error,
                "snapshotCount": 0,
                "latestSnapshot": None,
                "stats": {},
            },
        )
    except OSError:
        pass
    return repository_none(status, error)


def restic_failure_status(returncode: int) -> str:
    return "busy" if returncode == 11 else "unavailable"


def repository_location(job: dict[str, Any]) -> str:
    if job["repositoryFile"]:
        return read_static_text(Path(job["repositoryFile"])).strip()
    return job["repository"]


# Services other than the job's own backup that use its repository. A check or
# prune needs it exclusively and fails while a refresh holds restic's lock.
def repository_services(job: dict[str, Any], jobs: list[dict[str, Any]]) -> list[str]:
    location = repository_location(job)
    services = [job["checkService"]]
    for other in jobs:
        if other is not job and location and repository_location(other) == location:
            services += [other["service"], other["checkService"]]
    return [service for service in services if service]


def collect_repository(
    job: dict[str, Any],
    *,
    active: bool,
    services: list[str],
    config_path: Path,
    cache_dir: Path,
    cache_seconds: int,
    force: bool,
    runner: Runner,
    timeout: int,
    now: datetime,
    last_run: str | None = None,
) -> dict[str, Any]:
    key = cache_key(job)
    path = cache_file(cache_dir, config_path, job["id"])
    try:
        ensure_private_cache_directory(cache_dir, path.parent)
    except OSError as error:
        return repository_uncached_failure(
            path, key, "unavailable", f"Could not secure plugin cache: {sanitize(error)}", now, last_run
        )
    cached = load_cache(path, key)

    def failure(status: str, message: str, cached_status: str = "stale") -> dict[str, Any]:
        if cached:
            return repository_cache_failure(path, cached, cached_status, message, now, last_run)
        return repository_uncached_failure(path, key, status, message, now, last_run)

    def deferred() -> dict[str, Any]:
        message = "Refresh deferred while the repository is in use"
        if cached:
            return repository_from_cache(cached, "deferred", "cache", message)
        return repository_none("deferred", message)

    if active:
        return deferred()

    if not force and cache_is_fresh(cached, now, cache_seconds, last_run):
        return repository_from_cache(
            cached,
            str(cached.get("status") or "ready"),
            "cache",
            str(cached.get("error") or ""),
        )

    attempted = parse_iso(cached.get("lastAttemptAt") if cached else None)
    if (
        not force
        and cached
        and attempted
        and (now - attempted).total_seconds() <= cache_seconds
        and handled_run(cached, last_run)
    ):
        return repository_from_cache(
            cached,
            str(cached.get("status") or "stale"),
            "cache",
            str(cached.get("error") or ""),
        )

    try:
        base = restic_base(job, config_path, cache_dir)
    except RepositoryUnavailable as error:
        return failure("unavailable", str(error))
    if any(service_state(service, runner, timeout)["active"] for service in services):
        return deferred()
    snapshot_command = base + ["snapshots"]
    if job["tag"]:
        snapshot_command.append("--tag=" + job["tag"])
    try:
        snapshots_result = runner.run(snapshot_command, timeout=timeout, env=restic_environment(job))
    except subprocess.TimeoutExpired:
        return failure("unavailable", "The repository did not respond in time")
    except OSError as error:
        return failure("unavailable", sanitize(error))

    if snapshots_result.returncode != 0:
        status = restic_failure_status(snapshots_result.returncode)
        message = restic_error(snapshots_result.returncode, snapshots_result.stderr + "\n" + snapshots_result.stdout)
        return failure(status, message, "busy" if status == "busy" else "stale")

    try:
        raw_snapshots = json.loads(snapshots_result.stdout)
    except json.JSONDecodeError:
        raw_snapshots = None
    if not isinstance(raw_snapshots, list):
        return failure("unavailable", "Restic returned invalid snapshot JSON")

    snapshots = [normalized_snapshot(item) for item in raw_snapshots if isinstance(item, dict)]
    snapshots.sort(
        key=lambda snapshot: (
            parse_iso(snapshot.get("time")) or datetime.min.replace(tzinfo=UTC)
        )
    )

    stats_command = base + ["stats", "--mode", "raw-data"]
    if job["tag"]:
        stats_command.append("--tag=" + job["tag"])
    stats: dict[str, Any] = {}
    partial_error = ""
    try:
        stats_result = runner.run(stats_command, timeout=timeout, env=restic_environment(job))
        if stats_result.returncode == 0:
            raw_stats = json.loads(stats_result.stdout)
            if isinstance(raw_stats, dict):
                stats = normalized_stats(raw_stats)
            else:
                partial_error = "Restic returned invalid stats JSON"
        else:
            partial_error = restic_error(stats_result.returncode, stats_result.stderr + "\n" + stats_result.stdout)
    except subprocess.TimeoutExpired:
        partial_error = "The repository did not respond in time"
    except (OSError, json.JSONDecodeError) as error:
        partial_error = sanitize(error)

    checked_at = isoformat(now)
    payload = {
        "cacheKey": key,
        "checkedAt": checked_at,
        "lastAttemptAt": checked_at,
        "handledRun": last_run,
        "status": "partial" if partial_error else "ready",
        "error": partial_error,
        "snapshotCount": len(snapshots),
        "latestSnapshot": snapshots[-1] if snapshots else None,
        "stats": stats,
    }
    try:
        write_cache(path, payload)
    except OSError as error:
        partial_error = partial_error or f"Could not update cache: {sanitize(error)}"

    return {
        "status": "partial" if partial_error else "ready",
        "source": "live",
        "checkedAt": checked_at,
        "snapshotCount": len(snapshots),
        "latestSnapshot": snapshots[-1] if snapshots else None,
        "stats": stats,
        "error": partial_error,
    }


def age_hours(value: str | None, now: datetime) -> float | None:
    parsed = parse_iso(value)
    if not parsed:
        return None
    return max(0.0, (now - parsed).total_seconds() / 3600)


def timer_interval_hours(
    timer: dict[str, Any], reference: str | None, runner: Runner, timeout: int
) -> float | None:
    last = parse_iso(reference)
    if not last:
        return None
    intervals = list(timer.get("intervalsSec", []))
    calendar = timer.get("calendar", [])
    if calendar:
        command = [
            "systemd-analyze", "calendar", f"--base-time=@{last.timestamp():.6f}",
            "--", *calendar,
        ]
        try:
            result = runner.run(command, timeout=timeout, env=dict(os.environ, LC_ALL="C"))
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is not None and result.returncode == 0:
            for timestamp in re.findall(
                r"^\s*(?:Next elapse|\(in UTC\)):\s+\w+\s+"
                r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?) UTC\s*$",
                result.stdout,
                re.MULTILINE,
            ):
                upcoming = parse_iso(timestamp)
                if upcoming and upcoming > last:
                    intervals.append((upcoming - last).total_seconds())
    if not intervals:
        return None
    return (min(intervals) + timer.get("randomizedDelaySec", 0)) / 3600


def issue(code: str, message: str, severity: str = "warning") -> dict[str, str]:
    return {"code": code, "message": message, "severity": severity}


def evaluate_integrity(
    job: dict[str, Any], runner: Runner, timeout: int, now: datetime
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    if not job.get("checkService"):
        return {
            "status": "not-configured",
            "statusText": "Not configured",
            "lastRun": None,
            "lastSuccessAt": None,
            "timer": None,
        }, []

    service = collect_unit(job["checkService"], runner, timeout, "Integrity check")
    timer = (
        timer_state(job["checkTimer"], runner, timeout, now)
        if job.get("checkTimer")
        else None
    )
    last_run = service.get("lastRun")
    last_success = service.get("lastSuccessAt")
    issues = []
    active = service.get("active", False)
    if not service.get("available"):
        issues.append(issue("integrity-unknown", "Integrity-check service status is unavailable", "unknown"))
    elif not active:
        if service.get("loadState") != "loaded":
            issues.append(issue("integrity-not-loaded", "Integrity-check service is not loaded"))
        elif service.get("remainsActive"):
            issues.append(issue("integrity-remains-active", REMAINS_ACTIVE.format("Integrity-check service")))
        elif last_run and last_run.get("result") == "failed":
            issues.append(issue("integrity-failed", last_run.get("message") or "Last integrity check failed"))
        elif not last_success:
            issues.append(issue("integrity-unknown", "No completed integrity check", "unknown"))
        elif (age_hours(last_success, now) or 0) > job["checkMaxAgeHours"]:
            issues.append(issue("integrity-overdue", "Integrity check is overdue"))

    # The schedule can break or recover independently of a check's result.
    if timer and not timer.get("available"):
        issues.append(issue("integrity-timer-unknown", "Integrity-check timer status is unavailable", "unknown"))
    elif timer and (
        timer.get("loadState") != "loaded"
        or timer.get("activeState") != "active"
        or timer.get("unitFileState") in {"disabled", "masked", "bad"}
    ):
        issues.append(issue("integrity-timer", "Integrity-check timer needs attention"))

    warnings = [entry for entry in issues if entry["severity"] == "warning"]
    if warnings:
        status = "attention"
        status_text = ". ".join(entry["message"] for entry in warnings)
    elif issues:
        status = "unknown"
        status_text = issues[0]["message"]
    elif active:
        status = "running"
        status_text = "Integrity check in progress"
    else:
        status = "healthy"
        status_text = "Last integrity check passed"
    return {
        "status": status,
        "statusText": status_text,
        "issueCode": warnings[0]["code"] if warnings else "",
        "active": active,
        "unit": job["checkService"],
        "lastRun": last_run,
        "lastSuccessAt": last_success,
        "timer": timer,
    }, issues


def evaluate_job(
    job: dict[str, Any],
    jobs: list[dict[str, Any]],
    *,
    config_path: Path,
    cache_dir: Path,
    cache_seconds: int,
    force: bool,
    log_lines: int,
    runner: Runner,
    timeout: int,
    now: datetime,
) -> dict[str, Any]:
    service = collect_unit(job["service"], runner, timeout)
    timer = timer_state(job["timer"], runner, timeout, now)
    repository = collect_repository(
        job,
        active=service.get("active", False),
        services=repository_services(job, jobs),
        config_path=config_path,
        cache_dir=cache_dir,
        cache_seconds=cache_seconds,
        force=force,
        runner=runner,
        timeout=timeout,
        now=now,
        last_run=run_identity(service.get("lastRun")),
    )
    integrity, integrity_issues = evaluate_integrity(job, runner, timeout, now)
    issues: list[dict[str, str]] = []

    if service.get("available") and service.get("loadState") != "loaded":
        issues.append(issue("service-not-loaded", f"Service is {service.get('loadState', 'not loaded')}", "critical"))
    elif not service.get("available"):
        issues.append(issue("service-unavailable", "Systemd service status is unavailable", "unknown"))
    elif not service.get("historyAvailable") and not service.get("lastRun") and not service.get("active"):
        issues.append(issue("run-history-unavailable", "Run history is unavailable", "unknown"))
    if service.get("remainsActive"):
        issues.append(issue("service-remains-active", REMAINS_ACTIVE.format("Service"), "critical"))

    if timer.get("available"):
        if timer.get("loadState") != "loaded":
            issues.append(issue("timer-not-loaded", f"Timer is {timer.get('loadState', 'not loaded')}", "critical"))
        elif timer.get("unitFileState") in {"disabled", "masked", "bad"}:
            issues.append(issue("timer-disabled", f"Timer is {timer.get('unitFileState')}", "critical"))
        elif timer.get("activeState") != "active":
            issues.append(issue("timer-inactive", "Timer is not active", "critical"))
    else:
        issues.append(issue("timer-unavailable", "Systemd timer status is unavailable", "unknown"))

    last_run = service.get("lastRun")
    last_success = service.get("lastSuccessAt")
    max_age = job["maxRunAgeHours"]
    if not job.get("maxRunAgeExplicit"):
        interval = timer_interval_hours(timer, last_success or timer.get("lastTriggerAt"), runner, timeout)
        if interval:
            max_age = max(max_age, interval + 12)
    if last_run and last_run.get("result") == "failed":
        issues.append(issue("last-run-failed", last_run.get("message") or "Last run failed", "critical"))
    elif last_success:
        hours = age_hours(last_success, now)
        if hours is not None and hours > max_age:
            issues.append(issue("run-overdue", f"No successful run in {int(hours)} hours", "critical"))
    elif timer.get("available") and timer.get("lastTriggerAt"):
        hours = age_hours(timer.get("lastTriggerAt"), now)
        if hours is not None and hours > max_age:
            issues.append(issue(
                "run-unverified",
                f"Timer last triggered {int(hours)} hours ago without a verified successful run",
                "warning",
            ))

    if repository["status"] in {"unavailable", "stale"}:
        message = repository.get("error") or "Repository metadata is unavailable"
        issues.append(issue("repository-" + repository["status"], message))
    elif repository["status"] in {"ready", "partial"} and not repository.get("snapshotCount") and (
        last_run and last_run.get("result") == "success"
    ):
        # A successful backup always leaves a snapshot, so the job is likely
        # looking at the wrong repository or tag.
        issues.append(issue("repository-no-snapshots", "Last run succeeded, but no snapshots match this job"))

    issues.extend(integrity_issues)

    critical = any(entry["severity"] == "critical" for entry in issues)
    warnings = any(entry["severity"] == "warning" for entry in issues)
    if critical:
        status = "attention"
    elif service.get("active"):
        status = "running"
    elif warnings:
        status = "attention"
    elif issues or not last_success or not service.get("available") or not timer.get("available"):
        status = "unknown"
    else:
        status = "healthy"

    if status == "running":
        status_text = "Backup in progress"
    elif status == "attention":
        primary_issue = next(
            (entry for entry in issues if entry["severity"] in {"critical", "warning"}),
            issues[0],
        )
        status_text = integrity["statusText"] if primary_issue in integrity_issues else primary_issue["message"]
    elif status == "unknown":
        unknown_issue = next((entry for entry in issues if entry["severity"] == "unknown"), None)
        status_text = unknown_issue["message"] if unknown_issue else "Waiting for a verified completed run"
    else:
        status_text = "Last run completed successfully"

    logs = (
        journal_tail(job["service"], log_lines, runner, timeout)
        if last_run and last_run.get("result") == "failed"
        else []
    )
    return {
        "id": job["id"],
        "name": job["name"],
        "source": job.get("source", "config"),
        "status": status,
        "statusText": status_text,
        "service": service,
        "timer": timer,
        "repository": repository,
        "integrity": integrity,
        "issues": issues,
        "logTail": logs,
    }


def empty_report(
    config_path: Path,
    now: datetime,
    error: str,
    *,
    source: str = "file",
) -> dict[str, Any]:
    return {
        "schemaVersion": REPORT_SCHEMA_VERSION,
        "generatedAt": isoformat(now),
        "overallStatus": "unknown",
        "summary": {"jobs": 0, "healthy": 0, "running": 0, "attention": 0, "unknown": 0},
        "config": {"path": str(config_path), "status": "error", "source": source, "error": error},
        "jobs": [],
    }


def collect_report(
    config_path: Path,
    *,
    cache_dir: Path,
    cache_seconds: int,
    force: bool,
    log_lines: int,
    timeout: int,
    runner: Runner | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    runner = runner or Runner()
    now = now or utc_now()
    config_present = config_path.exists()
    configured_jobs: list[dict[str, Any]] = []
    config_error = ""
    if config_present:
        try:
            configured_jobs = load_config(config_path)
        except ConfigError as error:
            config_error = str(error)

    discovery_path = discovery_cache_file(cache_dir, config_path)
    discovery_error = ""
    try:
        discovered_jobs, unavailable = discover_jobs(runner, timeout)
        if unavailable:
            cached_jobs = load_discovery_cache(discovery_path) or []
            covered = {job["service"] for job in discovered_jobs + configured_jobs}
            failed_units = []
            for cached in cached_jobs:
                if cached["service"] in covered:
                    continue
                for unit in (cached["service"], cached["timer"]):
                    if unit in unavailable:
                        discovered_jobs.append(cached)
                        if unavailable[unit] is None:
                            failed_units.append(unit)
                        break
            if failed_units:
                discovery_error = (
                    "Could not inspect "
                    + ", ".join(failed_units)
                    + ", using cached discovery"
                )
        try:
            save_discovery_cache(discovery_path, discovered_jobs, cache_dir)
        except OSError:
            pass
    except DiscoveryError as error:
        discovery_error = str(error)
        cached_jobs = load_discovery_cache(discovery_path)
        if cached_jobs is None:
            discovered_jobs = []
        else:
            discovered_jobs = cached_jobs

    job_definitions = merge_jobs(discovered_jobs, configured_jobs)

    errors = "; ".join(error for error in (config_error, discovery_error) if error)
    if not job_definitions:
        if errors:
            source = "file" if config_present else "systemd"
            return empty_report(config_path, now, errors, source=source)
        return empty_report(
            config_path,
            now,
            "No supported Restic backup timers were discovered. Add a jobs.json override for a dynamic setup.",
            source="systemd",
        )

    if config_error:
        config_status = "error"
    elif discovery_error:
        config_status = "degraded"
    elif config_present:
        config_status = "ready"
    else:
        config_status = "discovered"
    config_source = "file" if config_present else "systemd"

    jobs = [
        evaluate_job(
            job,
            job_definitions,
            config_path=config_path,
            cache_dir=cache_dir,
            cache_seconds=cache_seconds,
            force=force,
            log_lines=log_lines,
            runner=runner,
            timeout=timeout,
            now=now,
        )
        for job in job_definitions
    ]
    summary = {"jobs": len(jobs), "healthy": 0, "running": 0, "attention": 0, "unknown": 0}
    for job in jobs:
        summary[job["status"]] += 1

    if summary["attention"]:
        overall = "attention"
    elif summary["running"]:
        overall = "running"
    elif errors:
        overall = "unknown"
    elif summary["healthy"] == summary["jobs"]:
        overall = "healthy"
    else:
        overall = "unknown"

    return {
        "schemaVersion": REPORT_SCHEMA_VERSION,
        "generatedAt": isoformat(now),
        "overallStatus": overall,
        "summary": summary,
        "config": {
            "path": str(config_path),
            "status": config_status,
            "source": config_source,
            "error": errors,
        },
        "jobs": jobs,
    }


def default_cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "omarchy-restic"


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument(
        "--config",
        required=True,
        type=expanded_path,
        help="Optional jobs.json overrides merged with systemd discovery",
    )
    result.add_argument("--cache-dir", type=expanded_path, default=default_cache_dir())
    result.add_argument("--repository-cache-seconds", type=int, default=900)
    result.add_argument("--force-repositories", action="store_true")
    result.add_argument("--log-lines", type=int, default=12)
    result.add_argument("--timeout-seconds", type=int, default=30)
    result.add_argument("--pretty", action="store_true")
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if not 60 <= args.repository_cache_seconds <= 86400:
        parser().error("--repository-cache-seconds must be between 60 and 86400")
    if not 1 <= args.log_lines <= 100:
        parser().error("--log-lines must be between 1 and 100")
    if not 5 <= args.timeout_seconds <= 300:
        parser().error("--timeout-seconds must be between 5 and 300")

    report = collect_report(
        args.config,
        cache_dir=args.cache_dir,
        cache_seconds=args.repository_cache_seconds,
        force=args.force_repositories,
        log_lines=args.log_lines,
        timeout=args.timeout_seconds,
    )
    json.dump(report, sys.stdout, indent=2 if args.pretty else None, separators=None if args.pretty else (",", ":"))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
