"""Оркестрация сбора вакансий: источники, МЯГКИЙ санити-гейт, отчёт прогона.

Что изменилось 29.11.2026 и почему. Гейт раньше был «всё или ничего»: один просевший или
упавший портал отменял запись кеша ЦЕЛИКОМ. Цена оказалась выше пользы — блок web3 или
протухший токен talanto замораживал свежий срез всех остальных порталов, не двигал
`collected_at` и не оставлял следа, кроме строки ERROR. Мягкий гейт переносит прошлые
записи ТОЛЬКО просевшего источника (из одного `repo.load()`), а здоровые источники
сохраняются свежими:

    свежие записи всех источников + прошлые записи просевших -> dedup -> save

Источник, которого больше нет в `config.SOURCES`, не деградирует и не переносится — его
записи уходят из кеша (это наше решение, а не блок портала). Новый источник без прошлого
объёма тоже не деградирует: сравнивать не с чем. `--force` снимает и свежесть кеша, и
гейт, и перенос — сохраняется ровно то, что собрано сейчас.

Каждый исход прогона (включая пропуск и полный отказ) пишется в `data/collect_run.json`
(`infrastructure/storage/run_status.py`): по нему видно, ЧТО случилось в эксплуатации,
а не только в логе.
"""
from __future__ import annotations

import asyncio
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import chain
from typing import Any

from hrwork.application import vacancy_history
from hrwork.config import (
    COLLECT_MIN_RATIO,
    COLLECT_SANITY_MIN,
    RAW_FILE,
    SOURCES,
    log,
)
from hrwork.domain.dedup import dedup_cross_source
from hrwork.infrastructure import storage
from hrwork.infrastructure.net.proxy import load_proxies, mask_proxy
from hrwork.infrastructure.sources import get_source
from hrwork.infrastructure.sources.base import ListIncomplete
from hrwork.infrastructure.storage import VacancyRecord, run_status, vacancy_repository

#: Статусы источника в отчёте. `degraded` — срез просел (записи перенесены из кеша),
#: `failed` — адаптер упал или отдал неполный список, `disabled` — убран из SOURCES.
OK = 'ok'
DEGRADED = 'degraded'
FAILED = 'failed'
DISABLED = 'disabled'
#: Статусы прогона. `skipped` — кеш свежий, сбор не запускался.
RUN_OK = 'ok'
RUN_DEGRADED = 'degraded'
RUN_FAILED = 'failed'
RUN_SKIPPED = 'skipped'


@dataclass(frozen=True)
class SourceOutcome:
    """Итог одного источника в прогоне.

    `fresh` — сколько портал отдал СЕЙЧАС (pre-dedup; база следующего гейта — `fresh + carried`),
    `prior` — прошлый объём источника, `carried` — сколько его прошлых записей реально
    попало в сохранённый срез, `total` — сколько записей источника осталось в кеше после
    кросс-портального дедупа, `enriched` — из них с полным описанием (флаг `enriched`;
    непустой `description_html` у hirify/talanto — tldr-заглушка, а не полное описание)."""
    name: str
    status: str
    fresh: int
    prior: int
    carried: int
    total: int
    enriched: int
    duration_s: float
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            'status': self.status,
            'fresh': self.fresh,
            'prior': self.prior,
            'carried': self.carried,
            'total': self.total,
            'enriched': self.enriched,
            'duration_s': round(self.duration_s, 3),
            'error': self.error,
        }


@dataclass(frozen=True)
class CollectReport:
    """Результат прогона сбора: сохранённые записи + наблюдаемый отчёт по источникам."""
    records: list[VacancyRecord]
    sources: dict[str, SourceOutcome]
    status: str
    saved: bool
    total: int
    degraded: tuple[str, ...]
    force: bool
    started_at: str
    finished_at: str
    cache_before: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Схема `data/collect_run.json` (`SCHEMA_VERSION` — в `run_status.py`)."""
        return {
            'schema': run_status.SCHEMA_VERSION,
            'started_at': self.started_at,
            'finished_at': self.finished_at,
            'status': self.status,
            'force': self.force,
            'saved': self.saved,
            'total': self.total,
            'cache_before': dict(self.cache_before),
            'degraded': list(self.degraded),
            'sources': {name: outcome.to_dict() for name, outcome in self.sources.items()},
        }


@dataclass
class _SourceRun:
    """Сырой итог одного adapter'а до применения гейта (внутренний, изменяемый)."""
    name: str
    records: list[VacancyRecord]
    duration_s: float
    error: str | None


def is_source_collapsed(fresh: int, prior: int, *, min_ratio: float,
                        sanity_min: int) -> bool:
    """Порог санити-гейта для ОДНОГО источника: прошлый объём заметен (>= `sanity_min`),
    а сегодняшний ниже `min_ratio` от него. Сравнение строгое: ровно половина порог
    не переходит (см. `tests/backend/test_collect_guard.py`)."""
    return prior >= sanity_min and fresh < prior * min_ratio


def prior_source_counts(prev_records: Sequence[VacancyRecord]) -> Counter[str]:
    """Прошлые объёмы по источникам ДЛЯ ГЕЙТА — до кросс-портального дедупа, потому что
    сегодняшние объёмы тоже считаются до дедупа: сравнивать надо одноимённое с одноимённым.

    Сначала `cache_meta.json::pre_dedup_by_source`. Ключа нет (кеш от версии без него) ->
    фолбэк на post-dedup счётчики уже прочитанного кеша. Они занижены на снятые дубли,
    поэтому порог мягче реального: первый прогон после апдейта ложно НЕ блокирует, а
    правильную базу запишет по своим итогам."""
    stored = storage.load_pre_dedup_counts()
    if stored:
        return Counter(stored)
    log.info('В meta нет pre-dedup объёмов источников — гейт сравнивает с post-dedup кешем '
             '(порог мягче заявленного); база запишется по итогам этого прогона.')
    counts: Counter[str] = Counter(r.vacancy.source for r in prev_records)
    for record in prev_records:
        if record.copies:
            counts.update(c.vacancy.source for c in record.copies)
    return counts


def _run_prior_counts(report: Mapping[str, Any]) -> Counter[str] | None:
    """Объёмы источников из прошлого отчёта прогона или None, если их там нет.

    Берётся `fresh + carried` — вклад источника в кеш ДО кросс-портального дедупа, ровно
    то же, что гейт пишет в `pre_dedup_by_source`. Для нормального прогона `carried == 0`,
    и это буквально `fresh`. Складывать обязательно: после переноса записи источника живут
    в кеше, и база «только fresh» обнулила бы защиту на следующий день — портал, отдавший
    вчера 0 и получивший 1000 из переноса, сегодня отдал бы 100, и это прошло бы как «рост
    с нуля», потеряв 900 записей.

    Базой считается ТОЛЬКО прогон, который реально записал кеш (`saved is True`).
    Пропуск (`skipped`) и полный отказ (`failed`) пишут отчёт с `fresh=0, carried=0,
    saved=False`: приняв их за базу, следующий гейт сравнил бы сегодняшний срез с нулём
    (prior=0 -> просадка невидима) и сохранил бы кеш без записей упавшего источника. Для
    таких отчётов — None, и `_prior_by_source` уходит на `cache_meta.json`/прошлые записи."""
    if report.get('status') in (RUN_SKIPPED, RUN_FAILED) or report.get('saved') is not True:
        return None
    raw: Any = report.get('sources')
    if not isinstance(raw, dict):
        return None
    counts: Counter[str] = Counter()
    for name, item in raw.items():
        if not isinstance(name, str) or not isinstance(item, dict):
            continue
        fresh: Any = item.get('fresh')
        if isinstance(fresh, bool) or not isinstance(fresh, int) or fresh < 0:
            continue
        carried: Any = item.get('carried', 0)
        if isinstance(carried, bool) or not isinstance(carried, int) or carried < 0:
            carried = 0
        counts[name] = fresh + carried
    return counts or None


def _prior_by_source(prev_records: Sequence[VacancyRecord]) -> Counter[str]:
    """База сравнения гейта: объёмы прошлого УДАЧНОГО (сохранённого) прогона из
    `collect_run.json`, иначе `cache_meta.json::pre_dedup_by_source` / post-dedup кеш.

    Приоритет у отчёта: он помнит объём КАЖДОГО источника, включая перенесённые записи,
    а `pre_dedup_by_source` есть только у среза, записанного версией с этим ключом.
    Отчёт `failed`/`skipped` и любой отчёт с `saved=false` базу не даёт: его нули означали
    бы «у источника ничего не было», просадка стала бы невидимой."""
    from_run = _run_prior_counts(run_status.load_collect_run())
    if from_run is not None:
        return from_run
    return prior_source_counts(prev_records)


async def _collect_one(name: str, proxies: list[str]) -> _SourceRun:
    """Собрать один источник. Исключение/неполный список — ИСХОД прогона, а не тишина:
    раньше адаптер отдавал `[]`, и отличить «портал сказал блок» от «портал пуст» было
    нельзя ни в логе, ни в отчёте."""
    started = time.perf_counter()
    try:
        source = get_source(name, proxies=proxies)
        if source is None:
            raise LookupError('нет в реестре источников')
        got = list(await source.collect())
    except ListIncomplete as e:
        elapsed = time.perf_counter() - started
        log.error('Источник {}: список собран не полностью ({}) за {:.1f}с — срез источника '
                  'неполный, его прошлые записи переносятся при просадке.', name, e, elapsed)
        return _SourceRun(name, [], elapsed, str(e) or type(e).__name__)
    except Exception as e:
        elapsed = time.perf_counter() - started
        log.error('Источник {} упал за {:.1f}с: {} — его прошлые записи переносятся при '
                  'просадке.', name, elapsed, e)
        return _SourceRun(name, [], elapsed, str(e) or type(e).__name__)
    elapsed = time.perf_counter() - started
    # Адаптер может вернуть записи и одновременно сообщить, что enrich оборван
    # предохранителем (HH): это не «источник упал», но и не «ok».
    partial_error = getattr(source, 'partial_error', None)
    enrich_error = getattr(source, 'enrich_error', None)
    error = str(partial_error or enrich_error) if (partial_error or enrich_error) else None
    if error:
        log.error('Источник {}: {} вакансий, но срез неполный: {}', name, len(got), error)
    log.info('Источник {}: {} вакансий за {:.1f}с', name, len(got), elapsed)
    return _SourceRun(name, got, elapsed, error)


def _proxies() -> list[str]:
    """Прокси на прогон: одна ротация на все источники, как было в `hh.py::collect`."""
    rotator = load_proxies()
    if not rotator.enabled:
        log.info('Прокси не используются (файл отсутствует или HH_DISABLE_PROXIES=1), '
                 'используем прямое подключение.')
        return []
    proxies = rotator.next_batch(rotator.size)
    log.info('Прокси загружены: {} (ротация по кругу, пример: {})',
             rotator.size, mask_proxy(proxies[0]))
    return proxies


def _merge_fresh(runs: Sequence[_SourceRun]) -> list[VacancyRecord]:
    """Свежие записи всех источников, дедуп по id (id неймспейснуты по источнику)."""
    seen: set[str] = set()
    merged: list[VacancyRecord] = []
    for run_ in runs:
        for record in run_.records:
            if record.id in seen:
                continue
            seen.add(record.id)
            # Инкрементальный адаптер может вернуть запись старого кеша. Источники
            # копий отчитываются отдельно: не переносим за ними вчерашние публикации.
            merged.append(replace(record, copies=()) if record.copies else record)
    return merged


def _outcomes(runs: Sequence[_SourceRun], prior_by_src: Mapping[str, int],
              collapsed: Sequence[str], carried_by_src: Mapping[str, int],
              total_by_src: Mapping[str, int], enriched_by_src: Mapping[str, int],
              disabled: Sequence[str]) -> dict[str, SourceOutcome]:
    """Отчёт по источникам: enabled (в порядке SOURCES), затем выключенные из SOURCES."""
    collapsed_set = set(collapsed)
    outcomes: dict[str, SourceOutcome] = {}
    for run_ in runs:
        if run_.error is not None:
            # Ошибка с непустым списком — деградация, а не отказ: данные источника
            # сохраняются, но отчёт и баннер обязаны назвать неполноту.
            status = DEGRADED if run_.records else FAILED
        elif run_.name in collapsed_set:
            status = DEGRADED
        else:
            status = OK
        outcomes[run_.name] = SourceOutcome(
            name=run_.name,
            status=status,
            fresh=len(run_.records),
            prior=prior_by_src.get(run_.name, 0),
            carried=carried_by_src.get(run_.name, 0),
            total=total_by_src.get(run_.name, 0),
            enriched=enriched_by_src.get(run_.name, 0),
            duration_s=run_.duration_s,
            error=run_.error,
        )
    for name in disabled:
        outcomes[name] = SourceOutcome(
            name=name, status=DISABLED, fresh=0,
            prior=prior_by_src.get(name, 0), carried=0, total=0, enriched=0,
            duration_s=0.0, error=None)
    return outcomes


def _make_report(*, records: list[VacancyRecord], sources: dict[str, SourceOutcome],
                 status: str, saved: bool, degraded: Sequence[str], force: bool,
                 started_at: str, cache_before: dict[str, Any]) -> CollectReport:
    return CollectReport(
        records=records, sources=sources, status=status, saved=saved,
        total=len(records), degraded=tuple(degraded), force=force,
        started_at=started_at, finished_at=storage.now_iso(),
        cache_before=cache_before)


def description_stats(records: Sequence[VacancyRecord]) -> dict[str, Any]:
    """Реальная полнота описаний среди записей среза: есть ли непустой `description_html`.

    Считается по фактическим данным, а не по флагу `enriched` из отчёта: флаг означает
    «полное описание дозагружено» (у hirify/talanto ложный tldr-html даёт `enriched=False`),
    и подменять им наличие описания в сохранённых записях нельзя. Оба показателя остаются
    раздельными: `enriched` — в отчёте источника, `described` — здесь, в истории прогона.
    """
    total_by_src: Counter[str] = Counter()
    described_by_src: Counter[str] = Counter()
    for record in records:
        source = record.vacancy.source
        total_by_src[source] += 1
        if record.description_html and record.description_html.strip():
            described_by_src[source] += 1
    return {
        'total': len(records),
        'described': sum(described_by_src.values()),
        'by_source': {
            source: {'total': total_by_src[source], 'described': described_by_src[source]}
            for source in total_by_src
        },
    }


def _record_history(report: CollectReport, fresh: Sequence[VacancyRecord]) -> None:
    """Дописать фактически собранные вакансии в историю изменений (IDEA.5).

    `fresh` — записи, которые порталы отдали СЕЙЧАС (до кросс-портального дедупа).
    Перенесённые из прошлого кеша записи просевшего источника сюда не попадают: перенос —
    не появление, и `last_seen` он двигать не должен. Так же и с исчезновением: вывод
    «вакансии больше нет» достоверен только для источника, отдавшего НЕПУСТОЙ срез без
    ошибок (`ok`). У деградировавшего, упавшего и пустого среза отсутствие вакансии — не
    доказательство, иначе сбой портала выглядел бы массовым исчезновением.

    История — наблюдаемость, а не путь данных: сбой её записи не отменяет уже сохранённый
    кеш (как и история прогонов в `run_status.save_collect_run`)."""
    reliable = [name for name, outcome in report.sources.items()
                if outcome.status == OK and outcome.fresh > 0]
    try:
        stats = vacancy_history.record_run(
            [record.vacancy for record in fresh], at=report.finished_at,
            absent_evidence_sources=reliable)
    except Exception as e:                  # файл истории не должен ронять сбор
        log.warning('История вакансий не записана: {}', e)
        return
    if stats is None:                       # повреждённый файл: уже ERROR в модуле, не трогаем
        return
    log.info('История вакансий: {} записей, +{} новых, {} исчезло, {} вернулось, '
             '{} переопубликовано, изменений зарплаты {}, требований {}',
             stats['total'], stats['new'], stats['gone'], stats['back'],
             stats['republished'], stats['salary'], stats['requirements'])


def _cache_before() -> dict[str, Any]:
    """Состояние кеша ДО прогона: когда собирался и сколько записей было.

    Отдельные поля, а не один `collected_at`: «метки нет» и «записей нет» — разные вещи,
    и presentation обязан показать «не знаю» отдельно от «пусто»."""
    return {
        'collected_at': storage.collected_at(),
        'count': storage.cache_count(),
    }


async def run_collect(force: bool = False) -> CollectReport:
    """Один прогон сбора. Возвращает отчёт; сохранение кеша — часть прогона."""
    started_at = storage.now_iso()
    cache_before = _cache_before()
    repo = vacancy_repository()      # единственная точка создания (DIP): подмена бэкенда — там

    if storage.cache_valid(force):
        records = repo.load()
        log.info('Кеш свежий — сбор пропущен ({} вакансий).', len(records))
        report = _make_report(
            records=records, sources={}, status=RUN_SKIPPED, saved=False, degraded=(),
            force=force, started_at=started_at, cache_before=cache_before)
        run_status.save_collect_run(report.to_dict(),
                                    description=description_stats(report.records))
        return report

    proxies = _proxies()
    # Источники — параллельно, как и раньше: коллектор не знает про их классы, только имена.
    runs = await asyncio.gather(*(_collect_one(name, proxies) for name in SOURCES))
    fresh = _merge_fresh(runs)
    fresh_by_src: Counter[str] = Counter(r.vacancy.source for r in fresh)
    # Один `repo.load()` на прогон: и база гейта (фолбэк), и перенос прошлых записей.
    prev_records = repo.load() if repo.exists() else []

    enabled = set(SOURCES)
    prior_by_src: Counter[str] = Counter()
    collapsed: list[str] = []
    # Гейт имеет смысл только когда есть что переносить: при пустом/отсутствующем кеше
    # сравнивать не с чем, и «деградация» была бы косметикой (переносить нечего).
    if not force and prev_records:
        prior_by_src = _prior_by_source(prev_records)
        for name in SOURCES:
            prev_n = prior_by_src.get(name, 0)
            if is_source_collapsed(fresh_by_src.get(name, 0), prev_n,
                                   min_ratio=COLLECT_MIN_RATIO,
                                   sanity_min=COLLECT_SANITY_MIN):
                collapsed.append(name)
        for name, prev_n in prior_by_src.items():
            if name not in enabled:      # выключен нами -> из гейта исключён, но виден в отчёте
                log.info('Источник {} выключен из SOURCES (в прошлом срезе {} вакансий) — '
                         'санити-гейт его не проверяет, его записи уйдут из кеша.', name, prev_n)

    if not fresh:
        log.error('Сбор не дал ни одной вакансии (блокировка/сеть?) — кеш не перезаписываем.')
        report = _make_report(
            records=prev_records,
            sources=_outcomes(runs, prior_by_src, collapsed, Counter(), Counter(), Counter(),
                              [n for n in prior_by_src if n not in enabled]),
            status=RUN_FAILED, saved=False, degraded=collapsed, force=force,
            started_at=started_at, cache_before=cache_before)
        run_status.save_collect_run(report.to_dict(),
                                    description=description_stats(report.records))
        return report

    # Мягкий гейт: просевшему источнику возвращаем его же прошлые записи. Дубли по id
    # отсекаются: то, что портал всё-таки отдал сегодня, остаётся свежим.
    merged = list(fresh)
    seen = {r.id for r in merged}
    carried_by_src: Counter[str] = Counter()
    for name in collapsed:
        # У просевшего портала публикация могла быть копией у здорового источника.
        copies = (copy for previous in prev_records for copy in previous.copies)
        for record in chain(prev_records, copies):
            if record.vacancy.source != name or record.id in seen:
                continue
            seen.add(record.id)
            merged.append(replace(record, copies=()) if record.copies else record)
            carried_by_src[name] += 1
        log.error('Источник {}: {} << {} (< {:.0%}) — вероятен блок/сбой; переношу его '
                  'прошлые записи ({}), остальные источники сохраняются. Повтор при реальном '
                  'спаде: --force.', name, fresh_by_src.get(name, 0), prior_by_src[name],
                  COLLECT_MIN_RATIO, carried_by_src[name])

    # Кросс-портальный дедуп — строго ПОСЛЕ подсчёта здоровья источников: гейт меряет
    # «портал отдал привычный объём?», и подсовывать ему уже прореженные счётчики нельзя.
    pre_dedup_by_source: Counter[str] = Counter(r.vacancy.source for r in merged)
    by_winner: dict[str, list[VacancyRecord]] = defaultdict(list)
    items, dropped = dedup_cross_source(
        merged, SOURCES, on_copy=lambda winner, copy: by_winner[winner.id].append(copy))
    if dropped:
        for item in items:
            if item.id in by_winner:
                item.copies = tuple(by_winner[item.id])
        log.info('Дедуп между порталами: снято {} копий ({}) — осталось {}',
                 sum(dropped.values()),
                 ', '.join(f'{k}: {v}' for k, v in dropped.most_common()), len(items))
    totals: Counter[str] = Counter(r.vacancy.source for r in items)
    # Полное описание — это флаг `enriched`, а не наличие html: hirify/talanto кладут в
    # `description_html` tldr/meta-заголовок, и «есть html» давало 100 % покрытия в отчёте
    # при реально неполном. tldr-заглушки учтены флагом `enriched=False` у источника.
    enriched: Counter[str] = Counter(r.vacancy.source for r in items if r.enriched)
    log.success('Всего уникальных: {} вакансий  ({})', len(items),
                ', '.join(f'{k}: {v}' for k, v in totals.items()))
    # pre_dedup_by_source — объёмы ДО дедупа (свежие + перенесённые): база сравнения
    # следующего прогона. Ключом cache_meta.json владеет storage/files.py::save_meta.
    repo.save(items, pre_dedup_by_source=pre_dedup_by_source)
    log.info('Сырые данные: {}', RAW_FILE)

    report = _make_report(
        records=items,
        sources=_outcomes(runs, prior_by_src, collapsed, carried_by_src, totals, enriched,
                          [n for n in prior_by_src if n not in enabled]),
        status=RUN_DEGRADED if collapsed or any(r.error is not None for r in runs) else RUN_OK,
        saved=True, degraded=collapsed, force=force,
        started_at=started_at, cache_before=cache_before)
    _record_history(report, fresh)
    run_status.save_collect_run(report.to_dict(),
                                description=description_stats(report.records))
    return report
