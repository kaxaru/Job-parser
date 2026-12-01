"""Адаптер jobicy.com: маппинг внешней схемы в домен (ACL). Сеть не трогается.

Портал отдаёт ГРЕЙД полем — в отличие от arbeitnow и web3, где его нет вовсе и `experience`
остаётся пустым. Шкала своя; выравнивание в доменные корзины — главное, что здесь
проверяется: один и тот же «senior» с любого портала обязан попасть в одну корзину, иначе
поедут и отбор кандидатов, и срезы аналитики.
"""
import pytest

from hrwork.domain.experience import Experience
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.sources import jobicy


def _jobicy(**kw):
    base = {
        "id": "144843",
        "url": "https://jobicy.com/jobs/144843-python-engineer",
        "jobSlug": "144843-python-engineer",
        "jobTitle": "Python Engineer",
        "companyName": "Acme Inc",
        "jobIndustry": ["Software Engineering"],
        "jobType": ["Full-Time"],
        "jobGeo": "Anywhere",
        "jobLevel": "Midweight",
        "jobExcerpt": "Build backend services",
        "jobDescription": "<p>Python, FastAPI, PostgreSQL</p>",
        "pubDate": "2026-08-06T16:30:02+00:00",
    }
    return {**base, **kw}


def test_jobicy_maps_card_to_domain():
    r = jobicy._normalize(_jobicy())
    v = r.vacancy
    assert v.id == "jobicy_144843"
    assert v.name == "Python Engineer"
    assert v.employer == "Acme Inc"
    assert v.source == "jobicy"
    assert v.schedule is Schedule.REMOTE          # портал целиком про удалёнку
    assert r.url == "https://jobicy.com/jobs/144843-python-engineer"


@pytest.mark.parametrize("level, expected", [
    ("Entry-Level, Junior", Experience.NONE),     # вилка грейдов -> самый младший
    ("Junior", Experience.BETWEEN_1_3),
    ("Midweight", Experience.BETWEEN_1_3),
    ("Senior", Experience.BETWEEN_3_6),
    ("Director", Experience.MORE_6),
    ("Any", None),                                # «грейд не важен» — не «без опыта»
    ("", None),
])
def test_jobicy_level_maps_to_experience(level, expected):
    assert jobicy._normalize(_jobicy(jobLevel=level)).vacancy.experience is expected


@pytest.mark.parametrize("geo, expected", [
    # «Anywhere» = ограничений нет, и подпись у этого случая одна на все порталы — доменная
    # REMOTE_CITY (см. jobicy.py::_city и test_himalayas_no_restrictions_...). Своя строка
    # давала ВТОРОЙ бакет в фасете городов ленты рядом с «Remote» от остальных источников.
    ("Anywhere", "Remote"),
    ("USA", "USA"),
    ("APAC,  Australia", "APAC, Australia"),      # лишние пробелы схлопываются
    ("", "Remote"),
])
def test_jobicy_geo_becomes_city(geo, expected):
    # география найма — то же, что locationRestrictions у himalayas: «remote» на глобальном
    # рынке чаще всего значит «remote в пределах одной страны»
    v = jobicy._normalize(_jobicy(jobGeo=geo)).vacancy
    assert v.city == expected
    expected_countries = [] if geo in ("Anywhere", "") else [x.strip() for x in geo.split(",") if x.strip()]
    assert [c.name for c in v.countries] == expected_countries


def test_jobicy_iso_date_is_kept():
    assert jobicy._normalize(_jobicy()).vacancy.created_at == "2026-08-06T16:30:02+00:00"


def test_jobicy_bad_date_does_not_crash():
    assert jobicy._normalize(_jobicy(pubDate="не дата")).vacancy.created_at is None
