"""Адаптер weworkremotely.com: маппинг RSS в домен (ACL). Сеть не трогается.

Ключевые решения, которые здесь пришпилены:
  * тайтл фида — `Company: Position`, и работодатель обязан отделиться от роли: иначе
    кросс-портальный дедуп (пара работодатель+тайтл) не склеит копию с hh;
  * `region` — география НАЙМА, а «Anywhere in the World» — отсутствие ограничения,
    то есть доменная REMOTE_CITY, а не отдельный бакет рядом с ним;
  * грейда структурой нет, поэтому он берётся только из тайтла общим словарём домена.
"""
import asyncio

import pytest

from hrwork.domain.experience import Experience
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.sources import weworkremotely
from hrwork.infrastructure.sources.base import ListIncomplete


def _item(**kw):
    base = {
        "title": "Acme: Senior Python Engineer",
        "link": "https://weworkremotely.com/remote-jobs/acme-senior-python-engineer",
        "guid": "https://weworkremotely.com/remote-jobs/acme-senior-python-engineer",
        "description": "<p>Python, FastAPI, PostgreSQL. Fully remote team.</p>",
        "pubDate": "Sun, 29 Nov 2026 14:20:51 +0000",
        "region": "Anywhere in the World",
        "skills": "Python, FastAPI",
        "category": "Back-End Programming",
        "type": "Full-Time",
    }
    return {**base, **kw}


def test_weworkremotely_maps_card_to_domain():
    r = weworkremotely._normalize(_item())
    v = r.vacancy
    assert v.id == "weworkremotely_acme-senior-python-engineer"
    assert v.name == "Senior Python Engineer"
    assert v.employer == "Acme"
    assert v.source == "weworkremotely"
    assert v.schedule is Schedule.REMOTE
    assert r.url == "https://weworkremotely.com/remote-jobs/acme-senior-python-engineer"
    assert v.countries == ()                            # Anywhere = страны нет


def test_region_only_strips_the_only_suffix():
    assert weworkremotely._countries("USA Only") == ["USA"]
    assert weworkremotely._countries("Anywhere in the World") == []
    assert weworkremotely._countries("Germany, Poland") == ["Germany", "Poland"]


def test_weworkremotely_title_without_company_keeps_the_role():
    v = weworkremotely._normalize(_item(title="Staff Engineer")).vacancy
    assert (v.employer, v.name) == ("", "Staff Engineer")


@pytest.mark.parametrize("region, expected", [
    ("Anywhere in the World", "Remote"),
    ("USA Only", "USA Only"),
    ("", "Remote"),
    ("  Europe   Only ", "Europe Only"),          # лишние пробелы схлопываются
])
def test_weworkremotely_region_becomes_city(region, expected):
    assert weworkremotely._normalize(_item(region=region)).vacancy.city == expected


def test_weworkremotely_rfc822_date_becomes_iso_utc():
    assert weworkremotely._normalize(_item()).vacancy.created_at == "2026-11-29T14:20:51+00:00"


@pytest.mark.parametrize("title, expected", [
    ("Senior Python Engineer", Experience.BETWEEN_3_6),
    ("Software Engineer Intern 2027", Experience.NONE),
    ("Staff Engineer", None),
])
def test_weworkremotely_grade_comes_from_title_only(title, expected):
    assert weworkremotely._normalize(_item(title="Acme: " + title)).vacancy.experience is expected


def test_weworkremotely_stack_is_detected_from_description():
    v = weworkremotely._normalize(_item()).vacancy
    assert v.techs == ["Python", "FastAPI", "PostgreSQL"]
    assert weworkremotely._normalize(_item()).enriched is True


def test_weworkremotely_card_without_guid_or_link_is_dropped():
    assert weworkremotely._normalize(_item(guid="", link="")) is None


def test_weworkremotely_missing_feed_aborts_the_snapshot(monkeypatch):
    """Один упавший фид — это потеря целой категории, а не «часть выдачи»."""
    async def fake_get(self, url):
        return url, (None if "devops" in url else [])

    monkeypatch.setattr(weworkremotely.WeworkremotelySource, "_get", fake_get)
    with pytest.raises(ListIncomplete, match=r"фидов не отдалось 1 из 5"):
        asyncio.run(weworkremotely.WeworkremotelySource().collect())


def test_weworkremotely_all_empty_feeds_abort_the_snapshot(monkeypatch):
    """Валидный XML с нулём item — тот же троттлинг, а не «портал опустел»."""
    async def fake_get(self, url):
        return url, []

    monkeypatch.setattr(weworkremotely.WeworkremotelySource, "_get", fake_get)
    with pytest.raises(ListIncomplete, match=r"фидов не отдалось 5 из 5"):
        asyncio.run(weworkremotely.WeworkremotelySource().collect())
