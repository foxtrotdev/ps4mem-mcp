# ps4mem — PS4 memory MCP via ps4debug

Local MCP server (stdio), e.g. for OpenCode. It connects to a jailbroken PS4 via
`ps4debug` (port 744) and lets you:

- read process maps and memory,
- scan numeric values (`exact` → `decreased`, etc.) and byte patterns (`find_pattern`),
- explicitly write values via `write_memory` / `write_many` (with before/after reads, verification and batch undo),
- freeze values for the lifetime of the MCP process (`freeze_start`/`freeze_stop`).

The server was built with Vampire Survivors in mind; the tools work on PS4
processes exposed by `ps4debug`. It does not use attach or a debugger. Intended
for local single-player use. Freeze lives only with the MCP process — after a
restart you need to turn freezing on again.

## Requirements

- **Python >= 3.9** — the project has no runtime dependencies. `uv` is optional.
- **Jailbroken PS4 with GoldHEN** and the `ps4debug` payload loaded, or the newer
  `ps4debug-NG` (port 744). `ps4debug-NG v1.3.5` is recommended; it supports
  e.g. firmware 11.00 and has better client management. GoldHEN
  `ps4debug v1.1.19` is also compatible.
- The payload is loaded via **GoldHEN BinLoader (port 9090)**. After a PS4
  restart it must be loaded again.

> **Do not test port 9090 with an empty connection** (`nc -z`, port scanner).
> BinLoader may treat such a connection as a payload and stop working. MCP
> connects only to the ps4debug port (744 by default).

### Payloads

Payloads are not included in the repo. Download `ps4debug-NG v1.3.5` from
[ps4debug-NG project releases](https://github.com/Pharaoh2k/ps4debug-NG/releases)
and keep the files outside the repo, e.g. in `~/.local/state/ps4mem/payloads/`. Check the
size and SHA-256:

- `ps4debug-ng_v1.3.5_release_2026-12-19.bin` — 3 178 096 B, SHA-256
  `e86090e5457e469b665b6e699a5938f5f304f81552b2551ebc64322139355b53` (recommended)
- `ps4debug_v1.1.19.bin` — 84 936 B, SHA-256
  `8af40c2412768bb2cd64c46b9913ee2f7ff2f076c98f6a2f5c7c0534aee15b2e` (fallback)

## Configuration

| Variable | Default | Description |
|---|---|---|
| `PS4MEM_HOST` | `192.168.1.50` | PS4 IP (placeholder — set your console's address) |
| `PS4MEM_PORT` | `744` | ps4debug port |
| `PS4MEM_TIMEOUT` | `10` | timeout for a single ps4debug network operation (connect/send/recv), not the whole scan |
| `PS4MEM_MAX_CANDIDATES` | `250000` | max number of candidates in the first scan |
| `PS4MEM_TITLE_ID` | — | optional game title ID (e.g. `CUSA47783`) when auto-selection is ambiguous |
| `PS4MEM_RATE_LIMIT` | `120` | max number of tool calls in the window (`diagnostics` is not counted) |
| `PS4MEM_RATE_WINDOW` | `10` | rate limit window length in seconds |

`scan_start` and `scan_filter` can take many seconds or minutes — a full scan reads
maps in 64 KiB blocks. Narrow `scope`, `module`, `range_start`/`range_end` if the
scan is too slow.

## Registration in OpenCode

Replace `192.168.1.50` with your PS4's address and `/path/to/ps4mem-mcp` with the
path to this repo:

```sh
opencode mcp add ps4mem --global --env PS4MEM_HOST=192.168.1.50 -- /path/to/ps4mem-mcp/bin/ps4mem-mcp
opencode mcp list
```

The example above is for a POSIX shell (macOS/Linux). The file `bin/ps4mem-mcp`
has the executable bit in the repo; if it is missing, use `chmod +x`.

You can also add an entry manually in `~/.config/opencode/opencode.json`
(V2: `mcp.servers`):

```jsonc
{
  "mcp": {
    "servers": {
      "ps4mem": {
        "type": "local",
        "command": ["/path/to/ps4mem-mcp/bin/ps4mem-mcp"],
        "environment": {
          "PS4MEM_HOST": "192.168.1.50"
        }
      }
    }
  }
}
```

The `bin/ps4mem-mcp` launcher has the shebang `#!/usr/bin/python3` (Apple Python 3.9 on macOS).
The code is compatible with Python >= 3.9. On macOS, Python from Homebrew/uv did not
receive responses from port 744 in tests, so the launcher intentionally uses `/usr/bin/python3`.
On Linux without `/usr/bin/python3`, run `python3 -m ps4mem_mcp.server` from the repo
directory or fix the shebang.

### First check

1. Run `status`. Expect `ok: true` and the ps4debug version; `active_app` indicates the
   game if it is running and the game process could be selected unambiguously.
2. If you get `ok: false` or a connection error, check `PS4MEM_HOST`, the PS4 state,
   the loaded payload and port `744`. Do not test port `9090` with an empty connection.
3. `processes` shows processes, and `maps` — the memory maps of the selected process.

## Tools (17)

Addresses in JSON are `"0x..."` strings. In results, `u64`/`i64` are decimal strings
(without precision loss), and the remaining types are numbers. Exception: `NaN`/`Inf` for
`float`/`double` are returned as strings. In the arguments of `write_memory` and `freeze_start`,
integer types (`u8`..`i64`) accept a number or a string (decimal or `0x...`);
`float`/`double` require a number. `expected_before` uses the same format as
`value` (for `float`/`double` comparison via `math.isclose`: `rel_tol=1e-5`,
`abs_tol=1e-6`).

Exceeding argument limits returns `isError: true` with the message
`MCP error -32602`. Connection errors to PS4/ps4debug and the rate limit return an
error with the prefix `ps4mem error: ...`. Exception: in `read_many`, a single address
error comes back as an `{address, error}` element in `items`, without `isError` — check
the results.

### Reading and scanning

| Tool | Description |
|---|---|
| `status` | Host/port, ps4debug version, process count and active game (`active_app`). When the console is unreachable, it returns a normal result `{ok:false, error, hint}` (not `isError`). |
| `processes` | List of `{pid, name, title_id?}`; optional text filter `filter`. |
| `maps` | Process maps: `process?`, `scope` = `writable`/`readable`/`all`, `module?`, `limit?` ≤ 500 (default 100). Default scope is `writable`. |
| `read_memory` | Read `address`, `length` 1..65536 B (default 16; minimum is the selected type's size), `type` = `hex`/`u8`..`i64`/`float`/`double`. For `hex`, the preview is max 256 B (`truncated`). |
| `read_many` | Read many addresses on one connection: `items` (max 64), each `{address, length?, type?}`, total max 65 536 B. Replaces a loop of `read_memory`. |
| `find_pattern` | One-shot read-only byte pattern search (max 256 B). `pattern` is hex with optional spaces/`0x` and `??` wildcard for one byte (must contain a fixed byte). Optional `process`, `scope` (default `writable`), `module`, `range_start`, `range_end`, `limit` 1..200 (default 50). Returns matching `{address, map}` items, `truncated` (when more than `limit` hits exist), `bytes_scanned`, `skipped_bytes`, `maps_scanned`, `elapsed_s`. |
| `scan_start` | First scan. Required: `value_type`, `compare` ∈ `exact`/`bigger_than`/`smaller_than`/`between` and `value` (for `between` also `extra`). Optional: `process`, `scope`, `module`, `range_start`, `range_end`, `aligned` (default `true`). Returns `scan_id`, candidate count, `bytes_scanned`, `skipped_bytes`, `elapsed_s` and a sample of 20 results. |
| `scan_filter` | Candidate filter. Required: `scan_id`, `compare` ∈ `exact`/`bigger_than`/`smaller_than`/`between`/`increased`/`decreased`/`changed`/`unchanged`/`increased_by`/`decreased_by` (and `value`/`extra` depending on the comparison). Checks the same PID/`title_id`; an error leaves the previous state, and a process change invalidates the scan. |
| `scan_results` | Page of results (`scan_id`, `offset?`, `limit?` ≤ 200) without connecting to the console. |
| `scan_close` | Closes the active scan. |

### Writing, freeze and diagnostics

| Tool | Description |
|---|---|
| `write_memory` | Write `address`, `type`, `value` (max 4096 B): integer types accept a number or string, `float`/`double` a number, `hex` — a hex string. Reads `before`/`after` and returns `verified` (whether the read after the write matches). Optional `expected_before` aborts the write when the current value does not match. Requires a `writable` map; it checks the map and returns an error if the address is not writable (`maps` shows writable maps by default). |
| `write_many` | Write multiple items on one connection: `items` 1..64, each `{address, type, value, expected_before?}` (same types/limits as `write_memory`, total max 65 536 B). Overlapping ranges and active-freeze ranges are rejected. Preflight checks all writable maps and all `expected_before` guards before any write. Immediately before each write the current bytes are re-read (and that item's `expected_before` guard rechecked), and those latest bytes become the result `before` and the undo `old_bytes`. Writes are applied sequentially with immediate readback. A readback mismatch/read error stops the batch and marks the current/unattempted items `status: "mismatch"`/`"readback_error"`/`"skipped"`; validation, transport or write errors return `isError` (the confirmed prefix is still recorded in one batch undo entry). Confirmed/uncertain writes share one batch undo entry. Returns per-item `before`/`after`/`verified`/`status`, `attempted`, `all_verified`, `stopped`. |
| `undo_last` | Reverts the last write or the last `write_many` batch from history (max 50 entries) if the process matches, the map is `writable`, no active freeze overlaps the target range and the current bytes equal the written ones. A batch `undo_last` stops on foreign values and rechecks every item (including already-restored ones) immediately before restoring it, skips items still at their original value and can be resumed after a partial restore failure; returns `batch: true`, per-item statuses and `remaining`. |
| `freeze_start` | `address`, `type`, `value`, optionally `process`, `expected_before`, `interval_ms` 50..5000 (default 200) and `ttl_s` (optional auto-stop after seconds; omit to run without a limit). Verifies the first write and starts a thread overwriting the value on one persistent connection; returns `freeze_id`. Limit 4 active freezes (each occupies a ps4debug slot). |
| `freeze_stop` | `freeze_id` — requests stop and returns `stopped`, `stop_reason`, `writes`, `errors`, `last_error`. If `stopped: false` (worker still busy, e.g. blocked on a write), the entry stays tracked and keeps blocking overlapping `write_many`/`undo_last` ranges while the worker thread is alive; that block ends as soon as the thread exits, even without another `freeze_stop` (a later `freeze_stop` removes the entry). |
| `freeze_list` | List of freezes in the MCP process (`active`, `items` with `running`, `ttl_s`, `remaining_s`, `stop_reason`, `writes`, `errors`, `last_error`, `started_s`). |
| `diagnostics` | Monitoring without connecting to the PS4: call/error counters, connection and breaker state, tool limits, active freezes, undo entry count and recent errors. |

One active scan per MCP process; a successful `scan_start` replaces the previous one. Scan
state lives only in MCP process memory — after a restart you need to scan again.

## Example: HP in Vampire Survivors

1. Load the payload on the PS4 via GoldHEN BinLoader (9090).
2. Call `status` → `ok: true`, `active_app` indicates the game. If there are several
   processes, pass `process` (PID, name or `title_id`).
3. Start a run and check the character's initial HP (e.g. 100 or 120).
4. `scan_start` e.g. `{ "value_type": "float", "compare": "exact", "value": 120 }`.
   If there are no results, try `double` or `u32`.
5. Take damage, pause the game and narrow the scan:
   `scan_filter` `{ "scan_id": "...", "compare": "decreased" }`. Repeat until
   a few addresses remain.
6. `scan_results` shows addresses and values. `read_memory` checks neighboring fields
   (e.g. `maxHp`).
7. Write via `write_memory`: pass the current `process`, `address`, `type`, `value`
   and `expected_before` from the read. Check `before`, `after` and `verified`; if the
   result is not confirmed, do not assume the write succeeded. `undo_last` can
   revert the last verified write if the undo conditions are met.
8. `freeze_start` with the same address, type and value (e.g. `interval_ms: 200`)
   returns `freeze_id`; `freeze_stop` ends the freeze. Freeze does not survive a restart
   of the MCP process.

Example write request (PID and address are ephemeral — use values from the current run):

```json
{
  "process": 75,
  "address": "0x2c42c6700",
  "type": "float",
  "value": 5000,
  "expected_before": 100
}
```

## Safety and limitations

- **Persistent client** for regular tools and a separate connection for each freeze
  (max 4). The shared client's circuit breaker blocks connection attempts after 3 errors
  for 60 s. Freezes have separate connections and stop after 5 consecutive errors.
- **`expected_before` and the `writable` map** protect writes from accidentally hitting
  another value or map. Writes and freeze modify process memory — they can corrupt
  the game or progress if you hit the wrong address. Use `expected_before` and check
  `verified`.
- **Rate limit** defaults to 120 calls per 10 s; `read_many` replaces a loop of
  `read_memory`, and `ttl_s` lets you limit the freeze duration.
- **Do not make hundreds of tool calls in a loop.** Safety guards limit the effects
  but they do not replace good judgment.
- **Do not freeze stat fields** — in live tests the stat block changed address after
  level-up; freeze only confirmed, stable objects (e.g. HP).
- **Addresses are ephemeral** between runs and game restarts. Before writing, compare values
  with the game panel; stop on garbage (e.g. `-9e36`).
- **Do not test port 9090 with an empty connection** — see the "Requirements" section.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The tests use a fake TCP `ps4debug` server (`tests/fake_ps4debug.py`), do not connect
to the console and do not require a PS4. They cover the protocol, scanner, filters, write,
`write_many`, `find_pattern`, freeze, `read_many`, `undo_last` (single and batch), rate
limit and `diagnostics` — 57 tests in total.

Changelog: [CHANGELOG.md](CHANGELOG.md).
