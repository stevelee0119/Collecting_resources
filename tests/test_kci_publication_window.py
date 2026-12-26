"""KCI 의 발행일 기준 예외 — 늦게 등록된 논문은 받고, 오래된·이미 받은 논문은 거릅니다."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from src.discovery import Pipeline
from src.models import RunType

from .test_domestic_sources import _KciClient, _kci_record, _kci_xml


def _record(article_id: str, title: str, year: str, month: str) -> str:
    return _kci_record(article_id, title, year, month).replace("klr.2026.74.1", f"klr.{article_id}")


NOVEMBER = _record("ART1", "군사법원의 재판권에 관한 소고", "2026", "11")
DECEMBER = _record("ART2", "군사재판의 공개 원칙 연구", "2026", "12")
SEPTEMBER = _record("ART3", "군형법상 항명죄의 해석", "2026", "09")
JUNE = _record("ART4", "군사경찰 수사권의 연혁", "2026", "06")
LAST_YEAR = _record("ART5", "군검사 제도의 비교법적 검토", "2025", "12")


@pytest.fixture
def monthly_run(settings, repo, monkeypatch):
    """지정한 날에 정기 실행을 돌리고, 새로 저장된 KCI 논문 제목을 돌려줍니다."""
    monkeypatch.setenv("KCI_API_KEY", "k")

    def run(day: date, previous: date, *indexed: str) -> set[str]:
        before = {r.title_original for r in repo.all_resources()}
        pipeline = Pipeline(settings, repo)
        source = next(s for s in settings.sources.enabled() if s.source_id == "kci")
        pipeline._clients["kci"] = _KciClient(_kci_xml(*indexed))
        pipeline.download_enabled = False
        monkeypatch.setattr(pipeline, "_prepare_resolvers", lambda sources: None)  # 외부 조회 없음
        monkeypatch.setattr(repo, "last_successful_run", lambda *a: datetime(previous.year, previous.month, previous.day))
        monkeypatch.setattr(repo, "has_any_run", lambda: True)
        report = pipeline.run(RunType.DAILY_INCREMENTAL, until=day, only_sources=[source.source_id])
        after = {r.title_original for r in repo.all_resources()}
        assert report.sources[0].new_resources == len(after - before)
        run.last = report.sources[0]
        return after - before

    return run


def test_late_indexed_issues_are_collected_once(monthly_run):
    # 1월 1일: 지난 실행 전에 발행됐지만 그 뒤에 등록된 11월호가 들어옵니다.
    assert monthly_run(date(2027, 1, 1), date(2026, 12, 21), NOVEMBER) == {"군사법원의 재판권에 관한 소고"}
    # 2월 1일: 1월에 등록된 12월호만 새 자료이고, 이미 받은 11월호는 중복입니다.
    assert monthly_run(date(2027, 2, 1), date(2027, 1, 1), NOVEMBER, DECEMBER) == {"군사재판의 공개 원칙 연구"}
    assert monthly_run.last.duplicates == 1
    # 3월 1일: 새로 등록된 것이 없으면 아무것도 새로 들어오지 않습니다.
    assert monthly_run(date(2027, 3, 1), date(2027, 2, 1), NOVEMBER, DECEMBER) == set()


def test_old_issues_stay_out(monthly_run):
    # 120일 기준: 1월 1일에는 9월호까지 받고, 그 전은 받지 않습니다.
    collected = monthly_run(date(2027, 1, 1), date(2026, 12, 21), SEPTEMBER, JUNE, LAST_YEAR)
    assert collected == {"군형법상 항명죄의 해석"}
    # 2월 1일에는 9월호도 기준 밖입니다.
    assert monthly_run(date(2027, 2, 1), date(2027, 1, 1), SEPTEMBER, JUNE, LAST_YEAR) == set()


def test_only_kci_and_prism_have_an_exception(settings):
    days = {
        s.source_id: s.max_publication_age_days
        for s in settings.sources.sources if getattr(s, "max_publication_age_days", None) is not None
    }
    assert days == {"kci": 120, "prism": 365}
