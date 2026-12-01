"""Страны найма: VO, мягкий разбор и перенос в Vacancy/raw."""
import pytest

from hrwork.domain.country import Country
from hrwork.domain.parsing import build_vacancy, parse_vacancy
from hrwork.domain.schedule import Schedule


@pytest.mark.parametrize("raw, expected", [
    ("  Германия  ", "Германия"),
    ("USA", "USA"),
    ("Anywhere", None),
    ("anywhere in the world", None),
    ("Worldwide", None),
    ("", None),
    (None, None),
])
def test_country_from_label_is_soft(raw, expected):
    assert Country.from_label(raw) == (Country(expected) if expected else None)


def test_country_many_deduplicates_and_rejects_no_place():
    assert [c.name for c in Country.many(["Германия", "германия", "", "Anywhere", "Польша"])] == [
        "Германия", "Польша"]


def test_build_vacancy_stores_countries_as_tuple():
    v = build_vacancy(
        vid="1", name="Python Dev", city="Берлин", city_id="", salary=None,
        experience=None, schedule=Schedule.REMOTE, detect_text="Python", employer="Acme",
        created_at=None, published_at=None, responses=None, source="hirify",
        countries=["Германия", "Польша", "Anywhere"],
    )
    assert [c.name for c in v.countries] == ["Германия", "Польша"]


def test_parse_vacancy_reads_countries_from_raw():
    raw = {
        "id": "hirify_1", "name": "Python Dev", "area": {"name": "Берлин", "id": ""},
        "salary": None, "experience": {"id": ""}, "schedule": {"id": "remote"},
        "employer": {"name": "Acme"}, "_source": "hirify",
        "_countries": ["Германия", "Польша"],
    }
    v = parse_vacancy(raw)
    assert [c.name for c in v.countries] == ["Германия", "Польша"]
