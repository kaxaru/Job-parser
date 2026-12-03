"""Один бакет «места нет» на все порталы — доменная REMOTE_CITY, а не своя строка у адаптера.

АУДИТ 08.08.2026. Константа `domain/models.py::REMOTE_CITY` заводилась ровно ради этого
(инцидент 07.08.2026: himalayas писал «Worldwide», остальные — «Remote», и один и тот же
случай делился на бакеты 11 978 против 219). Три адаптера в неё всё-таки не сводили:

  * `talanto.py::_clean_city` брал первый сегмент location как есть — «Anywhere in the World»
    (326 записей в кеше), «Worldwide» (8), «World» (5), «Удалённо»/«Удаленно» (3);
  * `getmatch.py::_city` отдавал подпись location_items ДО фолбэка — «Весь мир» (43),
    «Worldwide» (12);
  * `jobicy.py::_city` оставлял «Anywhere» (7) намеренно, «потому что читается».

Итог — четыре строки в срезе 01_cities вместо одной. Подпись пользователю видна только
в карточке, а КЛЮЧОМ она работает в фасете городов ленты и в отчёте, поэтому намеренность
по jobicy устарела: читаемость одной карточки не стоит расщеплённого бакета.

Границу тоже фиксируем: уточнённая география («Remote - United States», «EMEA», «Европа»)
НЕ сводится — там названо ограничение найма, и терять его нельзя.

P2.21 (03.12.2026): словарь ярлыков живёт в домене (`country.is_no_place`), адаптеры своих
наборов не держат. Поэтому матрица ниже проверяет КАЖДЫЙ адаптер против ВСЕГО словаря:
ярлык не может попасть в бакет города, но не в бакет страны.
"""
import pytest

from hrwork.domain.country import Country
from hrwork.domain.models import REMOTE_CITY
from hrwork.infrastructure.sources import getmatch, jobicy, talanto, weworkremotely

#: Адаптеры, отдающие географию найма отдельным полем портала: словарь «места нет» у них
#: ОДИН (доменный `country.is_no_place`), поэтому проверяем каждый против всего словаря.
SOURCES = ("getmatch", "talanto", "jobicy", "weworkremotely")

#: Единый словарь «места нет» в том виде, в каком подписи приходят от порталов: регистр и «ё»
#: не фиксированы, «Весь мир.» встречается с точкой. Пустая подпись сюда не входит: у talanto
#: отсутствующее поле — это "" (см. test_talanto.py::test_clean_city_collapses_country_lists),
#: а не ярлык «нанимаем везде».
NO_PLACE_LABELS = [
    "Anywhere", "Anywhere in the World", "Worldwide", "World", "Global",
    "Remote", "Remote work", "Весь мир", "Весь мир.", "Везде",
    "Удалённо", "Удаленно", "Удаленка", "Удаленная работа",
]


def _city_of(source: str, raw: str) -> str:
    """Подпись города, которую адаптер положит в Vacancy для данной локации портала."""
    if source == "getmatch":
        it = {"id": 1, "position": "Python-разработчик", "location_items": [{"label": raw}]}
        return getmatch._normalize(it).vacancy.city
    if source == "talanto":
        it = {"id": "1", "title": "Python-разработчик", "location": raw}
        return talanto._normalize(it).vacancy.city
    if source == "weworkremotely":
        it = {"title": "Acme: Python Engineer",
              "link": "https://weworkremotely.com/remote-jobs/acme-python-engineer",
              "guid": "https://weworkremotely.com/remote-jobs/acme-python-engineer",
              "region": raw}
        return weworkremotely._normalize(it).vacancy.city
    it = {"id": 1, "jobTitle": "Python Engineer", "jobGeo": raw}
    return jobicy._normalize(it).vacancy.city


def test_remote_city_is_the_literal_bucket_key():
    assert REMOTE_CITY == "Remote"


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("label", NO_PLACE_LABELS)
def test_no_place_label_becomes_the_shared_remote_city(source, label):
    assert _city_of(source, label) == "Remote"


@pytest.mark.parametrize("label", NO_PLACE_LABELS)
def test_no_place_label_is_also_excluded_from_the_country_bucket(label):
    """Тот же ярлык не создаёт бакет и в странах: один словарь на city и country.

    Раньше списки жили копиями по адаптерам, и «Worldwide» оказывалось городом, но не
    страной — одно состояние делилось на бакеты двух фасетов сразу."""
    assert Country.from_label(label) is None


def test_all_portals_land_in_a_single_bucket():
    """Цель формулируется как одна строка в отчёте: сколько бы ни было исходных подписей,
    бакет один."""
    assert len({_city_of(source, "Worldwide") for source in SOURCES}) == 1


def test_talanto_country_list_collapses_to_its_first_segment():
    """`location` у talanto — до 2400 симв. списка стран; «места нет» берётся из первого
    сегмента до запятой, а не из всей строки."""
    assert _city_of(
        "talanto", "Anywhere in the World, 🇦🇩 Andorra, 🇦🇱 Albania") == "Remote"


@pytest.mark.parametrize("source, raw, expected", [
    ("getmatch", "Москва", "Москва"),
    ("getmatch", "Европа", "Европа"),                  # широкая, но НАЗВАННАЯ география
    ("talanto", "Remote - United States", "Remote - United States"),
    ("talanto", "Удалённо по РФ", "Удалённо по РФ"),
    ("talanto", "Москва (м. Киевская)", "Москва (м. Киевская)"),
    ("jobicy", "EMEA", "EMEA"),
    ("jobicy", "Canada, USA", "Canada, USA"),
    ("weworkremotely", "USA Only", "USA Only"),
    ("weworkremotely", "Europe Only", "Europe Only"),
])
def test_named_geography_is_not_collapsed(source, raw, expected):
    assert _city_of(source, raw) == expected
