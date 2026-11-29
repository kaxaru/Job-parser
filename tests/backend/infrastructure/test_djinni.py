"""Адаптер djinni.co: маппинг RSS в домен (ACL). Сеть не трогается.

RSS не отдаёт работодателя, вилку и формат работы. Здесь пришпилено, что мы из этого
извлекаем, а что честно оставляем пустым:
  * грейд — только из тайтла;
  * формат — по ЯВНЫМ фразам описания (`fully remote`, `100% remote`, `удалённо`);
    слабые формулировки не должны красить офисную вакансию в удалёнку;
  * работодатель остаётся пустым: выдуманная компания сломала бы кросс-портальный дедуп.
"""
import pytest

from hrwork.domain.experience import Experience
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.sources import djinni


def _item(**kw):
    base = {
        "title": "Senior Python Developer",
        "link": "https://djinni.co/jobs/860283-senior-python-developer/",
        "guid": "https://djinni.co/jobs/860283-senior-python-developer/",
        "description": "<p>Python, FastAPI. Full-time, fully remote.</p>",
        "pubDate": "Sun, 29 Nov 2026 16:25:35 +0200",
        "category": "Python",
    }
    return {**base, **kw}


def test_djinni_maps_card_to_domain():
    r = djinni._normalize(_item())
    v = r.vacancy
    assert v.id == "djinni_860283-senior-python-developer"
    assert v.name == "Senior Python Developer"
    assert v.employer == ""
    assert v.source == "djinni"
    assert v.schedule is Schedule.REMOTE
    assert v.city == "Remote"
    assert r.url == "https://djinni.co/jobs/860283-senior-python-developer/"


def test_djinni_rfc822_date_becomes_iso_utc():
    """16:25 +02:00 = 14:25 UTC."""
    assert djinni._normalize(_item()).vacancy.created_at == "2026-11-29T14:25:35+00:00"


@pytest.mark.parametrize("description, expected", [
    ("<p>Full-time, fully remote.</p>", Schedule.REMOTE),
    ("<p>100% remote, EU timezone.</p>", Schedule.REMOTE),
    ("<p>Повністю віддалено.</p>", Schedule.REMOTE),
    ("<p>Hybrid in Kyiv.</p>", Schedule.HYBRID),
    ("<p>Гібрид: 3 дні в офісі, 2 дні віддалено.</p>", Schedule.HYBRID),
    ("<p>Fully remote; hybrid office optional.</p>", Schedule.HYBRID),
    ("<p>Можливість працювати віддалено.</p>", Schedule.OFFICE),  # не формат, а «можно»
    ("<p>Office in Kyiv.</p>", Schedule.OFFICE),
    ("<p>Remote-friendly office.</p>", Schedule.OFFICE),   # слабая фраза — не формат
    ("", Schedule.OFFICE),
])
def test_djinni_schedule_comes_from_explicit_phrases(description, expected):
    assert djinni._normalize(_item(description=description)).vacancy.schedule is expected


@pytest.mark.parametrize("title, expected", [
    ("Senior Python Developer", Experience.BETWEEN_3_6),
    ("Junior QA Engineer", Experience.BETWEEN_1_3),
    ("Python Developer", None),
])
def test_djinni_grade_comes_from_title_only(title, expected):
    assert djinni._normalize(_item(title=title)).vacancy.experience is expected


def test_djinni_stack_is_detected_from_description():
    v = djinni._normalize(_item()).vacancy
    assert v.techs == ["Python", "FastAPI"]


def test_djinni_card_without_guid_or_link_is_dropped():
    assert djinni._normalize(_item(guid="", link="")) is None
