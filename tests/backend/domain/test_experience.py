"""Грейд из ТАЙТЛА: границы слов, а не вхождение подстроки.

`Experience.from_grades` — мягкий парсер ЯРЛЫКОВ порталов, и его `in`-сравнение там
намеренно (`Midweight`, `Mid-level`). На полном тайтле та же логика даёт ложные срабатывания:
`middleware` -> middle, `internal`/`international` -> intern. `from_title` — отдельный
контракт для тайтла; словарь при этом остаётся общим.
"""
import pytest

from hrwork.domain.experience import Experience


@pytest.mark.parametrize("title, expected", [
    ("Middleware Engineer", None),
    ("Internal Tools Engineer", None),
    ("International Product Designer", None),
    ("Data Platform Internals Engineer", None),
    ("Senior Python Engineer", Experience.BETWEEN_3_6),
    ("Team Lead", Experience.MORE_6),
    ("Principal Engineer", Experience.MORE_6),
    ("Middle Python Developer", Experience.BETWEEN_1_3),
    ("Mid-level Backend", Experience.BETWEEN_1_3),
    ("Junior QA", Experience.BETWEEN_1_3),
    ("Software Engineer Intern 2027", Experience.NONE),
    ("Internship", Experience.NONE),
    ("Entry-Level Developer", Experience.NONE),
    ("Trainee", Experience.NONE),
    ("Python Developer", None),
    ("", None),
])
def test_experience_from_title_uses_word_boundaries(title, expected):
    assert Experience.from_title(title) is expected


def test_experience_from_grades_still_accepts_portal_labels():
    """Ярлыки порталов (`Midweight`, `Mid-level`) не должны терять `in`-совпадение."""
    assert Experience.from_grades(["Midweight"]) is Experience.BETWEEN_1_3
    assert Experience.from_grades(["Mid-level"]) is Experience.BETWEEN_1_3
