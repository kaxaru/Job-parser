"""Канбан собеседований (IDEA.7): контракт `board` / `update`.

Проверяется пользовательское поведение, а не внутренности: этапы, снимок вакансии,
частичное обновление с поколением `rev`, явное удаление, сохранность карточки без кеша,
отказ на повреждённом файле и один победитель при одновременной правке.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from hrwork.application import kanban

T0 = "2026-12-16T10:00:00+00:00"
T1 = "2026-12-16T11:00:00+00:00"
T2 = "2026-12-16T12:00:00+00:00"

STAGE_CODES = ["saved", "applied", "screening", "interview", "offer", "rejected"]
STAGE_LABELS = ["Сохранено", "Отклик отправлен", "Скрининг", "Собеседование", "Оффер", "Отказ"]


def _vacancy(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "139559473",
        "name": "Python-разработчик",
        "employer": "Ромашка",
        "url": "https://hh.ru/vacancy/139559473",
        "source": "hh",
    }
    payload.update(overrides)
    return payload


def _add(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"action": "add", "vacancy": _vacancy()}
    payload.update(overrides)
    return payload


def _update(rev: int, patch: dict[str, Any], vid: str = "139559473") -> dict[str, Any]:
    return {"action": "update", "id": vid, "rev": rev, "patch": patch}


def _remove(rev: int, vid: str = "139559473") -> dict[str, Any]:
    return {"action": "remove", "id": vid, "rev": rev}


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def board_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "kanban.json"
    monkeypatch.setattr(kanban, "KANBAN_FILE", path)
    return path


def _clock(monkeypatch: pytest.MonkeyPatch, *stamps: str) -> None:
    values = iter(stamps)
    monkeypatch.setattr(kanban, "_now", lambda: next(values))


def test_empty_board_returns_stage_catalog(board_file: Path) -> None:
    # Контракт: этапы и подписи задаёт Python; фронт не держит второй словарь.
    payload = kanban.board()

    assert [stage["code"] for stage in payload["stages"]] == STAGE_CODES
    assert [stage["label"] for stage in payload["stages"]] == STAGE_LABELS
    assert payload["cards"] == []
    assert payload["updated_at"] == ""
    assert payload["warnings"] == []
    assert not board_file.exists()


def test_add_snapshots_vacancy_without_cache(board_file: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    _clock(monkeypatch, T0)

    status, body = kanban.update(_add())

    assert status == 200
    assert body["created"] is True
    card = body["card"]
    assert card["id"] == "139559473"
    assert card["rev"] == 0
    assert card["stage"] == "saved"
    assert card["name"] == "Python-разработчик"
    assert card["employer"] == "Ромашка"
    assert card["url"] == "https://hh.ru/vacancy/139559473"
    assert card["source"] == "hh"
    assert card["created_at"] == T0
    assert card["updated_at"] == T0
    assert card["stage_changed_at"] == T0
    # board не читает репозиторий: карточка остаётся и со снимком, и без вакансии в кеше
    assert kanban.board()["cards"] == [card]


def test_add_is_idempotent_and_does_not_overwrite_existing_card(board_file: Path) -> None:
    assert kanban.update(_add())[0] == 200
    assert kanban.update(_update(0, {"notes": "позвонить"}))[0] == 200

    status, body = kanban.update(_add(notes="другая заметка"))

    assert status == 200
    assert body["created"] is False
    assert body["card"]["notes"] == "позвонить"
    assert body["card"]["rev"] == 1


def test_update_changes_only_given_fields_and_moves_stage_time(
        board_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clock(monkeypatch, T0, T1, T2)
    assert kanban.update(_add())[0] == 200

    status, body = kanban.update(_update(0, {"notes": "ждём ответ", "contacts": "Ирина, @irina"}))
    assert status == 200
    card = body["card"]
    assert card["rev"] == 1
    assert card["notes"] == "ждём ответ"
    assert card["contacts"] == "Ирина, @irina"
    assert card["stage"] == "saved"
    assert card["created_at"] == T0
    assert card["updated_at"] == T1
    assert card["stage_changed_at"] == T0

    status, body = kanban.update(_update(1, {"stage": "interview"}))
    assert status == 200
    card = body["card"]
    assert card["rev"] == 2
    assert card["stage"] == "interview"
    assert card["stage_changed_at"] == T2
    assert card["notes"] == "ждём ответ"


def test_stale_revision_is_rejected_and_returns_current_card(board_file: Path) -> None:
    assert kanban.update(_add())[0] == 200
    assert kanban.update(_update(0, {"notes": "первая вкладка"}))[0] == 200

    status, body = kanban.update(_update(0, {"notes": "старая вкладка"}))

    assert status == 409
    assert body["error"] == "stale"
    assert body["card"]["rev"] == 1
    assert body["card"]["notes"] == "первая вкладка"
    assert kanban.board()["cards"][0]["notes"] == "первая вкладка"


def test_remove_requires_matching_revision_and_is_explicit(board_file: Path) -> None:
    assert kanban.update(_add())[0] == 200
    assert kanban.update(_update(0, {"notes": "важное"}))[0] == 200

    status, body = kanban.update(_remove(0))
    assert status == 409
    assert body["error"] == "stale"
    assert kanban.board()["cards"][0]["notes"] == "важное"

    status, body = kanban.update(_remove(1))
    assert status == 200
    assert body == {"removed": "139559473"}
    assert kanban.board()["cards"] == []


def test_old_tab_cannot_delete_recreated_card(board_file: Path) -> None:
    assert kanban.update(_add())[0] == 200
    assert kanban.update(_remove(0))[0] == 200
    assert kanban.update(_add(notes="новое собеседование"))[0] == 200
    assert kanban.update(_remove(0))[0] == 409
    assert kanban.board()["cards"][0]["notes"] == "новое собеседование"


def test_invalid_notes_never_get_replaced_with_empty_text(board_file: Path) -> None:
    _write(board_file, {"version": 1, "cards": {"other": {
        "rev": 0, "stage": "saved", "notes": ["важное"]}}})
    before = board_file.read_bytes()
    assert kanban.update(_add())[0] == 500
    assert board_file.read_bytes() == before


def test_concurrent_updates_with_same_revision_have_one_winner(board_file: Path) -> None:
    assert kanban.update(_add())[0] == 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(kanban.update, _update(0, {"notes": "A"}))
        second = pool.submit(kanban.update, _update(0, {"notes": "B"}))
        outcomes = [first.result(), second.result()]

    assert sorted(status for status, _ in outcomes) == [200, 409]
    winner = next(body["card"]["notes"] for status, body in outcomes if status == 200)
    assert kanban.board()["cards"][0]["notes"] == winner


def test_corrupt_file_is_reported_and_never_overwritten(board_file: Path) -> None:
    broken = '{"cards": {"139559473": {'
    board_file.write_text(broken, encoding="utf-8")

    payload = kanban.board()
    assert payload["cards"] == []
    assert "не прочитан" in payload["error"]

    status, body = kanban.update(_add())
    assert status == 500
    assert body["error"] == "kanban_unreadable"
    assert board_file.read_text(encoding="utf-8") == broken


def test_wrong_document_shape_is_corrupt(board_file: Path) -> None:
    _write(board_file, [])

    payload = kanban.board()
    assert payload["cards"] == []
    assert payload["error"] == "kanban.json: ожидался объект"
    assert kanban.update(_add())[0] == 500


def test_malformed_card_is_skipped_on_read_but_blocks_write(board_file: Path) -> None:
    good = {
        "rev": 0, "stage": "saved", "name": "Живая", "employer": "", "url": "",
        "source": "", "notes": "", "contacts": "", "salary_expectation": "",
        "next_step_at": "", "next_step": "", "created_at": T0, "updated_at": T0,
        "stage_changed_at": T0,
    }
    _write(board_file, {"version": 1, "cards": {"good": good, "bad": ["не карточка"]}})
    original = board_file.read_text(encoding="utf-8")

    payload = kanban.board()
    assert [card["id"] for card in payload["cards"]] == ["good"]
    assert payload["warnings"] == ["карточка bad: bad card"]

    status, body = kanban.update(_add())
    assert status == 500
    assert body["error"] == "kanban_unreadable"
    assert board_file.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("payload, message", [
    ({"action": "move"}, "unknown action"),
    ({"action": "add", "vacancy": None}, "expected vacancy object"),
    ({"action": "add", "vacancy": _vacancy(id="")}, "bad id"),
    ({"action": "add", "vacancy": _vacancy(id="12 34")}, "bad id"),
    ({"action": "add", "vacancy": _vacancy(), "stage": "dream"}, "bad stage"),
    ({"action": "update", "id": "139559473", "patch": {}}, "bad rev"),
    ({"action": "update", "id": "139559473", "rev": 0, "patch": []}, "expected patch object"),
    ({"action": "update", "id": "139559473", "rev": 0, "patch": {"stage": "dream"}}, "bad stage"),
    ({"action": "update", "id": "139559473", "rev": 0,
      "patch": {"next_step_at": "20.12.2026"}}, "bad next_step_at"),
    ({"action": "update", "id": "139559473", "rev": 0,
      "patch": {"unknown": "x"}}, "unknown patch field: unknown"),
    ({"action": "remove", "id": "139559473"}, "bad rev"),
])
def test_bad_payload_returns_400(board_file: Path, payload: dict[str, Any],
                                 message: str) -> None:
    status, body = kanban.update(payload)

    assert status == 400
    assert body["error"] == message
    assert not board_file.exists()


def test_next_step_date_and_control_characters(board_file: Path) -> None:
    assert kanban.update(_add(next_step_at="2026-12-20",
                              notes="первая\x00строка\r\nвторая"))[0] == 200

    card = kanban.board()["cards"][0]
    assert card["next_step_at"] == "2026-12-20"
    assert card["notes"] == "первая строка\nвторая"


def test_unsafe_url_is_not_stored(board_file: Path) -> None:
    assert kanban.update(_add(vacancy=_vacancy(url="javascript:alert(1)")))[0] == 200

    assert kanban.board()["cards"][0]["url"] == ""


def test_board_sorts_by_stage_then_next_step(board_file: Path) -> None:
    _write(board_file, {"version": 1, "cards": {
        "late": {"rev": 0, "stage": "saved", "next_step_at": "2026-12-25"},
        "soon": {"rev": 0, "stage": "saved", "next_step_at": "2026-12-18"},
        "offer": {"rev": 0, "stage": "offer", "next_step_at": ""},
    }})

    assert [card["id"] for card in kanban.board()["cards"]] == ["soon", "late", "offer"]
