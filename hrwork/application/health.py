"""Center of source health: bounded collect history, real description coverage,
last successful run, profiles and sync state - exposed as a safe whitelist.

`GET /api/health` stays unchanged (`presentation/server.py::_health_payload`). This module
feeds `GET /api/health/history`: it combines the latest report, the bounded history in
`data/collect_history.json` (owned by `storage/run_status.py`) and profile pulse
from `crm.accounts`. Only whitelisted fields are returned: the files under `data/` may
contain more sensitive values than a browser endpoint must expose.
"""
from __future__ import annotations

import datetime
import re
import time
from collections.abc import Mapping
from typing import Any

from hrwork.application.apply import crm
from hrwork.infrastructure.storage import files, run_status

SCHEMA_VERSION = 1
_MAX_TEXT = 400
_MAX_NAME = 80
_MAX_SOURCES = 200
_MAX_PROFILES = 200
_CTRL_RX = re.compile(r'[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')


def _text(raw: Any, limit: int = _MAX_TEXT) -> str | None:
    if not isinstance(raw, str):
        return None
    return _CTRL_RX.sub(' ', raw).strip()[:limit]


def _count(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


def _number(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _flag(raw: Any) -> bool | None:
    return raw if isinstance(raw, bool) else None


def _ratio(described: int | None, total: int | None) -> float | None:
    if described is None or total is None or total <= 0:
        return None
    return round(described / total, 4)


def _sanitize_description(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    total = _count(raw.get('total'))
    described = _count(raw.get('described'))
    if total is None or described is None or described > total:
        return None
    by_source: dict[str, dict[str, int]] = {}
    raw_by = raw.get('by_source')
    if isinstance(raw_by, Mapping):
        for index, (name, rec) in enumerate(raw_by.items()):
            if index >= _MAX_SOURCES:
                break
            if not isinstance(name, str) or not isinstance(rec, Mapping):
                continue
            clean_name = _text(name, _MAX_NAME)
            src_total = _count(rec.get('total'))
            src_described = _count(rec.get('described'))
            if (not clean_name or src_total is None or src_described is None
                    or src_described > src_total):
                continue
            by_source[clean_name] = {'total': src_total, 'described': src_described}
    return {'total': total, 'described': described, 'by_source': by_source}


def _description_view(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return {'available': False, 'total': None, 'described': None, 'ratio': None,
                'by_source': {}}
    by_source: dict[str, dict[str, Any]] = {}
    raw_by = raw.get('by_source')
    if isinstance(raw_by, Mapping):
        for name, rec in raw_by.items():
            if not isinstance(name, str) or not isinstance(rec, Mapping):
                continue
            total = _count(rec.get('total'))
            described = _count(rec.get('described'))
            if total is None or described is None:
                continue
            by_source[name] = {'total': total, 'described': described,
                               'ratio': _ratio(described, total)}
    total = _count(raw.get('total'))
    described = _count(raw.get('described'))
    return {'available': True, 'total': total, 'described': described,
            'ratio': _ratio(described, total), 'by_source': by_source}


def _sanitize_sources(raw: Any,
                      description: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, Mapping):
        return out
    by_source: Mapping[str, Any] = {}
    if description is not None and isinstance(description.get('by_source'), Mapping):
        by_source = description['by_source']
    for index, (name, rec) in enumerate(raw.items()):
        if index >= _MAX_SOURCES:
            break
        if not isinstance(name, str) or not isinstance(rec, Mapping):
            continue
        clean_name = _text(name, _MAX_NAME)
        if not clean_name:
            continue
        described: int | None = None
        ratio: float | None = None
        desc_rec = by_source.get(clean_name) if by_source else None
        if isinstance(desc_rec, Mapping):
            d_total = _count(desc_rec.get('total'))
            d_described = _count(desc_rec.get('described'))
            if d_total is not None and d_described is not None:
                described = d_described
                ratio = _ratio(d_described, d_total)
        out[clean_name] = {
            'status': _text(rec.get('status'), _MAX_NAME),
            'fresh': _count(rec.get('fresh')),
            'prior': _count(rec.get('prior')),
            'carried': _count(rec.get('carried')),
            'total': _count(rec.get('total')),
            'enriched': _count(rec.get('enriched')),
            'duration_s': _number(rec.get('duration_s')),
            'error': _text(rec.get('error')),
            'described': described,
            'description_ratio': ratio,
        }
    return out


def _last_error(sources: Mapping[str, Mapping[str, Any]]) -> str | None:
    last: str | None = None
    for rec in sources.values():
        err = rec.get('error')
        if isinstance(err, str) and err:
            last = err
    return last


def _degraded_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        name = _text(item, _MAX_NAME)
        if name:
            out.append(name)
    return out


def _current_report(report: Mapping[str, Any],
                    description: Mapping[str, Any] | None) -> dict[str, Any]:
    sources = _sanitize_sources(report.get('sources'), description)
    raw_before = report.get('cache_before')
    before: Mapping[str, Any] = raw_before if isinstance(raw_before, Mapping) else {}
    return {
        'status': _text(report.get('status'), _MAX_NAME) or 'unknown',
        'started_at': _text(report.get('started_at'), 64),
        'finished_at': _text(report.get('finished_at'), 64),
        'force': _flag(report.get('force')),
        'saved': _flag(report.get('saved')),
        'total': _count(report.get('total')),
        'cache_before': {
            'collected_at': _number(before.get('collected_at')),
            'count': _count(before.get('count')),
        },
        'degraded': _degraded_list(report.get('degraded')),
        'sources': sources,
        'last_error': _last_error(sources),
    }


def _sanitize_history_entry(raw: Mapping[str, Any]
                            ) -> tuple[dict[str, Any], dict[str, Any] | None]:
    description = _sanitize_description(raw.get('description'))
    sources = _sanitize_sources(raw.get('sources'), description)
    entry: dict[str, Any] = {
        'started_at': _text(raw.get('started_at'), 64),
        'finished_at': _text(raw.get('finished_at'), 64),
        'status': _text(raw.get('status'), _MAX_NAME),
        'force': _flag(raw.get('force')),
        'saved': _flag(raw.get('saved')),
        'total': _count(raw.get('total')),
        'degraded': _degraded_list(raw.get('degraded')),
        'sources': sources,
        'description': _description_view(description),
        'last_error': _last_error(sources),
    }
    return entry, description


def _profiles(moment: datetime.datetime
              ) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    try:
        rows = crm.accounts(moment=moment)
    except Exception as e:
        message = _text(f'{type(e).__name__}: {e}', _MAX_TEXT) or 'profiles unavailable'
        return [], {'last_sync': None, 'by_account': {}}, message
    profiles: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if index >= _MAX_PROFILES:
            break
        if not isinstance(row, Mapping):
            continue
        code = _text(row.get('code'), _MAX_NAME)
        if not code:
            continue
        profiles.append({
            'code': code,
            'label': _text(row.get('label'), 120),
            'session': _text(row.get('session'), _MAX_NAME),
            'session_checked': _text(row.get('session_checked'), 64),
            'applied': _count(row.get('applied')),
            'today': _count(row.get('today')),
            'window24': _count(row.get('window24')),
            'window_cap': _count(row.get('window_cap')),
            'window_free_at': _text(row.get('window_free_at'), 64),
            'last_applied': _text(row.get('last_applied'), 64),
            'last_sync': _text(row.get('last_sync'), 64),
        })
    by_account: dict[str, str | None] = {}
    syncs: list[str] = []
    for profile in profiles:
        last_sync = profile.get('last_sync')
        by_account[profile['code']] = last_sync if isinstance(last_sync, str) else None
        if isinstance(last_sync, str) and last_sync:
            syncs.append(last_sync)
    sync = {'last_sync': max(syncs) if syncs else None, 'by_account': by_account}
    return profiles, sync, None


def health_history(*, now: float | None = None) -> dict[str, Any]:
    """Payload for `GET /api/health/history`: latest report, bounded history,
    description coverage, last success, profiles and sync — all whitelisted.

    Missing old data is normal: no report -> `status: unknown`, no history -> empty list,
    no description stats in old entries -> `description.available` false.
    """
    now_ts = float(time.time()) if now is None else float(now)
    report = run_status.load_collect_run()
    raw_history = run_status.load_collect_history()
    history_pairs: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for raw in raw_history:
        if isinstance(raw, Mapping):
            history_pairs.append(_sanitize_history_entry(raw))

    latest_entry: dict[str, Any] | None = history_pairs[-1][0] if history_pairs else None
    latest_desc: dict[str, Any] | None = history_pairs[-1][1] if history_pairs else None
    report_finished = _text(report.get('finished_at'), 64)
    current_desc: dict[str, Any] | None
    if ((latest_entry is not None
         and latest_entry.get('finished_at') == report_finished)
            or not report_finished):
        current_desc = latest_desc
    else:
        current_desc = _sanitize_description(report.get('description'))

    current = _current_report(report, current_desc)
    history = [entry for entry, _desc in reversed(history_pairs)]

    def last_run(*, require_ok: bool) -> dict[str, Any]:
        def matches(item: Mapping[str, Any]) -> bool:
            if item.get('saved') is not True or not item.get('finished_at'):
                return False
            return not require_ok or item.get('status') == 'ok'

        for item in [current, *(entry for entry, _desc in reversed(history_pairs))]:
            if matches(item):
                return {'finished_at': item['finished_at'], 'status': item['status']}
        return {'finished_at': None, 'status': None}

    # "Успешный" — только ok + saved: degraded сохранил срез, но источники деградировали.
    # Последний сохранённый срез называется отдельно, чтобы UI не выдавал degraded за успех.
    last_success = last_run(require_ok=True)
    last_saved = last_run(require_ok=False)

    collected = files.collected_at()
    cache_age = round((now_ts - collected) / 3600, 1) if collected is not None else None

    moment = datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc)
    profiles, sync, profiles_error = _profiles(moment)
    generated_at = moment.isoformat(timespec='seconds')
    return {
        'schema': SCHEMA_VERSION,
        'generated_at': generated_at,
        'status': current['status'],
        'collected_at': collected,
        'cache_age_hours': cache_age,
        'last_success': last_success,
        'last_saved': last_saved,
        'current': current,
        'description': _description_view(current_desc),
        'history': history,
        'profiles': profiles,
        'sync': sync,
        'profiles_error': profiles_error,
    }
