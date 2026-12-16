"""Лента вакансий — HTML-список с клиентской фильтрацией.

Payload разделён, чтобы не грузить 200+ МБ в браузер на старте:
  feed.html       — лёгкий каркас (фильтры) + <script src> на данные
  feed-data.js    — карточные поля (VACANCIES) БЕЗ описаний (~8% веса)
  feed-desc.js    — описания {id: html} (~92% веса), грузятся ЛЕНИВО при клике
Описания нужны только в модалке; грузим их по требованию (window.__DESC).
"""
import html
import json
import shutil
import subprocess
import time
from html.parser import HTMLParser
from itertools import chain
from typing import Any

from jinja2 import Environment, FileSystemLoader

from hrwork.application.apply import crm
from hrwork.application.apply.chat import chat, chat_class
from hrwork.application.apply.forms.form_status import FormSweepStatus
from hrwork.application.apply.outcome import APPLY_LABELS
from hrwork.application.apply.runtime.store import store
from hrwork.config import (
    ACCENT,
    BG,
    DATA_DIR,
    EXP_LABELS,
    EXP_UNKNOWN_LABEL,
    FEED_COVER_TEMPLATES,
    FEED_OUT,
    GRID,
    LANG_KEYS,
    PAPER,
    PORTAL_SITES,
    RESUME_CORE,
    RESUME_CORE_SATURATION,
    RESUME_LANG_FIT,
    RESUME_LANGS,
    RESUME_ROLE_FIT,
    RESUME_STACK_TIERS,
    ROLE_PATTERNS,
    SOURCES,
    STALE_CACHE_HOURS,
    TEMPLATE_DIR,
    TEXT,
    log,
)
from hrwork.domain.employment import Employment
from hrwork.domain.parsing import has_remote, langs_in_title
from hrwork.domain.salary import Salary
from hrwork.domain.schedule import REMOTE_LIKE_CODES, Schedule
from hrwork.domain.similarity import find_groups
from hrwork.infrastructure.net import rates
from hrwork.infrastructure.storage import (
    MARK_VALUES,
    VacancyRecord,
    collected_at,
    read_json_or,
    vacancy_repository,
)

# ── Санитизация описаний ──────────────────────────────────────────────────────
# description_html — чужой HTML (контент работодателя со страницы HH), и это
# единственное место, где данные попадают в innerHTML модалки БЕЗ esc()
# (view.js renderDesc). Чистим один раз при сборке: allowlist структурных тегов,
# все атрибуты срезаются, script/style выбрасываются вместе с содержимым.

_ALLOWED_TAGS = {"p", "br", "ul", "ol", "li", "strong", "em", "b", "i"}
_DROP_CONTENT = {"script", "style"}


class _DescSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._open: list[str] = []   # стек открытых allowed-тегов (для авто-закрытия)
        self._skip = 0               # глубина внутри script/style

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _DROP_CONTENT:
            self._skip += 1
        elif tag in _ALLOWED_TAGS:
            self._out.append(f"<{tag}>")
            if tag != "br":
                self._open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _DROP_CONTENT:
            self._skip = max(0, self._skip - 1)
        elif tag in self._open:
            while self._open:                    # закрыть вложенные до пары
                t = self._open.pop()
                self._out.append(f"</{t}>")
                if t == tag:
                    break

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._out.append(html.escape(data, quote=False))

    def result(self) -> str:
        while self._open:                        # добить незакрытые теги
            self._out.append(f"</{self._open.pop()}>")
        return "".join(self._out)


def sanitize_desc(src: str) -> str:
    """Чужой HTML -> безопасный: allowlist тегов, без атрибутов, текст экранирован."""
    s = _DescSanitizer()
    s.feed(src)
    s.close()
    return s.result()


# ── Чипы опыта ────────────────────────────────────────────────────────────────
#: Пятый чип опыта: у карточки грейда НЕТ. Код — ПУСТАЯ СТРОКА, ровно как в `exp_id`
#: таких записей, поэтому `model.js::filterVacancies` сравнивает его как обычный код
#: и правки не требует.
#:
#: Заведён 10.08.2026 по жалобе владельца: фильтр Python + arbeitnow + опыт давал НОЛЬ
#: вакансий даже при ВСЕХ нажатых кнопках, а без фильтра по опыту — 538. Причина:
#: `f.exps.has(v.exp_id)` не находит пустую строку среди четырёх доменных кодов, поэтому
#: «выбрано всё» переставало быть равносильно «фильтр снят». Задето 27 880 карточек
#: (21,7 % базы): web3 и arbeitnow поголовно, talanto — 22 625 из 59 672, getmatch — 482
#: из 573, hirify — 1644.
#:
#: Грейд НЕ ДОДУМЫВАЕТСЯ до `noExperience`, хотя так было бы короче: у talanto среди
#: безгрейдовых полно senior-вакансий, и подпись «Без опыта» на них была бы прямой
#: неправдой — заодно поехали бы срез по опыту в дашборде и 25 баллов за опыт в скоринге.
#: Тот же принцип уже записан в `resume.js::resumeMatch`: грейда нет -> нейтральные 12
#: баллов, «это качество данных портала, а не несоответствие резюме». Фильтр просто
#: догнал скоринг, который решил этот вопрос раньше и правильно.
#:
#: Подпись берётся из `config.EXP_UNKNOWN_LABEL` — то же состояние называет строка отчёта
#: «6. Зарплата по опыту» (`analyzer.py::salary_by_experience`), и расходиться им нельзя.
EXP_UNKNOWN = ("", EXP_UNKNOWN_LABEL)


# ── Чипы формы оформления ─────────────────────────────────────────────────────
#: Чип «не указано» для формы оформления. Код — ПУСТАЯ СТРОКА, как у `EXP_UNKNOWN`, но
#: значит другое: у опыта пустой код лежит в самой карточке (`exp_id`), а здесь карточка
#: несёт СПИСОК форм (`emp_ids`), и пустой код фильтра означает «список пуст»
#: (`model.js::filterVacancies`).
#:
#: Чип обязателен, а не опционален. Структурное поле есть только у hh, и даже там его
#: заполняют не все; на прочих порталах форму приходится вычитывать из текста, а текста
#: часто нет. Срез сбора 10.08.2026 (124 512 карточек): hh — 82 %, getmatch — 18 %,
#: остальные семь порталов — ноль (у talanto и hirify описания это tldr-заглушки, медиана
#: 30 и 59 символов; у западных российских форм не бывает). Итого 103 869 карточек (83 %)
#: попадают именно в этот чип. Без него фильтр «выбрано всё» перестал бы быть равносилен
#: «фильтр снят» — ровно та поломка, что была с опытом.
EMP_UNKNOWN = ("", "Не указано")


# ── Ползунок зарплаты ─────────────────────────────────────────────────────────
# Шаг ползунка нужен и Python (округление верха шкалы), и шаблону (`step=`), поэтому
# определён ЗДЕСЬ и передаётся в feed.html.j2 — дублировать «10000» в шаблоне нельзя.
SALARY_STEP = 10_000
# Перцентиль, по которому берётся верх шкалы. 90, а не 99: замер 08.08.2026 на 40 168 вилках,
# приведённых к рублям, дал p99 = 2 090 000 при медиане 314 947 — три четверти ползунка
# уходило в хвост глобальной удалёнки. p90 = 1 370 000 отдаёт рабочему диапазону 0–500к
# 36,5 % длины против 23,9 %. Понижать безопасно: верх шкалы НИЧЕГО НЕ ПРЯЧЕТ (пока ползунок
# на максимуме, условие `maxSal < salMax` ложно), он лишь ограничивает верхнюю границу фильтра.
SALARY_PCTL = 90
SALARY_MAX_DEFAULT = 500_000     # вилок нет вовсе -> дефолтный верх


def _salary_slider_max(mids_rub: list[int]) -> int:
    """Верх ползунка зарплаты (РУБЛИ): `SALARY_PCTL`-й перцентиль по методу nearest-rank,
    округлённый ВВЕРХ до `SALARY_STEP`. Пустой вход -> `SALARY_MAX_DEFAULT`.

    Две причины, обе замерены 08.08.2026 на срезе в 109 798 вакансий:
    * **рубли, а не «как пришло»**: максимум брался по сырым `sal_mid` разных валют, и одна
      узбекская вилка talanto (35 000 000 UZS) задирала `SAL_MAX` до 35 млн, при том что
      максимум среди рублёвых — 3 250 000. `main.js::rescaleSalary` затем конвертировал это
      число как рубли, то есть врал ещё раз;
    * **перцентиль, а не максимум**: одной конверсии МАЛО, и это главный вывод. Максимум
      ПОСЛЕ пересчёта в рубли равен 484 034 160 (битая запись 5 917 292 USD/мес) — в 14 раз
      дальше узбекских 35 млн, с которых всё началось. Конверсия убирает разнобой единиц,
      выброс обрезает перцентиль. Верх шкалы обрезает ХВОСТ, а не выдачу: пока ползунок стоит
      на максимуме, условие `maxSal < salMax` ложно и вакансии дороже верха видны
      (`model.js::filterVacancies`) — поэтому понижать перцентиль безопасно.
    Округление вверх — чтобы верх шкалы был достижим ползунком с целым шагом."""
    if not mids_rub:
        return SALARY_MAX_DEFAULT
    ordered = sorted(mids_rub)
    idx = (SALARY_PCTL * len(ordered) + 99) // 100 - 1      # ceil(p*n/100) - 1, без float
    value = ordered[idx]
    return max(SALARY_STEP, -(-value // SALARY_STEP) * SALARY_STEP)


def _salary_fields(sal: Salary | None) -> dict[str, Any]:
    """Зарплатные поля карточки (JS-имена sal_from/to/mid — забота презентации, не домена).
    None-вилка -> пустые значения; убирает 4× повтор `v.salary.X if v.salary else …` (Demeter)."""
    if sal is None:
        return {"sal_from": None, "sal_to": None, "sal_mid": None, "currency": ""}
    return {"sal_from": sal.frm, "sal_to": sal.to, "sal_mid": sal.mid,
            "currency": sal.currency or ""}


def _last_hr_replies(chats: dict[str, Any] | None = None) -> dict[str, dict[str, str]]:
    """{vacancyId: {account: ts последнего ЖИВОГО ответа работодателя}}.

    Сортировка «Свежие» смотрит на дату публикации вакансии, а не переписки, поэтому ответ
    HR по старой вакансии тонул в ленте и его можно было не заметить. Ботовые автоответы
    (`bot: true` — «ваш отклик зарегистрирован», ГигаРекрутёр) исключены: они приходят пачками
    сразу после отклика и вытеснили бы живые ответы наверх.

    Карта — ПО АККАУНТАМ (RFC-004): у вакансии с откликом от двух профилей ответы и их даты
    разные, и испечённый `hr_ts` основного нельзя показывать под фильтром второго. Легаси-
    запись без разбивки по аккаунтам относится к `main` (так выглядит старый кеш переписки)."""
    out: dict[str, dict[str, str]] = {}
    source: dict[str, Any] = store.chat_messages() if chats is None else chats
    for vid, value in source.items():
        if not isinstance(value, dict):
            continue
        # Новый формат crm.chat_messages: {vid: {account: {messages: [...]}}}; старый —
        # плоская запись {messages: [...]}. Второй относим к основному аккаунту.
        per = {"main": value} if ("messages" in value or "write" in value) else value
        for account, rec in per.items():
            if not isinstance(rec, dict):
                continue
            ts = ""
            for m in rec.get("messages") or []:
                if not m.get("mine") and not m.get("bot") and (t := str(m.get("ts") or "")) > ts:
                    ts = t
            if ts:
                out.setdefault(str(vid), {})[str(account)] = ts
    return out


def _duplicate_groups(records: list[VacancyRecord]) -> list[dict[str, list[str]]]:
    """Копии из кеша и кандидаты по содержанию образуют непересекающиеся группы.

    Запрещаем косвенную склейку разных объявлений одного портала: если он уже
    представлен в обеих семьях точных копий, оставляем только точные связи.
    """
    exact = {r.id: r for r in records if r.copies}
    groups: list[dict[str, list[str]]] = []
    exact_reason = "Совпадают работодатель и название после нормализации"
    candidates = find_groups(records, SOURCES)
    # Для проверки конфликтов нужны источники только участников возможных склеек.
    participants = {vid for group in candidates for vid in group.ids} if exact else set()
    sources = {r.id: r.vacancy.source for r in records if r.id in participants} if participants else {}
    for candidate in candidates:
        ids = list(candidate.ids)
        reasons = list(candidate.reasons)
        if any(vid in exact for vid in ids):
            copies = [c for vid in ids if vid in exact for c in exact[vid].copies]
            portals = {sources[vid] for vid in ids}
            portals.update(c.vacancy.source for c in copies)
            if len(portals) != len(ids) + len(copies):
                continue
            ids.extend(c.id for c in copies)
            reasons.append("В группе есть также копии с совпадающими названиями")
            for vid in candidate.ids:
                exact.pop(vid, None)
        groups.append({"ids": ids, "reasons": reasons})
    for vid, record in exact.items():
        groups.append({"ids": [vid, *(c.id for c in record.copies)], "reasons": [exact_reason]})
    return groups


def build_feed() -> None:
    # Версия сборки — ОДИН источник для всех браузерных артефактов. Раньше ?v= брался из
    # mtime feed.js: при отсутствии esbuild бандл не пересобирался, версия не менялась, и
    # после пересборки браузер отдавал старый ленивый feed-desc.js — модалка показывала
    # «Описание не собрано». Время сборки меняется КАЖДЫМ прогоном, поэтому новый срез не
    # может остаться за старым кэшем; дублировать версию в JS нельзя — она уезжает в HTML
    # (feed.css/feed-data.js/feed.js) и в window.FEED_VERSION для marks.js::loadDescriptions.
    feed_version = int(time.time())
    vacancies = vacancy_repository().load()      # list[VacancyRecord]
    groups = _duplicate_groups(vacancies)
    copies = [copy for r in vacancies for copy in r.copies]
    log.info("Дубли ленты: групп — {}, публикаций — {}, копий из кеша — {}",
             len(groups), sum(len(g["ids"]) for g in groups), len(copies))
    # Статусы и переписка — ПО АККАУНТАМ: у одной вакансии два профиля могут иметь РАЗНЫЕ
    # исходы и разные даты ответа. Плоская карта основного показывала бы её данные под
    # фильтром второго (R2-P2.3). `status`/`hr_ts` остаются для совместимости — это
    # значения основного; `statusByAcct`/`hrByAcct` выбирает фронт по фильтру профиля.
    statuses_by_acct = crm.statuses()            # {vid: {account: state}}
    chats_by_acct = crm.chat_messages()          # {vid: {account: {messages: [...]}}}
    statuses = {vid: states.get("main") or next(iter(states.values()), None)
                for vid, states in statuses_by_acct.items()}
    forms = store.forms()                        # вакансии-опросники (нужна форма)
    # форма протухла (свип не нашёл полей / страница умерла) -> вакансия, скорее всего,
    # снята с публикации: карточка гасится серым (st-dead), как «не актуальна»
    dead_forms = {vid for vid, r in store.form_cache().items()
                  if (s := FormSweepStatus.from_code(r.get("status"))) and s.is_dead}
    hr_replies = _last_hr_replies(chats_by_acct)  # {vid: {account: ts последнего ЖИВОГО ответа}}
    fx_rates = rates.get_rates()                  # курсы per-USD (суточный кеш)

    records = []          # лёгкие карточные поля (идут в feed-data.js)
    descs = {}            # id -> описание (идёт в feed-desc.js, грузится лениво)
    mids_rub: list[int] = []   # серединки вилок В РУБЛЯХ — только для верха ползунка
    for rec in chain(vacancies, copies):
        v = rec.vacancy
        remote_any = v.is_remote() or has_remote(v.name + " " + rec.requirement)
        records.append({
            "id":       v.id,
            "name":     v.name,
            "url":      rec.url,
            "employer": v.employer,
            "city":     v.city,
            **_salary_fields(v.salary),
            # exp — ПОДПИСЬ для карточки, exp_id — доменный код (Experience.hh_id) для
            # фильтра-чипов и скоринга resume.js. Скоринг ключуется по КОДУ: раньше он
            # ключевался по подписи, и правка EXP_LABELS молча обнуляла бы баллы за опыт.
            "exp":      v.experience.label if v.experience else "",
            "exp_id":   v.experience.hh_id if v.experience else "",
            "schedule": v.schedule.hh_code,
            # Формы оформления — СПИСОК кодов (вакансия бывает «по ТК или как самозанятый»).
            # Подписи не дублируем: их отдаёт мост EMP_LABELS_PY, иначе переименование
            # подписи потребовало бы пересбора всех 74 МБ данных.
            "emp_ids":  [e.code for e in v.employment],
            # Страны/регионы НАЙМА (не юридический адрес работодателя). Подписи — как
            # отдал портал; фасет строится из фактических значений, без словаря в JS.
            "countries": [c.name for c in v.countries],
            "techs":    v.techs,
            # Языки, названные В ТАЙТЛЕ. Отдельно от `techs` (там языки из описания тоже):
            # ось языка в скоринге обязана верить тайтлу, иначе «Инженер-разработчик C++»
            # получает «свой язык» за Python, найденный в теле вакансии.
            "title_langs": langs_in_title(v.name),
            "remote_any": remote_any,
            "role":     v.role.label,
            # свежесть: возраст с создания, разрыв переоткрытия, класс, отклики
            "age":      v.age_days(),
            "gap":      v.republish_gap_days(),
            "fresh":    v.fresh_class().code,      # строковый код для JS-ленты (view.js/model.js)
            "resp":     v.responses,
            # CRM: реальный статус отклика (из chat_data) + признак формы-опросника.
            # `status` — основной профиль (совместимость и выбор без фильтра), `statusByAcct`
            # — исходы каждого профиля; фронт выбирает по фильтру (R2-P2.3).
            "status":   statuses.get(v.id),
            "statusByAcct": statuses_by_acct.get(v.id) or None,
            "needs_form": v.id in forms,
            "form_dead": v.id in dead_forms,
            # ts последнего живого ответа HR (пусто — ответа не было): сортировка «Ответы».
            # `hrByAcct` — то же по профилям; `hr_ts` — основной (совместимость).
            "hr_ts":    hr_replies.get(str(v.id), {}).get("main", ""),
            "hrByAcct": hr_replies.get(str(v.id)) or None,
            "source":   v.source,          # портал: hh / hirify / talanto / getmatch
        })
        # серединка вилки В РУБЛЯХ — только для шкалы ползунка (в карточку не едет:
        # там своя валюта, конверсию для показа делает model.js::convert)
        if v.salary and (mid_rub := rates.to_rub(v.salary.mid, v.salary.currency, fx_rates)):
            mids_rub.append(mid_rub)
        # описание (description_html, иначе текст requirement) — только для модалки;
        # санитизируем здесь, а не на клиенте: закрывает и serve, и file://
        descs[v.id] = sanitize_desc(rec.description_html.strip() or rec.requirement)

    cities  = sorted({r["city"] for r in records if r["city"]})
    countries = sorted({country for r in records for country in r["countries"]})
    # R2 (docs/spec-feed-filters.md): покрытие стран — сигнал ОПЕРАТОРУ, а не только фильтр.
    # Пустые `countries` — штатное «Не указано» (hh/ATS, удалёнка без ограничения), но их
    # доля показывает, работает ли ACL источника: массовый ноль после пересбора значит, что
    # страну перестали отдавать, и это видно в эксплуатации (лог + число в чипе), а не только
    # глазами по выдаче. Считаем по ФАКТИЧЕСКИМ карточкам, без второго прохода по вакансиям.
    unknown_by_source: dict[str, int] = {}
    for r in records:
        if not r["countries"]:
            unknown_by_source[r["source"]] = unknown_by_source.get(r["source"], 0) + 1
    n_country_unknown = sum(unknown_by_source.values())
    by_source = ", ".join(f"{src}: {n}" for src, n in sorted(unknown_by_source.items()))
    log.info("Страны найма: {} из {} карточек без страны ({}%){}",
             n_country_unknown, len(records),
             n_country_unknown * 100 // len(records) if records else 0,
             f" — {by_source}" if by_source else "")
    langs   = sorted(LANG_KEYS)
    sal_max = _salary_slider_max(mids_rub)
    # Роли-чипы: только IT-роли, что реально встретились, в порядке ROLE_PATTERNS.
    present = {r["role"] for r in records}
    roles   = [role for role in ROLE_PATTERNS if role in present]
    # «Не-IT» спрашиваем У ДОМЕНА (`Role.is_it`), а не сравнением ярлыка-строки с литералом:
    # раньше стояло `r["role"] == "Не-IT"`, и переименование члена enum обнулило бы счётчик,
    # который видит человек (аудит 2026-09-22-quality.md, §3.2). Так же считает `analyzer.py`.
    nonit   = sum(1 for rec in chain(vacancies, copies) if not rec.vacancy.role.is_it)
    sources = sorted({r["source"] for r in records})   # порталы для чипов-фильтра

    env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # 1. CSS (Jinja2 с цветовыми переменными)
    css = env.get_template("feed.css.j2").render(
        bg=BG, paper=PAPER, grid=GRID, text=TEXT, accent=ACCENT,
    )
    (DATA_DIR / "feed.css").write_text(css, encoding="utf-8")
    log.info("feed.css сохранён  ({} байт)", len(css))

    # 2. JS — собираем ES-модули (src/feed/) в один IIFE-бандл через esbuild.
    #    MVVM: model (домен) / store (ViewModel) / view (DOM) / marks (IO) / main (bootstrap).
    src_entry = TEMPLATE_DIR.parent / "src" / "feed" / "main.js"
    feed_js = DATA_DIR / "feed.js"
    esbuild = shutil.which("esbuild")
    if esbuild:
        subprocess.run(
            [esbuild, str(src_entry), "--bundle", "--format=iife",
             "--target=es2020", f"--outfile={feed_js}"],
            check=True,
        )
        log.info("feed.js собран esbuild ({:.1f} КБ)", feed_js.stat().st_size / 1024)
    else:
        # фолбэк: esbuild не установлен — берём ранее собранный бандл, если он есть
        log.warning("esbuild не найден (npm i -g esbuild) — feed.js не пересобран")

    marks = store.marks()

    # 3. feed-data.js — лёгкие карточные данные (грузится <script src>, не inline в HTML)
    # Отчёт сбора читаем МЯГКО: битый/отсутствующий файл -> {} (read_json_or), а не падение
    # сборки. Лента обязана собираться и на кеше от версии без отчёта.
    collect_report: dict[str, Any] = read_json_or(DATA_DIR / "collect_run.json", {})
    data_js = (
        f"const VACANCIES = {json.dumps(records, ensure_ascii=False)};\n"
        f"const DUPLICATE_GROUPS_PY = {json.dumps(groups, ensure_ascii=False)};\n"
        f"const SAL_MAX = {sal_max};\n"
        f"const SAVED_MARKS = {json.dumps(marks, ensure_ascii=False)};\n"
        f"const FX_RATES = {json.dumps(fx_rates)};\n"                      # per-USD
        f"const FX_ALIAS = {json.dumps(rates.CURRENCY_ALIAS)};\n"          # RUR->RUB и т.п.
        # Единый источник Python->JS (иначе молча расходятся): подписи статусов и профиль резюме.
        f"const STATE_LABELS_PY = {json.dumps(chat.STATE_LABELS, ensure_ascii=False)};\n"
        f"const RESUME_CORE_PY = {json.dumps(RESUME_CORE)};\n"
        # Скоринг «% совпадения». Ярусы стека и множители ролей живут в Python
        # (config + resume_profile.json) и инжектятся — в JS их дублировать нельзя, иначе
        # правка профиля молча не доезжала бы до бейджа. До 14.08.2026 веса стека были
        # захардкожены в resume.js, и настроить их можно было только правкой кода.
        f"const RESUME_TIERS_PY = "
        f"{json.dumps(RESUME_STACK_TIERS, ensure_ascii=False)};\n"
        f"const RESUME_ROLE_FIT_PY = "
        f"{json.dumps(RESUME_ROLE_FIT, ensure_ascii=False)};\n"
        f"const RESUME_CORE_SAT_PY = {RESUME_CORE_SATURATION};\n"
        # Язык — ПЕРВАЯ проверка скоринга. LANG_KEYS едет из конфига (что вообще считается
        # языком), RESUME_LANGS выводится из ядра профиля (какие из них мои).
        f"const LANG_KEYS_PY = {json.dumps(sorted(LANG_KEYS), ensure_ascii=False)};\n"
        f"const RESUME_LANGS_PY = {json.dumps(RESUME_LANGS, ensure_ascii=False)};\n"
        f"const RESUME_LANG_FIT_PY = "
        f"{json.dumps(RESUME_LANG_FIT, ensure_ascii=False)};\n"
        f"const MARK_VALUES_PY = {json.dumps(list(MARK_VALUES))};\n"     # словарь пометок (marks.py)
        # Подписи кнопки «Откликнуться в фоне». До 23.09.2026 словарь жил ТОЛЬКО в JS
        # (`main.js::APPLY_LABELS`), и дрейф уже случился: сервер отдавал `taken`, метки для
        # которого в ленте не было (показывалось сырое `taken`), а `captcha` не был размечен
        # вовсе. Ключи — коды `ApplyOutcome` И `TransportStatus`; источник —
        # `apply/outcome.py::APPLY_LABELS` (полнота закрыта `test_outcome_labels.py`).
        f"const APPLY_LABELS_PY = {json.dumps(APPLY_LABELS, ensure_ascii=False)};\n"
        # Формат работы: подписи и «что считается удалёнкой» — из домена (Schedule).
        # До 08.08.2026 моста не было вовсе: model.js держал свой SCHED_LABELS, где из трёх
        # кодов совпадал ОДИН (fullDay: «Полный день» против «Офис»), плюс мёртвые shift и
        # flyInFlyOut, которых домен не производит. REMOTE_LIKE_PY закрывает вторую половину
        # того же расхождения: кнопка «Офис» пропускала flexible, а отчёты считали его
        # удалёнкой — 16 857 вакансий в двух бакетах сразу (Schedule.is_remote_like).
        f"const SCHED_LABELS_PY = "
        f"{json.dumps({s.hh_code: s.label for s in Schedule}, ensure_ascii=False)};\n"
        f"const REMOTE_LIKE_PY = {json.dumps(list(REMOTE_LIKE_CODES))};\n"
        # Формы оформления: код -> подпись из домена (Employment). Карточка везёт только
        # коды, подпись берётся отсюда — один источник на чипы, карточку и модалку.
        f"const EMP_LABELS_PY = "
        f"{json.dumps({e.code: e.label for e in Employment}, ensure_ascii=False)};\n"
        # тупиковые виды чата (chat_class.FROZEN_KINDS): бейдж, фильтр «Личные» и счётчик
        f"const CHAT_FROZEN_PY = {json.dumps(list(chat_class.FROZEN_CODES))};\n"
        # Код «интервью с ботом» — единственный фриз, красящий карточку и бейдж ЖЁЛТЫМ (уводит
        # во внешний мессенджер). Набор CHAT_FROZEN_PY отвечает лишь «тупик», а какой из кодов
        # жёлтый — отдельный факт: литерал в JS пережил бы переименование в Python молча и жёлтый
        # тон пропал бы, хотя страж набора прошёл бы (аудит 2026-09-22, §3.2).
        f"const CHAT_BOT_INTERVIEW_PY = "
        f"{json.dumps(chat_class.ChatKind.BOT_INTERVIEW.code)};\n"
        # подпись портала в карточке (config.PORTAL_SITES) — единый источник с Python
        f"const PORTAL_SITES_PY = {json.dumps(PORTAL_SITES, ensure_ascii=False)};\n"
        # Наборы состояний отклика (chat.DISCARD_STATES / INVITED_STATES). Раньше JS решал
        # сам: `isDiscard = s.startsWith('DISCARD')`, и это НЕ то же самое — Python намеренно
        # исключает `DISCARD_BY_APPLICANT` из отказов, потому что это НАШ отказ, а не
        # работодателя. Карточка красилась красным «Отказ», а воронка ту же вакансию
        # относила в «без исхода» (найдено аудитом 07.08.2026; на тот момент таких откликов
        # ещё не было — дефект латентный). `INVITED` в JS был дословной копией набора.
        f"const DISCARD_STATES_PY = {json.dumps(sorted(chat.DISCARD_STATES))};\n"
        f"const INVITED_STATES_PY = {json.dumps(sorted(chat.INVITED_STATES))};\n"
        # Шаблоны писем ЛЕНТЫ из профиля (feed_cover_templates) — строки с подстановками
        # {role}/{company}/{stack}. Пусто -> cover.js берёт свои дефолты, поведение прежнее.
        f"const FEED_COVER_TEMPLATES_PY = "
        f"{json.dumps(FEED_COVER_TEMPLATES, ensure_ascii=False)};\n"
        # Возраст среза. Едет МЕТКА сбора, а «сколько часов прошло» считает браузер от
        # Date.now(): запекать готовое число нельзя — вкладка ленты живёт открытой сутками,
        # и запечённое врало бы ровно в том сценарии, ради которого баннер и заводится
        # (сбор молча перестал доезжать до кеша, а лента выглядит свежей). Метки нет ->
        # null -> баннера нет: «не знаю возраст» не повод пугать.
        f"const COLLECTED_AT_PY = {json.dumps(collected_at())};\n"
        f"const STALE_HOURS_PY = {STALE_CACHE_HOURS};\n"
        # Отчёт последнего прогона сбора (schema 1, см. docs/operations.md). Возраст среза
        # отвечает лишь «данные старые»; отчёт отвечает «данные НЕПОЛНЫЕ»: санити-гейт мог
        # пропустить запись кеша с деградировавшим источником (переносится из прошлого
        # среза), и раньше это было видно только в logs/cron_collect.log. Нет отчёта ->
        # {} -> баннер остаётся прежним, только про возраст (поведение до 29.11.2026).
        f"const COLLECT_STATUS_PY = "
        f"{json.dumps(collect_report, ensure_ascii=False)};\n"
    )
    (DATA_DIR / "feed-data.js").write_text(data_js, encoding="utf-8")
    log.info("feed-data.js сохранён  ({:.1f} МБ)", len(data_js.encode("utf-8")) / 1e6)

    # 4. feed-desc.js — описания (92% веса), грузятся ЛЕНИВО при первом клике по карточке
    desc_js = f"window.__DESC = {json.dumps(descs, ensure_ascii=False)};\n"
    (DATA_DIR / "feed-desc.js").write_text(desc_js, encoding="utf-8")
    log.info("feed-desc.js сохранён  ({:.1f} МБ, lazy)", len(desc_js.encode("utf-8")) / 1e6)

    # 5. HTML — лёгкий каркас: фильтры (server-side) + <script src> на данные
    n_status = sum(1 for r in records if r["status"] or r["statusByAcct"])
    # чип «Формы»: живые+протухшие ПО ВЫДАЧЕ (не len(forms) — очередь содержит и выпавшие
    # из выдачи вакансии); формат совпадает с живым пересчётом refreshFormsChip (main.js)
    n_alive = sum(1 for r in records if r["needs_form"] and not r["form_dead"])
    n_dead = sum(1 for r in records if r["needs_form"] and r["form_dead"])
    html = env.get_template("feed.html.j2").render(
        cities=cities,
        countries=countries,
        country_unknown=n_country_unknown,
        feed_version=feed_version,
        langs=langs,
        roles=roles,
        nonit=nonit,
        # Чипы опыта рендерятся ИЗ EXP_LABELS (код -> подпись), а не четырьмя литералами
        # в шаблоне: подписи жили в трёх местах сразу (config -> шаблон -> resume.js), и
        # правка EXP_LABELS молча ломала и чипы, и скоринг. `value` чипа — доменный КОД,
        # фильтр сравнивает его с `exp_id` карточки.
        exps=[*EXP_LABELS.items(), EXP_UNKNOWN],
        # Чипы «Оформление» — из домена (Employment), `value` = код формы; последний чип
        # «Не указано» с пустым кодом ловит карточки с пустым `emp_ids` (EMP_UNKNOWN).
        emps=[*((e.code, e.label) for e in Employment), EMP_UNKNOWN],
        sal_max=sal_max,
        sal_step=SALARY_STEP,
        total_records=len(records),
        has_status=bool(statuses_by_acct) or bool(forms),
        n_forms=f"{n_alive}+{n_dead}⌛" if n_dead else str(n_alive),
        sources=sources,
    )
    FEED_OUT.write_text(html, encoding="utf-8")
    log.success("Feed -> {}  ({:.2f} МБ, {} вакансий, отметок: {}, статусов API: {}, форм: {})",
                FEED_OUT, len(html.encode("utf-8")) / 1e6, len(records), len(marks),
                n_status, len(forms))
