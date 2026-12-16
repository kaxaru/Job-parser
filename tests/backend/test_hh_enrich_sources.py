"""`hh.py enrich` трогает только записи hh, а не чужие источники (P1.4).

Регрессия P2.8/P1.3: клиент HH пересобирает стек/роль по тексту карточки и пишет `_dt`.
Если прогнать через него ВЕСЬ кеш, getmatch/hirify теряют свой `_dt`, роль и навыки,
которых нет в сниппете hh. Проверяем оба режима (`--only-empty` и обычный) и оба пути
получения текста (из кеша описаний и из карточки).
"""
import asyncio
from pathlib import Path

import pytest

import hh
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.role import Role
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure import storage
from hrwork.infrastructure.sources import hh as hh_source
from hrwork.infrastructure.storage import VacancyRecord, files
from hrwork.infrastructure.storage.repository import JsonVacancyRepository

GETMATCH_TEXT = "Data Engineer Kafka ClickHouse"
GETMATCH_SNIPPET = "Kafka"
HH_ID = "hh_1"
GETMATCH_ID = "getmatch_1"


class _NoProxies:
    enabled = False
    size = 0


def _record(vid: str, *, source: str, name: str, detect_text: str) -> VacancyRecord:
    return VacancyRecord(
        vacancy=build_vacancy(
            vid=vid, name=name, city="", city_id="", salary=None, experience=None,
            schedule=Schedule.REMOTE, detect_text=detect_text, employer="Acme",
            created_at=None, published_at=None, responses=None, source=source),
        requirement="", sig=f"sig-{vid}")


def _setup(tmp_path: Path, monkeypatch) -> JsonVacancyRepository:
    path = tmp_path / "vacancies_raw.json"
    monkeypatch.setattr(files, "META_FILE", tmp_path / "cache_meta.json")
    monkeypatch.setattr(hh, "vacancy_repository", lambda: JsonVacancyRepository(path))
    monkeypatch.setattr(hh, "load_proxies", lambda *a, **k: _NoProxies())
    return JsonVacancyRepository(path)


@pytest.mark.parametrize("only_empty", [False, True], ids=["all", "only-empty"])
@pytest.mark.parametrize("use_desc_cache", [False, True], ids=["network", "desc-cache"])
def test_enrich_passes_only_hh_records_and_keeps_getmatch_fields(
        tmp_path, monkeypatch, only_empty, use_desc_cache):
    repo = _setup(tmp_path, monkeypatch)
    hh_rec = _record(HH_ID, source="hh", name="Python Developer", detect_text="Python Developer")
    foreign = VacancyRecord(
        vacancy=build_vacancy(
            vid=GETMATCH_ID, name="Data Engineer", city="", city_id="", salary=None,
            experience=None, schedule=Schedule.REMOTE, detect_text=GETMATCH_TEXT,
            employer="DataCo", created_at=None, published_at=None, responses=None,
            source="getmatch"),
        requirement=GETMATCH_SNIPPET, detect_text=GETMATCH_TEXT, sig=f"sig-{GETMATCH_ID}")
    repo.save([hh_rec, foreign])

    cache = {}
    if use_desc_cache:
        cache = {
            HH_ID: {"sig": f"sig-{HH_ID}", "description_html": "<p>hh from cache</p>",
                    "requirement": "Python Django", "at": "2026-12-16T10:00:00+03:00"},
            # Ловушка: если чужую запись всё-таки передадут клиенту, кеш перепишет её `_dt`.
            GETMATCH_ID: {"sig": f"sig-{GETMATCH_ID}", "description_html": "<p>wrong</p>",
                          "requirement": "foreign cached text",
                          "at": "2026-12-16T10:00:00+03:00"},
        }
    monkeypatch.setattr(storage, "load_desc_cache", lambda: cache)

    fetched: list[str] = []

    async def fake_detail(self, vac_id: str) -> tuple[str, str]:
        fetched.append(vac_id)
        return "Python Django", "<p>hh fetched</p>"

    monkeypatch.setattr(hh_source.HHHtmlClient, "_fetch_detail", fake_detail)

    asyncio.run(hh.enrich(only_empty=only_empty))

    saved = repo.load()
    by_id = {r.id: r for r in saved}
    hh_back = by_id[HH_ID]
    assert hh_back.description_html == ("<p>hh from cache</p>" if use_desc_cache
                                        else "<p>hh fetched</p>")
    assert hh_back.requirement == "Python Django"
    assert fetched == ([] if use_desc_cache else [HH_ID])

    gm = by_id[GETMATCH_ID]
    assert gm.vacancy.source == "getmatch"
    assert gm.detect_text == GETMATCH_TEXT
    assert gm.requirement == GETMATCH_SNIPPET
    assert gm.description_html == ""
    assert gm.vacancy.role is Role.DATA_ENG
    assert gm.vacancy.techs == ["ClickHouse", "Kafka"]
