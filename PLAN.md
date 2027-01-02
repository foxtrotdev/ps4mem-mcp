# ps4mem — plan and status

Specification: `docs/superpowers/specs/2026-12-29-ps4mem-mcp-design.md`
Plan: `docs/superpowers/plans/2026-12-29-ps4mem-mcp.md`

## Checklist

- [x] Repo skeleton + protocol client + fake server — `tests/test_protocol.py` 5 tests PASS
- [x] First-scan scanner — `tests/test_scanner.py` 14 tests PASS
- [x] Filters + MCP server + `write_memory` + `freeze_start`/`freeze_stop`/`freeze_list`
  (12 tools) — `tests/test_server.py` 11 tests PASS
- [x] README and PLAN.md — README and PLAN updated
- [x] `ps4mem` registration in OpenCode — launcher `bin/ps4mem-mcp`, `opencode mcp list` → `✓ ps4mem connected`
- [x] Live smoke on PS4 — after restart loaded `ps4debug-NG v1.3.5`; `tools["ps4mem"].status`
  → `ok:true, version:1.3, processes_count:63, active_app:null` (game not running),
  `processes`, `maps` (222 maps), `read_memory` (16 B) OK; full scan flow on a test
  process (4 KiB): `scan_start` (1 candidate), `scan_results`, `scan_filter unchanged`
  (1→1), `scan_close` OK. `ps4debug v1.1.19` and Python from uv/Homebrew gave a timeout
  (see lessons below); NG + Apple `/usr/bin/python3` works.
- [x] Scope extension (30.12.2026, at the user's request): `write_memory` in `protocol.py`,
  `server.py`, tests, README/spec; Vampire Survivors HP set to `100.0` (`float` at
  `0x2c42c6700`, read after write `0000c842` = 100.0).
- [x] Freeze (30.12.2026): `freeze_start`/`freeze_stop` — background thread in the MCP process,
  first-write verification, limit 8, interval 50..5000 ms, 5 consecutive errors stop it;
  test `test_freeze_start_writes_periodically_and_stop`; HP set and frozen at `5000`
  (live: `freeze_id=6bc7d062`, `interval_ms=200`, PID 75, `0x2c42c6700`; reads after
  start: `133.1` → game overwrote/clamped — then `5000.0`, `5000.0` — freeze restores it).
- [x] Freeze fix after incident: freeze now opens **one persistent connection**
  to ps4debug for its whole lifetime (instead of a new one every tick), so as not to flood
  the NG accept loop (250 ms, 8 slots). Test `test_freeze_start_writes_periodically_and_stop`
  also checks the connection limit (`connection_count <= 5`). 30 tests OK.
- [x] After PS4 restart (30.12.2026) `ps4debug-NG v1.3.5` loaded again; new run:
  PID 71 (`CUSA47783`), scan `float exact 133.1` in `ScriptingGetMem` → 39 candidates,
  HP = `0x2c4cd8700` (memory pattern consistent with the previous run). `write_memory`
  set `5000.0` (`verified:true`), `freeze_start` (`interval_ms:200`) →
  `freeze_id=eef0d9b5`; after 7.3 s: `writes=36, errors=0, running=true`, HP read = `5000.0`.
- [x] At the user's request (surviving the Reaper's 65 535 hit): stop `eef0d9b5`
  (`writes=10511, errors=0`), `write_memory` → `100000.0`, new freeze `c23bd4a3`
  (`interval_ms=100`); HP read = `100000`, after 1.8 s: `writes=15, errors=0, running=true`.
- [x] Extras after analysis (30.12.2026): `freeze_list`, active freeze limit 4 (stopped
  ones are not counted), `float exact` normalizes the value to float32 (test
  `test_float_exact_matches_float32_rounded_value`); tests for freeze_list/limit and connections.
- [x] Final mock verification — `python3 -m unittest discover -s tests -v` → 32 tests OK (exit code 0)
- [x] Final live verification — `opencode mcp list` → `✓ ps4mem connected`; smoke `status`/`processes`/`maps`/`read_memory` OK
- [x] Live HP scan in Vampire Survivors — Krochi (CUSA47783, PID 75), `float` scan
  in `ScriptingGetMem` (range 60–160: 43 867 candidates) → `decreased` 375 → 7;
  HP = `float` at `0x2c42c6700`: `83.1` → `69.6` (subsequent hits), bar ~50%,
  so Max Health ≈ `133.1` (100 × 1.331, 3 Health PowerUp levels). Address ephemeral
  (a new run/restart may change it); read via `read_memory type=float`.
- [x] Git: ordered history `0.2.0` → `0.3.0` → `0.4.0` → `0.5.0` on `main` (2026-12-30)

## 0.6.0 — 2027-01-02

- [x] Advisor plan review (Codex `gpt-6.3-astra`, dispatch `ctx_3ad25806b1aa`,
  `PASS_Z_UWAGAMI`): stop `write_many` at first error/mismatch without rollback, keep
  confirmed/uncertain items in one undo group, propagate `Unavailable`, make grouped undo
  resumable (skip old, restore new, block foreign), reject active-freeze range overlap,
  keep float tolerance, test ACK loss/Nth read failure, pattern overlaps/limits/tail reset.
- [x] Implemented `write_many` + grouped resumable `undo_last` + `find_pattern`
  (17 tools), extended `FakePs4Debug` hooks, updated README/CHANGELOG/pyproject/version.
- [x] Final review findings fixed: freeze entry retained while worker thread alive
  (`stopped: false` blocks overlap until worker exits), latest pre-write bytes read for every
  `write_many` item (used as undo `old_bytes` and result `before`, plus `expected_before`
  recheck), per-item undo current-bytes recheck (including initially already-restored
  items), per-restore `undo_restores` metric so partial undo failures resume without
  undercounting, direct write-error test, README test count/contract/freeze wording
  clarified.
- [x] `/usr/bin/python3 -m unittest discover -s tests -v` → 57 tests OK (exit code 0).

## Lessons from live verification

- `ps4debug v1.1.19` did not release the client slot after closing just the socket; `close()` in
  the client now sends an invalid command (`cmd=0`), which ends the handler and releases the slot
  (test `test_close_sends_invalid_command_to_release_server_slot`). The newer
  `ps4debug-NG v1.3.5` with better client management was also chosen.
- Python from `uv`/Homebrew (3.12–3.15) connected to PS4:744 but did not receive responses
  (timeout); Apple `/usr/bin/python3` (3.9) works reliably. That is why MCP starts via
  `bin/ps4mem-mcp` with `#!/usr/bin/python3`, not via `uv run python -m ...`.
- Game process auto-selection skips homebrew `SSTH...`/`ITEM...`; when the game is not running
  `status.active_app` is `null` (test `test_status_with_only_homebrew_has_no_active_app`).

## PS4 state

- PS4 Pro, firmware 11.00, address via `PS4MEM_HOST` (placeholder in code: `192.168.1.50`); GoldHEN BinLoader 9090.
- `ps4debug_v1.1.19.bin` downloaded locally to `~/.local/state/ps4mem/payloads/` and loaded
  29.12.2026; port 744 responded, protocol version `1.3`.
- Better payload chosen: **`ps4debug-NG v1.3.5`** (`ps4debug-ng_v1.3.5_release_2026-12-19.bin`,
  3 178 096 B, SHA-256 `e86090e5457e469b665b6e699a5938f5f304f81552b2551ebc64322139355b53`),
  downloaded to `~/.local/state/ps4mem/payloads/`; wire-compatible, FW 11.00, better client
  management (SO_KEEPALIVE, EOF/errno detection, non-blocking 64 KiB loop, session cleanup).
  To load after a PS4 restart instead of the old `ps4debug`.
- After a PS4 restart the payload must be loaded again; do not test port 9090 with an empty connection.
- Bug found (29.12.2026): `ps4debug` holds a client slot until the handler exits; closing
  just the socket did not release the slot, and after a few connections port 744 stopped responding.
  Fix in `ps4mem_mcp/protocol.py` (`close()` → `cmd=0`), test
  `test_close_sends_invalid_command_to_release_server_slot`.

## Lessons learned — rock solid only (confirmed)

**Mock tests (40 OK):** persistent main client (`test_main_tools_reuse_one_connection`),
circuit breaker (`test_circuit_breaker_opens_after_three_failures`), `expected_before`
with float/double tolerance via `math.isclose` (`rel_tol=1e-5`, `abs_tol=1e-6`;
`test_write_memory_float_and_hex_verified`), freeze
(limit 4, own connection, `ttl_s`, `expected_before`, `freeze_list`/`freeze_stop`),
`read_many` (max 64 / 65 536 B), `undo_last`, rate limit, `diagnostics`.

**Live (30.12.2026, PID 85, `CUSA47783`):** `ps4debug-NG v1.3.5` responds on 744
(protocol 1.3); Apple `/usr/bin/python3` works, `uv`/Homebrew times out on 744.
Read: HP `1 000 000`, Max Health `1 000 000`, Recovery `0.5`; HP freeze
`57f899e1` `running:true`, `writes:121`, `errors:0`; `diagnostics`: 1 connection attempt,
0 errors, 0 breaker trips, 0 rate_limited. Addresses: HP `0x2c431a700`, stat block
`0x2d23fd910`, Recovery `0x2d23fd890` (ephemeral between runs).

**Incident facts (without cause):** EOF on 744 after hundreds of fast connections (returned
after PS4 restart + NG); stat blocks changed addresses/values between reads;
after writes to old addresses a crash and "white" enemies were observed; at `HP = 0` the game did not
take damage.

## Hypotheses (unverified — DO NOT record as lessons)

- connection flood as the sole cause of the 744 lockup (possible resource exhaustion/NG bug),
- writes to freed blocks as the sole cause of the crash/white enemies,
- "HP = 0 always grants invulnerability" (observation from this version, unconfirmed code).

## Safety rules (procedure)

- Do not loop hundreds of MCP calls; use `read_many`/a scan on one connection.
- `expected_before` + comparison with the panel before writing; stop on garbage.
- Do not freeze stats; check new addresses after a restart.
- Game limits: Might ≤ ~10, Recovery ≥ ~0.1, no extreme Area/Curse.
- Freeze only confirmed, stable objects (max 4, always with `freeze_stop`).

## Version

- `0.3.0` (2026-12-30): one persistent main client + circuit breaker (3 errors /
  60 s) + `expected_before` and `writable` map validation for write/freeze.
- `0.4.0` (2026-12-30):
  - `diagnostics` (counters, limits, breaker, active freezes, recent errors),
  - tool rate limit (120 / 10 s, env `PS4MEM_RATE_LIMIT`, `PS4MEM_RATE_WINDOW`),
  - `read_many` (max 64 items, total max 65536 B, one connection),
  - `undo_last` (history max 50 writes, verification of process/map/no freeze/current bytes),
  - `ttl_s` in `freeze_start` + `stop_reason`/`remaining_s` in `freeze_list`.
  New tests: `test_read_many_multiple_items_single_connection`,
  `test_write_undo_last_restores_previous_value`,
  `test_diagnostics_reports_counters_limits_and_errors`,
  `test_rate_limit_blocks_tool_storm`,
  `test_freeze_expected_before_mismatch_does_not_start`,
  `test_freeze_ttl_auto_stops`; **40 tests OK** in total.
- `0.5.0` (2026-12-30): repository translated to English (README, docs, MCP tool
  descriptions, error messages, docstrings, tests); error prefix changed to
  `ps4mem error: ...`; no protocol or functional changes.
- Tools (15): `status`, `processes`, `maps`, `read_memory`, `read_many`,
  `write_memory`, `undo_last`, `diagnostics`, `freeze_start`, `freeze_stop`,
  `freeze_list`, `scan_start`, `scan_filter`, `scan_results`, `scan_close`.
