# Changelog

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
