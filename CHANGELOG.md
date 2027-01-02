# Changelog

## 0.6.0 — 2027-01-02

- **`write_many`** — writes up to 64 items (max 65 536 B total) over one connection with
  per-item `expected_before`, writable-map preflight, readback verification and one
  batch undo entry. Preflight never writes when a guard/map check fails; the batch stops
  at the first mismatch/readback error, keeps confirmed/uncertain items in the undo group
  and marks unattempted items `skipped`. Active-freeze overlap is rejected.
  Tests: `test_write_many_preflight_guards_and_grouped_undo`,
  `test_write_many_limits_and_split_65_items`,
  `test_write_many_stops_on_ack_loss_and_grouped_undo_restores_both`,
  `test_write_many_readback_error_and_resumable_undo`,
  `test_write_many_mismatch_stops_and_foreign_value_blocks_undo`,
  `test_write_many_and_undo_reject_active_freeze_overlap`.
- **`undo_last` batch support** — one entry for a whole `write_many`; restores only items
  whose bytes equal the written value, skips already-restored items after a partial
  failure, refuses foreign values, and checks active-freeze range overlap.
- **`find_pattern`** — one-shot read-only byte pattern search (max 256 B, `??` wildcard,
  optional spaces/`0x`) with chunk-overlap tail, gap/map-change tail reset, exact
  `limit`/`limit+1` truncation and no double-counted `bytes_scanned`.
  Tests: `test_parse_pattern_hex_and_wildcards`,
  `test_find_pattern_overlaps_limit_and_wildcard`,
  `test_find_pattern_chunk_boundary_and_tail_reset`, `test_find_pattern_tool`.
- **Race hardening after final review** — `freeze_stop` keeps the freeze entry tracked while
  its worker thread is still alive (`stopped: false`) so overlapping `write_many`/`undo_last`
  ranges stay blocked while the worker thread is alive (the block ends when it exits);
  `write_many` reads current bytes immediately before every write and uses them as the undo
  `old_bytes`/result `before` (and rechecks each `expected_before` there); batch `undo_last`
  rechecks every item's current bytes immediately before restoring it (including items
  initially marked already-restored) and records `undo_restores` after each verified restore
  so partial failures are not undercounted after resume. Tests:
  `test_freeze_stop_keeps_entry_until_delayed_worker_exits`,
  `test_write_many_rechecks_expected_before_before_each_write`,
  `test_write_many_undo_restores_latest_value_read_before_write`,
  `test_write_many_write_error_stops_and_undo_restores_prefix`,
  `test_undo_batch_rechecks_current_before_each_restore`,
  `test_undo_batch_rechecks_initially_already_restored_items`,
  `test_undo_batch_counts_only_actual_restores` (plus `undo_restores` delta assertion in
  `test_write_many_readback_error_and_resumable_undo`).
- `FakePs4Debug` test hooks: lost write ACK, failed Nth/targeted write, read errors after
  write, write override/mutation for mismatch and race simulation, delayed write.
- Tool count 17; diagnostics limits include `write_many_max_items`,
  `write_many_max_total_bytes`, `pattern_max_bytes`. Version `0.6.0` in `__init__.py` and
  `pyproject.toml`.
- **57 `unittest` tests** total, all passing.

## 0.5.0 — 2026-12-30

- Translated the repository to English: README, project documentation, MCP tool
  descriptions, error messages, docstrings and test comments/expectations. No protocol
  or functional behavior changes beyond message language.
- Error prefix changed from localized text to `ps4mem error: ...`; validation errors
  still use `MCP error -32602: ...`.
- Kept the existing 40-test `unittest` suite green.

## 0.4.0 — 2026-12-30

- **`diagnostics`** — monitoring without connecting to the PS4: `tool_calls`/`tool_errors`/
  `connection_attempts`/`connection_failures`/`breaker_trips`/`writes`/`undo_restores`/
  `rate_limited` counters, main connection state, circuit breaker, tool limits, active
  freezes, undo entry count and the last 20 errors.
- **Tool rate limit**: default max 120 calls per 10 s (`PS4MEM_RATE_LIMIT`,
  `PS4MEM_RATE_WINDOW`); exceeding it returns an error without opening a connection;
  `diagnostics` is excluded from the limit. Test `test_rate_limit_blocks_tool_storm`.
- **`read_many`** — read up to 64 addresses (max 65 536 B total) over one connection,
  replacing a loop of `read_memory`. Test `test_read_many_multiple_items_single_connection`.
- **`undo_last`** — restores the previous bytes of the last write from history (max 50),
  only after checking the process, `writable` map, no active freeze at the address and
  current bytes matching written bytes. Test `test_write_undo_last_restores_previous_value`.
- **`freeze_start` `ttl_s`** — optional auto-stop after seconds; `freeze_list` shows
  `ttl_s`, `remaining_s`, `stop_reason` (`stopped`/`ttl`/`process_changed`/`errors`).
  Test `test_freeze_ttl_auto_stops`; direct `expected_before` test for freeze:
  `test_freeze_expected_before_mismatch_does_not_start`.
- `expected_before`: tolerance for `float`/`double` via `math.isclose`
  (`rel_tol=1e-5`, `abs_tol=1e-6`; e.g. `0.95` vs `0.950000047`) — test in
  `test_write_memory_float_and_hex_verified`.
- **40 `unittest` tests** total.

## 0.3.0 — 2026-12-30

- **One persistent ps4debug client** for main tools (`_session`, lock + reconnect);
  main tools no longer open a new connection per MCP call (this limits the number of
  connections; it does not prove flooding was the sole cause of earlier failures).
- **Circuit breaker**: after 3 connection/closed-socket errors, tools do not try to
  connect to port 744 for 60 s; the message tells the user to restart the PS4 and reload
  the NG payload (`test_circuit_breaker_opens_after_three_failures`).
- **Write guard**: optional `expected_before` in `write_memory` and `freeze_start`
  (write only when the current value matches) + verification that the address lies in a
  `writable` map (`test_write_memory_float_and_hex_verified`).
- Connection reuse test: `test_main_tools_reuse_one_connection` (status/processes/
  read_memory = 1 connection). 34 tests total.

## 0.2.0 — 2026-12-30

- Added memory writes: `write_memory` (`CMD_PROC_WRITE`), `before`/`after` reads and
  `verified`.
- Added `freeze_start` / `freeze_stop` / `freeze_list` (background thread on one
  persistent connection, interval 50–5000 ms, max 4 active freezes).
- Fixed client shutdown (`cmd=0`) so ps4debug releases the client slot.
- Fixed game process auto-selection (skips `SSTH`/`ITEM` homebrew).
- Launcher `bin/ps4mem-mcp` uses Apple `/usr/bin/python3` (Python from uv/Homebrew did
  not receive responses from the PS4 on this Mac).
- `float`/`double` scan values normalized to float32/float64 representation (`exact 133.1`
  works).
- Added tests: 32 `unittest` tests (protocol, scan, filters, MCP, write, freeze, freeze
  list).
- Updated README/PLAN with live-session findings and safety limits.

## 0.1.0 — 2026-12-29

- First read-only version: `status`, `processes`, `maps`, `read_memory`,
  `scan_start`, `scan_filter`, `scan_results`, `scan_close`.
