"""История изменения вакансии (IDEA.5): первое/последнее появление, дельты, исчезновение.

Зачем отдельный файл, а не ещё один ключ кеша. Кеш — это «что видно сейчас»: он
перезаписывается целиком каждый удачный сбор, а у вакансии, пропавшей из выдачи, не
остаётся вообще ничего. Ответить на вопрос «работодатель поднял вилку или это была другая
вакансия?» по нему нельзя. Здесь хранятся СОБЫТИЯ, а не снимки: на вакансию — первое и
последнее фактическое появление, последняя известная вилка и стек, и до `EVENTS_LIMIT`
последних изменений. Полного кеша в файле нет.

Что НЕ считается исчезновением. Источник, чей срез просел или упал, переносится из
прошлого кеша (`application/collect.py::run_collect`), а портал с ошибкой мог не отдать
часть выдачи. Поэтому «вакансии больше нет» выводится только по источнику, который в этом
прогоне отдал НЕПУСТОЙ срез без ошибок (`collect.py::_record_history` вычисляет список
достоверных источников). Перенесённые записи в `seen` не попадают вовсе, а записи
деградировавших источников не помечаются исчезнувшими. Пропущенный и упавший прогон
историю не трогает.

Дельты требований — это `Vacancy.techs` (распознанный стек), а не текст описания: текст
пришлось бы хранить целиком, а это ровно «полный снимок», которого модуль избегает. Если
словарь стека изменился (`parsing.DETECT_SIG`), дельты требований за этот прогон НЕ
считаются: иначе правка наших регексов выглядела бы массовым изменением требований
работодателей (тот же урок, что с кешем `_techs` в raw).

Повторная публикация без выпадения из выдачи — отдельное событие `republished`: у того же
id `Vacancy.published_at` стал СТРОГО более поздней датой. Просто появившаяся из `null`
дата событием не считается (новый источник/старая запись), как и дата, которая уехала
назад. Если вакансия в этом же срезе вернулась после исчезновения, `republished` не
пишется: повторную публикацию уже называет `back` (дельта зарплаты при этом остаётся
отдельным событием, если вилка действительно изменилась).

Формат — JSONL: первая строка заголовок (`schema/detect_sig/updated_at`), дальше по строке
на вакансию, `id` первым ключом. Так `record_run` переписывает историю ПОТОКОВО, не
разбирая файл целиком (на 165k записей это сотни МБ объектов, а ночной сбор и без того
держит кеш), а `history()` находит запись по индексу «id -> смещение». Запись идёт в
`<файл>.tmp` и завершается атомарным `os.replace`: читатель видит либо старую историю
целиком, либо новую. Повреждённый файл НЕ перезаписывается — иначе первое/последнее
появление всех вакансий молча обнулилось бы; `history()` в этом случае отвечает
`{"available": false, "error": "unreadable"}`.

Память. `record_run` держит только текущее наблюдение (`seen`) и одну запись файла
за раз, в кеш процесса ничего не кладёт. `history()` живёт в `serve`: кеширует индекс
`id -> смещение` (maxsize=1, на 165k записей десятки МБ) и читает ровно одну строку на
запрос; первый запрос после сбора строит индекс один раз.
"""
from __future__ import annotations

import datetime
import json
import os
import re
from collections.abc import Collection, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import IO, Any

from hrwork.config import DATA_DIR, log
from hrwork.domain.models import Vacancy
from hrwork.domain.parsing import DETECT_SIG
from hrwork.infrastructure.storage.filelock import file_lock

#: Версия схемы файла. Файл переживает апдейты, поэтому потребитель обязан отличать
#: «поля нет» от «поле из другой версии схемы», а не угадывать по набору ключей.
SCHEMA_VERSION = 1

#: Файл истории. Тесты подменяют ИМЕННО этот атрибут модуля, а не `DATA_DIR`:
#: `python hh.py collect` в тесте не должен писать в живой `data/`.
HISTORY_FILE = DATA_DIR / 'vacancy_history.json'

#: Сколько последних событий держим на вакансию. Старые вытесняются: история изменения —
#: для карточки, а не аудит на годы, и без потолка переопубликованная вакансия росла бы вечно.
EVENTS_LIMIT = 20

#: Сколько дней хранится запись ПОСЛЕ того, как вакансия исчезла. Считается от `gone_since`,
#: а не от `last_seen`: источник, который неделями отдаёт ошибку, не превращает свои
#: (возможно живые) вакансии в мусор и не даёт файлу расти бесконечно.
RETENTION_DAYS = 180

#: `id` — ПЕРВЫЙ ключ строки, по нему индекс находит запись без разбора JSON. Формат
#: пишет только этот модуль, поэтому инвариант проверяется на чтении, а не угадывается.
_ID_RX = re.compile(rb'^\{"id":("(?:[^"\\]|\\.)*")')


def history(vid: str) -> dict[str, Any]:
    """История одной вакансии для `GET /api/history?id=...` — всегда dict, без исключений.

    Контракт ответа:
    * файла/записи нет -> `{"available": false, "id": vid}`;
    * файл повреждён -> `{"available": false, "id": vid, "error": "unreadable"}`
      (состояние хранилища отличается от «вакансию не наблюдали»);
    * иначе — `available/id/source/first_seen/last_seen/seen_runs/present/gone_since/
      salary/techs/events` (см. `docs/collect.md`, раздел «История изменения вакансии»).

    `id` — строка как есть: id порталов с префиксом (`greenhouse_123`, `ashby_<uuid>`) и
    числовые id HH ищутся одинаково, ключ строки — всегда строка.
    """
    key = str(vid).strip()
    for _ in range(2):
        offsets = _read_index(HISTORY_FILE)
        if offsets is None:
            return {'available': False, 'id': key, 'error': 'unreadable'}
        offset = offsets.get(key)
        if offset is None:
            return {'available': False, 'id': key}
        entry = _entry_at(HISTORY_FILE, offset)
        if entry is None:
            return {'available': False, 'id': key, 'error': 'unreadable'}
        if entry.get('id') == key:
            break
        # Файл заменили МЕЖДУ построением индекса и чтением строки: смещение теперь
        # указывает на другую вакансию. Индекс устарел — пересобираем ещё раз.
        _index.cache_clear()
    else:
        log.warning('История вакансий: строка {} переехала после замены файла — индекс не '
                    'сходится.', HISTORY_FILE)
        return {'available': False, 'id': key, 'error': 'unreadable'}
    first_seen = _text(entry.get('first_seen'))
    last_seen = _text(entry.get('last_seen'))
    if first_seen is None or last_seen is None:
        return {'available': False, 'id': key}
    gone_since = _text(entry.get('gone_since'))
    return {
        'available': True,
        'id': key,
        'source': _text(entry.get('source')),
        'first_seen': first_seen,
        'last_seen': last_seen,
        'seen_runs': _opt_int(entry.get('seen_runs')) or 0,
        'present': gone_since is None,
        'gone_since': gone_since,
        'salary': _salary_out(entry.get('salary')),
        'techs': _strings(entry.get('techs')),
        'events': _events_out(entry.get('events')),
    }


def record_run(seen: Sequence[Vacancy], *, at: str,
               absent_evidence_sources: Collection[str]) -> dict[str, int] | None:
    """Дописать в историю наблюдения ОДНОГО удачного сбора.

    `seen` — вакансии, которые порталы отдали фактически в этом прогоне (до кросс-
    портального дедупа): перенесённые из прошлого кеша записи сюда не попадают и
    `last_seen` не двигают. `at` — момент среза (`CollectReport.finished_at`).
    `absent_evidence_sources` — источники, чей срез достоверен для вывода «вакансии больше
    нет»: отсутствие в остальных источниках не доказательство.

    Возвращает счётчики для лога прогона или None, если файл повреждён (он НЕ
    перезаписывается) — вызывающий в этом случае ничего не пишет.
    """
    # Два collect не должны писать в один .tmp. Если история занята, collect
    # зафиксирует пропуск в логе, не задерживая уже сохранённый срез.
    with file_lock(HISTORY_FILE.with_suffix('.json.lock'), timeout=1):
        return _record_locked(seen, at, absent_evidence_sources)


def _record_locked(seen: Sequence[Vacancy], at: str,
                   absent_evidence_sources: Collection[str]) -> dict[str, int] | None:
    stamp = _parse_stamp(at)
    if stamp is None:
        raise ValueError(f'at: ожидался ISO-таймстамп, получено {at!r}')

    try:
        source: IO[bytes] | None = HISTORY_FILE.open('rb')
    except FileNotFoundError:
        source = None
    except OSError as e:
        log.error('История вакансий не записана: {} не открывается ({}). Файл не '
                  'перезаписывается.', HISTORY_FILE, e)
        return None

    header: dict[str, Any] = {}
    if source is not None:
        header = _read_header(source) or {}
        if not header:
            source.close()
            log.error('История вакансий не записана: файл {} повреждён, он НЕ '
                      'перезаписывается. Почините его или удалите вручную — следующий '
                      'удачный сбор начнёт историю заново.', HISTORY_FILE)
            return None

    # Смена словаря стека — наша правка, а не изменение требований работодателем.
    compare_techs = header.get('detect_sig') == DETECT_SIG
    if header and not compare_techs:
        log.info('История вакансий: словарь стека изменился ({} -> {}) — дельты требований '
                 'в этом прогоне не считаются, техи обновляются.',
                 header.get('detect_sig'), DETECT_SIG)

    observed = {str(v.id): v for v in seen if v.id}
    stats = {'new': 0, 'gone': 0, 'back': 0, 'republished': 0,
             'salary': 0, 'requirements': 0, 'total': 0}
    # Своя атомарная запись, а не `jsonio.atomic_write_json`: история пишется ПОТОКОМ, а
    # собрать её в один объект/строку значило бы вернуть те самые сотни МБ, от которых ушли
    # (см. шапку модуля). Инвариант тот же: tmp рядом с файлом + `os.replace`, атомарный
    # на той же ФС, — читатель видит либо старую историю, либо новую.
    tmp = HISTORY_FILE.with_name(HISTORY_FILE.name + '.tmp')
    try:
        with tmp.open('w', encoding='utf-8', newline='\n') as target:
            target.write(_header_line(at) + '\n')
            complete = _stream_entries(
                source, target, observed, set(absent_evidence_sources), at, stamp,
                compare_techs=compare_techs, stats=stats)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        if source is not None:
            source.close()
    if not complete:                    # повреждённая строка: ERROR уже в логе, файл цел
        tmp.unlink(missing_ok=True)
        return None

    try:
        os.replace(tmp, HISTORY_FILE)
    except OSError:
        tmp.unlink(missing_ok=True)     # не оставляем мусор рядом с рабочим файлом
        raise
    _index.cache_clear()                # тот же процесс мог уже отдать истории старый индекс
    return stats


# ── перезапись истории потоком ───────────────────────────────────────────────


def _stream_entries(source: IO[bytes] | None, target: IO[str],
                    observed: dict[str, Vacancy], evidence: set[str], at: str,
                    stamp: datetime.datetime, *, compare_techs: bool,
                    stats: dict[str, int]) -> bool:
    """Прочитать старые строки по одной, обновить их и дописать новые. False — файл битый.

    `observed` — мутируемый словарь фактически собранных вакансий: запись, найденная в
    файле, забирает из него свою вакансию и обновляется; оставшиеся в конце — новые."""
    cutoff = stamp - datetime.timedelta(days=RETENTION_DAYS)
    line_no = 1                         # первая строка (заголовок) уже прочитана
    handled: set[str] = set()
    if source is not None:
        while True:
            line = source.readline()
            if not line:
                break
            line_no += 1
            try:
                entry = json.loads(line)
            except ValueError:
                entry = None
            if not isinstance(entry, dict) or not isinstance(entry.get('id'), str):
                log.error('История вакансий: строка {} файла {} не читается — файл НЕ '
                          'перезаписывается.', line_no, HISTORY_FILE)
                return False
            vid = entry.pop('id')
            if vid in handled:
                log.error('История вакансий: id {} встречается в {} дважды — файл НЕ '
                          'перезаписывается.', vid, HISTORY_FILE)
                return False
            handled.add(vid)
            vacancy = observed.pop(vid, None)
            if vacancy is not None:
                _observe(entry, vacancy, at, stamp, compare_techs=compare_techs, stats=stats)
            elif entry.get('gone_since') is None:
                source_name = entry.get('source')
                if isinstance(source_name, str) and source_name in evidence:
                    entry['gone_since'] = at
                    _append_event(entry, {'at': at, 'kind': 'gone'})
                    stats['gone'] += 1
            gone = _parse_stamp(entry.get('gone_since'))
            if gone is not None and gone < cutoff:
                continue                # запись исчезнувшей вакансии истекла
            target.write(_entry_line(vid, entry) + '\n')
            stats['total'] += 1

    for vid, vacancy in observed.items():
        target.write(_entry_line(vid, _new_entry(vacancy, at)) + '\n')
        stats['new'] += 1
        stats['total'] += 1
    return True


# ── накопление наблюдений ────────────────────────────────────────────────────


def _new_entry(vacancy: Vacancy, at: str) -> dict[str, Any]:
    """Первое фактическое появление: только поля, без которых не посчитать дельту."""
    return {
        'source': vacancy.source,
        'first_seen': at,
        'last_seen': at,
        'seen_runs': 1,
        'gone_since': None,
        'salary': _salary_view(vacancy),
        'techs': list(vacancy.techs),
        'published_at': vacancy.published_at,
        'events': [],
    }


def _observe(entry: dict[str, Any], vacancy: Vacancy, at: str,
             stamp: datetime.datetime, *, compare_techs: bool,
             stats: dict[str, int]) -> None:
    """Вакансия снова в фактическом срезе: двигаем last_seen и пишем дельты, если они есть."""
    entry['source'] = vacancy.source
    entry['last_seen'] = at
    entry['seen_runs'] = (_opt_int(entry.get('seen_runs')) or 0) + 1

    raw_gone = entry.get('gone_since')
    gone = _parse_stamp(raw_gone)
    if raw_gone is not None and gone is None:
        entry['gone_since'] = None       # битое значение в файле: считаем, что не исчезала
    if gone is not None:
        entry['gone_since'] = None
        _append_event(entry, {'at': at, 'kind': 'back',
                              'gone_days': max(0, (stamp - gone).days)})
        stats['back'] += 1
    elif 'published_at' in entry and _published_later(entry['published_at'],
                                                     vacancy.published_at):
        _append_event(entry, {'at': at, 'kind': 'republished',
                              'from': entry['published_at'],
                              'to': vacancy.published_at})
        stats['republished'] += 1
    entry['published_at'] = vacancy.published_at

    salary = _salary_view(vacancy)
    if 'salary' in entry:                # ключа нет только в повреждённой/чужой записи
        previous = _salary_out(entry['salary'])
        if previous != salary:
            _append_event(entry, {'at': at, 'kind': 'salary', 'from': previous, 'to': salary})
            stats['salary'] += 1
    entry['salary'] = salary

    techs = list(vacancy.techs)
    previous_techs = entry.get('techs')
    if compare_techs and isinstance(previous_techs, list):
        before = set(_strings(previous_techs))
        after = set(techs)
        added = sorted(after - before)
        removed = sorted(before - after)
        if added or removed:
            _append_event(entry, {'at': at, 'kind': 'requirements',
                                  'added': added, 'removed': removed})
            stats['requirements'] += 1
    entry['techs'] = techs


def _append_event(entry: dict[str, Any], event: dict[str, Any]) -> None:
    """Дописать событие, вытеснив самые старые за пределами `EVENTS_LIMIT`."""
    raw = entry.get('events')
    events = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    events.append(event)
    entry['events'] = events[-EVENTS_LIMIT:]


# ── чтение файла ─────────────────────────────────────────────────────────────


def _header_line(at: str) -> str:
    return json.dumps(
        {'schema': SCHEMA_VERSION, 'detect_sig': DETECT_SIG, 'updated_at': at},
        ensure_ascii=False, separators=(',', ':'))


def _entry_line(vid: str, entry: Mapping[str, Any]) -> str:
    return json.dumps({'id': vid, **entry}, ensure_ascii=False, separators=(',', ':'))


def _read_header(handle: IO[bytes]) -> dict[str, Any] | None:
    """Заголовок JSONL. None — файл пуст, битый или от другой версии схемы.

    Пустой файл тоже считается повреждённым: валидная история всегда начинается заголовком,
    а молча начать заново значило бы потерять все `first_seen`."""
    line = handle.readline()
    if not line:
        return None
    try:
        header = json.loads(line)
    except ValueError:
        return None
    if not isinstance(header, dict) or header.get('schema') != SCHEMA_VERSION:
        return None
    return header


def _line_id(line: bytes) -> str | None:
    match = _ID_RX.match(line)
    if match is None:
        return None
    try:
        vid = json.loads(match.group(1))
    except ValueError:
        return None
    return vid if isinstance(vid, str) and vid else None


@lru_cache(maxsize=1)
def _index(path: str, mtime_ns: int, size: int) -> dict[str, int] | None:
    """Индекс «id -> смещение строки» на версию файла. None — файл повреждён.

    maxsize=1: кеш нужен, чтобы не сканировать файл на каждый запрос карточки, но держать
    две версии по десяткам МБ в `serve` незачем."""
    file = Path(path)
    try:
        with file.open('rb') as handle:
            if _read_header(handle) is None:
                log.warning('История вакансий: заголовок {} не читается — файл считается '
                            'повреждённым, /api/history ответит error=unreadable.', file)
                return None
            offsets: dict[str, int] = {}
            while True:
                offset = handle.tell()
                line = handle.readline()
                if not line:
                    break
                vid = _line_id(line)
                if vid is None or vid in offsets:
                    log.warning('История вакансий: неверный или повторный ID в {} — файл '
                                'считается повреждённым.', file)
                    return None
                offsets[vid] = offset
    except OSError as e:
        log.warning('История вакансий не читается ({}): {}', file, e)
        return None
    return offsets


def _read_index(path: Path) -> dict[str, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return {}                        # файла ещё нет: наблюдений нет, это не поломка
    except OSError as exc:
        log.warning('История вакансий недоступна: {}', exc)
        return None
    return _index(str(path), st.st_mtime_ns, st.st_size)


def _entry_at(path: Path, offset: int) -> dict[str, Any] | None:
    try:
        with path.open('rb') as handle:
            handle.seek(offset)
            line = handle.readline()
    except OSError as e:
        log.warning('История вакансий не читается ({}): {}', path, e)
        return None
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    return entry if isinstance(entry, dict) else None


# ── примитивы схемы ──────────────────────────────────────────────────────────


def _salary_view(vacancy: Vacancy) -> dict[str, Any] | None:
    salary = vacancy.salary
    if salary is None:
        return None
    return {'from': salary.frm, 'to': salary.to, 'currency': salary.currency or ''}


def _salary_out(raw: Any) -> dict[str, Any] | None:
    """Вилка из файла — только известные поля; кривая запись -> None, а не мусор в API."""
    if not isinstance(raw, dict):
        return None
    frm = _opt_int(raw.get('from'))
    to = _opt_int(raw.get('to'))
    if raw.get('from') is not None and frm is None:
        return None
    if raw.get('to') is not None and to is None:
        return None
    if frm is None and to is None:
        return None
    currency = raw.get('currency')
    return {'from': frm, 'to': to, 'currency': currency if isinstance(currency, str) else ''}


def _events_out(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        at = _text(item.get('at'))
        kind = item.get('kind')
        if at is None or not isinstance(kind, str):
            continue
        if kind == 'salary':
            out.append({'at': at, 'kind': 'salary',
                        'from': _salary_out(item.get('from')),
                        'to': _salary_out(item.get('to'))})
        elif kind == 'requirements':
            added = _strings(item.get('added'))
            removed = _strings(item.get('removed'))
            if added or removed:
                out.append({'at': at, 'kind': 'requirements',
                            'added': added, 'removed': removed})
        elif kind == 'republished':
            previous = _text(item.get('from'))
            current = _text(item.get('to'))
            if previous is not None and current is not None:
                out.append({'at': at, 'kind': 'republished',
                            'from': previous, 'to': current})
        elif kind == 'gone':
            out.append({'at': at, 'kind': 'gone'})
        elif kind == 'back':
            days = _opt_int(item.get('gone_days'))
            if days is not None and days >= 0:
                out.append({'at': at, 'kind': 'back', 'gone_days': days})
    return out


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _published_later(previous: Any, current: Any) -> bool:
    """Дата публикации стала СТРОГО позже. Появление из `null` и откат назад — не событие."""
    before = _parse_stamp(previous)
    after = _parse_stamp(current)
    return before is not None and after is not None and after > before


def _parse_stamp(value: Any) -> datetime.datetime | None:
    """ISO-строка -> момент с часовым поясом (naive считаем UTC). Кривое -> None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=datetime.timezone.utc)
