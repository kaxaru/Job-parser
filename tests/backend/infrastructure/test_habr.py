"""Адаптер career.habr.com: маппинг внешней схемы в домен (ACL). Сеть не трогается.

Три инварианта, ради которых тесты и написаны:
  * грейд приходит ДВУМЯ ярлыками (`qualification` и русская подпись) и обязан попасть
    в общую доменную корзину, иначе отбор под отклик поедет между порталами;
  * вилка месячная в `rur`, а `gross/net` портал не сообщает — не додумываем налог;
  * полное описание лежит только в JSON-LD карточки; список отдаёт навыки структурой,
    и без второй фазы источник всё равно обязан прийти в ленту со стеком.
"""
import asyncio
import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from hrwork.domain.experience import Experience
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure import storage
from hrwork.infrastructure.sources import habr


def _card(**kw):
    base = {
        "id": 1000167559,
        "href": "/vacancies/1000167559",
        "title": "Аналитик DWH",
        "remoteWork": True,
        "salaryQualification": {"title": "Старший (Senior)"},
        "publishedDate": {"date": "2026-11-29T17:27:18+03:00"},
        "company": {"title": "Джетлин"},
        "qualification": "Senior",
        "employment": "full_time",
        "salary": {"from": None, "to": None, "currency": None, "formatted": ""},
        "divisions": [{"title": "Аналитик по данным"}],
        "skills": [{"title": "Python"}, {"title": "FastAPI"}],
        "locations": [{"title": "Москва"}],
        "archived": False,
        "hidden": False,
    }
    return {**base, **kw}


def test_habr_maps_card_to_domain():
    r = habr._normalize(_card())
    v = r.vacancy
    assert v.id == "habr_1000167559"
    assert v.name == "Аналитик DWH"
    assert v.employer == "Джетлин"
    assert v.source == "habr"
    assert v.city == "Москва"
    assert v.schedule is Schedule.REMOTE
    assert r.url == "https://career.habr.com/vacancies/1000167559"


def test_habr_monthly_rur_salary_is_kept_as_is():
    """Портал не сообщает gross/net — вилка уходит как есть, без НДФЛ."""
    s = habr._normalize(_card(salary={
        "from": 200000, "to": 270000, "currency": "rur", "formatted": "от 200 000 до 270 000 ₽",
    })).vacancy.salary
    assert (s.frm, s.to, s.currency, s.gross) == (200000, 270000, "RUR", False)


def test_habr_missing_salary_is_none():
    assert habr._normalize(_card()).vacancy.salary is None


@pytest.mark.parametrize("qualification, salary_qualification, expected", [
    ("Junior", None, Experience.BETWEEN_1_3),
    ("Middle", None, Experience.BETWEEN_1_3),
    ("Senior", None, Experience.BETWEEN_3_6),
    ("Lead", None, Experience.MORE_6),
    ("Intern", None, Experience.NONE),
    (None, "Старший (Senior)", Experience.BETWEEN_3_6),   # ярлык только в русской подписи
    (None, None, None),                                  # «грейд не указан» — не «без опыта»
])
def test_habr_grade_labels_map_to_experience(qualification, salary_qualification, expected):
    card = _card(qualification=qualification,
                 salaryQualification={"title": salary_qualification} if salary_qualification else None)
    assert habr._normalize(card).vacancy.experience is expected


@pytest.mark.parametrize("remote, locations, expected_city, expected_schedule", [
    (True, [], "Remote", Schedule.REMOTE),
    (True, [{"title": "Москва"}], "Москва", Schedule.REMOTE),
    (False, [{"title": "Екатеринбург"}], "Екатеринбург", Schedule.OFFICE),
    (False, [], "", Schedule.OFFICE),
])
def test_habr_location_and_remote_flag(remote, locations, expected_city, expected_schedule):
    v = habr._normalize(_card(remoteWork=remote, locations=locations)).vacancy
    assert (v.city, v.schedule) == (expected_city, expected_schedule)


def test_habr_stack_is_detected_from_structured_skills_without_description():
    """Вторая фаза может не достаться (бюджет/сбой) — источник всё равно не пустой."""
    r = habr._normalize(_card())
    assert r.vacancy.techs == ["Python", "FastAPI"]
    assert r.enriched is False


@pytest.mark.parametrize("flag", [{"archived": True}, {"hidden": True}, {"id": None}])
def test_habr_archived_hidden_or_idless_card_is_dropped(flag):
    assert habr._normalize(_card(**flag)) is None


def test_habr_jsonld_description_is_extracted():
    html = ('<html><script type="application/ld+json">'
            '{"@type": "JobPosting", "description": "<p>Python, FastAPI</p>"}'
            '</script></html>')
    assert habr._description_from_html(html) == "<p>Python, FastAPI</p>"


def test_habr_jsonld_without_jobposting_is_not_a_description():
    html = ('<script type="application/ld+json">{"@type": "Organization", '
            '"description": "не вакансия"}</script>')
    assert habr._description_from_html(html) == ""


def test_habr_cached_description_keeps_its_fetch_time():
    r = habr._normalize(_card(), "<p>Python, FastAPI</p>",
                        enriched_at="2026-11-01T00:00:00+00:00")
    assert (r.description_html, r.enriched, r.enriched_at) == (
        "<p>Python, FastAPI</p>", True, "2026-11-01T00:00:00+00:00")


def test_habr_failed_refetch_keeps_cached_description(monkeypatch):
    """JSON-LD не пришёл -> протухшее описание этой же версии не стираем."""
    old = (datetime.now(tz=timezone.utc) - timedelta(days=20)).isoformat()
    cache = {"habr_1000167559": {
        "sig": "2026-11-29T17:27:18+03:00", "description_html": "<p>old</p>",
        "requirement": "", "at": old}}
    monkeypatch.setattr(habr, "CFG", dataclasses.replace(habr.CFG, enrich_max=1))

    async def fake_page(page):
        return {"list": [_card()], "meta": {"totalPages": 1, "totalResults": 1}}

    async def broken(vid):
        return ""

    src = habr.HabrSource()
    monkeypatch.setattr(src, "_get_page", fake_page)
    monkeypatch.setattr(src, "_get_detail", broken)
    monkeypatch.setattr(storage, "load_desc_cache", lambda: dict(cache))

    out = asyncio.run(src.collect())
    assert (out[0].description_html, out[0].enriched, out[0].enriched_at) == (
        "<p>old</p>", True, old)


def test_habr_missing_meta_aborts_instead_of_one_page(monkeypatch):
    """Нет meta.totalPages при непустом списке — это дрейф схемы, а не одна страница."""
    monkeypatch.setattr(habr, "CFG", dataclasses.replace(habr.CFG, enrich_max=0))

    async def fake_page(page):
        return {"list": [_card()]}

    src = habr.HabrSource()
    monkeypatch.setattr(src, "_get_page", fake_page)
    assert asyncio.run(src.collect()) == []


def test_habr_string_published_date_does_not_crash_the_source():
    """`_sig` вызывается до изоляции карточек — дрейф `publishedDate` не должен обнулять портал."""
    card = _card(publishedDate="2026-11-29T17:27:18+03:00")
    assert (habr._sig(card), habr._normalize(card).vacancy.created_at) == (
        "2026-11-29T17:27:18+03:00", "2026-11-29T17:27:18+03:00")


@pytest.mark.parametrize("page, total_pages, payload, expected", [
    (1, 34, None, True),                       # транспорт не отдал
    (2, 34, {"list": []}, True),               # HTTP-200 с пустым списком под троттлингом
    (34, 34, {"list": []}, False),             # последняя страница вправе быть пустой
    (2, 34, {"list": [{"id": 1}]}, False),
    (1, 0, {"list": []}, False),               # пустой портал — не сбой
])
def test_habr_empty_middle_page_is_a_hole(page, total_pages, payload, expected):
    assert habr._list_page_failed(page, total_pages, payload) is expected
