"""Ручная сверка спорных откликов (IDEA.6).

Спорный отклик — это запись в `apply_attempts.json` без подтверждения HH: клик по
«Откликнуться» мог состояться (резерв ставится ДО клика), но учёт не завершён. Такая
попытка уже могла уйти работодателю, поэтому повторный клик запрещён, а слот дня она
держит зарезервированным (`budget.py::ApplyBudget.open`). Сверка показывает человеку
профиль, вакансию со ссылкой, время резерва и основание; сам отклик она НЕ отправляет и
повтор не запускает.

Два явных решения человека по факту HH:
- `applied` — отклик на HH есть. Операция засчитывается ОДИН раз через квитанцию
  `attempts.confirm` и общий `_finish_receipt`: отметка -> отсутствующая строка журнала ->
  выравнивание квоты по сохранённой цели. Строка журнала получает `ts` ИСХОДНОГО резерва
  (вчерашний отклик не становится сегодняшним), а квота выравнивается только за местные
  ТЕКУЩИЕ сутки — как `ApplyBudget.open::same_day`. Резерв снимается только после записи.
- `not_applied` — отклика на HH нет. Снимается только резерв (слот освобождается явным
  основанием); журнал/квота/отметки не трогаются. При наличии квитанции или строки
  журнала отказ запрещён (409): подтверждение уже есть, освобождать нечего.

`ts` из строки очереди обязателен в POST: это поколение резерва. Пока человек смотрел,
старый резерв могли снять и поставить новый на ту же вакансию — действие из старой вкладки
не должно его тронуть (409 `stale`).

Совместимость с несколькими аккаунтами (RFC-004): очередь собирает резервы ВСЕХ
аккаунтов, у каждого пункта свой профиль. Мутирует только владелец данных аккаунта:
текущий аккаунт выполняется в этом процессе под `autoclick.lock`; для другого профиля
запускается отдельный процесс с `HR_ACCOUNT=<code>` (командная изоляция, без мутации
глобальных `ACCOUNT`/`ACCOUNT_DIR` сервера). В дочерний процесс уходят только
проверенные `id`, `account`, `action`, `ts` — никаких записей из браузера.

Блокировка профиля (`autoclick.lock`) — обязательное условие записи: занята чужим
прогоном -> только отказ 409, без частичных записей.
"""
import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from hrwork.application.apply import taken
from hrwork.application.apply.outcome import ApplyChannel, ApplyOutcome
from hrwork.application.apply.runtime import attempts, lock, quota
from hrwork.application.apply.runtime.store import store
from hrwork.config import ACCOUNT, BASE_DIR, log
from hrwork.domain.account import ACCOUNT_META_FILE, MAIN_CODE
from hrwork.infrastructure.storage import followup, read_json_or
from hrwork.infrastructure.storage.followup import JournalRow

HH_VACANCY_ID_RX = re.compile(r"^\d{1,20}$")
REASON_INTERRUPTED = "interrupted_commit"
REASON_INTERRUPTED_LABEL = "Клик подтверждён, локальная запись прервана — завершите сверку"
ACCOUNT_COMMAND_TIMEOUT_S = 30.0
_MAX_VID = 200
_MAX_TS = 80
_ACTIONS = frozenset({"applied", "not_applied"})
_ALLOWED_PAYLOAD_KEYS = frozenset({"id", "account", "action", "ts"})


class _StateError(Exception):
    """Файл резервов/квитанция не читается: писать вслепую нельзя."""


def _today() -> datetime.date:
    """Локальные сутки машины — та же зона, что у квоты и бюджета (`quota.local_date`)."""
    return quota.local_date(datetime.datetime.now(datetime.timezone.utc))


def _hh_url(vid: str) -> str:
    """Каноническая ссылка HH только из проверенного id (не из чужого поля url)."""
    return f"https://hh.ru/vacancy/{vid}" if HH_VACANCY_ID_RX.match(vid) else ""


def _profile_label(code: str, folder: Path) -> str:
    if code == MAIN_CODE:
        return "основной"
    meta = read_json_or(folder / ACCOUNT_META_FILE, {})
    return str(meta.get("label") or code) if isinstance(meta, dict) else code


def _merge_meta(index: dict[str, dict[str, str]], vid: str, rec: Any) -> None:
    if not vid or not isinstance(rec, dict):
        return
    slot = index.setdefault(vid, {"name": "", "employer": ""})
    for key in ("name", "employer"):
        value = rec.get(key)
        if not slot[key] and isinstance(value, str) and value.strip():
            slot[key] = value.strip()


def _account_meta(folder: Path, entries: dict[str, dict[str, Any]],
                  form_cache: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Подписи только для спорных id этого профиля. Их по определению нет в его журнале."""
    index: dict[str, dict[str, str]] = {}
    for vid, entry in entries.items():
        _merge_meta(index, vid, entry.get("receipt"))
    for rec in followup.load_pending(folder / followup.PENDING_FILE.name):
        if isinstance(rec, dict) and (vid := str(rec.get("id") or "")) in entries:
            _merge_meta(index, vid, rec)
    forms = read_json_or(folder / followup.FORM_VACANCIES_FILE.name, {})
    for vid in entries:
        _merge_meta(index, vid, forms.get(vid))
        _merge_meta(index, vid, form_cache.get(vid))
    return index


def _reservations(path: Path) -> dict[str, dict[str, Any]]:
    rows = attempts.recoveries(path)
    if not isinstance(rows, dict) or any(
        not isinstance(item, dict) or quota.journal_ts(_reservation_ts(item)) is None
        for item in rows.values()
    ):
        raise _StateError("повреждены данные резерва")
    return rows


def _reservation_ts(item: dict[str, Any]) -> str:
    """Момент резерва: он же ключ поколения попытки (старая вкладка не тронет новый резерв)."""
    ts = str(item.get("ts") or "")
    if ts:
        return ts
    receipt = item.get("receipt")
    return str(receipt.get("ts") or "") if isinstance(receipt, dict) else ""


def _reason(item: dict[str, Any]) -> tuple[str, str]:
    if "receipt" in item:
        return REASON_INTERRUPTED, REASON_INTERRUPTED_LABEL
    return ApplyOutcome.UNCONFIRMED.code, "Подтверждения от HH нет. Отклик мог уйти."


def _sort_moment(raw: str) -> datetime.datetime:
    parsed = quota.journal_ts(raw)
    return parsed if parsed is not None else datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)


def review_queue() -> dict[str, Any]:
    """`GET /api/review` — спорные отклики всех профилей, только чтение.

    Пункт — резерв из `apply_attempts.json`, которого нет в журнале откликов этого
    аккаунта. Уже дожурналированная вакансия спорной не является (резерв просто ещё не
    снят следующим `ApplyBudget.open`). Ничего не мутирует и блокировку не берёт.
    """
    dirs = taken.account_dirs()
    form_cache = None
    today = _today()
    items: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for code, folder in dirs.items():
        try:
            reservations = _reservations(folder / attempts.ATTEMPTS_FILE.name)
            if not reservations:
                continue
            for rec in followup.load_applied_log(folder / followup.APPLIED_LOG_FILE.name):
                reservations.pop(str(rec.get("id")), None)
            if not reservations:
                continue
            if form_cache is None:
                form_cache = store.form_cache()
            metadata = _account_meta(folder, reservations, form_cache)
        except (OSError, ValueError, _StateError) as exc:
            log.warning("Сверка: {} — резервы не читаются: {}", code, exc)
            errors.append({"account": code, "error": "резерв не читается"})
            continue
        label = _profile_label(code, folder)
        for vid, entry in reservations.items():
            ts = _reservation_ts(entry)
            meta = metadata.get(vid, {})
            reason, reason_label = _reason(entry)
            moment = quota.journal_ts(ts)
            reserved_today = moment is not None and quota.local_date(moment) == today
            items.append({
                "id": vid,
                "account": code,
                "profile": {"code": code, "label": label},
                "name": meta.get("name", ""),
                "employer": meta.get("employer", ""),
                "url": _hh_url(vid),
                "ts": ts,
                "reason": reason,
                "reason_label": reason_label,
                "has_receipt": "receipt" in entry,
                "can_release": "receipt" not in entry,
                "reserved_today": reserved_today,
            })
    items.sort(key=lambda item: (_sort_moment(str(item["ts"])), str(item["account"]),
                                 str(item["id"])), reverse=True)
    return {"items": items, "count": len(items),
            "reserved_today": sum(1 for item in items if item["reserved_today"]),
            "errors": errors}


def _err(code: int, error: str, message: str) -> tuple[int, dict[str, Any]]:
    return code, {"ok": False, "error": error, "message": message}


def _ok(clean: dict[str, str], *, changed: bool, already_applied: bool) -> tuple[int, dict[str, Any]]:
    return 200, {"ok": True, "account": clean["account"], "id": clean["id"],
                 "action": clean["action"], "changed": changed,
                 "already_applied": already_applied}


def _validate(payload: Any) -> tuple[dict[str, str] | None, tuple[int, dict[str, Any]] | None]:
    if not isinstance(payload, dict):
        return None, _err(400, "bad_payload", "Ожидался JSON-объект")
    if set(payload) - _ALLOWED_PAYLOAD_KEYS:
        return None, _err(400, "bad_payload", "Лишние поля в запросе сверки")
    vid = str(payload.get("id") or "").strip()
    account = str(payload.get("account") or "").strip()
    action = str(payload.get("action") or "").strip()
    ts = str(payload.get("ts") or "").strip()
    if not vid or len(vid) > _MAX_VID or not account or not action or not ts:
        return None, _err(400, "bad_payload", "Нужны id, account, action и ts")
    if len(ts) > _MAX_TS:
        return None, _err(400, "bad_payload", "Слишком длинный ts резерва")
    if action not in _ACTIONS:
        return None, _err(400, "bad_action", "action — applied или not_applied")
    return {"id": vid, "account": account, "action": action, "ts": ts}, None


def _receipt_row(vid: str, receipt: Any) -> JournalRow:
    if not isinstance(receipt, dict) or str(receipt.get("vid")) != vid or not receipt.get("via"):
        raise _StateError("квитанция не совпадает с вакансией")
    ab = receipt.get("ab")
    return JournalRow(
        vid=vid,
        name=str(receipt.get("name") or ""),
        url=str(receipt.get("url") or ""),
        via=str(receipt["via"]),
        status=str(receipt.get("status") or "applied"),
        ts=str(receipt.get("ts") or ""),
        employer=str(receipt.get("employer") or ""),
        ab=ab if isinstance(ab, bool) else None,
    )


def _same_day(ts: str) -> bool:
    moment = quota.journal_ts(ts)
    return moment is not None and quota.local_date(moment) == _today()


def _finish_receipt(vid: str, item: dict[str, Any], *, journaled: bool) -> None:
    """Дописать подтверждённый отклик по квитанции без повторного инкремента квоты.

    Квоту выравниваем по цели квитанции ТОЛЬКО если резерв сделан в локальные сегодня:
    вчерашний отклик принадлежит вчерашним суткам (как `ApplyBudget.open::same_day`), и
    поднимать им сегодняшний счётчик значило бы сместить окно и недодать отклики.
    """
    receipt = item.get("receipt")
    row = _receipt_row(vid, receipt)
    target = item.get("target")
    if not isinstance(target, int) or isinstance(target, bool) or target < 0:
        raise _StateError("неверная целевая квота квитанции")
    if item.get("drop_form"):
        store.remove_form(vid)
    store.mark_applied(vid)
    if not journaled:
        store.log_applied(row)
    if _same_day(row.ts):
        store.reconcile_quota(target)


def _resolve_locked(clean: dict[str, str]) -> tuple[int, dict[str, Any]]:
    vid = clean["id"]
    action = clean["action"]
    reservations = _reservations(attempts.ATTEMPTS_FILE)
    journal_rows = followup.load_applied_log()
    journaled = any(str(row.get("id")) == vid for row in journal_rows)
    entry = reservations.get(vid)
    # Поколение резерва. Сверка шлёт ts из показанной строки: пока человек смотрел,
    # прежний резерв могли снять и поставить НОВЫЙ на ту же вакансию. Тогда действие
    # из старой вкладки относится к другой попытке и запрещено.
    if entry is not None and _reservation_ts(entry) != clean["ts"]:
        return _err(409, "stale", "Резерв уже другой — обновите список сверки")

    if action == "applied":
        if journaled:
            if entry is None:
                return _ok(clean, changed=False, already_applied=True)
            if "receipt" in entry:
                _finish_receipt(vid, entry, journaled=True)
            attempts.release(vid)
            return _ok(clean, changed=True, already_applied=True)
        if entry is None:
            return _err(404, "not_found", "Резерв на вакансию не найден")
        if "receipt" in entry:
            _finish_receipt(vid, entry, journaled=False)
            attempts.release(vid)
            return _ok(clean, changed=True, already_applied=False)
        meta = _account_meta(attempts.ATTEMPTS_FILE.parent, {vid: entry}, store.form_cache()).get(vid, {})
        ts = _reservation_ts(entry)
        same_day = _same_day(ts)
        row = JournalRow(vid=vid, name=meta.get("name", ""), url=_hh_url(vid),
                         via=ApplyChannel.HH.code, ts=ts, employer=meta.get("employer", ""))
        # Резерв прошлых суток не резервирует слот сегодня: цель для attempts.confirm
        # ставим только на сегодняшний день; иначе 0 (восстановление её не применит).
        target = store.applied_today() + 1 if same_day else 0
        attempts.confirm(row, False, target)
        confirmed = _reservations(attempts.ATTEMPTS_FILE).get(vid)
        if confirmed is None:
            raise _StateError("квитанция не записалась")
        _finish_receipt(vid, confirmed, journaled=False)
        attempts.release(vid)
        return _ok(clean, changed=True, already_applied=False)

    if journaled:
        return _err(409, "already_applied",
                    "Вакансия уже в журнале откликов — снять резерв нельзя")
    if entry is None:
        return _err(404, "not_found", "Резерв на вакансию не найден")
    if "receipt" in entry:
        return _err(409, "receipt_present",
                    "Клик уже подтверждён, локальная запись прервана — завершите подтверждение")
    attempts.release(vid)
    return _ok(clean, changed=True, already_applied=False)


def _resolve_local(clean: dict[str, str]) -> tuple[int, dict[str, Any]]:
    """Выполнить резолюцию для ТЕКУЩЕГО аккаунта процесса (под блокировкой профиля)."""
    if clean["account"] != ACCOUNT.code:
        return _err(400, "bad_account", "Команда запущена не для того профиля")
    try:
        with lock._single_instance():
            return _resolve_locked(clean)
    except SystemExit:
        return _err(409, "locked", "Профиль занят другим прогоном — повторите позже")
    except (OSError, ValueError, _StateError) as exc:
        log.warning("Сверка: ошибка учёта ({}): {}", clean["id"], exc)
        return _err(500, "state_unreadable", "Сверка не завершена — обновите список и проверьте учёт")


def _run_account_command(account: str, clean: dict[str, str]) -> tuple[int, dict[str, Any]]:
    """Резолюция чужого профиля отдельным процессом с `HR_ACCOUNT` (без мутации глобальных)."""
    env = {**os.environ, "HR_ACCOUNT": account, "PYTHONIOENCODING": "utf-8"}
    payload = {"id": clean["id"], "account": clean["account"], "action": clean["action"],
               "ts": clean["ts"]}
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "hrwork.application.review"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8",
            timeout=ACCOUNT_COMMAND_TIMEOUT_S, env=env, cwd=str(BASE_DIR),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("Сверка: команда профиля {} не выполнилась: {}", account, exc)
        return _err(500, "account_command_failed", "Не удалось выполнить операцию профиля")
    if proc.returncode != 0:
        log.warning("Сверка: команда профиля {} вернула {}: {}",
                    account, proc.returncode, (proc.stderr or "")[-500:])
        return _err(500, "account_command_failed", "Не удалось выполнить операцию профиля")
    try:
        answer = json.loads(proc.stdout)
    except (TypeError, ValueError):
        return _err(500, "account_command_failed", "Не удалось выполнить операцию профиля")
    if not isinstance(answer, dict):
        return _err(500, "account_command_failed", "Не удалось выполнить операцию профиля")
    status = answer.get("status")
    body = answer.get("body")
    if not isinstance(status, int) or isinstance(status, bool) or not isinstance(body, dict):
        return _err(500, "account_command_failed", "Не удалось выполнить операцию профиля")
    return status, body


def resolve_review(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """`POST /api/review` — ручная резолюция спорного отклика.

    Ответ — `(http_status, body)`. `200` при успехе и при безопасном повторе уже
    применённого подтверждения (`changed=False`); `409` при занятой блокировке профиля
    или запрете освобождения; `404` — пункта/профиля нет; `400` — плохое тело; `500` —
    нечитаемое состояние. Отправку/повтор клика функция не запускает.
    """
    clean, error = _validate(payload)
    if error is not None:
        return error
    assert clean is not None
    dirs = taken.account_dirs()
    if clean["account"] not in dirs or not dirs[clean["account"]].is_dir():
        return _err(404, "not_found", "Профиль не найден")
    if clean["account"] == ACCOUNT.code:
        return _resolve_local(clean)
    return _run_account_command(clean["account"], clean)


def _main() -> int:
    """Командная точка входа для чужого профиля (`HR_ACCOUNT` уже в окружении)."""
    try:
        payload: Any = json.loads(sys.stdin.read() or "{}")
    except (OSError, ValueError):
        payload = {}
    clean, error = _validate(payload)
    if error is not None:
        status, body = error
    elif clean is not None and clean["account"] != ACCOUNT.code:
        status, body = _err(400, "bad_account", "Команда запущена не для того профиля")
    else:
        assert clean is not None
        status, body = _resolve_local(clean)
    sys.stdout.write(json.dumps({"status": status, "body": body}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
