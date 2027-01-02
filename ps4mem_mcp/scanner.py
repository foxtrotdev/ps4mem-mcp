"""Client-side value scanner for ps4debug memory reads (read-only)."""

from __future__ import annotations

import math
import struct
import time
import uuid
from dataclasses import dataclass
from typing import Any

from .protocol import (
    MAX_READ_CHUNK,
    MemoryMap,
    Ps4DebugClient,
    Ps4DebugError,
    Ps4DebugUnavailable,
)

VALUE_TYPES: dict[str, tuple[str, int]] = {
    "u8": ("B", 1),
    "i8": ("b", 1),
    "u16": ("H", 2),
    "i16": ("h", 2),
    "u32": ("I", 4),
    "i32": ("i", 4),
    "u64": ("Q", 8),
    "i64": ("q", 8),
    "float": ("f", 4),
    "double": ("d", 8),
}

INT_RANGES: dict[str, tuple[int, int]] = {
    "u8": (0, (1 << 8) - 1),
    "i8": (-(1 << 7), (1 << 7) - 1),
    "u16": (0, (1 << 16) - 1),
    "i16": (-(1 << 15), (1 << 15) - 1),
    "u32": (0, (1 << 32) - 1),
    "i32": (-(1 << 31), (1 << 31) - 1),
    "u64": (0, (1 << 64) - 1),
    "i64": (-(1 << 63), (1 << 63) - 1),
}

FLOAT_TYPES = ("float", "double")
SCOPES = ("writable", "readable", "all")
FIRST_COMPARES = ("exact", "bigger_than", "smaller_than", "between")
FILTER_COMPARES = (
    "exact",
    "bigger_than",
    "smaller_than",
    "between",
    "increased",
    "decreased",
    "changed",
    "unchanged",
    "increased_by",
    "decreased_by",
)
MAX_SAMPLE = 20
PATTERN_MAX_BYTES = 256
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


class ScanError(RuntimeError):
    """Scan-level failure (no readable memory, too many candidates, etc.)."""


class ProcessChangedError(ScanError):
    """The scanned process disappeared or now has a different identity."""


@dataclass
class ScanState:
    scan_id: str
    pid: int
    process_name: str
    title_id: str
    value_type: str
    values: dict[int, int | float]
    maps: list[MemoryMap]


@dataclass
class ScanOutcome:
    state: ScanState
    candidates: int
    bytes_scanned: int
    skipped_bytes: int
    maps_scanned: int
    elapsed_s: float


@dataclass
class FilterOutcome:
    values: dict[int, int | float]
    before: int
    after: int
    unreadable: int
    elapsed_s: float


@dataclass
class PatternOutcome:
    hits: list[tuple[int, str]]
    limit: int
    truncated: bool
    bytes_scanned: int
    skipped_bytes: int
    maps_scanned: int
    elapsed_s: float


def parse_pattern(text: Any) -> tuple[bytes, bytes | None]:
    if not isinstance(text, str):
        raise ValueError("pattern must be a string")
    raw = text.strip()
    if raw.lower().startswith("0x"):
        raw = raw[2:].strip()
    if not raw:
        raise ValueError("pattern cannot be empty")
    tokens: list[int | None] = []
    if any(ch.isspace() for ch in raw):
        for part in raw.split():
            if part == "??":
                tokens.append(None)
            elif len(part) == 2 and all(ch in _HEX_DIGITS for ch in part):
                tokens.append(int(part, 16))
            else:
                raise ValueError(f"invalid pattern byte: {part!r} (use two hex digits or ??)")
    else:
        if len(raw) % 2:
            raise ValueError("pattern hex string must have an even number of characters")
        for index in range(0, len(raw), 2):
            part = raw[index:index + 2]
            if part == "??":
                tokens.append(None)
            elif all(ch in _HEX_DIGITS for ch in part):
                tokens.append(int(part, 16))
            else:
                raise ValueError(f"invalid pattern byte: {part!r} (use two hex digits or ??)")
    if len(tokens) > PATTERN_MAX_BYTES:
        raise ValueError(f"pattern can contain at most {PATTERN_MAX_BYTES} bytes")
    if all(token is None for token in tokens):
        raise ValueError("pattern must contain at least one fixed byte")
    pattern = bytes(token or 0 for token in tokens)
    if all(token is not None for token in tokens):
        return pattern, None
    mask = bytes(0xFF if token is not None else 0 for token in tokens)
    return pattern, mask


def _pattern_anchor(pattern: bytes, mask: bytes | None) -> tuple[int, bytes]:
    if mask is None:
        return 0, pattern
    best_start = 0
    best_len = 0
    start = None
    for index, fixed in enumerate(mask):
        if fixed:
            if start is None:
                start = index
        elif start is not None:
            if index - start > best_len:
                best_start, best_len = start, index - start
            start = None
    if start is not None and len(mask) - start > best_len:
        best_start, best_len = start, len(mask) - start
    return best_start, pattern[best_start:best_start + best_len]


def _pattern_starts(data: bytes, pattern: bytes, mask: bytes | None,
                    anchor_pos: int, anchor: bytes):
    if mask is None:
        position = 0
        while True:
            found = data.find(pattern, position)
            if found < 0:
                return
            yield found
            position = found + 1
    length = len(pattern)
    position = 0
    while True:
        found = data.find(anchor, position)
        if found < 0:
            return
        start = found - anchor_pos
        if start >= 0 and start + length <= len(data):
            if all(not mask[i] or data[start + i] == pattern[i] for i in range(length)):
                yield start
        position = found + 1


def find_pattern(
    client: Ps4DebugClient,
    pid: int,
    pattern: bytes,
    mask: bytes | None,
    maps: list[MemoryMap],
    *,
    limit: int = 50,
    process_name: str = "",
    title_id: str = "",
) -> PatternOutcome:
    if not pattern:
        raise ValueError("pattern cannot be empty")
    if len(pattern) > PATTERN_MAX_BYTES:
        raise ValueError(f"pattern can contain at most {PATTERN_MAX_BYTES} bytes")
    if mask is not None and len(mask) != len(pattern):
        raise ValueError("pattern mask length must match pattern length")
    if mask is not None and not any(mask):
        raise ValueError("pattern must contain at least one fixed byte")
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if not maps:
        raise ScanError("no maps to scan in the selected range")
    del process_name, title_id  # reserved for future outcome metadata; scan is one-shot
    length = len(pattern)
    anchor_pos, anchor = _pattern_anchor(pattern, mask)
    started = time.monotonic()
    hits: list[tuple[int, str]] = []
    truncated = False
    bytes_scanned = 0
    skipped_bytes = 0
    maps_scanned = 0
    stop = False
    for entry in maps:
        maps_scanned += 1
        tail = b""
        current = entry.start
        while current < entry.end:
            read_len = min(MAX_READ_CHUNK, entry.end - current)
            try:
                data = client.read(pid, current, read_len)
            except Ps4DebugUnavailable:
                raise
            except Ps4DebugError:
                skipped_bytes += read_len
                current += read_len
                tail = b""
                continue
            if len(data) != read_len:
                skipped_bytes += read_len
                current += read_len
                tail = b""
                continue
            bytes_scanned += read_len
            combined = tail + data
            combined_start = current - len(tail)
            for match_start in _pattern_starts(combined, pattern, mask, anchor_pos, anchor):
                address = combined_start + match_start
                if tail and address < current and address + length <= current:
                    continue
                hits.append((address, entry.name))
                if len(hits) > limit:
                    truncated = True
                    stop = True
                    break
            if stop:
                break
            if length > 1:
                tail = combined[-(length - 1):]
            current += read_len
        if stop:
            break
    if bytes_scanned == 0:
        raise ScanError("failed to read any memory block")
    if truncated:
        hits = hits[:limit]
    return PatternOutcome(
        hits=hits,
        limit=limit,
        truncated=truncated,
        bytes_scanned=bytes_scanned,
        skipped_bytes=skipped_bytes,
        maps_scanned=maps_scanned,
        elapsed_s=round(time.monotonic() - started, 3),
    )


def parse_address(value: Any, field: str = "address") -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an address (int or '0x...')")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field} cannot be empty")
        try:
            parsed = int(text, 16) if text.lower().startswith("0x") else int(text, 10)
        except ValueError as error:
            raise ValueError(f"{field} is not a valid address: {value!r}") from error
    else:
        raise ValueError(f"{field} must be an address (int or '0x...')")
    if parsed < 0 or parsed >= (1 << 64):
        raise ValueError(f"{field} is outside the 64-bit range")
    return parsed


def _normalize_float_bound(value_type: str, value: int | float | None) -> int | float | None:
    if value is None or value_type not in FLOAT_TYPES:
        return value
    fmt = VALUE_TYPES[value_type][0]
    try:
        return struct.unpack("<" + fmt, struct.pack("<" + fmt, float(value)))[0]
    except (OverflowError, struct.error) as error:
        raise ValueError(f"value is outside the range of {value_type}") from error


def parse_typed_value(value_type: str, value: Any, field: str = "value") -> int | float:
    if value_type not in VALUE_TYPES:
        raise ValueError(f"unknown value_type: {value_type}")
    if value_type in FLOAT_TYPES:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{field} must be a floating-point number")
        parsed_float = float(value)
        if not math.isfinite(parsed_float):
            raise ValueError(f"{field} must be a finite number")
        return _normalize_float_bound(value_type, parsed_float)  # type: ignore[return-value]
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    if isinstance(value, int):
        parsed_int = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field} cannot be empty")
        try:
            parsed_int = int(text, 16) if text.lower().startswith("0x") else int(text, 10)
        except ValueError as error:
            raise ValueError(f"{field} is not a valid integer: {value!r}") from error
    else:
        raise ValueError(f"{field} must be an integer or string")
    low, high = INT_RANGES[value_type]
    if parsed_int < low or parsed_int > high:
        raise ValueError(f"{field} is outside the range of {value_type}")
    return parsed_int


def format_value(value_type: str, value: int | float) -> int | float | str:
    if value_type in ("u64", "i64"):
        return str(int(value))
    return value


def resolve_maps(
    maps: list[MemoryMap],
    scope: str = "writable",
    module: str | None = None,
    range_start: int | None = None,
    range_end: int | None = None,
) -> list[MemoryMap]:
    if scope not in SCOPES:
        raise ValueError("scope must be: writable, readable, or all")
    if range_start is not None and range_end is not None and range_start >= range_end:
        raise ValueError("range_start must be less than range_end")
    needle = module.lower() if module else None
    selected: list[MemoryMap] = []
    for entry in maps:
        if scope == "writable" and not (entry.readable and entry.writable):
            continue
        if scope == "readable" and not entry.readable:
            continue
        if needle is not None and needle not in entry.name.lower():
            continue
        start, end = entry.start, entry.end
        if range_start is not None:
            start = max(start, range_start)
        if range_end is not None:
            end = min(end, range_end)
        if start >= end:
            continue
        if start != entry.start or end != entry.end:
            selected.append(MemoryMap(start=start, end=end, offset=entry.offset, prot=entry.prot, name=entry.name))
        else:
            selected.append(entry)
    return selected


def map_for(maps: list[MemoryMap], address: int) -> MemoryMap | None:
    for entry in maps:
        if entry.start <= address < entry.end:
            return entry
    return None


def _matches(
    compare: str,
    current: int | float,
    previous: int | float | None,
    value: int | float | None,
    extra: int | float | None,
) -> bool:
    if compare == "exact":
        return current == value
    if compare == "bigger_than":
        return current > value  # type: ignore[operator]
    if compare == "smaller_than":
        return current < value  # type: ignore[operator]
    if compare == "between":
        return value < current < extra  # type: ignore[operator]
    if compare == "increased":
        return previous is not None and current > previous
    if compare == "decreased":
        return previous is not None and current < previous
    if compare == "changed":
        return previous is not None and current != previous
    if compare == "unchanged":
        return previous is not None and current == previous
    if compare == "increased_by":
        return previous is not None and (current - previous) == value
    if compare == "decreased_by":
        return previous is not None and (previous - current) == value
    raise ValueError(f"unknown compare: {compare}")


def _finite(value: int | float) -> bool:
    return not isinstance(value, float) or math.isfinite(value)


def scan_first(
    client: Ps4DebugClient,
    pid: int,
    value_type: str,
    compare: str,
    value: int | float | None,
    extra: int | float | None,
    maps: list[MemoryMap],
    *,
    aligned: bool = True,
    max_candidates: int = 250000,
    process_name: str = "",
    title_id: str = "",
) -> ScanOutcome:
    if value_type not in VALUE_TYPES:
        raise ValueError(f"unknown value_type: {value_type}")
    if compare not in FIRST_COMPARES:
        raise ValueError(f"first-scan compare must be: {', '.join(FIRST_COMPARES)}")
    if compare == "between" and (value is None or extra is None):
        raise ValueError("between requires value and extra")
    if compare != "between" and value is None:
        raise ValueError(f"{compare} requires value")
    if max_candidates < 1:
        raise ValueError("max_candidates must be >= 1")
    if not maps:
        raise ScanError("no maps to scan in the selected range")
    value = _normalize_float_bound(value_type, value)
    extra = _normalize_float_bound(value_type, extra)

    fmt, size = VALUE_TYPES[value_type]
    started = time.monotonic()
    values: dict[int, int | float] = {}
    bytes_scanned = 0
    skipped_bytes = 0
    maps_scanned = 0

    for entry in maps:
        if aligned:
            start = ((entry.start + size - 1) // size) * size
            end = (entry.end // size) * size
        else:
            start, end = entry.start, entry.end
        if start >= end:
            continue
        maps_scanned += 1
        if aligned:
            block_size = max(size, (MAX_READ_CHUNK // size) * size)
        else:
            block_size = max(size, MAX_READ_CHUNK)
        current_addr = start
        while current_addr < end:
            read_len = min(block_size, end - current_addr)
            try:
                data = client.read(pid, current_addr, read_len)
            except Ps4DebugUnavailable:
                raise
            except Ps4DebugError:
                skipped_bytes += read_len
                if aligned:
                    current_addr += read_len
                else:
                    advance = read_len - (size - 1)
                    current_addr += advance if advance > 0 else read_len
                continue
            if len(data) != read_len:
                skipped_bytes += read_len
                if aligned:
                    current_addr += read_len
                else:
                    advance = read_len - (size - 1)
                    current_addr += advance if advance > 0 else read_len
                continue
            bytes_scanned += read_len
            step = size if aligned else 1
            limit = len(data) - size
            for offset in range(0, limit + 1, step):
                current = struct.unpack_from(fmt, data, offset)[0]
                if not _finite(current):
                    continue
                if _matches(compare, current, None, value, extra):
                    address = current_addr + offset
                    values[address] = current
                    if len(values) > max_candidates:
                        raise ScanError(
                            f"too many candidates (> {max_candidates}); narrow the range/module "
                            "or choose a more selective value"
                        )
            if aligned:
                current_addr += read_len
            else:
                advance = read_len - (size - 1)
                current_addr += advance if advance > 0 else read_len

    if bytes_scanned == 0:
        raise ScanError("failed to read any memory block")
    state = ScanState(
        scan_id=uuid.uuid4().hex[:8],
        pid=pid,
        process_name=process_name,
        title_id=title_id,
        value_type=value_type,
        values=values,
        maps=list(maps),
    )
    return ScanOutcome(
        state=state,
        candidates=len(values),
        bytes_scanned=bytes_scanned,
        skipped_bytes=skipped_bytes,
        maps_scanned=maps_scanned,
        elapsed_s=round(time.monotonic() - started, 3),
    )


def _check_process_identity(client: Ps4DebugClient, state: ScanState) -> None:
    try:
        info = client.process_info(state.pid)
    except Ps4DebugUnavailable:
        raise
    except Ps4DebugError as error:
        raise ProcessChangedError(f"process PID {state.pid} does not exist or is not responding: {error}") from error
    if info.name != state.process_name or (state.title_id and info.title_id != state.title_id):
        raise ProcessChangedError(
            f"process PID {state.pid} changed identity: was {state.process_name!r}/{state.title_id!r}, "
            f"is now {info.name!r}/{info.title_id!r}; run a new scan_start"
        )


def scan_filter(
    client: Ps4DebugClient,
    state: ScanState,
    compare: str,
    value: int | float | None,
    extra: int | float | None,
) -> FilterOutcome:
    if compare not in FILTER_COMPARES:
        raise ValueError(f"compare must be: {', '.join(FILTER_COMPARES)}")
    needs_value = compare in ("exact", "bigger_than", "smaller_than", "between", "increased_by", "decreased_by")
    if needs_value and value is None:
        raise ValueError(f"{compare} requires value")
    if compare == "between" and extra is None:
        raise ValueError("between requires value and extra")
    value = _normalize_float_bound(state.value_type, value)
    extra = _normalize_float_bound(state.value_type, extra)

    _check_process_identity(client, state)
    started = time.monotonic()
    fmt, size = VALUE_TYPES[state.value_type]
    addresses = sorted(state.values)
    new_values: dict[int, int | float] = {}
    unreadable = 0
    groups: dict[int, list[int]] = {}
    for address in addresses:
        block_start = address & ~(MAX_READ_CHUNK - 1)
        groups.setdefault(block_start, []).append(address)

    for block_start, group in groups.items():
        if len(group) >= 8:
            first_addr, last_end = group[0], group[-1] + size
            entry = map_for(state.maps, first_addr)
            if (
                entry is not None
                and entry.start <= first_addr
                and last_end <= entry.end
                and all(entry.start <= addr < entry.end for addr in group)
            ):
                read_start = max(block_start, entry.start)
                read_end = min(block_start + MAX_READ_CHUNK, entry.end)
                try:
                    data = client.read(state.pid, read_start, read_end - read_start)
                except Ps4DebugUnavailable:
                    raise
                except Ps4DebugError:
                    unreadable += len(group)
                    continue
                for address in group:
                    offset = address - read_start
                    if offset < 0 or offset + size > len(data):
                        unreadable += 1
                        continue
                    current = struct.unpack_from(fmt, data, offset)[0]
                    if not _finite(current):
                        continue
                    if _matches(compare, current, state.values[address], value, extra):
                        new_values[address] = current
                continue
        for address in group:
            try:
                data = client.read(state.pid, address, size)
            except Ps4DebugUnavailable:
                raise
            except Ps4DebugError:
                unreadable += 1
                continue
            if len(data) != size:
                unreadable += 1
                continue
            current = struct.unpack(fmt, data)[0]
            if not _finite(current):
                continue
            if _matches(compare, current, state.values[address], value, extra):
                new_values[address] = current

    return FilterOutcome(
        values=new_values,
        before=len(addresses),
        after=len(new_values),
        unreadable=unreadable,
        elapsed_s=round(time.monotonic() - started, 3),
    )
