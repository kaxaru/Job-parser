"""Источник djinni.co — RSS IT-доски русскоязычного/украинского рынка.

RSS отдаёт последние 100 вакансий одним запросом: тайтл, полное HTML-описание, дату и
категорию. Описания хватает для детекта стека/роли, поэтому сбор однофазный.

Чего RSS НЕ отдаёт и что из этого следует:
  * работодателя нет отдельным полем -> `employer` пуст, кросс-портальный дедуп такую
    запись не склеивает (ключ дедупа — пара работодатель+тайтл). Выдумывать компанию из
    первого предложения описания нельзя: там бывает и клиент, и агентство;
  * вилки и грейда нет -> `salary=None`, `experience` выводится только из тайтла;
  * формата работы нет -> `schedule` определяется по ЯВНЫМ маркерам описания: сначала
    `hybrid`/`гібрид` -> `HYBRID`, затем сильные `fully remote`/`100% remote`/`remote-first`/
    `повністю віддалено` -> `REMOTE`. Голое «віддалено/удалённо» форматом не считается:
    так пишут и гибрид, и офис. Это текстовая эвристика, а не структурное поле портала.

Лента смешанная (медиабайеры, HR, продажи), `it_only` отсеивает не-IT. Авторизация не
нужна. Автоотклик неприменим: заявка уходит на сайте Djinni.
"""
import re
from dataclasses import dataclass
from typing import Any

from hrwork.config import CURL_MAX_TIME, DJINNI_RSS_URL, log
from hrwork.domain.experience import Experience
from hrwork.domain.models import REMOTE_CITY
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.net.http import RETRY_STANDARD, RetryPolicy, fetch_bytes_retry
from hrwork.infrastructure.storage import VacancyRecord

from .base import Source, it_only, normalize_each, register_source
from .hh import BROWSER_UA
from .rss import item_sig, item_slug, item_url, parse_items
from .text import SNIPPET_MAX, rfc822_to_iso, strip_html

#: Имя источника — контракт с `config.SOURCES` и persisted `_source` в JSON-кеше.
#: Строка, а не VO: смена типа сломала бы чтение уже собранного кеша.
SOURCE = "djinni"

# Явные маркеры удалёнки. Голое «віддалено/удалённо» НЕ берём: так пишут и гибрид
# («3 дні в офісі, 2 дні віддалено»), и офисная вакансия уехала бы в удалённый фильтр.
# Сильная фраза должна называть формат целиком.
_REMOTE_RE = re.compile(
    r"\bfull(?:y)?[- ]remote\b|\b100\s*%[- ]remote\b|\bremote[- ]first\b|"
    r"\bповністю\s+віддален\w*|\bполностью\s+удален\w*|"
    r"\b100\s*%\s*(?:віддален\w*|удален\w*)",
    re.IGNORECASE)
_HYBRID_RE = re.compile(r"\bhybrid\b|\bгібрид\w*|\bгибрид\w*", re.IGNORECASE)


@dataclass(frozen=True)
class DjinniCfg:
    rss_url: str = DJINNI_RSS_URL
    max_time: int = CURL_MAX_TIME
    retry: RetryPolicy = RETRY_STANDARD


CFG = DjinniCfg()


def _schedule(desc: str) -> Schedule:
    """Формат работы по явным маркерам описания (структурного поля в RSS нет).

    Приоритет hybrid > strong remote > office. Для ТЕКСТОВОЙ эвристики он отличается от
    структурных парсеров домена: там «remote» в списке форматов — явное поле, а здесь
    «гібрид, 2 дні віддалено» описывает именно гибрид, и remote-день не должен его
    перекрашивать в удалёнку.
    """
    if _HYBRID_RE.search(desc):
        return Schedule.HYBRID
    if _REMOTE_RE.search(desc):
        return Schedule.REMOTE
    return Schedule.OFFICE


def _normalize(it: dict[str, str]) -> VacancyRecord | None:
    """Карточка Djinni -> VacancyRecord (ACL: внешняя схема живёт только здесь)."""
    slug = item_slug(it)
    name = str(it.get("title") or "").strip()
    if not slug or not name:
        return None
    desc = str(it.get("description") or "")
    category = str(it.get("category") or "")
    schedule = _schedule(desc)
    published = rfc822_to_iso(it.get("pubDate"))
    vac = build_vacancy(
        vid=f"{SOURCE}_{slug}",
        name=name,
        city=REMOTE_CITY if schedule is Schedule.REMOTE else "",
        city_id="",
        salary=None,                             # вилки в RSS нет — см. шапку модуля
        experience=Experience.from_title(name),
        schedule=schedule,
        detect_text=" ".join([name, category, strip_html(desc)]),
        employer="",                             # работодателя в RSS нет — см. шапку модуля
        created_at=published,
        published_at=published,
        responses=None,
        source=SOURCE,
    )
    return VacancyRecord(
        vacancy=vac,
        url=item_url(it),
        description_html=desc,
        requirement=strip_html(desc)[:SNIPPET_MAX],
        sig=item_sig(it),
        enriched=bool(desc),
        enriched_at=None,
    )


@register_source(SOURCE)
class DjinniSource(Source):
    """Сбор Djinni: одна RSS-лента, последние 100 вакансий."""

    name = SOURCE

    def __init__(self, **_: Any) -> None:
        pass

    async def collect(self) -> list[VacancyRecord]:
        raw = await fetch_bytes_retry(
            CFG.rss_url,
            headers={"User-Agent": BROWSER_UA,
                     "Accept": "application/rss+xml, application/xml;q=0.9"},
            policy=CFG.retry, max_time=CFG.max_time)
        items = parse_items(raw) if raw else None
        if items is None:
            log.warning("{}: RSS не отдан/не разобран — источник пропущен", SOURCE)
            return []
        recs = normalize_each(items, _normalize, source=SOURCE)
        out = it_only(recs)
        log.info("{}: собрано {} (записей {}, не-IT отсеяно {})",
                 SOURCE, len(out), len(items), len(recs) - len(out))
        return out
