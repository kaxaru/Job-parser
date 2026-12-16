"""Санити-гейт сбора: МЯГКИЙ — просевший источник переносится, а не морозит весь кеш.

Договоры гейта, которые проверяются здесь:

1. Гейт судит только ВКЛЮЧЁННЫЕ источники (`config.SOURCES`). Портал, выключенный нами,
   не считается просевшим и не переносится — его записи уходят из кеша. Портал, который
   включён, а данных не дал (протух токен, упал адаптер), считается просевшим.
2. Гейт сравнивает pre-dedup объём с pre-dedup объёмом. База — fresh-объёмы прошлого
   УДАЧНОГО прогона (`saved=true`) из `collect_run.json`, иначе
   `cache_meta.json::pre_dedup_by_source`, иначе мягкий фолбэк на post-dedup кеш
   (блокировки он не даёт). Отчёт `failed`/`skipped` базой не становится: его нули
   обнулили бы защиту источника на следующий день.
3. Мягкий гейт (29.11.2026): просевшему источнику возвращаются ЕГО прошлые записи из одного
   `repo.load()`, здоровые источники сохраняются свежими. Раньше просадка одного портала
   отменяла запись кеша целиком и замораживала данные всех остальных.
4. Каждый исход прогона (ok/degraded/failed/skipped) пишется в `collect_run.json`:
   в эксплуатации поломка видна по отчёту, а не только по строке ERROR в логе.

Пороги спецификации (`COLLECT_MIN_RATIO` 0.5, `COLLECT_SANITY_MIN` 500) прибиты фикстурой
на ВЕСЬ модуль: иначе `.env` разработчика менял бы ожидаемые значения. Фикстура ставит их
держателю порогов — оркестратору `application/collect.py`.
"""
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

import hh
from hrwork.application import collect as collect_mod
from hrwork.application import vacancy_history
from hrwork.domain.models import Vacancy
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure import storage
from hrwork.infrastructure.sources.base import ListIncomplete
from hrwork.infrastructure.storage import VacancyRecord, atomic_write_json, files, run_status

# Ключ meta — контракт с файлом на диске, поэтому в тестах он ЛИТЕРАЛ, а не
# files.PRE_DEDUP_META_KEY: переименование ключа ломает совместимость с уже лежащим
# cache_meta.json, и тест обязан упасть.
META_KEY = "pre_dedup_by_source"

#: Пороги СПЕЦИФИКАЦИИ как литералы: сравнивать вход с той же константой, с которой
#: сравнивает реализация, значит не проверять порог вообще.
MIN_RATIO = 0.5
SANITY_MIN = 500


@pytest.fixture(autouse=True)
def spec_thresholds(monkeypatch):
    """Пороги спецификации у держателя — `application/collect.py::run_collect`: юнит-тесты
    зовут `is_source_collapsed` с литералами `MIN_RATIO`/`SANITY_MIN`."""
    monkeypatch.setattr(collect_mod, "COLLECT_MIN_RATIO", MIN_RATIO)
    monkeypatch.setattr(collect_mod, "COLLECT_SANITY_MIN", SANITY_MIN)


# ─── is_source_collapsed: порог гейта для ОДНОГО источника ────────────────────

def test_collapse_detected_when_source_fell_below_ratio():
    # hh рухнул вдвое (блок) -> просадка портала
    assert collect_mod.is_source_collapsed(
        12000, 30000, min_ratio=MIN_RATIO, sanity_min=SANITY_MIN) is True


@pytest.mark.parametrize("fresh, prior", [
    (29500, 30000),      # норм колебание
    (30000, 30000),      # ровно как было
    (19000, 18000),      # рост
])
def test_no_collapse_on_stable_or_growing_source(fresh, prior):
    assert collect_mod.is_source_collapsed(
        fresh, prior, min_ratio=MIN_RATIO, sanity_min=SANITY_MIN) is False


def test_small_source_below_significance_threshold_is_not_watched():
    # маленький источник ниже порога значимости (500) — не флагим (шум)
    assert collect_mod.is_source_collapsed(
        0, 499, min_ratio=MIN_RATIO, sanity_min=SANITY_MIN) is False


def test_source_exactly_at_significance_threshold_is_watched():
    # ровно на пороге значимости источник уже под наблюдением: 249 < 500 * 0.5
    assert collect_mod.is_source_collapsed(
        249, 500, min_ratio=MIN_RATIO, sanity_min=SANITY_MIN) is True


@pytest.mark.parametrize("collected, degraded", [
    (499, True),      # ниже половины прошлого объёма -> просадка портала
    (500, False),     # ровно половина — порог не перейдён (сравнение строгое)
    (501, False),
])
def test_collapse_threshold_boundary(collected, degraded):
    assert collect_mod.is_source_collapsed(
        collected, 1000, min_ratio=MIN_RATIO, sanity_min=SANITY_MIN) is degraded


# ─── База гейта из отчёта прошлого прогона: только УДАЧНАЯ запись кеша ────────

@pytest.mark.parametrize("report", [
    # Упавший прогон: отчёт честный, но объёмов не несёт (кеш не тронут).
    {"status": "failed", "saved": False,
     "sources": {"hh": {"status": "failed", "fresh": 0, "carried": 0}}},
    # Скелет отчёта без `saved` (старая версия схемы/ручная правка) — не база.
    {"status": "ok", "sources": {"hh": {"status": "ok", "fresh": 0, "carried": 0}}},
    # `saved=false` при любом статусе значит «кеш не записан» -> объёмы не база.
    {"status": "ok", "saved": False,
     "sources": {"hh": {"status": "ok", "fresh": 0, "carried": 0}}},
    # Пропуск: сбор не запускался, источников в отчёте нет.
    {"status": "skipped", "saved": False, "sources": {}},
])
def test_report_that_did_not_save_the_cache_is_not_a_gate_base(report):
    # P1.2: нули такого отчёта, принятые за базу, делали prior=0 — просадка источника
    # невидима, и кеш перезаписывался без его записей.
    assert collect_mod._run_prior_counts(report) is None


@pytest.mark.parametrize("report, expected", [
    ({"status": "ok", "saved": True,
      "sources": {"hh": {"status": "ok", "fresh": 600, "carried": 0}}}, {"hh": 600}),
    ({"status": "degraded", "saved": True,
      "sources": {"hh": {"status": "degraded", "fresh": 100, "carried": 900}}},
     {"hh": 1000}),
])
def test_saved_run_report_is_the_gate_base(report, expected):
    # Нормальный/деградировавший, но СОХРАНЁННЫЙ прогон — база: fresh + carried.
    from_run = collect_mod._run_prior_counts(report)
    assert from_run is not None
    assert dict(from_run) == expected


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


class _PartialSource:
    """Портал отдал записи, но сообщил о неполноте среза через `partial_error`/`enrich_error`.

    Так ведут себя hirify (429 посреди пагинации) и hh (предохранитель enrich): адаптер
    жив, данные есть, но срез неполный — это `degraded`, а не `ok` и не `failed`."""

    def __init__(self, records: list[VacancyRecord], attr: str, error: str) -> None:
        self._records = records
        setattr(self, attr, error)
        self.calls = 0

    async def collect(self) -> list[VacancyRecord]:
        self.calls += 1
        return list(self._records)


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


def _described(source: str, i: int, *, html: str, enriched: bool) -> VacancyRecord:
    """Запись с непустым `description_html`: hirify/talanto кладут туда tldr-заглушку,
    и только флаг `enriched` говорит, что описание полное."""
    rec = _rec(source, i)
    rec.description_html = html
    rec.enriched = enriched
    return rec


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
    # История изменений вакансий — тоже в tmp_path: сбор в тесте не имеет права писать
    # в живой data/vacancy_history.json.
    monkeypatch.setattr(vacancy_history, "HISTORY_FILE", tmp_path / "vacancy_history.json")
    # Патчи — в оркестраторе: `hh.collect` — тонкая обёртка над ним. Репозиторий подменяется
    # на ФАБРИКЕ (единственная точка создания), а не на конкретном классе: тест проверяет
    # именно то, что потребители ходят через неё.
    monkeypatch.setattr(collect_mod, "SOURCES", list(sources))
    monkeypatch.setattr(collect_mod, "vacancy_repository", lambda: repo)
    monkeypatch.setattr(collect_mod, "load_proxies", lambda *a, **k: _NoProxies())
    monkeypatch.setattr(collect_mod, "get_source", lambda name, proxies=(): stubs.get(name))
    # `hh.enrich`/`hh.analyze` живут в hh.py и берут репозиторий/прокси из СВОЕГО модуля.
    monkeypatch.setattr(hh, "vacancy_repository", lambda: repo)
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


def test_failed_run_does_not_become_the_next_gate_base(tmp_path, monkeypatch):
    # P1.2: отчёт упавшего прогона (`fresh=0, carried=0, saved=false`) раньше считался базой
    # следующего гейта, потому что исключался только `skipped`. Второй прогон видел prior=0,
    # просадку web3 не ловил и сохранял кеш БЕЗ его 957 записей. Теперь база — meta прошлого
    # УДАЧНОГО среза, старые записи источника обязаны выжить.
    repo, meta_path, run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh", "web3"],
        cache=_batch("hh", 900) + _batch("web3", 957),
        today={},
        failing={"hh": RuntimeError("connection reset"),
                 "web3": RuntimeError("token expired")},
        meta={"count": 1857, META_KEY: {"hh": 1000, "web3": 957}})

    failed = asyncio.run(collect_mod.run_collect(force=False))

    assert failed.status == "failed"
    assert failed.saved is False
    assert repo.saved is None
    run = _report_json(run_path)
    assert (run["status"], run["saved"]) == ("failed", False)
    assert (run["sources"]["hh"]["fresh"], run["sources"]["hh"]["carried"]) == (0, 0)
    assert (run["sources"]["web3"]["fresh"], run["sources"]["web3"]["carried"]) == (0, 0)
    assert _meta(meta_path)[META_KEY] == {"hh": 1000, "web3": 957}   # кеш не тронут

    # Второй, частично деградировавший прогон: hh здоров, web3 снова упал (0 из 957).
    monkeypatch.setattr(
        collect_mod, "get_source",
        lambda name, proxies=(): _StubSource(_batch("hh", 1000, start=10_000))
        if name == "hh" else _FailingSource(RuntimeError("token expired")))
    second = asyncio.run(collect_mod.run_collect(force=False))

    assert second.status == "degraded"
    assert second.degraded == ("web3",)
    assert second.sources["web3"].prior == 957       # база из meta, а не 0 из failed-отчёта
    assert (second.sources["hh"].prior, second.sources["hh"].carried) == (1000, 0)
    assert (second.sources["web3"].fresh, second.sources["web3"].carried) == (0, 957)
    saved = repo.saved or []
    assert len(saved) == 1957                        # 1000 свежих hh + 957 прошлых web3
    assert sum(1 for r in saved if r.vacancy.source == "web3") == 957
    assert {r.vacancy.id for r in saved} >= {"web3-0", "web3-956"}
    assert _meta(meta_path)[META_KEY] == {"hh": 1000, "web3": 957}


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


@pytest.mark.parametrize("attr, error", [
    ("partial_error", "429 rate limited; повтор через ~30с"),
    ("enrich_error", "предохранитель enrich: лимит 60с"),
])
def test_source_with_records_and_partial_error_is_degraded(tmp_path, monkeypatch, attr, error):
    # P2.24: адаптер отдал записи и одновременно сообщил о неполноте среза. Это `degraded`:
    # не `ok` (иначе сигнал теряется), не `failed` (данные источника сохраняются).
    repo, _meta_path, run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh"], cache=[], today={}, meta={})
    monkeypatch.setattr(collect_mod, "get_source",
                        lambda name, proxies=(): _PartialSource(_batch("hh", 600), attr, error))

    report = asyncio.run(collect_mod.run_collect(force=False))

    assert report.status == "degraded"
    assert report.saved is True
    assert report.sources["hh"].status == "degraded"
    assert report.sources["hh"].error == error
    assert len(report.records) == 600
    assert len(repo.saved or []) == 600
    run = _report_json(run_path)
    assert (run["status"], run["sources"]["hh"]["status"], run["sources"]["hh"]["error"]) == (
        "degraded", "degraded", error)


def test_enriched_counts_only_full_descriptions_not_tldr_placeholders(tmp_path, monkeypatch):
    # P2.10: hirify/talanto кладут tldr/meta-заголовок в `description_html`, и отчёт
    # показывал полное покрытие (34 173/34 173). Полное описание — только флаг `enriched`.
    records = [
        _described("talanto", 0, html="<p>TL;DR: Python Developer</p>", enriched=False),
        _described("talanto", 1, html="<p>TL;DR: Python Developer</p>", enriched=False),
        _described("talanto", 2, html="<p>Полное описание вакансии</p>", enriched=True),
        _rec("talanto", 3),
    ]
    _repo, _meta_path, run_path = _setup(
        tmp_path, monkeypatch, sources=["talanto"], cache=[],
        today={"talanto": records}, meta={})

    report = asyncio.run(collect_mod.run_collect(force=False))

    talanto = report.sources["talanto"]
    assert (talanto.total, talanto.enriched) == (4, 1)
    assert _report_json(run_path)["sources"]["talanto"]["enriched"] == 1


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
    # enrich работает только по записям hh (P1.4), но save_meta всё равно переписывает
    # meta целиком — поэтому в кеше есть и hh-запись, на которой прогон доходит до save.
    repo, meta_path, _run_path = _setup(
        tmp_path, monkeypatch,
        sources=["talanto"],
        cache=_batch("talanto", 800) + _batch("hh", 1),
        today={},
        meta={"count": 801, META_KEY: {"talanto": 1000}})
    monkeypatch.setattr(hh, "HHHtmlClient", _StubEnrichClient)

    asyncio.run(hh.enrich(only_empty=False))

    after = _meta(meta_path)
    assert after[META_KEY] == {"talanto": 1000}
    assert after["count"] == 801
    assert len(repo.saved) == 801


# ─── База гейта как функция: _prior_by_source ─────────────────────────────────

def test_prior_base_falls_back_to_meta_when_report_has_no_base(tmp_path, monkeypatch):
    # P1.2: отчёт упавшего прогона базой не становится -> база берётся из
    # `cache_meta.json::pre_dedup_by_source`, а не из нулей отчёта.
    meta_path = tmp_path / "cache_meta.json"
    run_path = tmp_path / "collect_run.json"
    atomic_write_json(meta_path, {"count": 800, META_KEY: {"talanto": 1000}})
    atomic_write_json(run_path, {"status": "failed", "saved": False, "sources": {}})
    monkeypatch.setattr(files, "META_FILE", meta_path)
    monkeypatch.setattr(run_status, "COLLECT_RUN_FILE", run_path)
    # История изменений вакансий — тоже в tmp_path: сбор в тесте не имеет права писать
    # в живой data/vacancy_history.json.
    monkeypatch.setattr(vacancy_history, "HISTORY_FILE", tmp_path / "vacancy_history.json")

    assert dict(collect_mod._prior_by_source([])) == {"talanto": 1000}


def test_prior_base_falls_back_to_cache_records_when_meta_has_no_base(tmp_path, monkeypatch):
    # Первый прогон после апдейта: отчёта и ключа meta нет -> мягкий фолбэк на
    # post-dedup объёмы уже прочитанного кеша (порог мягче, ложной блокировки нет).
    meta_path = tmp_path / "cache_meta.json"
    run_path = tmp_path / "collect_run.json"
    atomic_write_json(meta_path, {"count": 3})
    atomic_write_json(run_path, {})
    monkeypatch.setattr(files, "META_FILE", meta_path)
    monkeypatch.setattr(run_status, "COLLECT_RUN_FILE", run_path)
    # История изменений вакансий — тоже в tmp_path: сбор в тесте не имеет права писать
    # в живой data/vacancy_history.json.
    monkeypatch.setattr(vacancy_history, "HISTORY_FILE", tmp_path / "vacancy_history.json")

    assert dict(collect_mod._prior_by_source(_batch("hh", 3))) == {"hh": 3}


# ─── Репозиторий — только через фабрику (P2.17) ───────────────────────────────

def test_run_collect_reads_the_repository_injected_through_the_factory(tmp_path, monkeypatch):
    # Коллектор создавал `JsonVacancyRepository()` сам: после смены бэкенда (фабрика -> Pg)
    # сбор продолжал бы писать JSON, а читатели ушли бы в другую базу. Здесь репозиторий
    # существует ТОЛЬКО как заглушка фабрики — настоящего файла в тесте нет вовсе.
    _repo, _meta_path, _run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh"],
        cache=_batch("hh", 900),
        today={"hh": _batch("hh", 100, start=10_000)},
        meta={"count": 900, META_KEY: {"hh": 900}},
        cache_fresh=True)

    report = asyncio.run(collect_mod.run_collect(force=False))

    assert report.status == "skipped"
    assert len(report.records) == 900
    assert (report.records[0].vacancy.id, report.records[-1].vacancy.id) == ("hh-0", "hh-899")


def test_run_collect_saves_into_the_repository_injected_through_the_factory(
        tmp_path, monkeypatch):
    repo, meta_path, _run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh"], cache=[], today={"hh": _batch("hh", 600)}, meta={})

    report = asyncio.run(collect_mod.run_collect(force=False))

    assert report.status == "ok"
    assert [r.vacancy.id for r in (repo.saved or [])] == [f"hh-{i}" for i in range(600)]
    assert _meta(meta_path)[META_KEY] == {"hh": 600}


def test_analyze_reads_the_repository_injected_through_the_factory(tmp_path, monkeypatch):
    # `hh.py::analyze` тоже конструировал JSON-репозиторий в обход фабрики.
    _repo, _meta_path, _run_path = _setup(
        tmp_path, monkeypatch,
        sources=["hh"], cache=_batch("hh", 2), today={}, meta={"count": 2})
    seen: list[list[str]] = []
    monkeypatch.setattr(hh, "run_reports", lambda vacs: seen.append([v.id for v in vacs]))

    hh.analyze()

    assert seen == [["hh-0", "hh-1"]]
