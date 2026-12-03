"""Источник hirify.me — JSON-API агрегатора (api.hirify.me/api/vacancies).

В отличие от HH (HTML + DDoS-Guard + 2 стадии), hirify отдаёт все поля в списке постранично,
поэтому сбор — чистая пагинация API (без stage-2 enrich). Нормализуем в каноническую
raw-схему (как html_client._normalize_search_item), чтобы parse_vacancy/Analyzer/views
работали без изменений. Отклики (Playwright) к hirify неприменимы — карточки открываются
прямой ссылкой (alternate_url).
"""
import asyncio
import html
from dataclasses import dataclass
from typing import Any

from hrwork.config import (
    HIRIFY_ENRICH_CONCURRENCY,
    HIRIFY_ENRICH_MAX,
    HIRIFY_MAX_PAGES,
    HIRIFY_PAGE_CONCURRENCY,
    HIRIFY_PARAMS,
    HIRIFY_PER_PAGE,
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
    RateLimited,
    RetryPolicy,
    fetch_json_retry,
)
from hrwork.infrastructure.storage import VacancyRecord

from .base import Source, check_list_complete, register_source
from .enrich import EnrichPlan, enrich_with_cache
from .hh import BROWSER_UA


# ── Конфиг сбора hirify (транспорт + конкурентность; env-ручки берутся из config) ──
@dataclass(frozen=True)
class HirifyCfg:
    api_url: str = "https://api.hirify.me/api/vacancies"
    max_pages: int = HIRIFY_MAX_PAGES              # страховка от кривого last_page (env)
    per_page: int = HIRIFY_PER_PAGE                 # ЗАПРОШЕННЫЙ размер; фактический — из ответа
    # Политика ретраев транспорта — единственный источник значения (net/http.py). У hirify
    # четыре попытки и потолок паузы 10 с: публичный JSON-API легче HH, но прогон длинный.
    retry: RetryPolicy = RETRY_PATIENT
    page_conc: int = HIRIFY_PAGE_CONCURRENCY       # параллельных страниц списка (env)
    enrich_conc: int = HIRIFY_ENRICH_CONCURRENCY   # параллельных /slug (env)
    enrich_max: int = HIRIFY_ENRICH_MAX            # порог полного enrich vs tldr-заглушка (env)
    # Доля списка, которую можно недобрать молча (сверку делает base.check_list_complete).
    # ПОРОГ 2 % выбран так:
    #   * одна страница hirify — ~15 записей из ~35 580 (0.04 %): транзиентный сбой одного
    #     запроса не повод терять весь прогон, записи вернутся следующим сбором;
    #   * 2 % — это ~711 записей (~47 страниц), уже больше дневного HIRIFY_ENRICH_MAX=600:
    #     усечённый срез затирает кеш, а описания не восстановить за один прогон. Поэтому
    #     выше порога сбор пропускается целиком, а не сохраняется частичным.
    list_loss_max_ratio: float = 0.02


CFG = HirifyCfg()


def _list_geometry(first: dict[str, Any]) -> tuple[int, int, int]:
    """Реальная геометрия выдачи из ответа: (записей на страницу, total, страниц).

    Поля Laravel-пагинатора (`per_page`/`total`/`last_page`) приходят на верхнем уровне,
    но `per_page` — это ЗАПРОШЕННЫЙ размер, а не фактический. Живой лог 03.12.2026:
    `per_page=100`, `last_page=2000`, `total=35580`, а в странице ~15 записей — портал
    игнорирует запрошенный размер. Верим измерению: если первая страница полна
    (`total > len(data)`), её длина и есть размер страницы.

    `last_page` сверяется с `ceil(total / page_size)`, и обходится БОЛЬШЕЕ: объявленный
    `last_page=2000` при 15 на страницу покрывает лишь 30 000 из 35 580 записей, и брать
    его на веру — молча потерять хвост в ~5 500 вакансий.
    """
    data = first.get("data") or []
    got = len(data)
    total = int(first.get("total") or got)
    declared_pages = int(first.get("last_page") or 0)
    page_size = (got if got and total > got
                 else got or int(first.get("per_page") or 0) or 1)
    pages = -(-total // page_size) if total else 1      # ceil(total / page_size)
    pages = max(pages, declared_pages, 1)
    if declared_pages and declared_pages < pages:
        log.warning("hirify: last_page={} занижен — total={} при {} записях на страницу даёт "
                    "{} страниц; обхожу {}, иначе хвост потеряется",
                    declared_pages, total, page_size, pages, pages)
    return page_size, total, pages


def _usd_mid(s: dict[str, Any] | None) -> float | None:
    """USD-серединка вилки — вход для инференса периода (`SalaryPeriod.infer`).
    Периода в схеме hirify нет вовсе, поэтому его определяют по величине."""
    raw = (s or {}).get("salary_in_usd")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _clean_company(title: Any) -> str:
    """company_title у hirify бывает плейсхолдером ('%hirify_global%') или None — в пусто."""
    t = (title or "").strip()
    return "" if (not t or t.startswith("%")) else t


def _meta_header(it: dict[str, Any]) -> str:
    """Мета-шапка для модалки: страны-наниматели · уровень English · норм. зарплата (USD).
    hirify-специфика, которой нет у HH — выносим явно поверх описания.

    ОСОЗНАННЫЙ компромисс слоёв: адаптер-инфраструктура генерит презентационный HTML.
    Чистый вариант (шапку строит feed) потребовал бы персистить regions/english_level/
    salary_in_usd отдельными полями raw-схемы — description_html собирается ЗДЕСЬ, на этапе
    collect, и уходит на диск целиком. Схему не раздуваем ради одной шапки; сложность
    инкапсулирована в одном месте. Санитайзер feed (allowlist) шапку пропускает (<p>+текст)."""
    regions = it.get("regions") or []
    countries = ", ".join(r.get("name_en", "") for r in regions if r.get("name_en")) or REMOTE_CITY
    parts = [f"🌍 {countries}"]
    eng = (it.get("english_level") or "").upper()
    if eng:
        parts.append(f"🗣 English {eng}")
    s = it.get("salary") or {}
    # Гейт по ТИПУ, а не по truthy: `salary_in_usd` приходит и строкой ("120000"), а
    # спецификатор `:,` на строке даёт ValueError («Cannot specify ',' with 's'») — одна
    # такая карточка роняла нормализацию ВСЕЙ страницы. `_usd_mid` — мягкий парсер внешних
    # данных: строка/мусор/None -> None. Ноль отбрасываем: у портала это «нет данных».
    usd = _usd_mid(s)
    if usd is not None and usd > 0:
        parts.append(f"💰 ~${usd:,.0f} {s.get('currency', '')} (норм.)")
    parts.append("📌 hirify.me")
    return "<p>" + html.escape(" · ".join(parts)) + "</p>"


def _sig(it: dict[str, Any]) -> str:
    """Маркер изменения вакансии для инкрементального enrich (updated_at, иначе created_at)."""
    return it.get("updated_at") or it.get("created_at") or ""


def _cache_key(it: dict[str, Any]) -> str:
    """Ключ записи в общем кеше описаний; один и тот же в `vid=` и в `EnrichPlan`."""
    return f"hirify_{it.get('id')}"


def _normalize(it: dict[str, Any], full: dict[str, Any] | None = None, *,
               cached_desc: str | None = None, enriched_at: str | None = None) -> VacancyRecord:
    """Элемент hirify-API -> VacancyRecord (ACL: hirify JSON СРАЗУ в домен, без HH-схемы).
    full — ответ /api/vacancies/{slug} с полным `text`; cached_desc — готовое описание из кеша
    прошлого сбора (тогда сеть не трогаем), enriched_at — исходная метка дозагрузки (переносим,
    чтобы max-age считался от реального фетча). enriched=True только при полном описании.
    В отличие от HH, techs у hirify есть сразу (tldr+теги+спец), enrich добирает лишь описание."""
    s = it.get("salary")
    # период не трекается -> инферим по USD-величине и приводим вилку к МЕСЯЦУ (в исходной
    # валюте); дальше JS конвертит валюту. Так HH(RUR/мес) и hirify сравнимы на одной оси.
    # Контракт «нет вилки -> None» (как Salary.from_raw): словарь с одной валютой без
    # min/max не должен рождать truthy Salary(None, None, …)-шелуху.
    # Пересчёт и порог инференса — в домене (Salary.monthly / SalaryPeriod.infer): период
    # определяется одинаково для hirify, himalayas и web3.career. Раньше правило жило здесь,
    # и новые адаптеры завели свои копии с разными порогами (07.08.2026).
    salary = Salary.monthly(
        (s or {}).get("min"), (s or {}).get("max"), (s or {}).get("currency"),
        SalaryPeriod.infer(_usd_mid(s)),
        gross=False,                                        # hirify отдаёт net
    ) if s else None
    regions = it.get("regions") or []
    tags  = [t.get("name", "") for t in (it.get("tags") or [])]
    specs = [sp.get("name_en", "") for sp in (it.get("specializations") or [])]
    # теги/спец в detect_text -> детект стека/роли срабатывает штатно
    snippet = " ".join(filter(None, [it.get("tldr") or "", *tags, *specs]))
    # описание: из кеша (без сети) | полный текст /slug | tldr-заглушка (дозагрузим позже)
    if cached_desc is not None:
        desc_html, enriched = cached_desc, True
        at: str | None = enriched_at or storage.now_iso()  # переносим метку; None (legacy) -> заводим часы
    else:
        full_text = (full or {}).get("text")
        desc_html = _meta_header(it) + (full_text or it.get("tldr") or "")
        enriched = bool(full_text)
        at = storage.now_iso() if enriched else None    # реальная дозагрузка -> метка времени
    name = it.get("title", "")
    detect_text = name + " " + snippet
    vac = build_vacancy(
        vid=_cache_key(it),                     # неймспейс — не сталкивается с числовыми id HH
        name=name,
        city=(regions[0].get("name_en") if regions else None) or REMOTE_CITY,
        city_id="",
        salary=salary,
        experience=Experience.from_hirify_grades(it.get("grades")),   # VO напрямую, без HH-кода
        schedule=Schedule.from_hirify_wf(it.get("work_format")),
        detect_text=detect_text,
        employer=_clean_company(it.get("company_title")),
        created_at=it.get("created_at"),
        published_at=it.get("created_at"),      # у hirify нет переоткрытия
        responses=None,
        source="hirify",
        countries=[r.get("name_en") for r in regions],
    )
    return VacancyRecord(vacancy=vac, url=f"https://hirify.me/jobs/{it.get('slug', '')}",
                         description_html=desc_html, requirement=snippet,
                         detect_text=detect_text,
                         sig=_sig(it), enriched=enriched, enriched_at=at)


@register_source("hirify")
class HirifySource(Source):
    """Сбор вакансий hirify через постраничный JSON-API."""

    name = "hirify"

    def __init__(self, **_: Any) -> None:
        # прокси/сессия не нужны — публичный API
        # 29.11.2026: анонимный API отдаёт 300 запросов на 14 ч, затем 429. Без этих полей
        # источник делал 1900 страниц × 4 ретрая и висел 54 минуты; теперь первый 429
        # останавливает обход, частичный список сохраняется, а статус уходит в отчёт сбора.
        self._rate_limited = False
        self.partial_error: str | None = None

    async def _curl_json(self, url: str) -> dict[str, Any] | None:
        """GET url -> распарсенный JSON или None после ретраев с бэкоффом (net/http.py).

        429 не ретраится: `RateLimited` приходит сразу, обход останавливается. Период
        ожидания портал отдаёт в теле (`retry_after`, сейчас ~14 ч)."""
        if self._rate_limited:
            return None
        headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
        try:
            payload: dict[str, Any] | None = await fetch_json_retry(
                url, headers=headers, policy=CFG.retry, log_context=f"hirify {url}",
                raise_on_rate_limit=True)
        except RateLimited as e:
            self._rate_limited = True
            secs = e.retry_after
            wait = f"{secs / 3600:.1f} ч" if isinstance(secs, (int, float)) else "неизвестно"
            self.partial_error = f"429 rate limited; повтор через ~{wait}"
            log.error("hirify: 429 Too Many Requests — обход остановлен, повтор через ~{}. "
                      "Анонимный лимит: 300 запросов / 14 ч; для полного сбора нужен "
                      "официальный API Hirify Plus (HIRIFY_API_KEY).", wait)
            return None
        return payload

    async def _get_page(self, page: int) -> dict[str, Any] | None:
        return await self._curl_json(
            f"{CFG.api_url}?{HIRIFY_PARAMS}&page={page}&per_page={CFG.per_page}")

    async def _get_one(self, slug: str) -> dict[str, Any] | None:
        """Одиночная вакансия /api/vacancies/{slug} — полный `text` (описание)."""
        if not slug or self._rate_limited:
            return None
        d = await self._curl_json(f"{CFG.api_url}/{slug}")
        return d.get("data", d) if isinstance(d, dict) else None

    async def collect(self) -> list[VacancyRecord]:
        self._rate_limited = False
        self.partial_error = None
        # Этап 1: страница 1 -> реальная геометрия, дальше 2..N параллельно
        # (HIRIFY_PAGE_CONCURRENCY).
        first = await self._get_page(1)
        if not first:
            if self.partial_error:
                log.warning("hirify: страница 1 не получена — {}; прошлый срез перенесёт "
                            "мягкий гейт.", self.partial_error)
            else:
                log.warning("hirify: страница 1 пуста — источник недоступен")
            return []
        items: list[dict[str, Any]] = list(first.get("data") or [])
        # Пагинация Laravel: total/last_page на верхнем уровне (meta нет), но last_page
        # врёт о размере страницы — геометрию выводим из ответа (_list_geometry).
        per_page, total, pages_needed = _list_geometry(first)
        pages = min(pages_needed, CFG.max_pages)
        if pages_needed > CFG.max_pages:
            # Усечение обхода не молчит — то же правило, что в himalayas::collect.
            log.warning("hirify: обход УПЁРСЯ В ЛИМИТ {} страниц (total={}, {} записей на "
                        "страницу -> {} страниц) — часть вакансий не собрана. "
                        "Поднять: HIRIFY_MAX_PAGES",
                        CFG.max_pages, total, per_page, pages_needed)
        log.info("hirify: total={}, {} записей на страницу -> {} страниц — тяну список…",
                 total, per_page, pages)

        sem = asyncio.Semaphore(CFG.page_conc)
        failed: list[int] = []                          # страницы, не отдавшиеся после всех ретраев

        async def _page(p: int) -> list[dict[str, Any]] | None:
            async with sem:
                d = await self._get_page(p)
            if d is None:            # сбой транспорта/429 — это НЕ «страница честно пустая»
                failed.append(p)
                return None
            data: list[dict[str, Any]] = d.get("data") or []
            return data

        done_pages = 1
        if pages > 1:
            chunks = await asyncio.gather(*(_page(p) for p in range(2, pages + 1)))
            for chunk in chunks:
                if chunk is None:
                    continue
                done_pages += 1
                items.extend(chunk)
        log.info("hirify: список собран — {} вакансий", len(items))
        if self._rate_limited:
            # 429 — не транзиентный недобор: остальное просто не запрашиваем. Отдаём
            # частичный список с ошибкой на источнике; мягкий гейт сохранит остальное и
            # перенесёт прошлые записи hirify.
            log.warning("hirify: 429 на {} из {} страниц — срез частичный: {} из {} вакансий; "
                        "порог полноты не проверяем", done_pages, pages, len(items), total)
        else:
            # Обход мог упереться в CFG.max_pages: сверяем полноту с тем срезом, который
            # реально собирались взять, иначе лимит читается как «выдача сдвинулась».
            covered = min(total, pages * per_page)
            check_list_complete(len(items), total=covered, per_page=per_page, failed=failed,
                                source="hirify", max_lost_ratio=CFG.list_loss_max_ratio)

        # Этап 2: инкрементальный enrich. Описания из прошлого сбора берём из кеша (сеть не трогаем),
        # /slug тянем ТОЛЬКО для новых/изменившихся (по _sig), не более HIRIFY_ENRICH_MAX за прогон.
        # Так полное покрытие описаниями растёт день за днём без пере-скачивания неизменных.
        plan = EnrichPlan(
            source="hirify",
            budget=CFG.enrich_max,
            concurrency=CFG.enrich_conc,
            cache_key=_cache_key,
            sig=_sig,
            freshness=lambda it: str(it.get("created_at") or ""),
            missing=lambda full: not (full or {}).get("text"),
        )
        return await enrich_with_cache(
            items,
            plan=plan,
            fetch=lambda it: self._get_one(it.get("slug", "")),
            normalize_cached=lambda it, hit: _normalize(
                it, cached_desc=hit["description_html"], enriched_at=hit.get("at")),
            normalize_fetched=lambda it, full: _normalize(it, full),
            normalize_plain=_normalize,
        )
