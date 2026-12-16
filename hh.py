#!/usr/bin/env python3
"""
HH.ru Job Market Analyzer — рынок труда для программистов.

Режимы запуска:
  python hh.py collect [--force]  — собрать вакансии (data/vacancies_raw.json)
  python hh.py analyze            — отчёты по сохранённым данным (консоль + CSV)
  python hh.py dashboard          — интерактивный HTML-дашборд (data/dashboard.html)
  python hh.py feed               — HTML-лента вакансий (data/feed.html)
  python hh.py serve [--port N]   — локальный сервер ленты + автосейв отметок
  python hh.py autoclick [--login] [--bump-only|--apply-only]
                         [--apply-limit N] [--daily-cap N] [--headed]
                                  — Playwright: поднять резюме + автоотклики
  python hh.py chat [--send] [--reply-limit N]
                                  — шаблонные ответы бот-рекрутерам (без --send: dry-run)
  python hh.py [all] [--force]    — collect + analyze
"""
import argparse
import asyncio
from enum import Enum
from typing import Any

from hrwork.application.collect import RUN_DEGRADED, RUN_FAILED, run_collect
from hrwork.config import (
    ACCOUNT,
    HH_DAILY_APPLY_CAP,
    RAW_FILE,
    SERVE_PORT,
    log,
)
from hrwork.domain.account import HhAccount
from hrwork.infrastructure.net.proxy import load_proxies
from hrwork.infrastructure.sources.hh import HHHtmlClient
from hrwork.infrastructure.storage import VacancyRecord, vacancy_repository
from hrwork.presentation.views.reporter import run_reports


async def collect(force: bool = False) -> list[VacancyRecord]:
    """Собрать вакансии и вернуть сохранённый (или прошлый) срез.

    Тонкая обёртка: оркестрация, мягкий санити-гейт и отчёт прогона —
    `hrwork/application/collect.py::run_collect`. Возврат списка сохранён ради CLI
    (`_do_collect`, `_do_all`) и существующих вызывающих."""
    report = await run_collect(force)
    return report.records


async def enrich(only_empty: bool = False) -> None:
    """Дозагрузить карточки (описание + HTML) поверх собранного vacancies_raw.json.

    only_empty=True — добирать лишь вакансии без описания; иначе обновить все
    (нужно, чтобы получить HTML-форматирование для уже собранных).
    """
    repo = vacancy_repository()
    records = repo.load()
    if not records:
        log.warning('Кеш пуст — дозагружать нечего. Сначала: python hh.py collect --force')
        return
    # Клиент HH тянет карточки /vacancy/<id> и пересобирает по их тексту стек/роль.
    # Чужим источникам это не принадлежит: getmatch/hirify уже посчитали свои поля по
    # собственному сниппету, и карточка HH (или совпавший id) не вправе их менять (P1.4).
    hh_records = [r for r in records if r.vacancy.source == 'hh']
    if not hh_records:
        log.info('В кеше нет записей hh — дозагружать нечего.')
        return
    log.info('Дозагрузка карточек HH: {} из {} вакансий кеша', len(hh_records), len(records))

    proxy_rotator = load_proxies()
    proxies = proxy_rotator.next_batch(proxy_rotator.size) if proxy_rotator.enabled else []
    if proxies:
        log.info('Прокси: {} (ротация)', proxy_rotator.size)

    client = HHHtmlClient(proxies=proxies)
    await client.run_enrich(hh_records, skip_filled=only_empty)

    repo.save(records)      # состав источников не менялся -> save_meta переносит базу гейта
    have = sum(1 for r in records if r.description_html)
    log.success('Описаний: {} из {} ({}%). Сохранено: {}',
                have, len(records), have * 100 // len(records), RAW_FILE)


def analyze(records: list[Any] | None = None) -> None:
    if records is None:
        log.info('Загрузка {}...', RAW_FILE)
        records = vacancy_repository().load()

    log.info('Обработка {} вакансий...', len(records))
    vacs = [r.vacancy for r in records]
    if not vacs:
        log.warning('Нет вакансий для анализа. Сначала: python hh.py collect --force')
        return
    with_sal = sum(1 for v in vacs if v.salary)
    log.info('С зарплатой: {} ({}%)', with_sal, with_sal * 100 // len(vacs))
    run_reports(vacs)


class Mode(Enum):
    """Режим запуска CLI вместо «голых строк»: argparse парсит ввод сразу в Mode
    (type=Mode), а диспетчеризация — по таблице _HANDLERS, без цепочки if/elif."""
    ALL = 'all'
    COLLECT = 'collect'
    ANALYZE = 'analyze'
    ENRICH = 'enrich'
    DASHBOARD = 'dashboard'
    FEED = 'feed'
    SERVE = 'serve'
    AUTOCLICK = 'autoclick'
    CHAT = 'chat'
    FORMS = 'forms'
    HHAPI = 'hhapi'

    def __str__(self) -> str:        # argparse печатает значение (all/collect/…), а не «Mode.ALL»
        return self.value

    def run(self, args: argparse.Namespace) -> None:
        if (error := account_mode_error(self, ACCOUNT)) is not None:
            raise SystemExit(error)
        _HANDLERS[self](args)


def incompatible_args_error(args: argparse.Namespace) -> str | None:
    """Флаг чужого режима или неположительный лимит — отказ ДО запуска обработчика.

    argparse принимает все флаги для всех режимов, а лишний флаг молча игнорируется: так
    `autoclick --dry` запускал реальный отклик, `--limit`/`--only` (forms/chat) не
    ограничивали ничего, а `--apply-limit 0` означал «лимит по умолчанию» — то есть
    необратимые действия вместо превью/нуля. Проверка стоит в `main` до `Mode.run`:
    браузер не стартует, сеть и профиль не трогаются."""
    if args.mode is not Mode.AUTOCLICK:
        if args.dry_pool or args.apply_limit is not None:
            return "--dry-pool и --apply-limit допустимы только для autoclick"
        if args.dry and args.mode is not Mode.FORMS:
            return "--dry допустим только для forms"
        return None
    if args.write_eligible and not args.dry_pool:
        return "--write-eligible требует --dry-pool"
    if args.dry:
        return ("autoclick: --dry относится к режиму forms; для просмотра пула без отправок "
                "используйте --dry-pool")
    if args.limit is not None:
        return ("autoclick: --limit относится к режиму forms; лимит откликов задаётся "
                "--apply-limit")
    if args.only is not None:
        return ("autoclick: --only относится к режимам chat/forms; отклики ограничиваются "
                "пулом, а не id")
    if args.apply_limit is not None and args.apply_limit <= 0:
        return (f"autoclick: --apply-limit должен быть больше нуля (получено {args.apply_limit}); "
                "отсутствие флага — лимит по умолчанию, явный 0 — ошибка")
    return None


def account_mode_error(mode: Mode, account: HhAccount) -> str | None:
    """Почему режим недоступен аккаунту, либо None (RFC-004).

    Не-основному аккаунту открыт только `autoclick` (вход, синк, отклики, поднятие, --dry-pool).
    Остальное общее или принадлежит основному: сбор и лента пишут общий кеш, а `cache_valid`
    сверяет его с `search_queries`/`cities` ПРОФИЛЯ — сбор от второго профиля пересобрал бы
    кеш под него; сервер отдаёт журналы всех аккаунтов; чаты и анкеты второму не нужны
    и отвечали бы фактами из резюме основного."""
    if account.is_main or mode is Mode.AUTOCLICK:
        return None
    return (f"Аккаунт {account.code}: режим {mode} только для основного аккаунта (RFC-004) — "
            f"сними HR_ACCOUNT")


def _do_collect(args: argparse.Namespace) -> None:
    """Собрать срез и не выдать провал за успех.

    `failed` (кеш не перезаписан) — это отказ прогона, а не «пустой, но сохранённый срез»:
    CLI обязан вернуть ненулевой код, иначе `cron_collect.bat` продолжит пересборку ленты
    и DWH из старого кеша и закончит день успешным кодом последнего шага (P1.3).
    `degraded` — срез записан, но неполный; это наблюдаемое предупреждение, не отказ."""
    report = asyncio.run(run_collect(args.force))
    if report.status == RUN_FAILED:
        log.error('Сбор не сохранён (status=failed, saved=False): кеш остался прошлым. '
                  'Отчёты ниже будут построены из СТАРОГО среза.')
        raise SystemExit(1)
    if report.status == RUN_DEGRADED:
        log.warning('Сбор сохранён неполным (status=degraded): источники {}. '
                    'Отчёты будут построены из этого среза.',
                    ', '.join(report.degraded) or 'см. лог')


def _do_enrich(args: argparse.Namespace) -> None:
    asyncio.run(enrich(only_empty=args.only_empty))


def _do_analyze(args: argparse.Namespace) -> None:
    analyze()


def _do_dashboard(args: argparse.Namespace) -> None:
    # лениво: только этот режим тянет тяжёлый рендер дашборда
    from hrwork.presentation.views.dashboard import build_dashboard
    build_dashboard()


def _do_feed(args: argparse.Namespace) -> None:
    from hrwork.presentation.views.feed import build_feed
    build_feed()


def _do_serve(args: argparse.Namespace) -> None:
    from hrwork.presentation.server import run_server
    run_server(port=args.port)


def _do_autoclick(args: argparse.Namespace) -> None:
    # первой строкой прогона: по логу крона сразу видно, от чьего имени он шёл (RFC-004)
    log.info("Аккаунт HH: {} ({})", ACCOUNT.code, ACCOUNT.label)
    # лениво: playwright — опциональная зависимость, нужен только этому режиму
    if args.dry_pool:                              # срез пула без браузера и без записи (RFC-004)
        from hrwork.application.apply import dry_pool
        dry_pool.run(write_eligible=args.write_eligible)
        return
    from hrwork.application.apply import autoclick, browser, hh_sync
    if args.login:
        browser.login()
    elif args.sync_status or args.sync_full:
        hh_sync.sync_statuses(headless=not args.headed, full=args.sync_full)
    else:
        # параметры прогона — одним VO (аудит 22.09.2026, §5): раньше девять аргументов
        # собирались в вызове, и добавление любого требовало правки и CLI, и тестов
        autoclick.run(autoclick.RunOptions(
            apply_limit=args.apply_limit, daily_cap=args.daily_cap,
            headless=not args.headed, cover_mode=args.cover,
            do_bump=not args.apply_only, do_apply=not args.bump_only,
            force_bump=args.bump_only))   # явный --bump-only обходит кулдаун-гейт


def _do_chat(args: argparse.Namespace) -> None:
    # шаблонные автоответы бот-рекрутерам; браузер не нужен (cookie-only chatik API)
    from hrwork.application.apply.chat import chat_reply
    # poll ответов бота идёт автоматически внутри run() после отправки (wait=True);
    # параметр wait оставлен для тестов и программного вызова, ручкой CLI не выведен
    chat_reply.run(send=args.send, limit=args.reply_limit, only=args.only or '',
                   include_manual=args.include_manual,
                   max_rounds=args.loop_rounds if args.loop else 1,
                   use_intent=args.intent, use_rephrase=args.rephrase)


def _do_forms(args: argparse.Namespace) -> None:
    # форм-очередь: тот же авто-путь, что inline apply (заполнить + «Откликнуться» при полноте,
    # пробелы -> лог). Браузерный путь (берёт autoclick.lock); Playwright опционален. --dry = превью.
    # --sweep — снять структуру всех анкет в кеш (forms_cache.json), пропуская уже собранные.
    from hrwork.application.apply.forms import forms
    if args.clean:                                 # вычистить очередь (мёртвые/уже-откликнутые), без браузера
        forms.clean_queue()
        return
    if args.sweep:
        forms.sweep(only=args.only or '', headless=not args.headed, refresh=args.refresh)
        return
    forms.run(dry=args.dry, only=args.only or '', headless=not args.headed,
              cover_mode=args.cover, limit=args.limit or 0)


def _do_hhapi(args: argparse.Namespace) -> None:
    # официальный API как ВТОРОЙ путь (browser остаётся): --login один раз, --probe смотрит права
    from hrwork.infrastructure.sources import hh_api
    if args.login:
        hh_api.login()
        return
    hh_api.probe()


def _do_all(args: argparse.Namespace) -> None:
    # Тот же контракт, что у `collect`: провал сбора не должен приводить к отчётам по
    # прошлому кешу под видом свежих. `_do_collect` сохраняет файл и бросает SystemExit.
    _do_collect(args)
    analyze()                                 # -> repo.load() читает свежесохранённое


_HANDLERS = {
    Mode.COLLECT:   _do_collect,
    Mode.ENRICH:    _do_enrich,
    Mode.ANALYZE:   _do_analyze,
    Mode.DASHBOARD: _do_dashboard,
    Mode.FEED:      _do_feed,
    Mode.SERVE:     _do_serve,
    Mode.AUTOCLICK: _do_autoclick,
    Mode.CHAT:      _do_chat,
    Mode.FORMS:     _do_forms,
    Mode.HHAPI:     _do_hhapi,
    Mode.ALL:       _do_all,
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('mode', nargs='?', default=Mode.ALL, type=Mode, choices=list(Mode),
                        help='режим запуска (по умолчанию all = collect + analyze)')
    parser.add_argument('--force', action='store_true', help='игнорировать кеш и пересобрать данные')
    parser.add_argument('--only-empty', action='store_true',
                        help='enrich: добирать только вакансии без описания')
    parser.add_argument('--port', type=int, default=SERVE_PORT, help='serve: порт локального сервера')
    parser.add_argument('--login', action='store_true',
                        help='autoclick: разовый вход с окном браузера (сессия сохраняется); '
                             'hhapi: разовая OAuth-авторизация своего приложения (dev.hh.ru)')
    parser.add_argument('--apply-limit', type=int, default=None,
                        help='autoclick: максимум попыток за запуск вместе с очередью (по умолчанию 10)')
    parser.add_argument('--daily-cap', type=int, default=HH_DAILY_APPLY_CAP,
                        help='autoclick: потолок откликов в СУТКИ (лимит HH ~200)')
    parser.add_argument('--cover', choices=['template', 'llm'], default='template',
                        help='autoclick: сопроводительное письмо — шаблон (по умолч.) или LLM')
    parser.add_argument('--sync-status', action='store_true',
                        help='autoclick: собрать статусы откликов (отказ/приглашение/…) -> response_status.json; '
                             'инкремент — чаты без активности 7 дней берутся из кеша')
    parser.add_argument('--sync-full', action='store_true',
                        help='autoclick: полный синк ВСЕХ чатов без кеша (долго, ~50 чатов/45с)')
    parser.add_argument('--headed', action='store_true',
                        help='autoclick: показывать окно браузера (отладка)')
    parser.add_argument('--dry-pool', action='store_true',
                        help='autoclick: показать пул кандидатов без браузера и без откликов — '
                             'ярусы, роли, топы, причины отсева, отбитые блок-листом работодатели')
    parser.add_argument('--write-eligible', action='store_true',
                        help='autoclick --dry-pool у второго аккаунта: освежить общую часть A/B '
                             '(eligible.json) по текущему кешу — шаг после сбора (RFC-004)')
    # chat: по умолчанию DRY-RUN — реальная отправка только с явным --send
    parser.add_argument('--send', action='store_true',
                        help='chat: РЕАЛЬНО отправить ответы (без флага — только показать)')
    parser.add_argument('--reply-limit', type=int, default=10,
                        help='chat: максимум ответов за запуск (по умолчанию 10)')
    parser.add_argument('--only', default=None,
                        help='chat: ответить ТОЛЬКО по этой вакансии (id) — для точечной проверки')
    parser.add_argument('--include-manual', action='store_true',
                        help='chat: слать и ответы про деньги/место — КАЖДЫЙ с подтверждением '
                             '[y/N] в терминале (без tty пропускаются)')
    parser.add_argument('--loop', action='store_true',
                        help='chat: вести диалог до конца — после ответа ждать следующий вопрос '
                             'бота и отвечать на него; тупик (нет факта/деньги/место) -> человеку')
    parser.add_argument('--loop-rounds', type=int, default=8,
                        help='chat: предохранитель от зацикливания --loop (по умолчанию 8)')
    parser.add_argument('--intent', action='store_true',
                        help='chat: маршрутизировать вопросы через LLM-классификатор намерения '
                             '(нужен INTENT_LLM=1 в .env; без него — regex как раньше)')
    parser.add_argument('--rephrase', action='store_true',
                        help='chat: переформулировать одобренный ответ под вопрос через LLM '
                             '(нужен REPHRASE_LLM=1; изменённый текст — под [y/N] в терминале, '
                             'крон/без tty шлёт источник дословно; факты не добавляются)')
    parser.add_argument('--dry', action='store_true',
                        help='forms: только показать поля/резолвинг форм-очереди, ничего не жать. '
                             'Без флага (нужен FORMS_LLM=1) — авто: полные анкеты заполняются и '
                             'отправляются «Откликнуться», пробелы -> лог (пополни form_answers)')
    parser.add_argument('--sweep', action='store_true',
                        help='forms: снять структуру ВСЕХ анкет очереди в кеш (forms_cache.json), '
                             'пропуская уже собранные; submit не жмётся. Разовый каталог вопросов/опций')
    parser.add_argument('--refresh', action='store_true',
                        help='forms --sweep: пересобрать даже уже закешированные формы (игнор кеша)')
    parser.add_argument('--clean', action='store_true',
                        help='forms: убрать из очереди мёртвые (истёкшие/без формы) и уже-откликнутые '
                             '(в архив — вакансии остаются в feed); без браузера')
    parser.add_argument('--limit', type=int, default=None,
                        help='forms: максимум попыток отправки за запуск, включая неподтверждённые')
    _mode_grp = parser.add_mutually_exclusive_group()
    _mode_grp.add_argument('--bump-only', action='store_true',
                           help='autoclick: только поднять резюме (задача раз в 4ч)')
    _mode_grp.add_argument('--apply-only', action='store_true',
                           help='autoclick: только отклики без поднятия (дневная задача)')
    return parser


def main() -> None:
    args = _build_parser().parse_args()
    if (error := incompatible_args_error(args)) is not None:
        raise SystemExit(error)
    args.mode.run(args)


if __name__ == '__main__':
    main()
