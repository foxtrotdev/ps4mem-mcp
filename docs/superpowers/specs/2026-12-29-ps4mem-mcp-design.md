# ps4mem — MCP do skanu pamięci PS4 (ps4debug)

## Cel

Lokalny serwer MCP `ps4mem`, który pozwala agentowi podłączyć się do jailbroken PS4
z payloadem `ps4debug` i **czytać oraz skanować pamięć procesu gry** — w szczególności
znaleźć bieżące HP gracza w Vampire Survivors: pierwszy skan po znanej wartości
(np. `120`), po obrażeniach filtr `decreased`, podgląd adresów i odczyt pamięci.

Docelowa konsola: PS4 Pro, firmware 11.00, GoldHEN z BinLoader 9090, IP
`192.168.1.50` (placeholder, konfigurowalne przez `PS4MEM_HOST`). Serwer działa na Macu użytkownika.

## Zakres i granice

**W zakresie (v1 + rozszerzenie `write_memory` z 30.12.2026):**
- `status`, `processes`, `maps`, `read_memory`, `write_memory`,
  `freeze_start`, `freeze_stop`, `freeze_list`, `scan_start`, `scan_filter`, `scan_results`, `scan_close`;
- skanowanie wartości liczbowych (`u8..u64`, `i8..i64`, `float`, `double`)
  po stronie Maca przez `CMD_PROC_READ`;
- pierwszy skan: `exact`, `bigger_than`, `smaller_than`, `between`;
- kolejne skany: `exact`, `bigger_than`, `smaller_than`, `between`,
  `increased`, `decreased`, `changed`, `unchanged`,
  `increased_by`, `decreased_by`;
- filtr pamięci: `writable` (domyślnie), `readable`, `all`, opcjonalnie
  zakres adresów i nazwa modułu/regionu;
- testy jednostkowe na fake serwerze TCP `ps4debug`, bez konsoli.

**Poza zakresem v1:**
- breakpointy, watchpointy, debugger, RPC, trwałość freeze po restarcie MCP (freeze
  działa w wątku procesu MCP), masowe zapisy poza `write_memory`/`freeze_start`; zarządzanie
  procesem (attach/kill) i debugowanie nie są częścią MCP;
- automatyczne wysyłanie payloadu na port 9090 i jakiekolwiek łączenie się z BinLoaderem
  (MCP nie dotyka portu 9090; `ps4debug` ładuje użytkownik przez GoldHEN/PS4Upload);
- skan wzorców bajtowych, stringów i `unknown_initial_value` (zbyt duży stan
  kandydatów; później jako osobny tryb);
- trwałość stanu skanu między restartami procesu MCP, wiele równoczesnych skanów;
- GUI i obsługa Windows (MCP działa na Macu; narzędzia są przenośne).

## Rozważane podejścia

1. **Wybrane: osobny `ps4mem-mcp`, Python stdlib, bezpośredni klient protokołu
   ps4debug + własny skaner kliencki.** Zero zależności runtime (wzorzec
   `ps4remote`), pełna kontrola nad limitami kandydatów, zakresem skanu i
   formatem odpowiedzi MCP. Koszt: ~150 linii protokołu i ~200 linii skanera.
2. Odrzucone: rozszerzenie istniejącego `ps4remote` — miesza Minecrafta z
   narzędziem do dowolnych gier i wymaga przeładowania dużego MCP.
3. Odrzucone: wrapper na `PS4CheaterNeo` — Windows/.NET, sterowanie GUI/stanem,
   zależność od Wine na Macu.
4. Sprawdzone gotowe biblioteki: `ps4-goldhen-mcp` ma czytanie i wyszukiwanie
   bajtów, ale nie ma sesji skanu wartości (exact → decreased) i jest ciężki
   (Windows, capture card, agent, 46 narzędzi); `PyPS4debug` (0BSD) ma skaner,
   ale wymaga Pythona 3.13 i `construct`/`pydantic`, a jego builder ma błędy
   (m.in. `between` ustawia zły typ porównania). Dlatego własny, minimalny
   klient na udokumentowanym protokole jest prostszy i pewniejszy.

## Architektura

Nowe repo: `~/ps4mem-mcp`, płaski pakiet Pythona (jak w `ps4remote`):

```
ps4mem-mcp/
  pyproject.toml          # nazwa ps4mem-mcp, dependencies = [], Python >= 3.9
  README.md               # wymagania, konfiguracja, narzędzia, flow VS
  ps4mem_mcp/
    __init__.py
    protocol.py           # klient TCP ps4debug (tylko odczyt)
    scanner.py            # skan wartości, stan kandydatów, filtry
    server.py             # MCP stdio JSON-RPC 2.0 (stdlib, jak ps4remote)
  tests/
    fake_ps4debug.py      # mock TCP z syntetyczną pamięcią procesu
    test_protocol.py
    test_scanner.py
    test_server.py
```

### Protokół ps4debug (tylko potrzebne komendy)

TCP `PS4MEM_HOST:PS4MEM_PORT` (domyślny placeholder `192.168.1.50:744`; ustaw `PS4MEM_HOST`). `PS4MEM_TIMEOUT`
(domyślnie 10 s) ogranicza **pojedyncze żądanie ps4debug** (connect/send/recv), nie
całe wywołanie narzędzia: `scan_start`/`scan_filter` mogą blokować przez wiele
minut (pełny skan pamięci przez 64 KiB bloki) i zwracają `elapsed_s`; nie ma
osobnego limitu czasu całego wywołania ani progresu w v1 (szybciej zawęża
`range`/`module`/`scope`). Pakiet żądania: `<III` —
`magic=0xFFAABBCC`, `cmd`, `datalen`, potem ciało. Wszystko little-endian.
Odpowiedzi: status `u32` (`CMD_SUCCESS=0x80000000`, błędy `0xF...`) tam, gdzie
go wysyła serwer, potem dane.

| Komenda | ID | Żądanie | Odpowiedź |
|---|---|---|---|
| `CMD_VERSION` | `0xBD000001` | brak | `u32 len` + `len` bajtów tekstu (bez statusu) |
| `CMD_PROC_LIST` | `0xBDAA0001` | brak | status, `u32 n`, `n × 36 B`: `name[32]` + `u32 pid` |
| `CMD_PROC_INFO` | `0xBDAA000A` | `u32 pid` | status + `188 B`: `pid u32`, `name[40]`, `path[64]`, `title_id[16]`, `content_id[64]` (stringi NUL) |
| `CMD_PROC_MAPS` | `0xBDAA0004` | `u32 pid` | status, `u32 n`, `n × 58 B`: `name[32]`, `start u64`, `end u64`, `offset u64`, `prot u16` |
| `CMD_PROC_READ` | `0xBDAA0002` | `u32 pid`, `u64 addr`, `u32 len` (`<IQI`) | status + `len` bajtów |

- `prot`: `READ=1`, `WRITE=2`, `EXEC=4`.
- Odczyt dzielony na bloki ≤ 64 KiB (`0x10000`). Błąd pojedynczego bloku
  podczas skanu: pomiń blok, dolicz `skipped_bytes`; skan kończy się sukcesem,
  jeśli odczytano choć jeden bajt (`bytes_scanned > 0`). Jeśli nie odczytano
  żadnego bajtu albo połączenie/status padnie → błąd MCP i brak zmiany stanu
  aktywnego skanu. `skipped_bytes` jest w odpowiedzi `scan_start`.
- Komendy: odczyt + `CMD_PROC_WRITE` (`0xBDAA0003`) używane wyłącznie przez jawne
  `write_memory`; brak `PROTECT`, debuggera, kernela i payloadu.
  Protokół zapisu: status gotowości → dane → status weryfikacji (NG sprawdza readback).
- Połączenie otwierane na czas wywołania narzędzia (krótkie sesje), bez
  współdzielonego gniazda między równoległymi wywołaniami. Przy zamykaniu klient
  wysyła nieprawidłową komendę (`cmd=0`), żeby handler ps4debug zakończył się i
  zwolnił slot klienta (`SERVER_MAXCLIENTS=8`); inaczej kolejne połączenia
  wiszą do restartu payloadu (regresja:
  `test_close_sends_invalid_command_to_release_server_slot`).

### Rozwiązywanie procesu

Parametr `process` może być `int` (pid) albo stringiem dopasowanym do `name`
lub `title_id` (dokładnie lub podciągiem, bez rozróżniania wielkości liter).
Bez `process`: wybierz jedyny proces, którego `title_id` wygląda na grę
(`^[A-Z]{4}\d{5}$`, nie `NPXS...`). Jeśli kandydatów jest wielu (np. obok gry
działają homebrew `SSTH...`/`ITEM...`), zawęź do prefiksów retail
(`CUSA`, `PCAS`, `PCSA`, `PCSB`, `PCSF`, `PCSG`, `PCSH`, `PCSE`, `PCSD`,
`PLAS`, `PLJM`, `PLKS`); przy 0 lub >1 kandydatach zwróć błąd z listą.
`PS4MEM_TITLE_ID` może wymusić konkretny title ID (np. `CUSA47783`).

### Skaner

- Typy i rozmiary: `u8/i8` 1, `u16/i16` 2, `u32/i32` 4, `u64/i64` 8,
  `float` 4, `double` 8; `struct` little-endian.
- Zakres map: domyślnie `writable` = mapy z `READ|WRITE`; opcjonalnie
  `readable` (`READ`) lub `all`; filtr `module` (substring nazwy mapy,
  bez wielkości liter) i/lub `range_start`/`range_end` (hex string lub int).
- Pierwszy skan czyta wybrane mapy blokami ≤ 64 KiB, sprawdza wyrównanie
  do rozmiaru typu (domyślnie `aligned=true`; `false` → krok 1) i porównuje
  wartości: `exact`, `bigger_than`, `smaller_than`, `between` (granice
  wyłączne, `value` < x < `extra`). Wartości `NaN`/`Inf` są pomijane.
- Stan skanu: `scan_id`, `pid`, `process_name`/`title_id`, typ wartości, słownik
  `addr -> previous_value` (tylko kandydaci), informacje o mapach do opisu
  wyników, znaczniki czasu. Jeden aktywny skan w procesie MCP; udany
  `scan_start` zastępuje poprzedni, nieudany nie psuje poprzedniego.
- `scan_filter` czyta tylko adresy kandydatów i porównuje z `previous_value`:
  `exact`, `bigger_than`, `smaller_than`, `between`, `increased`, `decreased`,
  `changed`, `unchanged`, `increased_by` (`diff == value`), `decreased_by`
  (`diff == value`). Najpierw sprawdza, że PID nadal istnieje i ma to samo
  `name`/`title_id`; po restarcie gry lub zmianie procesu zwraca błąd i unieważnia
  aktywny skan. Filtr buduje nowy słownik i podmienia stan atomowo — błąd
  połączenia/statusu w trakcie zostawia poprzedni stan bez zmian. Po filtrze
  stan zawiera tylko ocalałych kandydatów (ich aktualne wartości stają się
  `previous_value`). `scan_results` nie łączy się z konsolą (zwraca zapisany stan).
- Odczyt kandydatów: sortuj adresy; grupuj w bloki 64 KiB; jeśli blok ma
  dostatecznie dużo kandydatów (próg ≥ 8), czytaj blok raz (przycięty do
  zakresu mapy), inaczej czytaj pojedyncze adresy. Błąd odczytu adresu →
  kandydat odpada z `unreadable` w podsumowaniu.
- Limit kandydatów: `PS4MEM_MAX_CANDIDATES` (domyślnie 250 000). Przekroczenie
  → błąd z liczbą znalezionych i podpowiedzią zawężenia zakresu/typu; skan
  nie jest zapisywany jako aktywny.
- Limity narzędzi (przekroczenie = błąd `-32602`, nie ciche przycięcie):
  `read_memory` max 65 536 B, `scan_results` max 200 pozycji na stronę,
  `maps` max 500 pozycji. W `read_memory` pole `hex` to podgląd max 256 B
  (`truncated: true`, gdy `length > 256`), a `value` dekoduje pierwsze bajty.
- Wartości w JSON: typy całkowite ≤ 32 bitów i `float`/`double` jako liczby
  (skończone; `NaN`/`Inf` pomijane), `u64`/`i64` jako **stringi dziesiętne**
  (bez utraty precyzji > 2^53). Argumenty `value`/`extra` dla typów całkowitych
  przyjmują liczbę całkowitą albo string dziesiętny/hex (`"0x..."`).

### Narzędzia MCP

Nazwa serwera `ps4mem`, narzędzia `snake_case`, bez prefiksu. Adresy w JSON
zawsze jako string hex (`"0x..."`), wartości wg zasad powyżej; odpowiedzi
zawierają tylko potrzebne pola (bez surowych pakietów). MCP przetwarza żądania
sekwencyjnie (stdin loop) z dodatkową blokadą stanu skanu; równoległe wywołania
nie modyfikują stanu częściowo.

- `status()` → `{ok, host, port, version, firmware?, processes_count, active_app?}`;
  `active_app` = `{pid, name, title_id}` wybranego procesu gry, jeśli jest.
  Gdy konsola/ps4debug jest nieosiągalne, `status` zwraca **normalny wynik**
  `{ok:false, host, port, error, hint}` (nie `isError`), żeby bezpiecznie sondować
  dostępność; pozostałe narzędzia zwracają wtedy `isError: true`.
- `processes(filter?)` → `{items:[{pid, name, title_id?}]}`.
- `maps(process?, scope?="writable", module?, limit?=100)` →
  `{total, items:[{start, end, size, name, prot:{read,write,exec}, offset}]}`.
- `read_memory(process?, address, length=16, type?="hex")` →
  `{address, length, hex, truncated, value?}`; `type` ∈
  `hex|u8|i8|u16|i16|u32|i32|u64|i64|float|double`; `hex` to podgląd max 256 B,
  a dla typu liczbowego `value` dekoduje pierwszą wartość.
- `write_memory(process?, address, type, value)` → `{process, address, type, length,
  written_hex, before, after, verified}`; `type` ∈ `hex|u8..i64|float|double`;
  `value` liczba/string (dla `hex` string hex), max 4096 B; odczyt przed/po i
  `verified` = odczyt po zapisie równy wysłanym bajtom. Brak freeze.
- `freeze_start(process?, address, type, value, interval_ms?=200)` → `{freeze_id, active,
  process, address, type, value, interval_ms, before, after, verified}`; pierwszy zapis
  weryfikowany odczytem, potem wątek w tle co `interval_ms` (50..5000) sprawdza tożsamość
  procesu (co 5 ticków) i pisze wartość; 5 błędów z rzędu lub zmiana procesu zatrzymuje
  freeze; **jedno trwałe połączenie na cały freeze** (nie nowe co tick); limit **4**
  aktywnych (zatrzymane nie liczą się do limitu; każdy aktywny zajmuje slot ps4debug).
  `freeze_stop(freeze_id)` → `{ok, freeze_id, stopped, writes, errors, last_error}`;
  `freeze_list()` → `{active, items:[{freeze_id, running, process, address, type, value,
  interval_ms, writes, errors, last_error, started_s}]}`. Freeze nie przetrwa restartu
  procesu MCP. Dla typów `float`/`double` wartość wejściowa skanu jest normalizowana do
  reprezentacji `float32`/`float64`, żeby `exact 133.1` trafiał w `float32 133.1`.
- `scan_start(process?, value_type, compare, value?, extra?, scope?="writable",
  module?, range_start?, range_end?, aligned?=true)` →
  `{scan_id, candidates, bytes_scanned, skipped_bytes, maps_scanned, elapsed_s, sample:[{address,value,map}]}`.
  `compare` ∈ `exact|bigger_than|smaller_than|between`.
- `scan_filter(scan_id, compare, value?, extra?)` →
  `{scan_id, before, after, unreadable, elapsed_s, sample:[...]}`.
  `compare` jw. plus `increased|decreased|changed|unchanged|increased_by|decreased_by`.
- `scan_results(scan_id, offset?=0, limit?=50)` →
  `{scan_id, total, offset, limit, items:[{address,value,map}]}`.
- `scan_close(scan_id)` → `{ok:true}` (idempotentne dla aktywnego id).

Walidacja argumentów w stylu `ps4remote`: nieznane pola i braki → wynik
`isError: true` z `MCP error -32602: ...`; błędy połączenia/ps4debug → czytelny
tekst błędu bez sekretów. `initialize` zwraca instrukcje: zacznij od `status`,
używaj tylko odczytu, nie testuj portu 9090.

### Konfiguracja i rejestracja

- `PS4MEM_HOST` (domyślny placeholder `192.168.1.50`; ustaw adres PS4), `PS4MEM_PORT` (744),
  `PS4MEM_TIMEOUT` (10), `PS4MEM_MAX_CANDIDATES` (250000),
  `PS4MEM_TITLE_ID` (opcjonalnie).
- Rejestracja: `opencode mcp add ps4mem --global -- ~/.local/bin/uv run
  --directory /path/to/ps4mem-mcp python -m ps4mem_mcp.server`.
- README opisuje wymagane ręczne wczytanie `ps4debug_v1.1.19.bin` przez
  GoldHEN BinLoader 9090 (np. istniejącym PS4Upload/`payload/send`) oraz
  zakaz sondowania 9090.

## Testy i weryfikacja

- `python3 -m unittest discover -s tests -v` (stdlib, bez sieci/PS4):
  - fake `ps4debug` po TCP: wersja, lista/info procesów, mapy, odczyt
    z podziałem na bloki, błąd statusu i zerwane połączenie;
  - skan: exact/bigger/smaller/between dla int/float/double, aligned on/off,
    filtr `writable`/`readable`/`all`, `module`, zakres adresów, pomijanie
    NaN/Inf, limit kandydatów;
  - filtr: decreased/increased/changed/unchanged/by/between/exact, aktualizacja
    previous tylko dla ocalałych, nieczytelne adresy;
  - MCP stdio: `initialize`, `tools/list`, `tools/call` dla każdego narzędzia,
    walidacja błędnych argumentów (`isError`), zły `scan_id`.
- Smoke live (wymaga włączonej PS4 i wczytanego ps4debug): rejestracja,
  `opencode mcp list`, `status`, `processes`; opcjonalnie skan HP w grze.
  Brak konsoli = testy mockowe przechodzą, live oznaczony jako niezweryfikowany.

## Kryterium ukończenia

Serwer przechodzi wszystkie testy mockowe i po wczytaniu ps4debug na PS4
odpowiada na `status`, listuje procesy/mapy, a w Vampire Survivors pozwala
znaleźć kandydatów HP przez `scan_start` + `scan_filter` i odczytać ich adresy
przez `scan_results`/`read_memory` bez żadnych operacji zapisu na konsoli.
