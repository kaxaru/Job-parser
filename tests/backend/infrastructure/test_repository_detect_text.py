"""P2.8: точный текст детекции (`_dt`) переживает сохранение и загрузку.

`build_vacancy` считает техи/роль/формы по ПОЛНОМУ тексту карточки, но в raw раньше
попадал только `snippet.requirement` — усечённая подпись. При смене `DETECT_SIG`/
`EMPLOYMENT_SIG` повторная детекция по ней меняла стек/роль у части кеша.
`VacancyRecord.detect_text` -> `_dt` хранит ровно тот текст, что ушёл в детекцию;
старый кеш без `_dt` читается прежним фолбэком (тайтл + requirement + responsibility).
"""
import ast
import json
from pathlib import Path

import pytest

from hrwork.domain.employment import Employment
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.role import Role
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.sources import arbeitnow
from hrwork.infrastructure.storage import files
from hrwork.infrastructure.storage.repository import JsonVacancyRepository, VacancyRecord

# Полный текст карточки: язык и форма оформления есть ТОЛЬКО здесь, а не в усечённом
# `requirement`. Ожидаемые значения — литералы из спецификации, не вычисление из кода.
FULL_TEXT = "Специалист Python самозанятость full_time Работа с данными."
ITEM = {
    "title": "Специалист",
    "tags": ["Python", "самозанятость"],
    "job_types": ["full_time"],
    "description": "Работа с данными.",
    "location": "Berlin",
    "url": "https://arbeitnow.com/jobs/1",
    "slug": "backend-engineer",
    "company_name": "Acme",
    "created_at": 1767225600,
}

LEGACY_RAW = {
    "id": "hh_1",
    "name": "Специалист",
    "snippet": {"requirement": "Python", "responsibility": "Docker"},
}


@pytest.fixture
def meta_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cache_meta.json"
    monkeypatch.setattr(files, "META_FILE", path)
    return path


def test_adapter_detects_by_the_full_text_and_stores_exactly_it():
    rec = arbeitnow._normalize(ITEM)

    assert rec.detect_text == FULL_TEXT
    assert rec.requirement == "Работа с данными."       # подпись усечена, текст — нет
    assert rec.vacancy.techs == ["Python"]
    assert rec.vacancy.role is Role.DEVELOPER           # язык из полного текста открыл фолбэк
    assert rec.vacancy.employment == (Employment.SELF_EMPLOYED,)


def test_full_text_survives_save_load_with_stale_detection_signatures(
        tmp_path: Path, meta_file: Path) -> None:
    path = tmp_path / "vacancies_raw.json"
    repo = JsonVacancyRepository(path)
    repo.save([arbeitnow._normalize(ITEM)])

    raw = json.loads(path.read_text(encoding="utf-8"))[0]
    assert raw["_dt"] == FULL_TEXT

    # Обычная загрузка: `_dv`/`_ev` совпадают с текущими сигнатурами.
    loaded = repo.load()[0]
    assert loaded.detect_text == FULL_TEXT
    assert loaded.vacancy.techs == ["Python"]
    assert loaded.vacancy.role is Role.DEVELOPER
    assert loaded.vacancy.employment == (Employment.SELF_EMPLOYED,)

    # Смена словарей (сигнатуры не совпали) -> детекция заново, но по ТОМУ ЖЕ тексту.
    # Пишем устаревшие подписи в файл и грузим публичным `load`, а не только `_from_dict`.
    stale = {**raw, "_dv": "устаревшая", "_ev": "устаревшая"}
    path.write_text(json.dumps([stale], ensure_ascii=False), encoding="utf-8")
    redetected = repo.load()[0]
    assert redetected.detect_text == FULL_TEXT
    assert redetected.vacancy.techs == ["Python"]
    assert redetected.vacancy.role is Role.DEVELOPER
    assert redetected.vacancy.employment == (Employment.SELF_EMPLOYED,)


def test_legacy_raw_without_dt_uses_snippet_fallback() -> None:
    rec = JsonVacancyRepository._from_dict(LEGACY_RAW)

    assert rec.detect_text == "Специалист Python Docker"
    assert rec.vacancy.techs == ["Python", "Docker"]


def test_legacy_responsibility_text_is_not_lost_on_rewrite() -> None:
    # `_to_dict` сериализует responsibility пустым, поэтому без `_dt` повторная загрузка
    # потеряла бы часть текста, которым считался стек. `_from_dict` сохраняет его в записи.
    rec = JsonVacancyRepository._from_dict(LEGACY_RAW)
    assert JsonVacancyRepository._to_dict(rec)["_dt"] == "Специалист Python Docker"


def test_text_equal_to_the_fallback_is_not_duplicated_in_json() -> None:
    vac = build_vacancy(
        vid="arbeitnow_1", name="Специалист", city="", city_id="", salary=None,
        experience=None, schedule=Schedule.OFFICE, detect_text="Специалист Python",
        employer="", created_at=None, published_at=None, responses=None,
        source="arbeitnow")
    rec = VacancyRecord(vacancy=vac, requirement="Python",
                        detect_text="Специалист Python")

    assert "_dt" not in JsonVacancyRepository._to_dict(rec)


# ── Структурный инвариант: адаптер не может сохранить не тот текст, что детектил ──────

_SOURCES = Path(__file__).resolve().parents[3] / "hrwork" / "infrastructure" / "sources"
# Не список имён, а обнаружение: новый адаптер обязан попасть под инвариант сам, иначе
# «забыли сохранить текст» всплывёт через полгода сменой сигнатуры словаря.
_ADAPTERS = sorted(
    path.stem for path in _SOURCES.glob("*.py")
    if "build_vacancy(" in path.read_text(encoding="utf-8")
)


def _keyword_values(node: ast.AST, func: str, keyword: str) -> list[ast.expr]:
    """Значения keyword'а `keyword` у вызовов `func(...)` внутри `node`."""
    values: list[ast.expr] = []
    for call in ast.walk(node):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                and call.func.id == func):
            continue
        values.extend(kw.value for kw in call.keywords if kw.arg == keyword)
    return values


@pytest.mark.parametrize("module", _ADAPTERS)
def test_every_adapter_stores_the_same_text_it_passes_to_build_vacancy(module: str) -> None:
    tree = ast.parse((_SOURCES / f"{module}.py").read_text(encoding="utf-8"))
    checked = 0
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        detected = _keyword_values(fn, "build_vacancy", "detect_text")
        if not detected:
            continue
        stored = _keyword_values(fn, "VacancyRecord", "detect_text")
        if stored:
            # Обычный ACL: build_vacancy и VacancyRecord получают ОДИН И ТОТ ЖЕ узел.
            assert len(detected) == 1 and len(stored) == 1
            assert ast.dump(stored[0]) == ast.dump(detected[0])
        else:
            # `hh.py::_rebuild_techs` пересобирает существующую запись присваиванием.
            assigned = [
                node.value
                for node in ast.walk(fn) if isinstance(node, ast.Assign)
                for target in node.targets
                if isinstance(target, ast.Attribute) and target.attr == "detect_text"
            ]
            assert len(detected) == 1 and len(assigned) == 1
            assert ast.dump(assigned[0]) == ast.dump(detected[0])
        checked += 1
    assert checked >= 1
