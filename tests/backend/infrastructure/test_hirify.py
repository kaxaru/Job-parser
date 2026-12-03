"""Тесты источника hirify: ACL hirify-API -> VacancyRecord (домен напрямую, без сети)."""
import asyncio

import pytest

from hrwork.domain.role import Role
from hrwork.infrastructure import sources, storage
from hrwork.infrastructure.net import http as H
from hrwork.infrastructure.net.http import RateLimited
from hrwork.infrastructure.sources import base, hirify
from hrwork.infrastructure.sources.base import ListIncomplete, check_list_complete
from hrwork.infrastructure.sources.hirify import (
    CFG,
    HirifyCfg,
    HirifySource,
    _clean_company,
    _list_geometry,
    _meta_header,
    _normalize,
)


def _check_list_complete(got, *, total, per_page, failed):
    """Сверка глазами hirify: общая функция `base.check_list_complete` с порогом ПОРТАЛА.
    Порог — часть спецификации адаптера, поэтому берётся из его конфига, а не из литерала."""
    check_list_complete(got, total=total, per_page=per_page, failed=failed,
                        source="hirify", max_lost_ratio=CFG.list_loss_max_ratio)


class _Log:
    """Перехват строк лога: у loguru формат — str.format с позиционными аргументами."""

    def __init__(self):
        self.warnings: list[str] = []

    def warning(self, msg, *args):
        self.warnings.append(msg.format(*args))

    def debug(self, msg, *args):
        pass

    def info(self, msg, *args):
        pass

ITEM = {
    "id": 712795, "slug": "712795-python-developer-middlejunior",
    "title": "Python Developer (Middle/Junior)", "company_title": "Torc",
    "work_format": ["remote"],
    "salary": {"min": 600, "max": 700, "currency": "USD"},
    "grades": [{"name": "junior"}, {"name": "middle"}],
    "specializations": [{"code": "backend_dev", "name_en": "Backend"}],
    "tags": [{"name": "python"}, {"name": "fullstack"}],
    "regions": [{"name_en": "United Kingdom"}],
    "created_at": "2026-07-06T07:26:02.000000Z",
}


def test_normalize_maps_to_domain():
    r = _normalize(ITEM)
    v = r.vacancy
    assert v.id == "hirify_712795"                       # неймспейс — не столкнётся с id HH
    assert v.name == "Python Developer (Middle/Junior)"
    assert v.source == "hirify"
    assert r.url == "https://hirify.me/jobs/712795-python-developer-middlejunior"
    assert v.employer == "Torc"
    assert v.city == "United Kingdom"
    assert [c.name for c in v.countries] == ["United Kingdom"]
    assert v.schedule.hh_code == "remote"
    assert (v.salary.frm, v.salary.to, v.salary.currency) == (600, 700, "USD")
    assert v.experience.hh_id == "between1And3"          # junior — самый младший грейд
    # теги/спец подмешаны в requirement -> детект стека/роли сработал прямо в адаптере
    assert "python" in r.requirement.lower()
    assert "Backend" in r.requirement
    assert "Python" in v.techs
    # точный член Role, а не флаг `.is_it`: тайтл «Python Developer (Middle/Junior)»
    # ловится ключом `Разработчик` (`developer`) таблицы ROLE_PATTERNS
    assert v.role is Role.DEVELOPER


def test_normalize_salary_dict_without_range_is_none():
    # словарь зарплаты без min/max (одна валюта) -> None, а не truthy Salary(None, None, …)
    it = {"id": 2, "slug": "y", "title": "T", "grades": [], "work_format": [],
          "salary": {"currency": "USD"}}
    assert _normalize(it).vacancy.salary is None


def test_normalize_no_salary_no_region_defaults_remote():
    r = _normalize({"id": 1, "slug": "x", "title": "T", "grades": [], "work_format": []})
    v = r.vacancy
    assert v.salary is None
    assert v.city == "Remote"
    assert v.schedule.hh_code == "fullDay"
    assert v.id == "hirify_1"
    assert v.experience is None                          # грейдов нет -> опыт не указан


def test_sources_registry_has_both_portals():
    # имя зарегистрированного источника, а не `is not None`: перепутанная строка
    # в `@register_source` вернула бы чужой адаптер и тест бы не заметил
    assert sources.get_source("hh").name == "hh"
    assert sources.get_source("hirify").name == "hirify"
    assert sources.get_source("unknown") is None


def test_clean_company_drops_placeholders():
    assert _clean_company("%hirify_global%") == ""     # плейсхолдер -> пусто
    assert _clean_company(None) == ""
    assert _clean_company("") == ""
    assert _clean_company("Wildberries") == "Wildberries"


def test_normalize_meta_header_and_full_description():
    it = {**ITEM, "english_level": "b2",
          "salary": {"min": 600, "max": 700, "currency": "USD", "salary_in_usd": 650}}
    d = _normalize(it, {"text": "<p>Big job description</p>"}).description_html
    # АУДИТ 09.08.2026: пять проверок по подстрокам — «650» прошло бы и приклеившись
    # к сумме вилки, а пропажа подписи «(норм.)» осталась бы незамеченной. Рядом, в
    # test_meta_header_reads_usd_…, шапка уже сверяется точно; сверяем так же.
    head, _, body = d.partition("</p>")
    assert _header_parts(head + "</p>") == [
        "United Kingdom",             # страна-наниматель
        "English B2",                 # минимальный уровень английского
        "~$650 USD (норм.)",          # нормализованный USD (мета)
        "hirify.me"]
    assert body == "<p>Big job description</p>"   # полный текст из /vacancies/{slug}


def test_normalize_placeholder_company_cleaned():
    assert _normalize({**ITEM, "company_title": "%hirify_global%"}).vacancy.employer == ""


# Инференс периода и пересчёт в месячную переехали в домен (SalaryPeriod) — их тесты
# теперь в tests/backend/domain/test_salary_period.py. Здесь остаётся то, что относится
# к САМОМУ адаптеру: что он достаёт USD-величину и передаёт её домену.
def test_hirify_reads_usd_mid_for_period_inference():
    from hrwork.infrastructure.sources.hirify import _usd_mid
    assert _usd_mid({"salary_in_usd": 72000}) == 72000.0
    assert _usd_mid({"salary_in_usd": None}) is None
    assert _usd_mid({}) is None
    assert _usd_mid(None) is None
    assert _usd_mid({"salary_in_usd": "мусор"}) is None


def test_normalize_period_year_to_monthly():
    it = {**ITEM, "salary": {"min": 60000, "max": 84000, "currency": "USD", "salary_in_usd": 72000}}
    v = _normalize(it).vacancy
    assert (v.salary.frm, v.salary.to) == (5000, 7000)    # годовая /12 -> месяц


def test_normalize_sig_and_enriched_flag():
    # tldr-заглушка -> enriched False, sig из created_at (updated_at нет)
    r = _normalize(ITEM)
    assert r.enriched is False
    assert r.sig == ITEM["created_at"]
    # updated_at приоритетнее created_at
    assert _normalize({**ITEM, "updated_at": "2026-07-07T10:00:00Z"}).sig == "2026-07-07T10:00:00Z"
    # полный текст -> enriched True
    r3 = _normalize(ITEM, {"text": "<p>full</p>"})
    assert r3.enriched is True
    assert "full" in r3.description_html
    # описание из кеша -> enriched True, html как есть, сеть не нужна
    r4 = _normalize(ITEM, cached_desc="<p>cached</p>")
    assert r4.enriched is True
    assert r4.description_html == "<p>cached</p>"


def test_collect_reuses_cache_and_enriches_only_changed(monkeypatch):
    items = [
        {"id": 1, "slug": "a", "title": "A", "updated_at": "2026-07-01T00:00:00Z",
         "created_at": "2026-07-01T00:00:00Z", "grades": [], "work_format": []},
        {"id": 2, "slug": "b", "title": "B", "updated_at": "2026-07-02T00:00:00Z",
         "created_at": "2026-07-02T00:00:00Z", "grades": [], "work_format": []},
    ]
    src = HirifySource()

    async def fake_page(page):
        return {"data": items, "last_page": 1, "total": len(items)}

    fetched: list[str] = []

    async def fake_one(slug):
        fetched.append(slug)
        return {"text": f"<p>full {slug}</p>"}

    monkeypatch.setattr(src, "_get_page", fake_page)
    monkeypatch.setattr(src, "_get_one", fake_one)
    # id 1 уже в кеше с совпадающим sig -> reuse; id 2 новый -> дозагрузка
    monkeypatch.setattr(storage, "load_desc_cache",
                        lambda: {"hirify_1": {"sig": "2026-07-01T00:00:00Z",
                                              "description_html": "<p>cached A</p>",
                                              "requirement": ""}})

    out = asyncio.run(src.collect())
    assert fetched == ["b"]                                   # неизменную (id1) НЕ тянем
    by = {r.vacancy.id: r for r in out}
    assert by["hirify_1"].description_html == "<p>cached A</p>"  # из кеша
    assert by["hirify_1"].enriched is True
    assert "full b" in by["hirify_2"].description_html       # id2 дозагружен
    assert by["hirify_2"].enriched is True


def test_cache_hit_usable_respects_max_age():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(tz=timezone.utc)
    fresh = {"sig": "s", "description_html": "<p>x</p>", "at": (now - timedelta(days=1)).isoformat()}
    stale = {"sig": "s", "description_html": "<p>x</p>", "at": (now - timedelta(days=20)).isoformat()}
    assert storage.cache_hit_usable(fresh, "s") is True
    assert storage.cache_hit_usable(stale, "s") is False       # старше 14 дней -> пере-обогатить
    assert storage.cache_hit_usable(fresh, "other") is False   # сигнал не совпал
    assert storage.cache_hit_usable(None, "s") is False
    assert storage.cache_hit_usable({"sig": "s", "description_html": ""}, "s") is False  # нет описания
    no_at = {"sig": "s", "description_html": "<p>x</p>"}        # legacy без 'at' -> не тухнет по времени
    assert storage.cache_hit_usable(no_at, "s") is True


def test_stale_cache_triggers_refetch(monkeypatch):
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(tz=timezone.utc) - timedelta(days=20)).isoformat()
    it = {"id": 9, "slug": "z", "title": "Z", "updated_at": "2026-07-01T00:00:00Z",
          "created_at": "2026-07-01T00:00:00Z", "grades": [], "work_format": []}
    src = HirifySource()

    async def fake_page(page):
        return {"data": [it], "last_page": 1, "total": 1}

    fetched: list[str] = []

    async def fake_one(slug):
        fetched.append(slug)
        return {"text": "<p>fresh</p>"}

    monkeypatch.setattr(src, "_get_page", fake_page)
    monkeypatch.setattr(src, "_get_one", fake_one)
    # sig совпадает, НО запись старше 14 дней -> должна пере-обогатиться
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {
        "hirify_9": {"sig": "2026-07-01T00:00:00Z", "description_html": "<p>old</p>",
                     "requirement": "", "at": old}})
    out = asyncio.run(src.collect())
    assert fetched == ["z"]                                     # протухла -> дозагрузка
    assert "fresh" in out[0].description_html


# ── Мета-шапка: гейт по типу, а не по truthy ───────────────────────────────────

def _header_parts(header: str) -> list[str]:
    """Сегменты мета-шапки без эмодзи-префиксов (консоль проекта — cp1251)."""
    body = header.removeprefix("<p>").removesuffix("</p>")
    return [p.split(" ", 1)[1] if " " in p else p for p in body.split(" · ")]


@pytest.mark.parametrize("salary_in_usd, expected", [
    (120000, ["Remote", "~$120,000 USD (норм.)", "hirify.me"]),
    # БАГ 08.08.2026: строковое значение из выдачи уходило в спецификатор `:,` и давало
    # ValueError («Cannot specify ',' with 's'») — падала нормализация ВСЕЙ страницы.
    ("120000", ["Remote", "~$120,000 USD (норм.)", "hirify.me"]),
    (120000.4, ["Remote", "~$120,000 USD (норм.)", "hirify.me"]),
    (None, ["Remote", "hirify.me"]),
    ("мусор", ["Remote", "hirify.me"]),
    (0, ["Remote", "hirify.me"]),               # 0 у портала значит «нет данных»
])
def test_meta_header_reads_usd_as_a_number_whatever_the_portal_sent(salary_in_usd, expected):
    header = _meta_header({"salary": {"salary_in_usd": salary_in_usd, "currency": "USD"}})
    assert _header_parts(header) == expected


# Изоляция кривой карточки когда-то проверялась и здесь (`test_broken_card_is_skipped_without_
# killing_the_source`, ломался `regions`). Сценарий — свойство общей функции
# `base.normalize_each`, а не схемы портала, поэтому его единственное место —
# `test_source_item_isolation.py` (аудит 22.09.2026, §6).


# ── Сверка списка с total: сбойная страница != пустая страница ─────────────────

def test_list_without_failed_pages_passes_silently(monkeypatch):
    # Недобор без сбойных страниц — норма: выдача сдвигается между запросами
    fake = _Log()
    monkeypatch.setattr(base, "log", fake)
    _check_list_complete(17985, total=18000, per_page=15, failed=[])
    assert fake.warnings == []


@pytest.mark.parametrize("failed_pages", [1, 2, 3])
def test_page_loss_below_two_percent_is_reported_but_the_run_survives(monkeypatch, failed_pages):
    # Порог 2 %: одна страница — ~15 записей из 18 000 (0.08 %). Ронять весь прогон из-за
    # одного транзиентного сбоя нельзя — записи вернутся следующим сбором.
    fake = _Log()
    monkeypatch.setattr(base, "log", fake)
    pages = list(range(1, failed_pages + 1))
    _check_list_complete(18000 - failed_pages * 15, total=18000, per_page=15, failed=pages)
    assert len(fake.warnings) == 1


def test_page_loss_warning_names_the_lost_pages(monkeypatch):
    fake = _Log()
    monkeypatch.setattr(base, "log", fake)
    _check_list_complete(17985, total=18000, per_page=15, failed=[41])
    assert fake.warnings == [
        "hirify: страниц не отдалось 1 (~15 записей, 0.1% от 18000) — срез неполный, "
        "страницы: 41"]


@pytest.mark.parametrize("failed_pages", [25, 40, 100])
def test_page_loss_above_two_percent_discards_the_run(failed_pages):
    # 25 страниц = 375 записей = 2.1 % — усечённый срез дороже пропуска прогона: он затирает
    # кеш, а восстановление описаний не уложится в дневной HIRIFY_ENRICH_MAX=600.
    with pytest.raises(ListIncomplete):
        _check_list_complete(18000 - failed_pages * 15, total=18000, per_page=15,
                             failed=list(range(1, failed_pages + 1)))


def test_page_request_asks_the_portal_for_100(monkeypatch):
    """per_page=100 реально уезжает в URL. Это ЗАПРОШЕННЫЙ размер: портал его игнорирует
    и отдаёт ~15 записей на страницу — фактический размер выводит `_list_geometry`."""
    src = HirifySource()
    urls: list[str] = []

    async def fake_json(url):
        urls.append(url)
        return {}

    monkeypatch.setattr(src, "_curl_json", fake_json)
    asyncio.run(src._get_page(2))
    assert urls == [f"{CFG.api_url}?{hirify.HIRIFY_PARAMS}&page=2&per_page=100"]


# ── Геометрия обхода: измерение важнее объявленного per_page ───────────────────

#: 15 записей — фактическая длина первой страницы в живом логе 03.12.2026: портал объявил
#: per_page=100, а вернул ~15 при total=35580 и last_page=2000.
LIVE_PAGE = [{"id": i} for i in range(15)]


@pytest.mark.parametrize("first, expected", [
    # ЖИВОЙ ЛОГ: 35580 / 15 = 2372 страницы. last_page=2000 покрывает лишь 30 000 записей,
    # поэтому верить ему нельзя — хвост ~5 580 вакансий потерялся бы молча.
    ({"data": LIVE_PAGE, "per_page": 100, "total": 35580, "last_page": 2000},
     (15, 35580, 2372)),
    # Порталу можно верить, когда объявленное сходится с арифметикой: 35580 / 100 = 356.
    ({"data": [{}] * 100, "per_page": 100, "total": 35580, "last_page": 356},
     (100, 35580, 356)),
    # Одна страница покрывает весь список: 100 из 100.
    ({"data": [{}] * 100, "per_page": 100, "total": 100, "last_page": 1},
     (100, 100, 1)),
    # total нет — опираемся на объявленный last_page, размер страницы не важен.
    ({"data": [{}] * 15, "per_page": 100, "last_page": 5}, (15, 15, 5)),
    # Пустой ответ: одна страница, идти дальше некуда.
    ({"data": []}, (1, 0, 1)),
])
def test_list_geometry_uses_the_measurement_not_the_declared_per_page(first, expected):
    assert _list_geometry(first) == expected


def test_declared_last_page_below_the_derived_count_is_reported(monkeypatch):
    # last_page=2000 при 15 записях на страницу покрывает 2000*15 = 30 000 из 35580:
    # молча остановиться здесь — потерять ~5 580 вакансий.
    fake = _Log()
    monkeypatch.setattr(hirify, "log", fake)
    _list_geometry({"data": LIVE_PAGE, "per_page": 100, "total": 35580, "last_page": 2000})
    assert fake.warnings == [
        "hirify: last_page=2000 занижен — total=35580 при 15 записях на страницу даёт "
        "2372 страниц; обхожу 2372, иначе хвост потеряется"]


def test_collect_warns_when_the_crawl_hits_the_page_limit(monkeypatch):
    # Усечение обхода не молчит — то же правило, что в himalayas::collect/arbeitnow::collect.
    fake = _Log()
    monkeypatch.setattr(hirify, "log", fake)
    monkeypatch.setattr(hirify, "CFG", HirifyCfg(max_pages=3, enrich_max=0))
    monkeypatch.setattr(storage, "load_desc_cache", dict)
    cards = [{"id": i, "slug": f"s{i}", "title": f"T{i}", "grades": [], "work_format": []}
             for i in range(1, 16)]
    requested: list[int] = []

    async def fake_page(page):
        requested.append(page)
        return {"data": cards, "per_page": 15, "total": 75, "last_page": 5}

    src = HirifySource()
    monkeypatch.setattr(src, "_get_page", fake_page)

    out = asyncio.run(src.collect())
    assert requested == [1, 2, 3]                    # 75/15=5 страниц, лимит 3 -> хвост не собран
    assert len(out) == 45                            # 3 страницы по 15
    assert fake.warnings == [
        "hirify: обход УПЁРСЯ В ЛИМИТ 3 страниц (total=75, 15 записей на страницу -> "
        "5 страниц) — часть вакансий не собрана. Поднять: HIRIFY_MAX_PAGES"]


class _FakeCurl429:
    """Подмена `asyncio.create_subprocess_exec`: curl напечатал `429` в stderr и тело 429.

    Заглушается САМ ТРАНСПОРТ, а не `fetch_json_retry`/`_curl_json`: иначе тест проверял бы
    заглушку над флагом, а не контракт `raise_on_rate_limit` (аудит P2.28)."""

    def __init__(self, stdout: bytes = b'{"retry_after": 50400}',
                 status: bytes = b"429", returncode: int = 0) -> None:
        self._stdout, self._status = stdout, status
        self.returncode = returncode
        self.calls = 0
        self.args: list[str] = []

    def __call__(self, *args, **kwargs):
        self.calls += 1
        self.args = list(args)
        return self._spawn()

    async def _spawn(self) -> "_FakeCurl429":
        return self

    async def communicate(self, data=None) -> tuple[bytes, bytes]:
        return self._stdout, self._status


def test_transport_429_raises_rate_limited_after_one_attempt(monkeypatch):
    """29.11.2026: анонимный API отдаёт 300 запросов / 14 ч, затем 429. Контракт адаптера —
    `raise_on_rate_limit=True`: транспорт ОБЯЗАН поднять `RateLimited` с первого ответа, иначе
    429 станет `None` и `_retry` сделает ещё три попытки на каждой из ~1900 страниц.

    Заглушён только транспорт (`asyncio.create_subprocess_exec`): путь
    `_curl_json -> fetch_json_retry -> fetch_bytes -> _curl_fetch` исполняется настоящий.
    Убери флаг из `_curl_json` — тест упадёт на числе попыток (4 вместо 1) и на
    `partial_error`."""
    curl = _FakeCurl429()
    monkeypatch.setattr(H, "_BACKEND", "curl")     # боевой дефолт, не зависим от .env прогона
    monkeypatch.setattr(asyncio, "create_subprocess_exec", curl)
    src = HirifySource()
    url = f"{CFG.api_url}?{hirify.HIRIFY_PARAMS}&page=1"

    assert asyncio.run(src._curl_json(url)) is None
    assert curl.calls == 1                                   # 429 не ретраится
    assert src.partial_error == "429 rate limited; повтор через ~14.0 ч"

    # После первого 429 источник в сеть больше не ходит: обход остановлен, а не продолжен.
    assert asyncio.run(src._curl_json(url)) is None
    assert curl.calls == 1


def test_rate_limit_stops_after_first_page_with_partial_error(monkeypatch):
    """29.11.2026: анонимный API отдаёт 300 запросов / 14 ч, затем 429. Нельзя делать
    1900 страниц × ретраи: первый 429 останавливает обход, ошибка уходит в отчёт."""
    src = HirifySource()
    calls: list[str] = []

    async def limited(_url, **_kw):
        calls.append(_url)
        raise RateLimited(3600)

    monkeypatch.setattr(hirify, "fetch_json_retry", limited)
    assert asyncio.run(src.collect()) == []
    assert len(calls) == 1
    assert src.partial_error is not None
    assert "429" in src.partial_error
    assert "1.0 ч" in src.partial_error


def test_rate_limit_mid_list_keeps_already_collected_pages(monkeypatch):
    """429 на странице 2 не должен выбрасывать страницу 1: частичный срез сохраняется,
    а ошибка уходит в `partial_error`; полноту списка в этом случае не проверяем, но
    WARNING называет и страницы, и вакансии — молчаливого усечения нет."""
    fake = _Log()
    monkeypatch.setattr(hirify, "log", fake)
    second = {**ITEM, "id": 712796, "slug": "712796-second"}
    src = HirifySource()

    async def fake_page(page):
        if page == 1:
            return {"data": [ITEM, second], "last_page": 2, "total": 4, "per_page": 2}
        src._rate_limited = True
        src.partial_error = "429 rate limited; повтор через ~14.3 ч"
        return None

    monkeypatch.setattr(src, "_get_page", fake_page)
    monkeypatch.setattr(storage, "load_desc_cache", dict)
    out = asyncio.run(src.collect())
    assert [r.vacancy.id for r in out] == ["hirify_712795", "hirify_712796"]
    assert "429" in (src.partial_error or "")
    assert fake.warnings == [
        "hirify: 429 на 1 из 2 страниц — срез частичный: 2 из 4 вакансий; "
        "порог полноты не проверяем"]


def test_collect_refuses_a_truncated_list_instead_of_returning_it(monkeypatch):
    # РЕГРЕСС 08.08.2026: страница, не отдавшаяся после всех ретраев, превращалась в пустой
    # кусок, обход шёл дальше, и усечённый срез затирал кеш — потеря меньше 50 %-порога
    # санити-гейта, поэтому сбор считался успешным.
    page_data = {
        1: {"data": [{"id": 1, "slug": "a", "title": "A", "grades": [], "work_format": []}],
            "last_page": 3, "total": 3, "per_page": 1},
        3: {"data": [{"id": 3, "slug": "c", "title": "C", "grades": [], "work_format": []}]},
    }

    async def fake_page(page):
        return page_data.get(page)              # страница 2 не отдалась после ретраев

    async def fake_one(slug):
        return {"text": f"<p>full {slug}</p>"}

    src = HirifySource()
    monkeypatch.setattr(src, "_get_page", fake_page)
    monkeypatch.setattr(src, "_get_one", fake_one)
    monkeypatch.setattr(storage, "load_desc_cache", dict)

    with pytest.raises(ListIncomplete):
        asyncio.run(src.collect())


# ── Протухший кеш вместо tldr, когда бюджет enrich исчерпан ────────────────────

#: мета-шапка карточки без регионов/английского/вилки. Эмодзи записаны escape'ами
#: намеренно: консоль проекта в cp1251, и упавший тест иначе печатается ошибкой кодека.
BARE_HEADER = "<p>\U0001f30d Remote · \U0001f4cc hirify.me</p>"


def _stale_hit(desc, at):
    return {"sig": "2026-07-01T00:00:00Z", "description_html": desc, "requirement": "", "at": at}


def test_stale_description_survives_when_the_enrich_budget_is_spent(monkeypatch):
    # РЕГРЕСС 08.08.2026: протухшая по времени запись уходила в todo, не влезала в бюджет и
    # перезаписывалась шапкой+tldr — уже скачанное описание ТЕРЯЛОСЬ. Протухшее лучше tldr.
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(tz=timezone.utc) - timedelta(days=20)).isoformat()
    items = [
        {"id": 1, "slug": "a", "title": "A", "updated_at": "2026-07-01T00:00:00Z",
         "created_at": "2026-07-01T00:00:00Z", "grades": [], "work_format": [], "tldr": "tldr A"},
        {"id": 2, "slug": "b", "title": "B", "updated_at": "2026-07-01T00:00:00Z",
         "created_at": "2026-07-02T00:00:00Z", "grades": [], "work_format": [], "tldr": "tldr B"},
    ]
    monkeypatch.setattr(hirify, "CFG", HirifyCfg(enrich_max=1))

    async def fake_page(page):
        return {"data": items, "last_page": 1, "total": 2, "per_page": 2}

    fetched = []

    async def fake_one(slug):
        fetched.append(slug)
        return {"text": f"<p>fresh {slug}</p>"}

    src = HirifySource()
    monkeypatch.setattr(src, "_get_page", fake_page)
    monkeypatch.setattr(src, "_get_one", fake_one)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {
        "hirify_1": _stale_hit("<p>old A</p>", old),
        "hirify_2": _stale_hit("<p>old B</p>", old)})

    out = asyncio.run(src.collect())
    by = {r.vacancy.id: r for r in out}
    assert fetched == ["b"]                                   # бюджет 1 -> свежайшей
    assert by["hirify_2"].description_html == BARE_HEADER + "<p>fresh b</p>"
    assert by["hirify_1"].description_html == "<p>old A</p>"  # НЕ шапка+tldr
    assert by["hirify_1"].enriched is True
    assert by["hirify_1"].enriched_at == old                  # метка не обнуляется: обновим позже


def test_failed_refetch_keeps_the_stale_description(monkeypatch):
    """Пере-обогащение протухшей карточки не удалось -> старое описание не стираем."""
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(tz=timezone.utc) - timedelta(days=20)).isoformat()
    item = {"id": 1, "slug": "a", "title": "A", "updated_at": "2026-07-01T00:00:00Z",
            "created_at": "2026-07-01T00:00:00Z", "grades": [], "work_format": [],
            "tldr": "tldr A"}
    monkeypatch.setattr(hirify, "CFG", HirifyCfg(enrich_max=1))

    async def fake_page(page):
        return {"data": [item], "last_page": 1, "total": 1, "per_page": 1}

    async def broken(slug):
        return None

    src = HirifySource()
    monkeypatch.setattr(src, "_get_page", fake_page)
    monkeypatch.setattr(src, "_get_one", broken)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {
        "hirify_1": _stale_hit("<p>old A</p>", old)})

    out = asyncio.run(src.collect())
    assert (out[0].description_html, out[0].enriched, out[0].enriched_at) == (
        "<p>old A</p>", True, old)


def test_never_enriched_card_gets_the_budget_before_the_stale_one(monkeypatch):
    # Арифметика: 18k вакансий при бюджете 600/день и жизни записи 14 дней. Если бюджет
    # съедает экспирация, никогда-не-обогащённый хвост не доходит до enrich НИКОГДА.
    # У протухшей описание переживает прогон, у новой альтернатива — tldr.
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(tz=timezone.utc) - timedelta(days=20)).isoformat()
    items = [
        {"id": 1, "slug": "stale", "title": "A", "updated_at": "2026-07-01T00:00:00Z",
         "created_at": "2026-07-09T00:00:00Z", "grades": [], "work_format": []},   # СВЕЖЕЕ
        {"id": 2, "slug": "new", "title": "B", "updated_at": "2026-07-02T00:00:00Z",
         "created_at": "2026-07-01T00:00:00Z", "grades": [], "work_format": []},   # старее
    ]
    monkeypatch.setattr(hirify, "CFG", HirifyCfg(enrich_max=1))

    async def fake_page(page):
        return {"data": items, "last_page": 1, "total": 2, "per_page": 2}

    fetched = []

    async def fake_one(slug):
        fetched.append(slug)
        return {"text": f"<p>fresh {slug}</p>"}

    src = HirifySource()
    monkeypatch.setattr(src, "_get_page", fake_page)
    monkeypatch.setattr(src, "_get_one", fake_one)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {
        "hirify_1": _stale_hit("<p>old A</p>", old)})

    out = asyncio.run(src.collect())
    by = {r.vacancy.id: r for r in out}
    assert fetched == ["new"]
    assert by["hirify_2"].description_html == BARE_HEADER + "<p>fresh new</p>"
    assert by["hirify_1"].description_html == "<p>old A</p>"


def test_changed_vacancy_never_reuses_the_description_of_the_old_version(monkeypatch):
    # sig другой -> вакансию переписали. Старое описание относится к другой версии и как
    # fallback не годится: показать его было бы враньём, tldr честнее.
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(tz=timezone.utc) - timedelta(days=20)).isoformat()
    items = [{"id": 1, "slug": "a", "title": "A", "updated_at": "2026-07-30T00:00:00Z",
              "created_at": "2026-07-01T00:00:00Z", "grades": [], "work_format": [],
              "tldr": "tldr A"}]
    monkeypatch.setattr(hirify, "CFG", HirifyCfg(enrich_max=0))

    async def fake_page(page):
        return {"data": items, "last_page": 1, "total": 1, "per_page": 1}

    src = HirifySource()
    monkeypatch.setattr(src, "_get_page", fake_page)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {
        "hirify_1": _stale_hit("<p>old A</p>", old)})     # sig записи — 2026-07-01, вакансии — 07-30

    out = asyncio.run(src.collect())
    assert out[0].enriched is False
    assert "old A" not in out[0].description_html
    assert "tldr A" in out[0].description_html


def test_collect_caps_enrich_at_limit(monkeypatch):
    # объём > HIRIFY_ENRICH_MAX: за прогон тянем не больше лимита, остальное -> tldr
    monkeypatch.setattr("hrwork.infrastructure.sources.hirify.CFG", HirifyCfg(enrich_max=1))
    items = [
        {"id": i, "slug": f"s{i}", "title": f"T{i}",
         "created_at": f"2026-07-0{i}T00:00:00Z", "grades": [], "work_format": [],
         "tldr": f"tldr {i}"}
        for i in (1, 2, 3)
    ]

    async def fake_page(page):
        return {"data": items, "last_page": 1, "total": len(items)}

    fetched: list[str] = []

    async def fake_one(slug):
        fetched.append(slug)
        return {"text": f"<p>full {slug}</p>"}

    src = HirifySource()
    monkeypatch.setattr(src, "_get_page", fake_page)
    monkeypatch.setattr(src, "_get_one", fake_one)
    monkeypatch.setattr(storage, "load_desc_cache", dict)

    out = asyncio.run(src.collect())
    assert len(fetched) == 1                                  # лимит=1 -> одна дозагрузка
    assert fetched == ["s3"]                                  # свежайшая (created_at desc) в приоритете
    enriched = [r for r in out if r.enriched]
    assert len(enriched) == 1
    assert len(out) == 3                                      # остальные -> tldr-заглушки
