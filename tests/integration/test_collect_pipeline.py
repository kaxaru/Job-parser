"""`hh.py::collect` на реальном JSON-репозитории, но без сети.

Фейковый `Source` заменяет только внешний портал. Всё остальное — настоящее:
`collect()` -> `dedup_cross_source` -> `JsonVacancyRepository.save()` ->
`cache_meta.json` -> `load()`. Это ловит wiring-регрессии, которых unit-тесты
с `MagicMock(repo)` не видят.
"""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

import hh
from hrwork.application import collect, vacancy_history
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.storage import (
    JsonVacancyRepository,
    VacancyRecord,
    files,
    run_status,
)


class FakeSource:
    name = "fake"

    def __init__(self) -> None:
        self.records: list[VacancyRecord] = []

    async def collect(self) -> list[VacancyRecord]:
        return list(self.records)


def _record(vid: str) -> VacancyRecord:
    vac = build_vacancy(
        vid=vid, name="Python Developer", city="Москва", city_id="",
        salary=None, experience=None, schedule=Schedule.REMOTE,
        detect_text="Python", employer="Acme",
        created_at=None, published_at=None, responses=None, source="fake",
    )
    return VacancyRecord(vacancy=vac, url=f"https://example.test/{vid}",
                         description_html="<p>Python</p>", sig=vid, enriched=True)


pytestmark = pytest.mark.integration


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    raw = tmp_path / "vacancies_raw.json"
    meta = tmp_path / "cache_meta.json"
    fake = FakeSource()

    monkeypatch.setattr(files, "RAW_FILE", raw)
    monkeypatch.setattr(files, "META_FILE", meta)
    monkeypatch.setattr(files, "SOURCES", ["fake"])
    monkeypatch.setattr(run_status, "COLLECT_RUN_FILE", tmp_path / "collect_run.json")
    # История изменений вакансий (IDEA.5) — тоже в tmp_path, не в живом data/.
    monkeypatch.setattr(vacancy_history, "HISTORY_FILE", tmp_path / "vacancy_history.json")
    # Коллектор — `hrwork/application/collect.py` (hh.py — тонкая обёртка над ним).
    # Репозиторий подменяется на ФАБРИКЕ: она объявлена единственной точкой создания.
    monkeypatch.setattr(collect, "SOURCES", ["fake"])
    monkeypatch.setattr(collect, "vacancy_repository", lambda: JsonVacancyRepository(raw))
    monkeypatch.setattr(collect, "get_source", lambda name, proxies=(): fake)
    monkeypatch.setattr(collect, "load_proxies", lambda: SimpleNamespace(enabled=False))
    return SimpleNamespace(raw=raw, meta=meta, fake=fake, monkeypatch=monkeypatch)


def test_collect_persists_real_repository_and_meta(pipeline):
    pipeline.fake.records = [_record("fake_1")]

    out = asyncio.run(hh.collect(force=True))

    assert [(r.vacancy.id, r.vacancy.source) for r in out] == [("fake_1", "fake")]
    loaded = JsonVacancyRepository(pipeline.raw).load()
    assert [(r.vacancy.id, r.description_html) for r in loaded] == [
        ("fake_1", "<p>Python</p>")]

    meta = json.loads(pipeline.meta.read_text(encoding="utf-8"))
    assert (meta["count"], meta["sources"], meta["pre_dedup_by_source"]) == (
        1, ["fake"], {"fake": 1})
    assert isinstance(meta["collected_at"], (int, float))


def test_original_link_survives_dedup_and_source_outage_but_not_real_removal(pipeline):
    primary, secondary = FakeSource(), FakeSource()
    primary.name, secondary.name = "hh", "habr"
    portals = {"hh": primary, "habr": secondary}
    mp = pipeline.monkeypatch
    mp.setattr(collect, "SOURCES", ["hh", "habr"])
    mp.setattr(files, "SOURCES", ["hh", "habr"])
    mp.setattr(collect, "get_source", lambda name, proxies=(): portals[name])
    mp.setattr(collect, "COLLECT_SANITY_MIN", 1)
    mp.setattr(collect.storage, "cache_valid", lambda force: False)
    main = _record("123")
    alt = _record("habr_9")
    primary.records = [replace(main, vacancy=replace(main.vacancy, source="hh"))]
    secondary.records = [replace(alt, vacancy=replace(alt.vacancy, source="habr"))]
    repo = JsonVacancyRepository(pipeline.raw)

    asyncio.run(collect.run_collect())
    saved = repo.load()
    assert [r.id for r in saved] == ["123"]
    assert [(r.id, r.url) for r in saved[0].copies] == [("habr_9", "https://example.test/habr_9")]

    primary.records = saved
    secondary.records = []
    report = asyncio.run(collect.run_collect())
    assert report.sources["habr"].carried == 1
    assert [r.id for r in repo.load()[0].copies] == ["habr_9"]

    secondary.records = [replace(alt, vacancy=replace(alt.vacancy, id="habr_10", source="habr", name="QA"))]
    asyncio.run(collect.run_collect())
    assert [(r.id, len(r.copies)) for r in repo.load()] == [("123", 0), ("habr_10", 0)]


def test_sanity_gate_carries_previous_snapshot_of_degraded_source(pipeline):
    """Просадка источника не теряет его прошлые записи на реальном репозитории.

    Мягкий гейт (29.11.2026): просевший портал отдал 1 запись из 4 — в файл попадают его
    прошлые 3 + свежая, `collected_at` двигается. Раньше запись кеша отменялась целиком,
    и данные ВСЕХ порталов стояли замороженными до ручного --force.
    """
    prior = [_record(f"fake_{i}") for i in range(4)]
    JsonVacancyRepository(pipeline.raw).save(prior, pre_dedup_by_source={"fake": 4})

    # Свежая meta -> cache_valid() вернул бы кеш и collect не пошёл бы в источники.
    meta = json.loads(pipeline.meta.read_text(encoding="utf-8"))
    meta["collected_at"] = 0
    pipeline.meta.write_text(json.dumps(meta), encoding="utf-8")

    pipeline.fake.records = [_record("fake_0")]
    pipeline.monkeypatch.setattr(collect, "COLLECT_SANITY_MIN", 3)
    pipeline.monkeypatch.setattr(collect, "COLLECT_MIN_RATIO", 0.5)

    out = asyncio.run(hh.collect(force=False))

    assert [r.vacancy.id for r in out] == [f"fake_{i}" for i in range(4)]
    assert [r.vacancy.id for r in JsonVacancyRepository(pipeline.raw).load()] == [
        f"fake_{i}" for i in range(4)]
    meta_after = json.loads(pipeline.meta.read_text(encoding="utf-8"))
    assert meta_after["pre_dedup_by_source"] == {"fake": 4}
    assert meta_after["collected_at"] != 0
