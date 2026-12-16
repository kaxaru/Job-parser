"""Тесты дозагрузки карточек HH: сбой сети не затирает описания; инкремент по кешу."""
import asyncio

import pytest

from hrwork.domain.employment import Employment
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure import storage
from hrwork.infrastructure.sources import hh
from hrwork.infrastructure.sources.hh import (
    HHHtmlClient,
    _rebuild_techs,
    _record_from_search_item,
)
from hrwork.infrastructure.storage import VacancyRecord, files
from hrwork.infrastructure.storage.repository import JsonVacancyRepository


def _rec(vid="1", req="старый текст", desc="<p>старое описание</p>", sig=""):
    v = build_vacancy(vid=vid, name="Dev", city="", city_id="", salary=None,
                      experience=None, schedule=Schedule.OFFICE, detect_text="Dev",
                      employer="", created_at=None, published_at=None, responses=None,
                      source="hh")
    return VacancyRecord(vacancy=v, requirement=req, description_html=desc, sig=sig)


def test_enrich_failure_keeps_existing(monkeypatch):
    client = HHHtmlClient()
    rec = _rec()

    async def fail(vac_id):
        return "", ""

    monkeypatch.setattr(client, "_fetch_detail", fail)
    asyncio.run(client._enrich(rec))
    assert rec.requirement == "старый текст"
    assert rec.description_html == "<p>старое описание</p>"


@pytest.mark.parametrize("state, expected", [
    # 29.11.2026: текущая схема HH — данные карточки вложены в vacancyFull.vacancy,
    # keySkills — плоский список. Старый путь давал пустоту на каждой карточке.
    ({"vacancyView": {"vacancyFull": {"vacancy": {
        "description": "<p>fresh</p>", "keySkills": ["Python", "Django"]}}}},
     ("Python Django fresh", "<p>fresh</p>")),
    # Прежняя схема: то же тело лежало прямо в vacancyView, keySkills — словарём.
    ({"vacancyView": {"description": "<p>old</p>",
                      "keySkills": {"keySkill": ["Go"]}}},
     ("Go old", "<p>old</p>")),
])
def test_fetch_detail_reads_both_state_schemas(monkeypatch, state, expected):
    client = HHHtmlClient()

    async def fake_state(url):
        return state

    monkeypatch.setattr(client, "_get_state", fake_state)
    monkeypatch.setattr(hh, "PAGE_DELAY", 0)
    assert asyncio.run(client._fetch_detail("1")) == expected


def test_client_sends_session_cookie(monkeypatch):
    """29.11.2026: без кук `/vacancy/<id>` отдаёт DDoS-Guard, enrich получал 0 описаний.
    Куки читаются из hh_state.json и уходят в транспорт, а не теряются в адаптере."""
    monkeypatch.setattr(hh, "read_json_or", lambda *_a, **_kw: {
        "cookies": [{"name": "sid", "value": "secret", "domain": ".hh.ru"}]})
    client = HHHtmlClient()
    assert client._cookie == "sid=secret"
    seen: dict[str, object] = {}

    async def fake_fetch(url, **kw):
        seen.update(kw)
        return b"html"

    monkeypatch.setattr(hh, "fetch_bytes", fake_fetch)
    assert asyncio.run(client._curl("https://hh.ru/vacancy/1")) == "html"
    assert seen["cookie"] == "sid=secret"


def test_enrich_stops_after_consecutive_empty(monkeypatch):
    """Если сессия/доступ сломаны, 20k карточек × ретраи — 45 минут впустую.
    После N подряд пустых enrich обязан остановиться и оставить ERROR в логе."""
    client = HHHtmlClient()
    calls: list[str] = []

    async def fail(vac_id):
        calls.append(vac_id)
        return "", ""

    monkeypatch.setattr(client, "_fetch_detail", fail)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {})
    monkeypatch.setattr(hh, "CONCURRENCY", 1)
    monkeypatch.setattr(hh, "HH_ENRICH_BATCH_MULT", 1)
    monkeypatch.setattr(hh, "CFG", hh.HhCfg(enrich_stop_after_empty=5))
    records = [_rec(vid=str(i), req="", desc="") for i in range(20)]

    asyncio.run(client.run_enrich(records))
    assert len(calls) == 5
    assert "5 карточек подряд без описания" in (client.enrich_error or "")


def test_enrich_caps_simultaneous_card_requests(monkeypatch):
    """P1.1, 15.12.2026: при HH_CONCURRENCY=40 первая пачка из 160 карточек ушла 40
    одновременными запросами, HH ответил HTML без состояния на всех, и enrich встал.
    У карточек свой потолок, независимый от веера поиска."""
    monkeypatch.setattr(hh, "CFG", hh.HhCfg(enrich_concurrency=2))
    client = HHHtmlClient()
    active = 0
    peak = 0

    async def slow(vac_id):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return True

    monkeypatch.setattr(client, "_enrich", slow)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {})
    records = [_rec(vid=str(i), req="", desc="") for i in range(10)]

    asyncio.run(client.run_enrich(records))

    assert peak == 2


def test_enrich_success_overwrites(monkeypatch):
    client = HHHtmlClient()
    rec = _rec()

    async def ok(vac_id):
        return "python docker", "<p>новое</p>"

    monkeypatch.setattr(client, "_fetch_detail", ok)
    asyncio.run(client._enrich(rec))
    assert rec.requirement == "python docker"
    assert rec.description_html == "<p>новое</p>"
    assert rec.enriched is True                       # успех помечает запись обогащённой
    assert rec.detect_text == "Dev python docker"     # ровно текст, ушедший в build_vacancy
    assert "Python" in rec.vacancy.techs              # техи пере-собраны из текста карточки


def test_enrich_uses_cache_and_fetches_only_changed(monkeypatch):
    client = HHHtmlClient()
    # id1 неизменён (sig совпадает с кешем) -> из кеша; id2 переоткрыт (sig другой) -> дозагрузка
    r1 = _rec(vid="1", req="", desc="", sig="t1")
    r2 = _rec(vid="2", req="", desc="", sig="t2-new")

    monkeypatch.setattr(storage, "load_desc_cache", lambda: {
        "1": {"sig": "t1", "description_html": "<p>cached 1</p>", "requirement": "java"},
        "2": {"sig": "t2-old", "description_html": "<p>stale 2</p>", "requirement": "go"},
    })
    fetched = []

    async def ok(vac_id):
        fetched.append(vac_id)
        return "python", f"<p>fresh {vac_id}</p>"

    monkeypatch.setattr(client, "_fetch_detail", ok)
    asyncio.run(client.run_enrich([r1, r2]))

    assert fetched == ["2"]                            # неизменную (id1) НЕ тянем
    assert r1.description_html == "<p>cached 1</p>"    # из кеша
    assert r1.requirement == "java"                   # текст карточки тоже восстановлен
    assert r1.enriched is True
    assert "Java" in r1.vacancy.techs                 # техи пере-собраны из кешированного текста
    assert r1.detect_text == "Dev java"               # тот же текст сохранён в записи (`_dt`)
    assert r2.description_html == "<p>fresh 2</p>"     # переоткрытую дозагрузили
    assert r2.enriched is True


def test_record_from_search_item_sets_sig_and_domain():
    item = {"vacancyId": 42, "name": "Python Dev", "creationTime": "2026-05-01T00:00:00+03:00",
            "publicationTime": {"$": "2026-05-02T00:00:00+03:00"},
            "workExperience": "between1And3",
            "workFormats": [{"workFormatsElement": ["REMOTE"]}]}
    r = _record_from_search_item(item, city="Москва", city_id="1")
    assert r.sig == "2026-05-02T00:00:00+03:00"       # publicationTime приоритетнее
    assert r.enriched is False                        # до enrich описания нет
    assert r.detect_text == "Python Dev"              # ровно текст стадии 1 (тайтл)
    v = r.vacancy
    assert v.id == "42"
    assert v.city == "Москва"                         # город — из поиска, не из area
    assert v.schedule.hh_code == "remote"
    assert v.experience.hh_id == "between1And3"


def test_record_salary_zero_bound_and_missing():
    base = {"vacancyId": 1, "name": "Dev"}
    # from=0 — валидная граница, не «нет вилки» (is None, не truthiness — как Salary.from_raw)
    z = _record_from_search_item({**base, "compensation": {"from": 0, "to": 100_000,
                                                          "currencyCode": "RUR"}},
                                 city="М", city_id="1")
    assert z.vacancy.salary is not None
    assert z.vacancy.salary.mid == 50_000
    # вилки нет вовсе -> None, а не Salary-шелуха
    n = _record_from_search_item({**base, "compensation": {"currencyCode": "RUR"}},
                                 city="М", city_id="1")
    assert n.vacancy.salary is None


# ── Форма оформления: структурное поле hh (разведка 10.08.2026) ───────────────────────

def _hh_item(**over):
    base = {"vacancyId": 7, "name": "Python Dev", "creationTime": "2026-05-01T00:00:00+03:00",
            "publicationTime": {"$": "2026-05-02T00:00:00+03:00"}}
    return {**base, **over}


def test_labor_contract_checkbox_becomes_the_domain_form():
    r = _record_from_search_item(_hh_item(acceptLaborContract=True),
                                 city="М", city_id="1")
    assert r.vacancy.employment == (Employment.LABOR_CODE,)
    assert r.portal_employment == (Employment.LABOR_CODE,)


def test_civil_law_contract_list_becomes_the_domain_forms():
    item = _hh_item(acceptLaborContract=False, civilLawContracts=[
        {"civilLawContractsElement": ["SELF_EMPLOYED", "INDIVIDUAL_ENTREPRENEUR"]}])
    r = _record_from_search_item(item, city="М", city_id="1")
    assert r.vacancy.employment == (Employment.SELF_EMPLOYED, Employment.SOLE_TRADER)


def test_employer_who_filled_nothing_leaves_the_form_unstated():
    # 444 из 712 вакансий замера: галочки не проставлены -> «не указано», а не «нет ТК»
    r = _record_from_search_item(_hh_item(acceptLaborContract=False), city="М", city_id="1")
    assert r.vacancy.employment == ()


def test_field_and_text_add_up_instead_of_replacing_each_other():
    """Галочка говорит про ТК, текст карточки — про самозанятость: обе формы обязаны
    оказаться на вакансии. Поле есть только у hh и заполнено не всегда, поэтому текст
    не отбрасывается; текст называет форму не всегда, поэтому не отбрасывается поле."""
    item = _hh_item(acceptLaborContract=True)
    r = _record_from_search_item(item, city="М", city_id="1")
    r.requirement = "Возможна работа как самозанятый"
    _rebuild_techs(r)
    assert r.vacancy.employment == (Employment.LABOR_CODE, Employment.SELF_EMPLOYED)


def test_portal_answer_survives_a_save_load_roundtrip():
    """Ответ поля портала пересчитать из текста нельзя, поэтому он лежит в raw отдельно.
    Без этого правка словаря форм (смена EMPLOYMENT_SIG) молча теряла бы всё, что
    работодатель сказал ГАЛОЧКОЙ, а не прозой."""
    item = _hh_item(acceptLaborContract=True, civilLawContracts=[
        {"civilLawContractsElement": ["INDIVIDUAL_PERSON"]}])
    rec = _record_from_search_item(item, city="М", city_id="1")
    raw = JsonVacancyRepository._to_dict(rec)
    assert raw["employment"] == ["labor_code", "civil_contract"]
    back = JsonVacancyRepository._from_dict({**raw, "_ev": "устаревшая-сигнатура"})
    assert back.portal_employment == (Employment.LABOR_CODE, Employment.CIVIL_CONTRACT)
    assert back.vacancy.employment == (Employment.LABOR_CODE, Employment.CIVIL_CONTRACT)


# ── Чужие записи в кеше: enrich hh не затирает их доменные поля (P1.3) ───────────────

def test_rebuild_keeps_countries_and_employment_of_a_non_hh_record(tmp_path, monkeypatch):
    """`hh.py enrich` прогоняет ВСЕ записи кеша: id чужого источника может совпасть с id
    вакансии hh, и карточка приходит по чужой записи. Пересборка из её текста не вправе
    обнулять страны найма и формы оформления, которые источник уже установил: `_to_dict`
    пишет их из `Vacancy`, поэтому один enrich безвозвратно терял их на диске (P1.3)."""
    rec = VacancyRecord(
        vacancy=build_vacancy(
            vid="42", name="Backend Engineer", city="Берлин", city_id="de",
            salary=None, experience=None, schedule=Schedule.REMOTE,
            detect_text="Backend Engineer", employer="Acme", created_at=None,
            published_at=None, responses=None, source="hirify",
            countries=("Германия", "Польша")),
        url="https://hirify.me/jobs/42")
    rec.vacancy.employment = (Employment.SELF_EMPLOYED,)     # так запись пришла из кеша

    client = HHHtmlClient()

    async def foreign_card(vac_id):
        return "python docker", "<p>fresh</p>"

    monkeypatch.setattr(client, "_fetch_detail", foreign_card)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: {})  # не читаем реальный data/
    asyncio.run(client.run_enrich([rec]))

    monkeypatch.setattr(files, "META_FILE", tmp_path / "cache_meta.json")
    repo = JsonVacancyRepository(tmp_path / "vacancies_raw.json")
    repo.save([rec])
    back = repo.load()[0]

    assert back.requirement == "python docker"    # enrich действительно прогнал пересборку
    assert back.vacancy.source == "hirify"
    assert [c.name for c in back.vacancy.countries] == ["Германия", "Польша"]
    assert back.vacancy.employment == (Employment.SELF_EMPLOYED,)
    assert "Python" in back.vacancy.techs         # техи hh по-прежнему собраны из текста
