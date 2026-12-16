"""Смысловые дубли между порталами: группы разных названий одной вакансии.

Проверяется контракт `find_groups`: только кросс-портальные пары, первый ID — с портала,
который раньше в приоритете, группы не пересекаются и не собираются в цепочки, а защиты
(грейд, специализация, зарплата, стек, шаблон названия, отсутствие данных) держат разные
вакансии врозь. Описания-фикстуры длиннее `MIN_DESCRIPTION_CHARS` намеренно: короткие
tldr-заглушки порталов в сравнение не идут, и это проверяется отдельным случаем.
"""
from dataclasses import dataclass

import pytest

from hrwork.domain.models import Vacancy
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.salary import Salary
from hrwork.domain.similarity import DuplicateGroup, find_groups

PRIORITY = ["hh", "hirify", "talanto", "getmatch"]

#: Один и тот же содержательный текст: переопубликованная вакансия.
SAME_TEXT = (
    "Разрабатываем сервисы на Python, проектируем API, покрываем код тестами, проводим "
    "ревью, сопровождаем продукт в продакшене. Работаем в кросс-функциональной команде, "
    "обсуждаем требования и метрики, улучшаем надежность и скорость доставки."
)
#: Совсем другой текст: та же компания, другое название, другая вакансия.
OTHER_TEXT = (
    "We are hiring an office manager to keep the office running: ordering supplies, "
    "scheduling meetings, greeting guests and maintaining the calendar of the team. "
    "You will coordinate vendors and support everyday operations."
)
#: Короткая заглушка вместо описания — так выглядят talanto и hirify.
STUB_TEXT = "TLDR: Python developer, remote."


@dataclass
class Rec:
    """Минимальный носитель полей VacancyRecord — домен не знает про storage."""
    vacancy: Vacancy
    description_html: str = ""
    requirement: str = ""


def vac(vid: str, name: str, *, employer: str = "Рога и Копыта", source: str = "hh",
        salary: Salary | None = None, techs: list[str] | None = None) -> Vacancy:
    return build_vacancy(
        vid=vid, name=name, city="", city_id="", salary=salary, experience=None,
        schedule=None, detect_text=name, employer=employer, created_at=None,
        published_at=None, responses=None, source=source, techs=techs,
    )


def rec(vid: str, name: str, *, employer: str = "Рога и Копыта", source: str = "hh",
        salary: Salary | None = None, techs: list[str] | None = None,
        description_html: str = "", requirement: str = "") -> Rec:
    return Rec(vacancy=vac(vid, name, employer=employer, source=source, salary=salary,
                           techs=techs),
               description_html=description_html, requirement=requirement)


# ── Группировка ─────────────────────────────────────────────────────────────────────────

def test_ru_en_synonyms_and_word_order_make_one_group():
    """Перевод, перестановка слов и разные порталы — одна вакансия, лучший ID первым."""
    records = [
        rec("talanto_3", "Разработчик Python", source="talanto",
            salary=Salary(160_000, 190_000, "RUB")),
        rec("101", "Python-разработчик", source="hh", salary=Salary(150_000, 200_000, "RUR")),
        rec("hirify_2", "Python Developer", source="hirify",
            salary=Salary(150_000, 200_000, "RUR")),
    ]
    groups = find_groups(records, PRIORITY)
    assert groups == [DuplicateGroup(
        ids=("101", "hirify_2", "talanto_3"),
        reasons=(
            "совпадает компания: Рога и Копыта",
            "названия совпадают по смыслу",
            "общий стек: Python",
            "сопоставимая зарплата",
            "описания не хватает для сравнения",
        ),
    )]


def test_priority_orders_groups_and_their_first_ids():
    """Группы идут в порядке предпочтения их первых записей, входной порядок не важен."""
    records = [
        rec("t1", "Разработчик Python", employer="Альфа", source="talanto"),
        rec("g2", "Разработчик Python", employer="Бета", source="getmatch"),
        rec("h1", "Python-разработчик", employer="Альфа", source="hh"),
        rec("h2", "Python-разработчик", employer="Бета", source="hh"),
    ]
    groups = find_groups(records, PRIORITY)
    assert [group.ids for group in groups] == [("h1", "t1"), ("h2", "g2")]
    # Группы не пересекаются: каждый ID встречается ровно один раз.
    assert [vid for group in groups for vid in group.ids] == ["h1", "t1", "h2", "g2"]


def test_identical_descriptions_prove_same_vacancy_when_titles_differ():
    """Разные названия с общим телом описания — одна вакансия."""
    records = [
        rec("1", "Python-разработчик", source="hh", description_html=f"<p>{SAME_TEXT}</p>"),
        rec("2", "Python Backend Engineer", source="talanto", requirement=SAME_TEXT),
    ]
    groups = find_groups(records, PRIORITY)
    assert groups == [DuplicateGroup(
        ids=("1", "2"),
        reasons=(
            "совпадает компания: Рога и Копыта",
            "названия отличаются, но описания почти совпадают",
            "общий стек: Python",
        ),
    )]


def test_html_markup_does_not_hide_identical_descriptions():
    """Теги и сущности снимаются: сравнение идёт по содержательному тексту, не по HTML."""
    records = [
        rec("1", "Python-разработчик", source="hh",
            description_html=f"<div><p>{SAME_TEXT}</p></div>"),
        rec("2", "Разработчик Python", source="hirify", requirement=f"&quot;{SAME_TEXT}&quot;"),
    ]
    groups = find_groups(records, PRIORITY)
    assert [group.ids for group in groups] == [("1", "2")]


# ── Защиты: это РАЗНЫЕ вакансии ─────────────────────────────────────────────────────────

def test_different_grade_keeps_levels_apart():
    """Junior и senior с одинаковым стеком — разные позиции, а не копия."""
    records = [
        rec("1", "Junior Python developer", source="hh"),
        rec("2", "Senior Python developer", source="talanto"),
    ]
    assert find_groups(records, PRIORITY) == []


def test_different_specialization_keeps_roles_apart():
    """Python-разработчик и Python-аналитик — разные профессии при общем стеке."""
    records = [
        rec("1", "Python-разработчик", source="hh"),
        rec("2", "Python аналитик", source="talanto"),
    ]
    assert find_groups(records, PRIORITY) == []


@pytest.mark.parametrize("hh_salary,talanto_salary", [
    (Salary(100_000, 100_000, "RUR"), Salary(300_000, 300_000, "RUR")),
    (Salary(100_000, 100_000, "RUR"), Salary(100_000, 100_000, "USD")),
])
def test_incompatible_salary_keeps_vacancies_apart(hh_salary, talanto_salary):
    """Другая валюта или вдвое другая вилка — это не та же вакансия."""
    records = [
        rec("1", "Python-разработчик", source="hh", salary=hh_salary),
        rec("2", "Разработчик Python", source="talanto", salary=talanto_salary),
    ]
    assert find_groups(records, PRIORITY) == []


def test_disjoint_stack_keeps_vacancies_apart():
    """Одинаковое название, но разные технологии — разные вакансии."""
    records = [
        rec("1", "Python-разработчик", source="hh", techs=["Python"]),
        rec("2", "Разработчик Python", source="talanto", techs=["Java"]),
    ]
    assert find_groups(records, PRIORITY) == []


def test_same_portal_is_never_grouped():
    """История переопубликаций одного портала — не наше дело (как и в точном дедупе)."""
    records = [
        rec("1", "Python-разработчик", source="hh"),
        rec("2", "Разработчик Python", source="hh"),
    ]
    assert find_groups(records, PRIORITY) == []


def test_different_companies_are_not_grouped():
    records = [
        rec("1", "Python-разработчик", employer="Рога и Копыта", source="hh"),
        rec("2", "Разработчик Python", employer="Копыта и Рога", source="talanto"),
    ]
    assert find_groups(records, PRIORITY) == []


def test_anonymous_publications_are_not_grouped():
    """Пустой работодатель — нет опоры для склейки: у разных компаний бывает один тайтл."""
    records = [
        rec("1", "Python-разработчик", employer="", source="hh"),
        rec("2", "Разработчик Python", employer="", source="talanto"),
    ]
    assert find_groups(records, PRIORITY) == []


def test_role_only_template_titles_are_not_grouped():
    """«Разработчик» и «Программист» — шаблон без значимых слов, а не признак вакансии."""
    records = [
        rec("1", "Разработчик", source="hh"),
        rec("2", "Программист", source="talanto"),
    ]
    assert find_groups(records, PRIORITY) == []


def test_same_title_with_different_descriptions_is_not_grouped():
    """Совпавшее название не спасает, когда оба содержательных описания о разном."""
    records = [
        rec("1", "Python-разработчик", source="hh",
            description_html=f"<p>{SAME_TEXT}</p>"),
        rec("2", "Разработчик Python", source="talanto",
            description_html=f"<p>{OTHER_TEXT}</p>"),
    ]
    assert find_groups(records, PRIORITY) == []


def test_partial_title_without_description_is_not_enough():
    """Без описания частичного совпадения названия мало: нужен сильный титул."""
    records = [
        rec("1", "Python developer", source="hh"),
        rec("2", "Python backend developer", source="hirify"),
    ]
    assert find_groups(records, PRIORITY) == []


def test_stub_descriptions_are_ignored_not_compared():
    """tldr-заглушки порталов не считаются описанием: решение по названию, а не по ним."""
    records = [
        rec("1", "Python-разработчик", source="hh", requirement=STUB_TEXT),
        rec("2", "Разработчик Python", source="talanto", requirement=STUB_TEXT),
    ]
    groups = find_groups(records, PRIORITY)
    assert [group.ids for group in groups] == [("1", "2")]
    assert groups[0].reasons[-1] == "описания не хватает для сравнения"


# ── Цепочки ─────────────────────────────────────────────────────────────────────────────

def test_chain_a_b_c_does_not_glue_distant_members():
    """A~B и B~C, но A!~C: группа — только попарно совпавшие A и B."""
    records = [
        rec("A", "Python Django SQL разработчик", source="hh"),
        rec("B", "Python Django SQL Docker разработчик", source="talanto"),
        rec("C", "Python Django Docker разработчик", source="hirify"),
    ]
    groups = find_groups(records, PRIORITY)
    assert [group.ids for group in groups] == [("A", "B")]


def test_same_title_at_many_employers_keeps_companies_separate():
    """Одинаковые названия и стек не должны смешивать объявления разных компаний."""
    records: list[Rec] = []
    for i in range(5_000):
        employer = f"Компания {i}"
        records.append(rec(f"hh{i}", "Python-разработчик", employer=employer, source="hh"))
        records.append(rec(f"tal{i}", "Разработчик Python", employer=employer,
                           source="talanto"))
    groups = find_groups(records, PRIORITY)
    assert len(groups) == 5_000
    assert groups[0].ids == ("hh0", "tal0")
    assert groups[-1].ids == ("hh4999", "tal4999")
