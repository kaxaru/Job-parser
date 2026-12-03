"""Источник career.habr.com (Хабр Карьера) — публичный frontend JSON-API.

Портал российского IT-рынка: 29.11.2026 — 1901 активная вакансия, постранично отдаётся
1693 (`totalResults` считает и архив). Список приходит структурой, которой нет у hh:
навыки (`skills`), специализация (`divisions`), грейд (`qualification`) и иногда вилка.
Полное описание — только в JSON-LD карточки, поэтому вторая фаза с инкрементальным кешем,
как у hirify/talanto.

Пагинация: `?page=N&per_page=50`. ВАЖНО: `per_page` больше 50 API ИГНОРИРУЕТ и всё равно
отдаёт 50 — поэтому 100 не сокращает обход. `meta.totalPages` — 34 на 29.11.2026;
последняя страница неполная. `totalResults` больше суммы выдачи на ~200 записей (архив),
поэтому недобор БЕЗ сбойных страниц — норма, `check_list_complete` его только логирует.

Грейд приходит английским ярлыком (`qualification`) и русской подписью
(`salaryQualification.title`): оба идут в общий доменный `Experience.from_grades`.

Вилка месячная в `rur`; gross/net портал не сообщает — оставляем как есть (`gross=False`),
не додумывая налог. Авторизация не нужна (проверено 29.11.2026). Автоотклик неприменим:
заявка уходит на сайте Хабр Карьеры.
"""
import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any

from hrwork.config import (
    HABR_API_URL,
    HABR_ENRICH_CONCURRENCY,
    HABR_ENRICH_MAX,
    HABR_MAX_TIME,
    HABR_PAGE_CONCURRENCY,
    HABR_PAGE_SIZE,
    log,
)
from hrwork.domain.experience import Experience
from hrwork.domain.models import REMOTE_CITY
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.salary import Salary, SalaryPeriod
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure import storage
from hrwork.infrastructure.net.http import (
    RETRY_PATIENT,
    RetryPolicy,
    fetch_bytes_retry,
    fetch_json_retry,
)
from hrwork.infrastructure.storage import VacancyRecord

from .base import Source, check_list_complete, register_source
from .enrich import EnrichPlan, enrich_with_cache
from .hh import BROWSER_UA
from .text import SNIPPET_MAX, iso_to_iso, strip_html

SITE = "https://career.habr.com"
#: Имя источника — контракт с `config.SOURCES` и persisted `_source` в JSON-кеше.
#: Строка, а не VO: смена типа сломала бы чтение уже собранного кеша.
SOURCE = "habr"
_LD_JSON_RE = re.compile(
    r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


@dataclass(frozen=True)
class HabrCfg:
    api_url: str = HABR_API_URL
    page_size: int = HABR_PAGE_SIZE
    page_conc: int = HABR_PAGE_CONCURRENCY
    enrich_conc: int = HABR_ENRICH_CONCURRENCY
    enrich_max: int = HABR_ENRICH_MAX
    max_time: int = HABR_MAX_TIME
    max_pages: int = 200                       # страховка: 200 × 50 = 10k, портал втрое меньше
    # Политика ретраев транспорта — единственный источник значения (net/http.py).
    retry: RetryPolicy = RETRY_PATIENT
    # Доля списка, которую можно недобрать молча. Одна страница — 50/1901 = 2.6 %, поэтому
    # 5 % зарезали бы прогон на двух транзиентных сбоях подряд. Три страницы (7.9 %) — это
    # уже не «моргнуло», а недоступность портала: усечённый срез хуже пропуска.
    list_loss_max_ratio: float = 0.06


CFG = HabrCfg()


def _as_int(value: Any) -> int:
    """Число из внешнего JSON; мусор -> 0, а не исключение вне изоляции карточек."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _list_page_failed(page: int, total_pages: int, payload: dict[str, Any] | None) -> bool:
    """Считать ли страницу списка сбойной.

    `None` — транспорт не отдал. Пустой `list` — дыра, если страница НЕ последняя:
    `meta.totalPages` авторитетен, и HTTP-200 с пустым списком под троттлингом неотличим
    от «выдача кончилась». Последняя страница вправе быть пустой (портал пересчитал
    `totalPages` между запросами) — её пустота не наказывается.
    """
    if payload is None:
        return True
    return page < total_pages and not payload.get("list")


def _published_raw(it: dict[str, Any]) -> str:
    """Дата публикации строкой; неожиданный тип не роняет источник вне normalize_each.

    `_sig` вызывается ДО изоляции карточек (при разборе кеша описаний), поэтому здесь
    нельзя предполагать dict: дрейф схемы иначе обнулил бы весь источник и разбудил
    санити-гейт.
    """
    value = it.get("publishedDate")
    if isinstance(value, dict):
        return str(value.get("date") or "")
    return str(value or "")


def _sig(it: dict[str, Any]) -> str:
    """Маркер изменения карточки: дата публикации/поднятия."""
    return _published_raw(it)


def _published(it: dict[str, Any]) -> str | None:
    return iso_to_iso(_published_raw(it))


def _salary(it: dict[str, Any]) -> Salary | None:
    """Месячная вилка портала -> доменный `Salary`.

    `salary.currency` приходит как `rur`/`RUB`; приводим к верхнему регистру, потому что
    `rates.resolve_currency` ждёт код. Период задан ЯВНО: вилка Хабр Карьеры месячная,
    инференс по величине здесь гадал бы там, где схема уже ответила.
    """
    sal = it.get("salary") or {}
    currency = str(sal.get("currency") or "").strip().upper() or None
    return Salary.monthly(sal.get("from"), sal.get("to"), currency, SalaryPeriod.MONTH)


def _city(it: dict[str, Any]) -> str:
    """Город из `locations[].title`; удалёнка без города -> доменная REMOTE_CITY.

    `location` в выдаче всегда None (проверено на 100 карточках), реальные города лежат
    в `locations`; у удалённых вакансий их часто нет вовсе.
    """
    for loc in it.get("locations") or []:
        if isinstance(loc, dict) and str(loc.get("title") or "").strip():
            return str(loc["title"]).strip()
    return REMOTE_CITY if it.get("remoteWork") else ""


def _titles(it: dict[str, Any], key: str) -> list[str]:
    out: list[str] = []
    for item in it.get(key) or []:
        if isinstance(item, dict):
            title = str(item.get("title") or "").strip()
            if title:
                out.append(title)
    return out


def _requirement(it: dict[str, Any], skills: list[str], divisions: list[str]) -> str:
    """Сводка карточки для ленты: структура портала, а не первые 600 символов описания."""
    parts: list[str] = []
    if skills:
        parts.append("Навыки: " + ", ".join(skills))
    if divisions:
        parts.append("Специализация: " + ", ".join(divisions))
    grade = str(it.get("qualification") or "").strip()
    if grade:
        parts.append("Грейд: " + grade)
    return " · ".join(parts)[:SNIPPET_MAX]


def _description_from_html(raw: str) -> str:
    """Полное описание из JSON-LD карточки (`@type: JobPosting`).

    Разметку не парсим: у Хабр Карьеры описание уже лежит в schema.org-блоке, и только он
    переживает смену вёрстки. Пусто -> карточка останется без описания и доберётся
    следующим прогоном; ронять из-за этого источник нельзя.
    """
    for block in _LD_JSON_RE.findall(raw):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        kind = data.get("@type")
        is_posting = kind == "JobPosting" or (
            isinstance(kind, list) and "JobPosting" in kind)
        if not is_posting:
            continue
        desc = data.get("description")
        if isinstance(desc, str) and desc.strip():
            return desc
    return ""


def _normalize(it: dict[str, Any], desc_html: str = "",
               enriched_at: str | None = None) -> VacancyRecord | None:
    """Карточка списка Хабр Карьеры -> VacancyRecord (ACL: внешняя схема живёт только здесь).

    `None` — штатный отсев архивной/скрытой вакансии. `desc_html` приходит из JSON-LD
    карточки (вторая фаза) или из кеша прошлого сбора.
    """
    if it.get("archived") or it.get("hidden"):
        return None
    if it.get("id") is None:
        return None
    name = str(it.get("title") or "")
    skills = _titles(it, "skills")
    divisions = _titles(it, "divisions")
    desc = desc_html or ""
    published = _published(it)
    # Навыки и специализации — структурные поля портала; описание добавляет то, чего
    # в них нет (контекст стека), но его может не быть у необогащённой карточки.
    detect_text = " ".join([name, *skills, *divisions, strip_html(desc)])
    vac = build_vacancy(
        vid=f"{SOURCE}_{it.get('id')}",
        name=name,
        city=_city(it),
        city_id="",
        salary=_salary(it),
        experience=Experience.from_grades([
            it.get("qualification"),
            (it.get("salaryQualification") or {}).get("title"),
        ]),
        schedule=Schedule.REMOTE if it.get("remoteWork") else Schedule.OFFICE,
        detect_text=detect_text,
        employer=str((it.get("company") or {}).get("title") or ""),
        created_at=published,
        published_at=published,
        responses=None,
        source=SOURCE,
    )
    enriched = bool(desc)
    at = enriched_at or (storage.now_iso() if enriched else None)
    href = str(it.get("href") or "")
    return VacancyRecord(
        vacancy=vac,
        url=f"{SITE}{href}" if href.startswith("/") else href,
        description_html=desc,
        requirement=_requirement(it, skills, divisions),
        detect_text=detect_text,
        sig=_sig(it),
        enriched=enriched,
        enriched_at=at,
    )


@register_source(SOURCE)
class HabrSource(Source):
    """Сбор Хабр Карьеры: список постранично + инкрементальный enrich JSON-LD."""

    name = SOURCE

    def __init__(self, **_: Any) -> None:
        pass                                     # прокси/сессия не нужны — публичный API

    async def _get_page(self, page: int) -> dict[str, Any] | None:
        url = f"{CFG.api_url}?page={page}&per_page={CFG.page_size}"
        headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
        payload = await fetch_json_retry(
            url, headers=headers, policy=CFG.retry, max_time=CFG.max_time,
            parse=lambda p: p if isinstance(p, dict) and isinstance(p.get("list"), list) else None,
            log_context=f"{SOURCE} page={page}")
        return payload if isinstance(payload, dict) else None

    async def _get_detail(self, vid: Any) -> str:
        """JSON-LD-описание карточки; пусто — карточка доберётся следующим прогоном."""
        if vid is None:
            return ""
        raw = await fetch_bytes_retry(
            f"{SITE}/vacancies/{vid}",
            headers={"User-Agent": BROWSER_UA, "Accept": "text/html"},
            policy=CFG.retry, max_time=CFG.max_time)
        if not raw:
            return ""
        return _description_from_html(raw.decode("utf-8", errors="replace"))

    async def collect(self) -> list[VacancyRecord]:
        first = await self._get_page(1)
        if first is None:
            log.error("{}: первая страница не отдалась — источник пропущен", SOURCE)
            return []
        meta = first.get("meta")
        if not isinstance(meta, dict):
            meta = {}
        total_results = _as_int(meta.get("totalResults"))
        total_pages = _as_int(meta.get("totalPages"))
        if total_pages <= 0 and first.get("list"):
            log.error("{}: meta.totalPages нет при непустом списке — обход невозможен", SOURCE)
            return []
        if total_pages > CFG.max_pages:
            log.warning("{}: обход УПЁРСЯ В ЛИМИТ {} страниц (totalPages={}) — часть "
                        "вакансий не собрана", SOURCE, CFG.max_pages, total_pages)
            total_pages = CFG.max_pages
        if _list_page_failed(1, total_pages, first):
            log.error("{}: первая страница пуста при totalPages={} — источник пропущен",
                      SOURCE, total_pages)
            return []

        items: list[dict[str, Any]] = [
            it for it in (first.get("list") or []) if isinstance(it, dict)]
        failed: list[int] = []
        if total_pages > 1:
            sem = asyncio.Semaphore(CFG.page_conc)

            async def _one(page: int) -> tuple[int, dict[str, Any] | None]:
                async with sem:
                    return page, await self._get_page(page)

            chunks = await asyncio.gather(
                *(_one(page) for page in range(2, total_pages + 1)))
            for page, payload in chunks:
                if _list_page_failed(page, total_pages, payload):
                    failed.append(page)
                    continue
                assert payload is not None
                items.extend(it for it in (payload.get("list") or []) if isinstance(it, dict))

        check_list_complete(len(items), total=total_results, per_page=CFG.page_size,
                            failed=failed, source=SOURCE,
                            max_lost_ratio=CFG.list_loss_max_ratio)

        # Дублей в штатной выдаче нет, но API вправе сдвинуть выдачу между страницами —
        # дедуп по id стоит копейки и защищает от двойного счётчика в санити-гейте.
        uniq: dict[Any, dict[str, Any]] = {}
        for it in items:
            if it.get("id") is not None:
                uniq.setdefault(it["id"], it)
        items = list(uniq.values())
        log.info("{}: список собран — {} вакансий (страниц {}, totalResults {})",
                 SOURCE, len(items), total_pages, total_results)

        # Этап 2: инкрементальный enrich. Описания из прошлого сбора берём из кеша,
        # JSON-LD тянем ТОЛЬКО для новых/изменившихся (по _sig), не более HABR_ENRICH_MAX
        # за прогон. Так покрытие растёт день за днём без пере-скачивания неизменных.
        plan = EnrichPlan(
            source=SOURCE,
            budget=CFG.enrich_max,
            concurrency=CFG.enrich_conc,
            cache_key=lambda it: f"{SOURCE}_{it.get('id')}",
            sig=_sig,
            freshness=_sig,
            missing=lambda desc: not desc,
        )
        return await enrich_with_cache(
            items,
            plan=plan,
            fetch=lambda it: self._get_detail(it.get("id")),
            normalize_cached=lambda it, hit: _normalize(
                it, hit["description_html"], hit.get("at")),
            normalize_fetched=lambda it, desc: _normalize(it, desc),
            normalize_plain=_normalize,
        )
