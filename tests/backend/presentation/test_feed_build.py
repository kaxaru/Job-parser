"""Структурные тесты сборки ленты (build_feed) -> payload feed-data.js.

Отдельно от test_sanitize.py (тот про XSS-санитайзер): здесь проверяем, что сборщик
эмитит ожидаемые JS-глобалы и что карточные поля вакансии переживают round-trip
Python -> JSON -> feed-data.js. Всё in-memory: репозиторий, store, FX-курсы и esbuild
подменены, поэтому ни сети, ни браузера, ни записи в реальный data/.
"""
import json
import re
from dataclasses import replace

import pytest

from hrwork.domain.country import Country
from hrwork.domain.experience import Experience
from hrwork.domain.models import Vacancy
from hrwork.domain.role import Role
from hrwork.domain.salary import Salary
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.storage import VacancyRecord, followup
from hrwork.presentation.views import feed

# FX-курсы (per-USD) фиксируем -> тесты гермётичны, без сети. USD 1:1, RUB 100.
_FX = {"USD": 1.0, "RUB": 100.0, "EUR": 0.9}
# Метка сбора (cache_meta.json::collected_at) — ФИКСИРОВАННАЯ: иначе бандл везёт возраст
# кеша запускающего, и «свежий срез» на машине с трёхдневным кешем означал бы разное.
# 2026-02-12 06:40 UTC — произвольный момент, важна только его неизменность.
_COLLECTED_AT = 1_770_878_400.0
_MARKS = {"v1": "applied"}
_STATUSES = {"v1": {"main": "INVITATION"}}     # у v1 есть статус работодателя из чата
_FORMS = {"v2": {"name": "Аналитик данных"}}   # v2 — вакансия-опросник (нужна форма)
# v1 — форма протухла при свипе (status=empty) -> карточка гасится как «не актуальна»
_FORM_CACHE = {"v1": {"status": "empty"}, "v2": {"status": "ok"}}
# Переписка по v1: живой ответ HR — последний НЕ наш и НЕ ботовый (04.07 11:00). Бот пишет
# позже (10.07), наше сообщение — между: оба в `hr_ts` попадать не должны.
_CHATS = {
    "v1": {"messages": [
        {"text": "Ваш отклик зарегистрирован", "ts": "2026-07-10T08:00:00+03:00", "bot": True},
        {"text": "Здравствуйте! Расскажете о себе?", "ts": "2026-07-02T09:00:00+03:00"},
        {"text": "Да, конечно", "ts": "2026-07-03T10:00:00+03:00", "mine": True},
        {"text": "Когда вам удобно созвониться?", "ts": "2026-07-04T11:00:00+03:00"},
    ]},
}


def _live_crm_tripwire(*_args, **_kwargs):
    """Растяжка на ЖИВОЕ CRM-состояние: сборка ленты обязана читать только подменённое.

    ИНЦИДЕНТ-КЛАСС «второй держатель зависимости» (аудит 08.08.2026, находка 59): фикстура
    подменяла четыре метода `store`, а `feed.py::_last_hr_replies` ходил в пятый —
    `store.chat_messages()`, — и поле `hr_ts` считалось из переписки ЗАПУСКАЮЩЕГО."""
    raise AssertionError("build_feed прочитал живой data/chat_messages.json — "
                         "подмена feed.store.chat_messages потеряна")


class _Repo:
    """Заглушка vacancy_repository: отдаёт готовые записи вместо чтения файла."""

    def __init__(self, records):
        self._records = records

    def load(self):
        return self._records


def _record(vid, *, name, city, employer, source, mid, currency, exp, schedule,
            techs, role, url, desc="", req="", countries=()):
    v = Vacancy(
        id=vid, name=name, city=city, city_id="1",
        salary=Salary(mid, None, currency) if mid is not None else None,
        experience=Experience.from_code(exp),
        schedule=Schedule.from_code(schedule) or Schedule.OFFICE,
        techs=list(techs), role=role, employer=employer,
        created_at="2026-06-01T00:00:00+00:00", responses=7 if vid == "v1" else None,
        source=source,
        countries=Country.many(countries),
    )
    return VacancyRecord(vacancy=v, url=url, description_html=desc, requirement=req)


def _records():
    return [
        # remote -> remote_any=True; есть статус, нет формы; резюме-валюта RUR
        _record("v1", name="Python Backend", city="Москва", employer="Acme",
                source="hh", mid=200_000, currency="RUR", exp="between1And3",
                schedule="remote", techs=["Python", "Docker"], role=Role.BACKEND,
                url="https://hh.ru/vacancy/v1", desc="<p>Описание</p>", req="Требования"),
        # office + текст без маркеров -> remote_any=False; нет статуса, нужна форма; USD
        _record("v2", name="Аналитик данных", city="Санкт-Петербург", employer="Gamma",
                source="hirify", mid=3_000, currency="USD", exp="between3And6",
                schedule="fullDay", techs=["SQL"], role=Role.ANALYST,
                url="https://hirify.io/v2", desc="", req="Офисная работа"),
    ]


def _const(js_text: str, name: str):
    """Достать значение JS-константы `const NAME = <json>;` из feed-data.js -> Python-объект.
    json.dumps(ensure_ascii=False) не эмитит переносов -> каждая константа на своей строке."""
    prefix = f"const {name} = "
    for line in js_text.splitlines():
        if line.startswith(prefix):
            payload = line[len(prefix):]
            assert payload.endswith(";"), f"строка {name} без завершающей ;"
            return json.loads(payload[:-1])
    raise KeyError(name)


def _build_feed_files(out_dir, records=None, chats=None, statuses=None, **config_overrides):
    """Собрать ленту в `out_dir` с подменёнными зависимостями -> (feed-data.js, feed.html).

    Свой MonkeyPatch-контекст: фикстура `monkeypatch` функциональная и в модульную не годится.
    `config_overrides` — атрибуты модуля `feed` (константы конфига), чтобы проверять инжекцию
    настроек профиля, не трогая файл на диске.

    Подменяются держатели CRM-состояния (`crm.statuses/chat_messages`, `store.forms/
    form_cache/marks`) плюс растяжки на настоящие загрузчики: `feed.py::build_feed`
    читает статусы и переписку через `crm`, а старый вызов `store.chat_messages` обязан
    остаться недоступным."""
    data = out_dir / "data"
    records = _records() if records is None else records
    chats = {} if chats is None else chats
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(feed, "vacancy_repository", lambda: _Repo(records))
        mp.setattr(feed.crm, "statuses",
                   lambda: dict(_STATUSES if statuses is None else statuses))
        mp.setattr(feed.crm, "chat_messages", lambda: dict(chats))
        mp.setattr(feed.store, "forms", lambda: dict(_FORMS))
        mp.setattr(feed.store, "form_cache", lambda: dict(_FORM_CACHE))
        mp.setattr(feed.store, "marks", lambda: dict(_MARKS))
        mp.setattr(feed.store, "chat_messages", _live_crm_tripwire)
        mp.setattr(followup, "load_statuses", _live_crm_tripwire)
        mp.setattr(followup, "load_chat_messages", _live_crm_tripwire)
        mp.setattr(feed.rates, "get_rates", lambda: dict(_FX))
        # Живая data/cache_meta.json в тестах не читается — та же причина, что у CRM-стейта
        # выше: возраст среза у запускающего свой, а договор моста от него не зависит.
        mp.setattr(feed, "collected_at", lambda: _COLLECTED_AT)
        mp.setattr(feed.shutil, "which", lambda _name: None)   # esbuild off -> не собираем feed.js
        mp.setattr(feed, "DATA_DIR", data)
        mp.setattr(feed, "FEED_OUT", data / "feed.html")
        for name, value in config_overrides.items():
            mp.setattr(feed, name, value)
        feed.build_feed()
        return ((data / "feed-data.js").read_text(encoding="utf-8"),
                (data / "feed.html").read_text(encoding="utf-8"))


def _build_feed_data(out_dir, records=None, chats=None, statuses=None, **config_overrides):
    """Только текст feed-data.js (большинству тестов HTML не нужен)."""
    return _build_feed_files(out_dir, records, chats, statuses, **config_overrides)[0]


@pytest.fixture(scope="module")
def _feed_bundle(tmp_path_factory):
    """Текст feed-data.js: `build_feed` дорогой, поэтому собирается один раз на модуль."""
    return _build_feed_data(tmp_path_factory.mktemp("feed"), chats=_CHATS)


@pytest.fixture
def feed_globals(_feed_bundle):
    """Разобранный feed-data.js — СВОИ объекты на каждый тест.

    Раньше фикстура была модульной и раздавала одни и те же словари 40+ тестам: тест,
    поправивший карточку «чтобы проверить», молча менял вход соседям, а зависимость от
    порядка делала такую поломку невоспроизводимой (аудит 08.08.2026, находка 64).
    Разбор JSON заново стоит доли миллисекунды, сборка ленты — нет."""
    vac_list = _const(_feed_bundle, "VACANCIES")
    return {
        "text": _feed_bundle,
        "vacancies_by_id": {v["id"]: v for v in vac_list},
        "sal_max": _const(_feed_bundle, "SAL_MAX"),
        "saved_marks": _const(_feed_bundle, "SAVED_MARKS"),
        "fx_rates": _const(_feed_bundle, "FX_RATES"),
        "fx_alias": _const(_feed_bundle, "FX_ALIAS"),
    }


@pytest.mark.parametrize("case", ["портит карточку соседу", "обязан получить чистую"])
def test_feed_globals_are_rebuilt_for_every_test(case, feed_globals):
    """Каждый тест получает СВОИ словари, а не общий на модуль (находка 64).

    Первый случай портит имя вакансии, второй обязан увидеть исходное. Модульная фикстура
    раздавала одни и те же объекты 40+ тестам: «поправил карточку, чтобы проверить» молча
    меняло вход соседям, и поломка зависела от порядка запуска."""
    assert feed_globals["vacancies_by_id"]["v1"]["name"] == "Python Backend"
    feed_globals["vacancies_by_id"]["v1"]["name"] = "ИСПОРЧЕНО СОСЕДОМ"


@pytest.mark.parametrize("name", [
    "VACANCIES", "DUPLICATE_GROUPS_PY", "SAL_MAX", "SAVED_MARKS", "FX_RATES", "FX_ALIAS",
    "STATE_LABELS_PY", "RESUME_CORE_PY", "MARK_VALUES_PY",
    "CHAT_FROZEN_PY",
    # Код «бот-интервью» (единственный ЖЁЛТЫЙ фриз) — отдельный мост, а не вывод из набора:
    # литерал в JS переживал переименование в Python молча (аудит 2026-09-22, §3.2).
    "CHAT_BOT_INTERVIEW_PY",
    # Скоринг «% совпадения» (14.08.2026): ярусы стека, множители ролей и порог насыщения
    # ядра. До переделки веса стека были ЗАХАРДКОЖЕНЫ в resume.js — профилем не правились.
    # Presence-only по той же причине, что RESUME_CORE_PY: значения перекрываются
    # resume_profile.json запускающего. Дрейф КОДА ловят стражи дефолтов в test_feed_bridge.py.
    "RESUME_TIERS_PY", "RESUME_ROLE_FIT_PY", "RESUME_CORE_SAT_PY",
    # Язык — ПЕРВАЯ проверка скоринга (14.08.2026). Без неё «Ведущий разработчик 1С»
    # набирал 91 %: три ядровых попадания по базам давали насыщение, а 1С весом 0
    # растворялся в знаменателе. По кешу таких было 498 штук с баллом >= 70.
    "LANG_KEYS_PY", "RESUME_LANGS_PY", "RESUME_LANG_FIT_PY",
    # формат работы: подписи и «что считается удалёнкой» — из домена (Schedule), 08.08.2026.
    # RESUME_EXPS_PY здесь БОЛЬШЕ НЕТ: мост был мёртвым (жёсткий фильтр по грейду убран
    # 07.08, читателя в JS не осталось), а его вычисление роняло сборку на опечатке в
    # resume_profile.json::exp_ids — см. test_feed_survives_unknown_exp_id_in_profile.
    "SCHED_LABELS_PY", "REMOTE_LIKE_PY",
    # форма оформления: подписи ТК/самозанятый/ИП/ГПХ — из домена (Employment), 10.08.2026
    "EMP_LABELS_PY",
    # подписи кнопки «Откликнуться в фоне» (исход `ApplyOutcome` + транспорт `TransportStatus`),
    # 23.09.2026: единственный словарь ленты, живший без моста, — и `taken` уже разъехался.
    "APPLY_LABELS_PY",
    # PORTAL_SITES_PY добавлен 01.08.2026 и в этот список НЕ попал — страж отставал от
    # кода почти неделю (найдено аудитом 07.08). Он и есть мост подписей порталов в JS,
    # без которого talanto и getmatch подписывались как «hh.ru».
    "PORTAL_SITES_PY",
    # наборы состояний отклика — раньше JS решал сам через startsWith('DISCARD'),
    # и это расходилось с Python по DISCARD_BY_APPLICANT (аудит 07.08.2026)
    "DISCARD_STATES_PY", "INVITED_STATES_PY",
    # шаблоны писем ленты из resume_profile.json (08.08.2026): форк должен править письма
    # профилем, а не src/feed/cover.js. Пустой список -> cover.js берёт свои дефолты.
    "FEED_COVER_TEMPLATES_PY",
    # возраст среза (20.08.2026): метка сбора + порог протухания -> баннер «данные устарели».
    # Заведён после того, как санити-гейт трое суток отменял запись кеша, а лента при этом
    # пересобиралась каждый день из замороженного среза и выглядела живой.
    "COLLECTED_AT_PY", "STALE_HOURS_PY",
    # отчёт последнего сбора (29.11.2026): статус прогона, деградировавшие источники и их
    # `carried`/`error`. Возраст отвечает лишь «данные старые»; этот мост — «данные
    # НЕПОЛНЫЕ», и до него второй отказ сбора был виден только в logs/cron_collect.log.
    "COLLECT_STATUS_PY",
])
def test_feed_data_defines_expected_global(name, feed_globals):
    """Каждый глобал, от которого зависит JS-лента, обязан присутствовать в бандле.

    ПРИСУТСТВИЕ — не весь договор: мост, инжектящий `{}` вместо словаря, этот тест
    оставлял бы зелёным (аудит 09.08.2026). ЗНАЧЕНИЕ каждого моста проверяется отдельными
    тестами литералами ниже (`test_state_labels_bridge_*`, `test_portal_sites_bridge_*`,
    `test_response_state_sets_bridge_*`, `test_schedule_bridge_*`, `CHAT_FROZEN_PY`,
    `MARK_VALUES_PY`, `FEED_COVER_TEMPLATES_PY`, `SAL_MAX`, `FX_*`). Presence-only остаётся
    у `RESUME_CORE_PY`: он читается из `resume_profile.json` запускающего, и литерал
    проверял бы чужое резюме, а не договор проекта (та же причина, по которой его нет
    в `test_feed_bridge.py`)."""
    assert f"const {name} = " in feed_globals["text"]


def test_exact_duplicates_retain_independent_links_fields_and_descriptions(tmp_path):
    primary = _records()[0]
    copy = replace(primary, vacancy=replace(primary.vacancy, id="habr_9", source="habr", city="Тула"),
                   url="https://career.habr.com/vacancies/9", description_html="<p>Второй оригинал</p>")
    payload = _build_feed_data(tmp_path, records=[replace(primary, copies=(copy,))])
    assert [(v["id"], v["url"], v["city"]) for v in _const(payload, "VACANCIES")] == [
        ("v1", "https://hh.ru/vacancy/v1", "Москва"),
        ("habr_9", "https://career.habr.com/vacancies/9", "Тула"),
    ]
    assert [g["ids"] for g in _const(payload, "DUPLICATE_GROUPS_PY")] == [["v1", "habr_9"]]
    descriptions = (tmp_path / "data" / "feed-desc.js").read_text(encoding="utf-8")
    assert '"habr_9": "<p>Второй оригинал</p>"' in descriptions


@pytest.mark.parametrize("other_portal,expected", [
    ("talanto", [["v1", "talanto_2", "hirify_1"]]),
    ("hirify", [["v1", "hirify_1"]]),
])
def test_combining_exact_and_similar_preserves_same_portal_posts(tmp_path, other_portal, expected):
    base = _records()[0]
    primary = replace(base, vacancy=replace(base.vacancy, name="Python-разработчик"))
    copy = replace(primary, vacancy=replace(primary.vacancy, id="hirify_1", source="hirify"))
    other = replace(base, vacancy=replace(base.vacancy, name="Python Developer",
                                         source=other_portal, id=other_portal + "_2"))
    text = _build_feed_data(tmp_path, records=[replace(primary, copies=(copy,)), other])
    assert [g["ids"] for g in _const(text, "DUPLICATE_GROUPS_PY")] == expected


def test_globals_guard_covers_every_injected_const(feed_globals):
    """Список выше не должен отставать от `feed.py::build_feed`.

    Именно это и произошло с `PORTAL_SITES_PY`: глобал появился в коде, а страж его не знал,
    и «каждый глобал обязан присутствовать» проверялось для десяти из одиннадцати. Считаем
    фактические `const` в бандле и сверяем с числом случаев параметризации."""
    import re
    actual = set(re.findall(r"^const ([A-Z_]+) = ", feed_globals["text"], re.M))
    guarded = set(
        test_feed_data_defines_expected_global.pytestmark[0].args[1]  # type: ignore[attr-defined]
    )
    assert actual == guarded, f"не под стражем: {sorted(actual - guarded)}"


def test_feed_cover_templates_injected_from_profile(tmp_path):
    """Письма ленты правятся `resume_profile.json`, а не `src/feed/cover.js`: форк с другим
    резюме не должен трогать исходник (08.08.2026). В JSON нельзя положить функцию, поэтому
    едут СТРОКИ с подстановками, а оборачивает их `cover.js::coverTemplates()`."""
    js = _build_feed_data(tmp_path, FEED_COVER_TEMPLATES=["Здравствуйте! Вакансия {role}{company}."])
    assert _const(js, "FEED_COVER_TEMPLATES_PY") == ["Здравствуйте! Вакансия {role}{company}."]


def test_feed_cover_templates_empty_without_profile(tmp_path):
    # ключа в профиле нет -> пустой список -> cover.js берёт свои дефолты, поведение прежнее.
    # Значение задаём явно: иначе тест читал бы профиль запускающего и падал бы у того,
    # кто свои шаблоны как раз настроил.
    js = _build_feed_data(tmp_path, FEED_COVER_TEMPLATES=[])
    assert _const(js, "FEED_COVER_TEMPLATES_PY") == []


def test_frozen_chat_kinds_injected_from_python(feed_globals):
    # тупиковые виды чата — единый источник в chat_class.FROZEN_KINDS; хардкод 'ack' в JS
    # разъезжался бы с Python (в ленте он был в трёх местах). Ожидаемое — литерал, а не
    # list(FROZEN_CODES): иначе тест повторил бы реализацию и прошёл при любой её ошибке.
    assert _const(feed_globals["text"], "CHAT_FROZEN_PY") == ["ack", "bot_interview"]


def test_bot_interview_code_injected_from_python(feed_globals):
    """Код ЖЁЛТОГО фриза едет отдельным мостом — литерал, а не вывод из набора.

    `cardTone` и `view.js::chatBadge` красят «интервью с ботом» жёлтым по СРАВНЕНИЮ с этим
    кодом. Набор `CHAT_FROZEN_PY` отвечает лишь «тупик»: переименуй `ChatKind.BOT_INTERVIEW`
    в Python — набор обновится, а захардкоженный литерал в JS нет, и жёлтый тон пропадёт
    молча (аудит 2026-09-22, §3.2)."""
    assert _const(feed_globals["text"], "CHAT_BOT_INTERVIEW_PY") == "bot_interview"


@pytest.mark.parametrize("vid, field, expected", [
    ("v1", "name", "Python Backend"),
    ("v1", "url", "https://hh.ru/vacancy/v1"),
    ("v1", "employer", "Acme"),
    ("v1", "city", "Москва"),
    ("v1", "sal_from", 200_000),
    ("v1", "sal_mid", 200_000),
    ("v1", "currency", "RUR"),
    ("v1", "exp", "1–3 года"),          # Experience.label (EXP_LABELS['between1And3']) — ПОКАЗ
    ("v1", "exp_id", "between1And3"),   # Experience.hh_id — КОД для чипов и скоринга resume.js
    ("v1", "schedule", "remote"),
    ("v1", "countries", []),              # у hh страны найма нет — пустой список
    ("v1", "techs", ["Python", "Docker"]),
    ("v1", "remote_any", True),         # schedule=remote
    ("v1", "role", "Backend"),
    ("v1", "resp", 7),
    ("v1", "status", "INVITATION"),     # основной профиль; полная карта — statusByAcct
    ("v1", "statusByAcct", {"main": "INVITATION"}),
    ("v1", "needs_form", False),
    ("v1", "form_dead", True),          # свип: status=empty -> не актуальна
    ("v1", "source", "hh"),
    ("v2", "sal_mid", 3_000),
    ("v2", "currency", "USD"),
    ("v2", "exp", "3–6 лет"),
    ("v2", "exp_id", "between3And6"),
    ("v2", "schedule", "fullDay"),
    ("v2", "remote_any", False),        # office + текст без маркеров удалёнки
    ("v2", "role", "Аналитик"),
    ("v2", "resp", None),
    ("v2", "status", None),             # нет чата -> статуса нет
    ("v2", "needs_form", True),         # v2 в store.forms
    ("v2", "form_dead", False),         # кеш ok -> живая
    ("v2", "source", "hirify"),
    # ts последнего ЖИВОГО ответа HR: ботовый (10.07) и наш (03.07) не считаются
    ("v1", "hr_ts", "2026-07-04T11:00:00+03:00"),
    ("v1", "hrByAcct", {"main": "2026-07-04T11:00:00+03:00"}),
    ("v2", "hr_ts", ""),                # переписки нет
    ("v2", "hrByAcct", None),
])
def test_vacancy_card_field_survives_roundtrip(vid, field, expected, feed_globals):
    assert feed_globals["vacancies_by_id"][vid][field] == expected


def test_two_profiles_keep_their_own_status_and_hr_reply(tmp_path):
    """R2-P2.3: у одной вакансии два профиля — РАЗНЫЕ статус и время ответа.

    Плоский `status`/`hr_ts` основного нельзя показывать второму: фронт выбирает по
    `statusByAcct`/`hrByAcct`, а `model.js::effectiveStatus/effectiveHr` сужает фильтром
    профиля. Литералы — ожидаемый результат из спецификации, не вычисление из карточки."""
    statuses = {"v1": {"main": "DISCARD", "acc2": "INVITATION"}}
    chats = {"v1": {
        "main": {"messages": [{"text": "Отказ", "ts": "2026-07-01T10:00:00+03:00"}]},
        "acc2": {"messages": [{"text": "Приглашаем", "ts": "2026-07-05T12:00:00+03:00"}]},
    }}
    card = _const(_build_feed_data(tmp_path, statuses=statuses, chats=chats), "VACANCIES")[0]
    assert card["status"] == "DISCARD"
    assert card["statusByAcct"] == {"main": "DISCARD", "acc2": "INVITATION"}
    assert card["hr_ts"] == "2026-07-01T10:00:00+03:00"
    assert card["hrByAcct"] == {"main": "2026-07-01T10:00:00+03:00",
                               "acc2": "2026-07-05T12:00:00+03:00"}


@pytest.mark.parametrize("vid", ["v1", "v2"])
def test_hr_reply_ts_is_empty_without_chats(vid, tmp_path):
    """Без переписки поле пустое у ВСЕХ карточек.

    РЕГРЕССИЯ 08.08.2026 (находка 59, тот же класс, что funnel-инцидент того же дня):
    `feed.py::_last_hr_replies` читает переписку аккаунтов, а старая фикстура её не
    подменяла — `hr_ts` считался из CRM-состояния запускающего, и результат теста зависел
    от того, кто ответил разработчику в чатах HH. Растяжка `_live_crm_tripwire` держит
    подмену на месте, этот тест — что подменённое пусто именно пусто."""
    cards = {v["id"]: v for v in _const(_build_feed_data(tmp_path), "VACANCIES")}
    assert cards[vid]["hr_ts"] == ""


def test_mark_values_bridge_matches_python(feed_globals):
    # словарь пометок в JS = инжект из marks.py (иначе разъезжается: инцидент "discard")
    # литерал, а не list(MARK_VALUES): иначе тест повторяет реализацию и пройдёт при её ошибке
    assert _const(feed_globals["text"], "MARK_VALUES_PY") == ["applied", "rejected"]


@pytest.mark.parametrize("field", ["id", "age", "gap", "fresh"])
def test_freshness_and_id_fields_present_in_card(field, feed_globals):
    # Свежесть (age/gap/fresh) и id — структурные поля карточки, лента их читает всегда.
    assert field in feed_globals["vacancies_by_id"]["v1"]


def test_sal_max_is_computed_in_rubles(feed_globals):
    """SAL_MAX — верх ползунка В РУБЛЯХ, а не «максимум как пришло» (регрессия 08.08.2026).

    В выдаче v1 = 200 000 RUR и v2 = 3 000 USD. При курсе USD=1.0 / RUB=100.0 это 200 000
    и 300 000 рублей, значит верх шкалы 300 000. Сырой максимум дал бы 200 000: сравнивались
    числа разных валют, из-за чего одна узбекская вилка задирала шкалу до 35 млн, а
    `main.js::rescaleSalary` конвертировал получившееся число ещё раз, уже как рубли."""
    assert feed_globals["sal_max"] == 300_000


def test_sal_max_ignores_single_outlier(tmp_path):
    """Верх шкалы — 99-й перцентиль, поэтому одиночный выброс её не задирает.

    Сто вакансий по 100 000 ₽ и одна на 35 000 000 ₽: перцентиль (nearest-rank, округление
    вверх до шага 10 000) даёт 100 000. По максимуму рабочий диапазон занимал бы 0.3% длины
    ползунка, и фильтр по зарплате был бы неуправляем."""
    records = [
        _record(f"n{i}", name="Backend", city="Москва", employer="Acme", source="hh",
                mid=100_000, currency="RUR", exp="between1And3", schedule="remote",
                techs=["Python"], role=Role.BACKEND, url="https://hh.ru/vacancy/1")
        for i in range(100)
    ]
    records.append(
        _record("rich", name="Backend", city="Москва", employer="Acme", source="hh",
                mid=35_000_000, currency="RUR", exp="between1And3", schedule="remote",
                techs=["Python"], role=Role.BACKEND, url="https://hh.ru/vacancy/2"))
    assert _const(_build_feed_data(tmp_path, records=records), "SAL_MAX") == 100_000


def test_sal_max_trims_the_top_tenth_of_the_range(tmp_path):
    """Верх шкалы отрезает верхнюю десятину вилок (`SALARY_PCTL = 90`).

    Сто вилок 10 000, 20 000 ... 1 000 000 ₽. Девяностый перцентиль по nearest-rank —
    девяностая по возрастанию, то есть 900 000; шаг 10 000 её уже кратен, округлять нечего.
    Проверяем именно СЕМАНТИКУ обрезки хвоста, а не значение константы: до 08.08.2026 брался
    максимум (дал бы 1 000 000), а p99 отдал бы 990 000 — рабочий диапазон тонул в хвосте
    глобальной удалёнки при медиане по срезу 314 947 ₽."""
    records = [
        _record(f"n{i}", name="Backend", city="Москва", employer="Acme", source="hh",
                mid=10_000 * i, currency="RUR", exp="between1And3", schedule="remote",
                techs=["Python"], role=Role.BACKEND, url="https://hh.ru/vacancy/1")
        for i in range(1, 101)
    ]
    assert _const(_build_feed_data(tmp_path, records=records), "SAL_MAX") == 900_000


def test_sal_max_without_any_salary_falls_back_to_default(tmp_path):
    # Вилок нет ни у одной карточки -> шкала не схлопывается в ноль, а берёт дефолтный верх.
    records = [_record("free", name="Backend", city="Москва", employer="Acme", source="hh",
                       mid=None, currency="", exp="between1And3", schedule="remote",
                       techs=["Python"], role=Role.BACKEND, url="https://hh.ru/vacancy/3")]
    assert _const(_build_feed_data(tmp_path, records=records), "SAL_MAX") == 500_000


def test_schedule_bridge_carries_domain_labels_and_remote_like(feed_globals):
    """Подписи формата и «что считается удалёнкой» едут из домена (08.08.2026).

    Ожидаемое — литералы из `domain/schedule.py`, а не `{s.hh_code: s.label ...}`: иначе
    тест повторил бы реализацию и прошёл при любой её ошибке. Раньше моста не было вовсе,
    и `model.js::SCHED_LABELS` совпадал с доменом ровно в одном коде из трёх."""
    assert _const(feed_globals["text"], "SCHED_LABELS_PY") == {
        "remote": "Удалённо", "flexible": "Гибрид", "fullDay": "Офис",
    }
    assert _const(feed_globals["text"], "REMOTE_LIKE_PY") == ["remote", "flexible"]


def test_employment_bridge_carries_domain_labels(feed_globals):
    """Подписи форм оформления едут из домена (`domain/employment.py`), 10.08.2026.

    Ожидаемое — литералы из спеки («ТК РФ/РБ, самозанятый, ИП, ГПХ»), а не
    `{e.code: e.label ...}`: иначе тест повторил бы реализацию. Эти подписи видит
    пользователь на чипах фильтра и в модалке карточки."""
    assert _const(feed_globals["text"], "EMP_LABELS_PY") == {
        "labor_code": "ТК РФ/РБ", "self_employed": "Самозанятый",
        "sole_trader": "ИП", "civil_contract": "ГПХ",
    }


def test_state_labels_bridge_carries_every_status_label(feed_globals):
    """Подписи статусов отклика инжектятся ЦЕЛИКОМ и дословно (`chat.py::STATE_LABELS`).

    Ожидаемое — литералы из спеки (`docs/chat.md`), а не `chat.STATE_LABELS`: сверка с
    источником проверяла бы обратимость json.dumps, а не подписи. Инцидент, ради которого
    мост завели, — расхождение подписей («Звонок» вместо «Телефон-интервью», «Закрыта»
    вместо «Вакансия закрыта»); второй конец того же моста (офлайн-фолбэк в `model.js`)
    стережёт `test_feed_bridge.py`. Пустой словарь в инжекте гасил бы подписи бейджей
    у всех карточек, а страж присутствия этого не видел (аудит 09.08.2026).

    Отдельно про два «Отказа»: `DISCARD` и `DISCARD_BY_EMPLOYER` подписаны одинаково,
    а `DISCARD_BY_APPLICANT` — «Вы отказались», это НАШ отказ, не работодателя."""
    assert _const(feed_globals["text"], "STATE_LABELS_PY") == {
        "RESPONSE":               "Отклик",
        "INVITATION":             "Приглашение",
        "CONSIDER":               "Рассматривается",
        "PHONE_INTERVIEW":        "Телефон-интервью",
        "INTERVIEW":              "Интервью",
        "ASSESSMENT":             "Тестовое",
        "HIRED":                  "Оффер",
        "DISCARD":                "Отказ",
        "DISCARD_BY_EMPLOYER":    "Отказ",
        "DISCARD_BY_APPLICANT":   "Вы отказались",
        "DISCARD_VACANCY_CLOSED": "Вакансия закрыта",
    }


def test_apply_labels_bridge_carries_the_feed_button_labels(feed_globals):
    """Подписи кнопки «Откликнуться в фоне» едут ЦЕЛИКОМ и дословно (`apply/outcome.py::APPLY_LABELS`).

    Ключи — коды `ApplyOutcome` (applied|already|form|skip|unconfirmed|captcha) И
    `TransportStatus` (queued|busy|no-session|taken|error|pending|running|unknown):
    и то, что отдаёт воркер, и то,
    что сервер пишет сам.
    До 23.09.2026 этот словарь был единственным в ленте БЕЗ моста, и дрейф уже случился —
    `taken` в нём отсутствовал, и `main.js` показывал сырое `taken` вместо подписи
    (аудит `2026-09-22-quality.md`, §3.2). Литералы, а не сверка с `APPLY_LABELS`: инжект
    пустого словаря вернул бы сырые коды МОЛЧА, а presence-страж этого не видит."""
    assert _const(feed_globals["text"], "APPLY_LABELS_PY") == {
        "applied":    "✅ Отклик отправлен",
        "already":    "уже откликались",
        "form":       "📝 нужна форма — в очереди",
        "skip":       "✖ пропущено (внешний/архив/опросник)",
        "unconfirmed": "⚠ не подтвердилось — клик ушёл, ответа HH нет",
        "captcha":    "⛔ капча HH — нужен вход руками",
        "queued":     "➕ в очереди крона",
        "busy":       "⏳ занято — идёт крон-отклик, попробуйте через пару минут",
        "no-session": "⚠ нет сессии — hh.py autoclick --login",
        "taken":      "🚫 вакансию уже взял другой аккаунт",
        "error":      "⚠ ошибка",
        "pending":    "⏳ в очереди воркера — отклик ещё не отправлен",
        "running":    "⏳ отклик выполняется — результат ещё неизвестен",
        "unknown":    "⚠ исход неизвестен — повтор не отправит второй отклик",
    }


def test_nonit_counter_comes_from_the_domain_role(tmp_path):
    """Счётчик «+ не-IT (N)» в шапке ленты считает ОТ ДОМЕНА (`Role.is_it`), а не сравнением
    ярлыка-строки с литералом `"Не-IT"` (аудит `2026-09-22-quality.md`, §3.2): переименование
    члена enum обнуляло бы число, которое видит человек. Одна IT-роль + одна NON_IT -> «1»."""
    records = [
        _record("it", name="Python Backend", city="Москва", employer="Acme", source="hh",
                mid=None, currency="", exp="between1And3", schedule="remote", techs=["Python"],
                role=Role.BACKEND, url="https://hh.ru/vacancy/it"),
        _record("sales", name="Менеджер по продажам", city="Москва", employer="Shop", source="hh",
                mid=None, currency="", exp="between1And3", schedule="fullDay", techs=[],
                role=Role.NON_IT, url="https://hh.ru/vacancy/sales"),
    ]
    _, html = _build_feed_files(tmp_path, records=records)
    assert "+ не-IT (1)" in html


def test_portal_sites_bridge_carries_the_domain_of_every_source(feed_globals):
    """Домены порталов едут из `config.PORTAL_SITES` — по одному на каждый источник.

    ИНЦИДЕНТ 01.08.2026: в JS стоял тернарник на два портала, и talanto с getmatch
    подписывались как «hh.ru». Литералы, а не сверка с `PORTAL_SITES`: инжект пустого
    словаря вернул бы ленту к «имя источника как есть» молча — presence-страж это
    пропускал (аудит 09.08.2026)."""
    assert _const(feed_globals["text"], "PORTAL_SITES_PY") == {
        "hh":        "hh.ru",
        "hirify":    "hirify.me",
        "talanto":   "talanto.work",
        "getmatch":  "getmatch.ru",
        "arbeitnow": "arbeitnow.com",
        "himalayas": "himalayas.app",
        "web3":      "web3.career",
        "jobicy":    "jobicy.com",
        # ATS работодателей: общего сайта-витрины у источника нет, подпись — имя платформы
        "greenhouse": "greenhouse.io",
        "ashby":      "ashbyhq.com",
        "devitjobs":  "devitjobs.com",
        "habr":       "career.habr.com",
        "djinni":     "djinni.co",
        "weworkremotely": "weworkremotely.com",
        "lever":      "lever.co",
        "smartrecruiters": "smartrecruiters.com",
    }


@pytest.mark.parametrize("name, expected", [
    # НАШ отказ (DISCARD_BY_APPLICANT) в набор НЕ входит: JS раньше решал сам через
    # startsWith('DISCARD') и красил такую карточку «Отказ», а воронка относила её
    # в «без исхода» (аудит 07.08.2026).
    ("DISCARD_STATES_PY", ["DISCARD", "DISCARD_BY_EMPLOYER", "DISCARD_VACANCY_CLOSED"]),
    # CONSIDER («Рассматривается») входит намеренно — это «позитив/в работе», а не
    # приглашение; набор един с воронкой (docs/chat.md).
    ("INVITED_STATES_PY", ["ASSESSMENT", "CONSIDER", "HIRED", "INTERVIEW",
                           "INVITATION", "PHONE_INTERVIEW"]),
])
def test_response_state_sets_bridge_carries_python_membership(name, expected, feed_globals):
    """Наборы состояний отклика инжектятся списками кодов; сравниваем СОСТАВ, литералами.

    Порядок в договор не входит (в JS это `includes`), поэтому сортируем обе стороны —
    в отличие от `MARK_VALUES_PY`, где порядок задаёт порядок кнопок и проверяется как есть.
    До 09.08.2026 у обоих наборов проверялось только присутствие `const`."""
    assert sorted(_const(feed_globals["text"], name)) == expected


def test_exp_chips_are_rendered_from_exp_labels(tmp_path):
    """Чипы «Опыт» рендерятся из `config.EXP_LABELS`, а не четырьмя литералами в шаблоне.

    Подписи грейдов жили в трёх местах сразу (EXP_LABELS -> feed.html.j2 -> resume.js), и
    правка EXP_LABELS молча ломала и чипы, и скоринг (аудит 08.08.2026). Подменяем словарь
    подписей: чип обязан приехать с новой подписью и с КОДОМ в value — по коду фильтр
    сравнивает `exp_id` карточки, поэтому переименование подписи выдачу не меняет."""
    _, html = _build_feed_files(tmp_path, EXP_LABELS={"noExperience": "Стажёр",
                                                      "moreThan6": "Сеньор"})
    assert '<input type="checkbox" class="lang-cb exp-cb" id="exp-0" value="noExperience">' in html
    assert '<label class="lang-label" for="exp-0">Стажёр</label>' in html
    assert '<input type="checkbox" class="lang-cb exp-cb" id="exp-1" value="moreThan6">' in html
    assert '<label class="lang-label" for="exp-1">Сеньор</label>' in html
    assert "1–3 года" not in html          # старых литералов в шаблоне не осталось


def test_country_chips_are_sibling_pills_with_unique_ids(tmp_path):
    """Страны — чипы `chip_grid` (P2.1, 03.12.2026): `<input>` стоит ПЕРЕД `<label for>`.

    Вложенный `<label><input></label>` не активировал `input:checked + .lang-label` и
    `input:focus-visible + .lang-label`: выбранная страна и клавиатурный фокус выглядели
    как все остальные. Пустой пункт остаётся отдельным чипом с value="" и видимой подписью
    «Не указано»."""
    records = [
        _record("g", name="Python Backend", city="Berlin", employer="Acme", source="hirify",
                mid=None, currency="", exp="between1And3", schedule="remote",
                techs=["Python"], role=Role.BACKEND, url="https://hirify.io/g",
                countries=["Germany"]),
    ]
    _, html = _build_feed_files(tmp_path, records=records)
    # Между input и label — только пробелы: именно соседство включает `:checked +`.
    assert ('<input type="checkbox" class="country-cb" id="country-0" value="Germany">\n'
            '      <label class="lang-label" for="country-0">Germany</label>') in html
    assert ('<input type="checkbox" class="country-cb" id="country-unknown" value="">\n'
            '        <label class="lang-label" for="country-unknown">Не указано (0)</label>') in html
    assert '<label class="lang-label"><input' not in html
    assert re.findall(r'id="(country-[^"]+)"', html) == [
        "country-group", "country-sel", "country-summary", "country-clear",
        "country-0", "country-unknown",
    ]


@pytest.mark.parametrize("second_countries, expected", [
    ([], "Не указано (1)"),
    (["Poland"], "Не указано (0)"),
])
def test_country_unknown_pill_counts_cards_without_country(tmp_path, second_countries, expected):
    """P2.7 (03.12.2026): число в пункте — фактическое, из записей, а не константа.

    Первая карточка называет страну, вторая — по параметру. Число обязано меняться вместе
    с данными: иначе «Не указано (N)» врёт ровно в том сценарии, ради которого заведено
    (ACL источника перестал отдавать страны или кеш пересобран без поля)."""
    records = [
        _record("de", name="Python Backend", city="Berlin", employer="Acme", source="hirify",
                mid=None, currency="", exp="between1And3", schedule="remote",
                techs=["Python"], role=Role.BACKEND, url="https://hirify.io/de",
                countries=["Germany"]),
        _record("p", name="Data Analyst", city="Warsaw", employer="Beta", source="hirify",
                mid=None, currency="", exp="between1And3", schedule="office",
                techs=["SQL"], role=Role.ANALYST, url="https://hirify.io/p",
                countries=second_countries),
    ]
    _, html = _build_feed_files(tmp_path, records=records)
    assert f'<label class="lang-label" for="country-unknown">{expected}</label>' in html


def test_feed_logs_country_coverage_per_source(tmp_path):
    """P2.7: покрытие стран видно в ЭКСПЛУАТАЦИИ, а не только по глазам в выдаче.

    Обе карточки `_records()` без страны (v1 — hh, v2 — hirify), поэтому лог обязан назвать
    и общий итог, и разрез по источникам: по нему видно, какой ACL перестал отдавать поле."""
    lines: list[str] = []
    sink = feed.log.add(lambda m: lines.append(m.record["message"]), level="INFO")
    try:
        _build_feed_files(tmp_path)
    finally:
        feed.log.remove(sink)
    assert "Страны найма: 2 из 2 карточек без страны (100%) — hh: 1, hirify: 1" in lines


@pytest.mark.parametrize("asset", ("feed.css", "feed-data.js", "feed.js"))
def test_feed_version_is_shared_by_every_browser_asset(tmp_path, asset):
    """P2.6 (03.12.2026): одна версия сборки на HTML и JS-мост, без второго источника.

    `feed-desc.js` грузится лениво из `marks.js`; без `?v=` после пересборки браузер отдавал
    старый файл, и модалка показывала «Описание не собрано». Версия — время сборки, а не
    mtime feed.js: без esbuild бандл не пересобирается, а описания меняются."""
    data_js, html = _build_feed_files(tmp_path)
    match = re.search(r"window\.FEED_VERSION = (\d+);", html)
    assert match is not None
    version = int(match.group(1))
    assert version > 0
    assert f"{asset}?v={version}" in html
    # Второй копии версии в данных нет: JS читает её из window, а не из feed-data.js.
    assert "const FEED_VERSION" not in data_js


def test_feed_css_hides_country_pills_and_bounds_the_picker(tmp_path):
    """P1.1/P2.3/P2.5 (03.12.2026): правила в СГЕНЕРИРОВАННОМ feed.css.

    `.lang-label[hidden]` обязан перебить авторский display:inline-block, иначе невидимые
    страны остаются на экране (P1.1); тело выпадашки ограничено по высоте, иначе 341 страна
    растягивает документ на 2273 px (P2.3); disabled-кнопка нейтральна и не красится
    ховером (P2.5)."""
    _build_feed_files(tmp_path)
    css = (tmp_path / "data" / "feed.css").read_text(encoding="utf-8")
    assert ".lang-label[hidden] { display: none; }" in css
    assert "max-height: 60vh;" in css
    assert "overflow-y: auto;" in css
    assert ".sched-btn:disabled,\n.sched-btn:disabled:hover { background: transparent;" in css


def test_dead_resume_exps_bridge_is_gone(feed_globals):
    """`RESUME_EXPS_PY` больше не эмитится (08.08.2026).

    Мост был мёртвым: жёсткий фильтр по грейду убран 07.08, читателя в JS не осталось
    (`grep '_PY' src/`), зато его вычисление `[EXP_LABELS[e] for e in RESUME_EXP_IDS]`
    роняло `hh.py feed`/`serve` с KeyError на опечатке в `resume_profile.json::exp_ids`
    («1-3 года» с дефисом вместо en-dash). Сборка больше не читает профиль ради подписей."""
    assert "RESUME_EXPS_PY" not in feed_globals["text"]


def test_saved_marks_pass_through_unchanged(feed_globals):
    assert feed_globals["saved_marks"] == _MARKS


def test_fx_rates_pass_through_and_alias_canonizes_currency_codes(feed_globals):
    """FX_RATES — ровно инжектированные курсы; FX_ALIAS — канонизация кодов валют.

    Алиасы сравниваются с ЛИТЕРАЛОМ (`docs/domain.md`: RUR->RUB, BYR->BYN, USDT->USD),
    а не с `rates.CURRENCY_ALIAS`: сборщик сериализует ровно этот объект, и сверка с ним
    проверяла бы обратимость json.dumps. Правка вида `RUR -> RUR` прошла бы обе стороны
    одинаково, а лента перестала бы находить курс для рублёвых вилок (аудит 09.08.2026).
    Тот же литерал уже стоит в `tests/feed/model.test.js::resolveCur`."""
    assert feed_globals["fx_rates"] == _FX
    assert feed_globals["fx_alias"] == {"RUR": "RUB", "BYR": "BYN", "USDT": "USD"}


# ─── Чип «Не указан» (инцидент 10.08.2026) ──────────────────────────────────────
# Фильтр Python + arbeitnow + опыт давал НОЛЬ вакансий даже при всех нажатых кнопках,
# а без фильтра по опыту — 538. Пустой `exp_id` не совпадал ни с одним из четырёх кодов,
# и «выбрано всё» переставало быть равносильно «фильтр снят». Задето 27 880 карточек:
# web3 и arbeitnow поголовно, talanto — 22 625, getmatch — 482.
def test_experience_chips_include_the_unknown_grade(feed_globals):
    """Пятый чип с ПУСТЫМ кодом — иначе карточки без грейда недостижимы фильтром."""
    from hrwork.presentation.views import feed as F
    assert F.EXP_UNKNOWN == ("", "Не указан")


def test_chip_code_matches_the_empty_exp_id_of_a_gradeless_card(tmp_path):
    """Код чипа обязан совпадать с тем, что лежит в карточке, СИМВОЛ В СИМВОЛ:
    фильтр сравнивает их равенством, и «None» вместо «''» тихо вернул бы тот же ноль."""
    from hrwork.presentation.views import feed as F
    records = [_record("w3", name="Backend Developer", city="Remote", employer="DAO",
                       source="web3", mid=None, currency="", exp=None, schedule="remote",
                       techs=["Python"], role=Role.BACKEND, url="https://web3.career/1")]
    card = _const(_build_feed_data(tmp_path, records=records), "VACANCIES")[0]
    assert card["exp_id"] == F.EXP_UNKNOWN[0]


# ─── Возраст среза (20.08.2026) ─────────────────────────────────────────────────
# Санити-гейт умеет отменять запись кеша МОЛЧА (один просевший портал -> `hh.py` пишет
# ERROR и возвращает прежний срез), а лента назавтра пересобирается из замороженных данных
# и выглядит живой. 16-19.08.2026 так простояло трое суток: отклики встали на второй день,
# потому что пул кандидатов строится из того же кеша. Мост везёт МЕТКУ сбора, а не готовый
# возраст: вкладку ленты не перезагружают сутками, и запечённое число врало бы ровно в том
# сценарии, ради которого баннер и заводится.
def test_collect_timestamp_bridge_carries_the_cache_mark(feed_globals):
    """В бандл едет `cache_meta.json::collected_at` как есть — секунды эпохи, не строка."""
    assert _const(feed_globals["text"], "COLLECTED_AT_PY") == _COLLECTED_AT


def test_stale_threshold_bridge_carries_the_config_value(feed_globals):
    """Порог протухания — из `config.STALE_CACHE_HOURS`, а не из хардкода в JS.

    Литерал 36 здесь намеренно: сверка с `feed.STALE_CACHE_HOURS` прошла бы и при инжекте
    самой себя, а число — договор с офлайн-фолбэком `model.js`, который его дублирует."""
    assert _const(feed_globals["text"], "STALE_HOURS_PY") == 36


def test_missing_cache_mark_is_injected_as_null(tmp_path):
    """Метки нет (кеш от версии без неё) -> `null`, а не 0.

    Ноль — это 01.01.1970, то есть «срез протух 56 лет назад»: баннер горел бы вечно там,
    где честный ответ — «возраст неизвестен, молчу». Разбор в JS (`model.js::staleAge`)
    отсекает всё, что не положительное число, но врать ему на входе всё равно нельзя."""
    text = _build_feed_data(tmp_path, collected_at=lambda: None)
    assert _const(text, "COLLECTED_AT_PY") is None


# ─── Отчёт сбора: неполные данные (29.11.2026) ─────────────────────────────────
# Возраст среза закрывает только «сбор не доехал до кеша». Кеш может быть СВЕЖИМ и при
# этом неполным: санити-гейт не отменил запись, источник отдал огрызок, его вакансии
# перенесены из прошлого среза (`carried`). До отчёта это было видно только в
# logs/cron_collect.log, то есть по сути нигде.
def test_collect_status_is_empty_object_without_report(tmp_path):
    """Отчёта нет (первый запуск, кеш от версии без него) -> `{}`, а не `null`.

    Пустой объект — это «поводов нет» для `model.js::degradedSources`: баннер остаётся
    ровно прежним, только про возраст. `null` потребовал бы отдельной ветки в JS, и она
    рано или поздно разошлась бы с `{}` — а различия между этими состояниями нет."""
    assert _const(_build_feed_data(tmp_path), "COLLECT_STATUS_PY") == {}


def test_collect_status_bridge_carries_the_degraded_source(tmp_path):
    """Деградировавший источник уезжает в бандл ЦЕЛЫМ отчётом, а не списком имён.

    Ленте нужны `status`, `fresh`, `carried` и `error` каждого источника: имя без цифр
    не отвечает, насколько просело, и «посмотри в лог» остаётся единственным путём."""
    data = tmp_path / "data"
    data.mkdir()
    report = {
        "schema": 1,
        "status": "degraded",
        "saved": True,
        "total": 144360,
        "degraded": ["hh"],
        "sources": {"hh": {"status": "degraded", "fresh": 20976, "prior": 20976,
                           "carried": 0, "total": 20976, "enriched": 20976,
                           "duration_s": 123.4, "error": "Timeout 30s"}},
    }
    (data / "collect_run.json").write_text(json.dumps(report), encoding="utf-8")
    assert _const(_build_feed_data(tmp_path), "COLLECT_STATUS_PY") == report


def test_corrupt_collect_report_does_not_break_the_build(tmp_path):
    """Оборванная запись отчёта не роняет сборку ленты: read_json_or отдаёт `{}`.

    Файл пишется тем же процессом сбора, что и читается, — битым он бывает после падения
    посреди записи, и превращать это в отказ СБОРКИ ленты было бы хуже исходной проблемы."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "collect_run.json").write_text('{"status": "ok"', encoding="utf-8")
    assert _const(_build_feed_data(tmp_path), "COLLECT_STATUS_PY") == {}
