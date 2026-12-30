# ps4mem — MCP do pamięci PS4 przez ps4debug

Lokalny serwer MCP (stdio), m.in. dla OpenCode. Łączy się z jailbroken PS4 przez
`ps4debug` (port 744) i pozwala:

- czytać mapy i pamięć procesu,
- skanować wartości liczbowe (`exact` → `decreased` itd.),
- jawnie zapisywać wartości przez `write_memory` (z odczytem przed/po i weryfikacją),
- zamrażać wartości na czas działania procesu MCP (`freeze_start`/`freeze_stop`).

Serwer powstał z myślą o Vampire Survivors; narzędzia działają na procesy PS4
udostępniane przez `ps4debug`. Nie używa attach ani debuggera. Przeznaczony do
lokalnego single-playera. Freeze żyje tylko z procesem MCP — po jego restarcie trzeba
włączyć zamrożenie ponownie.

## Wymagania

- **Python >= 3.9** — projekt nie ma zależności runtime. `uv` jest opcjonalne.
- **Jailbroken PS4 z GoldHEN** i wczytanym payloadem `ps4debug` lub nowszym
  `ps4debug-NG` (port 744). Zalecany jest `ps4debug-NG v1.3.5`, który obsługuje
  m.in. firmware 11.00 i ma lepsze zarządzanie klientami. Kompatybilny jest też
  GoldHEN `ps4debug v1.1.19`.
- Payload wczytuje się przez **GoldHEN BinLoader (port 9090)**. Po restarcie PS4
  trzeba wczytać go ponownie.

> **Nie testuj portu 9090 pustym połączeniem** (`nc -z`, skaner portów). BinLoader
> może przyjąć takie połączenie za payload i przestać działać. MCP łączy się wyłącznie
> z portem ps4debug (domyślnie 744).

### Payloady

Payloady nie są dołączone do repo. Pobierz `ps4debug-NG v1.3.5` z
[releases projektu ps4debug-NG](https://github.com/Pharaoh2k/ps4debug-NG/releases)
i trzymaj pliki poza repo, np. w `~/.local/state/ps4mem/payloads/`. Sprawdź rozmiar
i SHA-256:

- `ps4debug-ng_v1.3.5_release_2026-12-19.bin` — 3 178 096 B, SHA-256
  `e86090e5457e469b665b6e699a5938f5f304f81552b2551ebc64322139355b53` (zalecany)
- `ps4debug_v1.1.19.bin` — 84 936 B, SHA-256
  `8af40c2412768bb2cd64c46b9913ee2f7ff2f076c98f6a2f5c7c0534aee15b2e` (fallback)

## Konfiguracja

| Zmienna | Domyślnie | Opis |
|---|---|---|
| `PS4MEM_HOST` | `192.168.1.50` | IP PS4 (placeholder — ustaw adres swojej konsoli) |
| `PS4MEM_PORT` | `744` | port ps4debug |
| `PS4MEM_TIMEOUT` | `10` | timeout pojedynczej operacji sieciowej ps4debug (connect/send/recv), nie całego skanu |
| `PS4MEM_MAX_CANDIDATES` | `250000` | maks. liczba kandydatów pierwszego skanu |
| `PS4MEM_TITLE_ID` | — | opcjonalny title ID gry (np. `CUSA47783`), gdy auto-wybór jest niejednoznaczny |
| `PS4MEM_RATE_LIMIT` | `120` | maks. liczba wywołań narzędzi w oknie (`diagnostics` nie jest liczony) |
| `PS4MEM_RATE_WINDOW` | `10` | długość okna rate limitu w sekundach |

`scan_start` i `scan_filter` mogą trwać wiele sekund lub minut — pełny skan czyta mapy
blokami po 64 KiB. Zawężaj `scope`, `module`, `range_start`/`range_end`, jeśli skan
jest zbyt wolny.

## Rejestracja w OpenCode

Podmień `192.168.1.50` na adres swojej PS4 oraz `/path/to/ps4mem-mcp` na ścieżkę
do tego repo:

```sh
opencode mcp add ps4mem --global --env PS4MEM_HOST=192.168.1.50 -- /path/to/ps4mem-mcp/bin/ps4mem-mcp
opencode mcp list
```

Powyższy przykład dotyczy powłoki POSIX (macOS/Linux). Plik `bin/ps4mem-mcp` ma
w repo prawo wykonywania; jeśli go brakuje, użyj `chmod +x`.

Możesz też dodać wpis ręcznie w `~/.config/opencode/opencode.json`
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

Launcher `bin/ps4mem-mcp` ma shebang `#!/usr/bin/python3` (na macOS Apple Python 3.9).
Kod jest zgodny z Pythonem >= 3.9. Na macOS Python z Homebrew/uv w testach nie
odbierał odpowiedzi z portu 744, dlatego launcher celowo używa `/usr/bin/python3`.
Na Linuxie bez `/usr/bin/python3` uruchom `python3 -m ps4mem_mcp.server` z katalogu
repo albo popraw shebang.

### Pierwsze sprawdzenie

1. Uruchom `status`. Oczekuj `ok: true` i wersji ps4debug; `active_app` wskazuje grę,
   jeśli jest uruchomiona i udało się jednoznacznie wybrać proces gry.
2. Jeśli dostaniesz `ok: false` albo błąd połączenia, sprawdź `PS4MEM_HOST`, stan PS4,
   wczytany payload i port `744`. Nie testuj portu `9090` pustym połączeniem.
3. `processes` pokaże procesy, a `maps` — mapy pamięci wybranego procesu.

## Narzędzia (15)

Adresy w JSON są stringami `"0x..."`. W wynikach `u64`/`i64` są stringami dziesiętnymi
(bez utraty precyzji), a pozostałe typy — liczbami. Wyjątek: `NaN`/`Inf` dla
`float`/`double` są zwracane jako string. W argumentach `write_memory` i `freeze_start`
typy całkowite (`u8`..`i64`) przyjmują liczbę albo string (dziesiętny lub `0x...`);
`float`/`double` wymagają liczby. `expected_before` używa tego samego formatu co
`value` (dla `float`/`double` porównanie przez `math.isclose`: `rel_tol=1e-5`,
`abs_tol=1e-6`).

Przekroczenie limitów argumentów zwraca `isError: true` z komunikatem
`MCP error -32602`. Błędy połączenia z PS4/ps4debug oraz rate limit zwracają
komunikat `Błąd ps4mem: ...`. Wyjątek: w `read_many` błąd pojedynczego adresu wraca
jako element `{address, error}` w `items`, bez `isError` — sprawdzaj wyniki.

### Odczyt i skan

| Narzędzie | Opis |
|---|---|
| `status` | Host/port, wersja ps4debug, liczba procesów i aktywna gra (`active_app`). Gdy konsola jest nieosiągalna, zwraca normalny wynik `{ok:false, error, hint}` (nie `isError`). |
| `processes` | Lista `{pid, name, title_id?}`; opcjonalny filtr tekstowy `filter`. |
| `maps` | Mapy procesu: `process?`, `scope` = `writable`/`readable`/`all`, `module?`, `limit?` ≤ 500 (domyślnie 100). Domyślny zakres to `writable`. |
| `read_memory` | Odczyt `address`, `length` 1..65536 B (domyślnie 16; minimum to rozmiar wybranego typu), `type` = `hex`/`u8`..`i64`/`float`/`double`. Dla `hex` podgląd ma max 256 B (`truncated`). |
| `read_many` | Odczyt wielu adresów na jednym połączeniu: `items` (max 64), każdy `{address, length?, type?}`, łącznie max 65 536 B. Zamienia pętlę `read_memory`. |
| `scan_start` | Pierwszy skan. Wymagane: `value_type`, `compare` ∈ `exact`/`bigger_than`/`smaller_than`/`between` oraz `value` (dla `between` także `extra`). Opcjonalne: `process`, `scope`, `module`, `range_start`, `range_end`, `aligned` (domyślnie `true`). Zwraca `scan_id`, liczbę kandydatów, `bytes_scanned`, `skipped_bytes`, `elapsed_s` i próbkę 20 wyników. |
| `scan_filter` | Filtr kandydatów. Wymagane: `scan_id`, `compare` ∈ `exact`/`bigger_than`/`smaller_than`/`between`/`increased`/`decreased`/`changed`/`unchanged`/`increased_by`/`decreased_by` (oraz `value`/`extra` zależnie od porównania). Sprawdza ten sam PID/`title_id`; błąd zostawia poprzedni stan, a zmiana procesu unieważnia skan. |
| `scan_results` | Strona wyników (`scan_id`, `offset?`, `limit?` ≤ 200) bez łączenia z konsolą. |
| `scan_close` | Zamyka aktywny skan. |

### Zapis, freeze i diagnostyka

| Narzędzie | Opis |
|---|---|
| `write_memory` | Zapis `address`, `type`, `value` (max 4096 B): typy całkowite przyjmują liczbę lub string, `float`/`double` liczbę, `hex` — string hex. Odczytuje `before`/`after` i zwraca `verified` (zgodność odczytu po zapisie). Opcjonalne `expected_before` przerywa zapis, gdy obecna wartość się nie zgadza. Wymaga mapy `writable`; sprawdza ją i zwraca błąd, jeśli adres nie jest zapisywalny (`maps` domyślnie pokazuje zapisywalne mapy). |
| `undo_last` | Cofa ostatni zapis z historii (max 50), jeśli zgadza się proces, mapa `writable`, brak jest aktywnego freeze na adresie i obecne bajty są równe zapisanym. Do historii trafia tylko zapis z `verified: true` i odczytanym `before`. |
| `freeze_start` | `address`, `type`, `value`, opcjonalnie `process`, `expected_before`, `interval_ms` 50..5000 (domyślnie 200) oraz `ttl_s` (opcjonalny auto-stop po sekundach; pomiń, aby działał bez limitu). Weryfikuje pierwszy zapis i uruchamia wątek nadpisujący wartość na jednym trwałym połączeniu; zwraca `freeze_id`. Limit 4 aktywnych freeze (każdy zajmuje slot ps4debug). |
| `freeze_stop` | `freeze_id` — zatrzymuje wątek i zwraca `stopped`, `stop_reason`, `writes`, `errors`, `last_error`. |
| `freeze_list` | Lista freeze w procesie MCP (`active`, `items` z `running`, `ttl_s`, `remaining_s`, `stop_reason`, `writes`, `errors`, `last_error`, `started_s`). |
| `diagnostics` | Monitoring bez łączenia z PS4: liczniki wywołań/błędów, stan połączenia i breakera, limity narzędzi, aktywne freeze, liczba wpisów undo i ostatnie błędy. |

Jeden aktywny skan na proces MCP; udany `scan_start` zastępuje poprzedni. Stan skanu
żyje tylko w pamięci procesu MCP — po restarcie trzeba zeskanować od nowa.

## Przykład: HP w Vampire Survivors

1. Wczytaj payload na PS4 przez GoldHEN BinLoader (9090).
2. Wywołaj `status` → `ok: true`, `active_app` wskazuje grę. Jeśli jest kilka
   procesów, podaj `process` (PID, nazwę lub `title_id`).
3. Uruchom run i sprawdź początkowe HP postaci (np. 100 lub 120).
4. `scan_start` np. `{ "value_type": "float", "compare": "exact", "value": 120 }`.
   Jeśli nie ma wyników, spróbuj `double` lub `u32`.
5. Weź obrażenia, wejdź w pauzę i zawęź skan:
   `scan_filter` `{ "scan_id": "...", "compare": "decreased" }`. Powtarzaj, aż
   zostanie kilka adresów.
6. `scan_results` pokaże adresy i wartości. `read_memory` sprawdzi sąsiednie pola
   (np. `maxHp`).
7. Zapis przez `write_memory`: podaj aktualny `process`, `address`, `type`, `value`
   oraz `expected_before` z odczytu. Sprawdź `before`, `after` i `verified`; jeśli
   wynik nie jest potwierdzony, nie zakładaj, że zapis się udał. `undo_last` może
   cofnąć ostatni zweryfikowany zapis, jeśli spełnione są warunki cofnięcia.
8. `freeze_start` z tym samym adresem, typem i wartością (np. `interval_ms: 200`)
   zwróci `freeze_id`; `freeze_stop` kończy zamrażanie. Freeze nie przetrwa restartu
   procesu MCP.

Przykład żądania zapisu (PID i adres są ulotne — użyj wartości z bieżącego runu):

```json
{
  "process": 75,
  "address": "0x2c42c6700",
  "type": "float",
  "value": 5000,
  "expected_before": 100
}
```

## Bezpieczeństwo i ograniczenia

- **Trwały klient** dla zwykłych narzędzi i osobne połączenie dla każdego freeze
  (max 4). Circuit breaker wspólnego klienta po 3 błędach blokuje próby połączenia
  przez 60 s. Freeze mają osobne połączenia i zatrzymują się po 5 błędach z rzędu.
- **`expected_before` i mapa `writable`** chronią zapis przed przypadkowym trafieniem
  w inną wartość lub mapę. Zapis i freeze modyfikują pamięć procesu — mogą uszkodzić
  grę lub postęp, jeśli trafisz w zły adres. Korzystaj z `expected_before` i sprawdzaj
  `verified`.
- **Rate limit** domyślnie 120 wywołań na 10 s; `read_many` zastępuje pętlę
  `read_memory`, a `ttl_s` pozwala ograniczyć czas freeze.
- **Nie rób setek wywołań narzędzi w pętli.** Bezpieczniki ograniczają skutki, ale
  nie zastępują rozwagi.
- **Nie freeze'uj pól statystyk** — w testach na żywo blok statystyk zmieniał adres po
  level-upie; zamrażaj tylko potwierdzone, stabilne obiekty (np. HP).
- **Adresy są ulotne** między runami i restartami gry. Przed zapisem porównaj wartości
  z panelem gry; przy śmieciach (np. `-9e36`) przerwij.
- **Nie testuj portu 9090 pustym połączeniem** — patrz sekcja „Wymagania”.

## Testy

```sh
python3 -m unittest discover -s tests -v
```

Testy używają fałszywego serwera TCP `ps4debug` (`tests/fake_ps4debug.py`), nie łączą
się z konsolą i nie wymagają PS4. Obejmują protokół, skaner, filtry, zapis, freeze,
`read_many`, `undo_last`, rate limit i `diagnostics` — łącznie 40 testów.

Historia zmian: [CHANGELOG.md](CHANGELOG.md).
