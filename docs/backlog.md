# Бэклог

Живой список задач по ревью от 03.12.2026 и последующим находкам. Здесь только
открытые/отложенные работы; закрытые пункты помечаются и остаются до чистки, чтобы
было видно, что именно проверено.

## Как вести

- Один пункт — один проверяемый результат, а не тема для обсуждения.
- Ссылки на код — по символу (`file.py::function`), не по номеру строки.
- `[ ]` — открыто, `[x]` — закрыто с датой и доказательством (тест/живой прогон),
  `[-]` — сознательно не делаем; причина рядом.
- Закрывая пункт, дописывать в него команду/тест, которым это проверено.
- P0 — блокирует безопасную отправку; P1 — риск потери данных или сломанного
  пользовательского сценария; P2 — корректность/поддерживаемость; P3 — уборка.
- `dwh_demo/` — отдельный стек, его задачи не смешивать с основным приложением.

## Ревью 16.12.2026 — результаты

База ревью — `dev` (`0812c65`). Дата исправлений и проверок ниже — 16.12.2026.
Тесты на временных данных не означают, что внешний сервис восстановился.

### P0 — безопасность откликов

- [x] **R2-P0.1 — Жёсткий лимит на весь запуск.** Батч и очередь делят бюджет;
  неподтверждённое действие резервирует слот, но не становится подтверждённым откликом.
  Проверка: `test_single_attempt_stops_batch_and_preserves_pending`,
  `test_exception_after_click_reserves_slot_across_restart`.
- [x] **R2-P0.2 — Несовместимые флаги CLI.** `test_cli_account_modes.py`: чужие флаги,
  ноль и отрицательный лимит отклоняются до запуска; `--dry-pool` не открывает браузер.
- [x] **R2-P0.3 — Неизвестная личность.** Без `_hi` отправка запрещена:
  `test_session_without_user_cookie_is_never_confirmed`, `test_send_is_blocked_when_session_has_no_user_cookie`.
- [x] **R2-P0.4 — Капча останавливает прогон.** `test_captcha_redirect_is_not_retried`,
  `test_redirect_to_captcha_stops_before_second_navigation_and_drain`, `test_forms.py`.
- [x] **R2-P0.5 — Анкета после submit не возвращается как незаполненная.**
  `test_inline_form_without_confirmation_is_not_queued_as_unfilled`,
  `test_unconfirmed_form_uses_last_slot_without_marking_applied`.

### P1 — данные, восстановление и эксплуатация

- [ ] **R2-P1.1 — Подтвердить восстановление описаний HH.** 15.12 — 260 из 18 147,
  остановка после 160 пустых подряд. Параллелизм карточек отделён от поиска и снижен до 5
  (`test_enrich_caps_simultaneous_card_requests`), предохранитель сохранён. Свежая проба:
  3 из 3 без кеша. Причина массового сбоя не доказана. На следующем штатном сборе
  сравнить долю полных описаний, причины пропусков и срабатывание остановки с 15.12.
- [x] **R2-P1.2 — Планировщик ждёт процесс.** Временная задача Windows: Running,
  IgnoreNew не создал дубль, `exit /b 7` вернул 7. Автотест: `test_windows_runtime.py`.
- [x] **R2-P1.3 — Код отказа не теряется.** `test_do_collect_maps_run_status_to_exit_code`,
  `test_all_does_not_analyze_after_a_failed_collect`; временный `.bat` сохранил код 7.
- [x] **R2-P1.4 — Обогащение только HH.** `test_hh_enrich_sources.py`: Getmatch не меняется
  с кешем и без него, в обычном режиме и с `--only-empty`.
- [x] **R2-P1.5 — Повреждённый источник не равен HH.** `test_parse_source_name`:
  `0`, `false`, `[]`, `{}` дают `unknown`; `None` и `""` остаются совместимыми со старым кешем.
- [x] **R2-P1.6 — Восстановление очереди.** До клика задание восстановимо, после возможной
  отправки требуется сверка. `test_restart_after_possible_send_does_not_repeat_click`,
  `test_restart_finishes_receipt_once_after_interrupted_commit`.
- [x] **R2-P1.7 — Параллельные метки.** `test_two_tabs_rejecting_different_vacancies_keep_both_rejections`,
  `marks.test.js` и `test_marks_lock.py`: точечное изменение и снятие, повтор после сбоя.
- [x] **R2-P1.8 — Таймаут не разрешает дубль.** `test_client_timeout_reports_unknown_and_retry_returns_the_same_operation`.
- [x] **R2-P1.9 — Локальные сутки и дробные секунды.** `test_crm.py`, `test_funnel.py`,
  `test_autoclick.py`: общий разбор журнала на Python 3.10.
- [ ] **R2-P1.10 — Проверить восстановление источников на штатном сборе.** Отдельные
  запросы, не итоги сбора: DevITJobs на `.com` — 1 250, Lever/jobgether — 3 916,
  Himalayas на смещении 5 780 — 20. Исправлен адрес, увеличен таймаут Lever,
  добавлен повтор пустой страницы Himalayas (`test_devitjobs.py`, `test_global_sources.py`).
  Hirify ограничивает анонимные запросы (429), ServiceNow отдаёт только две вакансии
  через SmartRecruiters. Повторять с учётом `retry_after`, сравнить свежие и перенесённые
  записи отдельно. Замеры и ограничения — [collect.md](collect.md).
- [x] **R2-P1.11 — Чекпойнты по обработанным чатам.** `test_sync_checkpoint.py`:
  кеш или ошибка на каждом сотом элементе не пропускают запись перед прерыванием.

### P2 — архитектура, интерфейс и тесты

- [x] **R2-P2.1 — Общая политика попыток.** `test_autoclick.py`, `test_forms.py`,
  `test_feed_apply_path.py`, `test_apply_worker.py`: бюджет, допуск, подтверждение,
  запрет прямого отклика при полном скользящем окне.
- [x] **R2-P2.2 — Один рендер при смене портала.** `main-facets.test.js`: сброс страны
  и точного города вместе с источником и счётчиком.
- [x] **R2-P2.3 — Офлайн-CRM.** `test_feed_build.py`, `main-offline-crm.test.js`:
  профильные статусы и время ответа, предупреждение в `file://` проверено в Chromium.
- [x] **R2-P2.4 — Windows CI.** Добавлена `windows-runtime`. Локально: `test_windows_runtime.py`,
  блокировки и watchdog, `pre-commit run venv-guard --all-files` с системным Python 3.14.
  Запуск GitHub Actions не проверялся.
- [x] **R2-P2.5 — Восстановление на файлах.** `test_commit_applied.py`, `test_marks_lock.py`:
  повторное открытие после прерванной записи.
- [x] **R2-P2.6 — Именованные интервалы.** `test_captcha_guard.py`, `test_apply_worker.py`,
  `main-apply.test.js`: переходы, ожидание результата, обновление ленты.

### DWH — отдельный контур

- [x] **R2-DWH.1 — Один снимок на запуск Airflow.** `test_snapshot.py`: 11 сценариев,
  включая замену экспорта, повреждение равной длины, несовпадение сводок и неполный запуск.
  Проверено на временных файлах без перезаливки живых БД.
- [x] **R2-DWH.2 — Вакансии без города.** `test_bi_dashboards.py`: общий бакет «не указана»,
  полное распределение и детерминированный топ при равных значениях.

### Идеи продукта — высокая ценность

Сложность указана в скобках. Это отдельные пользовательские возможности, не условия
закрытия технических исправлений.

- [x] **IDEA.1 — Сохранённые наборы фильтров (низкая).** 16.12: `main-presets.test.js`
  и Chromium — создание, восстановление после обновления страницы, изменение и удаление.
- [x] **IDEA.2 — Новые с последнего посещения (низкая).** 16.12: `main-new.test.js`,
  `main-new-first-visit.test.js`, Chromium с IndexedDB: первый визит задаёт базу, после
  добавления второй вакансии фильтр оставляет только её.
- [x] **IDEA.3 — Объяснение процента совпадения (16.12.2026).** Нажатие на процент
  раскрывает формулу, совпадения и пробелы из расчёта оценки (`view.js::matchExplainHTML`).
  Проверки: `resume.test.js`, `view.test.js`, раскрытие с клавиатуры в Chromium.
- [x] **IDEA.4 — Центр здоровья источников (16.12.2026).** «Обзор поиска → Источники»:
  успешный сбор и сохранённый срез, переносы, описания, ошибки и синхронизация профилей.
  История последних 50 сборов пополняется со следующего `collect` (`health.py::health_history`).
  Проверки: `test_health.py`, `health.test.js`, `test_collect_pipeline.py`.
- [x] **IDEA.5 — История изменения вакансии (16.12.2026).** Первое и последнее
  наблюдение, изменения зарплаты и стека, обновления публикации, выпадения и возвраты
  (`vacancy_history.py::record_run`). Сбой источника не считается снятием.
  Проверки: `test_vacancy_history.py`, `history.test.js`, Chromium.
- [x] **IDEA.6 — Ручная проверка спорных откликов (16.12.2026).** «Обзор поиска →
  Сверка откликов»: подтвердить уже отправленный отклик либо снять резерв без квитанции.
  `review.py::resolve_review` не отправляет отклики. Проверки: `test_review.py`,
  `review.test.js`, `test_server_socket.py`, повтор и устаревшая вкладка на втором профиле.
- [x] **IDEA.7 — Kanban собеседований (16.12.2026).** Шесть этапов, контакты,
  ожидания, заметки и следующий шаг. Отдельное хранение, защита от устаревших правок
  (`kanban.py::update`). Проверки: `test_kanban.py`, `kanban.test.js`, `test_server_socket.py`, Chromium.
- [x] **IDEA.8 — Аналитика эффективности резюме (16.12.2026).** «Обзор поиска →
  Эффективность резюме»: общий период, размер выборки, ответы, приглашения и статусы.
  Доли только для сопоставимых ролей, опыта и графика (`analytics.js::renderAnalytics`).
  Проверки: `analytics.test.js`, сравнение двух профилей в Chromium.
- [x] **IDEA.9 — Смысловые дубли между порталами (16.12.2026).** «Обзор поиска →
  Дубли»: причины совпадений, оригиналы, разделение и возврат. Группировка после фильтров.
  Проверки: `test_similarity.py`, `test_collect_pipeline.py`, `test_feed_build.py`,
  `duplicates.test.js`, `model.test.js`, `skills.test.js`, Chromium.
- [x] **IDEA.10 — Анализ пробелов в навыках (16.12.2026).** Для выбранной роли —
  прирост по фильтру «По резюме» на каждый навык и общий итог без повторов ID.
  Проверки: `skills.test.js`, `resume.test.js`, смена направления в Chromium.

## Архив — статус на 03.12.2026

- На момент ревью пункты считались закрытыми, включая **P1.7**. После `--login` подтверждены
  **3 реальных отклика** (`139559473`, `139261280`, `140110462`) — внесены в
  `marks.json`/`applied_log.jsonl`, квота 48. `140114980` не отправлен (форма), `139902643` — SKIP.
- Проверки: pytest `3507 passed, 6 skipped`; frontend `370 passed`; dwh `245 passed`;
  ruff/mypy чистые; живой feed: `hh` скрывает страны, у `hirify` скрыто 237 из 341,
  `hiddenVisible=0`, подпись «Не указано (N)» заполнена.
- `UNCONFIRMED` при последующем «Вы откликнулись» разобран в R2-P0.1 выше.

---

## P1 — блокирующее

- [x] **P1.1 — Страны внутри выбранного портала не скрываются.**
  `src/feed/main.js::syncCountryOptions` ставит `label.hidden`, но
  `templates/feed.css.j2` задаёт `.lang-label { display: inline-block }`, и авторский
  `display` перебивает UA-правило `[hidden]`. Живая проверка: `hirify` — 341 страна,
  237 помечены `hidden`, все 237 всё ещё видны; клик по недоступной стране даёт
  «0 из 152 130».
  **Готово:** `.lang-label[hidden] { display: none; }`; тест на computed display и на
  отсутствие недоступной страны в выдаче после смены портала.

- [x] **P1.2 — Провальный сбор обнуляет базу санити-гейта.**
  `hrwork/application/collect.py::_run_prior_counts` исключает только `RUN_SKIPPED`.
  Отчёт `failed` содержит `fresh=0, carried=0, saved=False`, а
  `_prior_by_source` предпочитает его `cache_meta.json`. Следующий прогон видит
  `prior=0` и не ловит просадку источника; кеш перезаписывается без его записей.
  **Готово:** `failed`/`saved=False` не становится базой (фолбэк на meta/`prior`);
  двухпрогонный тест: полностью упавший прогон → частично деградировавший → старые
  записи сохранены.

- [x] **P1.3 — `hh.py enrich` стирает `countries` (и может терять `employment`).**
  `hrwork/infrastructure/sources/hh.py::_rebuild_techs` вызывает `build_vacancy` без
  `countries`; `hh.py::enrich` передаёт в enrich **все** записи кеша. `_to_dict` пишет
  `_countries`, поэтому один документированный `enrich` обнуляет страны у не-HH записей
  (в кеше ~33k обогащённых записей с этой осью).
  **Готово:** `_rebuild_techs` сохраняет `countries=v.countries` и `employment`; тест
  round-trip «не-HH запись → enrich → `_countries` не изменились».

- [x] **P1.4 — Форм-дренаж не сверяет личность HH-сессии.**
  `hrwork/application/apply/forms/forms.py::run` и `::sweep` проверяют только
  `browser._session_state == LOGGED_IN`, но не зовут
  `account_session.verify_session()`, в отличие от `autoclick.run` и `ApplyWorker`.
  Чужой профиль может отправить анкеты от main и записать их как main.
  **Готово:** проверка личности до первой навигации/сабмита в обоих путях; тест
  «foreign session → `submitted == 0` и нет записи в журнале».

- [x] **P1.5 — Неполный тормоз `UNCONFIRMED`.**
  `hrwork/application/apply/autoclick.py::_drain_pending` не ведёт
  `unconfirmed_streak`; `_apply_batch` сбрасывает его на `FORM`/`ALREADY`, хотя эти
  исходы ничего не отправили. Дренаж после батча может продолжать кликать при потолке HH.
  **Готово:** отдельный счётчик и остановка после
  `APPLY_UNCONFIRMED_STREAK_MAX` в дренаже; сброс только на `APPLIED` (skip-streak
  можно оставить на `FORM`/`ALREADY`); тест на чередование `FORM`/`UNCONFIRMED`.

- [x] **P1.6 — `apply_one` действует на странице после неудачной навигации.**
  `autoclick.py::apply_one` игнорирует результат `browser._goto`; `browser.py::_goto`
  после исключения `page.goto` может увидеть `_HH_ROOT` **старой** страницы и вернуть
  `True`. Тогда можно пометить новый id как `ALREADY` или кликнуть по предыдущей
  вакансии и записать её под новым id.
  **Готово:** `if not _goto(...): return SKIP` плюс проверка, что URL/идентификатор
  страницы соответствует `cand`; тест с падающим `goto` и старой страницей.

- [x] **P1.7 — Живой прогон apply после правок P1.4–P1.6.**
  Первый `--apply-limit 1` дал 4 `UNCONFIRMED`, потому что сессия считалась залогиненной,
  а на самом деле вела на `/account/login`; это исправлено (`_ANON_MARKERS` видит
  `a[href*="/account/login"]`). После ручного `--login` страницы отклика подтвердили
  **3 реальных отклика**: `139559473`, `139261280`, `140110462` — все внесены в
  `marks.json`/`applied_log.jsonl`, квота поднята до 48. `140114980` не отправлен
  (форма с вопросами), `139902643` — SKIP. Остаточное наблюдение: исход всё ещё был
  `UNCONFIRMED` до проверки страницы; отдельный follow-up — улучшить подтверждение.

---

## P2 — UI/UX

- [x] **P2.1 — Чипы стран не показывают checked/focus.**
  `templates/feed.html.j2` вкладывает `<input>` внутрь `<label class="lang-label">`,
  а CSS использует sibling-селекторы `input:checked + .lang-label` и
  `:focus-visible + .lang-label`. Выбранная страна визуально не отличается от
  невыбранной; фокус не виден.
  **Готово:** разметка как у `chip_grid` (`input` + `label[for]`) или `:has(...)`
  правила; тест на checked/focus.

- [x] **P2.2 — «Не указано» даёт пустую активную подпись.**
  `src/feed/main.js::PICK_SUMMARIES` склеивает сырые `value`; у пункта `value=""`,
  поэтому summary пустой, но с классом `active`; вместе со страной появляется
  висячая запятая.
  **Готово:** summary строится по label, `""` → «Не указано»; тест на одиночный и
  смешанный выбор.

- [x] **P2.3 — Выпадашка стран без ограничения высоты.**
  `.pick-sel > .multi-sel-body` не имеет `max-height`/`overflow`; при 341 стране
  высота 2273 px, документ растягивается на несколько экранов.
  **Готово:** `max-height: 60vh; overflow-y: auto;` (или эквивалент) и проверка
  скролла при открытии на узком окне.

- [x] **P2.4 — `hideApplied` не перерисовывает список после ручной метки.**
  `main.js::setStatus` делает `store.update({ marks }, false)`, а
  `model.js::filterVacancies` читает `f.marks`; карточка остаётся на месте до
  следующего фильтра/тика оверлея.
  **Готово:** при `hideApplied` — уведомляемый update; тест «метка applied → карточка
  исчезла, счётчик совпал».

- [x] **P2.5 — Disabled «Скрыть откликнутые» выглядит активной.**
  `hideAppliedBtn.disabled = mine`, но у `.sched-btn` нет `:disabled`-стиля; hover
  продолжает красить кнопку.
  **Готово:** `.sched-btn:disabled { opacity: .45; cursor: default; }` и нейтрализация
  hover.

- [x] **P2.6 — `feed-desc.js` не версионируется.**
  `src/feed/marks.js::loadDescriptions` вставляет `<script src="feed-desc.js">` без
  `?v=`, хотя `feed.css`/`feed-data.js`/`feed.js` уже версионируются. После пересборки
  старый lazy-файл даёт «Описание не собрано».
  **Готово:** `FEED_VERSION`/`feed_js_version` прокинут и в `feed-desc.js`.

- [x] **P2.7 — Наблюдаемость country coverage из спеки R2 не реализована.**
  `docs/spec-feed-filters.md` требует лог покрытия и «Не указано (N)»; в
  `hrwork/presentation/views/feed.py` лога нет, в шаблоне число не выводится.
  **Готово:** лог количества записей без стран (по источникам) + число в пункте, или
  явно зафиксированный отказ от требования в спеке.

---

## P2 — данные и домен

- [x] **P2.8 — `detect_text` не сохраняется в raw.**
  `domain/parsing.py::build_vacancy` детектит техы/роль/занятость по полному тексту
  карточки, но `parse_vacancy` восстанавливает его как `name + requirement` (часто
  сниппет 600 символов). При смене `DETECT_SIG`/`EMPLOYMENT_SIG` повторная детекция
  меняет результат: по замеру ревьюера 21 770 записей (14.3%) меняют техы, 4 804 —
  роль. Это нарушает инвариант из `docs/errors.md` (10.08.2026).
  **Готово:** писать точный `_dt` в raw, `parse_vacancy` читает его с фолбэком на
  `requirement`; тест «полный текст переживает save/load».

- [x] **P2.9 — Профиль не валидирует типы списков.**
  `config.py::_profile_list` на строку вместо списка возвращает `[]`. Для
  `apply_roles` это даёт `APPLY_ROLE_SET = frozenset()` → отсекается весь пул;
  `developer_title_words` строка компилируется в `(?!)`. Нужно падать/возвращать
  `None` на malformed значении, а не в состояние «разрешено ничего».
  **Готово:** type-aware валидация `core`, `core_wide`, `stack_tiers`, `exp_ids`,
  `apply_roles`, `developer_title_words`; тесты на строку вместо списка и на опечатку
  в названии технологии.

- [x] **P2.10 — `SourceOutcome.enriched` считает заглушки полными описаниями.**
  `application/collect.py::_outcomes` использует `r.enriched or r.description_html`;
  hirify/talanto всегда кладут meta-header/tldr. Отчёт показывает 34 173/34 173 и
  59 388/59 388 enriched при реальном покрытии значительно ниже.
  **Готово:** считать только `r.enriched`; тест на запись с tldr и без полного текста.

- [x] **P2.11 — Hirify: page size и max_pages не соответствуют API.**
  `HIRIFY_PER_PAGE=100` и комментарий «потолок 100» противоречат живому логу: ~15
  записей на страницу, `max_pages=2000` упирается молча, хвост теряется, а 429
  приходит до enrich. Нужен реальный page size, предупреждение об упоре в лимит и
  учёт квоты 300 запросов.
  **Готово:** измеренный размер страницы/потолок в конфиге, `WARNING` при
  `max_pages`, тест на неполный список.

- [x] **P2.12 — SmartRecruiters повторяет один и тот же detail-window.**
  `smartrecruiters.py::_attach_details` тратит `ENRICH_MAX` на первые 300 записей
  в порядке бордов, не использует `storage.load_desc_cache` и обрывается по 60 с;
  описания первых ~80 карточек запрашиваются каждый прогон, хвост не обогащается.
  **Готово:** прогнать через `enrich_with_cache`/персистентный курсор; тест на второй
  прогон без повторных запросов.

- [x] **P2.13 — Пустой Djinni RSS считается успешным нулём.**
  `sources/djinni.py::collect` возвращает `[]` при пустом фиде; гейт не переносит
  записи, источник молча исчезает из кеша.
  **Готово:** пустой фид → `ListIncomplete`/ошибка источника; тест на пустой XML.

- [x] **P2.14 — Форм-дренаж игнорирует rolling 24h cap.**
  `forms.py::run` проверяет только `applied_today()`, но не
  `quota.applied_in_window`/журнал; ручной `hh.py forms` может отправить больше
  `HH_APPLY_ROLLING_CAP`. Это отдельный P2 от P1.4/P1.5.
  **Готово:** тот же расчёт `rolling_room`, что в `_drain_pending`; тест «окно полно →
  submitted == 0».

- [x] **P2.15 — `Vacancy.source` остаётся строкой.**
  `candidates.py::pick_candidates` и `dry_pool.py` сравнивают `source` с `"hh"`;
  опечатка в адаптере тихо убирает портал из автоотклика.
  **Готово:** `SourceName`/`Literal` на границе config↔domain, без тотального
  enum-рефакторинга.

- [-] **P2.16 — Salary gross→net.** Перенесено в P3.2: сейчас gross-строк в кеше нет,
  это не P2 до появления такого источника.

---

## P2 — архитектура, DRY, YAGNI

- [x] **P2.17 — Обойти `vacancy_repository()` напрямую.**
  `collect.py::run_collect`, `hh.py::enrich`, `hh.py::analyze` создают
  `JsonVacancyRepository()` сами, хотя `repository.py::vacancy_repository` объявлен
  единственной точкой создания. После смены бэкенда сбор продолжит писать JSON, а
  читатели уйдут в другую базу.
  **Готово:** все вызовы через фабрику; тест на подмену репозитория.

- [x] **P2.18 — `files.py::save_raw` — мёртвый второй писатель кеша.**
  Вызовов нет, но `docs/storage.md` его рекламирует; он обходит
  `JsonVacancyRepository::_to_dict`.
  **Готово:** удалить функцию, экспорт и абзац в `docs/storage.md`.

- [x] **P2.19 — Тест-обёртки гейта в `hh.py`.**
  `hh.py::_degraded_source` и `_prior_source_counts` не имеют production-вызовов;
  тесты защищают старую семантику, а не реальный `collect`. Удалить и перенацелить
  тесты на `collect.is_source_collapsed`/`_prior_by_source`.

- [x] **P2.20 — `syncRestoredSelects` дублирует `SELECT_GROUPS`.**
  `main.js` хранит две таблицы id→ключ состояния; новое поле в `SELECT_GROUPS`
  не синхронизируется после reload. Свести к одной таблице.

- [x] **P2.21 — Разъехавшийся no-place словарь.**
  `domain/country.py::_NO_COUNTRY`, `talanto._NO_PLACE_LABELS`,
  `getmatch._NO_PLACE_LABELS`, `weworkremotely._ANYWHERE`, inline
  `jobicy == "anywhere"`; один ярлык может попасть в city, но не в country.
  **Готово:** один доменный предикат/VO для «места нет», адаптеры используют его.

- [x] **P2.22 — Документы описывают снятый инвариант гейта.**
  `docs/errors.md` («любой блокирует перезапись кеша»), `docs/collect.md`,
  `base.py::ListIncomplete` и комментарий `COLLECT_*` говорят о старом
  whole-cache-freeze, хотя действует per-source carry.
  **Готово:** переписать на мягкий per-source гейт; сослаться на
  `collect.run_collect`.

---

## P2 — тесты и регрессии

- [x] **P2.23 — Нет теста исключения `apply_one` внутри `_apply_batch`.**
  Все batch-тесты стабят `apply_one` исходом; удаление `try/except` в
  `autoclick.py::_apply_batch` оставит suite зелёным.
  **Готово:** первая карточка бросает, вторая `APPLIED`; батч продолжается, журнал/
  сводка фиксируют успех.

- [x] **P2.24 — Нет теста `records + partial_error => degraded`.**
  Producer-тесты hirify 429 проверяют флаг, но не ветку
  `collect.py::_outcomes`; удаление degraded-сигнала не ловится.
  **Готово:** stub-источник возвращает запись и `partial_error/enrich_error`;
  `status == "degraded"`, `error` непустой, записи сохранены.

- [x] **P2.25 — Нет теста стран в feed payload/HTML.**
  `test_feed_build.py` проверяет только пустой случай у hh; баг «все страны пустые»
  проходит.
  **Готово:** запись с `Country("Германия")`, `Country("Польша")`; литеральная
  проверка поля карточки и чекбоксов в `feed.html`.

- [x] **P2.26 — Нет теста wiring `main.js` для фасетов.**
  `syncCountryOptions`, `syncCityOptions`, `syncRestoredSelects` не импортируются;
  удаление сброса стран/городов не ловится.
  **Готово:** DOM-stub по образцу `view.test.js`, смена `source` и проверка store/
  datalist.

- [x] **P2.27 — Drain-тесты читают живой журнал.**
  `test_feed_apply_path.py` не подменяет `followup.APPLIED_LOG_FILE`/
  `taken.taken_by_others`; на машине с полным rolling-окном тест падает, а clamp
  не проверяется.
  **Готово:** изолированный журнал и тест «окно полно → tried пуст».

- [x] **P2.28 — 429-тест hirify не проверяет `raise_on_rate_limit`.**
  Тесты стабят выше `_curl_json`, поэтому удаление флага не ловится; 429 снова
  становится обычным `None`.
  **Готово:** транспортный stub возвращает 429, проверяется одна попытка и
  литеральный `partial_error`.

- [x] **P2.29 — Цикл по `SOURCES` вместо `parametrize`.**
  `tests/backend/presentation/test_server.py::test_search_page_options_cover_every_configured_source`
  перебирает источники с assert внутри; при падении не видно, какой именно.
  **Готово:** `@pytest.mark.parametrize("src", SOURCES)`.

- [x] **P2.30 — Нет двухпрогонного теста гейта после failed-сбора.**
  `test_collect_guard.py::test_all_sources_failing_does_not_overwrite_cache`
  останавливается после первого прогона; класс P1.2 не покрыт.
  **Готово:** failed-прогон → частичный прогон → старые записи источника в кеше.

- [x] **P2.31 — Нет теста форм-дренажа на rolling cap.**
  `test_forms.py` проверяет только дневной счётчик; P2.14 не покрыт.
  **Готово:** полное окно/журнал впереди счётчика → `submitted == 0`.

---

## P2 — `dwh_demo`

- [x] **P2.32 — Integration FX-фикстура перекрыта autouse unit-фикстурой.**
  `dwh_demo/conftest.py::_fx_rates_are_synthetic` не отключается на integration;
  `tests/fixtures/fx_rates.json` не читается, BYN-ожидания совпадают только с
  synthetic-курсом.
  **Готово:** integration освобождён от подмены или FX_FILE-путь удалён; тест
  действительно читает файл.

- [x] **P2.33 — `REMOTE_CITY` ссылается на несуществующий guard-тест.**
  `dwh_demo/etl/domain.py` обещает
  `test_remote_city_sentinel_matches_parent_domain`, но теста нет; при изменении
  родительского sentinel «Remote» снова попадёт в city dimension.
  **Готово:** добавить guard через `_parent_literal` или убрать обещание.

- [x] **P2.34 — `upsert_dashboard` игнорирует HTTP-статус.**
  `dwh_demo/bi/client.py` не проверяет `st` у GET detail и PUT архивации; 404/500
  даёт `AttributeError` или дубли карточек при «успешном» provisioning.
  **Готово:** проверка статусов и явная ошибка.

- [x] **P2.35 — PG/CH «Города» выбирают разные наборы.**
  `dwh_demo/bi/dashboards/comparison.py`: PG mart содержит bucket «не указана»,
  CH — `WHERE isNotNull(city)`; карточки показывают разные 15 строк.
  **Готово:** одинаковый coalesce/group by или явное исключение bucket.

- [x] **P2.36 — `FakeMetabase` не различает engine/db_id.**
  `dwh_demo/tests/test_bi_dashboards.py` возвращает 1 для любого engine; карточка
  с SQL не того диалекта проходит тесты.
  **Готово:** разные id по (name, engine), запись (db_id, sql, name), проверка
  маркеров диалекта.

- [x] **P2.37 — `search_demo` использует сетевой rate loader.**
  `dwh_demo/search_demo/load.py` зовёт родительский `get_rates()` с hardcoded fallback
  RUB 90, хотя `etl/rates.py` создан для offline-курсов; на свежем клоне без сети
  зарплаты получают выдуманный курс.
  **Готово:** `etl.rates.load_rates`/`FX_FILE`, без сетевого fallback.

---

## P3 — уборка и мелкие риски

- [x] **P3.1 — Закрыть `resolve` для страны/города после reload.**
  `syncCountryOptions` снимает выбранные значения, но не восстанавливает `cb.checked`
  из стора; браузерное восстановление чекбоксов может расходиться с summary.

- [x] **P3.2 — `Salary` gross→net.**
  `build_vacancy` принимает `Salary` как есть, а `_to_dict` всегда пишет `gross: False`;
  gross-адаптер молча завысит медианы на 13%. Включать при появлении источника с
  gross-вилкой.
  **Готово:** `.net()` в `build_vacancy` или явный gross-флаг в схеме; тест gross→net.

- [x] **P3.3 — `docs/feed.md` / `spec-feed-filters.md` синхронизировать с фактическим
  поведением фасета** (скрытие стран, «Не указано», кэш-версия).

- [x] **P3.4 — `for`-циклы в тестах:** после P2.29 перепроверить оставшиеся 40
  вхождений; не трогать threads/AST/property/fixture-подготовку — это не нарушения
  правила параметризации.

---

## Сделано / снято

- [x] **2026-12-01 — `[hidden]` для `.filter-group`.** Группа стран при `hh` скрывается;
  проверено computed display.
- [x] **2026-12-01 — cache-busting `feed.css`/`feed-data.js`/`feed.js`.**
  `feed.js?v=<mtime>` и `feed.css?v=<mtime>` отдаются сервером.
