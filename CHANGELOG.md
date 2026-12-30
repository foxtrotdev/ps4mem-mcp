# Changelog

## 0.4.0 — 2026-12-30

- **`diagnostics`** — monitoring bez łączenia z PS4: liczniki `tool_calls`/`tool_errors`/
  `connection_attempts`/`connection_failures`/`breaker_trips`/`writes`/`undo_restores`/
  `rate_limited`, stan połączenia głównego, circuit breaker, limity narzędzi, aktywne
  freeze, liczba wpisów undo, ostatnie 20 błędów.
- **Rate limit** narzędzi: domyślnie max 120 wywołań na 10 s (`PS4MEM_RATE_LIMIT`,
  `PS4MEM_RATE_WINDOW`); po przekroczeniu zwraca błąd bez otwierania połączenia; `diagnostics`
  jest wyłączony z limitu. Test `test_rate_limit_blocks_tool_storm`.
- **`read_many`** — odczyt do 64 adresów (łącznie max 65 536 B) na jednym połączeniu,
  zamiennik pętli `read_memory`. Test `test_read_many_multiple_items_single_connection`.
- **`undo_last`** — przywraca poprzednie bajty ostatniego zapisu z historii (max 50),
  tylko po sprawdzeniu procesu, mapy `writable`, braku aktywnego freeze na adresie i
  równości obecnych bajtów z zapisanymi. Test `test_write_undo_last_restores_previous_value`.
- **`freeze_start` `ttl_s`** — opcjonalny auto-stop po sekundach; `freeze_list` pokazuje
  `ttl_s`, `remaining_s`, `stop_reason` (`stopped`/`ttl`/`process_changed`/`errors`).
  Test `test_freeze_ttl_auto_stops`; bezpośredni test `expected_before` dla freeze:
  `test_freeze_expected_before_mismatch_does_not_start`.
- `expected_before`: tolerancja dla `float`/`double` przez `math.isclose`
  (`rel_tol=1e-5`, `abs_tol=1e-6`; np. `0.95` vs `0.950000047`) — test w
  `test_write_memory_float_and_hex_verified`.
- Razem **40 testów** `unittest`.

## 0.3.0 — 2026-12-30

- **Jeden trwały klient ps4debug** dla narzędzi głównych (`_session`, blokada + reconnect);
  narzędzia główne nie otwierają już nowego połączenia na każde wywołanie MCP (ogranicza
  to liczbę połączeń; nie przesądza, że flood był jedyną przyczyną wcześniejszych awarii).
- **Circuit breaker**: po 3 błędach połączenia/zamkniętych gniazdach narzędzia przez 60 s
  nie próbują łączyć się z portem 744; komunikat mówi o restarcie PS4 i ponownym wczytaniu
  NG (`test_circuit_breaker_opens_after_three_failures`).
- **Bezpiecznik zapisu**: opcjonalny `expected_before` w `write_memory` i `freeze_start`
  (zapis tylko gdy obecna wartość się zgadza) + weryfikacja, że adres leży w mapie
  `writable` (`test_write_memory_float_and_hex_verified`).
- Test stabilności połączenia: `test_main_tools_reuse_one_connection` (status/processes/
  read_memory = 1 połączenie). Razem 34 testy.

## 0.2.0 — 2026-12-30

- Dodano zapis pamięci: `write_memory` (`CMD_PROC_WRITE`), odczyt `before`/`after` i `verified`.
- Dodano `freeze_start` / `freeze_stop` / `freeze_list` (wątek w tle na jednym trwałym połączeniu,
  interwał 50–5000 ms, limit 4 aktywnych freeze).
- Poprawiono zamykanie klienta (`cmd=0`), żeby ps4debug zwalniał slot klienta.
- Poprawiono auto-wybór procesu gry (pomija homebrew `SSTH`/`ITEM`).
- Launcher `bin/ps4mem-mcp` używa Apple `/usr/bin/python3` (Python z uv/Homebrew nie odbierał
  odpowiedzi z PS4 na tym Macu).
- `float`/`double` w skanie normalizowane do reprezentacji float32/float64 (`exact 133.1` działa).
- Dodano testy: 32 testy `unittest` (protokół, skan, filtry, MCP, zapis, freeze, lista freeze).
- Uzupełniono README/PLAN o wnioski z sesji live i ograniczenia bezpieczeństwa.

## 0.1.0 — 2026-12-29

- Pierwsza wersja read-only: `status`, `processes`, `maps`, `read_memory`,
  `scan_start`, `scan_filter`, `scan_results`, `scan_close`.
