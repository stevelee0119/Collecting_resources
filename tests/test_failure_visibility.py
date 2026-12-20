"""수집 실패 가시성 테스트.

"신규 자료 없음"과 "수집 고장"이 구분되어야 합니다. Connector 는 질의 단위 실패를
삼키고 다음 질의로 넘어가므로, 삼킨 실패가 소스·실행 상태와 알림까지 전달되는지 확인합니다.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import date, datetime, timedelta

import pytest

from src.connectors import CONNECTOR_REGISTRY
from src.connectors.crossref import CrossrefConnector
from src.discovery import Pipeline
from src.models import Query, RawItem, RunReport, RunType, SourceRunReport
from src.notifier.email_notifier import EmailNotifier
from src.notifier.templates import render_email

from .test_pipeline import StubConnector, stub_source


class FlakyConnector(StubConnector):
    """질의 실패를 삼키는 실제 Connector 의 동작을 흉내 냅니다."""

    connector_id = "flaky"
    fail_queries = 0
    items: list[dict] = []

    def discover(self, since: date, until: date, queries: Sequence[Query]) -> Iterator[RawItem]:
        for _ in range(self.fail_queries):
            self.note_query_failed("ConnectError: 네트워크에 연결할 수 없습니다")
        yield from super().discover(since, until, queries)


@pytest.fixture
def flaky(settings, monkeypatch):
    monkeypatch.setitem(CONNECTOR_REGISTRY, "flaky", FlakyConnector)
    settings.sources.sources = [stub_source(source_id="flaky", connector="flaky")]
    FlakyConnector.fail_queries = 0
    FlakyConnector.items = []
    return settings


def _run(settings, repo, *, dry_run: bool = False, **kwargs) -> RunReport:
    with Pipeline(settings, repo) as pipeline:
        return pipeline.run(
            RunType.BACKFILL, since=date(2026, 1, 1), dry_run=dry_run, **kwargs,
        )


def _status(repo, run_id: str) -> str:
    row = repo._conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    return row["status"]


ITEM = {"id": "flaky:1", "title": "Military court evidence study", "abstract": "군사법원 증거능력"}


def test_all_queries_failing_marks_source_and_run_failed(flaky, repo):
    FlakyConnector.fail_queries = 3
    report = _run(flaky, repo)

    assert [s.source_id for s in report.broken_sources] == ["flaky"]
    assert "질의 3건" in report.broken_sources[0].error_message
    assert report.status == "FAILED"
    assert _status(repo, report.run_id) == "FAILED"
    errors = repo._conn.execute("SELECT COUNT(*) AS n FROM errors").fetchone()["n"]
    assert errors == 1


def test_no_results_without_failures_is_success(flaky, repo):
    report = _run(flaky, repo)
    assert report.status == "SUCCEEDED"
    assert not report.failed_sources


def test_partial_query_failure_is_reported_but_keeps_results(flaky, repo):
    FlakyConnector.fail_queries = 2
    FlakyConnector.items = [ITEM]
    report = _run(flaky, repo)

    assert report.new_count == 1
    assert not report.broken_sources
    assert [s.source_id for s in report.degraded_sources] == ["flaky"]
    assert report.status == "PARTIAL"


def test_real_connector_records_swallowed_failure(flaky, repo, monkeypatch):
    """실제 Crossref Connector 가 HTTP 실패를 삼키면서도 기록을 남기는지 확인합니다."""
    flaky.sources.sources = [
        stub_source(source_id="crossref", connector="crossref", query_language="en")
    ]

    def boom(self, url, **kwargs):
        raise ConnectionError("차단됨")

    from src.http_client import PoliteClient

    monkeypatch.setattr(PoliteClient, "get_json", boom)
    monkeypatch.setitem(CONNECTOR_REGISTRY, "crossref", CrossrefConnector)
    report = _run(flaky, repo)

    assert report.status == "FAILED"
    assert report.broken_sources[0].error_code == "DISCOVERY_FAILED"


def test_unconfigured_sources_are_not_failures():
    report = RunReport(run_type=RunType.DAILY_INCREMENTAL, started_at=datetime.now())
    report.sources.append(SourceRunReport(source_id="nkis", error_code="CREDENTIAL_MISSING"))
    report.sources.append(SourceRunReport(source_id="doaj"))

    assert not report.broken_sources
    assert len(report.unconfigured_sources) == 1
    assert report.status == "PARTIAL"


def test_failed_run_does_not_advance_incremental_baseline(flaky, repo):
    """전부 실패한 실행을 기준점으로 삼으면 그 기간이 다음 조회에서 빠집니다."""
    FlakyConnector.fail_queries = 1
    _run(flaky, repo)
    assert repo.last_successful_run() is None
    assert repo.has_any_run() is False

    FlakyConnector.fail_queries = 0
    _run(flaky, repo)
    assert repo.last_successful_run() is not None
    assert repo.has_any_run() is True


def test_stale_running_run_is_closed_on_next_start(flaky, repo):
    old = RunReport(
        run_type=RunType.DAILY_INCREMENTAL,
        started_at=datetime.now() - timedelta(days=1),
    )
    repo.start_run(old)  # 종료 기록 없이 남은 실행 (PC 종료 등)

    _run(flaky, repo)
    assert _status(repo, old.run_id) == "ABORTED"


def test_crash_marks_run_failed(flaky, repo, monkeypatch):
    def crash(self, *args, **kwargs):
        raise RuntimeError("예상하지 못한 오류")

    monkeypatch.setattr(Pipeline, "_run_source", crash)
    with pytest.raises(RuntimeError):
        _run(flaky, repo)
    row = repo._conn.execute("SELECT status, finished_at FROM runs").fetchone()
    assert row["status"] == "FAILED"
    assert row["finished_at"]


# ---------------------------------------------------------------------------
# 알림
# ---------------------------------------------------------------------------

def _failed_report() -> RunReport:
    report = RunReport(
        run_type=RunType.DAILY_INCREMENTAL, started_at=datetime.now(),
        since=date(2026, 12, 16), until=date(2026, 12, 19),
    )
    report.sources.append(
        SourceRunReport(
            source_id="crossref", source_name="Crossref",
            error_code="DISCOVERY_FAILED", error_message="질의 12건이 실패했고 받은 자료가 없습니다",
        )
    )
    return report


def _notifier(app_config) -> EmailNotifier:
    app_config.raw["notification"]["enabled"] = True
    app_config.raw["notification"]["send_when_empty"] = False
    notifier = EmailNotifier(app_config)
    notifier.sender = "a@example.org"
    notifier.receiver = "b@example.org"
    notifier.attach_excel = False
    return notifier


def test_failure_is_flagged_in_subject_and_body(app_config):
    report = _failed_report()
    message = _notifier(app_config).build_message(report, [], collected_on=date(2026, 12, 19))

    assert "[수집 실패]" in message["Subject"]
    html = render_email(report, card_resources=[], listed_resources=[], collected_on=date(2026, 12, 19))
    assert "수집에 실패했습니다" in html
    assert "수집 실패 소스 (1건)" in html


def test_failure_is_sent_even_in_silent_mode(app_config, monkeypatch):
    notifier = _notifier(app_config)
    sent: list = []
    monkeypatch.setattr(notifier, "_send_smtp", lambda message: sent.append(message) or True)

    assert notifier.send(_failed_report(), []) is True
    assert len(sent) == 1


def test_unconfigured_only_stays_silent_in_silent_mode(app_config):
    report = RunReport(run_type=RunType.DAILY_INCREMENTAL, started_at=datetime.now())
    report.sources.append(SourceRunReport(source_id="nkis", error_code="CREDENTIAL_MISSING"))
    assert _notifier(app_config).send(report, []) is False


# ---------------------------------------------------------------------------
# HTTP 200 으로 오는 오류·해석 불가 응답
# ---------------------------------------------------------------------------

def test_law_api_auth_error_is_not_read_as_empty_result():
    from src.connectors.law_openapi import LawApiError, _parse_law_xml

    body = (
        '<?xml version="1.0" encoding="UTF-8"?><Response>'
        "<result>사용자 정보 검증에 실패하였습니다.</result>"
        "<msg>OPEN API 호출 시 사용자 검증을 위하여 정확한 서버장비의 IP주소 및 도메인주소를 등록해 주세요.</msg>"
        "</Response>"
    ).encode()
    with pytest.raises(LawApiError, match="검증에 실패"):
        _parse_law_xml(body)


class UnreadableConnector(StubConnector):
    connector_id = "unreadable"

    def normalize(self, raw):
        return None


def test_source_fails_when_no_record_can_be_parsed(settings, repo, monkeypatch):
    monkeypatch.setitem(CONNECTOR_REGISTRY, "unreadable", UnreadableConnector)
    settings.sources.sources = [stub_source(source_id="unreadable", connector="unreadable")]
    UnreadableConnector.items = [{"id": "x:1", "resrchNm": "제목"}, {"id": "x:2", "resrchNm": "제목"}]
    report = _run(settings, repo)

    assert report.status == "FAILED"
    message = report.broken_sources[0].error_message
    assert "2건을 한 건도 해석하지 못했습니다" in message
    assert "resrchNm" in message


def test_dry_run_and_scoped_runs_do_not_become_the_baseline(flaky, repo):
    """탐색만 한 실행·일부 소스만 돌린 실행은 증분 기준점이 아닙니다."""
    report = _run(flaky, repo, dry_run=True)
    assert _status(repo, report.run_id) == "DRY_RUN"
    assert repo.has_any_run() is False

    report = _run(flaky, repo, only_sources=["flaky"])
    assert _status(repo, report.run_id) == "SUCCEEDED:SCOPED"
    assert repo.last_successful_run() is None


def test_run_with_no_sources_is_failed(flaky, repo):
    report = _run(flaky, repo, only_sources=["does_not_exist"])
    assert report.status == "FAILED"


def test_item_processing_failure_makes_run_partial(flaky, repo, monkeypatch):
    FlakyConnector.items = [ITEM]

    def boom(self, *args, **kwargs):
        raise RuntimeError("처리 오류")

    monkeypatch.setattr(Pipeline, "_process_item", boom)
    report = _run(flaky, repo)
    assert report.status == "PARTIAL"
    assert report.degraded_sources[0].warning_message


def test_unsent_resources_are_carried_into_the_next_briefing(flaky, repo):
    """발송에 실패한 실행의 자료는 다음 브리핑에 다시 실려야 합니다."""
    FlakyConnector.items = [ITEM]
    first = _run(flaky, repo)
    assert first.new_count == 1
    repo.log_alert(
        run_id=first.run_id, channel="email", recipient="b@example.org",
        subject="", item_count=1, status="FAILED", detail="SMTP",
    )

    pending = repo.unsent_resources()
    assert [r.resource_id for r in pending] == [first.resources[0].resource_id]

    repo.mark_alerted([r.resource_id for r in pending])
    assert repo.unsent_resources() == []


def test_resources_of_runs_without_failed_alert_are_not_carried(flaky, repo):
    FlakyConnector.items = [ITEM]
    _run(flaky, repo)  # 발송을 시도하지 않은 실행(--no-notify 등)
    assert repo.unsent_resources() == []


# ---------------------------------------------------------------------------
# 접속이 안 되는 소스: 빨리 포기하고, 마지막에 한 번 더 시도
# ---------------------------------------------------------------------------

class RecoveringConnector(FlakyConnector):
    """첫 시도에서는 서버가 응답하지 않다가 다음 시도에서 회복되는 소스."""

    connector_id = "recovering"
    attempts = 0
    recover_on = 2

    def discover(self, since: date, until: date, queries: Sequence[Query]) -> Iterator[RawItem]:
        type(self).attempts += 1
        if type(self).attempts < type(self).recover_on:
            self.note_query_failed("ConnectTimeout: timed out")
            return
        yield from StubConnector.discover(self, since, until, queries)


@pytest.fixture
def recovering(settings, monkeypatch):
    monkeypatch.setitem(CONNECTOR_REGISTRY, "recovering", RecoveringConnector)
    settings.sources.sources = [stub_source(source_id="recovering", connector="recovering")]
    settings.app.raw["run"]["retry_failed_sources"] = True
    settings.app.raw["run"]["download_enabled"] = False
    RecoveringConnector.attempts = 0
    RecoveringConnector.recover_on = 2
    RecoveringConnector.items = [ITEM]
    return settings


def test_failed_source_is_retried_at_the_end_and_recovers(recovering, repo):
    report = _run(recovering, repo)

    assert RecoveringConnector.attempts == 2
    assert report.broken_sources == []
    assert report.status == "SUCCEEDED"
    assert [s.new_resources for s in report.sources] == [1]


def test_source_that_stays_down_is_still_reported_as_failed(recovering, repo):
    RecoveringConnector.recover_on = 99
    report = _run(recovering, repo)

    assert RecoveringConnector.attempts == 2          # 재시도는 한 번만
    assert [s.source_id for s in report.broken_sources] == ["recovering"]
    assert report.status == "FAILED"


def test_unreachable_server_is_given_up_quickly(monkeypatch):
    """접속이 안 되는 서버는 요청당 한 번만 더 시도합니다 (기본 재시도 3회를 다 쓰지 않음)."""
    import httpx

    from src.http_client import PoliteClient

    client = PoliteClient(user_agent="t/1.0", rate_limit_rps=0, respect_robots=False, max_retries=3)
    calls = {"connect": 0, "read": 0}

    def unreachable(method, url, **kwargs):
        calls["connect"] += 1
        raise httpx.ConnectTimeout("timed out")

    def slow(method, url, **kwargs):
        calls["read"] += 1
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(client, "_sleep_backoff", lambda *a, **k: None)
    try:
        monkeypatch.setattr(client._client, "request", unreachable)
        with pytest.raises(httpx.ConnectTimeout):
            client.get("https://example.org/a")
        monkeypatch.setattr(client._client, "request", slow)
        with pytest.raises(httpx.ReadTimeout):
            client.get("https://example.org/b")
    finally:
        client.close()

    assert calls == {"connect": 2, "read": 4}
    assert client.connect_timeout == 10.0
