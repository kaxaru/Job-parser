"""Источник weworkremotely.com — глобальная remote-доска через RSS по категориям.

Портал целиком про удалёнку, поэтому `schedule` у всех записей — `Schedule.REMOTE`.
Общего среза у RSS нет: каждый фид отдаёт последние 100-265 вакансий СВОЕЙ категории,
поэтому `config.WEWORKREMOTELY_FEEDS` перечисляет категории явно. Full-stack пересекается
с programming, back-end и front-end — дубли снимаются по `guid`.

Сбор ОДНОФАЗНЫЙ: полное описание (HTML) приходит в `<description>` фида, отдельной карточки
нет. Зарплаты и грейда структурой НЕТ: вилка остаётся `None`, грейд выводится только из
тайтла общим доменным словарём (`Senior ...` -> BETWEEN_3_6), а не из текста описания.
`region` (`USA Only`, `Anywhere in the World`) — география найма; «Anywhere» сводится к
доменной `REMOTE_CITY`, чтобы не плодить второй бакет рядом с `Remote`.

Авторизация не нужна. Автоотклик неприменим: заявка уходит на сайте работодателя.
"""
import asyncio
from dataclasses import dataclass
from typing import Any

from hrwork.config import (
    WEWORKREMOTELY_CONCURRENCY,
    WEWORKREMOTELY_FEEDS,
    WEWORKREMOTELY_MAX_TIME,
    log,
)
from hrwork.domain.country import is_no_place
from hrwork.domain.experience import Experience
from hrwork.domain.models import REMOTE_CITY
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.net.http import RETRY_STANDARD, RetryPolicy, fetch_bytes_retry
from hrwork.infrastructure.storage import VacancyRecord

from .base import ListIncomplete, Source, it_only, normalize_each, register_source
from .hh import BROWSER_UA
from .rss import item_sig, item_slug, item_url, parse_items
from .text import SNIPPET_MAX, rfc822_to_iso, strip_html

#: Имя источника — контракт с `config.SOURCES` и persisted `_source` в JSON-кеше.
#: Строка, а не VO: смена типа сломала бы чтение уже собранного кеша.
SOURCE = "weworkremotely"


@dataclass(frozen=True)
class WeworkremotelyCfg:
    feeds: tuple[str, ...] = tuple(WEWORKREMOTELY_FEEDS)
    conc: int = WEWORKREMOTELY_CONCURRENCY
    max_time: int = WEWORKREMOTELY_MAX_TIME
    # Публичный RSS: либо отвечает сразу, либо лежит. Свой таймаут — потому что полный
    # full-stack-фид весит ~2.5 МБ и на общих 25 с не всегда укладывается.
    retry: RetryPolicy = RETRY_STANDARD


CFG = WeworkremotelyCfg()


def _split_title(raw: str) -> tuple[str, str]:
    """`Company: Position` -> (company, position). Без разделителя работодатель неизвестен."""
    company, sep, role = raw.partition(": ")
    if sep and company.strip() and role.strip():
        return company.strip(), role.strip()
    return "", raw.strip()


def _city(region: str) -> str:
    """География найма; «Anywhere in the World» — это отсутствие ограничения, а не город
    (`country.is_no_place` — один словарь на все источники)."""
    value = " ".join(region.split())
    return REMOTE_CITY if is_no_place(value) else value


def _countries(region: str) -> list[str]:
    """`region` -> страны найма. «USA Only» -> USA, «Anywhere» -> пусто."""
    value = " ".join(region.split())
    if is_no_place(value):
        return []
    if value.lower().endswith(" only"):
        value = value[:-5]
    return [part.strip() for part in value.split(",") if part.strip()]


def _normalize(it: dict[str, str]) -> VacancyRecord | None:
    """Карточка WWR -> VacancyRecord (ACL: внешняя схема живёт только здесь)."""
    slug = item_slug(it)
    if not slug:
        return None
    raw_title = str(it.get("title") or "")
    employer, name = _split_title(raw_title)
    if not name:
        return None
    desc = str(it.get("description") or "")
    skills = str(it.get("skills") or "")
    category = str(it.get("category") or "")
    published = rfc822_to_iso(it.get("pubDate"))
    desc_text = strip_html(desc)
    detect_text = " ".join([name, skills, category, desc_text])
    vac = build_vacancy(
        vid=f"{SOURCE}_{slug}",
        name=name,
        city=_city(str(it.get("region") or "")),
        city_id="",
        salary=None,                             # вилки в RSS нет — см. шапку модуля
        experience=Experience.from_title(name),
        schedule=Schedule.REMOTE,                # портал целиком про удалёнку
        detect_text=detect_text,
        employer=employer,
        created_at=published,
        published_at=published,
        responses=None,
        source=SOURCE,
        countries=_countries(str(it.get("region") or "")),
    )
    return VacancyRecord(
        vacancy=vac,
        url=item_url(it),
        description_html=desc,
        requirement=desc_text[:SNIPPET_MAX],
        detect_text=detect_text,
        sig=item_sig(it),
        enriched=bool(desc),
        enriched_at=None,
    )


@register_source(SOURCE)
class WeworkremotelySource(Source):
    """Сбор WWR: несколько категорийных RSS параллельно + дедуп по guid."""

    name = SOURCE

    def __init__(self, **_: Any) -> None:
        pass

    async def _get(self, url: str) -> tuple[str, list[dict[str, str]] | None]:
        raw = await fetch_bytes_retry(
            url,
            headers={"User-Agent": BROWSER_UA,
                     "Accept": "application/rss+xml, application/xml;q=0.9"},
            policy=CFG.retry, max_time=CFG.max_time)
        return url, parse_items(raw) if raw else None

    async def collect(self) -> list[VacancyRecord]:
        sem = asyncio.Semaphore(CFG.conc)

        async def _one(url: str) -> tuple[str, list[dict[str, str]] | None]:
            async with sem:
                return await self._get(url)

        chunks = await asyncio.gather(*(_one(url) for url in CFG.feeds))
        failed = [url for url, parsed in chunks if parsed is None]
        if not failed and not any(parsed for _, parsed in chunks):
            # Все фиды — валидный XML с нулём `<item>`: это не «портал опустел», а
            # троттлинг/смена формата. Молча вернуть [] нельзя — WWR ниже санити-гейта.
            failed = [url for url, _ in chunks]
        if failed:
            # Один фид — целая категория (27–265 записей); полная потеря источника ниже
            # COLLECT_SANITY_MIN всё равно видна в логе, а молчаливая потеря 56 % выдачи
            # (full-stack) — нет. Усечённый срез не сохраняем.
            raise ListIncomplete(
                f"фидов не отдалось {len(failed)} из {len(CFG.feeds)}: {', '.join(failed)}")
        items: list[dict[str, str]] = [it for _, parsed in chunks for it in (parsed or [])]

        uniq: dict[str, dict[str, str]] = {}
        for it in items:
            key = item_slug(it)
            if key:
                uniq.setdefault(key, it)
        recs = normalize_each(uniq.values(), _normalize, source=SOURCE)
        out = it_only(recs)
        log.info("{}: собрано {} (фидов {}, записей {}, дублей {}, не-IT отсеяно {})",
                 SOURCE, len(out), len(CFG.feeds), len(items), len(items) - len(uniq),
                 len(recs) - len(out))
        return out
