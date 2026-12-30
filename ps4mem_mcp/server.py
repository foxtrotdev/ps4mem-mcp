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
    SCOPES,
    VALUE_TYPES,
    ProcessChangedError,
    ScanError,
    ScanState,
    format_value,
    map_for,
    parse_address,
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
    "description": "PID albo nazwa/title_id procesu (domyślnie aktywna gra)",
}
_NUMBER_OR_STRING = {
    "oneOf": [{"type": "number"}, {"type": "string", "minLength": 1}],
}
_TOKEN_OR_STRING = {
    "oneOf": [{"type": "integer", "minimum": 0}, {"type": "string", "minLength": 1}],
}
_READ_MANY_MAX_ITEMS = 64
_READ_MANY_MAX_TOTAL_BYTES = 65536

TOOLS = [
    {
        "name": "status",
        "description": "Stan połączenia z ps4debug (host, port, wersja, liczba procesów, aktywna gra). Tylko odczyt; przy braku połączenia zwraca ok=false.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "processes",
        "description": "Lista procesów PS4 z pid, nazwą i title_id (opcjonalny filtr tekstowy). Tylko odczyt.",
        "inputSchema": {
            "type": "object",
            "properties": {"filter": {"type": "string", "minLength": 1}},
            "additionalProperties": False,
        },
    },
    {
        "name": "maps",
        "description": "Mapy pamięci procesu: adresy, rozmiar, nazwa, uprawnienia. Domyślnie tylko mapy zapisywalne (writable). Tylko odczyt.",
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
        "description": "Odczyt pamięci procesu (max 65536 B; hex to podgląd max 256 B). Opcjonalny type dekoduje pierwszą wartość. Tylko odczyt.",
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
        "description": "Odczyt wielu adresów na jednym połączeniu (max 64 pozycji, łącznie max 65536 B). Zamiennik pętli read_memory; każdy element ma address, opcjonalnie length i type.",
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
        "description": "Zapis wartości do pamięci procesu (max 4096 B): type=u8..i64 z value liczbą lub stringiem, type=float/double z value liczbą, type=hex z value hex. Odczytuje przed/po i weryfikuje zapis. Używaj świadomie, tylko lokalny single-player.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process": _PROCESS_SCHEMA,
                "address": _TOKEN_OR_STRING,
                "type": {"type": "string", "enum": ["hex", *VALUE_TYPES.keys()]},
                "value": _NUMBER_OR_STRING,
                "expected_before": {
                    **_NUMBER_OR_STRING,
                    "description": "Bezpiecznik: zapis tylko jeśli obecna wartość (w tym samym formacie co value) się zgadza",
                },
            },
            "required": ["address", "type", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "freeze_start",
        "description": "Rozpoczyna zamrożenie wartości: najpierw weryfikuje zapis, potem wątek w tle nadpisuje adres co interval_ms (50..5000, domyślnie 200). Opcjonalny expected_before i ttl_s (auto-stop po sekundach). Działa tylko w procesie MCP; zwraca freeze_id do freeze_stop.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "process": _PROCESS_SCHEMA,
                "address": _TOKEN_OR_STRING,
                "type": {"type": "string", "enum": ["hex", *VALUE_TYPES.keys()]},
                "value": _NUMBER_OR_STRING,
                "expected_before": {
                    **_NUMBER_OR_STRING,
                    "description": "Bezpiecznik: freeze tylko jeśli obecna wartość (w tym samym formacie co value) się zgadza",
                },
                "interval_ms": {"type": "integer", "minimum": 50, "maximum": 5000, "default": 200},
                "ttl_s": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 86400,
                    "description": "Opcjonalny auto-stop po tylu sekundach",
                },
            },
            "required": ["address", "type", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "freeze_stop",
        "description": "Zatrzymuje zamrożenie o podanym freeze_id; zwraca liczbę zapisów, błędów i ostatni błąd.",
        "inputSchema": {
            "type": "object",
            "properties": {"freeze_id": {"type": "string", "minLength": 1}},
            "required": ["freeze_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "freeze_list",
        "description": "Lista freeze w procesie MCP: aktywne i zatrzymane, z zapisami, błędami, last_error i znacznikiem running.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "undo_last",
        "description": "Cofa ostatni zapis z historii (write_memory / pierwszy zapis freeze_start), jeśli proces się zgadza i obecne bajty są równe zapisanym. Zwraca przywróconą wartość i ile wpisów zostało.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "diagnostics",
        "description": "Monitoring MCP: liczniki wywołań/błędów, stan połączenia głównego, circuit breaker, limity narzędzi, aktywne freeze i ostatnie błędy. Nie łączy się z PS4.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "scan_start",
        "description": "Pierwszy skan pamięci wartości liczbowej (exact/bigger_than/smaller_than/between). Domyślnie mapy writable, wyrównanie do rozmiaru typu. Zwraca scan_id i próbkę kandydatów.",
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
        "description": "Kolejny skan po adresach kandydatów: exact/bigger_than/smaller_than/between/increased/decreased/changed/unchanged/increased_by/decreased_by. Sprawdza ten sam proces; błąd zostawia poprzedni stan.",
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
        "description": "Strona wyników aktywnego skanu (offset/limit, max 200). Czyta tylko zapisany stan, bez łączenia z konsolą.",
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
        "description": "Zamyka aktywny skan (idempotentne dla aktywnego scan_id).",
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
            return f"rate limit: max {limit} wywołań narzędzi na {window:g} s; odczekaj chwilę"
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
                f"circuit breaker otwarty po {_BREAKER_THRESHOLD} błędach połączenia z ps4debug; "
                f"zrestartuj PS4 i wczytaj payload NG (ponowna próba za ~{remaining} s)"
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


def _ensure_writable(client: Ps4DebugClient, pid: int, address: int, length: int) -> None:
    for entry in client.maps(pid):
        if entry.writable and entry.start <= address and address + length <= entry.end:
            return
    raise ToolInputError(
        f"adres {address:#x}..{address + length:#x} nie leży w mapie writable procesu {pid}"
    )


def _require_args(args: dict[str, Any], *, optional: set[str] = frozenset(), required: set[str] = frozenset()) -> None:
    unknown = set(args) - optional - required
    if unknown:
        raise ToolInputError(f"nieoczekiwane pole: {sorted(unknown)[0]}")
    missing = required - set(args)
    if missing:
        raise ToolInputError(f"brak wymaganego pola: {sorted(missing)[0]}")


def _string(args: dict[str, Any], name: str, *, optional: bool = False) -> str | None:
    if name not in args:
        if optional:
            return None
        raise ToolInputError(f"brak wymaganego pola: {name}")
    value = args[name]
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError(f"{name} musi być niepustym tekstem")
    return value.strip()


def _integer(args: dict[str, Any], name: str, default: int | None, *, minimum: int, maximum: int) -> int:
    if name not in args:
        if default is None:
            raise ToolInputError(f"brak wymaganego pola: {name}")
        return default
    value = args[name]
    if type(value) is not int:
        raise ToolInputError(f"{name} musi być liczbą całkowitą")
    if value < minimum or value > maximum:
        raise ToolInputError(f"{name} poza dozwolonym zakresem")
    return value


def _boolean(args: dict[str, Any], name: str, default: bool) -> bool:
    if name not in args:
        return default
    value = args[name]
    if type(value) is not bool:
        raise ToolInputError(f"{name} musi być true albo false")
    return value


def _enum(args: dict[str, Any], name: str, allowed: tuple[str, ...] | list[str], *, default: str | None = None) -> str:
    if name not in args:
        if default is not None:
            return default
        raise ToolInputError(f"brak wymaganego pola: {name}")
    value = args[name]
    if not isinstance(value, str) or value not in allowed:
        raise ToolInputError(f"{name} musi być jednym z: {', '.join(allowed)}")
    return value


def _process_arg(args: dict[str, Any]) -> int | str | None:
    if "process" not in args or args["process"] is None:
        return None
    value = args["process"]
    if type(value) is int:
        if value < 1:
            raise ToolInputError("process (PID) musi być >= 1")
        return value
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise ToolInputError("process musi być PID albo niepustym tekstem")


def _address_arg(args: dict[str, Any], name: str, *, optional: bool = False) -> int | None:
    if name not in args:
        if optional:
            return None
        raise ToolInputError(f"brak wymaganego pola: {name}")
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
            raise ToolInputError(f"nie znaleziono procesu PID {process}: {error}") from error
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
            raise ToolInputError(f"nie znaleziono procesu: {process}")
        raise ToolInputError(
            "niejednoznaczny proces: " + ", ".join(f"{i.pid}:{i.name}:{i.title_id}" for i in matches[:5])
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
        raise ToolInputError("brak aktywnego procesu gry; podaj process (PID lub nazwę/title_id)")
    raise ToolInputError(
        "wiele procesów gry; podaj process: " + ", ".join(f"{i.pid}:{i.name}:{i.title_id}" for i in matches[:5])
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
            "hint": "Sprawdź, czy PS4 jest włączona i ps4debug jest wczytany (port 744). Nie testuj portu 9090.",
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
        raise ToolInputError(f"length musi być >= {size} dla typu {type_name}")
    with _session() as client:
        info = _resolve_process(client, process)
        data = client.read(info.pid, address, length)
    return _read_result(type_name, address, length, data)


def _tool_read_many(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args, optional={"process"}, required={"items"})
    process = _process_arg(args)
    items = args["items"]
    if not isinstance(items, list) or not items:
        raise ToolInputError("items musi być niepustą listą")
    if len(items) > _READ_MANY_MAX_ITEMS:
        raise ToolInputError(f"items może mieć max {_READ_MANY_MAX_ITEMS} pozycji")
    parsed = []
    total = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ToolInputError(f"items[{index}] musi być obiektem")
        unknown = set(item) - {"address", "length", "type"}
        if unknown:
            raise ToolInputError(f"nieoczekiwane pole w items[{index}]: {sorted(unknown)[0]}")
        if "address" not in item:
            raise ToolInputError(f"brak wymaganego pola: items[{index}].address")
        try:
            address = parse_address(item["address"], f"items[{index}].address")
        except ValueError as error:
            raise ToolInputError(str(error)) from error
        length = item.get("length", 16)
        if type(length) is not int or length < 1 or length > 65536:
            raise ToolInputError(f"items[{index}].length poza zakresem 1..65536")
        type_name = item.get("type", "hex")
        if not isinstance(type_name, str) or type_name not in ("hex", *VALUE_TYPES.keys()):
            raise ToolInputError(f"items[{index}].type niepoprawny")
        size = 1 if type_name == "hex" else VALUE_TYPES[type_name][1]
        if length < size:
            raise ToolInputError(f"items[{index}].length musi być >= {size} dla typu {type_name}")
        total += length
        if total > _READ_MANY_MAX_TOTAL_BYTES:
            raise ToolInputError(f"łączny rozmiar odczytu > {_READ_MANY_MAX_TOTAL_BYTES} B")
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


def _parse_write_payload(type_name: str, raw_value: Any) -> bytes:
    if type_name == "hex":
        if not isinstance(raw_value, str):
            raise ToolInputError("value dla type=hex musi być stringiem hex")
        text = "".join(raw_value.split())
        if text.lower().startswith("0x"):
            text = text[2:]
        if not text or len(text) % 2:
            raise ToolInputError("value dla type=hex musi mieć parzystą liczbę znaków hex")
        try:
            payload = bytes.fromhex(text)
        except ValueError as error:
            raise ToolInputError("value dla type=hex zawiera niepoprawne znaki hex") from error
    else:
        try:
            parsed = parse_typed_value(type_name, raw_value)
        except ValueError as error:
            raise ToolInputError(str(error)) from error
        payload = struct.pack("<" + VALUE_TYPES[type_name][0], parsed)
    if len(payload) > 4096:
        raise ToolInputError("write/freeze zapisuje max 4096 bajtów")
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
                f"expected_before nie zgadza się: obecna wartość to {_decode_bytes(type_name, before_bytes)}"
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
                            f"proces PID {state.pid} zmienił tożsamość; freeze zatrzymany"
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
        active = sum(
            1 for item in _FREEZES.values()
            if item.thread is not None and item.thread.is_alive() and not item.stop_event.is_set()
        )
        if active >= 4:
            raise ToolInputError(
                "limit aktywnych freeze to 4 (każdy trzyma połączenie ps4debug); zatrzymaj któryś przez freeze_stop"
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
                f"expected_before nie zgadza się: obecna wartość to {_decode_bytes(type_name, before_bytes)}"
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
        raise ScanError("freeze_start: zapis nie przeszedł weryfikacji odczytem")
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
            running = (
                state.thread is not None
                and state.thread.is_alive()
                and not state.stop_event.is_set()
            )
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
        state = _FREEZES.pop(freeze_id, None)
    if state is None:
        raise ToolInputError("nieznany freeze_id")
    with _FREEZE_LOCK:
        if state.stop_reason is None:
            state.stop_reason = "stopped"
    state.stop_event.set()
    if state.thread is not None:
        state.thread.join(timeout=2.0)
    with _FREEZE_LOCK:
        return {
            "ok": True,
            "freeze_id": freeze_id,
            "stopped": state.thread is None or not state.thread.is_alive(),
            "stop_reason": state.stop_reason,
            "writes": state.writes,
            "errors": state.errors,
            "last_error": state.last_error,
        }


def _tool_undo_last(args: dict[str, Any]) -> dict[str, Any]:
    _require_args(args)
    with _UNDO_LOCK:
        if not _UNDO_STACK:
            raise ToolInputError("brak zapisów do cofnięcia")
        entry = _UNDO_STACK[-1]
    with _FREEZE_LOCK:
        for state in _FREEZES.values():
            running = state.thread is not None and state.thread.is_alive() and not state.stop_event.is_set()
            if running and state.pid == entry["pid"] and state.address == entry["address"]:
                raise ToolInputError("na tym adresie działa freeze; najpierw freeze_stop")
    with _session() as client:
        try:
            info = client.process_info(entry["pid"])
        except Ps4DebugUnavailable:
            raise
        except Ps4DebugError as error:
            raise ToolInputError(f"proces PID {entry['pid']} nie istnieje: {error}") from error
        if info.name != entry["process_name"] or (entry["title_id"] and info.title_id != entry["title_id"]):
            raise ToolInputError("proces zmienił tożsamość; nie cofam zapisu")
        _ensure_writable(client, info.pid, entry["address"], len(entry["new_bytes"]))
        current = client.read(info.pid, entry["address"], len(entry["new_bytes"]))
        if current != entry["new_bytes"]:
            raise ToolInputError(
                f"obecna wartość różni się od zapisanej ({_decode_bytes(entry['type'], current)}); nie cofam"
            )
        client.write(info.pid, entry["address"], entry["old_bytes"])
        after = client.read(info.pid, entry["address"], len(entry["old_bytes"]))
    if after != entry["old_bytes"]:
        raise ScanError("undo_last: weryfikacja odczytem po cofnięciu nie przeszła")
    with _UNDO_LOCK:
        if _UNDO_STACK and _UNDO_STACK[-1] is entry:
            _UNDO_STACK.pop()
        remaining = len(_UNDO_STACK)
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
        active_freezes = sum(
            1 for item in _FREEZES.values()
            if item.thread is not None and item.thread.is_alive() and not item.stop_event.is_set()
        )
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
        raise ToolInputError("brak wymaganego pola: value")
    extra = _typed_arg(args, "extra", value_type)
    if compare == "between" and extra is None:
        raise ToolInputError("between wymaga pola extra")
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
        raise ToolInputError("nieznany lub nieaktualny scan_id")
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
        raise ToolInputError("brak wymaganego pola: value")
    if compare == "between" and extra is None:
        raise ToolInputError("between wymaga pola extra")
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
            raise ToolInputError("skan zmienił się w trakcie operacji")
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
            raise ToolInputError("nieznany lub nieaktualny scan_id")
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
    raise ToolInputError(f"nieznane narzędzie: {name}")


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
                    "Serwer ps4mem czyta i skanuje pamięć PS4 przez ps4debug (port 744) oraz pozwala jawnie "
                    "zapisać wartość przez write_memory. Zacznij od status; jeśli ok=false, sprawdź, czy PS4 "
                    "jest włączona i payload ps4debug jest wczytany. Nie testuj portu 9090. Do znalezienia HP: "
                    "scan_start (znana wartość), po obrażeniach scan_filter compare=decreased, potem "
                    "scan_results/read_memory; zapis przez write_memory, a podtrzymywanie wartości przez "
                    "freeze_start/freeze_stop/freeze_list (wątek w tle w procesie MCP, max 4 aktywne, "
                    "opcjonalny ttl_s); monitoruj przez diagnostics, a wiele adresów czytaj przez read_many."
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
                "result": _error_text("MCP error -32602: niepoprawne parametry tools/call"),
            }
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": _error_text("MCP error -32602: arguments musi być obiektem"),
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
                    "result": _error_text(f"Błąd ps4mem: {limited}"),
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
            _record_error(tool_name, f"Błąd ps4mem: {error}")
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": _error_text(f"Błąd ps4mem: {error}"),
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": _text_result(payload)}
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Nieznana metoda: {method}"},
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
                "error": {"code": -32700, "message": "Niepoprawny JSON"},
            }
        else:
            if not isinstance(message, dict):
                response = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Niepoprawne żądanie"},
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
