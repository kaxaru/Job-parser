"""Канбан собеседований (IDEA.7): от сохранения вакансии до оффера или отказа.

Доска — пользовательское состояние, а не кеш выдачи: карточка хранит снимок названия,
работодателя и ссылки. Если вакансия исчезла из `vacancies_raw.json` (сбор её больше не
видит, портал снял публикацию), карточка остаётся на месте со своими заметками и датой
следующего шага. Поэтому `board()` не читает репозиторий и ничего не чистит по его данным.

Этапы фиксированы доменом (`KanbanStage`), а не приходят из браузера. Сервер отдаёт их
коды и подписи в `board()`, фронт не держит второй словарь.

Изменение — только явной операцией над ОДНОЙ карточкой (`add`/`update`/`remove`), как у
отметок ленты (R2-P1.7): старая вкладка не присылает всю доску и не затирает чужую правку.
У карточки есть поколение `rev`; `update`/`remove` без совпадения `rev` получают 409 и
текущую карточку, а не молча побеждают. Запись — read-modify-write под thread-lock и
межпроцессной блокировкой `kanban.json.lock`; сам файл пишется атомарно.

Повреждённый файл НЕ перезаписывается: `board()` отдаёт `error` и то, что удалось прочитать,
`update()` — 500. Пользовательские заметки невосстановимы, поэтому «битый JSON -> дефолт»,
как у кеша, здесь был бы потерей данных.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from enum import Enum
from pathlib import Path
from threading import Lock
from typing import Any, TypedDict
from urllib.parse import urlsplit

from hrwork.config import DATA_DIR, log
from hrwork.infrastructure.storage.filelock import FileLockTimeout, file_lock
from hrwork.infrastructure.storage.jsonio import atomic_write_json

KANBAN_FILE = DATA_DIR / "kanban.json"
KANBAN_VERSION = 1
KANBAN_LOCK_TIMEOUT_S = 30.0


class KanbanStage(str, Enum):
    """Этап карточки. Порядок объявления — порядок колонок на доске."""

    SAVED = "saved"
    APPLIED = "applied"
    SCREENING = "screening"
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"


STAGE_LABELS: dict[KanbanStage, str] = {
    KanbanStage.SAVED: "Сохранено",
    KanbanStage.APPLIED: "Отклик отправлен",
    KanbanStage.SCREENING: "Скрининг",
    KanbanStage.INTERVIEW: "Собеседование",
    KanbanStage.OFFER: "Оффер",
    KanbanStage.REJECTED: "Отказ",
}
STAGE_ORDER: tuple[KanbanStage, ...] = tuple(STAGE_LABELS)
_STAGE_INDEX = {stage.value: i for i, stage in enumerate(STAGE_ORDER)}

MAX_ID = 1024
MAX_NAME = 300
MAX_EMPLOYER = 300
MAX_URL = 2000
MAX_SOURCE = 40
MAX_NOTES = 20_000
MAX_CONTACTS = 2_000
MAX_SALARY = 300
MAX_NEXT_STEP = 500

_TEXT_LIMITS = {
    "notes": MAX_NOTES,
    "contacts": MAX_CONTACTS,
    "salary_expectation": MAX_SALARY,
    "next_step": MAX_NEXT_STEP,
}
_PATCH_KEYS = frozenset({"stage", "next_step_at", *_TEXT_LIMITS})

# Управляющие символы и bidi-переопределения: приезжают из тела POST и из старых данных.
# \n и \t в заметках оставляем, остальные C0 заменяем пробелом (не выкусываем, чтобы слова
# не склеивались).
_UNSAFE_RX = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")

_SAVE_LOCK = Lock()   # ThreadingHTTPServer: два POST в одном процессе


class KanbanRequestError(ValueError):
    """Тело запроса не соответствует контракту -> 400."""


class KanbanCorruptError(RuntimeError):
    """Файл доски не читается целиком -> писать поверх нельзя."""


class KanbanCard(TypedDict):
    id: str
    rev: int
    stage: str
    name: str
    employer: str
    url: str
    source: str
    notes: str
    contacts: str
    salary_expectation: str
    next_step_at: str
    next_step: str
    created_at: str
    updated_at: str
    stage_changed_at: str


def _now() -> str:
    """ISO-UTC с точностью до секунды; отдельная функция — тест подменяет время."""
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _stages() -> list[dict[str, str]]:
    return [{"code": stage.value, "label": STAGE_LABELS[stage]}
            for stage in STAGE_ORDER]


def _lock_path() -> Path:
    # от KANBAN_FILE в момент вызова: тест, подменивший файл, блокирует свой каталог
    return KANBAN_FILE.with_name(KANBAN_FILE.name + ".lock")


def _stage_or_none(raw: Any) -> KanbanStage | None:
    if not isinstance(raw, str):
        return None
    try:
        return KanbanStage(raw)
    except ValueError:
        return None


def _safe_text(raw: Any, limit: int) -> str:
    """Мягкое чтение многострочного поля: не-строка -> "", управляющие -> пробел."""
    if not isinstance(raw, str):
        return ""
    clean = _UNSAFE_RX.sub(" ", raw).replace("\r\n", "\n").replace("\r", "\n")
    clean = re.sub(r"[ \t]*\n[ \t]*", "\n", clean).strip()
    return clean[:limit]


def _safe_line(raw: Any, limit: int) -> str:
    """Мягкое чтение однострочного поля: переводы строк схлопываются в пробел."""
    if not isinstance(raw, str):
        return ""
    return " ".join(_UNSAFE_RX.sub(" ", raw).split())[:limit]


def _strict_text(value: Any, limit: int, field: str, *, multiline: bool = True) -> str:
    """Строгое поле патча: неверный тип или превышение длины -> 400, а не обрезка."""
    if not isinstance(value, str):
        raise KanbanRequestError(f"bad {field}")
    clean = _UNSAFE_RX.sub(" ", value).replace("\r\n", "\n").replace("\r", "\n")
    clean = (re.sub(r"[ \t]*\n[ \t]*", "\n", clean).strip()
             if multiline else " ".join(clean.split()))
    if len(clean) > limit:
        raise KanbanRequestError(f"too long {field}")
    return clean


def _safe_url(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    s = _UNSAFE_RX.sub("", raw).strip()[:MAX_URL]
    if not s:
        return ""
    try:
        parts = urlsplit(s)
    except ValueError:
        return ""
    return s if parts.scheme in ("http", "https") and parts.netloc else ""


def _date_or_empty(raw: Any) -> str:
    """Дата следующего шага — `YYYY-MM-DD` или пусто; остальное не принимается."""
    if not isinstance(raw, str):
        raise KanbanRequestError("bad next_step_at")
    s = raw.strip()
    if not s:
        return ""
    try:
        if dt.date.fromisoformat(s).isoformat() != s:
            raise ValueError
    except ValueError as exc:
        raise KanbanRequestError("bad next_step_at") from exc
    return s


def _card_id(raw: Any) -> str:
    if not isinstance(raw, str):
        raise KanbanRequestError("bad id")
    vid = _UNSAFE_RX.sub("", raw).strip()
    if not vid or len(vid) > MAX_ID or any(ch.isspace() for ch in vid):
        raise KanbanRequestError("bad id")
    return vid


def _normalize_card(vid: str, raw: Any) -> KanbanCard:
    """Нечитаемую карточку пропускаем при показе, но не перезаписываем файл."""
    def bad(field: str) -> KanbanCorruptError:
        return KanbanCorruptError(f"карточка {vid}: bad {field}")

    if not isinstance(raw, dict):
        raise bad("card")
    stage = _stage_or_none(raw.get("stage"))
    if stage is None:
        raise bad("stage")
    rev = raw.get("rev")
    if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0:
        raise bad("rev")
    if raw.get("id", vid) != vid:
        raise bad("id")
    for key, limit in _TEXT_LIMITS.items():
        value = raw.get(key, "")
        if not isinstance(value, str) or len(value) > limit:
            raise bad(key)
    try:
        next_step_at = _date_or_empty(raw.get("next_step_at", ""))
    except KanbanRequestError:
        raise bad("next_step_at") from None
    return KanbanCard(
        id=vid,
        rev=rev,
        stage=stage.value,
        name=_safe_line(raw.get("name"), MAX_NAME),
        employer=_safe_line(raw.get("employer"), MAX_EMPLOYER),
        url=_safe_url(raw.get("url")),
        source=_safe_line(raw.get("source"), MAX_SOURCE),
        notes=_safe_text(raw.get("notes"), MAX_NOTES),
        contacts=_safe_text(raw.get("contacts"), MAX_CONTACTS),
        salary_expectation=_safe_line(raw.get("salary_expectation"), MAX_SALARY),
        next_step_at=next_step_at,
        next_step=_safe_line(raw.get("next_step"), MAX_NEXT_STEP),
        created_at=_safe_line(raw.get("created_at"), 40),
        updated_at=_safe_line(raw.get("updated_at"), 40),
        stage_changed_at=_safe_line(raw.get("stage_changed_at"), 40),
    )


def _load_raw() -> dict[str, Any]:
    """Документ доски целиком: нет файла -> пустая доска; битый/чужой тип -> исключение."""
    if not KANBAN_FILE.exists():
        return {"version": KANBAN_VERSION, "cards": {}, "updated_at": ""}
    try:
        doc = json.loads(KANBAN_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        raise KanbanCorruptError(f"kanban.json не прочитан: {exc}") from exc
    if not isinstance(doc, dict):
        raise KanbanCorruptError("kanban.json: ожидался объект")
    version = doc.get("version")
    if type(version) is not int or version != KANBAN_VERSION:
        raise KanbanCorruptError("kanban.json: неподдерживаемая версия")
    cards = doc.get("cards")
    if not isinstance(cards, dict):
        raise KanbanCorruptError("kanban.json: cards должен быть объектом")
    return doc


def _write_cards(cards: dict[str, KanbanCard], *, updated_at: str, next_rev: int) -> None:
    atomic_write_json(KANBAN_FILE, {"version": KANBAN_VERSION, "cards": cards,
                                    "next_rev": next_rev, "updated_at": updated_at}, indent=2)


def _sort_cards(cards: list[KanbanCard]) -> list[KanbanCard]:
    """Колонки по порядку этапов, внутри — ближайший шаг, затем свежая правка."""
    return sorted(cards, key=lambda c: (
        _STAGE_INDEX.get(c["stage"], len(STAGE_ORDER)),
        c["next_step_at"] or "9999-12-31",
        c["updated_at"],
        c["id"],
    ), reverse=False)


def board() -> dict[str, Any]:
    """Доска для `GET /api/kanban`. Повреждённый файл не скрывается и не затирается."""
    warnings: list[str] = []
    try:
        doc = _load_raw()
    except KanbanCorruptError as exc:
        log.warning("Канбан: {}", exc)
        return {"version": KANBAN_VERSION, "stages": _stages(), "cards": [],
                "updated_at": "", "error": str(exc), "warnings": warnings}
    cards: list[KanbanCard] = []
    for vid, raw in doc["cards"].items():
        if not isinstance(vid, str):
            warnings.append("ключ карточки не строка — пропущен")
            continue
        try:
            cards.append(_normalize_card(vid, raw))
        except KanbanCorruptError as exc:
            warnings.append(str(exc))
    updated = doc.get("updated_at")
    if not isinstance(updated, str) or not updated:
        stamps = [c["updated_at"] for c in cards if c["updated_at"]]
        updated = max(stamps) if stamps else ""
    return {"version": KANBAN_VERSION, "stages": _stages(), "cards": _sort_cards(cards),
            "updated_at": updated, "warnings": warnings}


def _patch(payload: dict[str, Any]) -> dict[str, Any]:
    raw = payload.get("patch")
    if not isinstance(raw, dict):
        raise KanbanRequestError("expected patch object")
    unknown = set(raw) - _PATCH_KEYS
    if unknown:
        raise KanbanRequestError(f"unknown patch field: {sorted(unknown)[0]}")
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "stage":
            stage = _stage_or_none(value)
            if stage is None:
                raise KanbanRequestError("bad stage")
            out[key] = stage.value
        elif key == "next_step_at":
            out[key] = _date_or_empty(value)
        else:
            out[key] = _strict_text(value, _TEXT_LIMITS[key], key,
                                    multiline=key in ("notes", "contacts"))
    return out


def _snapshot(payload: dict[str, Any]) -> KanbanCard:
    vacancy = payload.get("vacancy")
    if not isinstance(vacancy, dict):
        raise KanbanRequestError("expected vacancy object")
    vid = _card_id(vacancy.get("id"))
    fields = _patch({"patch": {k: payload[k] for k in _PATCH_KEYS if k in payload}})
    now = _now()
    stage = str(fields.pop("stage", KanbanStage.SAVED.value))
    card = KanbanCard(
        id=vid,
        rev=0,
        stage=stage,
        name=_safe_line(vacancy.get("name"), MAX_NAME),
        employer=_safe_line(vacancy.get("employer"), MAX_EMPLOYER),
        url=_safe_url(vacancy.get("url")),
        source=_safe_line(vacancy.get("source"), MAX_SOURCE),
        notes="",
        contacts="",
        salary_expectation="",
        next_step_at="",
        next_step="",
        created_at=now,
        updated_at=now,
        stage_changed_at=now,
    )
    card.update(fields)   # type: ignore[typeddict-item]  # ключи — из _TEXT_LIMITS
    return card


def _rev(payload: dict[str, Any]) -> int:
    raw = payload.get("rev")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise KanbanRequestError("bad rev")
    return raw


def _fail(code: int, error: str, **extra: Any) -> tuple[int, dict[str, Any]]:
    return code, {"error": error, **extra}


def _mutate(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    action = payload.get("action")
    if action not in ("add", "update", "remove"):
        return _fail(400, "unknown action")
    new_card = _snapshot(payload) if action == "add" else None
    vid = new_card["id"] if new_card else _card_id(payload.get("id"))
    rev = None if new_card else _rev(payload)
    patch = _patch(payload) if action == "update" else {}

    with _SAVE_LOCK, file_lock(_lock_path(), timeout=KANBAN_LOCK_TIMEOUT_S):
        doc = _load_raw()
        cards = {key: _normalize_card(key, raw) for key, raw in doc["cards"].items()}
        # Поколение выдаёт доска, а не карточка: после удаления и повторного
        # добавления того же id запрос старой вкладки не получит совпадающий rev.
        next_rev = doc.get("next_rev", 0)
        if type(next_rev) is not int or next_rev <= max((c["rev"] for c in cards.values()), default=-1):
            raise KanbanCorruptError("kanban.json: неверный счётчик версий")
        current = cards.get(vid)
        if new_card:
            if current is not None:
                return 200, {"created": False, "card": current}
            new_card["rev"] = next_rev
            cards[vid] = new_card
            _write_cards(cards, updated_at=new_card["updated_at"], next_rev=next_rev + 1)
            return 200, {"created": True, "card": new_card}

        if current is None:
            return _fail(404, "not_found")
        if current["rev"] != rev:
            return _fail(409, "stale", card=current)
        if action == "remove":
            del cards[vid]
            _write_cards(cards, updated_at=_now(), next_rev=next_rev)
            return 200, {"removed": vid}
        if not patch:
            return 200, {"card": current}
        now = _now()
        if "stage" in patch and patch["stage"] != current["stage"]:
            current["stage_changed_at"] = now
        current.update(patch)  # type: ignore[typeddict-item]  # поля проверены в _patch
        current["rev"] = next_rev
        current["updated_at"] = now
        _write_cards(cards, updated_at=now, next_rev=next_rev + 1)
        return 200, {"card": current}


def update(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Применить одну операцию к доске: `(http_status, json_body)`.

    Повреждённый файл, занятая блокировка и сбой записи не превращаются в молчаливую
    потерю: клиент получает ошибку и текущее состояние доски не перезаписывается.
    """
    if not isinstance(payload, dict):
        return _fail(400, "expected object")
    try:
        return _mutate(payload)
    except KanbanRequestError as exc:
        return _fail(400, str(exc))
    except KanbanCorruptError as exc:
        log.warning("Канбан: запись отклонена — {}", exc)
        return _fail(500, "kanban_unreadable", detail=str(exc))
    except FileLockTimeout as exc:
        log.warning("Канбан: {}", exc)
        return _fail(503, "kanban_locked", detail=str(exc))
    except OSError as exc:
        log.warning("Канбан: запись не удалась — {}", exc)
        return _fail(500, "kanban_write_failed", detail=str(exc))
