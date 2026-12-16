"""Отчёт последнего прогона сбора — `data/collect_run.json` (+ история прогонов).

Зачем отдельный файл, а не строка в логе. Сбор умеет отказывать (кеш свежий, ни один
источник не ответил, источник просел) — и до 29.11.2026 об этом знал только лог: лента,
дашборд и человек видели замороженный кеш без объяснения причины. Отчёт переживает
перезапуски и читается presentation-слоем как единственный ответ на «что случилось
с последним сбором».

Контракт схемы (`SCHEMA_VERSION`) — в `hrwork/application/collect.py::CollectReport.to_dict`;
этот модуль владеет только путём файла и атомарной записью/мягким чтением.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hrwork.config import DATA_DIR, log

from .jsonio import atomic_write_json, read_json_or

#: Версия схемы отчёта. Файл на диске переживает апдейты, поэтому потребитель обязан
#: отличать «поле есть» от «поле из другой версии схемы», а не угадывать по наличию ключей.
SCHEMA_VERSION = 1

COLLECT_RUN_FILE = DATA_DIR / 'collect_run.json'

#: История прогонов — отдельный файл рядом с отчётом: `collect_run.json` остаётся ровно
#: последним прогоном (schema 1), а история ограничена и переживает перезапуски. Путь
#: выводится из `COLLECT_RUN_FILE`, поэтому тесты, подменяющие отчёт во временный каталог,
#: не пишут в личный `data/`.
HISTORY_FILE_NAME = 'collect_history.json'
HISTORY_SCHEMA_VERSION = 1
HISTORY_LIMIT = 50
_MAX_TEXT = 400
_MAX_NAME = 80
_CTRL_RX = re.compile(r'[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')


def history_path() -> Path:
    """Файл ограниченной истории — рядом с отчётом (см. `HISTORY_FILE_NAME`)."""
    return COLLECT_RUN_FILE.with_name(HISTORY_FILE_NAME)


def _clean_text(raw: Any, limit: int) -> str | None:
    """Строка из JSON-отчёта -> одна строка без управляющих символов и не длиннее limit.

    История пишется на диск и читается новым API; ограничение длины не даёт одной ошибке
    портала раздуть файл, а очистка управляющих символов сохраняет целостность одной записи."""
    if not isinstance(raw, str):
        return None
    return _CTRL_RX.sub(' ', raw).strip()[:limit]


def _opt_int(rec: Mapping[str, Any], key: str) -> int | None:
    val = rec.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _opt_num(rec: Mapping[str, Any], key: str) -> float | None:
    val = rec.get(key)
    return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None


def _history_sources(raw: Any) -> dict[str, dict[str, Any]]:
    """Белый список полей источника для истории (та же схема, что у `collect_run.json`)."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for name, rec in raw.items():
        if not isinstance(name, str) or not isinstance(rec, Mapping):
            continue
        clean_name = _clean_text(name, _MAX_NAME)
        if not clean_name:
            continue

        out[clean_name] = {
            'status': _clean_text(rec.get('status'), _MAX_NAME),
            'fresh': _opt_int(rec, 'fresh'),
            'prior': _opt_int(rec, 'prior'),
            'carried': _opt_int(rec, 'carried'),
            'total': _opt_int(rec, 'total'),
            'enriched': _opt_int(rec, 'enriched'),
            'duration_s': _opt_num(rec, 'duration_s'),
            'error': _clean_text(rec.get('error'), _MAX_TEXT),
        }
    return out


def _history_description(raw: Any) -> dict[str, Any] | None:
    """Белый список полноты описаний: реальные счётчики, а не флаг `_enriched`."""
    if not isinstance(raw, Mapping):
        return None

    def count(value: Any) -> int | None:
        return (value if isinstance(value, int) and not isinstance(value, bool) and value >= 0
                else None)

    total = count(raw.get('total'))
    described = count(raw.get('described'))
    if total is None or described is None or described > total:
        return None
    by_source: dict[str, dict[str, int]] = {}
    raw_by = raw.get('by_source')
    if isinstance(raw_by, Mapping):
        for name, rec in raw_by.items():
            if not isinstance(name, str) or not isinstance(rec, Mapping):
                continue
            clean_name = _clean_text(name, _MAX_NAME)
            src_total = count(rec.get('total'))
            src_described = count(rec.get('described'))
            if (not clean_name or src_total is None or src_described is None
                    or src_described > src_total):
                continue
            by_source[clean_name] = {'total': src_total, 'described': src_described}
    return {'total': total, 'described': described, 'by_source': by_source}


def _history_entry(report: Mapping[str, Any],
                   description: Mapping[str, Any] | None) -> dict[str, Any]:
    """Компактный снимок прогона для истории — только поля из белого списка."""
    def opt_bool(key: str) -> bool | None:
        val = report.get(key)
        return val if isinstance(val, bool) else None

    raw_total = report.get('total')
    total = raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) else None
    raw_degraded = report.get('degraded')
    degraded: list[str] = []
    if isinstance(raw_degraded, list):
        for item in raw_degraded:
            clean_item = _clean_text(item, _MAX_NAME)
            if clean_item:
                degraded.append(clean_item)
    entry: dict[str, Any] = {
        'started_at': _clean_text(report.get('started_at'), _MAX_NAME * 4),
        'finished_at': _clean_text(report.get('finished_at'), _MAX_NAME * 4),
        'status': _clean_text(report.get('status'), _MAX_NAME),
        'force': opt_bool('force'),
        'saved': opt_bool('saved'),
        'total': total,
        'degraded': degraded,
        'sources': _history_sources(report.get('sources')),
    }
    clean_description = _history_description(description)
    if clean_description is not None:
        entry['description'] = clean_description
    return entry


def _append_history(entry: dict[str, Any]) -> None:
    """Дописать снимок в ограниченную историю; старые записи вытесняются с начала."""
    data: Any = read_json_or(history_path(), {})
    runs: list[Any] = []
    if isinstance(data, dict) and isinstance(data.get('runs'), list):
        runs = list(data['runs'])
    elif isinstance(data, list):          # совместимость с голым списком, если кто-то положил
        runs = list(data)
    runs.append(entry)
    bounded = [item for item in runs if isinstance(item, dict)][-HISTORY_LIMIT:]
    atomic_write_json(history_path(), {'schema': HISTORY_SCHEMA_VERSION, 'runs': bounded},
                      indent=2)


def save_collect_run(report: dict[str, Any], *,
                     description: Mapping[str, Any] | None = None) -> None:
    """Атомарно записать отчёт прогона (схема — `CollectReport.to_dict`).

    Атомарность обязательна: отчёт читают лента и дашборд ПАРАЛЛЕЛЬНО со сбором, и
    полузаписанный JSON означал бы «неизвестный статус» вместо прошлого честного.

    `description` — счётчики реальной полноты описаний из сохранённых записей (см.
    `collect.py::description_stats`); в отчёт schema 1 они не попадают, только в историю.
    Ошибка записи истории не должна отменять уже сохранённый отчёт сбора: деградируем
    (WARNING) и оставляем отчёт как есть."""
    atomic_write_json(COLLECT_RUN_FILE, report, indent=2)
    try:
        _append_history(_history_entry(report, description))
    except Exception as e:               # история — наблюдать, а не ронять сбор из-за неё
        log.warning('История прогонов не записана ({}): {}', history_path(), e)


def load_collect_run() -> dict[str, Any]:
    """Отчёт прошлого прогона или `{}` (файла нет / битый / не объект) — мягкий контракт.

    Вызывающий — гейт сбора (`collect.py::_prior_by_source`): отсутствие отчёта означает
    только «базы сравнения отсюда нет», и гейт уходит на фолбэк
    `cache_meta.json::pre_dedup_by_source`. Падать нельзя: файл мог быть написан прошлой
    версией или поправлен руками — это не повод отменять сбор."""
    data: Any = read_json_or(COLLECT_RUN_FILE, {})
    return data if isinstance(data, dict) else {}


def load_collect_history() -> list[dict[str, Any]]:
    """Прогоны из ограниченной истории в хронологическом порядке (старые -> новые).

    Мягкий контракт: файла нет / битый / чужой формат -> `[]`; не-словари отбрасываются.
    Хвост обрезается до `HISTORY_LIMIT`, даже если файл поправлен руками."""
    data: Any = read_json_or(history_path(), {})
    raw_runs: Any = data.get('runs') if isinstance(data, dict) else data
    if not isinstance(raw_runs, list):
        return []
    runs = [item for item in raw_runs if isinstance(item, dict)]
    return runs[-HISTORY_LIMIT:]
