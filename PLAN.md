# ps4mem — plan i stan

Specyfikacja: `docs/superpowers/specs/2026-12-29-ps4mem-mcp-design.md`
Plan: `docs/superpowers/plans/2026-12-29-ps4mem-mcp.md`

## Checklist

- [x] Szkielet repo + klient protokołu + fake serwer — `tests/test_protocol.py` 5 testów PASS
- [x] Skaner pierwszego skanu — `tests/test_scanner.py` 14 testów PASS
- [x] Filtry + serwer MCP + `write_memory` + `freeze_start`/`freeze_stop`/`freeze_list`
  (12 narzędzi) — `tests/test_server.py` 11 testów PASS
- [x] README i PLAN.md — README i PLAN zaktualizowane
- [x] Rejestracja `ps4mem` w OpenCode — launcher `bin/ps4mem-mcp`, `opencode mcp list` → `✓ ps4mem connected`
- [x] Smoke live na PS4 — po restarcie wczytany `ps4debug-NG v1.3.5`; `tools["ps4mem"].status`
  → `ok:true, version:1.3, processes_count:63, active_app:null` (gra nieuruchomiona),
  `processes`, `maps` (222 mapy), `read_memory` (16 B) OK; pełny flow skanu na procesie
  testowym (4 KiB): `scan_start` (1 kandydat), `scan_results`, `scan_filter unchanged`
  (1→1), `scan_close` OK. `ps4debug v1.1.19` i Python z uv/Homebrew dawały timeout
  (patrz lekcje niżej); NG + Apple `/usr/bin/python3` działa.
- [x] Rozszerzenie zakresu (30.12.2026, na polecenie użytkownika): `write_memory` w `protocol.py`,
  `server.py`, testy, README/spec; HP Vampire Survivors ustawione na `100.0` (`float` pod
  `0x2c42c6700`, odczyt po zapisie `0000c842` = 100.0).
- [x] Freeze (30.12.2026): `freeze_start`/`freeze_stop` — wątek w tle w procesie MCP,
  weryfikacja pierwszego zapisu, limit 8, interwał 50..5000 ms, 5 błędów z rzędu zatrzymuje;
  test `test_freeze_start_writes_periodically_and_stop`; HP ustawione i zamrożone na `5000`
  (live: `freeze_id=6bc7d062`, `interval_ms=200`, PID 75, `0x2c42c6700`; odczyty po
  starcie: `133.1` → gra nadpisała/clamp — potem `5000.0`, `5000.0` — freeze przywraca).
- [x] Naprawa freeze po incydencie: freeze otwiera teraz **jedno trwałe połączenie**
  ps4debug na cały czas życia (zamiast nowego co tick), żeby nie zalewać accept-loop NG
  (250 ms, 8 slotów). Test `test_freeze_start_writes_periodically_and_stop` sprawdza też
  limit połączeń (`connection_count <= 5`). 30 testów OK.
- [x] Po restarcie PS4 (30.12.2026) ponownie wczytany `ps4debug-NG v1.3.5`; nowy run:
  PID 71 (`CUSA47783`), skan `float exact 133.1` w `ScriptingGetMem` → 39 kandydatów,
  HP = `0x2c4cd8700` (wzorzec w pamięci zgodny z poprzednim runem). `write_memory`
  ustawił `5000.0` (`verified:true`), `freeze_start` (`interval_ms:200`) →
  `freeze_id=eef0d9b5`; po 7.3 s: `writes=36, errors=0, running=true`, odczyt HP = `5000.0`.
- [x] Na prośbę użytkownika (przetrwanie ciosu Kostuchy 65 535): stop `eef0d9b5`
  (`writes=10511, errors=0`), `write_memory` → `100000.0`, nowy freeze `c23bd4a3`
  (`interval_ms=100`); odczyt HP = `100000`, po 1.8 s: `writes=15, errors=0, running=true`.
- [x] Dodatki po analizie (30.12.2026): `freeze_list`, limit aktywnych freeze 4 (nie zlicza
  zatrzymanych), `float exact` normalizuje wartość do float32 (test
  `test_float_exact_matches_float32_rounded_value`); testy freeze_list/limitu i połączeń.
- [x] Weryfikacja końcowa mocków — `python3 -m unittest discover -s tests -v` → 32 testy OK (kod 0)
- [x] Weryfikacja końcowa live — `opencode mcp list` → `✓ ps4mem connected`; smoke `status`/`processes`/`maps`/`read_memory` OK
- [x] Skan HP w Vampire Survivors na żywo — Krochi (CUSA47783, PID 75), skan `float`
  w `ScriptingGetMem` (zakres 60–160: 43 867 kandydatów) → `decreased` 375 → 7;
  HP = `float` pod `0x2c42c6700`: `83.1` → `69.6` (kolejne ciosy), pasek ~50%,
  więc Max Health ≈ `133.1` (100 × 1.331, 3 poziomy Health PowerUp). Adres ulotny
  (nowy run/restart może zmienić); odczyt przez `read_memory type=float`.
- [x] Git: uporządkowana historia `0.2.0` → `0.3.0` → `0.4.0` na `main` (2026-12-30)

## Lekcje z weryfikacji live

- `ps4debug v1.1.19` nie zwalniał slotu klienta po zamknięciu samego gniazda; `close()` w
  kliencie wysyła teraz nieprawidłową komendę (`cmd=0`), co kończy handler i zwalnia slot
  (test `test_close_sends_invalid_command_to_release_server_slot`). Wybrano też nowszy
  `ps4debug-NG v1.3.5` z lepszym zarządzaniem klientami.
- Python z `uv`/Homebrew (3.12–3.15) łączył się do PS4:744, ale nie odbierał odpowiedzi
  (timeout); Apple `/usr/bin/python3` (3.9) działa stabilnie. Dlatego MCP startuje przez
  `bin/ps4mem-mcp` z `#!/usr/bin/python3`, a nie przez `uv run python -m ...`.
- Auto-wybór procesu gry pomija homebrew `SSTH...`/`ITEM...`; przy nieuruchomionej grze
  `status.active_app` jest `null` (test `test_status_with_only_homebrew_has_no_active_app`).

## Stan PS4

- PS4 Pro, firmware 11.00, adres przez `PS4MEM_HOST` (placeholder w kodzie: `192.168.1.50`); GoldHEN BinLoader 9090.
- `ps4debug_v1.1.19.bin` pobrany lokalnie do `~/.local/state/ps4mem/payloads/` i wczytany
  29.12.2026; port 744 odpowiadał, wersja protokołu `1.3`.
- Wybrano lepszy payload: **`ps4debug-NG v1.3.5`** (`ps4debug-ng_v1.3.5_release_2026-12-19.bin`,
  3 178 096 B, SHA-256 `e86090e5457e469b665b6e699a5938f5f304f81552b2551ebc64322139355b53`),
  pobrany do `~/.local/state/ps4mem/payloads/`; wire-compatible, FW 11.00, lepsze zarządzanie
  klientami (SO_KEEPALIVE, wykrywanie EOF/errno, non-blocking 64 KiB loop, sprzątanie sesji).
  Do wczytania po restarcie PS4 zamiast starego `ps4debug`.
- Po restarcie PS4 payload trzeba wczytać ponownie; nie testować portu 9090 pustym połączeniem.
- Wykryty błąd (29.12.2026): `ps4debug` trzyma slot klienta do wyjścia handlera; zamknięcie
  samego gniazda nie zwalniało slotu i po kilku połączeniach port 744 przestał odpowiadać.
  Naprawa w `ps4mem_mcp/protocol.py` (`close()` → `cmd=0`), test
  `test_close_sends_invalid_command_to_release_server_slot`.

## Lessons learned — tylko rock solid (potwierdzone)

**Testy mock (40 OK):** trwały klient główny (`test_main_tools_reuse_one_connection`),
circuit breaker (`test_circuit_breaker_opens_after_three_failures`), `expected_before`
z tolerancją float/double przez `math.isclose` (`rel_tol=1e-5`, `abs_tol=1e-6`;
`test_write_memory_float_and_hex_verified`), freeze
(limit 4, własne połączenie, `ttl_s`, `expected_before`, `freeze_list`/`freeze_stop`),
`read_many` (max 64 / 65 536 B), `undo_last`, rate limit, `diagnostics`.

**Live (30.12.2026, PID 85, `CUSA47783`):** `ps4debug-NG v1.3.5` odpowiada na 744
(protokół 1.3); Apple `/usr/bin/python3` działa, `uv`/Homebrew timeoutuje na 744.
Odczytane: HP `1 000 000`, Max Health `1 000 000`, Odnawianie `0.5`; freeze HP
`57f899e1` `running:true`, `writes:121`, `errors:0`; `diagnostics`: 1 próba połączenia,
0 błędów, 0 breaker trips, 0 rate_limited. Adresy: HP `0x2c431a700`, blok statystyk
`0x2d23fd910`, Odnawianie `0x2d23fd890` (ulotne między runami).

**Fakty incydentów (bez przyczyny):** EOF na 744 po setkach szybkich połączeń (po
restarcie PS4 + NG wróciło); bloki statystyk zmieniały adresy/wartości między odczytami;
po zapisach w stare adresy obserwowano crash i „białych” wrogów; przy `HP = 0` gra nie
przyjmowała obrażeń.

## Hipotezy (nieweryfikowane — NIE zapisywać jako lekcji)

- flood połączeń jako wyłączna przyczyna blokady 744 (możliwe wyczerpanie zasobów/błąd NG),
- zapisy w zwolnione bloki jako wyłączna przyczyna crasha/białych wrogów,
- „HP = 0 zawsze daje invulnerability” (obserwacja z tej wersji, nie potwierdzony kod).

## Zasady ostrożności (procedura)

- Nie pętlić setek wywołań MCP; używać `read_many`/skanu na jednym połączeniu.
- `expected_before` + porównanie z panelem przed zapisem; przy śmieciach przerwać.
- Nie freeze'ować statystyk; sprawdzać nowe adresy po restarcie.
- Granice gry: Moc ≤ ~10, Odnawianie ≥ ~0.1, bez skrajnego Obszaru/Klątwy.
- Freeze tylko potwierdzonych, stabilnych obiektów (max 4, zawsze z `freeze_stop`).

## Wersja

- `0.3.0` (2026-12-30): jeden trwały klient główny + circuit breaker (3 błędy /
  60 s) + `expected_before` i walidacja mapy `writable` dla zapisu/freeze.
- `0.4.0` (2026-12-30):
  - `diagnostics` (liczniki, limity, breaker, aktywne freeze, ostatnie błędy),
  - rate limit narzędzi (120 / 10 s, env `PS4MEM_RATE_LIMIT`, `PS4MEM_RATE_WINDOW`),
  - `read_many` (max 64 pozycji, łącznie max 65536 B, jedno połączenie),
  - `undo_last` (historia max 50 zapisów, weryfikacja procesu/mapy/brak freeze/obecne bajty),
  - `ttl_s` w `freeze_start` + `stop_reason`/`remaining_s` w `freeze_list`.
  Nowe testy: `test_read_many_multiple_items_single_connection`,
  `test_write_undo_last_restores_previous_value`,
  `test_diagnostics_reports_counters_limits_and_errors`,
  `test_rate_limit_blocks_tool_storm`,
  `test_freeze_expected_before_mismatch_does_not_start`,
  `test_freeze_ttl_auto_stops`; razem **40 testów OK**.
- Narzędzia (15): `status`, `processes`, `maps`, `read_memory`, `read_many`,
  `write_memory`, `undo_last`, `diagnostics`, `freeze_start`, `freeze_stop`,
  `freeze_list`, `scan_start`, `scan_filter`, `scan_results`, `scan_close`.
