"""MCP stdio server for PS4 process memory reading, scanning, writing and freezing (ps4debug)."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import secrets
import struct
import sys
import threading
import time
from collections import deque
from typing import Any

from . import __version__
from .protocol import MemoryMap, ProcessInfo, Ps4DebugClient, Ps4DebugError, Ps4DebugUnavailable
from .scanner import (
    FILTER_COMPARES,
    FIRST_COMPARES,
    MAX_SAMPLE,
    PATTERN_MAX_BYTES,
    SCOPES,
    VALUE_TYPES,
    ProcessChangedError,
    ScanError,
    ScanState,
    find_pattern,
    format_value,
    map_for,
    parse_address,
    parse_pattern,
    parse_typed_value,
    resolve_maps,
    scan_filter,
    scan_first,
)

SERVER_NAME = "ps4mem"
SERVER_VERSION = __version__
PROTOCOL_VERSION = "2025-11-25"

_PROCESS_SCHEMA = {
    "oneOf": [{"type": "integer", "minimum": 1}, {"type": "string", "minLength": 1}],
    "description": "PID or process name/title_id (defaults to the active game)",
}
_NUMBER_OR_STRING = {
    "oneOf": [{"type": "number"}, {"type": "string", "minLength": 1}],
}
_TOKEN_OR_STRING = {
    "oneOf": [{"type": "integer", "minimum": 0}, {"type": "string", "minLength": 1}],
}
_READ_MANY_MAX_ITEMS = 64
_READ_MANY_MAX_TOTAL_BYTES = 65536
_WRITE_MANY_MAX_ITEMS = 64
_WRITE_MANY_MAX_TOTAL_BYTES = 65536

TOOLS = [
    {
        "name": "status",
        "description": "ps4debug connection status (host, port, version, process count, active game). Read-only; returns ok=false when unavailable.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "processes",
        "description": "List PS4 processes with pid, name and title_id (optional text filter). Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {"filter": {"type": "string", "minLength": 1}},
            "additionalProperties": False,
        },
    },
    {
        "name": "maps",
        "description": "Process memory maps: addresses, size, name, permissions. Defaults to writable maps only. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process": _PROCESS_SCHEMA,
                "scope": {"type": "string", "enum": list(SCOPES), "default": "writable"},
                "module": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "read_memory",
        "description": "Read process memory (max 65536 B; hex preview is max 256 B). Optional type decodes the first value. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process": _PROCESS_SCHEMA,
                "address": _TOKEN_OR_STRING,
                "length": {"type": "integer", "minimum": 1, "maximum": 65536, "default": 16},
                "type": {"type": "string", "enum": ["hex", *VALUE_TYPES.keys()], "default": "hex"},
            },
            "required": ["address"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_many",
        "description": "Read multiple addresses over one connection (max 64 items, max 65536 B total). Replacement for a read_memory loop; each item has address, optional length and type.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process": _PROCESS_SCHEMA,
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": _READ_MANY_MAX_ITEMS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "address": _TOKEN_OR_STRING,
                            "length": {"type": "integer", "minimum": 1, "maximum": 65536, "default": 16},
                            "type": {"type": "string", "enum": ["hex", *VALUE_TYPES.keys()], "default": "hex"},
                        },
                        "required": ["address"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["items"],
            "additionalProperties": False,
        },
    },
    {
        "name": "write_memory",
        "description": "Write a value to process memory (max 4096 B): type=u8..i64 takes a number or string, type=float/double takes a number, type=hex takes a hex string. Reads before/after and verifies the write. Use consciously, local single-player only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process": _PROCESS_SCHEMA,
                "address": _TOKEN_OR_STRING,
                "type": {"type": "string", "enum": ["hex", *VALUE_TYPES.keys()]},
                "value": _NUMBER_OR_STRING,
                "expected_before": {
                    **_NUMBER_OR_STRING,
                    "description": "Guard: write only if the current value (same format as value) matches",
                },
            },
            "required": ["address", "type", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "write_many",
        "description": "Write multiple values over one connection (max 64 items, max 65536 B total; item = address, type, value, optional expected_before). Preflight validates all maps and expected_before guards before any write; stops on the first mismatch/error and records confirmed/uncertain items as one batch undo entry. Use consciously, local single-player only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process": _PROCESS_SCHEMA,
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": _WRITE_MANY_MAX_ITEMS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "address": _TOKEN_OR_STRING,
                            "type": {"type": "string", "enum": ["hex", *VALUE_TYPES.keys()]},
                            "value": _NUMBER_OR_STRING,
                            "expected_before": {
                                **_NUMBER_OR_STRING,
                                "description": "Guard: write only if the current value (same format as value) matches",
                            },
                        },
                        "required": ["address", "type", "value"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["items"],
            "additionalProperties": False,
        },
    },
    {
        "name": "find_pattern",
        "description": f"Find byte pattern occurrences in process memory (read-only; max {PATTERN_MAX_BYTES} bytes). pattern is hex with optional spaces/0x and ?? wildcard for one byte (must contain a fixed byte); defaults to writable maps and returns up to limit addresses (capped early, truncated=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process": _PROCESS_SCHEMA,
                "pattern": {"type": "string", "minLength": 1},
                "scope": {"type": "string", "enum": list(SCOPES), "default": "writable"},
                "module": {"type": "string", "minLength": 1},
                "range_start": _TOKEN_OR_STRING,
                "range_end": _TOKEN_OR_STRING,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "freeze_start",
        "description": "Start freezing a value: first verifies the write, then a background thread rewrites the address every interval_ms (50..5000, default 200). Optional expected_before and ttl_s (auto-stop after seconds). Lives only in the MCP process; returns freeze_id for freeze_stop.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process": _PROCESS_SCHEMA,
                "address": _TOKEN_OR_STRING,
                "type": {"type": "string", "enum": ["hex", *VALUE_TYPES.keys()]},
                "value": _NUMBER_OR_STRING,
                "expected_before": {
                    **_NUMBER_OR_STRING,
                    "description": "Guard: freeze only if the current value (same format as value) matches",
                },
                "interval_ms": {"type": "integer", "minimum": 50, "maximum": 5000, "default": 200},
                "ttl_s": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 86400,
                    "description": "Optional auto-stop after this many seconds",
                },
            },
            "required": ["address", "type", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "freeze_stop",
        "description": "Stop the freeze with the given freeze_id; returns write count, errors and last error.",
        "inputSchema": {
            "type": "object",
            "properties": {"freeze_id": {"type": "string", "minLength": 1}},
            "required": ["freeze_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "freeze_list",
        "description": "List freezes in the MCP process: active and stopped, with writes, errors, last_error and running flag.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "undo_last",
        "description": "Undo the last write/batch from history (write_memory, write_many, first write of freeze_start) if the process matches and current bytes equal written bytes (a batch also skips already-restored items). Returns restored value(s) and remaining entries.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "diagnostics",
        "description": "MCP monitoring: call/error counters, main connection state, circuit breaker, tool limits, active freezes and recent errors. Does not connect to PS4.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "scan_start",
        "description": "First scan for a numeric memory value (exact/bigger_than/smaller_than/between). Defaults to writable maps and alignment to the type size. Returns scan_id and a sample of candidates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process": _PROCESS_SCHEMA,
                "value_type": {"type": "string", "enum": list(VALUE_TYPES.keys())},
                "compare": {"type": "string", "enum": list(FIRST_COMPARES)},
                "value": _NUMBER_OR_STRING,
                "extra": _NUMBER_OR_STRING,
                "scope": {"type": "string", "enum": list(SCOPES), "default": "writable"},
                "module": {"type": "string", "minLength": 1},
                "range_start": _TOKEN_OR_STRING,
                "range_end": _TOKEN_OR_STRING,
                "aligned": {"type": "boolean", "default": True},
            },
            "required": ["value_type", "compare"],
            "additionalProperties": False,
        },
    },
    {
        "name": "scan_filter",
        "description": "Filter scan candidates: exact/bigger_than/smaller_than/between/increased/decreased/changed/unchanged/increased_by/decreased_by. Checks the same process; an error leaves the previous state intact.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scan_id": {"type": "string", "minLength": 1},
                "compare": {"type": "string", "enum": list(FILTER_COMPARES)},
                "value": _NUMBER_OR_STRING,
                "extra": _NUMBER_OR_STRING,
            },
            "required": ["scan_id", "compare"],
            "additionalProperties": False,
        },
    },
    {
        "name": "scan_results",
        "description": "Page through active scan results (offset/limit, max 200). Reads saved state only, without connecting to the console.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scan_id": {"type": "string", "minLength": 1},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "required": ["scan_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "scan_close",
        "description": "Close the active scan (idempotent for the active scan_id).",
        "inputSchema": {
            "type": "object",
            "properties": {"scan_id": {"type": "string", "minLength": 1}},
            "required": ["scan_id"],
            "additionalProperties": False,
        },
    },
]


class ToolInputError(ValueError):
    pass


_SCAN_LOCK = threading.Lock()
_SCAN_STATE: ScanState | None = None
_FREEZE_LOCK = threading.Lock()
_FREEZES: dict[str, "_FreezeState"] = {}

_MAIN_LOCK = threading.Lock()
_MAIN_CLIENT: Ps4DebugClient | None = None
_MAIN_CLIENT_CONFIG: tuple[str, int] | None = None
_BREAKER_LOCK = threading.Lock()
_BREAKER_FAILURES = 0
_BREAKER_OPEN_UNTIL = 0.0
_BREAKER_THRESHOLD = 3
_BREAKER_COOLDOWN_S = 60.0

_STARTED_AT = time.time()
_METRICS_LOCK = threading.Lock()
_METRICS: dict[str, int] = {
    "tool_calls": 0,
    "tool_errors": 0,
    "connection_attempts": 0,
    "connection_failures": 0,
    "breaker_trips": 0,
    "writes": 0,
    "undo_restores": 0,
    "rate_limited": 0,
}
_TOOL_COUNTS: dict[str, int] = {}
_RECENT_ERRORS: deque[dict[str, Any]] = deque(maxlen=20)
_RATE_LOCK = threading.Lock()
_CALL_TIMES: deque[float] = deque()
_UNDO_LOCK = threading.Lock()
_UNDO_STACK: list[dict[str, Any]] = []
_UNDO_LIMIT = 50


def _record_metric(name: str, amount: int = 1) -> None:
    with _METRICS_LOCK:
        _METRICS[name] = _METRICS.get(name, 0) + amount


def _record_error(tool: str, message: str) -> None:
    with _METRICS_LOCK:
        _METRICS["tool_errors"] = _METRICS.get("tool_errors", 0) + 1
        _RECENT_ERRORS.append({
            "time": time.strftime("%H:%M:%S"),
            "tool": tool,
            "error": message[:300],
        })


def _rate_env() -> tuple[int, float]:
    limit = _env_int("PS4MEM_RATE_LIMIT", 120, 1, 100000)
    window = _env_float("PS4MEM_RATE_WINDOW", 10.0, 0.1, 3600.0)
    return limit, window


def _check_rate_limit() -> str | None:
    limit, window = _rate_env()
    now = time.time()
    with _RATE_LOCK:
        cutoff = now - window
        while _CALL_TIMES and _CALL_TIMES[0] < cutoff:
            _CALL_TIMES.popleft()
        if len(_CALL_TIMES) >= limit:
            return f"rate limit: max {limit} tool calls per {window:g} s; wait a moment"
        _CALL_TIMES.append(now)
    return None


def _push_undo(pid: int, process_name: str, title_id: str, address: int,
               type_name: str, old_bytes: bytes, new_bytes: bytes) -> None:
    with _UNDO_LOCK:
        _UNDO_STACK.append({
            "pid": pid,
            "process_name": process_name,
            "title_id": title_id,
            "address": address,
            "type": type_name,
            "old_bytes": old_bytes,
            "new_bytes": new_bytes,
            "time": time.strftime("%H:%M:%S"),
        })
        while len(_UNDO_STACK) > _UNDO_LIMIT:
            _UNDO_STACK.pop(0)


def _push_undo_batch(pid: int, process_name: str, title_id: str, items: list[dict[str, Any]]) -> None:
    if not items:
        return
    entry_items = [
        {
            "address": item["address"],
            "type": item["type"],
            "old_bytes": item["old_bytes"],
            "new_bytes": item["new_bytes"],
        }
        for item in items
    ]
    with _UNDO_LOCK:
        _UNDO_STACK.append({
            "pid": pid,
            "process_name": process_name,
            "title_id": title_id,
            "items": entry_items,
            "time": time.strftime("%H:%M:%S"),
        })
        while len(_UNDO_STACK) > _UNDO_LIMIT:
            _UNDO_STACK.pop(0)


def _freeze_thread_alive(state: "_FreezeState") -> bool:
    return state.thread is not None and state.thread.is_alive()


def _active_freeze_overlap(pid: int, address: int, length: int) -> str | None:
    end = address + length
    with _FREEZE_LOCK:
        for state in _FREEZES.values():
            if (
                _freeze_thread_alive(state)
                and state.pid == pid
                and state.address < end
                and address < state.address + len(state.payload)
            ):
                return state.freeze_id
    return None


class _FreezeState:
    def __init__(
        self,
        freeze_id: str,
        pid: int,
        process_name: str,
        title_id: str,
        address: int,
        type_name: str,
        payload: bytes,
        interval_ms: int,
        ttl_s: int | None = None,
    ) -> None:
        self.freeze_id = freeze_id
        self.pid = pid
        self.process_name = process_name
        self.title_id = title_id
        self.address = address
        self.type_name = type_name
        self.payload = payload
        self.interval_ms = interval_ms
        self.ttl_s = ttl_s
        self.deadline = time.time() + ttl_s if ttl_s else None
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.writes = 1
        self.errors = 0
        self.consecutive_errors = 0
        self.last_error: str | None = None
        self.stop_reason: str | None = None
        self.ticks = 0
        self.started_at = time.time()


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value < minimum or value > maximum:
        return default
    return value


def _env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value < minimum or value > maximum:
        return default
    return value


def default_host() -> str:
    return os.environ.get("PS4MEM_HOST", "").strip() or "192.168.1.50"


def default_port() -> int:
    return _env_int("PS4MEM_PORT", 744, 1, 65535)


def default_timeout() -> float:
    return _env_float("PS4MEM_TIMEOUT", 10.0, 0.1, 600.0)


def max_candidates() -> int:
    return _env_int("PS4MEM_MAX_CANDIDATES", 250000, 1, 10_000_000)


def forced_title_id() -> str | None:
    return os.environ.get("PS4MEM_TITLE_ID", "").strip() or None


def _client() -> Ps4DebugClient:
    return Ps4DebugClient(default_host(), default_port(), timeout=default_timeout())


def _breaker_error() -> str | None:
    now = time.time()
    with _BREAKER_LOCK:
        if _BREAKER_OPEN_UNTIL > now:
            remaining = max(1, int(math.ceil(_BREAKER_OPEN_UNTIL - now)))
            return (
                f"circuit breaker open after {_BREAKER_THRESHOLD} ps4debug connection errors; "
                f"restart the PS4 and reload the NG payload (retry in ~{remaining} s)"
            )
    return None


def _record_breaker_failure() -> None:
    global _BREAKER_FAILURES, _BREAKER_OPEN_UNTIL
    _record_metric("connection_failures")
    with _BREAKER_LOCK:
        _BREAKER_FAILURES += 1
        if _BREAKER_FAILURES >= _BREAKER_THRESHOLD:
            _BREAKER_OPEN_UNTIL = time.time() + _BREAKER_COOLDOWN_S
            _record_metric("breaker_trips")


def _reset_breaker() -> None:
    global _BREAKER_FAILURES, _BREAKER_OPEN_UNTIL
    with _BREAKER_LOCK:
        _BREAKER_FAILURES = 0
        _BREAKER_OPEN_UNTIL = 0.0


@contextlib.contextmanager
def _session():
    """One persistent main ps4debug connection shared by normal MCP tools.

    Opening a fresh connection per tool call flooded ps4debug-NG (8 slots,
    250 ms accept loop) when an agent looped over hundreds of candidates.
    Freeze workers keep their own dedicated persistent connections.
    """
    global _MAIN_CLIENT, _MAIN_CLIENT_CONFIG
    _MAIN_LOCK.acquire()
    try:
        blocked = _breaker_error()
        if blocked:
            raise Ps4DebugUnavailable(blocked)
        config = (default_host(), default_port())
        if _MAIN_CLIENT is not None and _MAIN_CLIENT_CONFIG != config:
            try:
                _MAIN_CLIENT.close()
            except Exception:
                pass
            _MAIN_CLIENT = None
            _MAIN_CLIENT_CONFIG = None
        if _MAIN_CLIENT is None:
            client = _client()
            _record_metric("connection_attempts")
            try:
                client.connect()
            except Ps4DebugUnavailable:
                _record_breaker_failure()
                raise
            _MAIN_CLIENT = client
            _MAIN_CLIENT_CONFIG = config
        client = _MAIN_CLIENT
        try:
            yield client
        except Ps4DebugUnavailable:
            try:
                client.close()
            except Exception:
                pass
            _MAIN_CLIENT = None
            _MAIN_CLIENT_CONFIG = None
            _record_breaker_failure()
            raise
        else:
            _reset_breaker()
    finally:
        _MAIN_LOCK.release()


def _ensure_writable_in(maps: list[MemoryMap], pid: int, address: int, length: int) -> None:
    for entry in maps:
        if entry.writable and entry.start <= address and address + length <= entry.end:
            return
    raise ToolInputError(
        f"address {address:#x}..{address + length:#x} is not inside a writable map of process {pid}"
    )


def _ensure_writable(client: Ps4DebugClient, pid: int, address: int, length: int) -> None:
    _ensure_writable_in(client.maps(pid), pid, address, length)


def _require_args(args: dict[str, Any], *, optional: set[str] = frozenset(), required: set[str] = frozenset()) -> None:
    unknown = set(args) - optional - required
    if unknown:
        raise ToolInputError(f"unexpected field: {sorted(unknown)[0]}")
    missing = required - set(args)
    if missing:
        raise ToolInputError(f"missing required field: {sorted(missing)[0]}")


def _string(args: dict[str, Any], name: str, *, optional: bool = False) -> str | None:
    if name not in args:
        if optional:
            return None
        raise ToolInputError(f"missing required field: {name}")
    value = args[name]
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError(f"{name} must be a non-empty string")
    return value.strip()


def _integer(args: dict[str, Any], name: str, default: int | None, *, minimum: int, maximum: int) -> int:
    if name not in args:
        if default is None:
            raise ToolInputError(f"missing required field: {name}")
        return default
    value = args[name]
    if type(value) is not int:
        raise ToolInputError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise ToolInputError(f"{name} is outside the allowed range")
    return value


def _boolean(args: dict[str, Any], name: str, default: bool) -> bool:
    if name not in args:
        return default
    value = args[name]
    if type(value) is not bool:
        raise ToolInputError(f"{name} must be true or false")
    return value


def _enum(args: dict[str, Any], name: str, allowed: tuple[str, ...] | list[str], *, default: str | None = None) -> str:
    if name not in args:
        if default is not None:
            return default
        raise ToolInputError(f"missing required field: {name}")
    value = args[name]
    if not isinstance(value, str) or value not in allowed:
        raise ToolInputError(f"{name} must be one of: {', '.join(allowed)}")
    return value


def _process_arg(args: dict[str, Any]) -> int | str | None:
    if "process" not in args or args["process"] is None:
        return None
    value = args["process"]
    if type(value) is int:
        if value < 1:
            raise ToolInputError("process (PID) must be >= 1")
        return value
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise ToolInputError("process must be a PID or a non-empty string")


def _address_arg(args: dict[str, Any], name: str, *, optional: bool = False) -> int | None:
    if name not in args:
        if optional:
            return None
        raise ToolInputError(f"missing required field: {name}")
    try:
        return parse_address(args[name], name)
    except ValueError as error:
        raise ToolInputError(str(error)) from error


def _typed_arg(args: dict[str, Any], name: str, value_type: str) -> int | float | None:
    if name not in args:
        return None
    try:
        return parse_typed_value(value_type, args[name], name)
    except ValueError as error:
        raise ToolInputError(str(error)) from error


def _all_infos(client: Ps4DebugClient, procs: list[ProcessInfo] | None = None) -> list[ProcessInfo]:
    processes = procs if procs is not None else client.processes()
    infos = []
    for proc in processes:
        try:
            infos.append(client.process_info(proc.pid))
        except Ps4DebugUnavailable:
            raise
        except Ps4DebugError:
            infos.append(ProcessInfo(pid=proc.pid, name=proc.name))
    return infos


def _resolve_process(client: Ps4DebugClient, process: int | str | None, *, procs: list[ProcessInfo] | None = None) -> ProcessInfo:
    if isinstance(process, int):
        try:
            return client.process_info(process)
        except Ps4DebugUnavailable:
            raise
        except Ps4DebugError as error:
            raise ToolInputError(f"process PID {process} not found: {error}") from error
    infos = _all_infos(client, procs)
    if isinstance(process, str):
        needle = process.lower()
        matches = [i for i in infos if needle in (i.name.lower(), i.title_id.lower())]
        if not matches:
            matches = [i for i in infos if needle in i.name.lower() or needle in i.title_id.lower()]
        if not matches and process.isdigit():
            matches = [i for i in infos if i.pid == int(process)]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ToolInputError(f"process not found: {process}")
        raise ToolInputError(
            "ambiguous process: " + ", ".join(f"{i.pid}:{i.name}:{i.title_id}" for i in matches[:5])
        )
    forced = forced_title_id()
    if forced:
        matches = [
            i for i in infos
            if i.title_id.lower() == forced.lower() or forced.lower() in i.name.lower()
        ]
    else:
        matches = [
            i for i in infos
            if re.fullmatch(r"[A-Z]{4}\d{5}", i.title_id.upper())
            and not i.title_id.upper().startswith("NPXS")
            and i.title_id.upper()[:4] not in {"SSTH", "ITEM"}
        ]
        if len(matches) > 1:
            retail = [
                i for i in matches
                if i.title_id.upper()[:4] in {
                    "CUSA", "PCAS", "PCSA", "PCSB", "PCSF", "PCSG", "PCSH", "PCSE", "PCSD",
                    "PLAS", "PLJM", "PLKS",
                }
            ]
            if len(retail) == 1:
                matches = retail
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ToolInputError("no active game process; pass process (PID or name/title_id)")
    raise ToolInputError(
        "multiple game processes; pass process: " + ", ".join(f"{i.pid}:{i.name}:{i.title_id}" for i in matches[:5])
    )


def _map_brief(entry: MemoryMap) -> dict[str, Any]:
    return {
        "start": f"{entry.start:#x}",
        "end": f"{entry.end:#x}",
        "size": entry.size,
        "name": entry.name,
        "prot": {"read": entry.readable, "write": entry.writable, "exec": entry.executable},
        "offset": f"{entry.offset:#x}",
    }


def _sample(state: ScanState, values: dict[int, int | float], limit: int = MAX_SAMPLE) -> list[dict[str, Any]]:
    items = []
    for address, value in sorted(values.items())[:limit]:
        entry = map_for(state.maps, address)
        items.append({
            "address": f"{address:#x}",
            "value": format_value(state.value_type, value),
            "map": entry.name if entry else "",
        })
    return items


def _tool_status(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args)
    host, port = default_host(), default_port()
    try:
        with _session() as client:
            version = client.version()
            procs = client.processes()
            active = None
            try:
                info = _resolve_process(client, None, procs=procs)
                active = {"pid": info.pid, "name": info.name, "title_id": info.title_id}
            except ToolInputError:
                active = None
            return {
                "ok": True,
                "host": host,
                "port": port,
                "version": version,
                "processes_count": len(procs),
                "active_app": active,
            }
    except Ps4DebugError as error:
        _record_error("status", str(error))
        return {
            "ok": False,
            "host": host,
            "port": port,
            "error": str(error),
            "hint": "Check that the PS4 is powered on and the ps4debug payload is loaded (port 744). Do not test port 9090.",
        }


def _tool_processes(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args, optional={"filter"})
    needle = _string(args, "filter", optional=True)
    with _session() as client:
        procs = client.processes()
        infos = _all_infos(client, procs)
    items = []
    for info in infos:
        if needle and needle.lower() not in info.name.lower() and needle.lower() not in info.title_id.lower():
            continue
        item: dict[str, Any] = {"pid": info.pid, "name": info.name}
        if info.title_id:
            item["title_id"] = info.title_id
        items.append(item)
    return {"items": items}


def _tool_maps(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args, optional={"process", "scope", "module", "limit"})
    process = _process_arg(args)
    scope = _enum(args, "scope", SCOPES, default="writable")
    module = _string(args, "module", optional=True)
    limit = _integer(args, "limit", 100, minimum=1, maximum=500)
    with _session() as client:
        info = _resolve_process(client, process)
        selected = resolve_maps(client.maps(info.pid), scope=scope, module=module)
    return {
        "process": {"pid": info.pid, "name": info.name, "title_id": info.title_id},
        "total": len(selected),
        "items": [_map_brief(entry) for entry in selected[:limit]],
    }


def _read_result(type_name: str, address: int, length: int, data: bytes) -> dict[str, Any]:
    result: dict[str, Any] = {
        "address": f"{address:#x}",
        "length": length,
        "hex": data[:256].hex(),
        "truncated": length > 256,
    }
    if type_name != "hex":
        fmt = VALUE_TYPES[type_name][0]
        value = struct.unpack_from("<" + fmt, data, 0)[0]
        if isinstance(value, float) and not math.isfinite(value):
            value = str(value)
        else:
            value = format_value(type_name, value)
        result["type"] = type_name
        result["value"] = value
    return result


def _tool_read_memory(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args, optional={"process", "length", "type"}, required={"address"})
    process = _process_arg(args)
    address = _address_arg(args, "address")
    length = _integer(args, "length", 16, minimum=1, maximum=65536)
    type_name = _enum(args, "type", ["hex", *VALUE_TYPES.keys()], default="hex")
    size = 1 if type_name == "hex" else VALUE_TYPES[type_name][1]
    if length < size:
        raise ToolInputError(f"length must be >= {size} for type {type_name}")
    with _session() as client:
        info = _resolve_process(client, process)
        data = client.read(info.pid, address, length)
    return _read_result(type_name, address, length, data)


def _tool_read_many(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args, optional={"process"}, required={"items"})
    process = _process_arg(args)
    items = args["items"]
    if not isinstance(items, list) or not items:
        raise ToolInputError("items must be a non-empty list")
    if len(items) > _READ_MANY_MAX_ITEMS:
        raise ToolInputError(f"items can have at most {_READ_MANY_MAX_ITEMS} entries")
    parsed = []
    total = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ToolInputError(f"items[{index}] must be an object")
        unknown = set(item) - {"address", "length", "type"}
        if unknown:
            raise ToolInputError(f"unexpected field in items[{index}]: {sorted(unknown)[0]}")
        if "address" not in item:
            raise ToolInputError(f"missing required field: items[{index}].address")
        try:
            address = parse_address(item["address"], f"items[{index}].address")
        except ValueError as error:
            raise ToolInputError(str(error)) from error
        length = item.get("length", 16)
        if type(length) is not int or length < 1 or length > 65536:
            raise ToolInputError(f"items[{index}].length is outside the range 1..65536")
        type_name = item.get("type", "hex")
        if not isinstance(type_name, str) or type_name not in ("hex", *VALUE_TYPES.keys()):
            raise ToolInputError(f"items[{index}].type is invalid")
        size = 1 if type_name == "hex" else VALUE_TYPES[type_name][1]
        if length < size:
            raise ToolInputError(f"items[{index}].length must be >= {size} for type {type_name}")
        total += length
        if total > _READ_MANY_MAX_TOTAL_BYTES:
            raise ToolInputError(f"total read size > {_READ_MANY_MAX_TOTAL_BYTES} B")
        parsed.append((address, length, type_name))
    results = []
    with _session() as client:
        info = _resolve_process(client, process)
        for address, length, type_name in parsed:
            try:
                data = client.read(info.pid, address, length)
            except Ps4DebugUnavailable:
                raise
            except Ps4DebugError as error:
                results.append({"address": f"{address:#x}", "error": str(error)})
                continue
            results.append(_read_result(type_name, address, length, data))
    return {
        "process": {"pid": info.pid, "name": info.name, "title_id": info.title_id},
        "total_bytes": total,
        "items": results,
    }


def _tool_find_pattern(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(
        args,
        optional={"process", "scope", "module", "range_start", "range_end", "limit"},
        required={"pattern"},
    )
    process = _process_arg(args)
    try:
        pattern, mask = parse_pattern(args["pattern"])
    except ValueError as error:
        raise ToolInputError(str(error)) from error
    scope = _enum(args, "scope", SCOPES, default="writable")
    module = _string(args, "module", optional=True)
    range_start = _address_arg(args, "range_start", optional=True)
    range_end = _address_arg(args, "range_end", optional=True)
    limit = _integer(args, "limit", 50, minimum=1, maximum=200)
    with _session() as client:
        info = _resolve_process(client, process)
        selected = resolve_maps(
            client.maps(info.pid), scope=scope, module=module,
            range_start=range_start, range_end=range_end,
        )
        outcome = find_pattern(
            client, info.pid, pattern, mask, selected, limit=limit,
            process_name=info.name, title_id=info.title_id,
        )
    normalized = " ".join(
        "??" if mask is not None and not mask[index] else f"{byte:02x}"
        for index, byte in enumerate(pattern)
    )
    return {
        "process": {"pid": info.pid, "name": info.name, "title_id": info.title_id},
        "pattern_hex": normalized,
        "length": len(pattern),
        "limit": limit,
        "truncated": outcome.truncated,
        "items": [
            {"address": f"{address:#x}", "map": map_name}
            for address, map_name in outcome.hits
        ],
        "bytes_scanned": outcome.bytes_scanned,
        "skipped_bytes": outcome.skipped_bytes,
        "maps_scanned": outcome.maps_scanned,
        "elapsed_s": outcome.elapsed_s,
    }


def _parse_write_payload(type_name: str, raw_value: Any) -> bytes:
    if type_name == "hex":
        if not isinstance(raw_value, str):
            raise ToolInputError("value for type=hex must be a hex string")
        text = "".join(raw_value.split())
        if text.lower().startswith("0x"):
            text = text[2:]
        if not text or len(text) % 2:
            raise ToolInputError("value for type=hex must contain an even number of hex characters")
        try:
            payload = bytes.fromhex(text)
        except ValueError as error:
            raise ToolInputError("value for type=hex contains invalid hex characters") from error
    else:
        try:
            parsed = parse_typed_value(type_name, raw_value)
        except ValueError as error:
            raise ToolInputError(str(error)) from error
        payload = struct.pack("<" + VALUE_TYPES[type_name][0], parsed)
    if len(payload) > 4096:
        raise ToolInputError("write/freeze stores at most 4096 bytes")
    return payload


def _decode_bytes(type_name: str, raw: bytes | None) -> Any:
    if raw is None:
        return None
    if type_name == "hex":
        return raw.hex()
    value = struct.unpack("<" + VALUE_TYPES[type_name][0], raw)[0]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return format_value(type_name, value)


def _expected_matches(type_name: str, before_bytes: bytes | None, expected: bytes) -> bool:
    if before_bytes is None:
        return False
    if type_name in ("float", "double"):
        if len(before_bytes) != len(expected):
            return False
        fmt = "<" + VALUE_TYPES[type_name][0]
        actual_value = struct.unpack(fmt, before_bytes)[0]
        expected_value = struct.unpack(fmt, expected)[0]
        return math.isclose(actual_value, expected_value, rel_tol=1e-5, abs_tol=1e-6)
    return before_bytes == expected


def _tool_write_memory(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args, optional={"process", "expected_before"}, required={"address", "type", "value"})
    process = _process_arg(args)
    address = _address_arg(args, "address")
    type_name = _enum(args, "type", ["hex", *VALUE_TYPES.keys()])
    payload = _parse_write_payload(type_name, args["value"])
    expected = None
    if "expected_before" in args:
        expected = _parse_write_payload(type_name, args["expected_before"])
    with _session() as client:
        info = _resolve_process(client, process)
        _ensure_writable(client, info.pid, address, len(payload))
        before_bytes = None
        try:
            before_bytes = client.read(info.pid, address, len(payload))
        except Ps4DebugUnavailable:
            raise
        except Ps4DebugError:
            before_bytes = None
        if expected is not None and not _expected_matches(type_name, before_bytes, expected):
            raise ToolInputError(
                f"expected_before mismatch: current value is {_decode_bytes(type_name, before_bytes)}"
            )
        client.write(info.pid, address, payload)
        after_bytes = None
        try:
            after_bytes = client.read(info.pid, address, len(payload))
        except Ps4DebugUnavailable:
            raise
        except Ps4DebugError:
            after_bytes = None
    verified = after_bytes == payload
    if verified:
        _record_metric("writes")
        if before_bytes is not None:
            _push_undo(info.pid, info.name, info.title_id, address, type_name, before_bytes, payload)
    return {
        "process": {"pid": info.pid, "name": info.name, "title_id": info.title_id},
        "address": f"{address:#x}",
        "type": type_name,
        "length": len(payload),
        "written_hex": payload.hex(),
        "before": _decode_bytes(type_name, before_bytes),
        "after": _decode_bytes(type_name, after_bytes),
        "verified": verified,
    }


def _write_many_result(type_name: str, address: int, payload: bytes, before: bytes | None,
                       after: bytes | None, status: str, error: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "address": f"{address:#x}",
        "type": type_name,
        "length": len(payload),
        "written_hex": payload.hex(),
        "before": _decode_bytes(type_name, before),
        "after": _decode_bytes(type_name, after),
        "verified": status == "verified",
        "status": status,
    }
    if error is not None:
        result["error"] = error
    return result


def _tool_write_many(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args, optional={"process"}, required={"items"})
    process = _process_arg(args)
    items = args["items"]
    if not isinstance(items, list) or not items:
        raise ToolInputError("items must be a non-empty list")
    if len(items) > _WRITE_MANY_MAX_ITEMS:
        raise ToolInputError(f"items can have at most {_WRITE_MANY_MAX_ITEMS} entries")
    parsed: list[tuple[int, str, bytes, bytes | None]] = []
    total = 0
    ranges: list[tuple[int, int, int]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ToolInputError(f"items[{index}] must be an object")
        unknown = set(item) - {"address", "type", "value", "expected_before"}
        if unknown:
            raise ToolInputError(f"unexpected field in items[{index}]: {sorted(unknown)[0]}")
        for field in ("address", "type", "value"):
            if field not in item:
                raise ToolInputError(f"missing required field: items[{index}].{field}")
        try:
            address = parse_address(item["address"], f"items[{index}].address")
        except ValueError as error:
            raise ToolInputError(str(error)) from error
        type_name = item["type"]
        if not isinstance(type_name, str) or type_name not in ("hex", *VALUE_TYPES.keys()):
            raise ToolInputError(f"items[{index}].type is invalid")
        try:
            payload = _parse_write_payload(type_name, item["value"])
        except ToolInputError as error:
            raise ToolInputError(f"items[{index}].value: {error}") from error
        expected = None
        if "expected_before" in item:
            try:
                expected = _parse_write_payload(type_name, item["expected_before"])
            except ToolInputError as error:
                raise ToolInputError(f"items[{index}].expected_before: {error}") from error
        total += len(payload)
        if total > _WRITE_MANY_MAX_TOTAL_BYTES:
            raise ToolInputError(f"total write size > {_WRITE_MANY_MAX_TOTAL_BYTES} B")
        parsed.append((address, type_name, payload, expected))
        ranges.append((address, address + len(payload), index))
    ranges.sort()
    active_end = -1
    active_index = -1
    for start, end, index in ranges:
        if start < active_end:
            raise ToolInputError(
                f"items[{index}] overlaps items[{active_index}] at {start:#x}..{end:#x}"
            )
        if end > active_end:
            active_end = end
            active_index = index
    with _session() as client:
        info = _resolve_process(client, process)
        for index, (address, _type_name, payload, _expected) in enumerate(parsed):
            freeze_id = _active_freeze_overlap(info.pid, address, len(payload))
            if freeze_id is not None:
                raise ToolInputError(
                    f"items[{index}] at {address:#x} overlaps an active freeze ({freeze_id}); "
                    "call freeze_stop first"
                )
        maps = client.maps(info.pid)
        for address, _type_name, payload, _expected in parsed:
            _ensure_writable_in(maps, info.pid, address, len(payload))
        for index, (address, type_name, payload, expected) in enumerate(parsed):
            before = client.read(info.pid, address, len(payload))
            if len(before) != len(payload):
                raise ScanError(f"failed to read items[{index}] at {address:#x} before write")
            if expected is not None and not _expected_matches(type_name, before, expected):
                raise ToolInputError(
                    f"expected_before mismatch: items[{index}] ({address:#x}) current value is "
                    f"{_decode_bytes(type_name, before)}"
                )
        results: list[dict[str, Any]] = []
        undo_items: list[dict[str, Any]] = []
        stopped = False
        for index, (address, type_name, payload, expected) in enumerate(parsed):
            try:
                latest = client.read(info.pid, address, len(payload))
            except Ps4DebugUnavailable:
                if undo_items:
                    _push_undo_batch(info.pid, info.name, info.title_id, undo_items)
                raise
            except Ps4DebugError:
                if undo_items:
                    _push_undo_batch(info.pid, info.name, info.title_id, undo_items)
                raise
            if len(latest) != len(payload):
                if undo_items:
                    _push_undo_batch(info.pid, info.name, info.title_id, undo_items)
                raise ScanError(f"failed to read items[{index}] at {address:#x} before write")
            if expected is not None and not _expected_matches(type_name, latest, expected):
                if undo_items:
                    _push_undo_batch(info.pid, info.name, info.title_id, undo_items)
                raise ToolInputError(
                    f"expected_before mismatch: items[{index}] ({address:#x}) current value is "
                    f"{_decode_bytes(type_name, latest)}"
                )
            before = latest
            undo_item = {
                "address": address,
                "type": type_name,
                "old_bytes": before,
                "new_bytes": payload,
            }
            try:
                client.write(info.pid, address, payload)
            except Ps4DebugUnavailable:
                undo_items.append(undo_item)
                _push_undo_batch(info.pid, info.name, info.title_id, undo_items)
                raise
            except Ps4DebugError:
                if undo_items:
                    _push_undo_batch(info.pid, info.name, info.title_id, undo_items)
                raise
            try:
                after = client.read(info.pid, address, len(payload))
            except Ps4DebugUnavailable:
                undo_items.append(undo_item)
                _push_undo_batch(info.pid, info.name, info.title_id, undo_items)
                raise
            except Ps4DebugError as error:
                undo_items.append(undo_item)
                results.append(_write_many_result(
                    type_name, address, payload, before, None,
                    "readback_error", error=str(error),
                ))
                stopped = True
                break
            verified = after == payload
            if verified:
                _record_metric("writes")
                results.append(_write_many_result(type_name, address, payload, before, after, "verified"))
                undo_items.append(undo_item)
            else:
                results.append(_write_many_result(type_name, address, payload, before, after, "mismatch"))
                undo_items.append(undo_item)
                stopped = True
                break
        if undo_items:
            _push_undo_batch(info.pid, info.name, info.title_id, undo_items)
        if stopped:
            for address, type_name, payload, _expected in parsed[len(results):]:
                results.append(_write_many_result(
                    type_name, address, payload, None, None, "skipped",
                ))
    return {
        "process": {"pid": info.pid, "name": info.name, "title_id": info.title_id},
        "count": len(parsed),
        "attempted": sum(1 for item in results if item["status"] != "skipped"),
        "total_bytes": total,
        "all_verified": len(results) == len(parsed) and all(item["verified"] for item in results),
        "stopped": stopped,
        "items": results,
    }


def _freeze_worker(state: _FreezeState) -> None:
    """Keep one persistent ps4debug connection open for the whole freeze.

    Opening a fresh connection every tick floods ps4debug's accept loop
    (250 ms sleep, 8 client slots) and can wedge it after a few minutes.
    """
    interval_s = state.interval_ms / 1000.0
    client: Ps4DebugClient | None = None
    try:
        while not state.stop_event.is_set():
            if state.deadline is not None and time.time() >= state.deadline:
                with _FREEZE_LOCK:
                    if state.stop_reason is None:
                        state.stop_reason = "ttl"
                state.stop_event.set()
                break
            wait_s = interval_s
            if state.deadline is not None:
                wait_s = min(wait_s, max(0.01, state.deadline - time.time()))
            if state.stop_event.wait(wait_s):
                with _FREEZE_LOCK:
                    if state.stop_reason is None:
                        state.stop_reason = "stopped"
                break
            try:
                if client is None:
                    client = _client()
                    client.connect()
                if state.ticks % 5 == 0:
                    info = client.process_info(state.pid)
                    if info.name != state.process_name or (state.title_id and info.title_id != state.title_id):
                        raise ProcessChangedError(
                            f"process PID {state.pid} changed identity; freeze stopped"
                        )
                client.write(state.pid, state.address, state.payload)
                with _FREEZE_LOCK:
                    state.writes += 1
                    state.consecutive_errors = 0
                    state.last_error = None
            except ProcessChangedError as error:
                with _FREEZE_LOCK:
                    state.errors += 1
                    state.last_error = str(error)
                    state.stop_reason = "process_changed"
                state.stop_event.set()
                break
            except (Ps4DebugError, OSError, ValueError) as error:
                with _FREEZE_LOCK:
                    state.errors += 1
                    state.consecutive_errors += 1
                    state.last_error = str(error)
                    too_many = state.consecutive_errors >= 5
                    if too_many:
                        state.stop_reason = "errors"
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass
                    client = None
                if too_many:
                    state.stop_event.set()
                    break
            finally:
                state.ticks += 1
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _tool_freeze_start(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(
        args,
        optional={"process", "expected_before", "interval_ms", "ttl_s"},
        required={"address", "type", "value"},
    )
    process = _process_arg(args)
    address = _address_arg(args, "address")
    type_name = _enum(args, "type", ["hex", *VALUE_TYPES.keys()])
    payload = _parse_write_payload(type_name, args["value"])
    expected = None
    if "expected_before" in args:
        expected = _parse_write_payload(type_name, args["expected_before"])
    interval_ms = _integer(args, "interval_ms", 200, minimum=50, maximum=5000)
    ttl_s = _integer(args, "ttl_s", 0, minimum=0, maximum=86400) if "ttl_s" in args else None
    if ttl_s == 0:
        ttl_s = None
    with _FREEZE_LOCK:
        active = sum(1 for item in _FREEZES.values() if _freeze_thread_alive(item))
        if active >= 4:
            raise ToolInputError(
                "active freeze limit is 4 (each holds a ps4debug connection); stop one with freeze_stop"
            )
    with _session() as client:
        info = _resolve_process(client, process)
        _ensure_writable(client, info.pid, address, len(payload))
        before_bytes = None
        try:
            before_bytes = client.read(info.pid, address, len(payload))
        except Ps4DebugUnavailable:
            raise
        except Ps4DebugError:
            before_bytes = None
        if expected is not None and not _expected_matches(type_name, before_bytes, expected):
            raise ToolInputError(
                f"expected_before mismatch: current value is {_decode_bytes(type_name, before_bytes)}"
            )
        client.write(info.pid, address, payload)
        after_bytes = None
        try:
            after_bytes = client.read(info.pid, address, len(payload))
        except Ps4DebugUnavailable:
            raise
        except Ps4DebugError:
            after_bytes = None
    if after_bytes != payload:
        raise ScanError("freeze_start: write did not verify on readback")
    _record_metric("writes")
    if before_bytes is not None:
        _push_undo(info.pid, info.name, info.title_id, address, type_name, before_bytes, payload)
    freeze_id = secrets.token_hex(4)
    state = _FreezeState(
        freeze_id=freeze_id,
        pid=info.pid,
        process_name=info.name,
        title_id=info.title_id,
        address=address,
        type_name=type_name,
        payload=payload,
        interval_ms=interval_ms,
        ttl_s=ttl_s,
    )
    thread = threading.Thread(
        target=_freeze_worker,
        args=(state,),
        daemon=True,
        name=f"ps4mem-freeze-{freeze_id}",
    )
    state.thread = thread
    with _FREEZE_LOCK:
        _FREEZES[freeze_id] = state
    thread.start()
    return {
        "freeze_id": freeze_id,
        "active": True,
        "process": {"pid": info.pid, "name": info.name, "title_id": info.title_id},
        "address": f"{address:#x}",
        "type": type_name,
        "value": _decode_bytes(type_name, payload),
        "interval_ms": interval_ms,
        "ttl_s": ttl_s,
        "before": _decode_bytes(type_name, before_bytes),
        "after": _decode_bytes(type_name, after_bytes),
        "verified": True,
    }


def _tool_freeze_list(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args)
    with _FREEZE_LOCK:
        items = []
        active = 0
        for state in _FREEZES.values():
            running = _freeze_thread_alive(state)
            if running:
                active += 1
            now = time.time()
            items.append({
                "freeze_id": state.freeze_id,
                "running": running,
                "process": {
                    "pid": state.pid,
                    "name": state.process_name,
                    "title_id": state.title_id,
                },
                "address": f"{state.address:#x}",
                "type": state.type_name,
                "value": _decode_bytes(state.type_name, state.payload),
                "interval_ms": state.interval_ms,
                "ttl_s": state.ttl_s,
                "remaining_s": round(max(0.0, state.deadline - now), 1) if state.deadline else None,
                "writes": state.writes,
                "errors": state.errors,
                "last_error": state.last_error,
                "stop_reason": state.stop_reason,
                "started_s": round(now - state.started_at, 1),
            })
    return {"active": active, "items": items}


def _tool_freeze_stop(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args, required={"freeze_id"})
    freeze_id = _string(args, "freeze_id")
    with _FREEZE_LOCK:
        state = _FREEZES.get(freeze_id)
        if state is None:
            raise ToolInputError("unknown freeze_id")
        if state.stop_reason is None:
            state.stop_reason = "stopped"
        state.stop_event.set()
        thread = state.thread
    if thread is not None:
        thread.join(timeout=2.0)
    stopped = thread is None or not thread.is_alive()
    with _FREEZE_LOCK:
        if stopped:
            _FREEZES.pop(freeze_id, None)
        return {
            "ok": True,
            "freeze_id": freeze_id,
            "stopped": stopped,
            "stop_reason": state.stop_reason,
            "writes": state.writes,
            "errors": state.errors,
            "last_error": state.last_error,
        }


def _tool_undo_last(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args)
    with _UNDO_LOCK:
        if not _UNDO_STACK:
            raise ToolInputError("no writes to undo")
        entry = _UNDO_STACK[-1]
    batch_items = entry.get("items")
    check_targets = batch_items if batch_items is not None else [entry]
    for target in check_targets:
        freeze_id = _active_freeze_overlap(entry["pid"], target["address"], len(target["new_bytes"]))
        if freeze_id is not None:
            if batch_items is None:
                raise ToolInputError("a freeze is active at this address; call freeze_stop first")
            raise ToolInputError(
                f"a freeze is active at {target['address']:#x} ({freeze_id}); call freeze_stop first"
            )
    with _session() as client:
        try:
            info = client.process_info(entry["pid"])
        except Ps4DebugUnavailable:
            raise
        except Ps4DebugError as error:
            raise ToolInputError(f"process PID {entry['pid']} does not exist: {error}") from error
        if info.name != entry["process_name"] or (entry["title_id"] and info.title_id != entry["title_id"]):
            raise ToolInputError("process changed identity; not undoing write")
        if batch_items is None:
            _ensure_writable(client, info.pid, entry["address"], len(entry["new_bytes"]))
            current = client.read(info.pid, entry["address"], len(entry["new_bytes"]))
            if current != entry["new_bytes"]:
                raise ToolInputError(
                    f"current value differs from the written value ({_decode_bytes(entry['type'], current)}); not undoing"
                )
            client.write(info.pid, entry["address"], entry["old_bytes"])
            after = client.read(info.pid, entry["address"], len(entry["old_bytes"]))
            if after != entry["old_bytes"]:
                raise ScanError("undo_last: readback verification after undo failed")
            processed_items = None
        else:
            maps = client.maps(info.pid)
            for item in batch_items:
                _ensure_writable_in(maps, info.pid, item["address"], len(item["new_bytes"]))
            currents = [
                client.read(info.pid, item["address"], len(item["new_bytes"]))
                for item in batch_items
            ]
            statuses: list[str] = []
            for item, current in zip(batch_items, currents):
                if current == item["old_bytes"]:
                    statuses.append("already_restored")
                elif current == item["new_bytes"]:
                    statuses.append("restored")
                else:
                    raise ToolInputError(
                        f"current value at {item['address']:#x} differs from written and original value "
                        f"({_decode_bytes(item['type'], current)}); not undoing"
                    )
            for index, item in enumerate(batch_items):
                current_now = client.read(info.pid, item["address"], len(item["new_bytes"]))
                if current_now == item["old_bytes"]:
                    statuses[index] = "already_restored"
                    continue
                if current_now != item["new_bytes"]:
                    raise ToolInputError(
                        f"current value at {item['address']:#x} differs from written and original value "
                        f"({_decode_bytes(item['type'], current_now)}); not undoing"
                    )
                client.write(info.pid, item["address"], item["old_bytes"])
                after = client.read(info.pid, item["address"], len(item["old_bytes"]))
                if after != item["old_bytes"]:
                    raise ScanError("undo_last: readback verification after undo failed")
                statuses[index] = "restored"
                _record_metric("undo_restores")
            processed_items = [
                {
                    "address": f"{item['address']:#x}",
                    "type": item["type"],
                    "status": status,
                    "restored": _decode_bytes(item["type"], item["old_bytes"]),
                    "restored_hex": item["old_bytes"].hex(),
                }
                for item, status in zip(batch_items, statuses)
            ]
    with _UNDO_LOCK:
        if _UNDO_STACK and _UNDO_STACK[-1] is entry:
            _UNDO_STACK.pop()
        remaining = len(_UNDO_STACK)
    if batch_items is None:
        _record_metric("undo_restores")
        return {
            "ok": True,
            "process": {"pid": info.pid, "name": info.name, "title_id": info.title_id},
            "address": f"{entry['address']:#x}",
            "type": entry["type"],
            "restored": _decode_bytes(entry["type"], entry["old_bytes"]),
            "restored_hex": entry["old_bytes"].hex(),
            "remaining": remaining,
        }
    return {
        "ok": True,
        "process": {"pid": info.pid, "name": info.name, "title_id": info.title_id},
        "batch": True,
        "items": processed_items,
        "remaining": remaining,
    }


def _tool_diagnostics(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args)
    now = time.time()
    with _METRICS_LOCK:
        metrics = dict(_METRICS)
        tool_counts = dict(_TOOL_COUNTS)
        recent_errors = list(_RECENT_ERRORS)
    with _BREAKER_LOCK:
        failures = _BREAKER_FAILURES
        open_until = _BREAKER_OPEN_UNTIL
    with _FREEZE_LOCK:
        active_freezes = sum(1 for item in _FREEZES.values() if _freeze_thread_alive(item))
        tracked_freezes = len(_FREEZES)
    with _UNDO_LOCK:
        undo_entries = len(_UNDO_STACK)
    rate_limit, rate_window = _rate_env()
    return {
        "server": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "uptime_s": round(now - _STARTED_AT, 1),
        "host": default_host(),
        "port": default_port(),
        "main_connection": {"connected": _MAIN_CLIENT is not None},
        "breaker": {
            "failures": failures,
            "threshold": _BREAKER_THRESHOLD,
            "cooldown_s": _BREAKER_COOLDOWN_S,
            "open_for_s": round(max(0.0, open_until - now), 1),
        },
        "limits": {
            "max_candidates": max_candidates(),
            "read_max_bytes": 65536,
            "write_max_bytes": 4096,
            "maps_max_limit": 500,
            "scan_results_max_limit": 200,
            "freeze_max_active": 4,
            "rate_limit_calls": rate_limit,
            "rate_window_s": rate_window,
            "read_many_max_items": _READ_MANY_MAX_ITEMS,
            "read_many_max_total_bytes": _READ_MANY_MAX_TOTAL_BYTES,
            "write_many_max_items": _WRITE_MANY_MAX_ITEMS,
            "write_many_max_total_bytes": _WRITE_MANY_MAX_TOTAL_BYTES,
            "pattern_max_bytes": PATTERN_MAX_BYTES,
            "undo_limit": _UNDO_LIMIT,
        },
        "metrics": metrics,
        "tool_counts": tool_counts,
        "freezes": {
            "active": active_freezes,
            "tracked": tracked_freezes,
            "max_active": 4,
        },
        "undo_entries": undo_entries,
        "recent_errors": recent_errors,
    }


def _tool_scan_start(args: dict[str, Any]) -> dict[str, Any]:
    global _SCAN_STATE
    _require_args(
        args,
        optional={"process", "value", "extra", "scope", "module", "range_start", "range_end", "aligned"},
        required={"value_type", "compare"},
    )
    process = _process_arg(args)
    value_type = _enum(args, "value_type", VALUE_TYPES.keys())
    compare = _enum(args, "compare", FIRST_COMPARES)
    value = _typed_arg(args, "value", value_type)
    if value is None:
        raise ToolInputError("missing required field: value")
    extra = _typed_arg(args, "extra", value_type)
    if compare == "between" and extra is None:
        raise ToolInputError("between requires field extra")
    scope = _enum(args, "scope", SCOPES, default="writable")
    module = _string(args, "module", optional=True)
    range_start = _address_arg(args, "range_start", optional=True)
    range_end = _address_arg(args, "range_end", optional=True)
    aligned = _boolean(args, "aligned", True)
    with _session() as client:
        info = _resolve_process(client, process)
        selected = resolve_maps(
            client.maps(info.pid), scope=scope, module=module,
            range_start=range_start, range_end=range_end,
        )
        outcome = scan_first(
            client, info.pid, value_type, compare, value, extra, selected,
            aligned=aligned, max_candidates=max_candidates(),
            process_name=info.name, title_id=info.title_id,
        )
    with _SCAN_LOCK:
        _SCAN_STATE = outcome.state
    state = outcome.state
    return {
        "scan_id": state.scan_id,
        "candidates": outcome.candidates,
        "bytes_scanned": outcome.bytes_scanned,
        "skipped_bytes": outcome.skipped_bytes,
        "maps_scanned": outcome.maps_scanned,
        "elapsed_s": outcome.elapsed_s,
        "sample": _sample(state, state.values),
    }


def _active_scan(scan_id: str) -> ScanState:
    with _SCAN_LOCK:
        state = _SCAN_STATE
    if state is None or state.scan_id != scan_id:
        raise ToolInputError("unknown or stale scan_id")
    return state


def _tool_scan_filter(args: dict[str, Any]) -> dict[str, Any]:
    global _SCAN_STATE
    _require_args(args, optional={"value", "extra"}, required={"scan_id", "compare"})
    scan_id = _string(args, "scan_id")
    compare = _enum(args, "compare", FILTER_COMPARES)
    state = _active_scan(scan_id)
    value = _typed_arg(args, "value", state.value_type)
    extra = _typed_arg(args, "extra", state.value_type)
    needs_value = compare in ("exact", "bigger_than", "smaller_than", "between", "increased_by", "decreased_by")
    if needs_value and value is None:
        raise ToolInputError("missing required field: value")
    if compare == "between" and extra is None:
        raise ToolInputError("between requires field extra")
    with _session() as client:
        try:
            outcome = scan_filter(client, state, compare, value, extra)
        except ProcessChangedError:
            with _SCAN_LOCK:
                if _SCAN_STATE is not None and _SCAN_STATE.scan_id == scan_id:
                    _SCAN_STATE = None
            raise
    new_state = ScanState(
        scan_id=state.scan_id,
        pid=state.pid,
        process_name=state.process_name,
        title_id=state.title_id,
        value_type=state.value_type,
        values=outcome.values,
        maps=state.maps,
    )
    with _SCAN_LOCK:
        if _SCAN_STATE is None or _SCAN_STATE.scan_id != scan_id:
            raise ToolInputError("scan changed during operation")
        _SCAN_STATE = new_state
    return {
        "scan_id": scan_id,
        "before": outcome.before,
        "after": outcome.after,
        "unreadable": outcome.unreadable,
        "elapsed_s": outcome.elapsed_s,
        "sample": _sample(new_state, outcome.values),
    }


def _tool_scan_results(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args, optional={"offset", "limit"}, required={"scan_id"})
    scan_id = _string(args, "scan_id")
    offset = _integer(args, "offset", 0, minimum=0, maximum=10**9)
    limit = _integer(args, "limit", 50, minimum=1, maximum=200)
    state = _active_scan(scan_id)
    ordered = sorted(state.values.items())
    total = len(ordered)
    items = []
    for address, value in ordered[offset:offset + limit]:
        entry = map_for(state.maps, address)
        items.append({
            "address": f"{address:#x}",
            "value": format_value(state.value_type, value),
            "map": entry.name if entry else "",
        })
    return {"scan_id": scan_id, "total": total, "offset": offset, "limit": limit, "items": items}


def _tool_scan_close(args: dict[str, Any]) -> dict[str, Any]:
    global _SCAN_STATE
    _require_args(args, required={"scan_id"})
    scan_id = _string(args, "scan_id")
    with _SCAN_LOCK:
        if _SCAN_STATE is None:
            return {"ok": True}
        if _SCAN_STATE.scan_id != scan_id:
            raise ToolInputError("unknown or stale scan_id")
        _SCAN_STATE = None
    return {"ok": True}


def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "status":
        return _tool_status(args)
    if name == "processes":
        return _tool_processes(args)
    if name == "maps":
        return _tool_maps(args)
    if name == "read_memory":
        return _tool_read_memory(args)
    if name == "read_many":
        return _tool_read_many(args)
    if name == "write_memory":
        return _tool_write_memory(args)
    if name == "write_many":
        return _tool_write_many(args)
    if name == "find_pattern":
        return _tool_find_pattern(args)
    if name == "undo_last":
        return _tool_undo_last(args)
    if name == "diagnostics":
        return _tool_diagnostics(args)
    if name == "freeze_start":
        return _tool_freeze_start(args)
    if name == "freeze_stop":
        return _tool_freeze_stop(args)
    if name == "freeze_list":
        return _tool_freeze_list(args)
    if name == "scan_start":
        return _tool_scan_start(args)
    if name == "scan_filter":
        return _tool_scan_filter(args)
    if name == "scan_results":
        return _tool_scan_results(args)
    if name == "scan_close":
        return _tool_scan_close(args)
    raise ToolInputError(f"unknown tool: {name}")


def _text_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)}],
        "isError": is_error,
    }


def _error_text(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def handle_request(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if request_id is None:
        return None
    if method == "initialize":
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        version = params.get("protocolVersion")
        if not isinstance(version, str) or not version:
            version = PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "ps4mem reads and scans PS4 memory through ps4debug (port 744) and allows explicit "
                    "writes through write_memory and write_many (one batch undo entry). Start with status; "
                    "if ok=false, check that the PS4 is powered on and the ps4debug payload is loaded. "
                    "Do not test port 9090. To find HP: scan_start (known value), then scan_filter "
                    "compare=decreased after taking damage, then scan_results/read_memory; use "
                    "find_pattern for byte patterns with ?? wildcards; write with write_memory/write_many "
                    "and keep a value alive with freeze_start/freeze_stop/freeze_list (background thread "
                    "in the MCP process, max 4 active, optional ttl_s); monitor with diagnostics and read "
                    "multiple addresses with read_many."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": _error_text("MCP error -32602: invalid tools/call parameters"),
            }
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": _error_text("MCP error -32602: arguments must be an object"),
            }
        tool_name = params["name"]
        _record_metric("tool_calls")
        with _METRICS_LOCK:
            _TOOL_COUNTS[tool_name] = _TOOL_COUNTS.get(tool_name, 0) + 1
        if tool_name != "diagnostics":
            limited = _check_rate_limit()
            if limited:
                _record_metric("rate_limited")
                _record_error(tool_name, limited)
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": _error_text(f"ps4mem error: {limited}"),
                }
        try:
            payload = _call_tool(tool_name, arguments)
        except (ToolInputError, ValueError) as error:
            _record_error(tool_name, f"MCP error -32602: {error}")
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": _error_text(f"MCP error -32602: {error}"),
            }
        except (Ps4DebugError, ScanError, OSError) as error:
            _record_error(tool_name, f"ps4mem error: {error}")
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": _error_text(f"ps4mem error: {error}"),
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": _text_result(payload)}
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Unknown method: {method}"},
    }


def serve() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Invalid JSON"},
            }
        else:
            if not isinstance(message, dict):
                response = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid request"},
                }
            else:
                response = handle_request(message)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()


def main() -> int:
    try:
        serve()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
