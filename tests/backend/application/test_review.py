"""Ручная сверка спорных откликов (IDEA.6): `review_queue` / `resolve_review`.

Проверяется договор, а не внутренности:
- очередь показывает резервы всех аккаунтов с профилем, вакансией, временем и причиной;
- подтверждение по факту HH учитывает отклик ОДИН раз и переживает сбой/повтор;
- запрет (отклика нет) снимает слот только явным решением и только без подтверждения;
- занятая блокировка профиля — отказ 409 без частичных записей;
- чужой профиль исполняется отдельной командой с `HR_ACCOUNT` и только id/account/action.
"""
import contextlib
import datetime
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hrwork.application import review
from hrwork.application.apply import taken
from hrwork.application.apply.runtime import attempts, quota
from hrwork.application.apply.runtime.store import ApplicationStore, store
from hrwork.infrastructure.storage import followup, marks

TODAY = datetime.date(2026, 12, 16)
NOW_TS = "2026-12-16T12:00:00+00:00"
YESTERDAY_TS = "2026-12-15T12:00:00+00:00"
UNCONFIRMED_LABEL = "Подтверждения от HH нет. Отклик мог уйти."
INTERRUPTED_LABEL = "Клик подтверждён, локальная запись прервана — завершите сверку"


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _write_journal(folder: Path, rows: list[dict[str, Any]]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "applied_log.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _account_folder(root: Path, code: str, label: str = "") -> Path:
    if code == "main":
        return root
    folder = root / "accounts" / code
    folder.mkdir(parents=True, exist_ok=True)
    _write_json(folder / "account.json", {"label": label or code})
    return folder


def _receipt(vid: str, *, name: str = "Python-разработчик",
             url: str = "https://hh.ru/vacancy/123", via: str = "hh",
             ts: str = NOW_TS, employer: str = "Ромашка",
             ab: bool | None = None) -> dict[str, Any]:
    return {"vid": vid, "name": name, "url": url, "via": via, "status": "applied",
            "ts": ts, "employer": employer, "ab": ab}


@pytest.fixture
def review_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, Any]]:
    monkeypatch.setattr(taken, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(attempts, "ATTEMPTS_FILE", tmp_path / "apply_attempts.json")
    monkeypatch.setattr(quota, "QUOTA_FILE", tmp_path / "apply_quota.json")
    monkeypatch.setattr(quota, "ACCOUNT_DIR", tmp_path)
    monkeypatch.setattr(followup, "APPLIED_LOG_FILE", tmp_path / "applied_log.jsonl")
    monkeypatch.setattr(followup, "PENDING_FILE", tmp_path / "apply_pending.json")
    monkeypatch.setattr(followup, "FORM_VACANCIES_FILE", tmp_path / "form_vacancies.json")
    monkeypatch.setattr(followup, "FORM_CACHE_FILE", tmp_path / "forms_cache.json")
    monkeypatch.setattr(marks, "MARKS_FILE", tmp_path / "marks.json")
    monkeypatch.setattr(review, "_today", lambda: TODAY)

    state: dict[str, Any] = {"locked": False, "calls": 0}

    @contextlib.contextmanager
    def fake_lock(wait_retries: int = 0, wait_s: float = 60) -> Iterator[None]:
        state["calls"] += 1
        if state["locked"]:
            raise SystemExit("уже выполняется")
        yield

    monkeypatch.setattr(review.lock, "_single_instance", fake_lock)
    return tmp_path, state


# ── Очередь: все аккаунты, причина, метаданные, только чтение ──
def test_queue_shows_disputes_of_all_accounts_with_profile_vacancy_time_and_reason(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, state = review_env
    _write_json(root / "apply_attempts.json", {
        "1": {"ts": "2026-12-16T11:00:00+00:00"},
        "2": {"ts": "2026-12-16T12:30:00+00:00"},       # уже в журнале -> не спорный
        "3": {"ts": "2026-12-15T13:00:00+00:00",
              "receipt": _receipt("3", name="Аналитик", url="https://hh.ru/vacancy/3",
                                  via="cron", ts="2026-12-15T13:00:00+00:00",
                                  employer="ООО Рога", ab=False),
              "drop_form": False, "target": 5},
    })
    _write_json(root / "apply_pending.json", [
        {"id": "1", "url": "https://evil.example/1", "name": "Python-разработчик",
         "cover": "", "employer": "Ромашка"},
    ])
    _write_journal(root, [{"id": "2", "name": "Уже откликнулись", "ts": "2026-12-16T12:30:00+00:00"}])
    acc2 = _account_folder(root, "acc2", "Резюме B")
    _write_json(acc2 / "apply_attempts.json", {
        "9": {"ts": "2026-12-16T10:00:00+00:00"},
        "10": {"ts": "2026-12-15T12:00:00+00:00"},
    })
    _write_json(acc2 / "apply_pending.json", [
        {"id": "9", "url": "https://evil.example/9", "name": "QA-инженер",
         "cover": "", "employer": "Контора"},
    ])
    _write_json(root / "forms_cache.json", {
        "3": {"name": "Кеш не должен перебить квитанцию", "url": "https://hh.ru/vacancy/3"},
    })

    got = review.review_queue()

    assert got == {
        "items": [
            {"id": "1", "account": "main", "profile": {"code": "main", "label": "основной"},
             "name": "Python-разработчик", "employer": "Ромашка",
             "url": "https://hh.ru/vacancy/1", "ts": "2026-12-16T11:00:00+00:00",
             "reason": "unconfirmed", "reason_label": UNCONFIRMED_LABEL,
             "has_receipt": False, "can_release": True, "reserved_today": True},
            {"id": "9", "account": "acc2", "profile": {"code": "acc2", "label": "Резюме B"},
             "name": "QA-инженер", "employer": "Контора",
             "url": "https://hh.ru/vacancy/9", "ts": "2026-12-16T10:00:00+00:00",
             "reason": "unconfirmed", "reason_label": UNCONFIRMED_LABEL,
             "has_receipt": False, "can_release": True, "reserved_today": True},
            {"id": "3", "account": "main", "profile": {"code": "main", "label": "основной"},
             "name": "Аналитик", "employer": "ООО Рога",
             "url": "https://hh.ru/vacancy/3", "ts": "2026-12-15T13:00:00+00:00",
             "reason": "interrupted_commit", "reason_label": INTERRUPTED_LABEL,
             "has_receipt": True, "can_release": False, "reserved_today": False},
            {"id": "10", "account": "acc2", "profile": {"code": "acc2", "label": "Резюме B"},
             "name": "", "employer": "",
             "url": "https://hh.ru/vacancy/10", "ts": "2026-12-15T12:00:00+00:00",
             "reason": "unconfirmed", "reason_label": UNCONFIRMED_LABEL,
             "has_receipt": False, "can_release": True, "reserved_today": False},
        ],
        "count": 4,
        "reserved_today": 2,
        "errors": [],
    }
    assert state["calls"] == 0                      # чтение не берёт блокировку и не пишет
    assert not (root / "apply_quota.json").exists()
    assert not (root / "marks.json").exists()


@pytest.mark.parametrize("broken", ["{broken", "[]", '{"9":{"ts":"unknown"}}'])
def test_queue_reports_unreadable_account_and_still_shows_others(
        review_env: tuple[Path, dict[str, Any]], broken: str) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {"1": {"ts": NOW_TS}})
    acc2 = _account_folder(root, "acc2", "Резюме B")
    (acc2 / "apply_attempts.json").write_text(broken, encoding="utf-8")

    got = review.review_queue()

    assert got == {
        "items": [
            {"id": "1", "account": "main", "profile": {"code": "main", "label": "основной"},
             "name": "", "employer": "", "url": "https://hh.ru/vacancy/1", "ts": NOW_TS,
             "reason": "unconfirmed", "reason_label": UNCONFIRMED_LABEL,
             "has_receipt": False, "can_release": True, "reserved_today": True},
        ],
        "count": 1,
        "reserved_today": 1,
        "errors": [{"account": "acc2", "error": "резерв не читается"}],
    }


def test_queue_omits_vacancy_already_present_in_account_journal(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {"5": {"ts": NOW_TS}})
    _write_journal(root, [{"id": "5", "name": "Уже есть", "ts": NOW_TS}])

    assert review.review_queue() == {"items": [], "count": 0, "reserved_today": 0, "errors": []}


# ── Подтверждение по факту HH: один раз, переживает сбой и повтор ──
def test_confirm_marks_quota_and_journal_once_and_repeat_is_idempotent(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {"123": {"ts": NOW_TS}})
    _write_json(root / "apply_pending.json", [
        {"id": "123", "name": "Python-разработчик", "url": "https://hh.ru/vacancy/123",
         "cover": "", "employer": "Ромашка"},
    ])
    payload = {"id": "123", "account": "main", "action": "applied", "ts": NOW_TS}

    first = review.resolve_review(payload)

    assert first == (200, {"ok": True, "account": "main", "id": "123",
                           "action": "applied", "changed": True, "already_applied": False})
    assert attempts.recoveries() == {}
    assert store.marks() == {"123": "applied"}
    assert store.applied_today() == 1
    journal = {r["id"]: r for r in store.applied_log()}
    assert journal["123"] == {
        "id": "123", "name": "Python-разработчик", "url": "https://hh.ru/vacancy/123",
        "via": "hh", "status": "applied", "ts": NOW_TS, "employer": "Ромашка",
        "account": "main",
    }

    second = review.resolve_review(payload)

    assert second == (200, {"ok": True, "account": "main", "id": "123",
                            "action": "applied", "changed": False, "already_applied": True})
    assert store.applied_today() == 1
    assert len(store.applied_log()) == 1
    assert store.marks() == {"123": "applied"}


def test_confirm_without_metadata_uses_canonical_hh_url_and_id_fallback(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {"77": {"ts": NOW_TS}})

    assert review.resolve_review({"id": "77", "account": "main", "action": "applied", "ts": NOW_TS}) == (
        200, {"ok": True, "account": "main", "id": "77", "action": "applied",
              "changed": True, "already_applied": False})
    assert store.applied_log() == [{
        "id": "77", "name": "", "url": "https://hh.ru/vacancy/77", "via": "hh",
        "status": "applied", "ts": NOW_TS, "employer": "", "account": "main",
    }]


def test_store_has_no_instance_override_from_previous_test():
    assert "log_applied" not in vars(store)
    assert "reconcile_quota" not in vars(store)


@pytest.mark.parametrize("hook, expected", [
    ("log_applied", (200, {"ok": True, "account": "main", "id": "123",
                           "action": "applied", "changed": True, "already_applied": False})),
    ("reconcile_quota", (200, {"ok": True, "account": "main", "id": "123",
                               "action": "applied", "changed": True, "already_applied": True})),
])
def test_retry_after_interrupted_commit_finishes_receipt_without_double_count(
        review_env: tuple[Path, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
        hook: str, expected: tuple[int, dict[str, Any]]) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {"123": {"ts": NOW_TS}})

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("сбой")

    with monkeypatch.context() as mp:
        mp.setattr(ApplicationStore, hook, boom)
        with pytest.raises(RuntimeError):
            review.resolve_review({"id": "123", "account": "main", "action": "applied", "ts": NOW_TS})

    # Квитанция осталась на диске, а повтор завершает учёт ровно один раз.
    retry = review.resolve_review({"id": "123", "account": "main", "action": "applied", "ts": NOW_TS})

    assert retry == expected
    assert attempts.recoveries() == {}
    assert store.applied_today() == 1
    assert store.marks() == {"123": "applied"}
    assert [r["id"] for r in store.applied_log()] == ["123"]


def test_receipt_recovery_reconciles_saved_target_without_extra_bump(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {
        "123": {"ts": NOW_TS, "receipt": _receipt("123", via="feed", ts=NOW_TS),
                "drop_form": False, "target": 1},
    })
    _write_json(root / "apply_quota.json", {"date": datetime.date.today().isoformat(), "count": 1})

    got = review.resolve_review({"id": "123", "account": "main", "action": "applied", "ts": NOW_TS})

    assert got == (200, {"ok": True, "account": "main", "id": "123",
                         "action": "applied", "changed": True, "already_applied": False})
    assert store.applied_today() == 1                # квота не стала 2
    assert store.applied_log()[0]["via"] == "feed"
    assert attempts.recoveries() == {}


def test_journaled_receipt_still_reconciles_slot_and_releases_reservation(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {
        "123": {"ts": NOW_TS, "receipt": _receipt("123", ts=NOW_TS),
                "drop_form": False, "target": 3},
    })
    _write_json(root / "apply_quota.json", {"date": datetime.date.today().isoformat(), "count": 2})
    _write_journal(root, [{"id": "123", "name": "Python-разработчик", "via": "hh",
                           "ts": NOW_TS, "employer": "Ромашка", "account": "main"}])

    got = review.resolve_review({"id": "123", "account": "main", "action": "applied", "ts": NOW_TS})

    assert got == (200, {"ok": True, "account": "main", "id": "123",
                         "action": "applied", "changed": True, "already_applied": True})
    assert store.applied_today() == 3            # добрали сохранённую цель, но не +1
    assert len(store.applied_log()) == 1
    assert attempts.recoveries() == {}
    assert store.marks() == {"123": "applied"}


def test_confirm_already_in_journal_without_reservation_is_safe_noop(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, state = review_env
    _write_journal(root, [{"id": "123", "name": "Python-разработчик", "via": "hh",
                           "ts": NOW_TS, "employer": "Ромашка", "account": "main"}])

    got = review.resolve_review({"id": "123", "account": "main", "action": "applied", "ts": NOW_TS})

    assert got == (200, {"ok": True, "account": "main", "id": "123",
                         "action": "applied", "changed": False, "already_applied": True})
    assert len(store.applied_log()) == 1
    assert store.applied_today() == 0
    assert store.marks() == {}
    assert state["calls"] == 1


# ── Явный отказ: только без подтверждения, слот не освобождается сам ──
def test_not_applied_releases_reservation_without_touching_quota_or_journal(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {"123": {"ts": NOW_TS}})

    got = review.resolve_review({"id": "123", "account": "main", "action": "not_applied", "ts": NOW_TS})

    assert got == (200, {"ok": True, "account": "main", "id": "123",
                         "action": "not_applied", "changed": True, "already_applied": False})
    assert attempts.recoveries() == {}
    assert store.applied_log() == []
    assert store.marks() == {}
    assert not (root / "apply_quota.json").exists()

    again = review.resolve_review({"id": "123", "account": "main", "action": "not_applied", "ts": NOW_TS})
    assert again == (404, {"ok": False, "error": "not_found",
                           "message": "Резерв на вакансию не найден"})
    assert not (root / "apply_quota.json").exists()


def test_not_applied_refuses_when_journal_already_has_vacancy(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {"123": {"ts": NOW_TS}})
    _write_journal(root, [{"id": "123", "name": "Python-разработчик", "ts": NOW_TS}])

    got = review.resolve_review({"id": "123", "account": "main", "action": "not_applied", "ts": NOW_TS})

    assert got == (409, {"ok": False, "error": "already_applied",
                         "message": "Вакансия уже в журнале откликов — снять резерв нельзя"})
    assert list(attempts.recoveries()) == ["123"]
    assert len(store.applied_log()) == 1


def test_not_applied_refuses_when_confirmation_receipt_exists(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {
        "123": {"ts": NOW_TS, "receipt": _receipt("123", ts=NOW_TS),
                "drop_form": False, "target": 1},
    })

    got = review.resolve_review({"id": "123", "account": "main", "action": "not_applied", "ts": NOW_TS})

    assert got == (409, {"ok": False, "error": "receipt_present",
                         "message": "Клик уже подтверждён, локальная запись прервана — "
                                    "завершите подтверждение"})
    assert list(attempts.recoveries()) == ["123"]
    assert store.applied_log() == []


@pytest.mark.parametrize("action", ["applied", "not_applied"])
def test_busy_profile_lock_refuses_without_partial_writes(
        review_env: tuple[Path, dict[str, Any]], action: str) -> None:
    root, state = review_env
    state["locked"] = True
    _write_json(root / "apply_attempts.json", {"123": {"ts": NOW_TS}})

    got = review.resolve_review({"id": "123", "account": "main", "action": action,
                                 "ts": NOW_TS})

    assert got == (409, {"ok": False, "error": "locked",
                         "message": "Профиль занят другим прогоном — повторите позже"})
    assert list(attempts.recoveries()) == ["123"]
    assert store.applied_log() == []
    assert store.marks() == {}
    assert not (root / "apply_quota.json").exists()


def test_manual_confirm_of_yesterday_reservation_keeps_yesterday_journal_and_today_quota(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    """Вчерашний резерв не становится сегодняшним откликом в журнале и квоте."""
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {"123": {"ts": YESTERDAY_TS}})
    _write_json(root / "apply_quota.json", {"date": datetime.date.today().isoformat(), "count": 5})

    got = review.resolve_review({"id": "123", "account": "main", "action": "applied",
                                 "ts": YESTERDAY_TS})

    assert got == (200, {"ok": True, "account": "main", "id": "123",
                         "action": "applied", "changed": True, "already_applied": False})
    assert store.applied_log() == [{
        "id": "123", "name": "", "url": "https://hh.ru/vacancy/123", "via": "hh",
        "status": "applied", "ts": YESTERDAY_TS, "employer": "", "account": "main",
    }]
    assert store.applied_today() == 5               # цель today+1 не ставилась
    assert attempts.recoveries() == {}
    assert store.marks() == {"123": "applied"}


def test_receipt_from_yesterday_does_not_raise_today_quota(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env
    _write_json(root / "apply_attempts.json", {
        "123": {"ts": YESTERDAY_TS, "receipt": _receipt("123", ts=YESTERDAY_TS),
                "drop_form": False, "target": 9},
    })
    _write_json(root / "apply_quota.json", {"date": datetime.date.today().isoformat(), "count": 5})

    got = review.resolve_review({"id": "123", "account": "main", "action": "applied",
                                 "ts": YESTERDAY_TS})

    assert got == (200, {"ok": True, "account": "main", "id": "123",
                         "action": "applied", "changed": True, "already_applied": False})
    assert store.applied_log()[0]["ts"] == YESTERDAY_TS
    assert store.applied_today() == 5
    assert attempts.recoveries() == {}


@pytest.mark.parametrize("action", ["applied", "not_applied"])
def test_stale_tab_reservation_generation_is_refused(
        review_env: tuple[Path, dict[str, Any]], action: str) -> None:
    """Старая вкладка показывает старый ts — новый резерв того же id не трогаем."""
    root, _ = review_env
    old_ts = NOW_TS
    new_ts = "2026-12-16T13:00:00+00:00"
    _write_json(root / "apply_attempts.json", {"123": {"ts": new_ts}})

    got = review.resolve_review({"id": "123", "account": "main", "action": action,
                                 "ts": old_ts})

    assert got == (409, {"ok": False, "error": "stale",
                         "message": "Резерв уже другой — обновите список сверки"})
    assert attempts.recoveries() == {"123": {"ts": new_ts}}
    assert store.applied_log() == []
    assert store.marks() == {}
    assert not (root / "apply_quota.json").exists()


def test_after_not_applied_a_new_reservation_needs_a_fresh_ts(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env
    new_ts = "2026-12-16T13:00:00+00:00"
    _write_json(root / "apply_attempts.json", {"123": {"ts": NOW_TS}})
    assert review.resolve_review({"id": "123", "account": "main", "action": "not_applied",
                                  "ts": NOW_TS})[0] == 200
    _write_json(root / "apply_attempts.json", {"123": {"ts": new_ts}})

    got = review.resolve_review({"id": "123", "account": "main", "action": "not_applied",
                                 "ts": NOW_TS})

    assert got == (409, {"ok": False, "error": "stale",
                         "message": "Резерв уже другой — обновите список сверки"})
    assert attempts.recoveries() == {"123": {"ts": new_ts}}


# ── Проверка тела и чужие профили ──
@pytest.mark.parametrize("payload, expected", [
    ({}, (400, {"ok": False, "error": "bad_payload",
                "message": "Нужны id, account, action и ts"})),
    ({"id": "1", "account": "main"}, (400, {"ok": False, "error": "bad_payload",
                                            "message": "Нужны id, account, action и ts"})),
    ({"id": "1", "account": "main", "action": "confirm", "ts": NOW_TS},
     (400, {"ok": False, "error": "bad_action", "message": "action — applied или not_applied"})),
    ({"id": "1", "account": "main", "action": "applied", "ts": NOW_TS, "name": "из браузера"},
     (400, {"ok": False, "error": "bad_payload", "message": "Лишние поля в запросе сверки"})),
    ({"id": "1", "account": "ghost", "action": "applied", "ts": NOW_TS},
     (404, {"ok": False, "error": "not_found", "message": "Профиль не найден"})),
])
def test_resolve_rejects_malformed_payload_and_unknown_profile(
        review_env: tuple[Path, dict[str, Any]], payload: dict[str, Any],
        expected: tuple[int, dict[str, Any]]) -> None:
    _, state = review_env

    assert review.resolve_review(payload) == expected
    assert state["calls"] == 0


def test_resolve_returns_404_for_unknown_reservation_without_writes(
        review_env: tuple[Path, dict[str, Any]]) -> None:
    root, _ = review_env

    got = review.resolve_review({"id": "777", "account": "main", "action": "applied", "ts": NOW_TS})

    assert got == (404, {"ok": False, "error": "not_found",
                         "message": "Резерв на вакансию не найден"})
    assert not (root / "apply_attempts.json").exists()
    assert store.applied_log() == []


def test_other_account_resolution_uses_isolated_command_and_only_identity_fields(
        review_env: tuple[Path, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    root, state = review_env
    _account_folder(root, "acc2", "Резюме B")
    captured: dict[str, Any] = {}
    child_answer = {"status": 200, "body": {"ok": True, "account": "acc2", "id": "9",
                                            "action": "applied", "changed": True,
                                            "already_applied": False}}

    class _Proc:
        returncode = 0
        stdout = json.dumps(child_answer, ensure_ascii=False)
        stderr = ""

    def fake_run(cmd: list[str], **kwargs: Any) -> _Proc:
        captured["cmd"] = cmd
        captured.update(kwargs)
        return _Proc()

    monkeypatch.setattr(review.subprocess, "run", fake_run)

    got = review.resolve_review({"id": "9", "account": "acc2", "action": "applied", "ts": NOW_TS})

    assert got == (200, child_answer["body"])
    assert captured["cmd"] == [sys.executable, "-m", "hrwork.application.review"]
    assert captured["env"]["HR_ACCOUNT"] == "acc2"
    assert captured["env"]["PYTHONIOENCODING"] == "utf-8"
    assert captured["input"] == ('{"id": "9", "account": "acc2", "action": "applied", '
                                 '"ts": "2026-12-16T12:00:00+00:00"}')
    assert captured["cwd"] == str(review.BASE_DIR)
    assert captured["text"] is True
    assert captured["capture_output"] is True
    assert state["calls"] == 0                      # глобальные пути/лок сервера не тронуты
    assert not (root / "apply_attempts.json").exists()
    assert not (root / "applied_log.jsonl").exists()


def test_other_account_failure_of_isolated_command_is_reported(
        review_env: tuple[Path, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = review_env
    _account_folder(root, "acc2", "Резюме B")

    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "traceback"

    monkeypatch.setattr(review.subprocess, "run", lambda *a, **k: _Proc())

    got = review.resolve_review({"id": "9", "account": "acc2", "action": "applied", "ts": NOW_TS})

    assert got == (500, {"ok": False, "error": "account_command_failed",
                         "message": "Не удалось выполнить операцию профиля"})
