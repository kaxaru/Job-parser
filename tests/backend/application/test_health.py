"""Health history storage, whitelist and agreement tests.  """
import asyncio
import json
from types import SimpleNamespace

from hrwork.application import collect, health, vacancy_history
from hrwork.domain.parsing import build_vacancy
from hrwork.domain.schedule import Schedule
from hrwork.infrastructure.storage import (
    JsonVacancyRepository,
    VacancyRecord,
    files,
    run_status,
)


def _report(total: int, *, status: str = "ok", saved: bool = True,
            finished_at: str = "2026-12-15T11:20:00+00:00",
            started_at: str = "2026-12-15T11:00:00+00:00") -> dict:
    return {
        "schema": 1,
        "started_at": started_at,
        "finished_at": finished_at,
        "status": status,
        "force": False,
        "saved": saved,
        "total": total,
        "cache_before": {"collected_at": 1000.0, "count": total - 1},
        "degraded": ["hirify"] if status == "degraded" else [],
        "sources": {
            "hh": {"status": "ok", "fresh": total, "prior": total - 1, "carried": 0,
                   "total": total, "enriched": 1, "duration_s": 2.5, "error": None},
        },
    }


def _description() -> dict:
    return {"total": 5, "described": 3,
            "by_source": {"hh": {"total": 4, "described": 2},
                          "hirify": {"total": 1, "described": 1}}}


def _paths(tmp_path, monkeypatch):
    run_path = tmp_path / "collect_run.json"
    meta_path = tmp_path / "cache_meta.json"
    monkeypatch.setattr(run_status, "COLLECT_RUN_FILE", run_path)
    monkeypatch.setattr(files, "META_FILE", meta_path)
    # `collect.run_collect` пишет ещё и историю изменений вакансий: только в tmp_path.
    monkeypatch.setattr(vacancy_history, "HISTORY_FILE", tmp_path / "vacancy_history.json")
    return run_path, meta_path


def _record(vid: str, source: str, html: str, enriched: bool) -> VacancyRecord:
    vac = build_vacancy(
        vid=vid, name="Dev", city="", city_id="", salary=None, experience=None,
        schedule=Schedule.REMOTE, detect_text="Dev", employer="Acme",
        created_at=None, published_at=None, responses=None, source=source,
    )
    return VacancyRecord(vacancy=vac, url="https://example.test/" + vid,
                         description_html=html, sig=vid, enriched=enriched)


class _FakeSource:
    def __init__(self, records):
        self.records = records
        self.name = "fake"

    async def collect(self):
        return list(self.records)


def test_history_is_bounded_and_only_keeps_whitelisted_fields(tmp_path, monkeypatch):
    _paths(tmp_path, monkeypatch)
    description = _description()
    description["secret"] = "SECRET-DESC"
    description["by_source"]["hh"]["secret"] = "SECRET-BY-SOURCE"
    for index in range(run_status.HISTORY_LIMIT + 5):
        report = _report(index + 1, finished_at=f"2026-12-15T11:{index:02d}:00+00:00")
        report["cookies"] = "SECRET-REPORT"
        report["sources"]["hh"]["cookie_header"] = "SECRET-SOURCE"
        run_status.save_collect_run(report, description=description)

    runs = run_status.load_collect_history()
    assert len(runs) == run_status.HISTORY_LIMIT
    assert [runs[0]["total"], runs[-1]["total"]] == [6, 55]
    assert runs[0]["finished_at"] == "2026-12-15T11:05:00+00:00"
    assert runs[-1]["finished_at"] == "2026-12-15T11:54:00+00:00"
    assert set(runs[0]) == {"started_at", "finished_at", "status", "force", "saved",
                            "total", "degraded", "sources", "description"}
    assert set(runs[0]["sources"]["hh"]) == {
        "status", "fresh", "prior", "carried", "total", "enriched", "duration_s", "error"}
    assert runs[0]["description"] == {
        "total": 5, "described": 3,
        "by_source": {"hh": {"total": 4, "described": 2},
                      "hirify": {"total": 1, "described": 1}},
    }
    text = run_status.history_path().read_text(encoding="utf-8")
    assert "SECRET" not in text


def test_health_history_whitelists_report_and_profiles(tmp_path, monkeypatch):
    _run_path, meta_path = _paths(tmp_path, monkeypatch)
    report = _report(12, status="degraded")
    report["cookies"] = "SECRET-REPORT"
    report["sources"]["hh"]["cookie_header"] = "SECRET-SOURCE"
    run_status.save_collect_run(report, description=_description())
    meta_path.write_text(json.dumps({"collected_at": 1_770_878_400.0}), encoding="utf-8")
    monkeypatch.setattr(health.crm, "accounts", lambda **_kw: [
        {"code": "main", "label": "основной", "session": "ok",
         "session_checked": "2026-12-15T09:00:00+00:00", "applied": 3, "today": 1,
         "window24": 2, "window_cap": 45,
         "window_free_at": "2026-12-16T09:00:00+00:00",
         "last_applied": "2026-12-15T08:00:00+04:00",
         "last_sync": "2026-12-15T05:00:00+00:00", "secret": "SECRET-PROFILE"},
        {"code": "acc2", "label": "резюме B", "session": "expired",
         "session_checked": "2026-12-15T08:00:00+00:00", "applied": 0, "today": 0,
         "window24": 0, "window_cap": 45, "window_free_at": None,
         "last_applied": None, "last_sync": "2026-12-15T06:00:00+00:00"},
    ])

    payload = health.health_history(now=1_770_878_400.0 + 5 * 3600)

    assert (payload["schema"], payload["status"], payload["collected_at"],
            payload["cache_age_hours"]) == (1, "degraded", 1_770_878_400.0, 5.0)
    assert payload["generated_at"] == "2026-02-12T11:40:00+00:00"
    assert payload["last_success"] == {"finished_at": None, "status": None}
    assert payload["last_saved"] == {"finished_at": "2026-12-15T11:20:00+00:00",
                                     "status": "degraded"}
    assert payload["description"] == {
        "available": True, "total": 5, "described": 3, "ratio": 0.6,
        "by_source": {"hh": {"total": 4, "described": 2, "ratio": 0.5},
                      "hirify": {"total": 1, "described": 1, "ratio": 1.0}},
    }
    assert set(payload) == {"schema", "generated_at", "status", "collected_at",
                            "cache_age_hours", "last_success", "last_saved", "current",
                            "description", "history", "profiles", "sync", "profiles_error"}
    assert set(payload["current"]) == {"status", "started_at", "finished_at", "force",
                                       "saved", "total", "cache_before", "degraded",
                                       "sources", "last_error"}
    assert payload["current"]["sources"]["hh"]["described"] == 2
    assert payload["current"]["sources"]["hh"]["description_ratio"] == 0.5
    assert set(payload["current"]["sources"]["hh"]) == {
        "status", "fresh", "prior", "carried", "total", "enriched", "duration_s",
        "error", "described", "description_ratio"}
    assert set(payload["profiles"][0]) == {
        "code", "label", "session", "session_checked", "applied", "today", "window24",
        "window_cap", "window_free_at", "last_applied", "last_sync"}
    assert payload["sync"] == {
        "last_sync": "2026-12-15T06:00:00+00:00",
        "by_account": {"main": "2026-12-15T05:00:00+00:00",
                       "acc2": "2026-12-15T06:00:00+00:00"},
    }
    assert "SECRET" not in json.dumps(payload, ensure_ascii=False)


def test_health_history_tolerates_absent_old_data(tmp_path, monkeypatch):
    _paths(tmp_path, monkeypatch)
    monkeypatch.setattr(health.crm, "accounts", lambda **_kw: [])

    payload = health.health_history(now=1_770_878_400.0)

    assert payload["status"] == "unknown"
    assert (payload["collected_at"], payload["cache_age_hours"]) == (None, None)
    assert payload["last_success"] == {"finished_at": None, "status": None}
    assert payload["last_saved"] == {"finished_at": None, "status": None}
    assert payload["current"] == {
        "status": "unknown", "started_at": None, "finished_at": None, "force": None,
        "saved": None, "total": None,
        "cache_before": {"collected_at": None, "count": None},
        "degraded": [], "sources": {}, "last_error": None,
    }
    assert payload["description"] == {
        "available": False, "total": None, "described": None, "ratio": None,
        "by_source": {},
    }
    assert payload["history"] == []
    assert payload["profiles"] == []
    assert payload["sync"] == {"last_sync": None, "by_account": {}}
    assert payload["profiles_error"] is None


def test_last_success_is_only_ok_saved_while_last_saved_allows_degraded(tmp_path, monkeypatch):
    _paths(tmp_path, monkeypatch)
    run_status.save_collect_run(
        _report(10, status="ok", finished_at="2026-12-15T10:00:00+00:00"))
    run_status.save_collect_run(
        _report(11, status="degraded", finished_at="2026-12-15T11:00:00+00:00"))
    run_status.save_collect_run(
        _report(11, status="failed", saved=False,
                finished_at="2026-12-15T12:00:00+00:00"))
    monkeypatch.setattr(health.crm, "accounts", lambda **_kw: [])

    payload = health.health_history(now=1_770_878_400.0)

    assert payload["status"] == "failed"
    assert payload["last_success"] == {"finished_at": "2026-12-15T10:00:00+00:00",
                                       "status": "ok"}
    assert payload["last_saved"] == {"finished_at": "2026-12-15T11:00:00+00:00",
                                     "status": "degraded"}
    assert [entry["status"] for entry in payload["history"]] == [
        "failed", "degraded", "ok"]


def test_collect_history_counts_real_description_data_not_enriched_flag(tmp_path, monkeypatch):
    _run_path, _meta_path = _paths(tmp_path, monkeypatch)
    raw_path = tmp_path / "vacancies_raw.json"
    monkeypatch.setattr(files, "RAW_FILE", raw_path)
    records = [
        _record("f1", "fake", "<p>full</p>", True),
        _record("f2", "fake", "<p>tldr</p>", False),
        _record("f3", "fake", "", True),
        _record("f4", "fake", "   ", False),
        _record("f5", "fake", "<p>short</p>", False),
    ]
    source = _FakeSource(records)
    monkeypatch.setattr(collect, "SOURCES", ["fake"])
    monkeypatch.setattr(collect, "vacancy_repository", lambda: JsonVacancyRepository(raw_path))
    monkeypatch.setattr(collect, "get_source", lambda name, proxies=(): source)
    monkeypatch.setattr(collect, "load_proxies", lambda: SimpleNamespace(enabled=False))

    asyncio.run(collect.run_collect(force=True))

    entry = run_status.load_collect_history()[-1]
    assert entry["sources"]["fake"]["enriched"] == 2
    assert entry["sources"]["fake"]["total"] == 5
    assert entry["description"] == {
        "total": 5, "described": 3,
        "by_source": {"fake": {"total": 5, "described": 3}},
    }


def test_health_history_ignores_extra_fields_written_to_history_file(tmp_path, monkeypatch):
    _paths(tmp_path, monkeypatch)
    extra = {"status": "ok", "saved": True,
             "finished_at": "2026-12-15T11:00:00+00:00", "secret": "LEAK",
             "sources": {"hh": {"fresh": 7, "carried": 2, "secret": "LEAK"}},
             "description": {"total": 7, "described": 5, "secret": "LEAK",
                             "by_source": {"hh": {"total": 7, "described": 5,
                                                  "secret": "LEAK"}}}}
    run_status.history_path().write_text(
        json.dumps({"schema": 1, "runs": [extra]}), encoding="utf-8")
    monkeypatch.setattr(health.crm, "accounts", lambda **_kw: [])

    payload = health.health_history(now=1_770_878_400.0)

    assert "LEAK" not in json.dumps(payload, ensure_ascii=False)
    assert payload["last_success"] == {"finished_at": "2026-12-15T11:00:00+00:00",
                                       "status": "ok"}
    assert payload["description"]["described"] == 5
    assert payload["description"]["by_source"]["hh"] == {
        "total": 7, "described": 5, "ratio": 0.7143}
    assert set(payload["history"][0]["sources"]["hh"]) == {
        "status", "fresh", "prior", "carried", "total", "enriched", "duration_s",
        "error", "described", "description_ratio"}


def test_profiles_failure_is_reported_not_raised(tmp_path, monkeypatch):
    _paths(tmp_path, monkeypatch)

    def boom(**_kw):
        raise RuntimeError("no profile dirs")

    monkeypatch.setattr(health.crm, "accounts", boom)

    payload = health.health_history(now=1_770_878_400.0)

    assert payload["profiles"] == []
    assert payload["sync"] == {"last_sync": None, "by_account": {}}
    assert payload["profiles_error"] == "RuntimeError: no profile dirs"


def test_corrupt_report_and_history_are_treated_as_missing(tmp_path, monkeypatch):
    run_path, _meta_path = _paths(tmp_path, monkeypatch)
    run_path.write_text('{"status": "ok"', encoding="utf-8")
    run_status.history_path().write_text('{"runs": [', encoding="utf-8")
    monkeypatch.setattr(health.crm, "accounts", lambda **_kw: [])

    payload = health.health_history(now=1_770_878_400.0)

    assert payload["status"] == "unknown"
    assert payload["current"]["sources"] == {}
    assert payload["history"] == []
