"""Синк статусов из чатов: чекпойнты и дата отклика (без сети и без браузера).

АУДИТ 08.08.2026. `hh_sync.py::sync_statuses` держал всё в памяти до конца прогона:
`save_statuses` / `save_chat_messages` стояли ПОСЛЕ цикла по ~1300 чатам (десятки минут,
watchdog на этот путь не распространяется — Chromium тут не поднимается). Kill на 800-м из
1300 терял ВСЮ скачанную переписку.

Отдельно: чат без сообщений отдаёт `chat.response_time -> ""`, а `followup.append_applied`
подставляет на пустой ts текущее время. Старый ручной отклик журналировался сегодняшней
датой НАВСЕГДА (журнал append-only), и воронка считала по ней латентность.
"""
import datetime
from typing import Any

import pytest

from hrwork.application.apply import hh_sync
from hrwork.application.apply.runtime import quota

REAL_RESPONSE_TS = "2026-08-01T10:00:00+03:00"


class _Req:
    """HTTP-клиент сессии в объёме, который трогает sync_statuses (он же контекст-менеджер)."""

    def __enter__(self) -> "_Req":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def _chat(vid: int) -> dict[str, Any]:
    return {"chatId": vid, "vacancyId": str(vid), "applicantId": 7,
            "lastMessageTime": REAL_RESPONSE_TS}


def _chat_data(ts: str = REAL_RESPONSE_TS) -> dict[str, Any]:
    """Ответ chat_data с одним сообщением-откликом; ts='' -> чат вообще без сообщений."""
    items = ([{"text": "Отклик", "type": "SIMPLE", "creationTime": ts, "workflowTransitionId": 1}]
             if ts else [])
    return {"chat": {"messages": {"items": items}, "writePossibility": {}},
            "currentApplicantState": "RESPONSE"}


@pytest.fixture
def sync_env(monkeypatch):
    """Все внешние границы синка — заглушками; собираем всё, что он писал на диск."""
    saved: dict[str, list[Any]] = {"statuses": [], "msgs": [], "journal": []}
    monkeypatch.setattr(hh_sync.session, "open_client", lambda: (_Req(), "xsrf"))
    monkeypatch.setattr(hh_sync, "vacancy_repository",
                        lambda: type("R", (), {"load": staticmethod(list)})())
    monkeypatch.setattr(hh_sync.store, "applied_ids", set)
    monkeypatch.setattr(hh_sync.store, "chat_messages", dict)
    monkeypatch.setattr(hh_sync.store, "statuses", dict)
    monkeypatch.setattr(hh_sync.store, "marks", dict)
    monkeypatch.setattr(hh_sync.store, "merge_marks", lambda m: None)
    monkeypatch.setattr(hh_sync.store, "applied_log", list)
    monkeypatch.setattr(hh_sync.store, "applied_today", lambda: 0)
    monkeypatch.setattr(hh_sync.store, "save_statuses",
                        lambda s: saved["statuses"].append(dict(s)))
    monkeypatch.setattr(hh_sync.store, "save_chat_messages",
                        lambda m: saved["msgs"].append(dict(m)))
    monkeypatch.setattr(hh_sync.store, "log_applied",
                        lambda row: saved["journal"].append((row.vid, row.ts)))
    monkeypatch.setattr(hh_sync.time, "sleep", lambda s: None)
    monkeypatch.setattr(hh_sync.random, "uniform", lambda a, b: 0)
    return saved


def test_progress_is_checkpointed_before_the_run_ends(sync_env, monkeypatch):
    """250 чатов при чекпойнте раз в 100 -> два промежуточных сброса плюс финальный,
    и первый уже содержит 100 переписок."""
    monkeypatch.setattr(hh_sync, "SYNC_CHECKPOINT_EVERY", 100)
    monkeypatch.setattr(hh_sync.chat, "list_chats",
                        lambda *a, **k: [_chat(i) for i in range(1, 251)])
    monkeypatch.setattr(hh_sync.chat, "chat_data", lambda *a, **k: _chat_data())
    hh_sync.sync_statuses()
    assert len(sync_env["msgs"]) == 3
    assert len(sync_env["msgs"][0]) == 100
    assert len(sync_env["msgs"][2]) == 250


def test_kill_between_checkpoints_keeps_the_downloaded_chats(sync_env, monkeypatch):
    """Прогон умирает на 150-м чате: скачанное до чекпойнта на диске, а не в памяти трупа."""
    monkeypatch.setattr(hh_sync, "SYNC_CHECKPOINT_EVERY", 100)
    monkeypatch.setattr(hh_sync.chat, "list_chats",
                        lambda *a, **k: [_chat(i) for i in range(1, 301)])
    calls = {"n": 0}

    def dying(*a, **k):
        calls["n"] += 1
        if calls["n"] > 150:
            raise KeyboardInterrupt("watchdog/taskkill")
        return _chat_data()

    monkeypatch.setattr(hh_sync.chat, "chat_data", dying)
    with pytest.raises(KeyboardInterrupt):
        hh_sync.sync_statuses()
    assert len(sync_env["msgs"]) == 1
    assert len(sync_env["msgs"][0]) == 100


def _checkpoint_env(monkeypatch, branch: str, count: int = 100) -> list[dict[str, Any]]:
    """`count` чатов, где СОТЫЙ приходит из кеша или падает сетевой ошибкой.

    Возвращает чаты; `chat_data` для кешевой ветки сотый чат вообще не запрашивает."""
    chats = [_chat(i) for i in range(1, count + 1)]
    if branch == "cache":
        old = "2020-01-01T10:00:00+03:00"
        chats[-1]["lastMessageTime"] = old
        cached = {"100": {"messages": [{"text": "old", "mine": False, "ts": old, "bot": False}]}}
        monkeypatch.setattr(hh_sync.store, "chat_messages", lambda: cached)
        monkeypatch.setattr(hh_sync.store, "statuses", lambda: {"100": "DISCARD"})
        monkeypatch.setattr(hh_sync.store, "applied_ids", lambda: {"100"})

        def chat_data(*args: Any) -> dict[str, Any]:
            assert args[2] != 100, "кешевый чат не должен запрашиваться"
            return _chat_data()
    else:
        def chat_data(*args: Any) -> dict[str, Any]:
            return {} if args[2] == 100 else _chat_data()
    monkeypatch.setattr(hh_sync.chat, "list_chats", lambda *a, **k: chats)
    monkeypatch.setattr(hh_sync.chat, "chat_data", chat_data)
    return chats


@pytest.mark.parametrize(
    "branch, checkpointed",
    [("cache", 100), ("failure", 99)],
)
def test_hundredth_chat_from_cache_or_failure_still_checkpoints(
        sync_env, monkeypatch, branch, checkpointed):
    """Сотый чат из кеша/с ошибкой не отменяет сброс накопленного.

    До правки чекпойнт стоял после `continue` обеих веток: на сотом кешевом или упавшем
    чате сохранения не было, и kill до конца прогона терял все изменения после 99-го."""
    _checkpoint_env(monkeypatch, branch)
    hh_sync.sync_statuses()
    assert len(sync_env["msgs"]) == 2            # чекпойнт на 100-м + финальная запись
    assert len(sync_env["msgs"][0]) == checkpointed


@pytest.mark.parametrize("branch", ["cache", "failure"])
def test_interruption_after_the_hundredth_keeps_its_checkpoint(sync_env, monkeypatch, branch):
    """Kill после сотого кешевого/упавшего чата до финальной записи: на диске чекпойнт.

    Это и есть единица восстановления: следующий прогон перекачает хвост, а уже
    накопленное не придётся добывать заново."""
    _checkpoint_env(monkeypatch, branch, count=150)
    calls = {"n": 0}
    normal = hh_sync.chat.chat_data

    def dying(*args: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] > 110:
            raise KeyboardInterrupt("watchdog/taskkill")
        return normal(*args)

    monkeypatch.setattr(hh_sync.chat, "chat_data", dying)
    with pytest.raises(KeyboardInterrupt):
        hh_sync.sync_statuses()
    assert len(sync_env["msgs"]) == 1            # только чекпойнт на 100-м
    assert len(sync_env["msgs"][0]) == (100 if branch == "cache" else 99)


def test_today_uses_local_midnight_not_the_date_prefix_of_the_journal(sync_env, monkeypatch):
    """23:30 +03:00 — это 00:30 +04:00, то есть СЛЕДУЮЩИЕ местные сутки.

    До правки день брался срезом ISO-строки (`[:10]`), и отклик, дожурналенный синком
    из HH с +03:00, выпадал из «сегодня» в первый час местных суток. Пять знаков доли
    секунды тоже разбираются (Python 3.10)."""
    local_tz = datetime.timezone(datetime.timedelta(hours=4))
    monkeypatch.setattr(quota, "_LOCAL_TZ", local_tz)
    monkeypatch.setattr(hh_sync.store, "applied_log", lambda: [
        {"id": "1", "ts": "2026-09-15T23:30:21.85756+03:00"},   # 00:30 16-го местного
        {"id": "2", "ts": "2026-09-16T00:30:00+04:00"},         # тот же местный день
        {"id": "3", "ts": "2026-09-15T22:30:00+03:00"},         # 23:30 15-го местного
    ])
    assert hh_sync._journal_applied_today("2026-09-16") == 2


def test_chat_without_messages_is_not_journalled_with_todays_date(sync_env, monkeypatch):
    monkeypatch.setattr(hh_sync.chat, "list_chats", lambda *a, **k: [_chat(1)])
    monkeypatch.setattr(hh_sync.chat, "chat_data", lambda *a, **k: _chat_data(ts=""))
    hh_sync.sync_statuses()
    assert sync_env["journal"] == []


def test_chat_with_messages_is_journalled_with_the_real_response_date(sync_env, monkeypatch):
    monkeypatch.setattr(hh_sync.chat, "list_chats", lambda *a, **k: [_chat(1)])
    monkeypatch.setattr(hh_sync.chat, "chat_data", lambda *a, **k: _chat_data())
    hh_sync.sync_statuses()
    assert sync_env["journal"] == [("1", REAL_RESPONSE_TS)]


def test_sync_reconciles_the_daily_quota_after_journalling(sync_env, monkeypatch):
    """Синк — единственный путь, который узнаёт об отклике, не дошедшем до счётчика."""
    got: list[int] = []
    monkeypatch.setattr(hh_sync.chat, "list_chats", lambda *a, **k: [_chat(1)])
    monkeypatch.setattr(hh_sync.chat, "chat_data", lambda *a, **k: _chat_data())
    monkeypatch.setattr(hh_sync, "_journal_applied_today", lambda: 103)
    monkeypatch.setattr(hh_sync.store, "reconcile_quota", lambda n: got.append(n) or n)
    hh_sync.sync_statuses()
    assert got == [103]


class _Log:
    """Перехват строк лога: у loguru формат — str.format с позиционными аргументами."""

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, msg: str, *args: Any) -> None:
        self.warnings.append(msg.format(*args))

    def info(self, msg: str, *args: Any) -> None:
        return None

    def debug(self, msg: str, *args: Any) -> None:
        return None

    def error(self, msg: str, *args: Any) -> None:
        return None

    def success(self, msg: str, *args: Any) -> None:
        return None


def test_conflict_warning_counts_vacancies_not_chats(sync_env, monkeypatch):
    """На одну вакансию бывает несколько чатов: «конфликт аккаунтов» считает ВАКАНСИИ.
    Инцидент 21.09.2026: строка показывала 1200 при 72 реальных — один и тот же id
    повторялся в списке по числу чатов, и сигнал о двойном отклике тонул в дублях."""
    logs = _Log()
    monkeypatch.setattr(hh_sync, "log", logs)
    monkeypatch.setattr(hh_sync.taken, "taken_by_others", lambda: {"1": "main"})
    chats = [_chat(1), {"chatId": 2, "vacancyId": "1", "applicantId": 7,
                        "lastMessageTime": REAL_RESPONSE_TS}]
    monkeypatch.setattr(hh_sync.chat, "list_chats", lambda *a, **k: chats)
    monkeypatch.setattr(hh_sync.chat, "chat_data", lambda *a, **k: _chat_data())
    hh_sync.sync_statuses()
    assert logs.warnings == [
        "Синк: конфликт аккаунтов — 1 вакансий с откликом и здесь, и у другого аккаунта: 1->main"]
