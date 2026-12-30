# Changelog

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
