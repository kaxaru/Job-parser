"""Санити-гейт сбора: МЯГКИЙ — просевший источник переносится, а не морозит весь кеш.

Договоры гейта, которые проверяются здесь:

1. Гейт судит только ВКЛЮЧЁННЫЕ источники (`config.SOURCES`). Портал, выключенный нами,
   не считается просевшим и не переносится — его записи уходят из кеша. Портал, который
   включён, а данных не дал (протух токен, упал адаптер), считается просевшим.
2. Гейт сравнивает pre-dedup объём с pre-dedup объёмом. База — fresh-объёмы прошлого
   прогона из `collect_run.json`, иначе `cache_meta.json::pre_dedup_by_source`, иначе
   мягкий фолбэк на post-dedup кеш (блокировки он не даёт).
3. Мягкий гейт (29.11.2026): просевшему источнику возвращаются ЕГО прошлые записи из одного
   `repo.load()`, здоровые источники сохраняются свежими. Раньше просадка одного портала
   отменяла запись кеша целиком и замораживала данные всех остальных.
4. Каждый исход прогона (ok/degraded/failed/skipped) пишется в `collect_run.json`:
   в эксплуатации поломка видна по отчёту, а не только по строке ERROR в логе.

Пороги спецификации (`COLLECT_MIN_RATIO` 0.5, `COLLECT_SANITY_MIN` 500) прибиты фикстурой
на ВЕСЬ модуль: иначе `.env` разработчика менял бы ожидаемые значения. Фикстура ставит их
и держателю юнит-тестов (`hh`), и самому оркестратору (`application/collect.py`).
"""
import asyncio
import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

import hh
from hrwork.application import collect as collect_mod
from hrwork.domain.models import Vacancy
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure import storage
from hrwork.infrastructure.sources.base import ListIncomplete
from hrwork.infrastructure.storage import VacancyRecord, atomic_write_json, files, run_status

# Ключ meta — контракт с файлом на диске, поэтому в тестах он ЛИТЕРАЛ, а не
# files.PRE_DEDUP_META_KEY: переименование ключа ломает совместимость с уже лежащим
# cache_meta.json, и тест обязан упасть.
META_KEY = "pre_dedup_by_source"


@pytest.fixture(autouse=True)
def spec_thresholds(monkeypatch):
    """Пороги СПЕЦИФИКАЦИИ у ОБОИХ держателей: юнит-тесты зовут `hh._degraded_source`,
    оркестрация — `application/collect.py::run_collect`. Числа записаны литералом:
    сравнивать вход с той же константой, с которой сравнивает реализация, значит не
    проверять порог вообще."""
    monkeypatch.setattr(hh, "COLLECT_MIN_RATIO", 0.5)
    monkeypatch.setattr(hh, "COLLECT_SANITY_MIN", 500)
    monkeypatch.setattr(collect_mod, "COLLECT_MIN_RATIO", 0.5)
    monkeypatch.setattr(collect_mod, "COLLECT_SANITY_MIN", 500)


# ─── _degraded_source: чистая функция гейта ───────────────────────────────────

def test_degraded_detects_source_collapse():
    prior = Counter({"hh": 30000, "hirify": 18000})
    # hh рухнул вдвое (блок), hirify цел -> флагим hh
    now = Counter({"hh": 12000, "hirify": 18000})
    assert hh._degraded_source(now, prior, ["hh", "hirify"]) == "hh"


def test_degraded_ok_when_stable_or_grows():
    prior = Counter({"hh": 30000, "hirify": 18000})
    now = Counter({"hh": 29500, "hirify": 19000})       # норм колебание/рост
    assert hh._degraded_source(now, prior, ["hh", "hirify"]) is None


def test_degraded_ignores_small_sources():
    # маленький источник ниже порога значимости (500) — не флагим (шум)
    prior = Counter({"tiny": 499})
    now = Counter({"tiny": 0})
    assert hh._degraded_source(now, prior, ["tiny"]) is None


def test_degraded_watches_a_source_at_the_significance_threshold():
    # ровно на пороге значимости источник уже под наблюдением: 249 < 500 * 0.5
    prior = Counter({"tiny": 500})
    now = Counter({"tiny": 249})
    assert hh._degraded_source(now, prior, ["tiny"]) == "tiny"


@pytest.mark.parametrize("collected, degraded", [
    (499, "hh"),      # ниже половины прошлого объёма -> просадка портала
    (500, None),      # ровно половина — порог не перейдён (сравнение строгое)
    (501, None),
])
def test_degraded_threshold_boundary(collected, degraded):
    assert hh._degraded_source(Counter({"hh": collected}),
                               Counter({"hh": 1000}), ["hh"]) == degraded


def test_source_removed_from_sources_is_not_a_collapse():
    # БАГ 08.08.2026: web3 убрали из SOURCES -> его ноль читался как блок портала,
    # запись кеша блокировалась КАЖДЫЙ прогон (meta пишется только после repo.save),
    # и сбор часами повторялся вхолостую до ручного --force.
    prior = Counter({"hh": 30000, "web3": 957})
    now = Counter({"hh": 30000})
    assert hh._degraded_source(now, prior, ["hh"]) is None


def test_enabled_source_with_empty_result_is_a_collapse():
    # Обратная половина того же сценария: web3 в SOURCES ЕСТЬ, а токен протух и портал
    # молча отдал [] — это ровно та поломка, ради которой гейт существует.
    prior = Counter({"hh": 30000, "web3": 957})
    now = Counter({"hh": 30000})
    assert hh._degraded_source(now, prior, ["hh", "web3"]) == "web3"


# ─── Оркестрация run_collect(): стаб-источники, стаб-репозиторий, файлы в tmp_path ──

class _StubSource:
    """Портал без сети: отдаёт заранее заданный список и считает вызовы."""

    def __init__(self, records: list[VacancyRecord]) -> None:
        self._records = records
        self.calls = 0

    async def collect(self) -> list[VacancyRecord]:
        self.calls += 1
        return list(self._records)


class _FailingSource:
    """Портал, который падает: исход прогона обязан быть `failed`, а не пустой срез."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.calls = 0

    async def collect(self) -> list[VacancyRecord]:
        self.calls += 1
        raise self._error


class _StubRepo:
    """Кеш в памяти, но meta — НАСТОЯЩАЯ: save() зовёт `storage/files.py::save_meta`, как
    делает `JsonVacancyRepository.save`. Подменять запись meta нельзя, иначе тест проверял
    бы заглушку: именно save_meta переписывает cache_meta.json целиком и владеет ключом
    базы санити-гейта."""

    def __init__(self, records: list[VacancyRecord]) -> None:
        self._records = list(records)
        self.saved: list[VacancyRecord] | None = None

    def exists(self) -> bool:
        return bool(self._records)

    def load(self) -> list[VacancyRecord]:
        return list(self._records)

    def save(self, records: list[VacancyRecord], *,
             pre_dedup_by_source: dict[str, int] | None = None) -> None:
        self.saved = list(records)
        self._records = list(records)
        files.save_meta(len(records), pre_dedup_by_source)


class _NoProxies:
    enabled = False
    size = 0


class _StubEnrichClient:
    """HHHtmlClient без браузера и сети: описания уже на месте."""

    def __init__(self, proxies: list[str] | None = None) -> None:
        self.proxies = proxies

    async def run_enrich(self, records: list[VacancyRecord], skip_filled: bool = False) -> None:
        return None


def _rec(source: str, i: int) -> VacancyRecord:
    """Запись кеша: гейту важны только источник и уникальность (id, работодатель+тайтл)."""
    return VacancyRecord(vacancy=Vacancy(
        id=f"{source}-{i}", name=f"Python Developer {i}", city="Москва", city_id="1",
        salary=None, experience=None, schedule=Schedule.REMOTE,
        employer=f"Company {source} {i}", source=source))


def _twin(source: str, i: int) -> VacancyRecord:
    """Запись, которую два портала опубликовали дословно: работодатель+тайтл совпадают,
    поэтому `dedup_cross_source` снимет копию с младшего по приоритету источника."""
    return VacancyRecord(vacancy=Vacancy(
        id=f"{source}-{i}", name=f"Python Developer {i}", city="Москва", city_id="1",
        salary=None, experience=None, schedule=Schedule.REMOTE,
        employer=f"Acme {i}", source=source))


def _batch(source: str, n: int, start: int = 0) -> list[VacancyRecord]:
    return [_rec(source, start + i) for i in range(n)]


def _meta(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _report_json(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _setup(tmp_path, monkeypatch, *, sources: list[str],
           cache: list[VacancyRecord], today: dict[str, list[VacancyRecord]],
           meta: dict[str, Any], cache_fresh: bool = False,
           failing: dict[str, Exception] | None = None) -> tuple[_StubRepo, Path, Path]:
    meta_path = tmp_path / "cache_meta.json"
    run_path = tmp_path / "collect_run.json"
    atomic_write_json(meta_path, meta, indent=2)
    repo = _StubRepo(cache)
    stubs: dict[str, Any] = {name: _StubSource(today.get(name, [])) for name in sources}
    for name, error in (failing or {}).items():
        stubs[name] = _FailingSource(error)
    # META_FILE подменяется у ВЛАДЕЛЬЦА схемы (storage/files.py): и запись, и чтение базы
    # гейта идут оттуда, оркестратор meta не трогает. Отчёт прогона — у своего владельца.
    monkeypatch.setattr(files, "META_FILE", meta_path)
    monkeypatch.setattr(run_status, "COLLECT_RUN_FILE", run_path)
    # Патчи — в оркестраторе: `hh.collect` — тонкая обёртка над ним.
    monkeypatch.setattr(collect_mod, "SOURCES", list(sources))
    monkeypatch.setattr(collect_mod, "JsonVacancyRepository", lambda *a, **k: repo)
    monkeypatch.setattr(collect_mod, "load_proxies", lambda *a, **k: _NoProxies())
    monkeypatch.setattr(collect_mod, "get_source", lambda name, proxies=(): stubs.get(name))
    # `hh.enrich` живёт в hh.py и берёт репозиторий/прокси из СВОЕГО модуля.
    monkeypatch.setattr(hh, "JsonVacancyRepository", lambda *a, **k: repo)
    monkeypatch.setattr(hh, "load_proxies", lambda *a, **k: _NoProxies())
    monkeypatch.setattr(storage, "cache_valid", lambda force=False: cache_fresh and not force)
    return repo, meta_path, run_path


def test_collapsed_source_is_carried_while_healthy_source_saves(tmp_path, monkeypatch):
    # ГЛАВНОЕ изменение: web3 отдал [] (токен протух), hh собрал привычное -> кеш пишется
    # свежим hh + прошлыми записями web3. Раньше просадка web3 отменяла запись ЦЕЛИКОМ.
    repo, meta_path, run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh", "web3"],
        cache=_batch("hh", 900) + _batch("web3", 957),
        today={"hh": _batch("hh", 1000, start=10_000), "web3": []},
        meta={"count": 1857, META_KEY: {"hh": 1000, "web3": 957}})

    report = asyncio.run(collect_mod.run_collect(force=False))

    assert report.status == "degraded"
    assert report.saved is True
    assert report.degraded == ("web3",)
    assert len(report.records) == 1957              # 1000 свежих hh + 957 перенесённых web3
    assert [o.status for o in report.sources.values()] == ["ok", "degraded"]
    web3 = report.sources["web3"]
    assert (web3.fresh, web3.prior, web3.carried, web3.total) == (0, 957, 957, 957)
    assert len(repo.saved or []) == 1957
    assert _meta(meta_path)[META_KEY] == {"hh": 1000, "web3": 957}
    assert _report_json(run_path)["status"] == "degraded"


def test_collapse_base_is_meta_pre_dedup_not_file(tmp_path, monkeypatch):
    # РЕГРЕССИЯ 08.08.2026: базой сравнения был POST-dedup файл (собрано 1000 -> сохранено 800),
    # поэтому сегодняшние 420 читались как «52 % от 800» и проходили гейт, хотя реальная
    # просадка портала — 58 %. Теперь они переносятся, а не блокируют весь кеш.
    _repo, meta_path, _run_path = _setup(
        tmp_path, monkeypatch,
        sources=["talanto"],
        cache=_batch("talanto", 800),                                  # post-dedup срез в файле
        today={"talanto": _batch("talanto", 420, start=10_000)},
        meta={"count": 800, META_KEY: {"talanto": 1000}})

    report = asyncio.run(collect_mod.run_collect(force=False))

    assert report.degraded == ("talanto",)
    assert report.sources["talanto"].prior == 1000
    assert report.sources["talanto"].carried == 800
    assert len(report.records) == 1220              # 420 свежих + 800 прошлых
    assert _meta(meta_path)[META_KEY] == {"talanto": 1220}   # база = то, что реально в кеше


@pytest.mark.parametrize("stored_meta", [
    {"count": 800},                              # meta от версии без ключа
    {"count": 800, "pre_dedup_by_source": {}},   # ключ есть, но пустой
    {"count": 800, "pre_dedup_by_source": {"talanto": "1000"}},   # битый тип значения
    {"count": 800, "pre_dedup_by_source": {"talanto": -5}},       # отрицательный счётчик
])
def test_soft_gate_uses_cache_fallback_when_meta_has_no_base(tmp_path, monkeypatch, stored_meta):
    # Первый прогон после апдейта: сравнивать не с чем, поэтому гейт НЕ флагит
    # (мягкий фолбэк на post-dedup кеш: 420 > 800 * 0.5), а базу записывает.
    repo, meta_path, _run_path = _setup(
        tmp_path, monkeypatch,
        sources=["talanto"],
        cache=_batch("talanto", 800),
        today={"talanto": _batch("talanto", 420, start=10_000)},
        meta=stored_meta)

    report = asyncio.run(collect_mod.run_collect(force=False))

    assert report.status == "ok"
    assert report.degraded == ()
    assert (report.sources["talanto"].prior, report.sources["talanto"].carried) == (800, 0)
    assert len(report.records) == 420
    assert len(repo.saved or []) == 420
    after = _meta(meta_path)
    assert after[META_KEY] == {"talanto": 420}     # база записана по СЕГОДНЯШНЕМУ pre-dedup
    assert after["count"] == 420                   # и дописана поверх свежей meta, а не вместо неё


def test_stored_base_holds_pre_dedup_volumes_not_what_survived_dedup(tmp_path, monkeypatch):
    # НАХОДКА 17 (вторая половина): база сравнения обязана хранить то, что портал РЕАЛЬНО
    # отдал. talanto переопубликовывает вакансии hh дословно, и кросс-портальный дедуп
    # снимает копии уже после подсчёта объёмов; запиши мы post-dedup число, завтрашний гейт
    # снова сравнивал бы разное с разным.
    _repo, meta_path, _run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh", "talanto"],
        cache=[],                                       # пустой кеш -> гейту сравнивать не с чем
        today={"hh": [_twin("hh", i) for i in range(3)],
               "talanto": [_twin("talanto", i) for i in range(3)] + _batch("talanto", 1, start=90)},
        meta={})

    result = asyncio.run(hh.collect(force=False))       # публичный контракт: список записей

    assert [(r.vacancy.id, r.vacancy.source) for r in result[:1]] == [("hh-0", "hh")]
    assert len(result) == 4                             # три копии talanto схлопнулись в пользу hh
    assert _meta(meta_path)[META_KEY] == {"hh": 3, "talanto": 4}


def test_collect_writes_cache_after_source_left_sources(tmp_path, monkeypatch):
    # БАГ 08.08.2026: web3 убран из SOURCES -> его 957 в базе валили гейт каждый прогон.
    repo, meta_path, _run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh"],
        cache=_batch("hh", 900) + _batch("web3", 957),
        today={"hh": _batch("hh", 1000, start=10_000)},
        meta={"count": 1857, META_KEY: {"hh": 1000, "web3": 957}})

    report = asyncio.run(collect_mod.run_collect(force=False))

    assert len(report.records) == 1000
    assert report.sources["web3"].status == "disabled"
    assert (report.sources["web3"].fresh, report.sources["web3"].carried) == (0, 0)
    assert report.degraded == ()
    assert len(repo.saved or []) == 1000
    assert _meta(meta_path)[META_KEY] == {"hh": 1000}   # выключенный портал ушёл и из базы


def test_all_sources_failing_does_not_overwrite_cache(tmp_path, monkeypatch):
    # Свежих записей нет вовсе -> сохранять нечего: кеш остаётся прошлым, collected_at
    # не двигается, а отчёт честно говорит `failed` и по каждому источнику — причину.
    repo, meta_path, run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh"],
        cache=_batch("hh", 900),
        today={},
        failing={"hh": RuntimeError("connection reset")},
        meta={"count": 900, META_KEY: {"hh": 1000}})

    report = asyncio.run(collect_mod.run_collect(force=False))

    assert report.status == "failed"
    assert report.saved is False
    assert report.sources["hh"].status == "failed"
    assert report.sources["hh"].error == "connection reset"
    assert len(report.records) == 900                    # вернулся прошлый срез
    assert repo.saved is None
    assert _meta(meta_path)[META_KEY] == {"hh": 1000}
    run = _report_json(run_path)
    assert (run["status"], run["saved"], run["total"]) == ("failed", False, 900)


def test_incomplete_list_is_a_failed_outcome_not_silence(tmp_path, monkeypatch):
    # Неполный список портала раньше превращался в [] и терялся в логе. Теперь это `failed`
    # у источника: видно в отчёте, а его прошлые записи переносятся мягким гейтом.
    repo, _meta_path, run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh", "web3"],
        cache=_batch("hh", 900) + _batch("web3", 957),
        today={"hh": _batch("hh", 1000, start=10_000)},
        failing={"web3": ListIncomplete("4 из 10 страниц не отдались")},
        meta={"count": 1857, META_KEY: {"hh": 1000, "web3": 957}})

    report = asyncio.run(collect_mod.run_collect(force=False))

    assert report.status == "degraded"
    assert report.saved is True
    assert report.degraded == ("web3",)
    assert report.sources["web3"].status == "failed"
    assert report.sources["web3"].error == "4 из 10 страниц не отдались"
    assert report.sources["web3"].carried == 957
    assert len(report.records) == 1957
    assert len(repo.saved or []) == 1957
    assert _report_json(run_path)["status"] == "degraded"


def test_fresh_cache_short_circuits_collect_without_force(tmp_path, monkeypatch):
    repo, _meta_path, run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh"],
        cache=_batch("hh", 900),
        today={"hh": _batch("hh", 100, start=10_000)},
        meta={"count": 900, META_KEY: {"hh": 1000}},
        cache_fresh=True)

    report = asyncio.run(collect_mod.run_collect(force=False))

    assert report.status == "skipped"
    assert report.saved is False
    assert len(report.records) == 900        # отдан кеш, сбор не запускался
    assert report.sources == {}              # пропуск источников не касается
    assert repo.saved is None
    run = _report_json(run_path)
    assert (run["schema"], run["status"], run["saved"], run["total"]) == (
        1, "skipped", False, 900)


def test_force_saves_fresh_without_carry(tmp_path, monkeypatch):
    # Аварийный выход: --force снимает ОБА уровня защиты — и свежий кеш, и гейт; переноса нет.
    repo, meta_path, run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh"],
        cache=_batch("hh", 900),
        today={"hh": _batch("hh", 100, start=10_000)},      # 100 << 1000 * 0.5
        meta={"count": 900, META_KEY: {"hh": 1000}},
        cache_fresh=True)

    report = asyncio.run(collect_mod.run_collect(force=True))

    assert report.force is True
    assert report.status == "ok"
    assert report.degraded == ()
    assert (report.sources["hh"].prior, report.sources["hh"].carried) == (0, 0)
    assert len(report.records) == 100
    assert len(repo.saved or []) == 100
    assert _meta(meta_path)[META_KEY] == {"hh": 100}   # новая база — то, что реально собрано
    assert _report_json(run_path)["force"] is True


def test_report_schema_and_fresh_counts_feed_the_next_gate(tmp_path, monkeypatch):
    # Два прогона подряд. Отчёт — контракт с presentation, поэтому схема проверяется
    # целиком; база следующего гейта берётся из объёмов прошлого отчёта, а не из meta:
    # meta здесь намеренно слабее (400 < порога значимости) — иначе расхождение не видно.
    _repo, meta_path, run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh"],
        cache=[],
        today={"hh": _batch("hh", 600)},
        meta={})

    first = asyncio.run(collect_mod.run_collect(force=False))
    run = _report_json(run_path)

    assert first.status == "ok"
    assert set(run) == {"schema", "started_at", "finished_at", "status", "force", "saved",
                        "total", "cache_before", "degraded", "sources"}
    assert (run["schema"], run["status"], run["force"], run["saved"], run["total"]) == (
        1, "ok", False, True, 600)
    assert run["degraded"] == []
    assert run["cache_before"] == {"collected_at": None, "count": None}
    assert set(run["sources"]["hh"]) == {"status", "fresh", "prior", "carried", "total",
                                         "enriched", "duration_s", "error"}
    assert (run["sources"]["hh"]["status"], run["sources"]["hh"]["fresh"],
            run["sources"]["hh"]["prior"], run["sources"]["hh"]["carried"],
            run["sources"]["hh"]["error"]) == ("ok", 600, 0, 0, None)
    assert isinstance(run["sources"]["hh"]["duration_s"], float)

    # Второй прогон: портал просел до 250, meta-база лжёт (400 — ниже порога значимости).
    atomic_write_json(meta_path, {"count": 600, META_KEY: {"hh": 400}})
    monkeypatch.setattr(collect_mod, "get_source",
                        lambda name, proxies=(): _StubSource(_batch("hh", 250, start=20_000)))

    second = asyncio.run(collect_mod.run_collect(force=False))

    assert second.degraded == ("hh",)                    # база 600 из отчёта, не 400 из meta
    assert second.sources["hh"].prior == 600
    assert (second.sources["hh"].fresh, second.sources["hh"].carried) == (250, 600)
    assert len(second.records) == 850
    assert _report_json(run_path)["sources"]["hh"]["fresh"] == 250


def test_gate_base_after_degraded_run_includes_carried_records(tmp_path, monkeypatch):
    # Один провальный день не обнуляет защиту источника на завтра. База следующего гейта —
    # вклад источника в кеш (fresh + carried), как и `pre_dedup_by_source`, а не только
    # сегодняшние 100: иначе вчерашний перенос в 1000 записей перестал бы считаться объёмом
    # источника, и «просадка» после него не отличалась бы от роста с нуля.
    _repo, _meta_path, _run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh"],
        cache=_batch("hh", 1000),
        today={"hh": _batch("hh", 100, start=10_000)},
        meta={"count": 1000, META_KEY: {"hh": 1000}})

    first = asyncio.run(collect_mod.run_collect(force=False))
    assert (first.sources["hh"].fresh, first.sources["hh"].carried) == (100, 1000)
    assert first.degraded == ("hh",)

    monkeypatch.setattr(collect_mod, "get_source",
                        lambda name, proxies=(): _StubSource(_batch("hh", 300, start=20_000)))
    second = asyncio.run(collect_mod.run_collect(force=False))

    assert second.sources["hh"].prior == 1100          # fresh + carried прошлого прогона
    assert second.degraded == ("hh",)
    assert second.sources["hh"].carried == 1100        # все прошлые записи источника


def test_enrich_keeps_pre_dedup_base(tmp_path, monkeypatch):
    # Дозагрузка карточек тоже зовёт repo.save, а save_meta переписывает meta целиком.
    # Без переноса ключа enrich стирал бы базу гейта, и следующий сбор молча съезжал
    # на мягкий post-dedup фолбэк.
    repo, meta_path, _run_path = _setup(
        tmp_path, monkeypatch,
        sources=["talanto"],
        cache=_batch("talanto", 800),
        today={},
        meta={"count": 800, META_KEY: {"talanto": 1000}})
    monkeypatch.setattr(hh, "HHHtmlClient", _StubEnrichClient)

    asyncio.run(hh.enrich(only_empty=False))

    after = _meta(meta_path)
    assert after[META_KEY] == {"talanto": 1000}
    assert after["count"] == 800
    assert len(repo.saved) == 800
