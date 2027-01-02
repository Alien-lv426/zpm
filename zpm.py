#!/usr/bin/env python3
"""Zabbix Problem Manager CLI - direct Zabbix API operations.

Python 3.10+; no third-party packages. No server component or local credential
database. The API token is obtained from an environment variable or token file.

DEVELOPER OVERVIEW
------------------
The CLI deliberately separates finding matching events from deciding whether
an operation is safe for those events. A Zabbix problem is not the same as a
trigger or a host. problem.get identifies outstanding events; event.get
provides host identities/statuses; trigger.get supplies trigger status, item
status and manual-close capability. The joined result is a local Problem
record. Nothing in that record itself performs a write.

High-level flow (see main, parse, snapshot, execute and render):

    parse command line; merge environment defaults; validate everything
    create the authenticated HTTPS client (or accept a test client)
    read outstanding problems and related event/trigger metadata
    classify each problem, preserving uncertainty instead of guessing
    apply the operation scope and all requested filters
    if listing: optionally read recent recoveries and/or closed history; report without writing
    determine eligible writes; preserve the reason for rejected events
    if dry run: report the plan without writing
    if too many eligible events: abort the whole batch before writing
    if interactive: show the fixed eligible plan and request confirmation
    for each previously selected eligible event:
        read its current state by the exact original event ID
        reclassify, reapply all filters and recheck action eligibility
        skip if it disappeared, changed trigger or no longer qualifies
        submit one event.acknowledge request; require ID confirmation
        stop on any uncertain request/response; never automatically retry
    render text or JSON report, including outcome counts and exit status

A successful acknowledgement response confirms the API returned that event
ID; it is not an independent post-write measurement of server state. These
API calls are separate requests, not a transaction. Pre-write revalidation
reduces but cannot eliminate concurrent changes. An interrupted or failed
request may have been applied; check actual state before retrying.

Trigger management has a separate trigger.get inventory (host definitions
only, no problem/event dependency). Writes select editable triggers, preview
the fixed set, re-read each exact trigger ID and its selection metadata,
submit trigger.update with that ID, status and (on Zabbix 8+) the updated
trigger tags when needed. Verify status and tags via trigger.get. As with
event writes, there is no compare-and-set API.

The offline tests inject an in-memory RPC client into main(), exercising the
decision paths and request parameters without credentials, network access or
an actual Zabbix installation. Keep transport, selection and write policy
separate when adding features; never bypass the revalidation loop.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, redirect_stdout
from copy import deepcopy
import csv
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
import io
import json
import os
from pathlib import Path
import re
import shlex
import ssl
import subprocess
import sys
import time
import unicodedata
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

# ---------------------------------------------------------------------------
# 1. Public constants and scripting contract
# ---------------------------------------------------------------------------
# Keep the severity array in numeric Zabbix order: indexes 0 through 5 are
# part of the API contract, not display-sort order. Categories below are
# derived from metadata; they are not all native Zabbix event statuses.
# Disabled triggers, hosts and items have distinct cleanup operations to
# keep ordinary close commands away from disabled monitoring configuration.

VERSION = "1.1.0"
SEVERITIES = ("Not classified", "Information", "Warning", "Average", "High", "Disaster")
# The built-in label palettes colour text only. Optional individual label
# backgrounds and the report-wide base are handled separately. Adapt ZPM's established
# category and severity hues for dark or light terminal themes; the darker
# gold and orange variants are more legible on a white terminal background.
SEVERITY_PALETTE = dict(zip(SEVERITIES, (
    0xB9C1CB, 0x9DC8FC, 0xFFD54F, 0xFF9838, 0xFF0000, 0xFF0000,
)))
LIGHT_SEVERITY_PALETTE = dict(zip(SEVERITIES, (
    0x53606E, 0x18558A, 0x806000, 0xA34C00, 0xC74600, 0xC00020,
)))
STATUS_PALETTE = {
    "active": 0xFF0000, "resolved": 0x00FF00,
    "suppressed": 0xA3B8CE, "acknowledged": 0xA3B8CE, "closed": 0x71849C,
    "disabled-trigger": 0x849BB5, "disabled-host": 0x849BB5,
    "disabled-item": 0x849BB5, "unavailable": 0xD0DDED,
}
LIGHT_STATUS_PALETTE = {
    "active": 0xB91C2B, "resolved": 0x008000,
    "suppressed": 0x8B4900, "acknowledged": 0x7447A3, "closed": 0x245E9B,
    "disabled-trigger": 0x40556E, "disabled-host": 0x40556E,
    "disabled-item": 0x40556E, "unavailable": 0x40556E,
}
COLOUR_THEMES = ("auto", "dark", "light")
# Resolved and Disaster intentionally blink by default; all other labels
# remain steady. Explicit :blink/:steady always overrides this policy.
DEFAULT_BLINK_KEYS = frozenset(("resolved", "disaster"))
# Accept familiar names for simple configuration, and arbitrary six-digit
# RGB values when users want to tune an exact shade. Values are parsed as
# integers; never pass user-supplied escape sequences through to the terminal.
NAMED_COLOURS = {
    "black": 0x000000, "white": 0xFFFFFF, "red": 0xFF0000,
    "green": 0x00FF00, "dark-green": 0x008000, "yellow": 0xFFFF00,
    "orange": 0xFFA500, "amber": 0xFFBF00, "blue": 0x0000FF,
    "cyan": 0x00FFFF, "magenta": 0xFF00FF, "purple": 0x800080,
    "pink": 0xFFC0CB, "grey": 0x808080, "gray": 0x808080,
}
SGR_RESET = "\x1b[0m"
SGR_PATTERN = re.compile(r"\x1b\[[0-9;]*m")
STATUSES = ("active", "acknowledged", "suppressed", "disabled-trigger", "disabled-host", "disabled-item", "unavailable", "resolved", "closed")
# Column labels are mapped to stable configuration keys, independently of
# the table's column order. Existing status and severity keys remain intact.
FIELD_COLOUR_KEYS = {
    "Event ID": "event-id", "Time (UTC)": "time", "Time Left": "time-left",
    "Host": "host", "Problem": "problem", "Outcome": "outcome",
}
# Warning is already a severity key. Use warning-message to configure
# diagnostic warnings independently; error-message follows the same naming.
REPORT_COLOUR_KEYS = ("header", "separator", "banner", "scope", "summary", "detail",
                      "warning-message", "error-message")
# Duration styles are separate from status styles. The existing time-left
# key is a common fallback; more specific categories and ranges can inherit
# its individual foreground, background and blink attributes.
TIME_LEFT_KEYS = tuple("time-left-" + category for category in
                       ("days", "hours", "minutes", "permanent", "unknown", "expired"))
TIME_LEFT_PALETTES = {
    "dark": {"time-left-hours": 0xFFD54F, "time-left-minutes": 0xFF0000,
             "time-left-permanent": 0xA3B8CE, "time-left-unknown": 0x849BB5,
             "time-left-expired": 0xFF0000},
    "light": {"time-left-hours": 0x806000, "time-left-minutes": 0xB91C2B,
              "time-left-permanent": 0x53606E, "time-left-unknown": 0x53606E,
              "time-left-expired": 0xB91C2B},
}
COLOUR_KEYS = (*STATUSES, *(name.casefold().replace(" ", "-") for name in SEVERITIES),
               *(k for k in FIELD_COLOUR_KEYS.values() if k != "time-left"),
               *REPORT_COLOUR_KEYS, "time-left", *TIME_LEFT_KEYS)
RECOVERED_STATUSES = {"resolved", "closed"}
CLEANUP_STATUSES = {
    "close-disabled-triggers": "disabled-trigger",
    "close-disabled-hosts": "disabled-host",
    "close-disabled-items": "disabled-item",
}
CLOSE_ACTIONS = {"close", *CLEANUP_STATUSES}
CHANGE_SUPPRESSION = "change-suppression-duration"
DURATION_ACTIONS = {"suppress", CHANGE_SUPPRESSION}
TRIGGER_LIST = "list-disabled-triggers"
ENABLE_ZPM_DISABLED = "enable-disabled-trigger"
# Only a manually assigned, trigger-local tag is an ownership marker. Never
# use an inherited host/template tag or an automatically discovered tag.
ZPM_DISABLED_TAG = ("disabled-by", "zpm")
TRIGGER_WRITES = ("disable-trigger", "enable-trigger", ENABLE_ZPM_DISABLED)
TRIGGER_ACTIONS = (TRIGGER_LIST, *TRIGGER_WRITES)
SORT_FIELDS = ("date", "host", "severity", "problem", "status", "time-left")
READ_ACTIONS = ("list", TRIGGER_LIST)
ACTIONS = ("list", "close", *CLEANUP_STATUSES, "suppress", "unsuppress", CHANGE_SUPPRESSION, *TRIGGER_ACTIONS)
# Zabbix may apply suppression changes asynchronously. Poll for actual state
# rather than assuming an acknowledged request immediately changed the event.
SUPPRESSION_CHANGE_WAIT_SECONDS = 15.0
SUPPRESSION_CHANGE_POLL_SECONDS = 0.5
SUPPRESSION_CHANGE_WARNING = "Brief unsuppression may trigger alerts; failure may leave events unsuppressed."
# Bound the number of eligible writes; do not silently take the first N.
# The operator must explicitly narrow the selection or increase this limit.
DEFAULT_LIMIT = 100
# Presentation only: matching and JSON reports retain full description text.
DEFAULT_DESCRIPTION_LENGTH = 80
# Closed history is explicitly requested, and bounded by recovery time.
DEFAULT_HISTORY_DAYS = 30
MAX_HISTORY_DAYS = 3650
# Chunk metadata joins to avoid oversized ID lists. The independent response
# size cap also bounds the bytes returned by one request. Neither is the
# maximum number of matching problems.
CHUNK_SIZE = 200
MAX_RESPONSE = 64 * 1024 * 1024

# Exit status is part of the scripting interface; keep values stable for
# cron/Task Scheduler wrappers. SKIPPED distinguishes ineligible/vanished
# events from API failures. LIMIT_EXCEEDED guarantees the batch did not start.
OK, USAGE, SKIPPED, API_FAILURE, LIMIT_EXCEEDED, INTERRUPTED = 0, 2, 3, 4, 5, 130


# ---------------------------------------------------------------------------
# 2. Exceptions, rendering helpers and input validation
# ---------------------------------------------------------------------------

class ApiError(Exception):
    """A request failed or could not be positively confirmed."""


class ConfigError(Exception):
    """Local configuration is missing or invalid."""


# API-provided names and diagnostics are untrusted presentation data. Strip
# control characters in text mode; preserve originals in the escaped JSON.
def safe_text(value: Any) -> str:
    """Keep terminal control sequences out of console diagnostics and tables."""
    return "".join(c if c.isprintable() else " " for c in str(value)).strip()


# Long service names often repeat identifiers; the useful diagnosis is at
# the end. Middle truncation keeps both identity and diagnostic suffix.
# Never modify Problem itself: its full text drives matching and automation.
def display_description(value: str, limit: int | None) -> str:
    """Keep the start and end of long descriptions, including the status suffix."""
    text = safe_text(value)
    if limit is None or len(text) <= limit:
        return text
    available = limit - 3  # Three ASCII characters for the ellipsis.
    left = available // 2
    right = available - left
    return text[:left] + "..." + text[-right:]


# Zabbix IDs arrive as decimal strings. Avoid float conversion and reject
# malformed/zero/out-of-range values before joining metadata or writing.
def valid_id(value: Any) -> bool:
    s = str(value)
    return bool(re.fullmatch(r"[0-9]{1,20}", s)) and 0 < int(s) < 2**64


# Canonicalize leading zeros for equality tests and requests. Both argparse
# and the environment resolver use this same converter.
def id_string(value: Any) -> str:
    if not valid_id(value):
        raise argparse.ArgumentTypeError("Expected a positive Zabbix event ID.")
    return str(int(value))


# API fields may be integers or decimal strings. Python bool is a subclass
# of int, but True is not a valid clock/severity. Preserve unknown data as a
# sentinel rather than silently treating it as healthy or severity zero.
def number(value: Any, default: int = -1) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,20}", value):
        return int(value)
    return default


def iso_date(value: str) -> date:
    """Parse exactly an ISO calendar date, with a specific argument error."""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise argparse.ArgumentTypeError("Use a date in YYYY-MM-DD format, e.g. 2026-11-30.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value} is not a valid calendar date.") from None


def utc_midnight(day: date) -> int:
    # Date arithmetic makes this independent of host timezone, DST, and C
    # library timestamp limits, including on Windows.
    return (day - date(1970, 1, 1)).days * 86400


def comma_values(value, converter):
    """Validate every member of a comma-separated filter (CLI or environment)."""
    parts = [part.strip() for part in value.split(",")]
    # An empty member may be a typo. Do not silently drop it, particularly
    # when the resulting filter could be used by a mutating operation.
    if not all(parts):
        raise argparse.ArgumentTypeError("Empty comma-separated values are not allowed.")
    return [converter(part) for part in parts]


class FilterList(argparse.Action):
    """Accept comma-separated values, successive tokens and repeated options."""
    def __init__(self, option_strings, dest, converter, **kwargs):
        super().__init__(option_strings, dest, nargs="+", **kwargs)
        self.converter = converter

    def __call__(self, parser, namespace, values, option_string=None):
        # PowerShell functions can forward an unquoted comma-separated list
        # as separate argv tokens. Accept both that form and a single quoted
        # string using the same validation as an environment default.
        items = list(getattr(namespace, self.dest) or [])
        try:
            for value in values:
                items.extend(comma_values(value, self.converter))
        except argparse.ArgumentTypeError as exc:
            raise argparse.ArgumentError(self, str(exc)) from None
        setattr(namespace, self.dest, items)


# Relative age and suppression share the unit grammar. The general upper
# bound prevents absurd input; suppression has its own stricter limit.
def duration(value: str) -> int:
    """Compact durations: one integer followed by s/m/h/d/w."""
    m = re.fullmatch(r"([1-9][0-9]{0,8})([smhdw])", value.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError("Use a positive duration such as 30m, 2h, 7d.")
    seconds = int(m[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m[2]]
    if seconds > 3650 * 86400:
        raise argparse.ArgumentTypeError("Duration must not exceed 3650 days.")
    return seconds


# API timestamp zero means indefinite suppression. Accept only the explicit
# literals "0" and "permanent" as aliases; a unit-bearing zero (e.g. 0m)
# is still invalid so an accidentally empty timed duration cannot become
# permanent. Keep the common age-duration parser strictly positive.
def suppress_duration(value: str) -> int:
    if value.strip().lower() in ("0", "permanent"):
        return 0
    seconds = duration(value)
    if seconds > 365 * 86400:
        raise argparse.ArgumentTypeError("Suppression duration must not exceed 365 days.")
    return seconds


# Shared bounded decimal validator. Individual options impose tighter
# limits when appropriate (e.g. timeout).
def positive_int(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,6}", value):
        raise argparse.ArgumentTypeError("Expected a positive integer.")
    return int(value)


# Allow room for the three-character ellipsis; --full-text is the intentional
# unlimited mode.
def history_days(value: str) -> int:
    """Bound the history lookback independently of open-problem age filters."""
    days = positive_int(value)
    if days > MAX_HISTORY_DAYS:
        raise argparse.ArgumentTypeError(f"History must not exceed {MAX_HISTORY_DAYS} days.")
    return days


def description_length(value: str) -> int:
    length = positive_int(value)
    if length < 4:
        raise argparse.ArgumentTypeError("Description length must be at least 4 characters.")
    return length


# Reject blank explicit values instead of dropping a selector and potentially
# broadening a write. An entirely empty environment variable is unset.
def nonempty(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("Empty filters are not allowed.")
    return value.strip()


# ---------------------------------------------------------------------------
# 3. HTTPS and JSON-RPC transport
# ---------------------------------------------------------------------------
# Keep HTTP, credentials and certificate handling here rather than spreading
# them through the classifier or write planner. Reads and writes share the
# same verified transport.

class NoRedirect(HTTPRedirectHandler):
    """Never forward an Authorization header to a redirected destination."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Rpc:
    """Small TLS-verified JSON-RPC client. No retries, especially for writes."""

    def __init__(self, url: str, token: str, ca: str | None, timeout: int, relaxed_ca: bool = False):
        # No plaintext HTTP (bearer token), embedded credentials, query or
        # fragment. Validate the structure, not a hard-coded deployment path.
        try:
            parsed = urlsplit(url)
            port = parsed.port
            if (
                parsed.scheme != "https" or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or not parsed.path
                or any(c.isspace() or not c.isprintable() for c in url)
                or port == 0 or parsed.netloc.endswith(":")
            ):
                raise ValueError
        except ValueError:
            raise ConfigError("Specify an HTTPS Zabbix API endpoint, e.g. https://zabbix.example/api_jsonrpc.php.") from None
        # Bearer tokens must be safe in an HTTP header. Forbid whitespace,
        # control and non-ASCII characters, and never echo the token in errors.
        if not token or len(token) > 1024 or any(not 33 <= ord(c) <= 126 for c in token):
            raise ConfigError("Invalid or missing API token.")
        try:
            # --ca augments normal trust; --relaxed-ca removes only the stricter
            # X.509 extension check. Neither disables certificate verification.
            context = ssl.create_default_context()
            if relaxed_ca:
                # Python 3.13+ enables strict RFC 5280 checks by default.
                # Permit legacy CA extensions while retaining chain trust,
                # hostname and validity checks. Never use CERT_NONE.
                context.verify_flags &= ~ssl.VERIFY_X509_STRICT
            if ca:
                # Add the private CA to normal OS/Python trust; retain hostname checks.
                context.load_verify_locations(cafile=ca)
        except (OSError, ValueError, ssl.SSLError):
            raise ConfigError("Unable to load the custom PEM CA certificate file.") from None
        self.opener = build_opener(HTTPSHandler(context=context), NoRedirect())
        self.url, self.token, self.timeout = url, token, timeout
        self.seq = 0

    # A proxy/server error might echo submitted information. Scrub the actual
    # bearer token and cap diagnostic length instead of dumping HTTP headers.
    def redact(self, message: str) -> str:
        return safe_text(str(message).replace(self.token, "[redacted]"))[:500]

    def call(self, method: str, params: dict | list) -> Any:
        self.seq += 1
        # RPC correlation ID is independent of every Zabbix event ID: require
        # it back to avoid accepting an unrelated reply. Bearer auth is in the
        # header, not a legacy JSON auth property.
        packet = {"jsonrpc": "2.0", "method": method, "params": params, "id": self.seq}
        headers = {"Content-Type": "application/json-rpc", "Accept": "application/json"}
        # apiinfo.version is an unauthenticated method. All other requests
        # retain bearer authentication, TLS validation and the no-redirect rule.
        if method != "apiinfo.version":
            headers["Authorization"] = "Bearer " + self.token
        request = Request(self.url, data=json.dumps(packet).encode("utf-8"),
                          headers=headers, method="POST")
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                # Read one extra byte to detect oversize instead of silently
                # truncating and attempting to parse incomplete JSON.
                raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise ApiError(f"{method}: API response exceeds the safety limit.")
                if response.status != 200:
                    raise ApiError(f"{method}: HTTP {response.status}.")
        # No redirects or implicit retry. A failed mutating request might have
        # reached Zabbix; only the operator can decide to retry after checking.
        except HTTPError as exc:
            raise ApiError(f"{method}: HTTP {exc.code} (redirects are disabled).") from None
        except (URLError, TimeoutError, OSError, ssl.SSLError, HTTPException, ValueError) as exc:
            detail = self.redact(str(exc))
            if "ca cert does not include key usage extension" in detail.casefold():
                detail += " (For a trusted legacy CA, try --relaxed-ca.)"
            raise ApiError(f"{method}: HTTPS request failed: {detail}") from None
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ApiError(f"{method}: invalid JSON response.") from None
        # HTTP 200 is not evidence of valid JSON-RPC/method success. Verify the
        # envelope, correlation ID and presence of a result before returning.
        if not isinstance(data, dict) or data.get("id") != self.seq or data.get("jsonrpc") != "2.0":
            raise ApiError(f"{method}: invalid JSON-RPC response.")
        if "error" in data:
            error = data["error"]
            message = error.get("message", "") if isinstance(error, dict) else ""
            detail = error.get("data", "") if isinstance(error, dict) else ""
            raise ApiError(f"{method}: {self.redact(f'{message} {detail}')}") from None
        if "result" not in data:
            raise ApiError(f"{method}: API response has no result.")
        return data["result"]


# Read methods must return arrays of objects, not arbitrary result shapes.
# Validate centrally rather than trusting each subsequent consumer.
def rows(rpc, method: str, params: dict) -> list[dict]:
    result = rpc.call(method, params)
    if not isinstance(result, list) or not all(isinstance(r, dict) for r in result):
        raise ApiError(f"{method}: expected an array of objects.")
    return result


def by_ids(rpc, method: str, field: str, ids: list[str], params: dict) -> dict[str, dict]:
    """Retrieve metadata in bounded chunks and reject surprising response IDs."""
    ids = sorted(set(ids), key=int)
    result = {}
    for i in range(0, len(ids), CHUNK_SIZE):
        chunk = ids[i:i + CHUNK_SIZE]
        for row in rows(rpc, method, {**params, field: chunk}):
            # Request fields are plural (eventids/triggerids), row IDs singular.
            # Missing rows are possible (permissions or changes), but rows
            # identifying unrequested or duplicate IDs are an error.
            key = str(row.get(field[:-1], ""))
            if key not in chunk or key in result:
                raise ApiError(f"{method}: missing, duplicate or unexpected object ID.")
            result[key] = row
    return result


# ---------------------------------------------------------------------------
# 4. Local problem model and read-side API joins
# ---------------------------------------------------------------------------
# A normalized snapshot, not an object stored by ZPM. State is read from the
# server for each invocation and again before each write. No local object
# mutation can by itself change the Zabbix server.

@dataclass
class Problem:
    event_id: str
    trigger_id: str
    # Visible and technical names can differ. The monitored list includes
    # both forms for explicitly monitored hosts. An ordinary enabled event
    # must not match only a disabled host involved in a multi-host trigger.
    hosts: list[str]
    technical_hosts: list[str]
    monitored_hosts: list[str]
    problem: str
    severity: int
    clock: int
    status: str
    # These are capability/evidence flags, not requests to change state.
    # Separate them from category: suppressed may mean maintenance-only,
    # and disabled-trigger may still prohibit manual closing.
    manual_close: bool
    manual_suppression: bool
    reason: str = ""
    # None means the expiry could not be established; zero is the API's
    # indefinite suppression sentinel. Keep this keyword-only so positional
    # construction of historical rows cannot accidentally bind to it.
    suppress_until: int | None = field(default=None, kw_only=True)
    # Internal evidence for duration changes: only a single verified manual
    # suppression with a known expiry is safe to remove and reapply. Keep
    # this separate from manual_suppression, which serves ordinary unsuppress.
    suppression_state: str = field(default="unknown", kw_only=True)
    suppression_owner: str | None = field(default=None, kw_only=True)

    # Produce a fresh serializable row; outcome fields belong to the result,
    # not the original domain object used for revalidation.
    def output(self, now: int) -> dict:
        result = asdict(self)
        # Preserve the JSON schema of non-suppressed rows. Only suppressed
        # rows acquire expiry metadata, independent of display formatting.
        expiry = result.pop("suppress_until")
        result.pop("suppression_state")
        result.pop("suppression_owner")
        if self.status == "suppressed":
            result["suppress_until"] = expiry
            result["suppress_until_utc"] = timestamp_utc(expiry) if expiry is not None else None
        result["severity_name"] = SEVERITIES[self.severity] if 0 <= self.severity <= 5 else "Unknown"
        result["started_utc"] = (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=self.clock)).isoformat() if self.clock > 0 else None
        result["age_seconds"] = max(0, now - self.clock) if self.clock > 0 else None
        return result


@dataclass
class ResolvedProblem(Problem):
    # Historical rows are read-only and use the original problem event rather
    # than the OK/recovery event for name, severity and filters. Keep historical
    # fields separate so existing open-problem JSON is unchanged.
    recovery_event_id: str = ""
    resolved_clock: int = 0

    def output(self, now: int) -> dict:
        result = super().output(now)
        resolved = result.pop("resolved_clock")
        result["resolved_utc"] = timestamp_utc(resolved)
        result["duration_seconds"] = resolved - self.clock if self.clock > 0 and resolved >= self.clock else None
        return result


def timestamp_utc(epoch: int) -> str | None:
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=epoch)).isoformat() if 0 < epoch <= 253402300799 else None


# Restrict projection to metadata needed by selection and write policy.
# source=0/object=0 refer to trigger-sourced trigger events; recent=False
# requests unresolved problems. r_eventid is checked again by classify().
PROBLEM_QUERY = {
    "source": 0, "object": 0, "recent": False,
    "output": ["eventid", "objectid", "name", "clock", "severity", "r_eventid", "suppressed", "acknowledged"],
    "selectSuppressionData": ["userid", "maintenanceid", "suppress_until"],
}
# event.get supplies host names/status together with event->trigger identity.
# value=1 restricts the query to problem events rather than recovery events.
EVENT_QUERY = {"source": 0, "object": 0, "value": 1, "output": ["eventid", "objectid"],
               "selectHosts": ["hostid", "host", "name", "status"]}
# trigger.get provides current trigger configuration and associated host/item
# states. Compare the independent host views for cleanup operations that
# require verified complete metadata.
TRIGGER_QUERY = {"output": ["triggerid", "status", "manual_close"],
                 "selectItems": ["itemid", "status"],
                 "selectHosts": ["hostid", "status"]}


def known_states(objects: Any, id_field: str) -> dict[str, str] | None:
    """Return only explicit, complete status metadata; don't infer disabled from absence."""
    # An empty/missing list is unknown, not proof all objects are disabled.
    # Avoid the vacuously-true all([]) wrongly authorizing host cleanup.
    if not isinstance(objects, list) or not objects:
        return None
    result = {}
    for obj in objects:
        if not isinstance(obj, dict) or not valid_id(obj.get(id_field)) or str(obj.get("status")) not in ("0", "1"):
            return None
        key = str(obj[id_field])
        if key in result:
            return None
        result[key] = str(obj["status"])
    return result


# ---------------------------------------------------------------------------
# 5. Classification policy: unavailable is not disabled
# ---------------------------------------------------------------------------
# ZPM presents ONE category according to the ordered checks below:
#   unknown/open identity failure -> unavailable
#   explicitly disabled trigger  -> disabled-trigger
#   verified all disabled hosts  -> disabled-host
#   verified disabled item(s)    -> disabled-item
#   ordinary monitored events    -> suppressed > acknowledged > active
# Missing metadata may mean insufficient permission, changed configuration or
# a race between calls. None of these is proof of disablement; unavailable is
# displayable/filterable but cannot be mutated.

def suppression_expiry(data: Any) -> int | None:
    """Return the latest reported expiry, or zero for indefinite suppression."""
    # Zabbix can independently suppress one event via manual suppression
    # and maintenance windows. It remains suppressed until the last of the
    # reported suppressions expires; any permanent one takes precedence.
    # Missing/malformed metadata is not evidence that suppression is permanent.
    if not isinstance(data, list) or not data:
        return None
    expiries = [number(entry.get("suppress_until")) if isinstance(entry, dict) else -1
                for entry in data]
    if 0 in expiries:
        return 0
    if any(not 0 < expiry <= 253402300799 for expiry in expiries):
        return None
    return max(expiries)


def classify(p: dict, event: dict, trigger: dict) -> Problem:
    """Use the GUI editions' category precedence; fail closed on missing metadata."""
    # Preserve available host names even if status/trigger metadata is missing
    # so the listing can explain unavailable problems instead of hiding them.
    raw_hosts = event.get("hosts", [])
    hs = [h for h in raw_hosts if isinstance(h, dict)] if isinstance(raw_hosts, list) else []
    names = sorted({str(h["name"]) for h in hs if h.get("name")})
    technical = sorted({str(h["host"]) for h in hs if h.get("host")})
    monitored = sorted({str(h[k]) for h in hs if str(h.get("status")) == "0"
                        for k in ("host", "name") if h.get(k)})
    items = known_states(trigger.get("items"), "itemid")
    event_hosts = known_states(raw_hosts, "hostid")
    trigger_hosts = known_states(trigger.get("hosts"), "hostid")
    # Two independent views must agree before inferring all hosts are disabled
    # or allowing cleanup based on item status. A mixed-host trigger is not a
    # disabled-host cleanup candidate.
    verified_hosts = event_hosts is not None and event_hosts == trigger_hosts
    # Only explicit 0/1 flags count as known; missing suppression state must
    # not be coerced to false and misclassified as active.
    flags_valid = str(p.get("suppressed")) in ("0", "1") and str(p.get("acknowledged")) in ("0", "1")
    trigger_id = str(p.get("objectid", ""))
    status = "unavailable"
    reason = ""
    # Verify open status and the identity join first; a mismatched/inaccessible
    # trigger must not become an actionable candidate.
    if str(p.get("r_eventid")) != "0":
        reason = "Problem is no longer verifiably open."
    elif not valid_id(trigger_id) or str(event.get("objectid")) != trigger_id or str(trigger.get("triggerid")) != trigger_id:
        reason = "Event or trigger is inaccessible."
    # Trigger disablement has precedence over host/item disablement. Once
    # event/trigger IDs agree it is sufficient category evidence; eligibility
    # separately checks manual-close capability.
    elif str(trigger.get("status")) == "1":
        status = "disabled-trigger"
        reason = "Trigger is explicitly disabled."
    elif str(trigger.get("status")) != "0":
        reason = "Trigger status is unavailable."
    # A multi-host trigger requires EVERY associated host to be explicitly
    # disabled for disabled-host cleanup. For ordinary monitored events the
    # following checks need a known host view and a monitored host.
    elif verified_hosts and all(s == "1" for s in event_hosts.values()):
        status = "disabled-host"
        reason = "All associated hosts are explicitly disabled."
    elif event_hosts is None or not monitored:
        reason = "Host status could not be verified."
    # Without a complete item view we cannot distinguish enabled monitoring
    # from an orphaned item. Disabled-item cleanup needs consistent host views.
    elif items is None:
        reason = "Trigger item metadata is inaccessible or incomplete."
    elif "1" in items.values():
        if verified_hosts:
            status = "disabled-item"
            count = sum(s == "1" for s in items.values())
            reason = f"{count} of {len(items)} associated trigger items explicitly disabled."
        else:
            reason = "Disabled items detected, but associated host metadata could not be verified."
    elif not flags_valid:
        reason = "Suppression or acknowledgement state is unavailable."
    else:
        status = "suppressed" if str(p["suppressed"]) == "1" else "acknowledged" if str(p["acknowledged"]) == "1" else "active"
    # Suppressed alone cannot distinguish manual suspension from maintenance.
    # A verified user ID and non-maintenance entry are evidence of manual
    # suppression. Unsuppress requires this evidence, leaving maintenance alone.
    suppression_data = p.get("suppression_data")
    manual_suppression = isinstance(suppression_data, list) and any(
        isinstance(s, dict) and valid_id(s.get("userid")) and str(s.get("maintenanceid", "0")) == "0"
        for s in suppression_data
    )
    expiry = suppression_expiry(suppression_data) if status == "suppressed" else None
    # Missing metadata must not be mistaken for an empty suppression list.
    # Reject overlapping maintenance or multiple manual entries: removing one
    # might not let the event become unsuppressed, and changing another user's
    # newer suppression during this multi-request operation is undesirable.
    suppression_state = "unknown"
    suppression_owner = None
    if isinstance(suppression_data, list):
        if not suppression_data:
            suppression_state = "none"
        elif (len(suppression_data) == 1 and manual_suppression
              and str(suppression_data[0].get("maintenanceid")) == "0" and expiry is not None):
            suppression_state = "manual"
            suppression_owner = str(suppression_data[0]["userid"])
        else:
            suppression_state = "other"
    # Age/date selection uses the original problem start time, not when
    # acknowledged or when its trigger was disabled.
    clock = number(p.get("clock"))
    # Reject nonsensical timestamps, including those datetime cannot represent.
    if not 0 < clock <= 253402300799:
        clock = 0
    return Problem(str(p["eventid"]), trigger_id, names, technical, monitored,
                   str(p.get("name", "")), number(p.get("severity")), clock,
                   status, str(trigger.get("manual_close")) == "1", manual_suppression, reason,
                   suppress_until=expiry, suppression_state=suppression_state,
                   suppression_owner=suppression_owner)


# ---------------------------------------------------------------------------
# 6. Read-only snapshot construction
# ---------------------------------------------------------------------------

def snapshot(rpc, event_ids: list[str] | None = None, *,
             include_recent: bool = False, include_open: bool = True) -> list[Problem]:
    """Read one recent/open problem snapshot, optionally limited to exact IDs.

    Zabbix retains recovered rows in problem.get only for its configured
    OK-display period. The GUI editions use this source for Resolved.
    Combining active and resolved needs one problem.get, not an archive scan.
    Mutation callers use the unchanged unresolved-only defaults.
    """
    # Explicitly empty IDs mean no candidates, not an unfiltered call. Copy
    # the template so a targeted pre-write request cannot pollute later reads.
    query = dict(PROBLEM_QUERY)
    if include_recent:
        query["recent"] = True
        query["output"] = [*PROBLEM_QUERY["output"], "r_clock"]
    if event_ids is not None:
        if not event_ids:
            return []
        query["eventids"] = event_ids
    problems = rows(rpc, "problem.get", query)
    seen = set()
    for p in problems:
        eid = str(p.get("eventid", ""))
        if not valid_id(eid) or eid in seen or (event_ids is not None and eid not in event_ids):
            raise ApiError("problem.get: invalid, duplicate or unexpected event ID.")
        seen.add(eid)
    # A positive, distinct recovery ID identifies a recovered problem.
    # Do not reclassify it using today's disabled host/item/trigger state.
    # Keep the open and recent groups disjoint before retrieving metadata.
    recent = [p for p in problems if include_recent and valid_id(p.get("r_eventid"))
              and str(p["r_eventid"]) != str(p["eventid"])]
    recent_ids = {str(p["eventid"]) for p in recent}
    problems = [p for p in problems if str(p["eventid"]) not in recent_ids] if include_open else []
    seen = {str(p["eventid"]) for p in [*problems, *recent]}
    # Join metadata by stable numeric identity, not display names. An absent
    # row stays absent; classify() turns it into unavailable rather than
    # guessing or inventing status values.
    events = by_ids(rpc, "event.get", "eventids", list(seen), EVENT_QUERY)
    triggers = by_ids(rpc, "trigger.get", "triggerids",
                      [str(p["objectid"]) for p in problems if valid_id(p.get("objectid"))],
                      TRIGGER_QUERY)
    result = [classify(p, events.get(str(p["eventid"]), {}), triggers.get(str(p.get("objectid")), {}))
              for p in problems]
    for p in recent:
        metadata = events.get(str(p["eventid"]), {})
        # r_clock is on the same problem record, so no archive query or
        # separate recovery event lookup is necessary.
        result.append(recovered_problem(p, metadata, number(p.get("r_clock"), 0), "resolved"))
    # Stable newest-first ordering for text/JSON/plan; numeric ID breaks ties.
    # The write cap is checked separately, never by truncating this list.
    return sorted(result, key=lambda p: (p.clock, int(p.event_id)), reverse=True)


def recovered_problem(event: dict, metadata: dict, recovered: int, status: str) -> ResolvedProblem:
    """Normalize both read-only recovery sources without using current trigger state."""
    start = number(event.get("clock"), 0)
    if not 0 < start <= 253402300799:
        start = 0
    if not 0 < recovered <= 253402300799 or (start and recovered < start):
        recovered = 0
    raw_hosts = metadata.get("hosts", [])
    hosts = [h for h in raw_hosts if isinstance(h, dict)] if isinstance(raw_hosts, list) else []
    names = sorted({str(h["name"]) for h in hosts if h.get("name")})
    technical = sorted({str(h["host"]) for h in hosts if h.get("host")})
    return ResolvedProblem(str(event["eventid"]), str(event.get("objectid", "")),
                           names, technical, [], str(event.get("name", "")),
                           number(event.get("severity")), start, status, False, False,
                           "" if recovered else "Recovery event timestamp could not be retrieved.",
                           str(event["r_eventid"]), recovered)


# Historical events live in event.get. problem.get only retains recent
# closed problems for the server-configured display period, so querying it
# with recent=True is not a complete historical lookup.
# References: https://www.zabbix.com/documentation/current/en/manual/api/reference/event/get
#             https://www.zabbix.com/documentation/current/en/manual/api/reference/event/object
# problem_time_from/till selects problem events whose lifetime overlaps the
# requested interval (not just events created within it). A positive r_eventid
# proves a resolution exists; resolve its clock separately. This includes
# long-running problems resolved recently, and avoids treating recovery events
# themselves as problem rows. Current trigger/host disablement is irrelevant to
# the historic category, so no trigger.get eligibility data is requested.
def closed_snapshot(rpc, a: argparse.Namespace, now: int) -> list[ResolvedProblem]:
    # None deliberately means no implicit recovery-time limit: a date range
    # or explicit event IDs already define the requested scope. The previous
    # unconditional 30-day intersection hid older resolved events.
    since = max(0, now - a.history_days * 86400) if a.history_days is not None and not a.event_id else None
    query = {"source": 0, "object": 0, "value": 1,
             "output": ["eventid", "objectid", "name", "clock", "severity", "r_eventid", "value"],
             "selectHosts": ["hostid", "host", "name", "status"]}
    if a.event_id:
        # Explicit IDs are already a bounded query; find retained historical
        # events regardless of how long ago they resolved.
        query["eventids"] = a.event_id
    elif since is not None:
        query.update(problem_time_from=since, problem_time_till=now)
    # time_from/time_till bound the creation/start time, unlike problem_time_*
    # which bounds lifetime overlap. Push the user's explicit start bounds
    # into the API, rather than requesting all retained history and filtering
    # locally. The original filters are still checked locally. API time_till
    # is inclusive, while our internal end-of-day bound is exclusive.
    if a.date_from_epoch is not None:
        if a.date_from_epoch > now:
            return []
        query["time_from"] = max(0, a.date_from_epoch)
    if a.date_to_epoch is not None:
        if a.date_to_epoch <= 0:
            return []
        query["time_till"] = min(now, a.date_to_epoch - 1)
    if a.newer_than is not None:
        # A relative lower bound is as selective as --from. Intersect both
        # start-time ranges before requesting retained historical events.
        query["time_from"] = max(query.get("time_from", 0), now - a.newer_than)
        query["time_till"] = min(query.get("time_till", now), now)
        if a.older_than is not None:
            query["time_till"] = min(query["time_till"], now - a.older_than)
        if query["time_from"] > query["time_till"]:
            return []
    candidates = rows(rpc, "event.get", query)
    closed = []
    seen = set()
    for event in candidates:
        eid = str(event.get("eventid", ""))
        if not valid_id(eid) or eid in seen or (a.event_id and eid not in a.event_id):
            raise ApiError("event.get: invalid, duplicate or unexpected historical event ID.")
        seen.add(eid)
        rid = str(event.get("r_eventid", ""))
        if str(event.get("value")) == "1" and valid_id(rid) and rid != eid:
            closed.append(event)
    recoveries = by_ids(rpc, "event.get", "eventids", [str(e["r_eventid"]) for e in closed],
                        {"source": 0, "object": 0, "output": ["eventid", "clock"]})
    result = []
    for event in closed:
        rid = str(event["r_eventid"])
        recovered = number(recoveries.get(rid, {}).get("clock"), 0)
        problem = recovered_problem(event, event, recovered, "closed")
        # Recheck the actual recovery interval, if visible. A missing
        # timestamp stays unknown; the original overlap query bounds the
        # problem lifetime. A recovery ID alone never authorizes a write.
        if since is not None and problem.resolved_clock and not since <= problem.resolved_clock <= now:
            continue
        result.append(problem)
    return result


# ---------------------------------------------------------------------------
# Demo transport: deliberately in-memory and independent of credentials
# ---------------------------------------------------------------------------

class DemoRpc:
    """Simulate the subset of Zabbix API used by ZPM, never send a request.

    Return ordinary problem/event/trigger data so the normal join, category
    classification, filtering, preview, mutation safety and display code is
    exercised rather than bypassed by preformatted demo rows. Sample dates
    are relative to invocation so recent/history and age filters stay useful.
    Mutation results exist only inside this object until the process exits.
    """
    OK_PERIOD = 300
    # (host, description, severity, state, age in seconds, extra)
    # extra: recovery age (resolved/closed) or seconds left (suppressed),
    # zero for permanent and -1 for a maintenance-only suppression.
    # One row per non-suppressed status plus the different suppression
    # scenarios: all colours are visible in a typical terminal without paging.
    FIXTURES = (
        ("demo-web01", "HTTP response time is too high", 2, "active", 180, 0),
        ("demo-web02", "TLS certificate expires in less than 30 days", 1, "acknowledged", 22000, 0),
        ("demo-nas02", "UPS is not detected", 3, "suppressed", 48000, 3 * 86400),
        ("demo-dns01", "DNSSEC is disabled", 2, "suppressed", 86400, 0),
        ("demo-dns02", "DNSSEC is disabled", 2, "suppressed", 90000, 7 * 3600),
        ("demo-db02", "PostgreSQL: Backup job failed", 4, "suppressed", 94000, 25 * 60),
        ("demo-app02", "Maintenance: Application health check failed", 2, "suppressed", 100000, -1),
        ("demo-backup", "Backup service: Last run did not complete", 3, "disabled-trigger", 172800, 0),
        ("demo-retired", "Windows: Zabbix agent is not available", 4, "disabled-host", 259200, 0),
        ("demo-router", "Interface eth2: Link down", 2, "disabled-item", 380000, 0),
        ("demo-legacy", "Unknown trap received", 0, "unavailable", 420000, 0),
        ("demo-nas03", "Disk I/O latency above threshold", 4, "resolved", 550, 60),
        ("demo-nas04", "Storage pool is degraded", 5, "closed", 8 * 86400, 2 * 86400),
    )

    def __init__(self):
        self.now = int(time.time())
        self.problems: dict[str, dict] = {}
        self.events: dict[str, dict] = {}
        self.triggers: dict[str, dict] = {}
        self.recoveries: dict[str, dict] = {}
        self.next_recovery = 98000000
        for i, (host, description, severity, status, age, extra) in enumerate(self.FIXTURES, 1):
            eid, tid, hid = str(97000000 + i), str(96000000 + i), str(95000000 + i)
            host_status = "1" if status == "disabled-host" else "0"
            event = {"eventid": eid, "objectid": tid, "name": description, "clock": str(self.now-age),
                     "severity": str(severity), "r_eventid": "0", "suppressed": "0",
                     "acknowledged": "1" if status == "acknowledged" else "0", "suppression_data": []}
            if status == "suppressed":
                event["suppressed"] = "1"
                event["suppression_data"] = [self.suppression(self.now + extra if extra > 0 else self.now + 3600 if extra < 0 else 0,
                                                            maintenance=extra < 0)]
            self.problems[eid] = event
            self.events[eid] = {"eventid": eid, "objectid": tid, "hosts": [
                {"hostid": hid, "host": host, "name": host, "status": host_status}]}
            if status != "unavailable":
                self.triggers[tid] = {"triggerid": tid, "status": "1" if status == "disabled-trigger" else "0",
                                      "manual_close": "1", "description": description, "priority": str(severity),
                                      "hosts": [{"hostid": hid, "host": host, "name": host, "status": host_status}],
                                      "items": [{"itemid": str(94000000+i), "status": "1" if status == "disabled-item" else "0"}]}
            if status in RECOVERED_STATUSES:
                self.recover(event, self.now-extra)

        # A disabled trigger lacking any event demonstrates why a trigger
        # inventory cannot be assembled from the outstanding-problem list.
        self.triggers["96000014"] = {"triggerid": "96000014", "status": "1",
            "description": "Legacy service is not running", "priority": "2",
            "hosts": [{"hostid": "95000014", "host": "demo-legacy", "name": "demo-legacy", "status": "0"}]}
        # Show both ordinary disabled triggers and one that ZPM can undo.
        for trigger in self.triggers.values():
            trigger["tags"] = [{"tag": "component", "value": "demo", "automatic": "1"}]
        self.triggers["96000008"]["tags"].append(
            {"tag": ZPM_DISABLED_TAG[0], "value": ZPM_DISABLED_TAG[1], "automatic": "0"})

    @staticmethod
    def suppression(expiry: int, maintenance: bool = False) -> dict:
        return {"userid": "0" if maintenance else "1", "maintenanceid": "1" if maintenance else "0", "suppress_until": str(expiry)}

    def recover(self, event: dict, clock: int):
        self.next_recovery += 1
        rid = str(self.next_recovery)
        event.update(r_eventid=rid, r_clock=str(clock), suppressed="0", suppression_data=[])
        self.recoveries[rid] = {"eventid": rid, "clock": str(clock)}

    @staticmethod
    def selected_rows(table: dict[str, dict], ids=None) -> list[dict]:
        # Return fresh copies like independent RPC responses. Explicit empty
        # ID lists remain empty instead of becoming unfiltered queries.
        return deepcopy([table[i] for i in (table if ids is None else ids) if i in table])

    def call(self, method: str, params: dict):
        if method == "apiinfo.version":
            return "8.0.1"
        if method == "settings.get":
            return {"ok_period": str(self.OK_PERIOD)}
        if method == "problem.get":
            cutoff = int(time.time()) - self.OK_PERIOD
            visible = {eid:p for eid,p in self.problems.items() if p["r_eventid"] == "0" or
                       (params.get("recent") and number(p.get("r_clock"), 0) >= cutoff)}
            return self.selected_rows(visible, params.get("eventids"))
        if method == "trigger.get":
            result = self.selected_rows(self.triggers, params.get("triggerids"))
            status = params.get("filter", {}).get("status")
            return [row for row in result if status is None or row["status"] == str(status)]
        if method == "trigger.update":
            tid, status = str(params.get("triggerid")), str(params.get("status"))
            if tid not in self.triggers or status not in ("0", "1"):
                raise ApiError("Demo: unsupported trigger update.")
            if "tags" in params:
                # Automatic discovery tags are not writable. Simulate the
                # server retaining them and replacing only manually set tags.
                existing = self.triggers[tid]["tags"]
                automatic = [tag for tag in existing if str(tag["automatic"]) == "1"]
                auto_pairs = {(tag["tag"], tag["value"]) for tag in automatic}
                self.triggers[tid]["tags"] = automatic + [
                    {"tag": tag["tag"], "value": tag["value"], "automatic": "0"}
                    for tag in params["tags"] if (tag["tag"], tag["value"]) not in auto_pairs]
            self.triggers[tid]["status"] = status
            return {"triggerids": [tid]}
        if method == "event.get":
            output = params.get("output", [])
            if "r_eventid" in output:
                history = {eid:{**problem, **self.events[eid], "value":"1"}
                           for eid,problem in self.problems.items()}
                result = []
                for event in self.selected_rows(history, params.get("eventids")):
                    start = number(event.get("clock"), 0)
                    end = number(event.get("r_clock"), int(time.time()))
                    # Zabbix selects closed-history candidates based on both
                    # lifetime overlap and the original event start bounds.
                    if (end < params.get("problem_time_from", 0) or start > params.get("problem_time_till", self.now)
                            or not params.get("time_from", 0) <= start <= params.get("time_till", self.now)):
                        continue
                    result.append(event)
                return result
            if "clock" in output:
                return self.selected_rows(self.recoveries, params.get("eventids"))
            return self.selected_rows(self.events, params.get("eventids"))
        if method == "event.acknowledge":
            # Simulate exactly the requested event, not host-wide changes. The
            # normal execute() path has already validated eligibility and scope.
            ids = params.get("eventids", [])
            action = number(params.get("action")) & ~4  # ignore the message bit
            if len(ids) != 1 or ids[0] not in self.problems or action not in (1, 32, 64):
                raise ApiError("Demo: unsupported acknowledgement request.")
            event = self.problems[ids[0]]
            if event["r_eventid"] != "0":
                raise ApiError("Demo: the event is already recovered.")
            if action == 1:
                self.recover(event, int(time.time()))
            elif action == 32 and event["suppressed"] == "0":
                event.update(suppressed="1", suppression_data=[self.suppression(number(params["suppress_until"]))])
            elif action == 64:
                kept = [entry for entry in event["suppression_data"] if entry["maintenanceid"] != "0"]
                event.update(suppressed="1" if kept else "0", suppression_data=kept)
            return {"eventids": list(ids)}
        raise ApiError(f"Unsupported demo API operation: {method}.")


# ---------------------------------------------------------------------------
# 7. Filter semantics: wildcard, partial or explicit regex
# ---------------------------------------------------------------------------
# One matching mode applies to host, problem, status and severity selectors.
# Defaults are the familiar
# shell-style * (zero or more chars) and ? (one char), but unlike fnmatch's
# bracket syntax, all other characters are escaped. E.g. nas1.example.test and
# Windows FS [D:] contain ordinary dots/brackets. Regex is opt-in. Partial
# mode is substring matching for plain text; explicitly supplied wildcards
# still describe the entire matching value. Other inputs (API URL, comment,
# event IDs, dates) are not text patterns.

def compile_text_pattern(pattern: str, regex_mode: bool) -> re.Pattern[str]:
    """Default wildcards are just * and ?; all other characters are literal."""
    if regex_mode:
        return re.compile(pattern, re.IGNORECASE)
    # Translate only the two wildcard chars; re.escape prevents dots/brackets
    # etc. acquiring regex meaning. Casefold the pattern and candidate for
    # wildcard/partial; regex uses Python's own IGNORECASE semantics.
    expression = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c)
                         for c in pattern.casefold())
    return re.compile(expression, re.DOTALL)


def compile_filter_pattern(pattern: str, partial: bool, regex_mode: bool) -> re.Pattern[str] | None:
    """Resolve a single expression after the shared matching mode is chosen."""
    # Partial mode is a convenience for plain text, not a switch that
    # disables the familiar wildcard syntax. In a mixed invocation, each
    # filter may express its own wildcard boundaries without changing the
    # other filters. Regex mode always keeps its own syntax and search rules.
    if partial and not regex_mode and "*" not in pattern and "?" not in pattern:
        return None
    return compile_text_pattern(pattern, regex_mode)


def matches(text: str, pattern: str, compiled: re.Pattern[str] | None,
            regex_mode: bool) -> bool:
    # Matching mode is resolved and patterns compiled once, then reused for
    # the initial selection and every pre-write recheck. None is partial mode.
    if compiled is None:
        return pattern.casefold() in text.casefold()
    # Explicit regex mode uses normal search semantics: a bare expression
    # may match anywhere, without artificial leading/trailing .*.
    # Regex users can use anchors for exact or prefix matches. Wildcards
    # match the entire value, even when partial mode is the default, so
    # explicit prefix/suffix patterns retain their intended boundaries.
    if regex_mode:
        return compiled.search(text) is not None
    return compiled.fullmatch(text.casefold()) is not None


def split_filter_patterns(value: str, regex_mode: bool) -> list[str]:
    """Split comma lists without breaking regex groups, classes or quantifiers."""
    if not regex_mode:
        return value.split(",")
    # A comma at the top level separates two filter patterns; a comma in
    # e.g. disabled-.{4,7} is part of the expression. Leave regex syntax
    # validation to re.compile rather than treating a bad expression as a
    # set of unrelated selectors.
    parts = []
    start = depth = 0
    escaped = in_class = in_braces = False
    class_first = class_negated = False
    for i, char in enumerate(value):
        if escaped:
            escaped = False
            if in_class:
                class_first = False
        elif char == "\\":
            escaped = True
        elif in_class:
            if char == "]" and not class_first:
                in_class = False
            elif char == "^" and class_first and not class_negated:
                class_negated = True
            else:
                class_first = False
        elif char == "[":
            in_class = class_first = True
            class_negated = False
        elif char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "{":
            in_braces = True
        elif char == "}":
            in_braces = False
        elif char == "," and not depth and not in_braces:
            parts.append(value[start:i])
            start = i + 1
    parts.append(value[start:])
    return parts


def expand_status_patterns(values: list[str], partial: bool, regex_mode: bool) -> list[str]:
    """Resolve status expressions to recognised categories before any API call."""
    expanded = []
    for value in values:
        for part in split_filter_patterns(value, regex_mode):
            pattern = part.strip()
            if not pattern:
                raise argparse.ArgumentTypeError("Empty comma-separated values are not allowed.")
            # "any" is a selection alias, not a new problem state. Expand
            # the exact token in every matching mode, then validate any
            # remaining list members normally. Do not add a palette or a
            # fake status to the API/JSON model.
            if pattern.casefold() == "any":
                expanded.extend(STATUSES)
                continue
            # Keep the old ambiguity guard for an exact, bare disabled.
            # An explicit wildcard or partial/regex mode expresses intent.
            if not (partial or regex_mode) and pattern.casefold() == "disabled":
                raise argparse.ArgumentTypeError("Ambiguous status disabled; use disabled* to select all disabled categories, or specify disabled-trigger, disabled-host or disabled-item.")
            try:
                compiled = compile_filter_pattern(pattern, partial, regex_mode)
                matching = [status for status in STATUSES if matches(status, pattern, compiled, regex_mode)]
            except (re.error, OverflowError, RecursionError) as exc:
                raise argparse.ArgumentTypeError(f"Invalid status pattern {pattern!r}: {exc}.") from None
            # Reject every unmatched member rather than silently dropping
            # it or treating an empty expansion as an unfiltered write.
            if not matching:
                raise argparse.ArgumentTypeError(f"Status pattern {pattern!r} matches no recognised status. Valid statuses: " + ", ".join(STATUSES) + "; any selects all statuses.")
            expanded.extend(matching)
    # Preserve explicit list order while removing overlaps. The remaining
    # code sees only canonical names: recovery/history and write eligibility
    # checks cannot be bypassed by expressing a category as a pattern.
    return list(dict.fromkeys(expanded))


def expand_severity_patterns(values: list[str], partial: bool, regex_mode: bool) -> list[int]:
    """Resolve severity names/patterns to Zabbix's numeric severity indexes."""
    expanded = []
    for value in values:
        for part in split_filter_patterns(value, regex_mode):
            pattern = part.strip()
            if not pattern:
                raise argparse.ArgumentTypeError("Empty comma-separated values are not allowed.")
            # Numeric IDs remain exact in every matching mode. Patterns
            # match names, not digit strings. Preserve the legacy separator
            # aliases for the one built-in multiword severity name.
            if re.fullmatch(r"[0-5]", pattern):
                expanded.append(int(pattern))
                continue
            if not regex_mode:
                name_pattern = pattern.replace("_", " ").replace("-", " ")
            elif pattern.casefold() in ("not_classified", "not-classified"):
                name_pattern = "Not classified"
            else:
                # Do not rewrite regex operators, character classes or escapes.
                name_pattern = pattern
            try:
                compiled = compile_filter_pattern(name_pattern, partial, regex_mode)
                matching = [i for i, name in enumerate(SEVERITIES)
                            if matches(name, name_pattern, compiled, regex_mode)]
            except (re.error, OverflowError, RecursionError) as exc:
                raise argparse.ArgumentTypeError(f"Invalid severity pattern {pattern!r}: {exc}.") from None
            # A typo must not be dropped from a mixed selection, especially
            # when the same filters may subsequently authorise a write.
            if not matching:
                raise argparse.ArgumentTypeError(f"Severity pattern {pattern!r} matches no recognised severity. Use 0-5 or a Zabbix severity name: " + ", ".join(SEVERITIES) + ".")
            expanded.extend(matching)
    return list(dict.fromkeys(expanded))


# Selection answers "is this part of the requested scope?", not "is mutation
# allowed?". Distinct filter types intersect (AND); repeated statuses,
# severities and event IDs are OR within their type. Category cleanup adds an
# intrinsic category filter. Keep this function side-effect free: it is used
# both on the initial snapshot and during each pre-write revalidation.
def selected(p: Problem, a: argparse.Namespace, now: int) -> bool:
    if a.action in CLEANUP_STATUSES and p.status != CLEANUP_STATUSES[a.action]:
        return False
    if a.action == CHANGE_SUPPRESSION and p.status != "suppressed":
        return False
    if a.event_id and p.event_id not in a.event_id:
        return False
    if a.host:
        # Enabled events use verified monitored hosts, not disabled host names.
        names = p.monitored_hosts if p.status in ("active", "acknowledged", "suppressed") else p.hosts + p.technical_hosts
        if not any(matches(h, a.host, a.host_pattern, a.regex) for h in names):
            return False
    if a.problem and not matches(p.problem, a.problem, a.problem_pattern, a.regex):
        return False
    if a.severity and p.severity not in a.severity:
        return False
    if a.status and p.status not in a.status:
        return False
    # Unknown start timestamp cannot satisfy an age/date constraint. Relative
    # age is reevaluated against the clock during revalidation; absolute date
    # bounds are the inclusive UTC range calculated by parse().
    if a.older_than is not None and (p.clock <= 0 or now - p.clock < a.older_than):
        return False
    # Newer-than is an inclusive maximum age. Unknown or future start times
    # cannot prove that the event started within the requested past interval.
    if a.newer_than is not None and (p.clock <= 0 or not 0 <= now - p.clock <= a.newer_than):
        return False
    if a.date_from is not None and (p.clock <= 0 or p.clock < a.date_from_epoch):
        return False
    # The upper bound is exclusive midnight after the requested inclusive
    # calendar date, so every second in the end date is included.
    if a.date_to is not None and (p.clock <= 0 or p.clock >= a.date_to_epoch):
        return False
    return True


# ---------------------------------------------------------------------------
# 8. Independent write eligibility and request construction
# ---------------------------------------------------------------------------
# Matching does not imply eligibility. Preserve the distinction so dry-run
# reports can explain both what was selected and why a mutation is withheld.
# New actions require explicit eligibility rules and must remain subject to
# execute() revalidation and the batch safety limit.

def ineligible(p: Problem, action: str) -> str:
    """An empty reason means the event is eligible for this action."""
    if p.status in RECOVERED_STATUSES:
        return "Resolved and closed problems are read-only."
    if p.status == "unavailable":
        return p.reason or "Problem state is unavailable."
    # Ordinary close/suppress/unsuppress must stay away from disabled classes.
    # Category-specific cleanup must match its configured class and still
    # satisfy the manual-close capability rule.
    if action in CLEANUP_STATUSES:
        if p.status != CLEANUP_STATUSES[action]:
            return "Problem no longer belongs to the selected disabled category."
    elif p.status in CLEANUP_STATUSES.values():
        switch = next(name for name, category in CLEANUP_STATUSES.items() if category == p.status)
        return f"Use --{switch} for {p.status} problems."
    # Closing permission is independent of trigger disablement. Do not edit
    # trigger configuration to bypass a lack of manual-close capability.
    if action in CLOSE_ACTIONS and not p.manual_close:
        return "Trigger does not allow manual closing."
    if action == "suppress" and p.status == "suppressed":
        return "Problem is already suppressed; use --change-suppression-duration to change its duration."
    if action == CHANGE_SUPPRESSION:
        if p.status != "suppressed":
            return "Problem is not suppressed."
        if p.suppression_state != "manual":
            return "A single manual suppression with a known expiry could not be verified; maintenance/overlapping suppressions are not changed."
    if action == "unsuppress":
        if p.status != "suppressed":
            return "Problem is not suppressed."
        if not p.manual_suppression:
            return "No manual suppression could be verified (maintenance is not changed)."
    return ""


# event.acknowledge uses a bitmask: 1=close, 4=message, 32=suppress and
# 64=unsuppress. Combine the comment bit with the action to include it in
# the SAME request, rather than issuing a separate comment. One event per
# write permits per-event confirmation and a clear stop-on-failure boundary.
def action_params(p: Problem, a: argparse.Namespace, expiry: int, *, action: str | None = None) -> dict:
    # The duration-change workflow reuses the ordinary suppress request to
    # apply the new deadline, without mutating the shared argument namespace.
    action = action or a.action
    code = 1 if action in CLOSE_ACTIONS else {"suppress": 32, "unsuppress": 64}[action]
    if a.message:
        code |= 4
    params = {"eventids": [p.event_id], "action": code}
    if a.message:
        params["message"] = a.message
    if action == "suppress":
        # A single absolute expiry is shared by ordinary suppression batches. Do not quietly
        # extend the requested suppression by giving late events a fresh timer.
        # If expiry has elapsed, fail before sending the next write.
        if expiry and expiry <= int(time.time()):
            raise ApiError("Suppression duration expired before the next request.")
        params["suppress_until"] = expiry
    return params


# ---------------------------------------------------------------------------
# 9. Plan, dry run, bound, revalidate, write
# ---------------------------------------------------------------------------
# The write orchestration below owns all event mutations.
# The phase order is a functional safety contract. Never move a mutation
# above the read-only/dry-run/limit checks or let another operation bypass
# per-event revalidation. There is intentionally no automatic retry.
# A partly executed plan should remain intelligible in the report.

def acknowledge_event(rpc, event_id: str, params: dict):
    """Require positive identification of the event before proceeding."""
    result = rpc.call("event.acknowledge", params)
    ids = result.get("eventids") if isinstance(result, dict) else None
    if not isinstance(ids, list) or [str(i) for i in ids] != [event_id]:
        raise ApiError("API did not positively confirm the requested event ID.")


def wait_for_suppression_state(rpc, original: Problem, expiry: int | None):
    """Read only until the expected suppression state is independently visible.

    expiry=None waits for unsuppression; integer expiry (including zero)
    waits for an exclusive manual suppression with the new deadline.
    The polling window is bounded; individual RPC request timeouts still apply.
    A read failure, missing event, or unexpected state stops the batch.
    """
    deadline = time.monotonic() + SUPPRESSION_CHANGE_WAIT_SECONDS
    while True:
        current = snapshot(rpc, [original.event_id])
        if len(current) != 1 or current[0].trigger_id != original.trigger_id:
            raise ApiError("Problem recovered, disappeared or changed trigger during duration change.")
        p = current[0]
        if p.status not in ("active", "acknowledged", "suppressed"):
            raise ApiError("Problem is no longer an enabled, accessible event.")
        if expiry is None:
            if p.status in ("active", "acknowledged") and p.suppression_state == "none":
                return
            if p.suppression_state == "manual" and (p.suppress_until != original.suppress_until
                    or p.suppression_owner != original.suppression_owner):
                raise ApiError("Manual suppression changed concurrently while waiting for unsuppression.")
        else:
            if p.status == "suppressed" and p.suppression_state == "manual":
                if p.suppress_until == expiry:
                    return
                raise ApiError("A manual suppression with a different expiry appeared while re-suppressing.")
        if p.suppression_state not in ("manual", "none"):
            raise ApiError("Maintenance, overlapping or unavailable suppression metadata appeared during duration change.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            expected = "unsuppression" if expiry is None else "the new suppression duration"
            raise ApiError(f"Timed out waiting for Zabbix to show {expected}.")
        time.sleep(min(SUPPRESSION_CHANGE_POLL_SECONDS, remaining))


def change_suppression_duration(rpc, p: Problem, a: argparse.Namespace, row: dict):
    """Change a previously verified manual suppression, one exact event at a time.

    Zabbix skips ordinary suppress requests on suppressed events. Remove the
    old suppression, verify its removal, then reapply and verify the deadline.
    There is no atomic API for this sequence. Never retry a mutation after an
    uncertain response. Stage/detail is set before each call so an interruption
    can report the possibility that the event has been left unsuppressed.
    """
    row.update(suppression_change_stage="unsuppress_requested",
               detail="Old suppression removal requested; verify actual state if interrupted.")
    acknowledge_event(rpc, p.event_id, {"eventids": [p.event_id], "action": 64})
    row.update(suppression_change_stage="unsuppress_accepted",
               detail="Unsuppression accepted; event may be unsuppressed until the new suppression is verified.")
    wait_for_suppression_state(rpc, p, None)
    row.update(suppression_change_stage="unsuppressed",
               detail="Original suppression removed; the event may be unsuppressed until the new suppression is verified.")
    # Count the requested duration from this event's re-suppression, not from
    # the beginning of a potentially long batch or its unsuppression wait.
    expiry = int(time.time()) + a.duration if a.duration else 0
    row["new_suppress_until"] = expiry
    row["new_suppress_until_utc"] = timestamp_utc(expiry)
    params = action_params(p, a, expiry, action="suppress")
    row["suppression_change_stage"] = "resuppress_requested"
    acknowledge_event(rpc, p.event_id, params)
    row["suppression_change_stage"] = "resuppress_accepted"
    wait_for_suppression_state(rpc, p, expiry)
    row["suppression_change_stage"] = "verified"
    row.pop("detail", None)


# Trigger definitions are deliberately independent of event snapshots. A
# disabled trigger may have never produced a problem; inherited host triggers
# are included, whereas template definitions (which can affect many hosts)
# are outside the scope of this utility.
def trigger_tags(obj: dict) -> list[dict]:
    """Normalize direct trigger tags, including their read-only provenance."""
    tags = obj.get("tags")
    if not isinstance(tags, list):
        raise ApiError("trigger.get: missing trigger tags; cannot safely change trigger configuration.")
    normalized, seen = [], set()
    for tag in tags:
        if (not isinstance(tag, dict) or not isinstance(tag.get("tag"), str) or not tag["tag"]
                or not isinstance(tag.get("value"), str) or str(tag.get("automatic")) not in ("0", "1")):
            raise ApiError("trigger.get: invalid trigger tag metadata; nothing further changed.")
        key = (tag["tag"], tag["value"])
        if key in seen:
            raise ApiError("trigger.get: ambiguous duplicate trigger tags; nothing further changed.")
        seen.add(key)
        normalized.append({"tag": key[0], "value": key[1], "automatic": str(tag["automatic"])})
    return sorted(normalized, key=lambda tag: (tag["tag"], tag["value"]))


def is_zpm_disabled_tag(tag: dict) -> bool:
    return (tag["tag"], tag["value"]) == ZPM_DISABLED_TAG and tag["automatic"] == "0"


def tagged_trigger_version(rpc, action: str) -> bool:
    """Do not silently disable without a marker on older Zabbix versions."""
    version = rpc.call("apiinfo.version", [])
    match = re.fullmatch(r"(\d+)\.\d+\.\d+(?:[a-zA-Z0-9.+-]*)", version) if isinstance(version, str) else None
    if match is None:
        raise ApiError("apiinfo.version: cannot verify Zabbix version for trigger writes.")
    supported = int(match.group(1)) >= 8
    if not supported and action != "enable-trigger":
        raise ApiError(f"--{action} requires Zabbix 8.0 or later for safe trigger tagging; server reports {version}. Nothing changed.")
    return supported


def trigger_inventory(rpc, ids: list[str] | None = None, *,
                      status: str | None = None, editable: bool = False,
                      with_tags: bool = False) -> list[dict]:
    params = {"output": ["triggerid", "description", "status", "priority"],
              "selectHosts": ["hostid", "host", "name", "status"],
              "templated": False, "expandDescription": True}
    if status is not None:
        params["filter"] = {"status": status}
    if editable:
        params["editable"] = True
    if with_tags:
        # selectTags returns the tags on the trigger itself, not the tags
        # of its host/items/templates. The automatic field is read-only.
        params["selectTags"] = ["tag", "value", "automatic"]
    objects = list(by_ids(rpc, "trigger.get", "triggerids", ids, params).values()) if ids else rows(rpc, "trigger.get", params)
    result, seen = [], set()
    for obj in objects:
        tid = str(obj.get("triggerid", ""))
        if not valid_id(tid) or tid in seen:
            raise ApiError("trigger.get: invalid or duplicate trigger ID.")
        seen.add(tid)
        state, priority = str(obj.get("status")), number(obj.get("priority"))
        description, hosts = obj.get("description"), obj.get("hosts")
        if state not in ("0", "1") or priority not in range(len(SEVERITIES)) or not isinstance(description, str):
            raise ApiError("trigger.get: missing or invalid trigger metadata.")
        # Fail closed if the API supplies incomplete host identity. Never
        # update template-level or ambiguous objects, even via exact ID.
        if not isinstance(hosts, list) or not hosts or any(
            not isinstance(h, dict) or not valid_id(h.get("hostid")) or
            str(h.get("status")) not in ("0", "1") or
            not isinstance(h.get("host"), str) or not h["host"] or
            not isinstance(h.get("name"), str) or not h["name"] for h in hosts
        ):
            raise ApiError("trigger.get: cannot verify host-level trigger identity; nothing further changed.")
        if status is not None and state != status:
            continue
        row = {"trigger_id": tid, "status": "enabled" if state == "0" else "disabled",
                       "severity": priority, "severity_name": SEVERITIES[priority],
                       "trigger": description,
                       "hosts": sorted({h["name"] for h in hosts}),
                       "technical_hosts": sorted({h["host"] for h in hosts}),
                       "host_ids": sorted({str(h["hostid"]) for h in hosts}, key=int)}
        if with_tags:
            row["_tags"] = trigger_tags(obj)
            row["disabled_by_zpm"] = any(is_zpm_disabled_tag(t) for t in row["_tags"])
        result.append(row)
    return sorted(result, key=lambda row: (row["hosts"], row["trigger"].casefold(), int(row["trigger_id"])))


def trigger_selected(row: dict, a: argparse.Namespace) -> bool:
    # Use the same literal / wildcard / partial / regex semantics as problem
    # filters, but match the trigger's expanded name, not historical events.
    return (a.action != ENABLE_ZPM_DISABLED or row.get("disabled_by_zpm") is True) and (
        not a.trigger_id or row["trigger_id"] in a.trigger_id) and (
        not a.host or any(matches(h, a.host, a.host_pattern, a.regex)
                          for h in row["hosts"] + row["technical_hosts"])) and (
        not a.problem or matches(row["trigger"], a.problem, a.problem_pattern, a.regex)) and (
        not a.severity or row["severity"] in a.severity)


def execute_triggers(rpc, a: argparse.Namespace, report: dict) -> int:
    """Preview a fixed set of host triggers, recheck, update and verify each."""
    writing = a.action in TRIGGER_WRITES
    with_tags = tagged_trigger_version(rpc, a.action) if writing else False
    initial = "0" if a.action == "disable-trigger" else "1"
    target = "1" if initial == "0" else "0"
    chosen = [row for row in trigger_inventory(rpc, a.trigger_id, status=initial, editable=writing,
                                               with_tags=with_tags)
              if trigger_selected(row, a)]
    # Refuse an automatic tag that happens to have the reserved marker's
    # name/value: it cannot prove that ZPM disabled this trigger.
    if a.action == "disable-trigger" and any(
        (tag["tag"], tag["value"]) == ZPM_DISABLED_TAG and tag["automatic"] != "0"
        for row in chosen for tag in row["_tags"]
    ):
        raise ApiError("An automatically discovered tag conflicts with disabled-by=zpm; nothing changed.")
    report["triggers"] = [{k: v for k, v in row.items() if k != "_tags"} for row in chosen]
    report["matched"] = len(chosen)
    report["unmatched_trigger_ids"] = sorted(set(a.trigger_id or []) -
                                              {row["trigger_id"] for row in chosen}, key=int)
    if not writing:
        return OK

    # Only writable triggers returned in the required starting state can be
    # planned. A missing explicit ID is reported rather than silently treated
    # as a successful write. The target set never grows after this read.
    report["eligible"] = len(chosen)
    for row in report["triggers"]:
        row.update(eligible=True, outcome="planned")
    report["limit_exceeded"] = len(chosen) > a.max_actions
    if a.dry_run:
        return OK
    if report["limit_exceeded"]:
        report["error"] = f"{len(chosen)} eligible triggers exceed --max-actions {a.max_actions}; nothing changed."
        return LIMIT_EXCEEDED
    if a.interactive and chosen:
        preview = {**report, "dry_run": True}
        with report_colour(sys.stdout, a.colour) as colour:
            # Show full trigger names for consent, not truncated descriptions.
            render_console_report(preview, False, OK, None, scope_lines=report_scope(a),
                                  preview=True, colour=colour,
                                  theme=resolve_colour_theme(a.colour_theme, a.background if colour else None),
                                  overrides=a.colour_map, blink_overrides=a.blink_map,
                                  background_overrides=a.background_map, foreground=a.foreground,
                                  background=a.background, time_left_ranges=a.time_left_ranges,
                                  sort_by=a.sort_by, reverse=a.reverse)
        try:
            answer = input(f"Proceed with --{a.action} for {len(chosen)} trigger(s)? [y/N] ")
        except EOFError:
            answer = ""
        except KeyboardInterrupt:
            report["cancelled"] = True
            print()
            return INTERRUPTED
        if answer.strip().casefold() not in ("y", "yes"):
            report["cancelled"] = True
            return SKIPPED

    for original, row in zip(chosen, report["triggers"]):
        tid = original["trigger_id"]
        # Re-read exact identity, eligibility and scope; a changed name,
        # host association, severity or status invalidates the preview.
        try:
            current = trigger_inventory(rpc, [tid], status=initial, editable=True, with_tags=with_tags)
            if current != [original] or not trigger_selected(current[0], a):
                row.update(outcome="skipped", detail="Trigger changed, disappeared or is no longer writable since preview.")
                continue
        except ApiError as exc:
            row.update(outcome="not_attempted", detail=str(exc))
            report["error"] = "Trigger revalidation failed; batch stopped before the next write."
            return API_FAILURE
        # A read/update race is still possible. Never retry a write with an
        # uncertain outcome and never substitute a different trigger ID.
        row["outcome"] = "unconfirmed"
        try:
            params = {"triggerid": tid, "status": int(target)}
            expected_tags = original.get("_tags", [])
            if with_tags:
                expected_tags = [tag for tag in expected_tags if not is_zpm_disabled_tag(tag)]
                if target == "1":
                    expected_tags.append({"tag": ZPM_DISABLED_TAG[0], "value": ZPM_DISABLED_TAG[1], "automatic": "0"})
                expected_tags.sort(key=lambda tag: (tag["tag"], tag["value"]))
                if expected_tags != original["_tags"]:
                    # Send the marker and status in the same API request.
                    # The Zabbix 8 update routine preserves automatic tags
                    # even when omitted. Send only the complete manual set;
                    # never turn a disappearing automatic tag into a manual
                    # one or write the read-only automatic field.
                    params["tags"] = [{"tag": tag["tag"], "value": tag["value"]}
                                      for tag in expected_tags if tag["automatic"] == "0"]
            confirmation = rpc.call("trigger.update", params)
            if not isinstance(confirmation, dict) or confirmation.get("triggerids") != [tid]:
                raise ApiError("trigger.update: expected confirmation of the exact trigger ID.")
            verified = trigger_inventory(rpc, [tid], status=target, with_tags=with_tags)
            if len(verified) != 1:
                raise ApiError("trigger.update: could not verify the requested trigger status.")
            if with_tags and verified[0]["_tags"] != expected_tags:
                raise ApiError("trigger.update: could not verify the requested tags or preservation of existing tags.")
        except ApiError as exc:
            row["detail"] = str(exc)
            report["error"] = "Trigger update unconfirmed; batch stopped. Verify actual state before retrying."
            return API_FAILURE
        row.update(outcome="confirmed", status=verified[0]["status"])
        if with_tags:
            row["disabled_by_zpm"] = verified[0]["disabled_by_zpm"]
    return SKIPPED if report["unmatched_trigger_ids"] or any(
        row["outcome"] == "skipped" for row in report["triggers"]) else OK


def execute(rpc, a: argparse.Namespace, report: dict):
    """Plan once, revalidate each exact event and perform non-retried writes."""
    if a.action in TRIGGER_ACTIONS:
        return execute_triggers(rpc, a, report)
    # Phase A: create a fixed initial candidate set. Subsequent requests may
    # remove candidates but cannot add events that appear during execution.
    now = int(time.time())
    # Recent recovery and archived history are independent read-only sources.
    # Only closed opts into the expensive event.get history lookup.
    statuses = set(a.status or [])
    include_resolved = a.action == "list" and "resolved" in statuses
    include_closed = a.action == "list" and "closed" in statuses
    include_open = not statuses or bool(statuses - RECOVERED_STATUSES)
    if include_resolved:
        report["recent_resolved"] = True
    problems = snapshot(rpc, a.event_id, include_recent=include_resolved,
                        include_open=include_open) if include_open or include_resolved else []
    if include_closed:
        days = None if a.event_id else a.history_days
        report["closed_history"] = {"days": days,
                                    "from_utc": timestamp_utc(max(0, now - days * 86400)) if days is not None else None,
                                    "to_utc": timestamp_utc(now) if days is not None else None,
                                    "by_event_id": bool(a.event_id),
                                    "by_start_date": bool(a.date_from or a.date_to or a.newer_than)}
        history = closed_snapshot(rpc, a, now)
        combined = {p.event_id: p for p in problems}
        for p in history:
            # When both categories are selected, show a recent recovery once,
            # as resolved. Otherwise the historical row wins over an open row
            # that recovered between independent API reads.
            if p.event_id not in combined or combined[p.event_id].status != "resolved":
                combined[p.event_id] = p
        problems = sorted(combined.values(), key=lambda p: (p.clock, int(p.event_id)), reverse=True)
    chosen = [p for p in problems if selected(p, a, now)]
    report["matched"] = len(chosen)
    # Track explicitly requested IDs missing from the filtered result, not
    # just the API response. Scripts must distinguish no match from a write.
    report["unmatched_event_ids"] = sorted(set(a.event_id or []) - {p.event_id for p in chosen}, key=int)
    report["problems"] = [p.output(now) for p in chosen]
    # Listing exits BEFORE eligibility planning or mutation. It remains
    # read-only regardless of unrelated inherited consent options.
    if a.action == "list":
        return OK
    # Phase B: preview eligibility for EVERY matched row. Keep the original
    # Problem beside its independent report row for later comparison. Ineligible
    # rows remain visible but are excluded from the execution plan.
    eligible = []
    for p, row in zip(chosen, report["problems"]):
        reason = ineligible(p, a.action)
        row["eligible"] = not reason
        if reason:
            row.update(outcome="ineligible", detail=reason)
        else:
            row["outcome"] = "planned"
            eligible.append((p, row))
    report["eligible"] = len(eligible)
    if a.action in DURATION_ACTIONS:
        report["duration_seconds"] = a.duration
    # Phase C: enforce the count of eligible writes, not the number matching.
    # Dry-run reports a violation without changing anything. A real write over
    # the limit aborts the whole batch; never interpret max-actions as "first N".
    report["limit_exceeded"] = len(eligible) > a.max_actions
    if a.dry_run:
        return OK
    if report["limit_exceeded"]:
        report["error"] = f"{len(eligible)} eligible events exceed --max-actions {a.max_actions}; nothing changed."
        return LIMIT_EXCEEDED
    if a.interactive and eligible:
        # Show the actual fixed plan, never query again to create an expanded
        # batch after consent. The normal per-event revalidation below still
        # applies. Preview rendering must not alter planned outcomes.
        preview = {**report, "dry_run": True}
        with report_colour(sys.stdout, a.colour) as colour:
            render_console_report(preview, False, OK, None if a.full_text else a.description_length,
                                  scope_lines=report_scope(a), preview=True, colour=colour,
                                  theme=resolve_colour_theme(a.colour_theme, a.background if colour else None),
                                  overrides=a.colour_map, blink_overrides=a.blink_map, background_overrides=a.background_map,
                                  foreground=a.foreground, background=a.background, time_left_ranges=a.time_left_ranges,
                                  sort_by=a.sort_by, reverse=a.reverse)
        count = len(eligible)
        try:
            answer = input(f"Proceed with --{a.action} for {count} eligible problem{'s' if count != 1 else ''}? [y/N] ")
        except EOFError:
            answer = ""
        except KeyboardInterrupt:
            report["cancelled"] = True
            print()
            return INTERRUPTED
        if answer.strip().casefold() not in ("y", "yes"):
            report["cancelled"] = True
            return SKIPPED
    # Resolve relative suppression into one absolute UNIX expiry only when a
    # real batch starts; zero is the user's explicit permanent setting.
    if a.action == "suppress" and a.duration:
        expiry = int(time.time()) + a.duration
    else:
        expiry = 0
    if a.action == "suppress":
        report["suppress_until"] = expiry
    # Phase D: recheck the original event, one at a time. Permissions, recovery,
    # manual-close capability, trigger/host/item configuration, description,
    # severity, suppression and requested filters may change during the batch.
    # This is not atomic compare-and-write: there is still a race between the
    # final read and acknowledgement. Do not claim stronger guarantees.
    for previous, row in eligible:
        try:
            current = snapshot(rpc, [previous.event_id])
            # Require the same outstanding event and trigger identity; never
            # substitute a newer event on the same host/trigger.
            if len(current) != 1 or current[0].trigger_id != previous.trigger_id:
                row.update(outcome="skipped", detail="Problem recovered, disappeared or changed trigger.")
                continue
            p = current[0]
            # DO NOT reuse earlier eligibility/matching flags. Reapply both
            # policies against freshly retrieved metadata.
            reason = ineligible(p, a.action)
            if not selected(p, a, int(time.time())):
                reason = "Problem no longer matches the requested filters."
            if reason:
                row.update(outcome="skipped", detail=reason)
                continue
            if a.action == CHANGE_SUPPRESSION:
                if (p.suppress_until != previous.suppress_until
                        or p.suppression_owner != previous.suppression_owner):
                    row.update(outcome="skipped", detail="Manual suppression changed since the preview; nothing changed by ZPM.")
                    continue
                if p.suppress_until == 0 and a.duration == 0:
                    row.update(outcome="skipped", detail="Already permanently suppressed; nothing changed.")
                    continue
                params = None
            else:
                params = action_params(p, a, expiry)
        # A failed revalidation differs from a normal skip. Stop the batch;
        # no write has been submitted for this row.
        except ApiError as exc:
            row.update(outcome="not_attempted", detail=str(exc))
            report["error"] = "Revalidation failed; batch stopped before the next write."
            return API_FAILURE
        # We cannot know whether a write reached Zabbix if the response is lost.
        # Do not automatically retry or continue to further events.
        # Phase E: mark uncertain BEFORE sending the write. This also leaves
        # the correct provisional status if Ctrl+C occurs during the request.
        row["outcome"] = "unconfirmed"
        try:
            if a.action == CHANGE_SUPPRESSION:
                change_suppression_duration(rpc, p, a, row)
            else:
                assert params is not None
                acknowledge_event(rpc, p.event_id, params)
        except ApiError as exc:
            if a.action == CHANGE_SUPPRESSION:
                row["detail"] = f"{exc} The event may be unsuppressed; check its current state before retrying."
                report["error"] = f"Suppression duration change unconfirmed for event {p.event_id}; batch stopped."
            else:
                row["detail"] = str(exc)
                report["error"] = "Write unconfirmed; batch stopped. Verify actual state before retrying."
            return API_FAILURE
        # Ordinary write confirmation means the response returned the expected ID.
        # A duration change additionally verifies the resulting expiry.
        row["outcome"] = "confirmed"
    return SKIPPED if any(r["outcome"] in ("ineligible", "skipped") for r in report["problems"]) or report["unmatched_event_ids"] else OK


# ---------------------------------------------------------------------------
# 10. Command-line definition and integrated help
# ---------------------------------------------------------------------------
# argparse type converters are shared by environment defaults. Groups express
# exclusive operations/consent/matching modes. Preserve None defaults where
# environment resolution must distinguish omission from an explicit negative
# flag (e.g. --no-partial). When adding an operational option, update
# apply_environment(), README's variable table, the help and regression tests.

# The built-in pager handles help and long interactive listings. ANSI/VT
# screen controls work on Unix terminals and modern Windows consoles. Input
# handling differs: Windows exposes special keys through msvcrt, whereas
# Unix sends escape sequences. Normalize both into a few navigation actions
# so screen layout, scrolling and key behaviour can be tested independently.
PAGER_WINDOWS_KEYS = {"H": "up", "P": "down", "I": "page_up", "Q": "page_down",
                      "G": "home", "O": "end"}
PAGER_VT_KEYS = {"\x1b[A": "up", "\x1b[B": "down", "\x1bOA": "up", "\x1bOB": "down",
                 "\x1b[5~": "page_up", "\x1b[6~": "page_down", "\x1b[H": "home", "\x1b[F": "end",
                 "\x1bOH": "home", "\x1bOF": "end", "\x1b[1~": "home", "\x1b[4~": "end",
                 "\x1b[7~": "home", "\x1b[8~": "end"}
PAGER_KEYS = {"q": "quit", "Q": "quit", "\x1b": "quit", "\x03": "quit", "\x04": "quit",
              " ": "page_down", "b": "page_up", "B": "page_up", "\r": "down", "\n": "down",
              "j": "down", "k": "up", "g": "home", "G": "end"}


def windows_pager_key(getwch) -> str:
    # Windows msvcrt emits a leading NUL or 0xe0 followed by the special-key
    # code. Read both parts as a single action; don't confuse a special key
    # such as PgDn (Q) with an ordinary uppercase Q (quit).
    key = getwch()
    if key in ("\x00", "\xe0"):
        return PAGER_WINDOWS_KEYS.get(getwch(), "ignore")
    return PAGER_KEYS.get(key, "ignore")


def posix_pager_key(fd: int) -> str:
    import select
    # cbreak mode supplies single keystrokes without Enter. An Escape alone
    # quits, but a following CSI/SS3 sequence represents a navigation key.
    # Bound the inter-byte wait so a lone Escape cannot block indefinitely.
    first = os.read(fd, 1)
    if not first:
        return "quit"
    key = first
    if first == b"\x1b":
        while len(key) < 16 and select.select([fd], [], [], 0.12)[0]:
            part = os.read(fd, 1)
            if not part:
                break
            key += part
            if len(key) >= 3 and (part.isalpha() or part == b"~"):
                break
    text = key.decode("ascii", errors="replace")
    return PAGER_VT_KEYS.get(text, PAGER_KEYS.get(text, "ignore"))


@contextmanager
def windows_vt_output(stream):
    """Enable ANSI on the current Windows console handle, then restore it."""
    import ctypes
    import msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_mode = kernel.GetConsoleMode
    get_mode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    get_mode.restype = wintypes.BOOL
    set_mode = kernel.SetConsoleMode
    set_mode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    set_mode.restype = wintypes.BOOL
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
    mode = wintypes.DWORD()
    if not get_mode(handle, ctypes.byref(mode)):
        raise OSError("Virtual terminal output is unavailable.")
    if not set_mode(handle, mode.value | 0x0001 | 0x0004):
        raise OSError("Unable to enable virtual terminal output.")
    try:
        yield
    finally:
        # Flush while VT is still enabled and restore even if output fails.
        try:
            stream.flush()
        finally:
            set_mode(handle, mode.value)


@contextmanager
def report_colour(stream, enabled: bool):
    """Colour real console output only; fall back cleanly on legacy terminals."""
    if not enabled or not getattr(stream, "isatty", lambda: False)() or os.environ.get("TERM") == "dumb":
        yield False
        return
    if os.name == "nt":
        with ExitStack() as stack:
            try:
                stack.enter_context(windows_vt_output(stream))
            except (OSError, ValueError, ImportError):
                yield False
            else:
                yield True
    else:
        yield True


@contextmanager
def help_terminal(stream, input_stream):
    """Temporarily prepare terminal I/O and restore original settings on exit."""
    if os.name == "nt":
        import msvcrt
        with windows_vt_output(stream):
            yield lambda: windows_pager_key(msvcrt.getwch)
    else:
        import termios
        import tty
        if os.environ.get("TERM") in ("dumb", ""):
            raise OSError("Terminal does not support screen navigation.")
        fd = input_stream.fileno()
        mode = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            yield lambda: posix_pager_key(fd)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, mode)


def wrap_styled_line(line: str, width: int) -> list[str]:
    """Hard-wrap a report line without splitting or counting ANSI SGR codes.

    We generate only complete SGR starts and resets, never arbitrary terminal
    controls from Zabbix data. Each physical line must reset its style: when
    scrolling, a wrapped continuation may be the first visible line and must
    independently restore its colour, rather than relying on a hidden line.
    """
    # The table was already fitted to the terminal. Usually nothing needs
    # wrapping; avoid scanning every character in a long, coloured listing.
    if terminal_width(line) <= width:
        last = SGR_PATTERN.findall(line)[-1]
        return [line if last == SGR_RESET else line + SGR_RESET]
    parts, result = [], []
    active = ""
    used = 0
    for token in re.split(r"(\x1b\[[0-9;]*m)", line):
        if SGR_PATTERN.fullmatch(token):
            active = "" if token == SGR_RESET else token
            parts.append(token)
            continue
        for char in token:
            cells = 1 if char.isascii() else terminal_width(char)
            if used and used + cells > width:
                result.append("".join(parts) + (SGR_RESET if active else ""))
                parts = [active] if active else []
                used = 0
            parts.append(char)
            used += cells
    if parts:
        result.append("".join(parts) + (SGR_RESET if active else ""))
    return result or [""]


def pager_lines(text: str, width: int) -> list[str]:
    # Keep blank lines and indentation. Measure console cells, since Zabbix
    # host names and descriptions may contain wide Unicode characters.
    # Hard-wrap long lines instead of dropping text on a window resize.
    width = max(1, width)
    result = []
    for line in text.splitlines():
        line = line.expandtabs(8)
        if not line:
            result.append("")
        elif SGR_PATTERN.search(line):
            result.extend(wrap_styled_line(line, width))
        elif line.isascii():
            result.extend(line[i:i+width] for i in range(0, len(line), width))
        else:
            while line:
                prefix = fit_prefix(line, width) or line[0]
                result.append(prefix)
                line = line[len(prefix):]
    return result or [""]


def pager_offset(top: int, action: str, count: int, page_size: int) -> int:
    # Keep the last screen full if possible, and clamp both ends so repeated
    # scrolling cannot move before the first or beyond the last line.
    last = max(0, count - page_size)
    target = {"up": top-1, "down": top+1, "page_up": top-page_size,
              "page_down": top+page_size, "home": 0, "end": last}.get(action, top)
    return max(0, min(last, target))


def pager_sections(text: str, width: int, height: int, fixed_count: int) -> tuple[list[str], list[str]]:
    """Keep the original report context and column headings above the scroll."""
    if fixed_count:
        logical = text.splitlines()
        fixed = pager_lines("\n".join(logical[:fixed_count]), width)
        # If the window is too short for the pinned context plus a body
        # line and footer, scroll everything rather than hide rows.
        if len(fixed) <= height - 2:
            return fixed, pager_lines("\n".join(logical[fixed_count:]), width)
    return [], pager_lines(text, width)


def interactive_pager(text: str, stream, input_stream, fixed_count: int = 0,
                      foreground: int | None = None, background: int | None = None):
    import shutil
    # Use an alternate screen and hide the cursor while painting. Finally
    # restore both even for Ctrl+C, input errors, or pager failures: help must
    # never leave the operator's PowerShell/Bash terminal in an altered state.
    with help_terminal(stream, input_stream) as read_key:
        top = 0
        layout_size = None
        try:
            stream.write("\x1b[?1049h\x1b[?25l")
            while True:
                size = shutil.get_terminal_size(fallback=(80, 24))
                width = max(1, size.columns - 1)
                height = max(2, size.lines)
                # Large historical lists may have thousands of rows. Do
                # not re-wrap all of them on every navigation keystroke.
                if layout_size != (width, height):
                    fixed, lines = pager_sections(text, width, height, fixed_count)
                    layout_size = (width, height)
                page_size = height - 1 - len(fixed)
                top = pager_offset(top, "ignore", len(lines), page_size)
                end = min(len(lines), top + page_size)
                # Explicit row positions avoid scrolling the main screen or
                # wrapping a footer. The last row is reserved for navigation.
                frame = ["\x1b[2J\x1b[H"]
                visible = fixed + lines[top:end]
                # Colour after wrapping, so a resize always reflows the
                # original report rather than treating background padding as
                # actual content. Only the alternate screen is affected.
                if foreground is not None or background is not None:
                    if background is not None:
                        visible += [""] * max(0, height - 1 - len(visible))
                    visible = [paint_report_line(line, width, foreground, background) for line in visible]
                frame.extend(f"\x1b[{i};1H{line}" for i, line in enumerate(visible, 1))
                footer = f"{top+1}-{end}/{len(lines)}  Up/Down  PgUp/PgDn  Home/End  Q quit"
                frame.append(f"\x1b[{height};1H\x1b[7m{footer[:width].ljust(width)}\x1b[0m")
                stream.write("".join(frame))
                stream.flush()
                action = read_key()
                if action == "quit":
                    break
                top = pager_offset(top, action, len(lines), page_size)
        except KeyboardInterrupt:
            # Ctrl+C is another way to leave a read-only screen.
            pass
        finally:
            stream.write("\x1b[0m\x1b[?25h\x1b[?1049l")
            stream.flush()


def unix_pager_setting() -> str | None:
    """Honor the normal Unix PAGER preference; Windows keeps its own pager."""
    if os.name != "posix":
        return None
    return os.environ.get("PAGER", "").strip() or None


def external_pager(text: str, stream, setting: str) -> bool:
    """Attempt a configured pager; False means use the normal fallback."""
    # PAGER can contain arguments, e.g. less -R or a quoted executable path.
    # Parse it as an argv list rather than a shell program. Neither report
    # content nor the configured command should be interpolated into a shell.
    try:
        command = shlex.split(setting, posix=True)
        if not command or not command[0]:
            return False
    except ValueError:
        return False

    # Preserve the pager's terminal environment (TERM, LESS, locale, etc.)
    # without unnecessarily handing the child Zabbix credentials/token paths.
    environment = {key: value for key, value in os.environ.items()
                   if key not in ("ZPM_API_TOKEN", "ZABBIX_API_TOKEN",
                                  "ZPM_TOKEN_FILE", "ZABBIX_API_TOKEN_FILE")}
    try:
        stream.flush()
        # Pipe the already-rendered report, not another ZPM invocation. Let
        # the pager handle the user's terminal directly for navigation. run()
        # also handles a closed input pipe if the user quits the pager early.
        result = subprocess.run(command, input=text.encode("utf-8", errors="replace"),
                                stdout=stream, env=environment, shell=False, check=False)
        # Ctrl+C should dismiss a read-only pager, not display the full report
        # or enter a second pager. SIGINT exit values vary among programs.
        return result.returncode in (0, -2, 130)
    except KeyboardInterrupt:
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def interactive_help_pager(text: str, stream, input_stream):
    interactive_pager(text, stream, input_stream)


def help_paging_preference(argv: list[str]) -> bool:
    # argparse may print help before normal environment resolution. Honor
    # explicit pager options in either order relative to either help switch; help
    # remains accessible even if a persistent setting is malformed.
    enabled = os.environ.get("ZPM_PAGER", "").strip().casefold() not in ("0", "false", "no", "off")
    for token in argv:
        if token == "--":
            break
        if token in ("--pager", "--no-pager"):
            enabled = token == "--pager"
    return enabled


# Keep the two required live connection settings prominent and consistent
# in the quick help and complete reference. Never show actual credentials.
LIVE_REQUIREMENTS = """Live mode requires both:
  Zabbix API URL: --url URL or environment variable ZPM_URL
    e.g. https://zabbix.example/api_jsonrpc.php
  Zabbix API access token: environment variable ZPM_API_TOKEN
    Or a token file: --token-file FILE or environment variable ZPM_TOKEN_FILE.
Demo mode, help and --version need neither."""

# Keep the quick reference intentionally curated rather than automatically
# listing every parser option. The same full parser still validates all flags,
# produces comprehensive help, and supplies tab completion. No option is
# disabled or removed merely because it is omitted from the short help.
QUICK_HELP = f"""Zabbix Problem Manager CLI v{VERSION}
Usage: zpm [operation] [filters] [options]

{LIVE_REQUIREMENTS}

Operations (choose one):
  --list                         List problems (read-only; default)
  --close                        Close matching eligible problems
  --suppress --duration 90d      Suppress for 90 days (0 = permanent)
  --unsuppress                   Remove manual suppressions
  --change-suppression-duration  Change existing manual suppression time
  --list-disabled-triggers       List disabled trigger definitions
  --disable-trigger              Disable and tag matching enabled triggers
  --enable-trigger               Re-enable matching disabled triggers
  --enable-disabled-trigger      Re-enable only triggers disabled by ZPM

Filters:
  --host NAME, --problem TEXT    Match host or problem; * and ? wildcards
  --status STATUS                e.g. active,resolved,any (all statuses)
  --severity SEVERITY            e.g. warning,high,disaster
  --event-id ID / --trigger-id ID  Select particular events / triggers
  --from DATE, --to DATE         Start date range (YYYY-MM-DD, UTC)
  --older-than 7d / --newer-than 2h  Minimum / maximum problem age
  --history-days N               How far back to look for closed problems
  --partial, --regex             Substring or regular-expression matching

Safety and output:
  --dry-run / --yes               Preview without writing / confirm a write
  --all                          Explicitly select all eligible problems/triggers
  --full-text                    Show complete descriptions
  --sort-by FIELD / --reverse    Sort reports (date, host, severity, etc.)
  --json / --csv                  Structured JSON / spreadsheet-ready CSV
  --demo                         Try simulated problems without connecting
Examples: zpm --demo
          zpm --problem '*DNSSEC*' --suppress --duration 90d --dry-run
Command-line settings override ZPM_ environment defaults. See README.
Writes require confirmation; unfiltered writes require --all unless the action defines its own scope.
More help:
  zpm --help-examples            Practical command examples
  zpm --help-all                 Complete option reference and advanced settings
"""


class HelpSectionAction(argparse.Action):
    """Exit normally after a help section, before environment/API setup."""

    def __call__(self, parser, namespace, values, option_string=None):
        if self.const == "examples":
            parser.print_help_examples()
        else:
            parser.print_help_all()
        parser.exit()


class PagingArgumentParser(argparse.ArgumentParser):
    """Page explicit help in interactive terminals, never errors or pipelines."""

    def format_help(self):
        return QUICK_HELP

    def format_help_all(self):
        # Let argparse generate the complete reference from the real options,
        # including advanced switches and the original detailed examples.
        return super().format_help()

    def format_help_examples(self):
        return f"Zabbix Problem Manager CLI v{VERSION}\n\n" + HELP_EXAMPLES

    def print_help(self, file=None):
        self._page_help_text(self.format_help(), file)

    def print_help_all(self, file=None):
        self._page_help_text(self.format_help_all(), file)

    def print_help_examples(self, file=None):
        self._page_help_text(self.format_help_examples(), file)

    def _page_help_text(self, text, file=None):
        # All explicit help modes share the existing pager. Syntax errors,
        # programmatic formatting and redirected output stay noninteractive.
        # Only page actual stdout when stdin is also an interactive terminal.
        stream = sys.stdout if file is None else file
        if (getattr(self, "page_help", True) and stream is sys.stdout and getattr(stream, "isatty", lambda: False)()
                and getattr(sys.stdin, "isatty", lambda: False)()):
            import shutil
            # Remove argparse's optional ANSI colours before measuring/wrapping
            # lines or painting them on the alternate screen.
            plain = re.sub(r"\x1b\[[0-9;]*m", "", text)
            size = shutil.get_terminal_size(fallback=(80, 24))
            if len(pager_lines(plain, max(1, size.columns - 1))) > max(1, size.lines - 1):
                setting = unix_pager_setting()
                if setting and external_pager(plain, stream, setting):
                    return
                try:
                    interactive_help_pager(plain, stream, sys.stdin)
                except (OSError, ValueError, ImportError):
                    # If a configured Unix pager failed, do not hand the same
                    # command to pydoc (which may invoke it through a shell).
                    # Preserve the old system fallback when no PAGER was set.
                    if setting:
                        stream.write(plain)
                    else:
                        try:
                            from pydoc import pager
                            pager(plain)
                        except (OSError, ValueError, ImportError):
                            stream.write(plain)
                return
        self._print_message(text, stream)


HELP_EXAMPLES = """Examples:

Commands assume zpm is installed or wrapped as a shell command. Otherwise
use python3 zpm.py (Linux/macOS) or py -3 .\\zpm.py (Windows).

Demo mode (no connection or credentials):
  Experiment with sample problems (never contacts Zabbix):
    zpm --demo

    zpm --demo --status suppressed --severity warning

Connecting to Zabbix (live mode requires both an API URL and access token):
  Set the environment variable ZPM_URL to the HTTPS API endpoint and
  ZPM_API_TOKEN to a valid API token, or set the environment variable
  ZPM_TOKEN_FILE to the path of a protected token file. Alternatively, supply
  the URL and token-file path on the command line:
    zpm --url https://zabbix.example/api_jsonrpc.php --token-file api-token.txt --list

  Using a private CA and an already configured API token:
    zpm --url https://zabbix.example/api_jsonrpc.php --ca ca.pem --relaxed-ca --list

Listing and filtering:
  The following live examples assume the API URL and access token are configured.

  List all unresolved problems (always read-only, default):
    zpm --list

  List every problem status, including recent and historical recoveries:
    zpm --list --status any

    zpm --list --status any --host 'nas*' --history-days 90

  List recently resolved problems (within the time window configured in Zabbix):
    zpm --list --status resolved

  List closed problems from the last 30 days, or a longer history:
    zpm --list --status closed
    zpm --list --status closed --history-days 90

  List closed events starting in a historical date range (no default lookback):
    zpm --list --status closed --from 2026-01-01 --to 2026-01-02

  List active and recently resolved events together:
    zpm --list --status active,resolved
    zpm --list --status active --status resolved

  List all disabled categories using a wildcard, partial match or regex:
    zpm --list --status 'disab*'
    zpm --list --status disabled --partial
    zpm --list --status 'disabled-(host|item|trigger)' --regex

  Sort by host, severity (lowest first), or suppression time remaining:
    zpm --list --sort-by host
    zpm --list --sort-by severity --reverse
    zpm --list --status suppressed --sort-by time-left

  List events without headings, padding or totals:
    zpm --list --raw

  List high/disaster problems on a particular host:
    zpm --list --host nas1 --severity high,disaster

  Select severity names using wildcards, substring or regex:
    zpm --list --severity 'h*,dis*'
    zpm --list --severity 'warn' --partial
    zpm --list --severity 'high|disaster' --regex

  Select multiple event IDs:
    zpm --list --event-id 123456,123457

  Match host names or descriptions using wildcards, literal substrings or regex:
    zpm --list --host 'nas1*'
    zpm --list --host nas --partial
    zpm --list --host 'nas1*' --severity 'High*' --problem disk --partial
    zpm --list --host '^nas[0-9]+$' --problem 'disk|capacity' --regex
    zpm --list --status disab --severity '^w' --problem disk --regex

  Show full problem descriptions, restore compact mode, or set a different length:
    zpm --list --full-text

    zpm --list --no-full-text

    zpm --list --description-length 120

  List descriptions containing Connection lost in JSON:
    zpm --list --problem "Connection lost" --partial --json

  Export problems as CSV (including column headers and complete descriptions):
    zpm --list --status any --history-days 90 --csv > problems.csv

    zpm --list --host 'nas*' --csv

  List problems that started within the last two hours:
    zpm --list --newer-than 2h

  List problems between one and 24 hours old (inclusive):
    zpm --list --older-than 1h --newer-than 24h

  List problems created within an inclusive UTC date range:
    zpm --list --from 2026-11-01 --to 2026-11-30

Closing and suppression:
  Use --dry-run first. --yes performs the change without prompting.
  Without either flag, interactive writes preview and ask for confirmation.

  Preview closing problems created before the end of a date:
    zpm --close --to 2026-11-30 --dry-run

  Preview closing matching problems at least seven days old:
    zpm --close --host nas1 --older-than 7d --dry-run

  Close those problems without prompting:
    zpm --close --host nas1 --older-than 7d --yes

  Close one specific event:
    zpm --close --event-id 123456 --yes

  Preview or perform disabled-trigger cleanup:
    zpm --close-disabled-triggers --dry-run
    zpm --close-disabled-triggers --yes

  List or preview disabled-host and disabled-item cleanup:
    zpm --list --status disabled-host
    zpm --close-disabled-hosts --host nas1 --dry-run
    zpm --close-disabled-items --dry-run

  Preview or perform suppression of matching problems:
    zpm --suppress --host nas1 --duration 2h --dry-run
    zpm --suppress --host nas1 --duration 2h --yes

    zpm --suppress --event-id 123456 --duration 0 --yes
    zpm --unsuppress --host nas1 --status suppressed --dry-run
    zpm --unsuppress --host nas1 --status suppressed --yes

  Preview changing existing manual suppressions to 30 days:
    zpm --problem "*DNSSEC*" --change-suppression-duration --duration 30d --dry-run

  Change the suppression duration (interactive confirmation; brief unsuppression):
    zpm --problem "*DNSSEC*" --change-suppression-duration --duration 30d

  Preview closing all eligible problems:
    zpm --close --all --dry-run

Trigger management (actual host triggers, not problem events):
  List disabled triggers, even if they have no outstanding problems:
    zpm --list-disabled-triggers

    zpm --list-disabled-triggers --host 'nas*'

    zpm --list-disabled-triggers --csv > disabled-triggers.csv

  Preview disabling enabled triggers by host and trigger description:
    zpm --disable-trigger --host 'storage-03' --problem '*archive_mounts*' --dry-run

  Disable an exact trigger ID (interactive confirmation unless --yes):
    zpm --disable-trigger --trigger-id 12345

  Undo ZPM's own trigger disabling (tag disabled-by=zpm):
    zpm --enable-disabled-trigger --dry-run

    zpm --enable-disabled-trigger --host 'nas*'

  Re-enable disabled triggers by ID or by host and description:
    zpm --enable-trigger --trigger-id 12345 --dry-run

    zpm --enable-trigger --host 'storage-03' --problem '*archive_mounts*' --yes

  Test without a live server:
    zpm --demo --list-disabled-triggers

    zpm --demo --disable-trigger --host demo-web01 --dry-run

  Disabling stops trigger evaluation until re-enabled; permanent suppression
  instead silences notifications for the current problem. Trigger changes
  require editable host triggers and Admin/Super admin API permissions.
  Tagged disabling and enabling only ZPM-disabled triggers require Zabbix 8+.
  Re-enabling via ZPM removes its marker, preserving other tags.

Pager preferences (Linux/macOS):
  Use your preferred pager for long interactive help and listings:
    export PAGER="less -R"

    zpm --help-all

  Bypass paging for one invocation:
    zpm --list --no-pager

Output colours and appearance (safe demo):
  Set custom foreground or foreground/background colours for any report key (also ZPM_COLOUR_MAP):
    zpm --demo --colour-map "active=red,resolved=00FF00,warning=FFEB3B"

    zpm --demo --colour-map "host=cyan,time=grey,header=white,summary=green"

  Colour suppression Time Left by category or exact duration range:
    zpm --demo --colour-map "time-left-days=cyan,time-left-hours=amber,time-left-minutes=red,time-left-permanent=grey"

    zpm --demo --colour-map "time-left[1d..7d]=orange,time-left[0..1h]=red:blink"

  Use wildcard or regex colour keys (later assignments win):
    zpm --demo --colour-map "disabled*=grey,disabled-host=orange"

    zpm --demo --colour-map "regex:^disabled-(trigger|item)$=grey"

  Request blinking active text and steady resolved text:
    zpm --demo --colour-map "active=red:blink,resolved=default:steady"
  Set individual label backgrounds (all colour-map keys support this):
    zpm --demo --colour-map "warning=black/FFD54F,high=white/red,disaster=white/red:blink"

  Preserve inherited properties with a dash; default explicitly resets:
    zpm --demo --colour-map "high=-/yellow,warning=black/-,resolved=-/-:steady"

  Set the report's own background and default text without changing your shell:
    zpm --demo --background 00FF00 --foreground FF0000

    zpm --demo --background default --foreground default

  Preview and customize all report colours offline: open the included
  zpm-colour-picker.html in a browser.

"""

HELP_REFERENCE_NOTES = """Tokens: --token-file, ZPM_TOKEN_FILE or ZPM_API_TOKEN.
Legacy ZABBIX_API_TOKEN_FILE and ZABBIX_API_TOKEN still work; a selected
token file takes precedence, and ZPM_API_TOKEN overrides ZABBIX_API_TOKEN.
HTTPS certificate-chain and hostname verification are retained.
Use --dry-run to preview writes; --list and --list-disabled-triggers are read-only.
In an interactive terminal, omit --dry-run and --yes to preview and confirm.
For automation, redirected output, --raw, --json or --csv, specify --dry-run or --yes.
CSV emits headers and rows on stdout; diagnostics go to stderr. --csv/--no-csv
uses ZPM_CSV. An explicit positive output format overrides inherited formats.
If multiple formats are inherited, precedence is JSON, CSV, then raw.
Explicit --csv cannot be combined with explicit --json or --raw.
--sort-by and --reverse (ZPM_SORT_BY and ZPM_REVERSE) change report order
only, not selection or write order. Date uses the displayed start/recovery
time, severity uses numeric Zabbix priority, and time-left uses exact seconds.
Missing values remain last. Trigger reports support host, problem (trigger
name), severity and status; inherited date/time-left sorts are ignored.
Inherited ZPM_STATUS listing defaults exclude resolved/closed on problem writes;
explicitly requesting either recovered status for a write (including via
--status any) is still an error. An inherited selection of every open
status or every severity (including wildcard/regex equivalents) does not
itself authorize an unfiltered write.
--change-suppression-duration ignores inherited ZPM_STATUS, selects suppressed
problems, and requires a filter or --all. It removes and reapplies each verified
manual suppression; notifications may occur briefly and a failed change may
leave the event unsuppressed.
Trigger actions use --host, --problem (expanded trigger name), --severity and
--trigger-id. They ignore inherited event-only filters such as ZPM_STATUS;
explicit event-only switches are rejected. In particular, omit --status (even
--status any) when using a trigger action. To select triggers, use --host,
--problem (trigger name), --severity or --trigger-id. --disable-trigger and
--enable-trigger require a filter or --all and change trigger configuration,
including triggers without outstanding problems, not just problem events.
--disable-trigger adds the trigger-local tag disabled-by=zpm (Zabbix 8+).
--enable-disabled-trigger selects disabled triggers with that manual tag;
its built-in scope needs no additional filter or --all. Both enable actions
remove ZPM's marker when present on Zabbix 8+, preserving every other tag.
Only editable host triggers are selected for writes; template definitions
are excluded. --close-disabled-triggers does not disable triggers.

Environment defaults:
  Each operational option accepts ZPM_<OPTION> (uppercase, hyphens become
  underscores), for example ZPM_URL, ZPM_RELAXED_CA=1, ZPM_HOST, ZPM_FROM,
  ZPM_MAX_ACTIONS. ZPM_ACTION=close (or ZPM_CLOSE=1) selects an action.
  --status, --severity, --event-id and --trigger-id accept comma-separated values, separate
  arguments or repeated switches. Their environment variables accept commas.
  Booleans accept 1/0, true/false, yes/no or on/off.
  Explicit command-line switches override environment defaults.
  Every boolean preference has a --no-* form to override inherited settings.
  --no-full-text restores compact output using the configured description length.
  An explicit --description-length also overrides inherited ZPM_FULL_TEXT.
  Avoid persistent ZPM_YES=1 with a write action unless deliberately automating.
  On Unix, set PAGER="less -R" to use your own pager for long help/listings.
  Unset PAGER for the built-in pager. --no-pager or ZPM_PAGER=0 disables
  paging; explicit --pager overrides the environment's paging preference.
  Optional shell tab completion: load the included zpm-completion.ps1
  (PowerShell) or zpm-completion.bash (Bash). See README for setup and the
  optional PSReadLine MenuComplete / Bash Readline completion preferences.
  Offline browser tools: zpm-command-builder.html generates commands;
  zpm-colour-picker.html previews and exports colour settings.
  See README for the full variable table and precedence rules."""


def parser() -> argparse.ArgumentParser:
    # Python 3.14 added automatic argparse colours, which depend on stdout
    # and environment settings. Keep help and usage errors consistent across
    # Python versions and terminal/pager/redirected output. ZPM's report
    # colour options are independent of argparse's formatting.
    help_options = {"color": False} if sys.version_info >= (3, 14) else {}
    p = PagingArgumentParser(description="Zabbix Problem Manager CLI: manage problems, manual suppressions and host trigger definitions.\n\n" + LIVE_REQUIREMENTS,
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog=HELP_EXAMPLES.rstrip() + "\n\n" + HELP_REFERENCE_NOTES, allow_abbrev=False,
                                **help_options)
    p.add_argument("--help-all", action=HelpSectionAction, const="all", nargs=0, default=argparse.SUPPRESS,
                   help="Show the complete reference, including advanced options and detailed examples, then exit.")
    p.add_argument("--help-examples", action=HelpSectionAction, const="examples", nargs=0, default=argparse.SUPPRESS,
                   help="Show practical command examples only, then exit.")
    p.add_argument("--version", action="version", version=f"Zabbix Problem Manager CLI v{VERSION}")
    p.add_argument("--demo", action=argparse.BooleanOptionalAction, default=None,
                   help="Use realistic in-memory sample problems for all states/severities; never contact Zabbix. Demo writes are simulated and discarded. Environment: ZPM_DEMO.")
    operations = p.add_argument_group("Operations (choose one)")
    action = operations.add_mutually_exclusive_group()
    for name, help_text in [
        ("list", "List matching open problems (default), or opt-in recent recoveries and closed history."),
        ("close", "Manually close eligible problems on enabled triggers."),
        ("close-disabled-triggers", "Close eligible outstanding problems on explicitly disabled triggers."),
        ("close-disabled-hosts", "Close eligible outstanding problems whose associated hosts are all explicitly disabled."),
        ("close-disabled-items", "Close eligible outstanding problems associated with explicitly disabled items."),
        ("suppress", "Manually suppress eligible problems."),
        ("unsuppress", "Remove verified manual suppressions, never maintenance."),
        (CHANGE_SUPPRESSION, "Change verified manual suppression duration; briefly unsuppresses then re-suppresses each matching event."),
        (TRIGGER_LIST, "List disabled host trigger definitions, including those without outstanding problems."),
        ("disable-trigger", "Disable matching enabled, editable host triggers and add disabled-by=zpm (Zabbix 8+)."),
        ("enable-trigger", "Enable matching disabled, editable host triggers."),
        (ENABLE_ZPM_DISABLED, "Re-enable only disabled, editable host triggers with the manual disabled-by=zpm tag (Zabbix 8+); remove that tag."),
    ]:
        action.add_argument("--" + name, dest="action", action="store_const", const=name, help=help_text)
    p.set_defaults(action=None)
    connection = p.add_argument_group("Connection")
    connection.add_argument("--url", type=nonempty, help="HTTPS API endpoint; environment: ZPM_URL or ZABBIX_API_URL.")
    connection.add_argument("--ca", type=nonempty, help="Custom PEM CA certificate; environment: ZPM_CA or ZABBIX_CA_FILE.")
    connection.add_argument("--relaxed-ca", action=argparse.BooleanOptionalAction, default=None,
                   help="Allow legacy certificate extensions; retain chain and hostname verification.")
    connection.add_argument("--token-file", type=nonempty, help="Read API token from a protected file; environment: ZPM_TOKEN_FILE or ZABBIX_API_TOKEN_FILE.")
    connection.add_argument("--timeout", type=positive_int, help="Per-request timeout in seconds (default: 30; max 300).")
    selection = p.add_argument_group("Problem and trigger selection")
    selection.add_argument("--host", type=nonempty, help="Case-insensitive whole host name; * and ? are wildcards. --partial or --regex changes the mode.")
    selection.add_argument("--problem", type=nonempty, help="Case-insensitive whole problem description (expanded trigger name for trigger actions); * and ? are wildcards. --partial or --regex changes the mode.")
    # Severity and status patterns must wait until matching-mode precedence is resolved.
    # Keep commas intact here so regex quantifiers such as {4,7} survive.
    selection.add_argument("--severity", type=nonempty, action="extend", nargs="+", metavar="SEVERITY",
                           help="Severity 0-5 or name/pattern: " + ", ".join(SEVERITIES) + ". Numeric values are exact. Wildcards (*, ?), --partial and --regex match severity names. Select multiple with commas, spaces or repeated switches.")
    selection.add_argument("--status", type=nonempty, action="extend", nargs="+", metavar="STATUS",
                   help="Problem status or pattern: " + ", ".join(STATUSES) + ". Use any for all statuses, including historical closed problems (normal history lookback applies). Wildcards (*, ?), --partial and --regex are supported. Select multiple with commas, spaces or repeated switches. Each pattern must match a known status. Resolved = recently recovered (time window configured in Zabbix); closed = historical recoveries. Both are read-only and opt-in.")
    selection.add_argument("--history-days", type=history_days, metavar="DAYS",
                           help=f"Closed-history lookback by recovery time (default: {DEFAULT_HISTORY_DAYS} days). Start dates or --newer-than override the default, but an explicit --history-days combines both. Event IDs bypass it.")
    selection.add_argument("--event-id", converter=id_string, action=FilterList, metavar="EVENT_ID",
                           help="Exact event ID; select multiple with commas, spaces or repeated switches.")
    selection.add_argument("--trigger-id", converter=id_string, action=FilterList, metavar="TRIGGER_ID",
                           help="Exact trigger ID for trigger actions; multiple IDs separated by commas, spaces or repeated switches. Environment: ZPM_TRIGGER_ID.")
    selection.add_argument("--older-than", type=duration, help="Minimum problem age since start, inclusive, e.g. 7d. Environment: ZPM_OLDER_THAN.")
    selection.add_argument("--newer-than", type=duration, help="Maximum problem age since start, inclusive, e.g. 2h. Environment: ZPM_NEWER_THAN. Combine with --older-than for a relative age range.")
    selection.add_argument("--from", dest="date_from", type=iso_date, metavar="YYYY-MM-DD",
                   help="Problem start date on or after this UTC date (inclusive).")
    selection.add_argument("--to", dest="date_to", type=iso_date, metavar="YYYY-MM-DD",
                   help="Problem start date on or before this UTC date (inclusive).")
    matching = selection.add_mutually_exclusive_group()
    matching.add_argument("--partial", action=argparse.BooleanOptionalAction, default=None,
                           help="Substring matching for plain host, problem, status and severity-name filters. Explicit * and ? still work as whole-value wildcards.")
    matching.add_argument("--regex", action=argparse.BooleanOptionalAction, default=None,
                           help="Case-insensitive Python regular-expression search anywhere in host, problem, status and severity names. Use ^ and $ to anchor matches.")
    selection.add_argument("--all", action=argparse.BooleanOptionalAction, default=None, help="Explicit unfiltered problem or trigger scope; clears inherited selection filters. Cannot be combined with explicit selectors.")
    write = p.add_argument_group("Write confirmation and options")
    consent = write.add_mutually_exclusive_group()
    consent.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=None, help="Preview write actions without changes; optional for listings.")
    consent.add_argument("--yes", action=argparse.BooleanOptionalAction, default=None, help="Authorize non-interactive writes.")
    write.add_argument("--max-actions", type=positive_int,
                   help=f"Abort whole write batch above this many eligible events or triggers (default: {DEFAULT_LIMIT}).")
    write.add_argument("--duration", type=suppress_duration, help="Required for suppression or changing suppression duration: e.g. 2h, or 0/permanent for indefinite suppression.")
    write.add_argument("--message", type=nonempty, help="Optional Zabbix event comment, added with the action.")
    output = p.add_argument_group("Output")
    output.add_argument("--sort-by", type=sort_field, choices=SORT_FIELDS,
                        help="Sort report rows in all output formats: date newest first (start or recovery), severity highest first, host/problem/status case-insensitive A-Z, time-left shortest first (permanent last among known values). Missing values last. Trigger reports support host, problem (trigger name), severity and status. Default: existing report order. Environment: ZPM_SORT_BY.")
    output.add_argument("--reverse", action=argparse.BooleanOptionalAction, default=None,
                        help="Reverse the sort direction, keeping missing values last. Alone, reverses date order for problems or host order for triggers. Never changes write execution order. Environment: ZPM_REVERSE.")
    # A separate negative flag restores the configured compact length without
    # requiring the operator to know or repeat ZPM_DESCRIPTION_LENGTH.
    output.add_argument("--full-text", action=argparse.BooleanOptionalAction, default=None,
                   help="Show untruncated problem or trigger descriptions in text output (wrap within a console table); --no-full-text restores the configured compact length. Environment: ZPM_FULL_TEXT.")
    output.add_argument("--description-length", type=description_length, metavar="N",
                   help=f"Maximum problem or trigger description characters in text output (default: {DEFAULT_DESCRIPTION_LENGTH}, minimum: 4); interactive tables may shorten further to fit the console. Overrides inherited full-text mode. Environment: ZPM_DESCRIPTION_LENGTH.")
    output.add_argument("--raw", action=argparse.BooleanOptionalAction, default=None,
                   help="Print only unaligned pipe-separated event rows, without headings or totals. Diagnostics go to stderr. Environment: ZPM_RAW.")
    output.add_argument("--pager", action=argparse.BooleanOptionalAction, default=None,
                   help="Automatically page long interactive listings and help (default: on); --no-pager disables it. On Unix, PAGER selects a pager (e.g. less -R), otherwise use the built-in pager. Never pages raw, JSON, CSV, redirected output or writes. Environment: ZPM_PAGER; explicit --pager overrides ZPM_PAGER=0.")
    output.add_argument("--colour", action=argparse.BooleanOptionalAction, default=None,
                        help="Colour the terminal report (default: on); --no-colour disables colour and blinking. Environment: ZPM_COLOUR; respects NO_COLOR by default.")
    output.add_argument("--colour-theme", type=colour_theme, choices=COLOUR_THEMES, default=None,
                        help="Foreground palette for auto, dark or light terminal backgrounds. Auto uses the explicit report background, then COLORFGBG if available; otherwise dark. Environment: ZPM_COLOUR_THEME.")
    output.add_argument("--foreground", type=base_colour_value, metavar="COLOUR",
                        help="Default text colour for ZPM report output only: named colour, six-digit RGB or default (terminal foreground). Individual colour-map and theme colours win. Environment: ZPM_FOREGROUND.")
    output.add_argument("--background", type=base_colour_value, metavar="COLOUR",
                        help="Background of ZPM report lines only: named colour, six-digit RGB or default (terminal background). Does not change the shell or terminal colour scheme. Environment: ZPM_BACKGROUND.")
    output.add_argument("--colour-map", action="extend", nargs="+", metavar="NAME=COLOUR",
                        help="Override individual status, severity and report-field colours/blinking. Keys accept * and ? wildcards, or a regex: prefix for regular expressions, independent of problem filters. Later matching assignments win, e.g. disabled*=grey,disabled-host=orange. Keys: event-id, time, time-left, host, problem, outcome, header, separator, banner, scope, summary, detail, warning-message, error-message, plus all statuses/severities. Time Left categories: time-left-days, time-left-hours, time-left-minutes, time-left-permanent, time-left-unknown, time-left-expired. Custom time-left[START..END] ranges (e.g. time-left[0..1h]=red:blink) take precedence; start inclusive, end exclusive, optional open end, last matching range wins. Repeatable; use FOREGROUND or FOREGROUND/BACKGROUND, with hex RGB, named colours, default (reset) or - (preserve), optionally followed by :blink, :steady, :default or :-. Without a dash, omitted properties reset to their defaults; with a dash, omitted properties are preserved. Environment: ZPM_COLOUR_MAP.")
    output.add_argument("--json", action=argparse.BooleanOptionalAction, default=None, help="Emit one machine-readable JSON report to stdout; descriptions are always complete.")
    output.add_argument("--csv", action=argparse.BooleanOptionalAction, default=None,
                        help="Emit comma-separated headers and rows for problems or triggers, with complete descriptions, separate UTC timestamps and write outcomes. Diagnostics on stderr; no colours, summaries or pager on stdout. Environment: ZPM_CSV.")
    return p


# ---------------------------------------------------------------------------
# Shell completion (local only)
# ---------------------------------------------------------------------------

def completion_candidates(previous: list[str], current: str) -> list[str]:
    """Return literal prefix completions for an unfinished command line."""
    # Derive switch names and argument arities from the actual argparse
    # definitions, including BooleanOptionalAction's --no-* options.
    # Do NOT parse the unfinished command, load environment defaults, or
    # construct a client: completion also works with no credentials.
    actions = {option: action for action in parser()._actions
               for option in action.option_strings if action.help != argparse.SUPPRESS}
    values = {
        "--status": (*STATUSES, "any"),
        "--severity": (*SEVERITIES, "not-classified", *(str(i) for i in range(len(SEVERITIES)))),
        "--duration": ("permanent", "0", "30m", "1h", "2h", "1d", "7d"),
        "--older-than": ("1h", "1d", "7d", "30d"),
        "--newer-than": ("30m", "1h", "2h", "1d", "7d", "30d"),
        "--colour-theme": COLOUR_THEMES,
        "--sort-by": SORT_FIELDS,
        "--foreground": (*NAMED_COLOURS, "default"),
        "--background": (*NAMED_COLOURS, "default"),
    }

    def options(prefix: str) -> list[str]:
        return sorted(option for option in actions if option.startswith(prefix))

    def value_matches(option: str, prefix: str) -> list[str]:
        # Preserve the already entered part of comma-separated selectors.
        # Incomplete regexes are just text here; only suggest known literal
        # names and do not try to validate the expression while typing.
        head, separator, tail = prefix.rpartition(",") if option in ("--status", "--severity", "--colour-map") else ("", "", prefix)
        if option == "--colour-map":
            # Use the same comma grammar as colour_assignments, so a regex
            # such as disabled-.{4,7} can still complete its colour value.
            tail = split_filter_patterns(prefix, regex_mode=True)[-1]
            head, separator = prefix[:len(prefix)-len(tail)], ""
            name, equals, value = tail.rpartition("=")
            if equals:
                try:
                    colour_pattern_keys(name)
                except argparse.ArgumentTypeError:
                    return []
                shade, colon, modifier = value.partition(":")
                if colon:
                    try:
                        colour_override(shade)
                    except argparse.ArgumentTypeError:
                        return []
                    return [head + separator + name + "=" + shade + ":" + choice
                            for choice in ("blink", "steady", "default", "-") if choice.startswith(modifier.casefold())]
                fg, slash, bg = value.partition("/")
                if slash:
                    try:
                        if fg.strip() != "-":
                            colour_value(fg)
                    except argparse.ArgumentTypeError:
                        return []
                    return [head + separator + name + "=" + fg + "/" + choice
                            for choice in (*NAMED_COLOURS, "default", "-") if choice.startswith(bg.casefold())]
                return [head + separator + name + "=" + choice for choice in (*NAMED_COLOURS, "default", "-")
                        if choice.startswith(value.casefold())]
            if tail.casefold().startswith("time-left[") and "*" not in tail and "?" not in tail:
                try:
                    time_left_range(tail)
                except argparse.ArgumentTypeError:
                    return []
                return [head + tail + "="]
            if "*" in tail or "?" in tail or tail.casefold().startswith("regex:"):
                try:
                    colour_pattern_keys(tail)
                except argparse.ArgumentTypeError:
                    return []
                return [head + tail + "="]
            result = [head + key + "=" for key in COLOUR_KEYS if key.startswith(tail.casefold())]
            if "regex:".startswith(tail.casefold()) and tail:
                result.append(head + "regex:")
            return result
        return [head + separator + choice for choice in values.get(option, ())
                if choice.casefold().startswith(tail.casefold())]

    # Shells may pass the opening quote while a quoted word is unfinished.
    if current.startswith(("'", '"')):
        quote = current[0]
        current = current[1:]
        if current.endswith(quote):
            current = current[:-1]
    if current.startswith("-"):
        option, equals, prefix = current.partition("=")
        if equals and option in actions:
            return [option + "=" + value for value in value_matches(option, prefix)]
        return options(current)

    active = None
    for token in previous:
        # Bash may treat '=' as a separate word when completing --name=value.
        if token == "=" and active:
            continue
        if token.startswith("-"):
            option, equals, _ = token.partition("=")
            action = actions.get(option)
            active = option if action and action.nargs != 0 and not equals else None
        elif active and actions[active].nargs not in ("+", "*"):
            active = None
    if active:
        return value_matches(active, current)
    return options("") if not current else []


# ---------------------------------------------------------------------------
# 11. Environment defaults: explicit CLI wins
# ---------------------------------------------------------------------------
# Resolve preferences once, before any connection. Do not construct shell
# command strings from environment variables: that introduces quoting,
# injection and list-merging problems. Explicit repeatable values replace the
# inherited list rather than appending. Action, matching and consent are
# mutually exclusive groups: an explicit CLI choice replaces the entire group.
# --all also discards inherited selectors. Otherwise independent filters
# intersect normally. This enables safe reusable shell profiles.

def apply_environment(p: argparse.ArgumentParser, a: argparse.Namespace):
    """Fill omitted options; explicit CLI values and exclusive groups win.

    Parse values with the same validators used by argparse. Do not construct
    shell command strings or expose secret environment values in diagnostics.
    """
    # Alias order encodes precedence (ZPM_* first, then legacy ZABBIX_*).
    # Empty means unset; a present malformed value is reported rather than
    # silently falling through to a lower-priority setting.
    def get(names):
        for name in names:
            value = os.environ.get(name)
            if value is not None and value != "":
                return name, value
        return None, None

    # Strict boolean spelling matters for options such as ZPM_YES and ZPM_ALL:
    # arbitrary nonempty text must not be interpreted as permission.
    def env_bool(name):
        key, value = get((name,))
        if key is None:
            return False
        normalized = value.strip().casefold()
        if normalized in ("1", "true", "yes", "on"):
            return True
        if normalized in ("0", "false", "no", "off"):
            return False
        p.error(f"{name}: expected 1/0, true/false, yes/no or on/off.")

    # Use argparse's converter for inherited values. Repeatable settings use
    # comma-separated environment lists; explicit CLI lists win in full.
    # Validation errors name the actual setting.
    def scalar(dest, names, converter, multiple=False):
        if getattr(a, dest) is not None:
            return
        name, value = get(names)
        if name is None:
            return
        try:
            if multiple:
                value = comma_values(value, converter)
            else:
                value = converter(value)
        except (argparse.ArgumentTypeError, ValueError, TypeError) as exc:
            p.error(f"{name}: {exc}")
        setattr(a, dest, value)

    if a.demo is None:
        a.demo = env_bool("ZPM_DEMO")
    # An explicitly requested demo starts with a listing, not a persistent
    # automation action intended for the live server. Explicit demo actions
    # are still supported and go only to the in-memory transport.
    if a.demo and a.action is None:
        a.action = "list"
    # An explicitly selected operation replaces ALL environment action flags,
    # including malformed/contradictory values that no longer apply.
    if a.action is None:
        chosen = []
        name, value = get(("ZPM_ACTION",))
        if name:
            value = value.strip().lower().replace("_", "-")
            if value not in ACTIONS:
                p.error("ZPM_ACTION: expected one of: " + ", ".join(ACTIONS) + ".")
            chosen.append(value)
        for action in ACTIONS:
            if env_bool("ZPM_" + action.upper().replace("-", "_")):
                chosen.append(action)
        if len(set(chosen)) > 1:
            p.error("Conflicting environment actions; set only one ZPM_ACTION or operation flag, or specify an operation on the command line.")
        a.action = chosen[0] if chosen else "list"

    # Scalars have one uniform ZPM_* name and legacy connection aliases.
    if not a.demo:
        scalar("url", ("ZPM_URL","ZABBIX_API_URL"), nonempty)
        scalar("ca", ("ZPM_CA","ZABBIX_CA_FILE"), nonempty)
        scalar("token_file", ("ZPM_TOKEN_FILE","ZABBIX_API_TOKEN_FILE"), nonempty)
        scalar("timeout", ("ZPM_TIMEOUT",), positive_int)
    scalar("max_actions", ("ZPM_MAX_ACTIONS",), positive_int)
    if a.timeout is None:
        a.timeout = 30
    if a.max_actions is None:
        a.max_actions = DEFAULT_LIMIT
    if a.relaxed_ca is None:
        a.relaxed_ca = False if a.demo else env_bool("ZPM_RELAXED_CA")
    # An explicitly enabled format overrides the inherited output group.
    # Preserve the legacy explicit raw+JSON combination (JSON wins), but
    # reject ambiguous explicit CSV combinations. Negation disables only
    # that format, allowing other configured formats to apply normally.
    # With no positive CLI selection, JSON > CSV > raw; skip lower-priority
    # environment values as soon as a higher-priority format is enabled.
    formats = ("json", "csv", "raw")
    explicit_formats = [name for name in formats if getattr(a, name) is True]
    if "csv" in explicit_formats and len(explicit_formats) > 1:
        p.error("--csv cannot be combined with --json or --raw. Choose one output format.")
    if explicit_formats:
        for name in formats:
            if getattr(a, name) is None:
                setattr(a, name, False)
    else:
        selected_format = False
        for name in formats:
            value = getattr(a, name)
            if value is None:
                value = False if selected_format else env_bool("ZPM_" + name.upper())
                setattr(a, name, value)
            selected_format = selected_format or value
    inherited_sort = a.sort_by is None
    scalar("sort_by", ("ZPM_SORT_BY",), sort_field)
    if a.action in TRIGGER_ACTIONS and a.sort_by in ("date", "time-left"):
        # A persistent problem-list preference must not break trigger
        # management. An explicit incompatible field is a usage error.
        if not inherited_sort:
            p.error(f"--sort-by {a.sort_by} is only available for problem reports; use host, problem, severity or status for triggers.")
        a.sort_by = None
    if a.reverse is None:
        a.reverse = env_bool("ZPM_REVERSE")
    if a.pager is None:
        a.pager = env_bool("ZPM_PAGER") if get(("ZPM_PAGER",))[0] is not None else True
    if a.colour is None:
        a.colour = env_bool("ZPM_COLOUR") if get(("ZPM_COLOUR",))[0] is not None else not bool(os.environ.get("NO_COLOR"))
    scalar("colour_theme", ("ZPM_COLOUR_THEME",), colour_theme)
    if a.colour_theme is None:
        a.colour_theme = "auto"
    # Keep explicit `default` distinct from a missing switch while resolving
    # environment precedence; only afterwards convert to RGB or None.
    scalar("foreground", ("ZPM_FOREGROUND",), base_colour_value)
    scalar("background", ("ZPM_BACKGROUND",), base_colour_value)
    a.foreground = colour_value(a.foreground or "default")
    a.background = colour_value(a.background or "default")
    # Resolve each matched label in the order environment, then CLI. A full
    # assignment still replaces all properties; a dash preserves that slot.
    # Defer validation of individual components until precedence is settled,
    # so a valid replacement can override an invalid inherited component.
    inherited_values = [os.environ["ZPM_COLOUR_MAP"]] if get(("ZPM_COLOUR_MAP",))[0] else []
    explicit_values = a.colour_map or []
    try:
        inherited_ranges = colour_range_keys(inherited_values)
    except argparse.ArgumentTypeError as exc:
        p.error(f"ZPM_COLOUR_MAP: {exc}")
    try:
        explicit_ranges = colour_range_keys(explicit_values)
    except argparse.ArgumentTypeError as exc:
        p.error(f"--colour-map: {exc}")
    range_keys = list(dict.fromkeys((*inherited_ranges, *explicit_ranges)))
    # Discover both sources first so *=default also clears inherited dynamic
    # ranges, and wildcards can target range rules just like ordinary keys.
    try:
        inherited_palette = colour_assignments(inherited_values, range_keys)
    except argparse.ArgumentTypeError as exc:
        p.error(f"ZPM_COLOUR_MAP: {exc}")
    try:
        explicit_palette = colour_assignments(explicit_values, range_keys)
    except argparse.ArgumentTypeError as exc:
        p.error(f"--colour-map: {exc}")
    a.colour_map = {}
    a.background_map = {}
    a.blink_map = {}
    ordered_keys = [key for key in inherited_palette if key not in explicit_palette] + list(explicit_palette)
    for key in ordered_keys:
        # Each component retains its last effective source for precise error
        # messages. Preserve means inherit the prior assignment for that key,
        # not copy an RGB from whatever theme happens to be selected today.
        resolved = [("default", "ZPM_COLOUR_MAP")] * 3
        for source, palette in (("ZPM_COLOUR_MAP", inherited_palette), ("--colour-map", explicit_palette)):
            for value in palette.get(key, ()):
                for index, part in enumerate(colour_components(value)):
                    if part != "-":
                        resolved[index] = (part, source)
        for (part, source), convert, target in zip(resolved, (colour_value, colour_value, blink_value),
                                                     (a.colour_map, a.background_map, a.blink_map)):
            try:
                result = convert(part)
            except argparse.ArgumentTypeError as exc:
                p.error(f"{source}: {key}: {exc}")
            if result is not None:
                target[key] = result
    # Store the ordered, effective numeric ranges separately from the three
    # attribute maps. A fully reset rule disappears, exposing the next range
    # or duration category instead of masking it with an empty style.
    a.time_left_ranges = tuple(time_left_range(key) for key in ordered_keys
                               if key.startswith("time-left[") and
                               any(key in palette for palette in (a.colour_map, a.background_map, a.blink_map)))
    # An explicit length selects compact mode even with full-text inherited;
    # explicit full-text still takes precedence over that length.
    if a.full_text is None:
        # An explicit length selects compact output even with ZPM_FULL_TEXT=1.
        a.full_text = False if a.description_length is not None else env_bool("ZPM_FULL_TEXT")
    if not a.full_text:
        scalar("description_length", ("ZPM_DESCRIPTION_LENGTH",), description_length)
    if a.description_length is None:
        a.description_length = DEFAULT_DESCRIPTION_LENGTH

    # This registry also drives the --all precedence behaviour. Adding a
    # scope-affecting option requires updates here, selected(), and parse()'s
    # scope check, so explicit scope/consent rules stay aligned.
    pattern_sources = {dest: f"--{dest}" if getattr(a, dest) is not None else f"ZPM_{dest.upper()}"
                       for dest in ("severity", "status")}
    selectors = [
        ("host", "ZPM_HOST", nonempty, False),
        ("problem", "ZPM_PROBLEM", nonempty, False),
        # Defer splitting raw environment strings until the effective
        # matching mode is known, just as for command-line patterns.
        ("severity", "ZPM_SEVERITY", nonempty, False),
        ("status", "ZPM_STATUS", nonempty, False),
        ("event_id", "ZPM_EVENT_ID", id_string, True),
        ("older_than", "ZPM_OLDER_THAN", duration, False),
        ("newer_than", "ZPM_NEWER_THAN", duration, False),
        ("date_from", "ZPM_FROM", iso_date, False),
        ("date_to", "ZPM_TO", iso_date, False),
    ]
    # Trigger actions have a separate selection domain. Inherited event-only
    # defaults must not narrow selection or count as permission for a write.
    if a.action in TRIGGER_ACTIONS:
        selectors = [entry for entry in selectors if entry[0] in ("host", "problem", "severity")]
        selectors.append(("trigger_id", "ZPM_TRIGGER_ID", id_string, True))
        # A caller often builds a problem list and then adds a trigger action.
        # Do not silently drop explicit problem filters: that could broaden a
        # write to unrelated triggers. Explain the conflict and its remedy,
        # including the distinction between event IDs and trigger IDs.
        action_scope = {
            TRIGGER_LIST: "lists disabled triggers",
            "disable-trigger": "disables matching enabled triggers",
            "enable-trigger": "enables matching disabled triggers",
            ENABLE_ZPM_DISABLED: "enables only triggers marked as disabled by ZPM",
        }[a.action]
        for dest, flag in (("status", "--status"), ("event_id", "--event-id"),
                           ("older_than", "--older-than"), ("newer_than", "--newer-than"), ("date_from", "--from"),
                           ("date_to", "--to"), ("history_days", "--history-days"),
                           ("duration", "--duration"), ("message", "--message")):
            if getattr(a, dest) is None:
                continue
            if dest == "status":
                detail = (f"--status filters problems; --{a.action} {action_scope},\n"
                          "even when they have no outstanding problems.\n"
                          "Remove --status. To select triggers, use --host, --problem (trigger name),\n"
                          "--severity or --trigger-id.")
            elif dest == "event_id":
                detail = ("An event ID identifies a problem, not a trigger.\n"
                          "Remove --event-id and use --trigger-id with the actual trigger ID.")
            elif dest == "duration":
                detail = ("A duration applies to problem suppression, not trigger configuration.\n"
                          "Remove --duration, or use --suppress to silence a problem temporarily.")
            elif dest == "message":
                detail = ("--message adds a comment to a problem event, not to a trigger.\n"
                          "Remove --message from this command.")
            else:
                detail = (f"{flag} filters problem history or start time, not trigger definitions.\n"
                          f"Remove {flag}, or use --list to filter problems by time.")
            p.error(f"{flag} cannot be used with --{a.action}.\n{detail}")
    elif a.trigger_id is not None:
        p.error(f"--trigger-id cannot be used with --{a.action}.\n"
                "A trigger ID identifies a trigger, not a problem. Use --event-id with the\n"
                "actual problem event ID, or use --list-disabled-triggers, --disable-trigger\n"
                "or --enable-trigger with --trigger-id.")
    cli_all = a.all is True
    cli_filters = any(getattr(a,dest) is not None for dest, _, _, _ in selectors)
    if a.all is None:
        # An explicit selector overrides an inherited broad scope.
        a.all = False if cli_filters or a.demo else env_bool("ZPM_ALL")
    # Explicit --all discards inherited selectors, but explicit conflicting
    # CLI selectors still get the normal validation error.
    if not cli_all and not a.demo:
        for dest, name, converter, multiple in selectors:
            # This explicit action intrinsically selects suppressed problems.
            # An inherited default such as active,resolved is for ordinary
            # listing, not this operation. Explicit --status still restricts
            # the selection; do not treat the intrinsic category as consent.
            if dest == "status" and a.action == CHANGE_SUPPRESSION and a.status is None:
                continue
            scalar(dest, (name,), converter, multiple)
    # A CLI mode (including an explicitly negated flag) overrides the whole
    # inherited mode group. Explicit --all discards inherited text filters.
    # Reject retired positive/malformed settings instead of reinterpreting a
    # previous matching mode silently. Explicit CLI mode/negation or --all
    # supersedes inherited settings.
    if a.regex is None and a.partial is None and not cli_all:
        for retired in ("ZPM_EXACT", "ZPM_WILDCARD"):
            _, value = get((retired,))
            if value is not None and value.strip().casefold() not in ("0", "false", "no", "off"):
                p.error(f"{retired} has been removed. Unset it; the default is whole-string wildcard matching. Use --partial or --regex to change mode.")
        a.regex, a.partial = env_bool("ZPM_REGEX"), env_bool("ZPM_PARTIAL")
        if a.regex and a.partial:
            p.error("ZPM_REGEX and ZPM_PARTIAL cannot both be enabled. Choose one matching mode.")
    a.regex, a.partial = bool(a.regex), bool(a.partial)
    for dest, expand in (("severity", expand_severity_patterns), ("status", expand_status_patterns)):
        raw = getattr(a, dest)
        if raw is None:
            continue
        try:
            setattr(a, dest, expand([raw] if isinstance(raw, str) else raw, a.partial, a.regex))
        except argparse.ArgumentTypeError as exc:
            p.error(f"{pattern_sources[dest]}: {exc}")
    # A common persistent listing preference is active,resolved. On writes,
    # remove only the recovered categories inherited from ZPM_STATUS.
    # Never remove an explicit CLI restriction, or turn a recovered-only
    # default into an unfiltered write. Work on canonical names after pattern
    # expansion, including wildcard, partial and regex defaults.
    a.ignored_recovered_statuses = []
    if a.action != "list" and pattern_sources["status"] == "ZPM_STATUS" and a.status:
        retained = [status for status in a.status if status not in RECOVERED_STATUSES]
        if not retained:
            p.error("ZPM_STATUS selects only recovered problems, which are read-only. Specify an open status, e.g. --status active, for this write action.")
        a.ignored_recovered_statuses = [status for status in a.status if status in RECOVERED_STATUSES]
        a.status = retained
    # Closed history is opt-in. If the user supplies start dates (from CLI
    # or environment), or a maximum age, the start bounds define history scope; do not silently
    # apply an inherited recovery lookback. An explicit CLI --history-days is
    # still honored and intentionally intersects both time constraints.
    if (not a.demo and a.action == "list" and "closed" in (a.status or [])
            and a.date_from is None and a.date_to is None and a.newer_than is None and not a.event_id):
        scalar("history_days", ("ZPM_HISTORY_DAYS",), history_days)

    # An explicit choice in a mutually exclusive group replaces all defaults.
    # A read-only operation never inherits permission to write.
    if a.yes is None and a.dry_run is None:
        a.yes = env_bool("ZPM_YES") if a.action not in READ_ACTIONS else False
        a.dry_run = env_bool("ZPM_DRY_RUN")
        if a.yes and a.dry_run:
            p.error("ZPM_YES and ZPM_DRY_RUN cannot both be enabled.")
    a.yes, a.dry_run = bool(a.yes), bool(a.dry_run)
    # Persistent settings may belong to another operation. Ignore an inherited
    # suppression duration on listing or closing, for example; parse() rejects
    # irrelevant options when explicitly supplied on the command line.
    if a.action in DURATION_ACTIONS:
        scalar("duration", ("ZPM_DURATION",), suppress_duration)
    if a.action not in READ_ACTIONS and a.action not in TRIGGER_ACTIONS:
        scalar("message", ("ZPM_MESSAGE",), nonempty)


# ---------------------------------------------------------------------------
# 12. Semantic argument validation before any API operation
# ---------------------------------------------------------------------------
# argparse validates individual values and exclusive groups. These checks cover
# relations among them after applying environment defaults. Usage errors go to
# parser.error (exit 2) before credentials/network/API setup.

def interactive_terminal() -> bool:
    """Never request confirmation if stdin or stdout is redirected."""
    return bool(getattr(sys.stdin, "isatty", lambda: False)()
                and getattr(sys.stdout, "isatty", lambda: False)())


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    p = parser()
    args = sys.argv[1:] if argv is None else argv
    p.page_help = help_paging_preference(args)
    a = p.parse_args(args)
    apply_environment(p, a)
    if a.date_from is not None and a.date_to is not None and a.date_from > a.date_to:
        p.error("--from must be on or before --to.")
    if a.older_than is not None and a.newer_than is not None and a.older_than > a.newer_than:
        p.error("--older-than must be less than or equal to --newer-than (minimum age cannot exceed maximum age).")
    # Represent an inclusive end date by exclusive next-midnight. This avoids
    # off-by-one errors at 23:59:59 and local timezone/DST conversions.
    a.date_from_epoch = utc_midnight(a.date_from) if a.date_from is not None else None
    a.date_to_epoch = utc_midnight(a.date_to) + 86400 if a.date_to is not None else None
    # Scope is explicit through selectors, --all or category cleanup; consent
    # alone is never permission to apply an unfiltered general operation.
    other_filters = any((a.host, a.problem, a.severity, a.event_id, a.trigger_id,
                         a.older_than, a.newer_than, a.date_from, a.date_to))
    filters = other_filters or bool(a.status)
    # "any" (or an equivalent pattern/list) inherited from ZPM_STATUS
    # retains every open status after the read-only statuses are removed.
    # Such a selection does not narrow a write and cannot replace --all.
    # Selecting every severity (including via wildcard/regex/environment)
    # does not narrow scope either. Keep other_filters for the --all conflict
    # check, where even a redundant explicit selector is still a conflict.
    severity_narrows = bool(a.severity and set(a.severity) != set(range(len(SEVERITIES))))
    write_filters = severity_narrows or any((a.host, a.problem, a.event_id, a.trigger_id,
                                             a.older_than, a.newer_than, a.date_from, a.date_to)) or bool(
                         a.status and set(a.status) != set(STATUSES) - RECOVERED_STATUSES)
    if a.timeout > 300:
        p.error("--timeout must not exceed 300 seconds.")
    if a.all and filters:
        p.error("--all cannot be combined with selection filters.")
    # Include historical and recent recoveries in the unfiltered demo view.
    # Set this after the explicit scope check: --demo --all is legal, and
    # demo writes never inherit an implicitly broad status selection.
    if a.demo and a.action == "list" and a.status is None:
        a.status = list(STATUSES)
    # Wildcards match the whole value (including under --partial); regex
    # searches anywhere; partial plain text is a literal substring.
    a.host_pattern = a.problem_pattern = None
    # Compile early, even for read-only lists, so malformed regexes produce
    # usage errors before touching Zabbix. Plain partial expressions do not
    # need a compiled pattern; explicit wildcard expressions do.
    for name in ("host", "problem"):
        value = getattr(a, name)
        if value is not None:
            try:
                compiled = compile_filter_pattern(value, a.partial, a.regex)
            except (re.error, OverflowError, RecursionError) as exc:
                kind = "regular expression" if a.regex else "wildcard pattern"
                p.error(f"Invalid {kind} for --{name} (or ZPM_{name.upper()}): {exc}.")
            setattr(a, name + "_pattern", compiled)
    # dry-run is a harmless building-block convenience for list; write consent,
    # comments and suppression duration are not meaningful on a list.
    if a.action != "list" and RECOVERED_STATUSES.intersection(a.status or []):
        if set(a.status) == set(STATUSES):
            p.error("--status any (or an equivalent all-status selection) includes resolved and closed; recovered problems are read-only. For writes, select an open status, another filter, or --all.")
        p.error("--status resolved and --status closed are only valid for listing; recovered problems are read-only.")
    if a.history_days is not None and "closed" not in (a.status or []):
        p.error("--history-days requires --status closed (historical recoveries). Resolved uses the recent-recovery time window configured in Zabbix.")
    # The built-in 30-day lookback is a fallback for an otherwise unbounded
    # closed listing. A start-date bound, maximum age or explicit event ID replaces it.
    # Preserve the old harmless default for other operations.
    if a.history_days is None and not ("closed" in (a.status or []) and
                                      (a.date_from is not None or a.date_to is not None or a.newer_than is not None or a.event_id)):
        a.history_days = DEFAULT_HISTORY_DAYS
    a.interactive = False
    if a.action in READ_ACTIONS:
        if a.yes:
            p.error("--yes is only valid for a write action; listing is always read-only.")
        if a.duration is not None or a.message:
            p.error("--duration and --message require a write action.")
        # Listing always makes read-only API requests. Accept --dry-run
        # as a harmless no-op for users building commands incrementally.
    else:
        # Retain explicit consent in automation. Interactive users may
        # confirm the fixed preview, but must still specify a write scope.
        if not (a.yes or a.dry_run):
            if a.raw or a.json or a.csv or not interactive_terminal():
                p.error("A write action requires --yes or --dry-run when not using interactive text output. Use --dry-run to preview or --yes to apply.")
            a.interactive = True
        if not write_filters and not a.all and a.action not in CLEANUP_STATUSES and a.action != ENABLE_ZPM_DISABLED:
            if a.action in TRIGGER_ACTIONS:
                p.error("No trigger filters specified. Use --host, --problem, --severity or --trigger-id, or --all to explicitly select every eligible trigger.")
            p.error("An unfiltered write requires --all. Choose a filter that narrows the selection, or explicitly select all eligible problems. Disabled cleanup actions already define their scope.")
        if a.action in DURATION_ACTIONS and a.duration is None:
            p.error(f"--{a.action} requires --duration, e.g. 2h or 0/permanent.")
        if a.action not in DURATION_ACTIONS and a.duration is not None:
            p.error("--duration is only valid with --suppress or --change-suppression-duration.")
        if a.message and len(a.message) > 2048:
            p.error("--message must not exceed 2048 characters.")
    return a


# ---------------------------------------------------------------------------
# 13. Connection configuration and credential loading
# ---------------------------------------------------------------------------
# There is no local token/settings database. Consume the operator's secret
# through the environment or an existing token file. A file path can be a CLI
# argument without exposing the token in process arguments. ZPM neither
# creates nor manages secret files; their permissions are the operator's job.

def config(a: argparse.Namespace) -> Rpc:
    url = a.url or os.environ.get("ZPM_URL") or os.environ.get("ZABBIX_API_URL", "")
    ca = a.ca or os.environ.get("ZPM_CA") or os.environ.get("ZABBIX_CA_FILE")
    token_file = a.token_file or os.environ.get("ZPM_TOKEN_FILE") or os.environ.get("ZABBIX_API_TOKEN_FILE")
    # Prefer the consistent ZPM_ namespace, but honour existing deployments.
    # Empty variables are treated as unset; a nonempty invalid token must
    # not silently fall back to another credential. Token files still win.
    token = os.environ.get("ZPM_API_TOKEN") or os.environ.get("ZABBIX_API_TOKEN", "")
    if token_file:
        # Accept the optional BOM produced by Windows editors. Bound the file
        # read, remove ordinary surrounding whitespace and avoid echoing
        # secret file contents in diagnostics.
        try:
            with Path(token_file).open("r", encoding="utf-8-sig") as f:
                raw_token = f.read(4097)
                if len(raw_token) > 4096:
                    raise ConfigError("API token file is too large.")
                token = raw_token.strip()
        except (OSError, UnicodeError, ValueError):
            raise ConfigError("Unable to read the API token file.") from None
    if not token.strip():
        raise ConfigError("Set ZPM_API_TOKEN or use --token-file.")
    return Rpc(url, token.strip(), ca, a.timeout, relaxed_ca=a.relaxed_ca)


# ---------------------------------------------------------------------------
# 14. Reporting contract and output
# ---------------------------------------------------------------------------
# Maintain one report structure across formats. It records selection,
# eligibility and each row's outcome. Tools need not scrape a text table.
# Keep field names stable; text sanitation/truncation must not alter JSON.

def new_report(a: argparse.Namespace) -> dict:
    report = {"version": VERSION, "action": a.action, "dry_run": a.dry_run, "matched": 0,
              "eligible": 0, "unmatched_event_ids": [], "max_actions": a.max_actions,
              "limit_exceeded": False, "problems": []}
    if a.action in TRIGGER_ACTIONS:
        del report["problems"], report["unmatched_event_ids"]
        report.update(triggers=[], unmatched_trigger_ids=[])
        if a.action == "disable-trigger":
            report["trigger_warning"] = "Disabling triggers stops evaluation and adds the disabled-by=zpm tag."
        elif a.action in ("enable-trigger", ENABLE_ZPM_DISABLED):
            report["trigger_warning"] = "Re-enabling triggers can generate new problems and notifications."
    if a.demo:
        report["demo"] = True
    if a.action == CHANGE_SUPPRESSION:
        report["suppression_change_warning"] = ("Demo: suppression changes are simulated; no real alert or event is affected."
                                                  if a.demo else SUPPRESSION_CHANGE_WARNING)
    if a.date_from is not None or a.date_to is not None:
        report["date_range"] = {"from": a.date_from.isoformat() if a.date_from else None,
                                "to": a.date_to.isoformat() if a.date_to else None,
                                "timezone": "UTC", "inclusive": True}
    if a.newer_than is not None or a.older_than is not None:
        report["age_range"] = {"minimum_seconds": a.older_than, "maximum_seconds": a.newer_than, "inclusive": True}
    return report


def natural_join(items: list[str]) -> str:
    """Join status descriptions in ordinary English."""
    if len(items) <= 1:
        return items[0] if items else ""
    if len(items) == 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


def read_recent_period(rpc) -> int | None:
    """Read the server's OK-display period for the human-readable heading."""
    # Zabbix, not the CLI, decides which recovered rows problem.get returns
    # with recent=true. The setting is informational; lack of permission to
    # read it must never invalidate an otherwise successful problem listing.
    try:
        result = rpc.call("settings.get", {"output": ["ok_period"]})
    except ApiError:
        return None
    if not isinstance(result, dict):
        return None
    value = result.get("ok_period")
    if type(value) not in (str, int):
        return None
    # Zabbix accepts seconds or a time-unit suffix, including zero. Unlike
    # the CLI's own relative-duration options, no unit is required here.
    match = re.fullmatch(r"([0-9]{1,9})([smhd]?)", str(value).strip().lower())
    if not match:
        return None
    seconds = int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]
    return seconds if seconds <= 86400 else None


def format_recent_period(seconds: int) -> str:
    """Use exact, readable durations for display without rounding."""
    parts = []
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        count, seconds = divmod(seconds, size)
        if count:
            parts.append(f"{count} {unit}{'' if count == 1 else 's'}")
    return " ".join(parts) or "0 seconds"


def display_scope(a: argparse.Namespace, recent_period: int | None = None) -> list[str]:
    """Explain the effective selection, not the statuses in returned rows.

    This uses the parsed arguments AFTER environment/CLI precedence, and
    distinguishes the recent source from the history query. It works even
    for zero matches and avoids changing anything in JSON or raw output.
    """
    statuses = list(dict.fromkeys(a.status or []))
    if a.action in CLEANUP_STATUSES:
        # Cleanup implicitly restricts the category even if --status was
        # omitted. An incompatible explicit category leaves an empty scope.
        cleanup = CLEANUP_STATUSES[a.action]
        if statuses and cleanup not in statuses:
            return ["Showing: No problems (the status filter excludes this cleanup category)"]
        statuses = [cleanup]
    if a.action == CHANGE_SUPPRESSION:
        if statuses and "suppressed" not in statuses:
            return ["Showing: No problems (the status filter excludes suppressed problems)"]
        return ["Showing: Suppressed problems (only verified manual suppressions can be changed)"]
    if not statuses:
        return ["Showing: Unresolved problems"]

    simple_labels = {
        "active": "active", "acknowledged": "acknowledged",
        "suppressed": "suppressed", "resolved": "recently resolved",
        "closed": "historical closed",
    }
    other_labels = {
        "disabled-trigger": "problems with disabled triggers",
        "disabled-host": "problems on disabled hosts",
        "disabled-item": "problems with disabled items",
        "unavailable": "problems with unavailable metadata",
    }
    # Share the noun "problems" across ordinary adjectives, but keep the
    # explanatory wording for disabled and unavailable metadata.
    simple = [simple_labels[status] for status in statuses if status in simple_labels]
    descriptions = [natural_join(simple) + " problems"] if simple else []
    descriptions.extend(other_labels[status] for status in statuses if status in other_labels)
    heading = "All problem statuses" if set(statuses) == set(STATUSES) else natural_join(descriptions)
    heading = heading[0].upper() + heading[1:]
    details = []
    if "resolved" in statuses:
        setting = 'Zabbix\'s "Display OK triggers for" setting'
        if recent_period is None:
            details.append(f"Recently resolved: Uses {setting} (value unavailable via API).")
        elif recent_period == 0:
            details.append(f"Recently resolved: {setting} is set to 0 seconds.")
        else:
            details.append(f"Recently resolved: Last {format_recent_period(recent_period)} (from {setting}).")
    if "closed" in statuses:
        # These are the same precedence rules as closed_snapshot(): explicit
        # event IDs bypass recovery lookback; date bounds bypass its default.
        # The separate start-date line still explains any start-date filter.
        if a.event_id:
            history = "specified event IDs, regardless of recovery date"
        elif a.history_days is None:
            history = ("matching the start-time filter, regardless of recovery date"
                       if a.newer_than is not None else "matching the start date range, regardless of recovery date")
        else:
            days = a.history_days
            history = f"recovered in the last {days} {'day' if days == 1 else 'days'}"
        if statuses == ["closed"]:
            heading += f" ({history})"
        else:
            details.append("Historical closed problems: " + history + ".")
    return ["Showing: " + heading, *details]


def report_scope(a: argparse.Namespace, recent_period: int | None = None) -> list[str]:
    if a.action in TRIGGER_ACTIONS:
        state = "Enabled, editable" if a.action == "disable-trigger" else "Disabled, editable" if a.action in TRIGGER_WRITES else "Disabled"
        tagged = " marked disabled-by=zpm" if a.action == ENABLE_ZPM_DISABLED else ""
        return [f"Showing: {state} host triggers{tagged}" + (" (demo)" if a.demo else "")]
    lines = display_scope(a, recent_period)
    if a.demo:
        if set(a.status or []) == set(STATUSES):
            lines[0] = "Showing: All sample problem statuses"
        lines = [line.replace('Zabbix\'s "Display OK triggers for" setting', 'the demo display period') for line in lines]
    if a.ignored_recovered_statuses:
        lines.append("Excluded read-only statuses inherited from ZPM_STATUS: " +
                     ", ".join(a.ignored_recovered_statuses) + ".")
    return lines


def terminal_width(value: str) -> int:
    """Estimate console cell width using the standard Unicode database.

    Combining marks consume no additional cell and East Asian wide/full-
    width characters normally use two. Terminal-specific emoji rendering can
    differ, but ASCII and ordinary accented text align without dependencies.
    """
    plain = SGR_PATTERN.sub("", value) if "\x1b" in value else value
    if plain.isascii():
        return len(plain)
    return sum(0 if unicodedata.category(c) in ("Mn", "Me") else
               2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
               for c in plain)


def display_timestamp(value: str | None, missing: str, minutes: bool = False) -> str:
    if not value:
        return missing
    text = value.replace("T", " ").replace("+00:00", "Z")
    # Only the human-readable table drops seconds. Raw and JSON retain
    # exact timestamps for scripts, matching identical events and auditing.
    return re.sub(r":[0-9]{2}Z$", "Z", text) if minutes else text


def suppression_remaining(row: dict, now: int) -> int | str | None:
    """Return exact seconds, Permanent/Unknown, or None for a different status."""
    if row["status"] != "suppressed":
        return None
    stage = row.get("suppression_change_stage")
    if stage and stage != "verified":
        return "Unknown"  # previous expiry might no longer apply after removal
    expiry = row.get("new_suppress_until") if stage == "verified" else row.get("suppress_until")
    if expiry is None:
        return "Unknown"
    if expiry == 0:
        return "Permanent"
    return expiry - now


def sort_report_rows(rows: list[dict], field: str, reverse: bool, now: int) -> list[dict]:
    """Return a presentation-only ordering without modifying the action plan.

    Sorting raw values avoids lexical severity/duration ordering and truncation
    artefacts. A stable sort preserves the existing order within equal keys.
    Partition missing values first so reversing the direction never moves them
    to the top of the report.
    """
    def sort_key(row):
        if field == "date":
            timestamp = row.get("resolved_utc") if row["status"] in RECOVERED_STATUSES else row.get("started_utc")
            return timestamp or None
        if field == "severity":
            priority = row.get("severity")
            return priority if isinstance(priority, int) and 0 <= priority < len(SEVERITIES) else None
        if field == "time-left":
            remaining = suppression_remaining(row, now)
            if remaining == "Permanent":
                return float("inf")
            return remaining if isinstance(remaining, int) else None
        if field == "host":
            value = ", ".join(row.get("hosts") or row.get("technical_hosts") or [])
        elif field == "problem":
            value = row.get("problem", row.get("trigger", ""))
        else:  # status
            value = row.get("status", "")
        return value.casefold() if value else None

    known, missing = [], []
    for row in rows:
        key = sort_key(row)
        if key is None:
            missing.append(row)
        else:
            known.append((key, row))
    descending = (field in ("date", "severity")) != reverse
    known.sort(key=lambda pair: pair[0], reverse=descending)
    return [row for _, row in known] + missing


def suppression_time_left(row: dict, now: int) -> str:
    """Display one compact unit of remaining time; preserve exact expiry in JSON."""
    remaining = suppression_remaining(row, now)
    if remaining is None:
        return ""
    if isinstance(remaining, str):
        return remaining
    # Select the unit from the actual remaining time, then round up so a
    # newly applied 90-day suppression does not instantly display 89d.
    # Near unit boundaries, show 24h or 60m rather than changing units early.
    # Keep imminent, elapsed, permanent and unknown expiries distinct.
    if remaining <= 0:
        return "0m"
    if remaining < 60:
        return "<1m"
    for unit, seconds in (("d", 86400), ("h", 3600), ("m", 60)):
        if remaining >= seconds:
            return f"{(remaining + seconds - 1) // seconds}{unit}"
    return "<1m"


def text_cells(row: dict, description_limit: int | None, compact_time: bool = False) -> tuple[str, ...]:
    """Format display fields independently of selection, actions and JSON."""
    host = ", ".join(row["hosts"] or row["technical_hosts"]) or "(Host unavailable)"
    # A normal table shows one relevant timestamp per problem: the start
    # while open, otherwise the recovery. Never substitute the start for an
    # unknown recovery. Keep the established raw timestamp pair and seconds
    # for scripts and the full timestamps in JSON, independent of display.
    recovered = row["status"] in RECOVERED_STATUSES
    if compact_time and recovered:
        timestamp = display_timestamp(row.get("resolved_utc"), "(Unknown)", True)
    else:
        timestamp = display_timestamp(row["started_utc"], "(Start unknown)", compact_time)
        if recovered:
            timestamp += " -> " + display_timestamp(row.get("resolved_utc"), "(Resolution time unknown)")
    return tuple(safe_text(value) for value in (
        row["event_id"], timestamp, row["status"], row["severity_name"], host,
        display_description(row["problem"], description_limit)))


def colour_key(value: str) -> str:
    return value.strip().casefold().replace(" ", "-")


def time_left_range(name: str) -> tuple[str, int, int | None] | None:
    """Parse an inclusive-start, exclusive-end range on exact seconds.

    Normalize equivalent units so 60m and 1h refer to the same rule. An
    absent lower bound means zero; an absent upper bound has no limit.
    Permanent, unknown and elapsed suppressions are never numeric ranges.
    """
    name = name.strip().casefold()
    if not name.startswith("time-left[") or "*" in name or "?" in name:
        return None
    match = re.fullmatch(r"time-left\[([^.]*)\.\.([^.]*)\]", name)
    if not match or not any(match.groups()):
        raise argparse.ArgumentTypeError("Use time-left[START..END], e.g. time-left[0..1h] or time-left[7d..].")
    def bound(value: str) -> int:
        return 0 if not value or value == "0" else duration(value)
    try:
        lower = bound(match[1])
        upper = bound(match[2]) if match[2] else None
    except argparse.ArgumentTypeError as exc:
        raise argparse.ArgumentTypeError(f"Invalid time-left range {name!r}: {exc}") from None
    if upper is not None and lower >= upper:
        raise argparse.ArgumentTypeError(f"Time-left range start must be less than its end: {name!r}.")
    def compact(seconds: int) -> str:
        if not seconds:
            return "0"
        for suffix, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
            if seconds % size == 0:
                return f"{seconds // size}{suffix}"
        raise AssertionError("Integer seconds must have a compact representation")
    key = f"time-left[{compact(lower)}..{compact(upper) if upper is not None else ''}]"
    return key, lower, upper


def colour_range_keys(values: list[str]) -> list[str]:
    """Collect explicit ranges before expanding wildcard and regex assignments."""
    keys = []
    for token in values:
        for entry in split_filter_patterns(token, regex_mode=True):
            name, equals, _ = entry.rpartition("=")
            if equals:
                parsed = time_left_range(name)
                if parsed:
                    keys.append(parsed[0])
    return list(dict.fromkeys(keys))


def colour_pattern_keys(name: str, range_keys: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Expand a literal, wildcard or explicitly prefixed regex colour key."""
    # This is configuration, not a problem filter: an unrelated --regex or
    # --partial must not reinterpret a saved environment palette. Each key
    # can opt in to regex independently; the rest use the normal * / ?
    # whole-string wildcard semantics. Regex uses the canonical key names,
    # preserving the user's expression (including case-sensitive escapes).
    name = name.strip()
    parsed = time_left_range(name)
    if parsed:
        return [parsed[0]]
    regex_mode = name.casefold().startswith("regex:")
    pattern = name[len("regex:"):] if regex_mode else colour_key(name)
    if not pattern:
        raise argparse.ArgumentTypeError("Empty colour-map key or regex.")
    try:
        compiled = compile_text_pattern(pattern, regex_mode)
        keys = [key for key in (*COLOUR_KEYS, *range_keys) if matches(key, pattern, compiled, regex_mode)]
    except (re.error, OverflowError, RecursionError) as exc:
        raise argparse.ArgumentTypeError(f"Invalid colour-map pattern {name!r}: {exc}.") from None
    if not keys:
        raise argparse.ArgumentTypeError(f"Colour-map key pattern {name!r} matches no recognised key. Choose from: " + ", ".join(COLOUR_KEYS) + ".")
    return keys


def colour_assignments(values: list[str], range_keys: list[str] | tuple[str, ...] = ()) -> dict[str, list[str]]:
    """Expand repeatable/comma-separated assignments, keeping match order."""
    assignments = {}
    for token in values:
        # Regex groups, character classes and quantifiers may contain
        # commas, and lookaheads can contain '='. Split only top-level
        # commas and use the final assignment delimiter, so the actual
        # expression stays intact. Colour values themselves cannot contain
        # either delimiter.
        for entry in split_filter_patterns(token, regex_mode=True):
            name, equals, value = entry.rpartition("=")
            if not equals or not name.strip() or not value.strip():
                raise argparse.ArgumentTypeError("Use NAME=COLOUR, e.g. active=red,disabled*=grey.")
            for key in colour_pattern_keys(name, range_keys):
                # Keep the whole chain for component preservation, and move
                # the key to the end so overlapping ranges follow the last
                # assignment's precedence, including repeatable arguments.
                chain = assignments.pop(key, [])
                chain.append(value.strip())
                assignments[key] = chain
    return assignments


def colour_value(value: str) -> int | None:
    """Parse named or six-digit hexadecimal RGB; default removes an override."""
    value = value.strip().casefold()
    if value == "default":
        return None
    if value in NAMED_COLOURS:
        return NAMED_COLOURS[value]
    if re.fullmatch(r"#?[0-9a-f]{6}", value):
        return int(value.lstrip("#"), 16)
    raise argparse.ArgumentTypeError("Use a named colour, six-digit RGB hex (e.g. FF4500 or #FF4500), or default.")


def base_colour_value(value: str) -> str:
    """Validate a base colour while retaining an explicit default override."""
    rgb = colour_value(value)
    return "default" if rgb is None else f"{rgb:06X}"


def colour_components(value: str) -> tuple[str, str, str]:
    """Split a full or partial colour assignment without premature validation.

    Without a dash, omitted background/blink retain the historical meaning
    'default'. With any explicit dash, omitted properties also mean preserve.
    This makes -/yellow a background-only edit, even if blinking was inherited.
    Explicit default resets that property. Parsing raw components first lets
    a later replacement supersede an invalid inherited value safely.
    """
    shade, colon, modifier = value.partition(":")
    fg, slash, bg = shade.partition("/")
    fg, bg, modifier = (part.strip().casefold() for part in (fg, bg, modifier))
    patch = fg == "-" or (bool(slash) and bg == "-") or (bool(colon) and modifier == "-")
    omitted = "-" if patch else "default"
    return fg, bg if slash else omitted, modifier if colon else omitted


def blink_value(value: str) -> bool | None:
    """Parse an explicit blink selection or reset to the built-in policy."""
    if value == "default":
        return None
    if value not in ("blink", "steady"):
        raise argparse.ArgumentTypeError("Optional colour modifier must be :blink, :steady, :default or :- (preserve).")
    return value == "blink"


def colour_override(value: str) -> tuple[int | str | None, int | str | None, bool | str | None]:
    """Validate a standalone assignment, retaining dash placeholders.

    Used by completion to confirm that the unfinished key's colour portion
    is valid before suggesting blink modifiers. The environment merge
    instead validates only the final effective components of each key.
    """
    fg, bg, blink = colour_components(value)
    return (fg if fg == "-" else colour_value(fg),
            bg if bg == "-" else colour_value(bg),
            blink if blink == "-" else blink_value(blink))


def sort_field(value: str) -> str:
    field = value.strip().casefold()
    if field not in SORT_FIELDS:
        raise argparse.ArgumentTypeError("Sort field must be one of: " + ", ".join(SORT_FIELDS) + ".")
    return field


def colour_theme(value: str) -> str:
    theme = value.strip().casefold()
    if theme not in COLOUR_THEMES:
        raise argparse.ArgumentTypeError("Choose auto, dark or light.")
    return theme


def resolve_colour_theme(theme: str, background: int | None = None) -> str:
    """Use a terminal's COLORFGBG hint when available; otherwise assume dark.

    This is only a hint, not a guaranteed query of the terminal's configured
    RGB background. Never interrogate the terminal via an escape sequence
    that might leave a reply in the user's input buffer. Explicit light/dark
    overrides are useful on terminals using custom colours or no hint.
    """
    if theme != "auto":
        return theme
    if background is not None:
        rgb = (background >> 16 & 255, background >> 8 & 255, background & 255)
        brightness = 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
        return "light" if brightness >= 145 else "dark"
    hint = os.environ.get("COLORFGBG", "")
    index = number(hint.rsplit(";", 1)[-1].strip())
    # The first sixteen xterm colours are conventional rather than guaranteed
    # RGB values; the remaining entries are a 6x6x6 cube and a grayscale ramp.
    if not 0 <= index <= 255:
        return "dark"
    if index < 16:
        standard = (0x000000, 0x800000, 0x008000, 0x808000, 0x000080, 0x800080, 0x008080, 0xC0C0C0,
                    0x808080, 0xFF0000, 0x00FF00, 0xFFFF00, 0x0000FF, 0xFF00FF, 0x00FFFF, 0xFFFFFF)
        colour = standard[index]
        rgb = (colour >> 16 & 255, colour >> 8 & 255, colour & 255)
    elif index < 232:
        cube = index - 16
        levels = (0, 95, 135, 175, 215, 255)
        rgb = (levels[cube // 36], levels[(cube // 6) % 6], levels[cube % 6])
    else:
        rgb = (8 + 10 * (index - 232),) * 3
    # Use approximate perceived brightness from the background hint rather
    # than assuming every bright ANSI palette index is a light background.
    brightness = (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2])
    return "light" if brightness >= 145 else "dark"


def label_style(fg: int | None, blink: bool = False, bg: int | None = None) -> str:
    """One SGR sequence for a label's optional RGB colours and slow blink."""
    # Use one complete sequence so the pager can replay it when wrapping and
    # scrolling. Omitted colours leave the base report attributes intact.
    # Slow blink is a terminal capability, not a software timer.
    params = [5] if blink else []
    for code, rgb in ((38, fg), (48, bg)):
        if rgb is not None:
            params.extend((code, 2, rgb >> 16 & 255, rgb >> 8 & 255, rgb & 255))
    return "\x1b[" + ";".join(map(str, params)) + "m" if params else ""


def map_style(key: str, overrides: dict[str, int] | None = None,
              blink_overrides: dict[str, bool] | None = None,
              default_fg: int | None = None, default_blink: bool = False,
              background_overrides: dict[str, int] | None = None) -> str:
    """Resolve foreground, optional background and independent blink policy."""
    return label_style((overrides or {}).get(key, default_fg),
                       (blink_overrides or {}).get(key, default_blink),
                       (background_overrides or {}).get(key))


def time_left_style(row: dict, now: int, theme: str,
                    overrides: dict[str, int] | None, blink_overrides: dict[str, bool] | None,
                    background_overrides: dict[str, int] | None,
                    ranges: tuple = ()) -> str:
    """Resolve a duration's attributes: last matching range, category, common key, theme."""
    remaining = suppression_remaining(row, now)
    if remaining is None:
        return ""
    category = (remaining.casefold() if isinstance(remaining, str) else
                "expired" if remaining <= 0 else "days" if remaining >= 86400 else
                "hours" if remaining >= 3600 else "minutes")
    category_key = "time-left-" + category
    range_key = None
    if isinstance(remaining, int) and remaining > 0:
        # Compare exact time, not the rounded display (e.g. 23h59m is hours,
        # not a day). The last configured matching range wins as a rule.
        range_key = next((key for key, low, high in reversed(ranges)
                          if low <= remaining and (high is None or remaining < high)), None)
    def attribute(palette, default):
        palette = palette or {}
        return next((palette[key] for key in (range_key, category_key, "time-left")
                     if key is not None and key in palette), default)
    return label_style(attribute(overrides, TIME_LEFT_PALETTES[theme].get(category_key)),
                       attribute(blink_overrides, False), attribute(background_overrides, None))


def cell_styles(row: dict, headers: tuple[str, ...], theme: str = "dark",
                overrides: dict[str, int] | None = None,
                blink_overrides: dict[str, bool] | None = None,
                background_overrides: dict[str, int] | None = None,
                now: int | None = None, time_left_ranges: tuple = ()) -> dict[int, str]:
    styles = {index: map_style(FIELD_COLOUR_KEYS[header], overrides, blink_overrides,
                               background_overrides=background_overrides)
              for index, header in enumerate(headers) if header in FIELD_COLOUR_KEYS}
    if "Time Left" in headers:
        styles[headers.index("Time Left")] = time_left_style(
            row, int(time.time()) if now is None else now, theme,
            overrides, blink_overrides, background_overrides, time_left_ranges)
    # Reuse configurable report colours for trigger IDs and names. Map
    # disabled definitions to the existing disabled-trigger colour; an
    # enabled definition is healthy green, never the blinking resolved state.
    if "Trigger ID" in headers:
        styles[headers.index("Trigger ID")] = map_style("event-id", overrides, blink_overrides, background_overrides=background_overrides)
        styles[headers.index("Trigger")] = map_style("problem", overrides, blink_overrides, background_overrides=background_overrides)
    status = "disabled-trigger" if row["status"] == "disabled" else row["status"]
    severity = row["severity_name"]
    statuses = LIGHT_STATUS_PALETTE if theme == "light" else STATUS_PALETTE
    severities = LIGHT_SEVERITY_PALETTE if theme == "light" else SEVERITY_PALETTE
    if status == "enabled":
        styles[headers.index("Status")] = map_style("resolved", overrides, {}, statuses["resolved"], False, background_overrides)
    elif status in statuses:
        styles[headers.index("Status")] = map_style(status, overrides, blink_overrides,
                                                     statuses[status], status in DEFAULT_BLINK_KEYS, background_overrides)
    if severity in severities:
        key = colour_key(severity)
        styles[headers.index("Severity")] = map_style(key, overrides, blink_overrides, severities[severity], key in DEFAULT_BLINK_KEYS, background_overrides)
    return styles


def report_base_style(foreground: int | None, background: int | None) -> str:
    """SGR truecolour attributes for this report, never OSC terminal settings."""
    params = []
    for code, rgb in ((38, foreground), (48, background)):
        if rgb is not None:
            params.extend((code, 2, rgb >> 16 & 255, rgb >> 8 & 255, rgb & 255))
    return "\x1b[" + ";".join(map(str, params)) + "m" if params else ""


def paint_report_line(line: str, width: int | None, foreground: int | None, background: int | None) -> str:
    """Paint one already-laid-out line, preserving all per-label overrides.

    Cell styles reset attributes after each label. Reapply the report base at
    each reset, including before the padding, so no gaps revert to the shell
    background. The final reset is before the newline; nothing changes the
    terminal palette, screen-wide background or subsequent shell prompt.
    """
    base = report_base_style(foreground, background)
    if not base:
        return line
    padding = " " * max(0, width - terminal_width(line)) if background is not None and width is not None else ""
    return base + line.replace(SGR_RESET, SGR_RESET + base) + padding + SGR_RESET


def write_report_text(text: str, stream, width: int, foreground: int | None, background: int | None):
    """Paint physical lines only after wrapping; leave machine output alone."""
    if foreground is None and background is None:
        stream.write(text)
        return
    # Each line resets before printing a newline, even if a pager is disabled.
    # A best-effort reset on interrupted output also protects the shell prompt.
    try:
        for line in pager_lines(text, width):
            stream.write(paint_report_line(line, width, foreground, background) + "\n")
    except BaseException:
        try:
            stream.write(SGR_RESET)
            stream.flush()
        except (OSError, ValueError):
            pass
        raise


def colour_cell(value: str, style: str) -> str:
    # Applying colour only after layout preserves column widths and ensures no
    # escape code is ever clipped or counted as part of a description.
    return style + value + SGR_RESET if style and value else value


def table_line(cells: tuple[str, ...], widths: list[int], styles: dict[int, str] | None = None,
               separator_style: str = "") -> str:
    # Do not pad the final description column: preserve the original text
    # length contract and avoid trailing whitespace in redirected output.
    styles = styles or {}
    return (" " + colour_cell("|", separator_style) + " ").join(colour_cell(value, styles.get(i, "")) +
                      (" " * max(0, widths[i] - terminal_width(value)) if i < len(widths) else "")
                      for i, value in enumerate(cells))


def console_columns() -> int | None:
    """Fit normal console output, not redirected files or machine formats."""
    if not getattr(sys.stdout, "isatty", lambda: False)():
        return None
    import shutil
    # Leave the final terminal cell unused; some terminals wrap as soon as
    # it is filled, even before print sends a newline.
    return max(1, shutil.get_terminal_size(fallback=(80, 24)).columns - 1)


def fit_prefix(value: str, width: int) -> str:
    """Take a prefix measured in console cells, not Unicode code points."""
    used = 0
    for i, char in enumerate(value):
        used += terminal_width(char)
        if used > width:
            return value[:i]
    return value


def clip_cells(value: str, width: int) -> str:
    """Middle-ellipsize a cell without hiding the useful description suffix."""
    if terminal_width(value) <= width:
        return value
    if width < 4:
        return fit_prefix(value, width)
    left = (width - 3) // 2
    right = width - 3 - left
    return fit_prefix(value, left) + "..." + fit_prefix(value[::-1], right)[::-1]


def wrap_cells(value: str, width: int) -> list[str]:
    """Wrap instead of discarding long host names or explicitly requested text."""
    parts = []
    while terminal_width(value) > width:
        prefix = fit_prefix(value, width)
        if not prefix:
            # Only relevant to an exceptionally narrow console. Progress
            # must not stall on a wide Unicode character.
            prefix = value[0]
        # Prefer a word boundary; fall back to a hard break for paths or
        # unbroken identifiers. Preserve every character across the lines.
        boundary = prefix.rfind(" ")
        if boundary > 0 and len(prefix) != len(value) and value[len(prefix)] != " ":
            prefix = prefix[:boundary + 1]
        parts.append(prefix)
        value = value[len(prefix):]
    return [*parts, value]


def print_table_row(values: tuple[str, ...], widths: list[int],
                    problem_width: int | None, full_text: bool,
                    styles: dict[int, str] | None = None, separator_style: str = ""):
    # Ordinarily a problem takes one physical line. Only long host names or
    # explicitly requested full text may need wrapping at narrow widths.
    columns = []
    for i, value in enumerate(values):
        if i < len(widths):
            columns.append(wrap_cells(value, widths[i]))
        elif problem_width is None:
            columns.append([value])
        elif full_text:
            columns.append(wrap_cells(value, problem_width))
        else:
            columns.append([clip_cells(value, problem_width)])
    for i in range(max(map(len, columns))):
        line = tuple(column[i] if i < len(column) else "" for column in columns)
        # Continuation lines need no empty trailing columns or dangling
        # separators. Keep all leading columns so the content stays aligned.
        last = max((j for j, value in enumerate(line) if value), default=0)
        # Remove printable trailing whitespace before styling; otherwise an
        # ANSI reset after a trailing space would prevent rstrip() removing it.
        visible = (*line[:last], line[last].rstrip())
        print(table_line(visible, widths, styles, separator_style).rstrip())


def print_compact_record(headers: tuple[str, ...], values: tuple[str, ...], width: int,
                         styles: dict[int, str] | None = None, header_style: str = "",
                         separator_style: str = ""):
    # Very narrow terminals cannot fit even the minimum readable table
    # widths. Show labelled records instead of wrapping at arbitrary places.
    styles = styles or {}
    def labelled(label: str, value: str, style: str = ""):
        prefix = label + ": "
        indent = terminal_width(prefix)
        if width - indent < 4:
            # Even in a very narrow record, separate label and value colour
            # after wrapping. Count source characters, never ANSI escapes.
            offset = 0
            for line in wrap_cells(prefix + value, width):
                label_end = max(0, min(len(line), len(label)-offset))
                sep_end = max(label_end, min(len(line), len(prefix)-offset))
                trimmed = line.rstrip()
                print((colour_cell(trimmed[:label_end], header_style) +
                       colour_cell(trimmed[label_end:sep_end], separator_style) +
                       colour_cell(trimmed[sep_end:], style)).rstrip())
                offset += len(line)
            return
        styled_prefix = colour_cell(label, header_style) + colour_cell(":", separator_style) + " "
        for j, line in enumerate(wrap_cells(value, width - indent)):
            print(((styled_prefix if j == 0 else " " * indent) + colour_cell(line.rstrip(), style)).rstrip())

    for i, (label, value) in enumerate(zip(headers, values)):
        labelled(label, value, styles.get(i, ""))


def csv_cell(value: Any) -> str:
    """Preserve complete CSV text and reduce spreadsheet formula injection."""
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    # Keep real line breaks and tabs inside a quoted field; other control
    # characters have no useful place in a report (including terminal ESC).
    text = "".join(c if c in ("\n", "\t") or unicodedata.category(c) != "Cc" else " " for c in text)
    # Quoting alone does not stop spreadsheet programs interpreting a cell
    # as a formula. A leading apostrophe marks potentially executable text
    # as literal; JSON remains available for byte-exact untrusted strings.
    if text.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) or text.startswith(("\t", "\n")):
        text = "'" + text
    return text


def render_csv(report: dict, trigger_report: bool, write_report: bool, *, now: int | None = None):
    """Emit a fixed CSV schema; report-wide diagnostics belong on stderr."""
    # LF avoids doubled CR on Windows' text-mode stdout. Normalise embedded
    # CR/CRLF to LF in csv_cell so csv.writer correctly quotes multiline
    # cells on every platform. Stdlib csv handles delimiters and quotes.
    writer = csv.writer(sys.stdout, lineterminator="\n")
    if trigger_report:
        headers = ("Trigger ID", "Status", "Severity", "Host", "Technical Host", "Trigger")
        rows = report["triggers"]
    else:
        headers = ("Event ID", "Trigger ID", "Started (UTC)", "Resolved (UTC)", "Status",
                   "Time Left", "Suppressed Until (UTC)", "Severity", "Host", "Technical Host",
                   "Problem", "Reason")
        rows = report["problems"]
    if write_report:
        headers = ("Outcome", "Eligible", *headers, "Detail")
    writer.writerow(headers)  # header-only is a valid result for no matches
    now = int(time.time()) if now is None else now
    for row in rows:
        hosts = ", ".join(row["hosts"])
        technical_hosts = ", ".join(row["technical_hosts"])
        if trigger_report:
            cells = (row["trigger_id"], row["status"], row["severity_name"], hosts,
                     technical_hosts, row["trigger"])
        else:
            remaining = suppression_remaining(row, now)
            expiry = ""
            if remaining == "Permanent":
                expiry = "Permanent"
            elif isinstance(remaining, int):
                # A verified duration change carries the new expiry, not
                # the original one. An uncertain change must not claim it.
                epoch = row.get("new_suppress_until") if row.get("suppression_change_stage") == "verified" else row.get("suppress_until")
                if isinstance(epoch, int):
                    expiry = timestamp_utc(epoch) or ""
            cells = (row["event_id"], row["trigger_id"], row.get("started_utc"), row.get("resolved_utc"),
                     row["status"], suppression_time_left(row, now), expiry, row["severity_name"],
                     hosts, technical_hosts, row["problem"], row.get("reason", ""))
        if write_report:
            cells = (row.get("outcome"), row.get("eligible"), *cells, row.get("detail", ""))
        writer.writerow(csv_cell(value) for value in cells)

    # Don't call the ordinary table renderer or pager: no colour, prompts,
    # diagnostics or non-CSV lines may be mixed into stdout. Exit status
    # still distinguishes an empty successful selection from a failed read.
    def diagnostic(message):
        print(safe_text(message), file=sys.stderr)

    if report.get("demo"):
        diagnostic("DEMO: Simulated data; no Zabbix connection.")
    if write_report:
        diagnostic(f"{report['action']} | {'DRY RUN | ' if report['dry_run'] else ''}Matched: {report['matched']} | Eligible: {report['eligible']}")
        diagnostic(" | ".join(f"{key}: {value}" for key, value in report.get("counts", {}).items()))
    unmatched = report["unmatched_trigger_ids" if trigger_report else "unmatched_event_ids"]
    if unmatched:
        diagnostic(f"Unmatched requested {'trigger' if trigger_report else 'event'} IDs: " + ", ".join(unmatched))
    if "duration_seconds" in report:
        seconds = report["duration_seconds"]
        label = "New suppression" if report["action"] == CHANGE_SUPPRESSION else "Suppression"
        diagnostic(label + ": " + ("permanent" if not seconds else format_recent_period(seconds)))
    for key in ("suppression_change_warning", "trigger_warning"):
        if key in report:
            diagnostic("WARNING: " + report[key])
    if report["limit_exceeded"] and report["dry_run"]:
        diagnostic(f"Safety limit exceeded: a real write would abort at --max-actions {report['max_actions']}.")
    if report.get("cancelled"):
        diagnostic("Cancelled; nothing changed.")
    if report.get("error"):
        diagnostic("ERROR: " + report["error"])


def render(report: dict, as_json: bool, code: int, description_limit: int | None = DEFAULT_DESCRIPTION_LENGTH,
           raw: bool = False, scope_lines: list[str] | None = None, preview: bool = False,
           terminal_columns: int | None = None, colour: bool = False, theme: str = "dark",
           overrides: dict[str, int] | None = None, blink_overrides: dict[str, bool] | None = None,
           foreground: int | None = None, background: int | None = None,
           background_overrides: dict[str, int] | None = None,
           time_left_ranges: tuple = (), csv_output: bool = False,
           sort_by: str | None = None, reverse: bool = False) -> int:
    # A complete report distinguishes ineligible, skipped, accepted, uncertain
    # and unattempted work. Only confirmed API responses count as confirmed.
    # Real writes aborted before reaching a planned row leave it not_attempted.
    # Dry runs intentionally retain planned. Unconfirmed rows may already
    # have changed server state and must remain distinct from skipped.
    trigger_report = report["action"] in TRIGGER_ACTIONS
    row_key = "triggers" if trigger_report else "problems"
    id_key = "trigger_id" if trigger_report else "event_id"
    noun = "triggers" if trigger_report else "problems"
    if report["action"] not in READ_ACTIONS:
        for row in report[row_key]:
            if row.get("outcome") == "planned" and not report["dry_run"]:
                row["outcome"] = "not_attempted"
        outcomes = ("planned", "confirmed", "ineligible", "skipped", "unconfirmed", "not_attempted")
        report["counts"] = {k: sum(row.get("outcome") == k for row in report[row_key]) for k in outcomes}
    report["exit_code"] = code
    # Use the same time snapshot for sorting and compact duration display.
    now = int(time.time())
    sort_requested = sort_by is not None or reverse
    if sort_requested:
        # Never reorder the underlying arrays: execute() relies on the fixed
        # selection order when pairing events with preview/result rows.
        field = sort_by or ("host" if trigger_report else "date")
        report = {**report, row_key: sort_report_rows(report[row_key], field, reverse, now)}
    # JSON emits one object on stdout, including outcomes/errors/exit code.
    # Only text display uses description truncation and terminal sanitation.
    if as_json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return 0
    if csv_output:
        render_csv(report, trigger_report, report["action"] not in READ_ACTIONS, now=now)
        return 0
    # Informational headings belong to the human-readable report. In raw
    # mode stdout is exclusively event rows; safety messages/details go to
    # stderr so a caller can consume rows without losing write diagnostics.
    fixed_count = 0
    colour = colour and not raw
    def style(key: str) -> str:
        return map_style(key, overrides, blink_overrides, background_overrides=background_overrides) if colour else ""
    def painted(key: str, value: str) -> str:
        return colour_cell(value, style(key))
    header_style, separator_style = style("header"), style("separator")
    if not raw:
        suffix = " | PREVIEW" if preview else " | DRY RUN" if report["dry_run"] else ""
        demo = " | DEMO (simulated data; no Zabbix connection)" if report.get("demo") else ""
        print(painted("banner", f"Zabbix Problem Manager CLI v{VERSION} | {report['action']}" + suffix + demo))
        for line in scope_lines or []:
            print(painted("scope", line))
        fixed_count = 1 + len(scope_lines or [])
        if "date_range" in report:
            dates = report["date_range"]
            print(painted("scope", f"Start date (UTC, inclusive): {dates['from'] or 'any'} to {dates['to'] or 'any'}"))
            fixed_count += 1
        if "age_range" in report:
            age = report["age_range"]
            minimum, maximum = age["minimum_seconds"], age["maximum_seconds"]
            if minimum is not None and maximum is not None:
                description = f"{format_recent_period(minimum)} to {format_recent_period(maximum)} (inclusive)"
            elif minimum is not None:
                description = f"At least {format_recent_period(minimum)}"
            else:
                description = f"At most {format_recent_period(maximum)}"
            print(painted("scope", "Problem age (since start): " + description))
            fixed_count += 1

    rows = report[row_key]
    # Widths depend on the whole returned set, not just the first event.
    # Separate the action outcome into a labelled column for write reports.
    write_report = report["action"] not in READ_ACTIONS
    if not sort_requested and not trigger_report and not raw and not write_report:
        # Sort the human-readable listing by the timestamp it actually shows.
        # All timestamps are ISO UTC strings; missing timestamps sort last.
        # Preserve the original selection, action, raw and JSON ordering.
        rows = sorted(rows, key=lambda row: (row.get("resolved_utc") if row["status"] in RECOVERED_STATUSES
                                              else row.get("started_utc")) or "", reverse=True)
    if trigger_report:
        headers = ("Trigger ID", "Status", "Severity", "Host", "Trigger")
        cells = [tuple(safe_text(value) for value in (row["trigger_id"], row["status"],
                  row["severity_name"], ", ".join(row["hosts"]),
                  display_description(row["trigger"], description_limit))) for row in rows]
    else:
        headers = ("Event ID", "Time (UTC)", "Status", "Severity", "Host", "Problem")
        cells = [text_cells(row, description_limit, compact_time=not raw) for row in rows]
    # Use one clock sample for the entire report so equal expiry timestamps
    # cannot display different remaining durations across a unit boundary.
    # The optional human-readable column is not part of the raw row schema.
    if not raw and any(row["status"] == "suppressed" for row in rows):
        headers = (*headers[:3], "Time Left", *headers[3:])
        cells = [(*values[:3], suppression_time_left(row, now), *values[3:])
                 for row, values in zip(rows, cells)]
    if write_report:
        headers = ("Outcome", *headers)
    widths: list[int] = []
    host_index = len(headers) - 2
    problem_width = None
    record_width = None
    # A table or compact record needs actual rows. Don't show empty column
    # headings even on a successful write preview that matched nothing.
    if not raw and rows:
        if write_report:
            cells = [(safe_text(row.get("outcome", "")), *values) for row, values in zip(rows, cells)]
        widths = [terminal_width(value) for value in headers[:-1]]
        for values in cells:
            for i, value in enumerate(values[:-1]):
                widths[i] = max(widths[i], terminal_width(value))
        columns = terminal_columns if terminal_columns is not None else console_columns()
        if columns is not None:
            # A long hostname or multi-host event must not consume the
            # description column. Wrap host names rather than abbreviate
            # them, since these identities matter when reviewing a write.
            fixed = sum(widths) - widths[host_index] + 3 * len(widths)
            widths[host_index] = min(widths[host_index], max(4, min(24, columns - fixed - 16)))
            problem_width = columns - sum(widths) - 3 * len(widths)
            if problem_width < 16:
                record_width = columns
        if record_width is None:
            print(table_line(headers, widths, {i: header_style for i in range(len(headers))}, separator_style))
            print(painted("separator", "-+-".join("-" * n for n in [*widths, terminal_width(headers[-1])])))
            fixed_count += 2
        else:
            # Labelled records don't have a common table heading to pin.
            fixed_count = 0

    diagnostics = sys.stderr if raw else sys.stdout
    if raw and report.get("demo"):
        print("DEMO: Simulated data; no Zabbix connection.", file=diagnostics)
    for row, values in zip(rows, cells):
        if raw:
            prefix = f"[{row['outcome']}] " if "outcome" in row else ""
            print(safe_text(prefix + " | ".join(values)))
        else:
            styles = cell_styles(row, headers, theme, overrides, blink_overrides,
                                 background_overrides, now, time_left_ranges) if colour else None
            if record_width is not None:
                print_compact_record(headers, values, record_width, styles, header_style, separator_style)
                print()
            else:
                print_table_row(values, widths, problem_width, description_limit is None, styles, separator_style)
        # The status column is sufficient for ordinary listings. Preserve
        # classification reasons in JSON, but do not clutter text listings
        # with redundant diagnostics. Write reports still explain rejected,
        # skipped or uncertain actions; raw diagnostics remain on stderr.
        indent = f"{row[id_key]}: " if raw else "  "
        if raw and row["status"] == "suppressed":
            # Raw stdout keeps its existing field count. The human-readable
            # remaining duration is a separate diagnostic identified by ID.
            print(indent + "Time Left: " + suppression_time_left(row, now), file=diagnostics)
        if write_report and row.get("reason") and row.get("reason") != row.get("detail"):
            print(indent + painted("detail", safe_text(row["reason"])), file=diagnostics)
        if row.get("detail"):
            print(indent + painted("detail", safe_text(row["detail"])), file=diagnostics)
    if not raw and not write_report and code == OK and not rows and not report.get("error"):
        # A successful empty selection is not proof that the entire Zabbix
        # installation is problem-free. Keep the scope and any unmatched-ID
        # warnings, and use green only to signal a successful query. Reuse
        # the summary override rather than introducing another palette key.
        success_fg = (LIGHT_STATUS_PALETTE if theme == "light" else STATUS_PALETTE)["resolved"]
        empty_style = map_style("summary", overrides, blink_overrides, success_fg,
                                background_overrides=background_overrides) if colour else ""
        print()
        print(colour_cell(f"No matching {noun}.", empty_style), file=diagnostics)
    elif not raw or write_report:
        print(painted("summary", f"Matched: {report['matched']}"), file=diagnostics)
    unmatched = report["unmatched_trigger_ids" if trigger_report else "unmatched_event_ids"]
    if unmatched:
        print(painted("warning-message", f"Unmatched requested {'trigger' if trigger_report else 'event'} IDs: " + ", ".join(unmatched)), file=diagnostics)
    if "counts" in report:
        print(painted("summary", f"Eligible: {report['eligible']} | " + " | ".join(f"{k}: {v}" for k, v in report["counts"].items())), file=diagnostics)
    if "duration_seconds" in report:
        seconds = report["duration_seconds"]
        changing = report["action"] == CHANGE_SUPPRESSION
        label = "New suppression" if changing else "Suppression"
        # Both suppression operations use the same readable duration in the
        # preview and final report. Keep seconds in the machine-readable data.
        duration_label = "permanent" if not seconds else format_recent_period(seconds)
        print(painted("summary", label + ": " + duration_label), file=diagnostics)
    if "suppression_change_warning" in report:
        print(painted("warning-message", "WARNING: " + report["suppression_change_warning"]), file=diagnostics)
    if "trigger_warning" in report:
        print(painted("warning-message", "WARNING: " + report["trigger_warning"]), file=diagnostics)
    if report["limit_exceeded"] and report["dry_run"]:
        print(painted("warning-message", f"Safety limit exceeded: a real write would abort at --max-actions {report['max_actions']}."), file=diagnostics)
    if report.get("cancelled"):
        print(painted("summary", f"Cancelled; no {noun} were changed."), file=diagnostics)
    if report.get("error"):
        # stderr can be redirected independently of stdout. Never inject
        # formatting into a redirected diagnostic stream.
        message = "ERROR: " + safe_text(report["error"])
        if getattr(sys.stderr, "isatty", lambda: False)():
            message = painted("error-message", message)
            if colour and (foreground is not None or background is not None):
                # stderr might be a separate terminal; don't pad it using
                # stdout's dimensions, and never colour redirected stderr.
                message = paint_report_line(message, None, foreground, background)
        print(message, file=sys.stderr)
    return fixed_count


def render_console_report(report: dict, as_json: bool, code: int, description_limit: int | None,
                          *, colour: bool, foreground: int | None = None, background: int | None = None,
                          **kwargs):
    """Render a confirmation preview with the same base as final output."""
    if not colour or as_json or (foreground is None and background is None):
        return render(report, as_json, code, description_limit, colour=colour, **kwargs)
    import shutil
    width = max(1, shutil.get_terminal_size(fallback=(80, 24)).columns - 1)
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        result = render(report, as_json, code, description_limit, colour=colour, terminal_columns=width,
                        foreground=foreground, background=background, **kwargs)
    write_report_text(buffer.getvalue(), sys.stdout, width, foreground, background)
    return result


def render_final(report: dict, a: argparse.Namespace, code: int, recent_period: int | None):
    # Enable VT on the real output stream before redirecting rendering to the
    # pager buffer. Never emit colour sequences in raw/JSON or redirected output.
    with report_colour(sys.stdout, a.colour and not (a.raw or a.json or a.csv)) as colour:
        render_final_report(report, a, code, recent_period, colour)


def render_final_report(report: dict, a: argparse.Namespace, code: int, recent_period: int | None, colour: bool):
    """Page long read-only interactive reports without altering their content."""
    if a.csv:
        render(report, False, code, csv_output=True, sort_by=a.sort_by, reverse=a.reverse)
        return
    description_limit = None if a.full_text else a.description_length
    scope = report_scope(a, recent_period) if not (a.raw or a.json) else None
    foreground, background = (a.foreground, a.background) if colour and not (a.raw or a.json) else (None, None)
    theme = resolve_colour_theme(a.colour_theme, background)
    use_pager = (a.pager and a.action in READ_ACTIONS and code == OK and not (a.raw or a.json)
                 and interactive_terminal())
    custom_base = foreground is not None or background is not None
    if not use_pager and not custom_base:
        render(report, a.json, code, description_limit, raw=a.raw, scope_lines=scope, colour=colour, theme=theme,
               overrides=a.colour_map, blink_overrides=a.blink_map, background_overrides=a.background_map,
               time_left_ranges=a.time_left_ranges,
               sort_by=a.sort_by, reverse=a.reverse)
        return
    # Capture the already-fetched report once, using the real terminal's
    # width even while stdout is redirected to an in-memory buffer.
    import shutil
    size = shutil.get_terminal_size(fallback=(80, 24))
    width = max(1, size.columns - 1)
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        fixed_count = render(report, False, code, description_limit, scope_lines=scope,
                             terminal_columns=width, colour=colour, theme=theme,
                             overrides=a.colour_map, blink_overrides=a.blink_map, background_overrides=a.background_map,
                             foreground=foreground, background=background, time_left_ranges=a.time_left_ranges,
                             sort_by=a.sort_by, reverse=a.reverse)
    text = buffer.getvalue()
    if use_pager and len(pager_lines(text, width)) > max(1, size.lines - 1):
        setting = unix_pager_setting()
        if setting:
            # The external pager receives the same styled report as normal
            # output. Unlike our built-in pager, it controls scrolling and
            # header handling itself; use an ANSI-capable pager for colours.
            if custom_base:
                painted = io.StringIO()
                write_report_text(text, painted, width, foreground, background)
                page_text = painted.getvalue()
            else:
                page_text = text
            if external_pager(page_text, sys.stdout, setting):
                return
        try:
            if custom_base:
                interactive_pager(text, sys.stdout, sys.stdin, fixed_count, foreground=foreground, background=background)
            else:
                interactive_pager(text, sys.stdout, sys.stdin, fixed_count)
            return
        except (OSError, ValueError, ImportError):
            # On unsupported terminals, use the normal report, not a
            # partially painted screen or an external dependency.
            pass
    write_report_text(text, sys.stdout, width, foreground, background)


# ---------------------------------------------------------------------------
# 15. Entrypoint and error boundaries
# ---------------------------------------------------------------------------
# Injecting rpc lets offline tests inspect exact calls and simulate races or
# lost confirmations. The executable constructs the live client otherwise.
# Usage validation stays outside report handling; parser errors belong on
# stderr via argparse even when the user requested JSON.

def main(argv: list[str] | None = None, rpc=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "--_complete":
        # Private shell protocol; a nonempty "word=" marker also represents
        # an empty current word on Windows PowerShell native-command calls.
        # Dispatch before parsing or any connection/write logic.
        if len(args) < 2 or not args[1].startswith("word="):
            return USAGE
        for candidate in completion_candidates(args[2:], args[1][5:]):
            print(candidate)
        return OK
    a = parse(args)
    report = new_report(a)
    recent_period = None
    try:
        # Demo mode cannot fall through to real transport, even when a URL,
        # token, or an externally injected client is present.
        client = DemoRpc() if a.demo else rpc if rpc is not None else config(a)
        code = execute(client, a, report)
        # Only human-readable successful recent listings need this extra
        # read. Raw/JSON consumers and write actions retain their API flow.
        if code == OK and report.get("recent_resolved") and not (a.raw or a.json or a.csv):
            recent_period = read_recent_period(client)
    except ConfigError as exc:
        report["error"] = str(exc)
        code = USAGE
    except ApiError as exc:
        report["error"] = str(exc)
        code = API_FAILURE
    # Ctrl+C could arrive before, during or after a request. Preserve the
    # partial report and any uncertain current write; interruption is not a
    # rollback of earlier actions.
    except KeyboardInterrupt:
        report["error"] = "Interrupted; an in-flight write might have completed. Verify actual state."
        code = INTERRUPTED
    render_final(report, a, code, recent_period)
    return code


if __name__ == "__main__":
    # Predictable UTF-8 in redirected output on Windows as well as Linux.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
