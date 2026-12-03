"""Страны найма: VO, мягкий разбор и перенос в Vacancy/raw."""
import pytest

from hrwork.domain.country import Country, is_no_place
from hrwork.domain.parsing import build_vacancy, parse_vacancy
from hrwork.domain.schedule import Schedule


@pytest.mark.parametrize("raw, expected", [
    ("  Германия  ", "Германия"),
    ("USA", "USA"),
    ("Anywhere", None),
    ("anywhere in the world", None),
    ("Worldwide", None),
    ("Global", None),
    ("удалённо", None),
    ("Везде", None),
    ("", None),
    (None, None),
])
def test_country_from_label_is_soft(raw, expected):
    assert Country.from_label(raw) == (Country(expected) if expected else None)


#: единый словарь «места нет» (`country.is_no_place`), записанный так, как его отдают порталы:
#: регистр и «ё» не фиксированы, «Весь мир.» встречается с точкой
NO_PLACE_LABELS = [
    "", "Anywhere", "anywhere", "anywhere in the world", "Worldwide", "worldwide",
    "World", "Global",
    "Remote", "Remote work", "Весь мир", "Весь мир.", "Везде",
    "Удалённо", "Удаленно", "Удаленка", "Удаленная работа",
]


@pytest.mark.parametrize("raw", NO_PLACE_LABELS)
def test_no_place_label_is_recognised_whatever_the_portal_spelling(raw):
    assert is_no_place(raw) is True


@pytest.mark.parametrize("raw", [
    "Германия", "USA", "Европа", "EMEA", "Canada, USA",
    "Remote - United States",              # география НАЗВАНА — ограничение не теряем
    "Удалённо по РФ",
    "Москва (м. Киевская)",
])
def test_named_geography_is_a_place(raw):
    assert is_no_place(raw) is False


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
