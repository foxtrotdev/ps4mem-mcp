# ps4mem — MCP do skanu i modyfikacji pamięci PS4 (ps4debug)

Lokalny serwer MCP (stdio) dla OpenCode: łączy się z jailbroken PS4 przez `ps4debug`
(port 744) i pozwala czytać mapy/pamięć procesu, prowadzić skan wartości liczbowych
(exact → decreased itd.), jawnie zapisywać wartości przez `write_memory` (z odczytem
przed/po i weryfikacją) oraz zamrażać je przez `freeze_start`/`freeze_stop` (wątek w tle
w procesie MCP nadpisuje adres co `interval_ms`). Zaprojektowany do znajdowania i
modyfikowania HP w Vampire Survivors, działa też dla dowolnej gry na PS4. Brak
attach/debuggera; lokalny single-player. Freeze żyje tylko z procesem MCP (po restarcie
MCP trzeba włączyć ponownie).

## Wymagania

- Python >= 3.9 + `uv` (projekt nie ma zależności runtime).
- Jailbroken PS4 z GoldHEN i wczytanym payloadem **`ps4debug`** (albo nowszym
  **`ps4debug-NG`**, który ma lepsze zarządzanie klientami i jest wire-compatible; obsługuje
  m.in. firmware 11.00, port 744). Zalecany: `ps4debug-NG v1.3.5`
  (`ps4debug-ng_v1.3.5_release_2026-12-19.bin` z https://github.com/Pharaoh2k/ps4debug-NG/releases).
  Kompatybilny jest też GoldHEN `ps4debug v1.1.19`.
- Payload wczytuje się jak dotychczas przez **GoldHEN BinLoader (port 9090)**; po restarcie
  PS4 trzeba go wczytać ponownie. **Nie testuj portu 9090** pustym połączeniem (`nc -z`,
  skaner portów) — BinLoader może przyjąć je za payload i przestać działać. MCP sam nie
  dotyka 9090 ani 9021; łączy się wyłącznie z portem ps4debug (domyślnie 744).

Lokalnie pobrane payloady leżą poza repo w `~/.local/state/ps4mem/payloads/`:
- `ps4debug-ng_v1.3.5_release_2026-12-19.bin` (3 178 096 B, SHA-256
  `e86090e5457e469b665b6e699a5938f5f304f81552b2551ebc64322139355b53`) — zalecany,
- `ps4debug_v1.1.19.bin` (84 936 B, SHA-256
  `8af40c2412768bb2cd64c46b9913ee2f7ff2f076c98f6a2f5c7c0534aee15b2e`) — fallback.

## Konfiguracja

| Zmienna | Domyślnie | Opis |
|---|---|---|
| `PS4MEM_HOST` | `192.168.1.50` | IP PS4 |
| `PS4MEM_PORT` | `744` | port ps4debug |
| `PS4MEM_TIMEOUT` | `10` | timeout **pojedynczego żądania** ps4debug (connect/send/recv), nie całego skanu |
| `PS4MEM_MAX_CANDIDATES` | `250000` | maks. kandydatów pierwszego skanu |
| `PS4MEM_TITLE_ID` | — | opcjonalny title ID gry (np. `CUSA47783`), gdy auto-wybór jest niejednoznaczny |

`scan_start`/`scan_filter` mogą trwać wiele sekund/minut (pełny skan map przez bloki 64 KiB);
zawężaj `scope`/`module`/`range_start`/`range_end`, jeśli skan jest zbyt wolny.

## Rejestracja w OpenCode

```sh
opencode mcp add ps4mem --global -- /path/to/ps4mem-mcp/bin/ps4mem-mcp
opencode mcp list
```

Launcher `bin/ps4mem-mcp` używa shebangu `#!/usr/bin/python3` (Apple Python 3.9).
Na tym Macu Python z `uv`/Homebrew (3.12–3.15) łączył się do portu 744, ale nie
odbierał odpowiedzi z PS4 (timeout); Apple `/usr/bin/python3` działa stabilnie.
Kod jest zgodny z Pythonem >= 3.9.

Ręcznie w `~/.config/opencode/opencode.json` (V2: `mcp.servers`):

```jsonc
{
  "mcp": {
    "servers": {
      "ps4mem": {
        "type": "local",
        "command": ["/path/to/ps4mem-mcp/bin/ps4mem-mcp"]
      }
    }
  }
}
```

## Narzędzia (12: odczyt, skan, zapis i freeze)

Adresy w JSON są stringami `"0x..."`. `u64`/`i64` są stringami dziesiętnymi (bez utraty
precyzji), pozostałe typy to liczby. Przekroczenie limitów to błąd `MCP error -32602`,
nie ciche przycięcie.

| Narzędzie | Opis |
|---|---|
| `status` | host/port/wersja ps4debug, liczba procesów, aktywna gra (`active_app`). Gdy konsola nieosiągalna: normalny wynik `{ok:false, error, hint}` (nie `isError`). |
| `processes` | lista `{pid, name, title_id?}`; opcjonalny `filter`. |
| `maps` | mapy procesu (`process?`, `scope` = `writable`/`readable`/`all`, `module?`, `limit?` ≤ 500). Domyślnie `writable`. |
| `read_memory` | odczyt `address`, `length` 1..65536 B, `type` = `hex`/`u8`..`i64`/`float`/`double`; `hex` to podgląd max 256 B (`truncated`). |
| `write_memory` | zapis `address`, `type`, `value`: dla typu liczbowego liczba/string (`u64`/`i64` string, float/double liczba), dla `hex` string hex; max 4096 B. Odczytuje `before`/`after` i zwraca `verified` (zgodność odczytu po zapisie). Opcjonalny `expected_before` (ten sam format co `value`) przerywa zapis, jeśli obecna wartość się nie zgadza. Wymaga mapy `writable`. |
| `freeze_start` | `address`, `type`, `value`, opcjonalnie `process`, `expected_before`, `interval_ms` 50..5000 (domyślnie 200). Weryfikuje pierwszy zapis i uruchamia wątek nadpisujący wartość na **jednym trwałym połączeniu**; zwraca `freeze_id`. Limit 4 aktywnych freeze (każdy zajmuje 1 slot ps4debug). |
| `freeze_stop` | `freeze_id` → zatrzymuje wątek; zwraca `stopped`, `writes`, `errors`, `last_error`. |
| `freeze_list` | Lista freeze w procesie MCP (`active`, `items` z `running`, `writes`, `errors`, `last_error`, `started_s`). |
| `scan_start` | pierwszy skan: `value_type`, `compare` ∈ `exact`/`bigger_than`/`smaller_than`/`between`, `value` (+ `extra` dla `between`), opcjonalnie `process`, `scope`, `module`, `range_start`, `range_end`, `aligned` (domyślnie `true`). Zwraca `scan_id`, liczbę kandydatów, `bytes_scanned`, `skipped_bytes`, `elapsed_s`, próbkę 20 wyników. |
| `scan_filter` | filtr po kandydatach: `scan_id`, `compare` ∈ `exact`/`bigger_than`/`smaller_than`/`between`/`increased`/`decreased`/`changed`/`unchanged`/`increased_by`/`decreased_by`, `value`/`extra`. Sprawdza ten sam PID/`title_id`; błąd zostawia poprzedni stan, zmiana procesu unieważnia skan. |
| `scan_results` | strona wyników (`scan_id`, `offset?`, `limit?` ≤ 200), bez łączenia z konsolą. |
| `scan_close` | zamyka aktywny skan. |

Jeden aktywny skan na proces MCP; udany `scan_start` zastępuje poprzedni. Stan skanu jest
tylko w pamięci procesu MCP (po restarcie MCP trzeba zeskanować od nowa).

## Flow: HP w Vampire Survivors

1. Wczytaj `ps4debug-ng_v1.3.5_release_2026-12-19.bin` (albo `ps4debug_v1.1.19.bin`) na PS4
   (GoldHEN BinLoader 9090).
2. `status` → `ok:true`, `active_app` = gra (np. `eboot.bin`, `CUSA...`).
3. Uruchom run i sprawdź początkowe HP postaci (np. 100/120 zależnie od postaci/ulepszeń).
4. `scan_start` np. `{ "value_type": "float", "compare": "exact", "value": 120 }`
   (jeśli 0 wyników spróbuj `double`/`u32`).
5. Weź obrażenia, wejdź w pauzę i `scan_filter` `{ "scan_id": "...", "compare": "decreased" }`.
   Powtarzaj, aż zostanie kilka adresów.
6. `scan_results` → adresy i wartości; `read_memory` możesz sprawdzić sąsiednie pola
   (`maxHp` itd.).
7. Zapis: `write_memory` np. `{ "process": 75, "address": "0x2c42c6700",
   "type": "float", "value": 5000 }` → odczyt `before`/`after`, `verified: true`.
8. Zamrożenie: `freeze_start` z tym samym adresem/typem/wartością (np. `5000`,
   `interval_ms: 200`) → `freeze_id`; `freeze_stop` z tym `freeze_id` kończy.
   Freeze nie przetrwa restartu procesu MCP.

## Testy

```sh
python3 -m unittest discover -s tests -v
```

Testy używają fałszywego serwera TCP `ps4debug` (`tests/fake_ps4debug.py`) i nie łączą się
z konsolą. Obejmują protokół (w tym zapis/odczyt i zamykanie klienta ze zwalnianiem slotu),
skan pierwszy (typy, wyrównanie, zakresy, `skipped_bytes`, limit kandydatów), filtry
(w tym atomowość i zmianę procesu) oraz serwer MCP (stdio, walidację argumentów, pełny
flow skanu, `write_memory` float/hex z weryfikacją, `freeze_start`/`freeze_stop`/
`freeze_list` z nadpisywaniem w tle i limitem połączeń, `float exact` dla wartości
zaokrąglonych do float32, `u64` jako string, auto-wybór gry z pominięciem homebrew
`SSTH`/`ITEM`, trwałe połączenie i circuit breaker, `expected_before`) — łącznie 34 testy.

## Weryfikacja live (29.12.2026)

Po restarcie PS4 wczytano `ps4debug-NG v1.3.5` przez GoldHEN BinLoader 9090. Przez MCP
(`tools["ps4mem"]`) sprawdzono `status` (`ok:true`, wersja `1.3`, 63 procesy), `processes`,
`maps` (222 mapy dla procesu testowego), `read_memory` (16 B) oraz pełny flow skanu na
procesie testowym (4 KiB): `scan_start` → 1 kandydat, `scan_results`, `scan_filter unchanged`
(1→1), `scan_close`. Gdy gra nie jest uruchomiona, `active_app` jest `null` (homebrew
`SSTH00001` nie jest brany za grę).

Dodatkowo na żywo w Vampire Survivors (Krochi, `CUSA47783`, PID 75): pierwszy skan
`float` w `ScriptingGetMem` z zakresem 60–160 dał 43 867 kandydatów, po obrażeniach
`scan_filter decreased` zawęził do 375, potem do 7 — HP to `float` pod adresem
`0x2c42c6700` (wartość spadła `83.1` → `69.6`). Adres jest ulotny (nowy run/restart
może go zmienić); można go odczytywać przez `read_memory type=float`. Zapis
`write_memory` (`float 100`) ustawił i zweryfikował HP = `100.0` (`0000c842`), a
`freeze_start` (`float 5000`, `interval_ms: 200`) podtrzymuje HP = `5000` (test mockowy
`test_freeze_start_writes_periodically_and_stop`). Na żywo freeze działa: po starcie
odczyty `133.1` (chwilowe nadpisanie przez grę) → `5000.0` → `5000.0`. Freeze używa
jednego trwałego połączenia ps4debug (nie otwiera nowego co tick), żeby nie przeciążyć
accept-loop NG; po incydencie ze starą wersją (1526 zapisów, 5 timeoutów) potrzebny był
restart PS4 i ponowne wczytanie payloadu. Po poprawce (persistent connection) live:
nowy run PID 71, HP `0x2c4cd8700`, freeze `eef0d9b5` (`interval_ms:200`) po 7.3 s miał
`writes=36, errors=0, running=true`, a odczyt HP = `5000.0`.

## Bezpieczniki w wersji 0.3.0

- **Jeden trwały klient ps4debug** dla wszystkich zwykłych narzędzi (`status`, `processes`,
  `maps`, `read_memory`, `write_memory`, `scan_*`, start `freeze_start`) — połączenie jest
  współdzielone i blokowane, więc pętla wywołań MCP nie otwiera już nowego gniazda na każdy
  odczyt. Freeze mają własne trwałe połączenia (max 4).
- **Circuit breaker**: po 3 błędach połączenia/zamkniętych gniazdach narzędzia przez 60 s
  nie próbują łączyć się z portem 744; zwracają komunikat o restarcie PS4 i ponownym
  wczytaniu NG.
- **`expected_before`** (opcjonalny w `write_memory`/`freeze_start`) — zapis tylko, gdy
  bieżąca wartość równa się oczekiwanej; dodatkowo sprawdzane jest, że adres leży w mapie
  `writable`.
- Nadal obowiązuje zasada: **nie robić setek wywołań narzędzi w pętli** — bezpieczniki
  chronią przed skutkami, ale nie zastępują rozsądku.

## 1. Fakty zaobserwowane (30.12.2026)

To są rzeczy widziane w działaniu — bez przypisywania im przyczyny:

- Port 744 `ps4debug-NG` odpowiadał, dopóki nie wykonano serii setek szybkich połączeń
  (m.in. pętla 572 wywołań `read_memory`, każde = nowe połączenie). Po tym port zwracał
  pustą odpowiedź/EOF. Wcześniej podobny objaw wystąpił, gdy freeze otwierał nowe
  połączenie co tick. Po restarcie PS4 i ponownym wczytaniu NG port działał.
- Blok statystyk gracza zmieniał adres/wartości między odczytami; zapisy w stary adres
  trafiały w śmieciowe wartości. Po takich zapisach obserwowano crash gry oraz „białych”
  wrogów, którzy nie ginęli.
- Przy `HP = 0` gra nie przyjmowała obrażeń (nie dało się zginąć); przy małym dodatnim HP
  obrażenia i regeneracja działały. Unholy Vespers utrzymywał pierścień mimo zmian
  cooldown/duration.
- Python z `uv`/Homebrew (3.12–3.15) łączył się do 744, ale nie odbierał odpowiedzi
  (timeout); Apple `/usr/bin/python3` (3.9) działał stabilnie.
- Niektóre przypisania pól okazały się błędne (np. zmiana „Mocy” zmieniła Prędkość ruchu,
  zmiana „Odnawiania” zmieniła Odzyskiwanie).

## 2. Hipotezy (nieweryfikowane)

Brak logów `klog`/`ps4debug` i kontrolowanych testów, więc poniższe są tylko
wyjaśnieniami roboczymi:

- flood połączeń jako wyłączna przyczyna zablokowania portu 744 (możliwe też
  wyczerpanie zasobów lub błąd NG),
- zapisy w zwolnione bloki pamięci jako wyłączna przyczyna crasha i „białych” wrogów,
- `HP = 0` zawsze daje invulnerability — wynika to tylko z zachowania tej wersji gry.

## 3. Zasady ostrożności (do przestrzegania niezależnie od przyczyny)

1. Nie robić setek wywołań narzędzi w pętli; do wielu odczytów używać jednego skanu /
   jednego skryptu z jednym połączeniem. Objaw „pusta odpowiedź/EOF z 744”: zrestartować
   PS4 i ponownie wczytać payload.
2. Przed zapisem porównać aktualne wartości pól z panelem statystyk; przy śmieciowych
   wartościach (np. `-9e36`) przerwać. Nie freeze'ować pól statystyk.
3. Po restarcie/nowym runie adresy są inne — najpierw skan i weryfikacja kontekstu, potem
   zapis; przy nowym uruchomieniu nie zgadywać offsetów.
4. Nie przekraczać granic gry: Moc ~max `10`, Odnawianie ~min `0.1`, Pancerz ~cap `+50`;
   Klątwa to utrudnienie, nie boost; skrajne wartości (`Obszar 0.01`, `Klątwa 100`,
   `Moc 0.01`) psują balans/efekty.
5. Freeze tylko po potwierdzeniu, że adres należy do żywego obiektu; limit 4, każde na
   własnym trwałym połączeniu, zawsze z `freeze_stop`. Freeze nie przetrwa restartu MCP
   ani nowego runu.
6. Payload `ps4debug-NG v1.3.5` przez GoldHEN BinLoader 9090 (nie testować 9090 pustym
   połączeniem); po restarcie PS4 wczytać ponownie.

## Stan końcowy sesji 30.12.2026 (nieukończone zadania)

- Ostatni znany stan: port 744 `ps4debug-NG` zwracał EOF po serii setek połączeń
  diagnostycznych — **wymaga restartu PS4 + ponownego wczytania NG** (to fakt
  zaobserwowany; przyczyna nie jest w 100% ustalona).
- W nowym runie (Max Health 200) **nie udało się** jeszcze ustawić HP/Max Health 5 000 000
  ani boostów — przerwane przez zablokowanie NG. Nie wykonano zapisów w tym runie poza
  odczytami.
- Nie udało się namierzyć pól: `Magnes` (200→47), `Revivals` (EggDouble), poziomów
  itemów (Księga/Unholy Vespers), ani rozdzielić `Greed`/`Curse` w starym bloku.
- Nie udało się usunąć glitcha „białych” wrogów w starym runie bez restartu gry.
- Git: `main` — `0.3.0` z bezpiecznikami jest zapisane w historii (patrz `git log`).
