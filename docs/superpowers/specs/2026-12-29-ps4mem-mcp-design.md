# ps4mem — PS4 memory scanning MCP (ps4debug)

## Goal

A local `ps4mem` MCP server that lets an agent connect to a jailbroken PS4
with the `ps4debug` payload and **read and scan game process memory** — in
particular find the player's current HP in Vampire Survivors: a first scan for a known
value (e.g. `120`), after damage a `decreased` filter, address preview and memory read.

Target console: PS4 Pro, firmware 11.00, GoldHEN with BinLoader 9090, IP
`192.168.1.50` (placeholder, configurable via `PS4MEM_HOST`). The server runs on the user's Mac.

## Scope and boundaries

**In scope (v1 + `write_memory` extension from 30.12.2026):**
- `status`, `processes`, `maps`, `read_memory`, `write_memory`,
  `freeze_start`, `freeze_stop`, `freeze_list`, `scan_start`, `scan_filter`, `scan_results`, `scan_close`;
- scanning numeric values (`u8..u64`, `i8..i64`, `float`, `double`)
  on the Mac side via `CMD_PROC_READ`;
- first scan: `exact`, `bigger_than`, `smaller_than`, `between`;
- subsequent scans: `exact`, `bigger_than`, `smaller_than`, `between`,
  `increased`, `decreased`, `changed`, `unchanged`,
  `increased_by`, `decreased_by`;
- memory filter: `writable` (default), `readable`, `all`, optionally
  an address range and module/region name;
- unit tests on a fake TCP `ps4debug` server, without a console.

**Out of scope for v1:**
- breakpoints, watchpoints, debugger, RPC, freeze persistence across MCP restart (freeze
  runs in a thread of the MCP process), bulk writes outside `write_memory`/`freeze_start`; process
  management (attach/kill) and debugging are not part of MCP;
- automatically sending the payload to port 9090 and any connection to BinLoader
  (MCP does not touch port 9090; the user loads `ps4debug` via GoldHEN/PS4Upload);
- scanning byte patterns, strings and `unknown_initial_value` (candidate state too
  large; later as a separate mode);
- scan state persistence across MCP process restarts, multiple concurrent scans;
- GUI and Windows support (MCP runs on a Mac; tools are portable).

## Considered approaches

1. **Chosen: separate `ps4mem-mcp`, Python stdlib, direct ps4debug protocol client
   + own client-side scanner.** Zero runtime dependencies (`ps4remote` pattern),
   full control over candidate limits, scan scope and MCP response format.
   Cost: ~150 lines of protocol and ~200 lines of scanner.
2. Rejected: extending the existing `ps4remote` — mixes Minecraft with a tool
   for arbitrary games and requires reloading a large MCP.
3. Rejected: a wrapper around `PS4CheaterNeo` — Windows/.NET, GUI/state control,
   Wine dependency on Mac.
4. Checked ready-made libraries: `ps4-goldhen-mcp` has byte reading and searching,
   but no value scan session (exact → decreased) and is heavy
   (Windows, capture card, agent, 46 tools); `PyPS4debug` (0BSD) has a scanner,
   but requires Python 3.13 and `construct`/`pydantic`, and its builder has bugs
   (e.g. `between` sets the wrong comparison type). That is why an own minimal
   client on the documented protocol is simpler and more reliable.

## Architecture

New repo: `~/ps4mem-mcp`, flat Python package (like in `ps4remote`):

```
ps4mem-mcp/
  pyproject.toml          # name ps4mem-mcp, dependencies = [], Python >= 3.9
  README.md               # requirements, configuration, tools, VS flow
  ps4mem_mcp/
    __init__.py
    protocol.py           # ps4debug TCP client (read-only)
    scanner.py            # value scanning, candidate state, filters
    server.py             # MCP stdio JSON-RPC 2.0 (stdlib, like ps4remote)
  tests/
    fake_ps4debug.py      # TCP mock with synthetic process memory
    test_protocol.py
    test_scanner.py
    test_server.py
```

### ps4debug protocol (only needed commands)

TCP `PS4MEM_HOST:PS4MEM_PORT` (default placeholder `192.168.1.50:744`; set `PS4MEM_HOST`). `PS4MEM_TIMEOUT`
(default 10 s) limits a **single ps4debug request** (connect/send/recv), not
the whole tool call: `scan_start`/`scan_filter` can block for many
minutes (full memory scan through 64 KiB blocks) and return `elapsed_s`; there is no
separate whole-call timeout or progress in v1 (narrow
`range`/`module`/`scope` to go faster). Request packet: `<III` —
`magic=0xFFAABBCC`, `cmd`, `datalen`, then the body. Everything little-endian.
Responses: status `u32` (`CMD_SUCCESS=0x80000000`, errors `0xF...`) where
the server sends it, then data.

| Command | ID | Request | Response |
|---|---|---|---|
| `CMD_VERSION` | `0xBD000001` | none | `u32 len` + `len` bytes of text (no status) |
| `CMD_PROC_LIST` | `0xBDAA0001` | none | status, `u32 n`, `n × 36 B`: `name[32]` + `u32 pid` |
| `CMD_PROC_INFO` | `0xBDAA000A` | `u32 pid` | status + `188 B`: `pid u32`, `name[40]`, `path[64]`, `title_id[16]`, `content_id[64]` (NUL strings) |
| `CMD_PROC_MAPS` | `0xBDAA0004` | `u32 pid` | status, `u32 n`, `n × 58 B`: `name[32]`, `start u64`, `end u64`, `offset u64`, `prot u16` |
| `CMD_PROC_READ` | `0xBDAA0002` | `u32 pid`, `u64 addr`, `u32 len` (`<IQI`) | status + `len` bytes |

- `prot`: `READ=1`, `WRITE=2`, `EXEC=4`.
- Reads split into blocks ≤ 64 KiB (`0x10000`). Single block error
  during a scan: skip the block, add to `skipped_bytes`; the scan succeeds
  if at least one byte was read (`bytes_scanned > 0`). If no bytes were read
  or the connection/status fails → MCP error and no change to the active
  scan state. `skipped_bytes` is in the `scan_start` response.
- Commands: read + `CMD_PROC_WRITE` (`0xBDAA0003`) used only by explicit
  `write_memory`; no `PROTECT`, debugger, kernel or payload.
  Write protocol: readiness status → data → verification status (NG checks readback).
- Connection opened for the duration of the tool call (short sessions), without a
  shared socket between parallel calls. On close the client
  sends an invalid command (`cmd=0`) so the ps4debug handler exits and
  releases the client slot (`SERVER_MAXCLIENTS=8`); otherwise subsequent connections
  hang until payload restart (regression:
  `test_close_sends_invalid_command_to_release_server_slot`).

### Process resolution

The `process` parameter can be an `int` (pid) or a string matched against `name`
or `title_id` (exact or substring, case-insensitive).
Without `process`: select the only process whose `title_id` looks like a game
(`^[A-Z]{4}\d{5}$`, not `NPXS...`). If there are multiple candidates (e.g. homebrew
`SSTH...`/`ITEM...` running alongside the game), narrow to retail prefixes
(`CUSA`, `PCAS`, `PCSA`, `PCSB`, `PCSF`, `PCSG`, `PCSH`, `PCSE`, `PCSD`,
`PLAS`, `PLJM`, `PLKS`); with 0 or >1 candidates return an error with the list.
`PS4MEM_TITLE_ID` can force a specific title ID (e.g. `CUSA47783`).

### Scanner

- Types and sizes: `u8/i8` 1, `u16/i16` 2, `u32/i32` 4, `u64/i64` 8,
  `float` 4, `double` 8; little-endian `struct`.
- Map scope: default `writable` = maps with `READ|WRITE`; optionally
  `readable` (`READ`) or `all`; `module` filter (map name substring,
  case-insensitive) and/or `range_start`/`range_end` (hex string or int).
- First scan reads selected maps in blocks ≤ 64 KiB, checks alignment
  to the type size (default `aligned=true`; `false` → step 1) and compares
  values: `exact`, `bigger_than`, `smaller_than`, `between` (bounds
  exclusive, `value` < x < `extra`). `NaN`/`Inf` values are skipped.
- Scan state: `scan_id`, `pid`, `process_name`/`title_id`, value type,
  `addr -> previous_value` dictionary (candidates only), map info for describing
  results, timestamps. One active scan in the MCP process; a successful
  `scan_start` replaces the previous one, a failed one does not break the previous.
- `scan_filter` reads only candidate addresses and compares with `previous_value`:
  `exact`, `bigger_than`, `smaller_than`, `between`, `increased`, `decreased`,
  `changed`, `unchanged`, `increased_by` (`diff == value`), `decreased_by`
  (`diff == value`). First it checks that the PID still exists and has the same
  `name`/`title_id`; after a game restart or process change it returns an error and invalidates
  the active scan. The filter builds a new dictionary and replaces state atomically — a connection/status
  error during it leaves the previous state unchanged. After the filter
  the state contains only surviving candidates (their current values become
  `previous_value`). `scan_results` does not connect to the console (returns the saved state).
- Candidate reads: sort addresses; group into 64 KiB blocks; if a block has
  enough candidates (threshold ≥ 8), read the block once (trimmed to
  the map range), otherwise read individual addresses. Address read error →
  candidate dropped with `unreadable` in the summary.
- Candidate limit: `PS4MEM_MAX_CANDIDATES` (default 250 000). Exceeding
  → error with the number found and a hint to narrow the range/type; the scan
  is not saved as active.
- Tool limits (exceeding = error `-32602`, not silent truncation):
  `read_memory` max 65 536 B, `scan_results` max 200 items per page,
  `maps` max 500 items. In `read_memory` the `hex` field is a preview of max 256 B
  (`truncated: true` when `length > 256`), and `value` decodes the first bytes.
- JSON values: integer types ≤ 32 bits and `float`/`double` as numbers
  (finite; `NaN`/`Inf` skipped), `u64`/`i64` as **decimal strings**
  (without precision loss > 2^53). `value`/`extra` arguments for integer types
  accept an integer number or a decimal/hex string (`"0x..."`).

### MCP tools

Server name `ps4mem`, `snake_case` tools, no prefix. Addresses in JSON
always as hex strings (`"0x..."`), values per rules above; responses
contain only needed fields (no raw packets). MCP processes requests
sequentially (stdin loop) with an additional scan-state lock; parallel calls
do not partially mutate state.

- `status()` → `{ok, host, port, version, firmware?, processes_count, active_app?}`;
  `active_app` = `{pid, name, title_id}` of the selected game process, if any.
  When the console/ps4debug is unreachable, `status` returns a **normal result**
  `{ok:false, host, port, error, hint}` (not `isError`), so availability can be safely
  probed; other tools then return `isError: true`.
- `processes(filter?)` → `{items:[{pid, name, title_id?}]}`.
- `maps(process?, scope?="writable", module?, limit?=100)` →
  `{total, items:[{start, end, size, name, prot:{read,write,exec}, offset}]}`.
- `read_memory(process?, address, length=16, type?="hex")` →
  `{address, length, hex, truncated, value?}`; `type` ∈
  `hex|u8|i8|u16|i16|u32|i32|u64|i64|float|double`; `hex` is a preview of max 256 B,
  and for a numeric type `value` decodes the first value.
- `write_memory(process?, address, type, value)` → `{process, address, type, length,
  written_hex, before, after, verified}`; `type` ∈ `hex|u8..i64|float|double`;
  `value` number/string (for `hex` a hex string), max 4096 B; read before/after and
  `verified` = read after write equals the sent bytes. No freeze.
- `freeze_start(process?, address, type, value, interval_ms?=200)` → `{freeze_id, active,
  process, address, type, value, interval_ms, before, after, verified}`; the first write
  is verified by a read, then a background thread every `interval_ms` (50..5000) checks
  process identity (every 5 ticks) and writes the value; 5 consecutive errors or a process
  change stop the freeze; **one persistent connection for the whole freeze** (not a new one every tick);
  limit **4** active (stopped ones do not count toward the limit; each active one occupies a ps4debug slot).
  `freeze_stop(freeze_id)` → `{ok, freeze_id, stopped, writes, errors, last_error}`;
  `freeze_list()` → `{active, items:[{freeze_id, running, process, address, type, value,
  interval_ms, writes, errors, last_error, started_s}]}`. Freeze does not survive an MCP process
  restart. For `float`/`double` types the scan input value is normalized to the
  `float32`/`float64` representation so that `exact 133.1` matches `float32 133.1`.
- `scan_start(process?, value_type, compare, value?, extra?, scope?="writable",
  module?, range_start?, range_end?, aligned?=true)` →
  `{scan_id, candidates, bytes_scanned, skipped_bytes, maps_scanned, elapsed_s, sample:[{address,value,map}]}`.
  `compare` ∈ `exact|bigger_than|smaller_than|between`.
- `scan_filter(scan_id, compare, value?, extra?)` →
  `{scan_id, before, after, unreadable, elapsed_s, sample:[...]}`.
  `compare` as above plus `increased|decreased|changed|unchanged|increased_by|decreased_by`.
- `scan_results(scan_id, offset?=0, limit?=50)` →
  `{scan_id, total, offset, limit, items:[{address,value,map}]}`.
- `scan_close(scan_id)` → `{ok:true}` (idempotent for the active id).

Argument validation in `ps4remote` style: unknown fields and missing ones → result
`isError: true` with `MCP error -32602: ...`; connection/ps4debug errors → readable
error text without secrets. `initialize` returns instructions: start with `status`,
use read-only, do not test port 9090.

### Configuration and registration

- `PS4MEM_HOST` (default placeholder `192.168.1.50`; set the PS4 address), `PS4MEM_PORT` (744),
  `PS4MEM_TIMEOUT` (10), `PS4MEM_MAX_CANDIDATES` (250000),
  `PS4MEM_TITLE_ID` (optional).
- Registration: `opencode mcp add ps4mem --global -- ~/.local/bin/uv run
  --directory /path/to/ps4mem-mcp python -m ps4mem_mcp.server`.
- README describes the required manual loading of `ps4debug_v1.1.19.bin` via
  GoldHEN BinLoader 9090 (e.g. the existing PS4Upload/`payload/send`) and
  the ban on probing 9090.

## Tests and verification

- `python3 -m unittest discover -s tests -v` (stdlib, no network/PS4):
  - fake `ps4debug` over TCP: version, process list/info, maps, reading
    split into blocks, status error and broken connection;
  - scan: exact/bigger/smaller/between for int/float/double, aligned on/off,
    `writable`/`readable`/`all` filter, `module`, address range, skipping
    NaN/Inf, candidate limit;
  - filter: decreased/increased/changed/unchanged/by/between/exact, updating
    previous only for survivors, unreadable addresses;
  - MCP stdio: `initialize`, `tools/list`, `tools/call` for each tool,
    invalid argument validation (`isError`), bad `scan_id`.
- Live smoke (requires PS4 on and ps4debug loaded): registration,
  `opencode mcp list`, `status`, `processes`; optionally an HP scan in the game.
  No console = mock tests pass, live marked as unverified.

## Completion criterion

The server passes all mock tests and, after loading ps4debug on the PS4,
responds to `status`, lists processes/maps, and in Vampire Survivors lets you
find HP candidates via `scan_start` + `scan_filter` and read their addresses
via `scan_results`/`read_memory` without any write operations on the console.
