"""История изменения вакансии (IDEA.5): фактические появления, дельты, исчезновение.

Ожидаемые значения — литералы из спецификации (`docs/collect.md`, «История изменения
вакансии»): `T1`/`T2`/`T5` — моменты срезов, 180 дней хранения исчезнувшей записи и 20
последних событий заданы документом, а не вычислены из констант реализации.
"""
import asyncio
import json

import pytest

from hrwork.application import collect as collect_mod
from hrwork.application import vacancy_history
from hrwork.domain.models import Vacancy
from hrwork.domain.salary import Salary
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure import storage
from hrwork.infrastructure.storage import VacancyRecord, files, run_status

T1 = "2026-12-01T02:11:00+00:00"
T2 = "2026-12-02T02:11:00+00:00"
T5 = "2026-12-05T02:11:00+00:00"
RUR = "RUR"
VID = "135125416"
DEFAULT_SALARY = Salary(150000, 200000, RUR)


@pytest.fixture(autouse=True)
def history_path(tmp_path, monkeypatch):
    """Живой `data/vacancy_history.json` тесты не трогают."""
    path = tmp_path / "vacancy_history.json"
    monkeypatch.setattr(vacancy_history, "HISTORY_FILE", path)
    return path


def _vacancy(vid=VID, *, source="hh", salary=DEFAULT_SALARY,
             techs=("Python",), published_at=None):
    return Vacancy(id=vid, name="Python-разработчик", city="Москва", city_id="1",
                   salary=salary, experience=None, schedule=Schedule.REMOTE,
                   techs=list(techs), employer="НПП МетаСофт Про", source=source,
                   published_at=published_at)


def _history(vid=VID):
    return vacancy_history.history(vid)


# ─── Первое/последнее фактическое появление ─────────────────────────────────

def test_first_and_last_appearance_are_the_slices_that_actually_saw_the_vacancy():
    vacancy_history.record_run([_vacancy()], at=T1, absent_evidence_sources=["hh"])
    vacancy_history.record_run([_vacancy()], at=T5, absent_evidence_sources=["hh"])

    assert _history() == {
        "available": True,
        "id": VID,
        "source": "hh",
        "first_seen": T1,
        "last_seen": T5,
        "seen_runs": 2,
        "present": True,
        "gone_since": None,
        "salary": {"from": 150000, "to": 200000, "currency": RUR},
        "techs": ["Python"],
        "events": [],
    }


def test_vacancy_that_was_never_observed_reports_no_history():
    assert _history("greenhouse_7123456") == {
        "available": False, "id": "greenhouse_7123456"}


@pytest.mark.parametrize("vid, source", [
    ("135125416", "hh"),
    ("greenhouse_7123456", "greenhouse"),
    ("ashby_0f2c3d8e-6a4b-4c1d-9e7f-2b3a4c5d6e7f", "ashby"),
])
def test_string_ids_of_every_portal_are_supported_as_keys(vid, source):
    vacancy_history.record_run([_vacancy(vid=vid, source=source)], at=T1,
                               absent_evidence_sources=[source])

    entry = vacancy_history.history(vid)
    assert (entry["available"], entry["id"], entry["source"]) == (True, vid, source)


# ─── Дельты зарплаты и требований ───────────────────────────────────────────

def test_salary_change_keeps_old_and_new_bounds_in_the_delta():
    vacancy_history.record_run([_vacancy(salary=Salary(150000, 200000, RUR))], at=T1,
                               absent_evidence_sources=["hh"])
    vacancy_history.record_run([_vacancy(salary=Salary(180000, None, RUR))], at=T2,
                               absent_evidence_sources=["hh"])

    entry = _history()
    assert entry["salary"] == {"from": 180000, "to": None, "currency": RUR}
    assert entry["events"] == [{
        "at": T2,
        "kind": "salary",
        "from": {"from": 150000, "to": 200000, "currency": RUR},
        "to": {"from": 180000, "to": None, "currency": RUR},
    }]


def test_requirements_delta_names_added_and_removed_techs():
    vacancy_history.record_run([_vacancy(techs=("Python", "Django"))], at=T1,
                               absent_evidence_sources=["hh"])
    vacancy_history.record_run([_vacancy(techs=("Python", "Docker"))], at=T2,
                               absent_evidence_sources=["hh"])

    entry = _history()
    assert entry["techs"] == ["Python", "Docker"]
    assert entry["events"] == [{
        "at": T2, "kind": "requirements", "added": ["Docker"], "removed": ["Django"]}]


def test_unchanged_vacancy_does_not_grow_the_event_log():
    vacancy_history.record_run([_vacancy()], at=T1, absent_evidence_sources=["hh"])
    vacancy_history.record_run([_vacancy()], at=T2, absent_evidence_sources=["hh"])
    vacancy_history.record_run([_vacancy()], at=T5, absent_evidence_sources=["hh"])

    assert _history()["events"] == []


def test_tech_dictionary_change_is_not_reported_as_changed_requirements(history_path):
    vacancy_history.record_run([_vacancy(techs=("Python",))], at=T1,
                               absent_evidence_sources=["hh"])
    lines = history_path.read_text(encoding="utf-8").splitlines()
    header = json.loads(lines[0])
    header["detect_sig"] = "old-dictionary"
    lines[0] = json.dumps(header, ensure_ascii=False)
    history_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    vacancy_history.record_run([_vacancy(techs=("Python", "Docker"))], at=T2,
                               absent_evidence_sources=["hh"])

    entry = _history()
    assert entry["techs"] == ["Python", "Docker"]
    assert entry["events"] == []


def test_only_the_last_twenty_changes_are_kept():
    for index in range(26):
        at = f"2026-12-{index + 1:02d}T02:11:00+00:00"
        vacancy_history.record_run(
            [_vacancy(salary=Salary(100000 + index * 1000, None, RUR))], at=at,
            absent_evidence_sources=["hh"])

    entry = _history()
    assert len(entry["events"]) == 20
    assert entry["events"][0]["to"] == {"from": 106000, "to": None, "currency": RUR}
    assert entry["events"][-1]["to"] == {"from": 125000, "to": None, "currency": RUR}
    assert entry["salary"] == {"from": 125000, "to": None, "currency": RUR}


# ─── Исчезновение и повторная публикация ────────────────────────────────────

def test_absence_in_a_reliable_slice_is_gone():
    vacancy_history.record_run([_vacancy()], at=T1, absent_evidence_sources=["hh"])
    vacancy_history.record_run([], at=T2, absent_evidence_sources=["hh"])

    entry = _history()
    assert (entry["present"], entry["gone_since"], entry["last_seen"]) == (False, T2, T1)
    assert entry["events"] == [{"at": T2, "kind": "gone"}]


@pytest.mark.parametrize("evidence", [[], ["hirify"]])
def test_unreliable_or_foreign_source_slice_is_not_an_absence(evidence):
    # Срез упавшего/деградировавшего портала (источник не в списке достоверных) не значит,
    # что вакансия исчезла: перенос из прошлого кеша — не появление и не исчезновение.
    vacancy_history.record_run([_vacancy()], at=T1, absent_evidence_sources=["hh"])
    vacancy_history.record_run([], at=T2, absent_evidence_sources=evidence)

    entry = _history()
    assert (entry["present"], entry["gone_since"], entry["last_seen"]) == (True, None, T1)
    assert entry["events"] == []


def test_later_publication_date_is_a_republished_event():
    first = _vacancy(published_at="2026-11-20T10:00:00+03:00")
    second = _vacancy(published_at="2026-12-02T10:00:00+03:00")
    vacancy_history.record_run([first], at=T1, absent_evidence_sources=["hh"])
    vacancy_history.record_run([second], at=T2, absent_evidence_sources=["hh"])

    assert _history()["events"] == [{
        "at": T2, "kind": "republished",
        "from": "2026-11-20T10:00:00+03:00",
        "to": "2026-12-02T10:00:00+03:00",
    }]


@pytest.mark.parametrize("before, after", [
    (None, "2026-12-02T10:00:00+03:00"),                          # появилась из null
    ("2026-12-02T10:00:00+03:00", None),                          # портал перестал отдавать
    ("2026-12-02T10:00:00+03:00", "2026-12-02T10:00:00+03:00"),   # та же дата
    ("2026-12-02T10:00:00+03:00", "2026-11-20T10:00:00+03:00"),   # уехала назад
])
def test_publication_date_change_that_is_not_later_is_not_an_event(before, after):
    vacancy_history.record_run([_vacancy(published_at=before)], at=T1,
                               absent_evidence_sources=["hh"])
    vacancy_history.record_run([_vacancy(published_at=after)], at=T2,
                               absent_evidence_sources=["hh"])

    assert _history()["events"] == []


def test_return_after_absence_does_not_duplicate_back_with_republished():
    vacancy_history.record_run(
        [_vacancy(published_at="2026-11-20T10:00:00+03:00")], at=T1,
        absent_evidence_sources=["hh"])
    vacancy_history.record_run([], at=T2, absent_evidence_sources=["hh"])
    vacancy_history.record_run(
        [_vacancy(published_at="2026-12-05T10:00:00+03:00")], at=T5,
        absent_evidence_sources=["hh"])

    assert _history()["events"] == [
        {"at": T2, "kind": "gone"},
        {"at": T5, "kind": "back", "gone_days": 3},
    ]


def test_return_after_absence_is_a_republication_with_the_gap_in_days():
    vacancy_history.record_run([_vacancy()], at=T1, absent_evidence_sources=["hh"])
    vacancy_history.record_run([], at=T2, absent_evidence_sources=["hh"])
    vacancy_history.record_run([_vacancy()], at=T5, absent_evidence_sources=["hh"])

    entry = _history()
    assert (entry["present"], entry["gone_since"], entry["seen_runs"]) == (True, None, 2)
    assert entry["events"] == [
        {"at": T2, "kind": "gone"},
        {"at": T5, "kind": "back", "gone_days": 3},
    ]


# ─── Хранение: целостность, потолки, отсутствие полного снимка ──────────────

@pytest.mark.parametrize("broken", [
    '{"vacancies": ',
    "",                                   # пустой файл: валидная история всегда с заголовком
    "[]\n",
    '{"schema": 99}\n',                   # файл другой версии схемы
])
def test_corrupted_file_is_reported_and_never_rewritten(history_path, broken):
    history_path.write_text(broken, encoding="utf-8")

    assert _history() == {"available": False, "id": VID, "error": "unreadable"}
    assert vacancy_history.record_run(
        [_vacancy()], at=T1, absent_evidence_sources=["hh"]) is None
    assert history_path.read_text(encoding="utf-8") == broken


def test_duplicate_id_outside_current_run_blocks_rewrite(history_path):
    vacancy_history.record_run([_vacancy()], at=T1, absent_evidence_sources=["hh"])
    original = history_path.read_bytes()
    damaged = original + original.splitlines(keepends=True)[1]
    history_path.write_bytes(damaged)
    assert _history() == {"available": False, "id": VID, "error": "unreadable"}
    assert vacancy_history.record_run(
        [_vacancy("other")], at=T2, absent_evidence_sources=["hh"]) is None
    assert history_path.read_bytes() == damaged


def test_corrupted_entry_line_is_not_overwritten(history_path):
    vacancy_history.record_run([_vacancy()], at=T1, absent_evidence_sources=["hh"])
    history_path.write_text(history_path.read_text(encoding="utf-8") + "not-json\n",
                            encoding="utf-8")
    broken = history_path.read_text(encoding="utf-8")

    assert vacancy_history.record_run(
        [_vacancy()], at=T2, absent_evidence_sources=[]) is None
    assert history_path.read_text(encoding="utf-8") == broken
    assert list(history_path.parent.glob("vacancy_history.json.tmp")) == []


def test_gone_entry_is_dropped_after_180_days_but_unobserved_one_is_kept(history_path):
    # hh исчез 02.01, через 182 дня запись вытесняется. web3 всё это время «не наблюдался»
    # (его источник не достоверен), но НЕ исчез — такая запись остаётся.
    vacancy_history.record_run(
        [_vacancy("hh-1", source="hh"), _vacancy("web3-1", source="web3")],
        at="2026-01-01T00:00:00+00:00", absent_evidence_sources=["hh", "web3"])
    vacancy_history.record_run(
        [_vacancy("web3-1", source="web3")], at="2026-01-02T00:00:00+00:00",
        absent_evidence_sources=["hh"])
    vacancy_history.record_run(
        [_vacancy("web3-1", source="web3")], at="2026-07-03T00:00:00+00:00",
        absent_evidence_sources=["hh"])

    assert _history("hh-1") == {"available": False, "id": "hh-1"}
    kept = _history("web3-1")
    assert (kept["available"], kept["present"], kept["last_seen"]) == (
        True, True, "2026-07-03T00:00:00+00:00")


def test_file_keeps_only_history_not_a_snapshot_of_the_vacancy(history_path):
    vacancy_history.record_run([_vacancy()], at=T1, absent_evidence_sources=["hh"])

    lines = history_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2                    # заголовок + одна вакансия, не снимок кеша
    assert set(json.loads(lines[0])) == {"schema", "detect_sig", "updated_at"}
    assert set(json.loads(lines[1])) == {
        "id", "source", "first_seen", "last_seen", "seen_runs", "gone_since",
        "salary", "techs", "published_at", "events"}
    assert "description" not in history_path.read_text(encoding="utf-8")


# ─── Интеграция с прогоном сбора ────────────────────────────────────────────

class _Portal:
    def __init__(self, records):
        self.records = list(records)

    async def collect(self):
        return list(self.records)


class _Repo:
    """Кеш в памяти; meta пишется НАСТОЯЩАЯ — гейту нужна та же база, что и в проде."""

    def __init__(self):
        self._records = []

    def exists(self):
        return bool(self._records)

    def load(self):
        return list(self._records)

    def save(self, records, *, pre_dedup_by_source=None):
        self._records = list(records)
        files.save_meta(len(records), pre_dedup_by_source)


class _NoProxies:
    enabled = False
    size = 0


def _record(source, i):
    return VacancyRecord(vacancy=Vacancy(
        id=f"{source}-{i}", name=f"Python Developer {i}", city="Москва", city_id="1",
        salary=None, experience=None, schedule=Schedule.REMOTE,
        employer=f"Company {source} {i}", source=source))


def _batch(source, n):
    return [_record(source, i) for i in range(n)]


def _wire(tmp_path, monkeypatch, portals, repo):
    monkeypatch.setattr(files, "META_FILE", tmp_path / "cache_meta.json")
    monkeypatch.setattr(run_status, "COLLECT_RUN_FILE", tmp_path / "collect_run.json")
    monkeypatch.setattr(vacancy_history, "HISTORY_FILE", tmp_path / "vacancy_history.json")
    monkeypatch.setattr(collect_mod, "SOURCES", list(portals))
    # Пороги спецификации у держателя: гейт обязан сработать на 600 -> 0.
    monkeypatch.setattr(collect_mod, "COLLECT_MIN_RATIO", 0.5)
    monkeypatch.setattr(collect_mod, "COLLECT_SANITY_MIN", 500)
    monkeypatch.setattr(collect_mod, "vacancy_repository", lambda: repo)
    monkeypatch.setattr(collect_mod, "load_proxies", lambda *a, **k: _NoProxies())
    monkeypatch.setattr(collect_mod, "get_source", lambda name, proxies=(): portals[name])
    monkeypatch.setattr(storage, "cache_valid", lambda force=False: False)


def test_source_failure_after_a_healthy_slice_does_not_mark_vacancies_gone(
        tmp_path, monkeypatch):
    portals = {"hh": _Portal(_batch("hh", 600)), "web3": _Portal(_batch("web3", 600))}
    repo = _Repo()
    _wire(tmp_path, monkeypatch, portals, repo)

    first = asyncio.run(collect_mod.run_collect(force=False))
    assert vacancy_history.history("web3-0")["last_seen"] == first.finished_at

    portals["web3"].records = []          # портал упал/заблокировал: срез пуст
    second = asyncio.run(collect_mod.run_collect(force=False))

    assert second.sources["web3"].status == "degraded"
    assert vacancy_history.history("hh-0")["last_seen"] == second.finished_at
    after = vacancy_history.history("web3-0")
    assert (after["present"], after["gone_since"], after["last_seen"], after["events"]) == (
        True, None, first.finished_at, [])


def test_unsaved_runs_do_not_touch_history(tmp_path, monkeypatch):
    portals = {"hh": _Portal(_batch("hh", 5))}
    repo = _Repo()
    _wire(tmp_path, monkeypatch, portals, repo)
    path = tmp_path / "vacancy_history.json"

    asyncio.run(collect_mod.run_collect(force=False))
    before = path.read_bytes()

    portals["hh"].records = []            # ни одного источника -> RUN_FAILED, кеш не пишется
    failed = asyncio.run(collect_mod.run_collect(force=False))
    assert failed.status == "failed"
    assert path.read_bytes() == before

    monkeypatch.setattr(storage, "cache_valid", lambda force=False: True)
    skipped = asyncio.run(collect_mod.run_collect(force=False))
    assert skipped.status == "skipped"
    assert path.read_bytes() == before
