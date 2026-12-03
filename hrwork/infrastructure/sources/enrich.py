"""Общий инкрементальный enrich описаний для двухфазных источников.

Четыре адаптера (hirify, talanto, habr, getmatch) собирают список без полного описания,
а карточку дотягивают второй фазой. Схема «кеш по `_sig` -> reuse/todo/stale -> бюджет ->
хвост с протухшим описанием» была скопирована в каждый (аудит 22.09.2026, §6), и копии уже
разъезжались: у talanto появился `skipped` для не-IT тайтлов, у habr бюджет тратится
только на JSON-LD, у getmatch из кеша восстанавливается грейд. Здесь остаётся ОДНА
реализация механики; источники передают только то, что у них действительно разное:

* `cache_key`/`sig` — идентичность записи в кеше и маркер версии;
* `freshness` — порядок бюджета (свежие раньше);
* `skip` — карточку не тянем, но из выдачи не выбрасываем (talanto: не-IT тайтл);
* `normalize_*` — ACL источника; механика не знает его схемы. `normalize_cached` получает
  весь hit, поэтому getmatch достаёт из него `experience_id`, а не теряет грейд.
"""
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import Any

from hrwork.config import log
from hrwork.infrastructure import storage
from hrwork.infrastructure.storage import VacancyRecord

from .base import normalize_each

#: «Карточку не успели запросить»: план исчерпал потолок времени. Отличается от `None`
#: источника, который означает «запрос БЫЛ и не дал данных»: незапрошенная карточка уходит
#: в хвост (с протухшим описанием из кеша), а не считается сбоем дозагрузки.
_NOT_FETCHED = object()


@dataclass(frozen=True)
class EnrichPlan:
    """Параметры одного прогона enrich, которые различаются у источников."""

    source: str
    budget: int
    concurrency: int
    cache_key: Callable[[dict[str, Any]], str]
    sig: Callable[[dict[str, Any]], str]
    freshness: Callable[[dict[str, Any]], str]
    skip: Callable[[dict[str, Any]], bool] | None = None
    #: «Дозагрузка не дала описания»: пустой ответ карточки — не повод ронять источник,
    #: но повод сказать об этом в логе и подставить протухшее описание из кеша.
    missing: Callable[[Any], bool] | None = None
    #: Потолок длительности фазы дозагрузки, сек (None — без потолка). Нужен источникам,
    #: где одна карточка дорога и число бордов не ограничено (smartrecruiters): не
    #: запрошенные из-за потолка карточки остаются в хвосте и добираются следующим
    #: прогоном, потому что уже полученные описания лягут в общий кеш.
    seconds: float | None = None


async def enrich_with_cache(
    items: list[dict[str, Any]],
    *,
    plan: EnrichPlan,
    fetch: Callable[[dict[str, Any]], Awaitable[Any]],
    normalize_cached: Callable[[dict[str, Any], dict[str, Any]], VacancyRecord | None],
    normalize_fetched: Callable[[dict[str, Any], Any], VacancyRecord | None],
    normalize_plain: Callable[[dict[str, Any]], VacancyRecord | None],
) -> list[VacancyRecord]:
    """Список источников -> записи с описаниями из кеша/карточек, в пределах бюджета.

    Инварианты (те же, что были в копиях, теперь в одном месте):
    * описание от ДРУГОЙ версии (`sig` не совпал) не переиспользуется никогда;
    * протухшее описание переживает прогон, если бюджет кончился, — оно лучше пустой
      шапки, а запись остаётся кандидатом на обновление;
    * бюджет сначала получают никогда-не-обогащённые карточки, потом протухшие;
      стабильная сортировка сохраняет «свежие раньше» внутри групп;
    * `skip`-карточка не тянется, но попадает в хвост и не исчезает из выдачи;
    * потолок `seconds` (если задан) обрывает ЗАПРОСЫ, а не карточки: не успевшие уходят
      в хвост и добираются следующим прогоном, когда предыдущие уже лежат в кеше.
    """
    cache = storage.load_desc_cache()
    reuse: list[tuple[dict[str, Any], dict[str, Any]]] = []
    todo: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    stale: dict[str, dict[str, Any]] = {}
    for it in items:
        key, sig = plan.cache_key(it), plan.sig(it)
        hit = cache.get(key)
        if storage.cache_hit_usable(hit, sig):
            reuse.append((it, hit))
            continue
        if storage.cache_hit_matches(hit, sig):
            stale[key] = hit
        if plan.skip is not None and plan.skip(it):
            skipped.append(it)
        else:
            todo.append(it)

    todo.sort(key=plan.freshness, reverse=True)          # свежие — в приоритет
    todo.sort(key=lambda it: plan.cache_key(it) in stale)  # сначала без описания вовсе
    to_enrich, tail = todo[:plan.budget], todo[plan.budget:]

    sem = asyncio.Semaphore(plan.concurrency)
    started = monotonic()

    async def _fetch(it: dict[str, Any]) -> tuple[dict[str, Any], Any]:
        async with sem:
            # Потолок проверяется ПОСЛЕ получения слота: пока ждали, время могло выйти,
            # и запрос тогда не начинаем вовсе.
            if plan.seconds is not None and monotonic() - started >= plan.seconds:
                return it, _NOT_FETCHED
            return it, await fetch(it)

    pairs = (list(await asyncio.gather(*(_fetch(it) for it in to_enrich)))
             if to_enrich else [])
    fetched = [(it, full) for it, full in pairs if full is not _NOT_FETCHED]
    # Не успевшие — не сбой: они не считаются дозагруженными, их доберёт следующий прогон
    # (уже обогащённые к тому моменту придут из кеша и бюджет не потратят).
    untried = [it for it, full in pairs if full is _NOT_FETCHED]
    if untried:
        log.warning("{}: фаза описаний остановлена по потолку {} с — {} карточек не "
                    "запрашивались, их доберёт следующий прогон",
                    plan.source, plan.seconds, len(untried))
    if plan.missing is not None and fetched:
        missing = plan.missing
        missed = sum(1 for _, full in fetched if missing(full))
        if missed:
            log.warning("{}: дозагрузка не дала описания у {} из {} карточек",
                        plan.source, missed, len(fetched))

    def _from_cache(pair: tuple[dict[str, Any], dict[str, Any]]) -> VacancyRecord | None:
        it, hit = pair
        return normalize_cached(it, hit)

    def _from_fetched(pair: tuple[dict[str, Any], Any]) -> VacancyRecord | None:
        it, full = pair
        if plan.missing is not None and plan.missing(full):
            hit = stale.get(plan.cache_key(it))
            if hit is not None:
                # Пере-обогащение не удалось, а протухшее описание этой же версии есть:
                # не стираем уже скачанное, подставляем его (метка `at` переезжает как есть).
                return normalize_cached(it, hit)
        return normalize_fetched(it, full)

    def _from_tail(it: dict[str, Any]) -> VacancyRecord | None:
        hit = stale.get(plan.cache_key(it))
        if hit is None:
            return normalize_plain(it)
        # Бюджет кончился, а описание в кеше есть: протухшее лучше пустого. Метку `at`
        # переносим как есть — запись остаётся кандидатом на обновление.
        return normalize_cached(it, hit)

    cached_recs = normalize_each(reuse, _from_cache, source=plan.source)
    fetched_recs = normalize_each(fetched, _from_fetched, source=plan.source)
    out = cached_recs + fetched_recs
    rest = untried + tail + skipped
    kept_stale = sum(1 for it in rest if plan.cache_key(it) in stale)
    out += normalize_each(rest, _from_tail, source=plan.source)
    log.info("{}: собрано {} (кеш {}, дозагружено {}, протухший кеш {}, без описания {})",
             plan.source, len(out), len(reuse), len(fetched_recs), kept_stale,
             len(rest) - kept_stale)
    return out
