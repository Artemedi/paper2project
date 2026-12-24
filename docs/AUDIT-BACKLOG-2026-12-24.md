# Verified Audit Backlog · 2026-12-24

- **Tested Revision:** `HEAD = 57991e6681ad683a5be8111b7d470fed5d53625b` (`main`, `e:\Git\paper2project`).
- **Source:** Слепой многотрековый аудит UltraReview (`4` дизъюнктных трека + независимый `veriharness`-верификатор) по снимку `5869804`, перепроверенный на `HEAD = 57991e6`.
- **Origin:** все перечисленные дефекты — `PRE_EXISTING` на `57991e6`. *(Находка `A-05` о утечке TLS-сокета в `PinnedHTTPSConnection.connect()` уже исправлена в `57991e6` на `src/paper2project/ingest.py:175-177` и из списка исключена.)*
- **Статус:** список для исправления на отдельной ветке; исходники `src/` не изменялись.

---

## P1 (6 дефектов)

### 1. `D-01` — Утечка API-ключа в stderr при `\r`/`\n` в переменной окружения
- **Файл:** `src/paper2project/model.py:58` (затем `cli.py` stderr)
- **Суть:** `headers["Authorization"] = "Bearer " + key` без `.strip()` и валидации управляющих символов. При `\n`/`\r` в env `HTTPConnection.putheader()` бросает неперехватываемый `ValueError` со значением заголовка `Authorization` целиком.
- **Верификация:** `CONFIRMED_DYNAMIC` + `SYNTHETIC_REPRODUCED` (на `5869804`), строка сохранена на `57991e6` (`STATIC_ONLY`).
- **Минимальный фикс:** санитизировать/валидировать `key` (запрет CR/LF и управляющих символов), при ошибке бросать `ValueError("Invalid API key format")` без вывода ключа.
- **Регрессионный тест:** `Endpoint` с `TEST_KEY="sk-FAKE\nX-Evil: 1"` не должен раскрывать `sk-FAKE` в исключении/stderr.

### 2. `A-01` — `check_address` пропускает multicast, RFC 8215 NAT64, 6to4 и `192.88.99.1`
- **Файл:** `src/paper2project/ingest.py:143`
- **Суть:** в Python 3.11 `ip.is_global` возвращает `True` для `224.0.0.1`, `ff02::1`, `64:ff9b:1::127.0.0.1`, `2002:a9fe:a9fe::`, `192.88.99.1`.
- **Верификация:** `CONFIRMED_DYNAMIC` + `SYNTHETIC_REPRODUCED` (на `5869804`), фильтр не менялся в `57991e6` (`STATIC_ONLY`).
- **Минимальный фикс:** явно отклонять `ip.is_multicast`, `ip.is_reserved`, `64:ff9b:1::/48`, `192.88.99.0/24` и проверять встроенный IPv4 для `2002::/16` (или отклонять префикс целиком).
- **Регрессионный тест:** табличный тест `check_address()` на перечисленные адреса.

### 3. `A-02` — `read_http_limited` молча принимает усечённый ответ с заданным `Content-Length`
- **Файл:** `src/paper2project/ingest.py:192`
- **Суть:** `response.read1()` при преждевременном EOF на `Content-Length` возвращает `b""` без исключения, и `response.length > 0` не проверяется.
- **Верификация:** `CONFIRMED_DYNAMIC` + `SYNTHETIC_REPRODUCED` (на `5869804`), логика не менялась в `57991e6` (`STATIC_ONLY`).
- **Минимальный фикс:** после `not block` проверять `remaining = getattr(response, "length", None); if remaining: raise http.client.IncompleteRead(bytes(content), remaining)`.
- **Регрессионный тест:** ответ `Content-Length: 100` с телом `b"hello"` и закрытым сокетом должен завершаться ошибкой.

### 4. `B-03` — `process_tree()` пропускает потоки живого процесса и не фильтрует `PermissionError` при выходе
- **Файл:** `src/paper2project/execution.py:658`
- **Суть:** `try/except (FileNotFoundError, ProcessLookupError)` охватывает весь цикл `for task`, а `PermissionError` не проверяется через `process_exited(pid)` (в отличие от `deleted_open_bytes`/`deleted_mapping`).
- **Верификация:** `CONFIRMED_STATIC` + `STATIC_ONLY`.
- **Минимальный фикс:** перенести `try/except` внутрь цикла `for task` и проверять `process_exited(pid)` на `PermissionError`.
- **Регрессионный тест:** mock `/proc/<pid>/task` с завершившимся первым потоком и `PermissionError` для завершившегося vs живого PID.

### 5. `C-01` — Cross-review stitching и потеря `second_observation` в `review_finding` / `supported_tests`
- **Файл:** `src/paper2project/core.py` (`review_finding`), `src/paper2project/findings.py:81-96`
- **Суть:** `test_reviews[eid]` не хранит свой `premise`; `supported_tests()` сшивает `premise`/`second_observation` последнего ревью со старым `test_reviews`, а новое ревью с `second_observation=None` аннулирует ранее подтверждённую поддержку `exp-1`.
- **Верификация:** `CONFIRMED_DYNAMIC` + `SYNTHETIC_REPRODUCED` (на `5869804`), логика `findings.py` сохранена на `57991e6` (`STATIC_ONLY`).
- **Минимальный фикс:** хранить полный контекст (`premise`, `test_link`, `second_observation`, `reviewer`, `plan_hash`) внутри каждого `test_reviews[eid]` и не сшивать подтверждения от разных ревью.
- **Регрессионный тест:** сценарий 3 последовательных ревью (`bob unknown/relevant/obs2` → `carol supported/unknown/obs3` → `dave supported/relevant/None`).

### 6. `C-02` — Преждевременный `REVIEWED_TEST_LINK_REJECTED` при частично проверенных экспериментах
- **Файл:** `src/paper2project/findings.py:95`
- **Суть:** `links` отфильтровывает записи без `second_observation`, поэтому `exp-1` (`irrelevant` + obs) и `exp-2` (`relevant` + `None`) дают `links == {"irrelevant"}` и отклоняют всю находку.
- **Верификация:** `CONFIRMED_DYNAMIC` + `SYNTHETIC_REPRODUCED` (на `5869804`), строка `links == {"irrelevant"}:` сохранена на `57991e6` (`STATIC_ONLY`).
- **Минимальный фикс:** учитывать все ожидаемые эксперименты находки и требовать отклонения с `second_observation` для каждого из них.
- **Регрессионный тест:** `exp-1` `irrelevant+obs`, `exp-2` `relevant+None` не должен возвращать `REVIEWED_TEST_LINK_REJECTED`.

---

## P2 (4 дефекта)

### 7. `D-10` — `model.analyze()` перехватывает `WorkspaceBusy` как ошибку JSON и делает повторные вызовы LLM
- **Файл:** `src/paper2project/model.py:132`
- **Суть:** `WorkspaceBusy` наследует `ValueError`, поэтому `except ValueError` отправляет сообщение о блокировке воркспейса обратно во внешний LLM до 3 раз.
- **Верификация:** `CONFIRMED_DYNAMIC` + `SYNTHETIC_REPRODUCED` (на `5869804`), `except ValueError as exc:` сохранён на `57991e6` (`STATIC_ONLY`).
- **Минимальный фикс:** добавить `except WorkspaceBusy: raise` перед `except ValueError as exc:`.
- **Регрессионный тест:** mock `submit_analysis` с `WorkspaceBusy` → ровно `1` вызов `endpoint.complete()`.

### 8. `A-09` — Общий 90-секундный `deadline` не распространяется на `opener.open()`, редиректы и перебор IP
- **Файл:** `src/paper2project/ingest.py:227-230`
- **Суть:** `deadline` передаётся только в `read_http_limited()`; каждый редирект (до 10) и каждый A/AAAA-адрес получает свежие `timeout=30`.
- **Верификация:** `CONFIRMED_STATIC` + `STATIC_ONLY`.
- **Минимальный фикс:** передавать оставшийся бюджет `deadline - time.monotonic()` в `PinnedHTTPSConnection.connect()` и проверять `deadline` в `Redirect.redirect_request`.
- **Регрессионный тест:** тест с истёкшим `deadline` на цепочке редиректов.

### 9. `B-07` — `validate_plan()` принимает `float` для целочисленных флагов Podman
- **Файл:** `src/paper2project/execution.py:428, 574`
- **Суть:** `timeout`, `memory_mb`, `pids` проверяются через `number(v)` вместо `type(v) is int`, допуская `--timeout=10.5`, `--memory=128.5m`, `--pids-limit=16.5`.
- **Верификация:** `CONFIRMED_DYNAMIC` + `SYNTHETIC_REPRODUCED` (на `5869804`), диапазон на `57991e6` не менялся (`STATIC_ONLY`).
- **Минимальный фикс:** требовать `type(limits[k]) is int` для `timeout`, `memory_mb` и `pids` (`cpus` оставить числовым).
- **Регрессионный тест:** `validate_plan()` отклоняет дробные `timeout`, `memory_mb`, `pids`.

### 10. `C-10` — `quote_matches()` принимает граничные `\n` и пробельные цитаты > 2000 символов
- **Файл:** `src/paper2project/findings.py:20`
- **Суть:** `"\nbeta line"` проходит на диапазоне строк 1–2 (0 символов со строки 1), а `len(quote.strip()) <= 2000` пропускает `" " * 2500 + "abc"`.
- **Верификация:** `CONFIRMED_DYNAMIC` + `SYNTHETIC_REPRODUCED` (на `5869804`), выражение `quote.count("\n") == end - start` сохранено на `57991e6` (`STATIC_ONLY`).
- **Минимальный фикс:** запретить `quote.startswith("\n")` и `quote.endswith("\n")` и проверять длину без неограниченного padding.
- **Регрессионный тест:** отказ на `"\nbeta line"`, `"alpha\n"` и строке >2000 символов.

---

## P3 (1 дефект)

### 11. `B-06` — Переполнение `float` в `score()` / `paired_guard()` при валидном точном `Fraction`
- **Файл:** `src/paper2project/execution.py:324, 335, 337`
- **Суть:** на экстремальных конечных числах (`1e308`, `1e-308`) конвертация `Fraction` в `float` переполняется (`NON_FINITE_COMPARISON` / `met=False`), хотя точный `Fraction` проходит порог.
- **Верификация:** `CONFIRMED_DYNAMIC` + `SYNTHETIC_REPRODUCED` (на `5869804`), ветки сохранены на `57991e6` (`STATIC_ONLY`).
- **Минимальный фикс:** вычислять `met`/`passed` напрямую по точному `Fraction`, оставляя `float`-поля display-only (`None` при overflow).
- **Регрессионный тест:** `paired_guard` / `score` с `(-1e308, 1e308)`.
