"""수집 파이프라인 (PRD v2.1 §6.1).

처리 순서:
 1. Scheduler 실행              2. Source Registry 에서 활성 소스 로드
 3. 소스별 공식 API/OAI/RSS 호출  4. 메타데이터 정규화
 5. 접근정책·라이선스 검사        6. DOI/공식 ID 기반 1차 중복 판별
 7. OA Resolver 실행             8. 다운로드 후보 URL 검증
 9. 허용된 원문만 다운로드        10. 파일 해시·텍스트 해시 계산
11. 문서 형식·무결성 검사        12. 주제 분류 및 중요도 산정
13. 주제별 최종 저장소로 이동     14. 일자별 Manifest 및 DB 기록
15. 요약 생성                   16. 이메일/메신저 브리핑 발송

소스별 실패가 전체 작업을 중단시키지 않습니다 (§16.3).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from ..classifier import RelevanceScorer, TopicClassifier
from ..config_loader import Settings, TopicRegistry
from ..connectors import (
    ConnectorContext,
    ConnectorError,
    SourceConnector,
    build_connector,
)
from ..connectors.core import CoreConnector
from ..connectors.crossref import CrossrefConnector, CrossrefResolver
from ..connectors.riss import RissConnector, is_riss_resource
from ..connectors.scienceon import ScienceOnConnector
from ..connectors.ssrn import SsrnConnector, is_ssrn_resource
from ..connectors.unpaywall import UnpaywallConnector
from ..database import Repository
from ..dedup import DedupVerdict, Deduplicator
from ..downloader import Downloader, OpenAccessResolver
from ..extractors import ExtractedText, TextExtractor
from ..http_client import SharedHostState, build_client, resolve_user_agent
from ..models import (
    DownloadPolicy,
    AccessMode,
    CandidateKind,
    ErrorCode,
    Resource,
    ResourceStatus,
    RunReport,
    RunType,
    SourceConfig,
    SourceRunReport,
)
from ..normalizers.normalize import text_sha256
from ..storage import Library, ManifestWriter, ResourceExporter
from ..summarizer import Summarizer, build_summarizer
from ..validators import FileValidator, LicenseValidator, LinkValidator, check_identity
from .query_expander import QueryExpander
from ..relevance import any_term_in_text, is_stale, max_publication_age_days

logger = logging.getLogger(__name__)

#: 연속 실패가 이 횟수를 넘으면 관리자 알림 대상 (§16.3)
FAILURE_ALERT_THRESHOLD = 5


@dataclass
class ProcessOutcome:
    """자료 1건 처리 결과."""

    resource: Resource | None = None
    outcome: str = "SKIPPED"


class Pipeline:
    """일일/월간 수집 전체를 조율합니다."""

    def __init__(self, settings: Settings, repo: Repository):
        self.settings = settings
        self.app = settings.app
        self.repo = repo

        self.expander = QueryExpander(settings.search_terms)
        self.classifier = TopicClassifier(
            settings.topics,
            min_confidence=float(self.app.get("classification.min_confidence", 0.25)),
            multi_topic_margin=float(self.app.get("classification.multi_topic_margin", 0.15)),
        )
        self.scorer = RelevanceScorer(self.app, settings.topics)
        self.library = Library(
            self.app.path("storage.library_dir", "data/library"),
            settings.topics,
            max_filename=int(self.app.get("storage.max_filename_length", 160)),
        )
        self.manifest = ManifestWriter(self.app.path("storage.manifest_dir", "data/manifests"))
        self.exporter = ResourceExporter(
            self.app.path("storage.csv_path", "data/metadata/list_download_resources.csv"),
            self.app.path("storage.excel_path", "data/metadata/list_download_resources.xlsx"),
        )
        self.downloader = Downloader(
            self.app.path("storage.staging_dir", "data/staging"),
            max_file_size_mb=int(self.app.get("download.max_file_size_mb", 200)),
            allowed_extensions=tuple(
                self.app.get("download.allowed_extensions", [".pdf", ".hwp", ".hwpx", ".docx"])
            ),
        )
        self.file_validator = FileValidator(
            min_size_bytes=int(self.app.get("download.min_file_size_bytes", 1024)),
            max_size_mb=int(self.app.get("download.max_file_size_mb", 200)),
        )
        self.license_validator = LicenseValidator()
        self.extractor = TextExtractor()
        self.summarizer: Summarizer = build_summarizer(self.app)
        self.deduplicator = Deduplicator(repo)

        self.download_enabled = bool(self.app.get("download.enabled", True))
        self.download_threshold = int(self.app.get("run.download_relevance_threshold", 55))
        self.summarize_threshold = int(self.app.get("run.summarize_relevance_threshold", 40))
        self.max_items = int(self.app.get("run.max_items_per_source", 200))
        self.quarantine_dir = self.app.path("storage.quarantine_dir", "data/quarantine")

        # 같은 호스트를 보는 소스들이 rate limit·robots 캐시·동일 요청 메모를
        # 공유합니다. 예: law.go.kr DRF 를 target 만 달리해 쓰는 law_go_kr / humanrights.
        self._shared_http = SharedHostState(
            user_agent=resolve_user_agent(self.app),
            memoize=bool(self.app.get("http.deduplicate_requests", True)),
        )
        self._clients: dict[str, object] = {}
        self._connectors: dict[str, SourceConnector] = {}
        self._oa_resolver: OpenAccessResolver | None = None
        self._crossref_resolver: CrossrefResolver | None = None

    # ==================================================================
    # 실행 진입점
    # ==================================================================
    def run(
        self,
        run_type: RunType = RunType.DAILY_INCREMENTAL,
        *,
        since: date | None = None,
        until: date | None = None,
        only_sources: list[str] | None = None,
        dry_run: bool = False,
    ) -> RunReport:
        window = self._resolve_window(run_type, since, until)
        # 최근에 발행된 자료만 다룹니다. 서지 DB 는 색인·수정 시점 기준으로 조회되기 때문에
        # 몇 년 전 자료가 "신규"로 섞여 들어옵니다. 과거 자료를 일부러 모으는
        # 백필(--backfill)에는 적용하지 않습니다.
        max_age = max_publication_age_days(self.settings.app)
        self._publication_cutoff = (
            window[1] - timedelta(days=max_age)
            if max_age > 0 and run_type != RunType.BACKFILL
            else None
        )
        self._window_until = window[1]
        report = RunReport(
            run_type=run_type,
            started_at=datetime.now(),
            since=window[0],
            until=window[1],
            dictionary_version=self.settings.search_terms.dictionary_version,
        )
        self.repo.start_run(report)
        self.repo.sync_sources(self.settings.sources.sources)
        self.repo.sync_topics(self.settings.topics.topics)

        logger.info(
            "=== 수집 시작 [%s] %s ~ %s (검색어사전 %s) ===",
            run_type.value,
            window[0].isoformat(),
            window[1].isoformat(),
            report.dictionary_version,
        )
        self._warn_missing_required_terms()

        try:
            sources = self._sources_for(run_type, only_sources)
            self._prepare_resolvers(sources)

            for source in sources:
                source_report = self._run_source(
                    source, window[0], window[1], report, dry_run=dry_run
                )
                report.sources.append(source_report)

            self._retry_failed_sources(sources, window, report, dry_run=dry_run)

            report.finished_at = datetime.now()

            if not dry_run:
                self._persist_outputs(report)
        except BaseException:
            # 중단·예외로 끝난 실행이 RUNNING 으로 남지 않게 합니다.
            report.finished_at = datetime.now()
            self.repo.finish_run(report, "FAILED")
            logger.exception("=== 수집이 예외로 중단되었습니다 ===")
            raise

        status = report.status
        # 증분 수집의 기준점은 "전체 소스를 기본 기간으로 실제 수집한 실행"이어야 합니다.
        # 탐색만 한 실행(dry-run)이나, 일부 소스만 돌렸거나 오늘까지 다루지 않은
        # 수동 실행이 기준점이 되면 그 실행이 다루지 않은 소스·기간이 다음 조회에서 빠집니다.
        if dry_run:
            recorded = "DRY_RUN"
        elif only_sources or (until and until < date.today()):
            recorded = f"{status}:SCOPED"
        else:
            recorded = status
        self.repo.finish_run(report, recorded)

        logger.log(
            logging.ERROR if status == "FAILED" else logging.INFO,
            "=== 수집 종료: 신규 %d건 / 수정 %d건 / 실패 %d개 · 일부실패 %d개 · 설정대기 %d개 (%s) ===",
            report.new_count,
            report.updated_count,
            len(report.broken_sources),
            len(report.degraded_sources),
            len(report.unconfigured_sources),
            status,
        )
        return report

    # ==================================================================
    # 소스 단위 처리
    # ==================================================================
    def _retry_failed_sources(self, sources, window, report: RunReport, *, dry_run: bool) -> None:
        """수집에 실패한 소스를 마지막에 한 번 더 시도합니다.

        서버가 잠시 응답하지 않았을 뿐이라면 다른 소스를 도는 동안 회복되는 경우가 많습니다.
        키·주소가 없어 대기 중인 소스는 다시 해도 같으므로 제외합니다.
        """
        if not bool(self.app.get("run.retry_failed_sources", True)):
            return
        failed = [r for r in report.sources if r.broken]
        if not failed:
            return
        by_id = {source.source_id: source for source in sources}
        wait = float(self.app.get("run.retry_failed_sources_wait_seconds", 120))
        logger.info(
            "실패한 소스 %d개를 %d초 뒤 다시 시도합니다: %s",
            len(failed), int(wait), ", ".join(r.source_id for r in failed),
        )
        if wait > 0:
            time.sleep(wait)
        for old in failed:
            source = by_id.get(old.source_id)
            if source is None:
                continue
            client = self._clients.get(source.source_id)
            breaker = getattr(client, "breaker", None)
            if breaker is not None:
                breaker.record_success()  # 차단 상태를 풀고 다시 시도
            retried = self._run_source(source, window[0], window[1], report, dry_run=dry_run)
            if retried.broken:
                logger.warning("[%s] 재시도도 실패했습니다.", source.source_id)
                continue
            logger.info("[%s] 재시도에서 수집에 성공했습니다.", source.source_id)
            report.sources[report.sources.index(old)] = retried

    def _run_source(
        self,
        source: SourceConfig,
        since: date,
        until: date,
        report: RunReport,
        *,
        dry_run: bool,
    ) -> SourceRunReport:
        result = SourceRunReport(source_id=source.source_id, source_name=source.name)
        logger.info("[%s] 수집 시작 (%s)", source.source_id, source.name)

        try:
            connector = self._connector_for(source)
        except ConnectorError as exc:
            return self._fail_source(result, source, report, exc.error_code, str(exc))

        if connector.passive:
            result.skipped_reason = "다른 소스가 발견한 자료를 흡수하는 소스입니다."
            logger.info("[%s] %s", source.source_id, result.skipped_reason)
            return result

        # 소스별 look-back 을 개별 적용합니다.
        source_since = min(since, until - timedelta(days=max(0, source.lookback_days - 1)))

        try:
            connector.reset_query_stats()
            # 발행일 하한을 지원하는 소스가 검색 단계에서부터 과거 자료를 거르도록 알려 줍니다.
            connector.publication_floor = self._cutoff_for(source)
            queries = connector.prepare_queries()
            raw_items = list(connector.discover(source_since, until, queries))
        except ConnectorError as exc:
            return self._fail_source(result, source, report, exc.error_code, str(exc))
        except Exception as exc:
            return self._fail_source(
                result, source, report, ErrorCode.DISCOVERY_FAILED.value, f"탐색 실패: {exc}"
            )

        # Connector 는 질의 단위 실패를 삼키고 다음 질의로 넘어갑니다. 실패가 있었는데
        # 받은 자료가 하나도 없다면 "신규 없음"이 아니라 "수집 실패"입니다.
        if connector.query_failures and not raw_items:
            code = (
                ErrorCode.API_RATE_LIMIT.value
                if "429" in connector.last_query_error
                else ErrorCode.DISCOVERY_FAILED.value
            )
            return self._fail_source(
                result, source, report, code,
                f"질의 {connector.query_failures}건이 실패했고 받은 자료가 없습니다 — "
                f"{connector.last_query_error}",
            )
        if connector.query_failures:
            result.query_failures = connector.query_failures
            result.warning_message = (
                f"질의 {connector.query_failures}건 실패(일부 누락 가능) — {connector.last_query_error}"
            )
            logger.warning("[%s] %s", source.source_id, result.warning_message)
            self.repo.log_error(
                run_id=report.run_id,
                source_id=source.source_id,
                error_code=ErrorCode.DISCOVERY_FAILED.value,
                message=result.warning_message,
            )

        result.discovered = len(raw_items)
        logger.info("[%s] %d건 탐색", source.source_id, len(raw_items))

        unreadable = 0
        for raw in raw_items:
            try:
                outcome = self._process_item(connector, raw, report, dry_run=dry_run)
                if outcome.outcome == "SKIPPED":
                    unreadable += 1
                elif outcome.outcome == "IRRELEVANT":
                    result.irrelevant += 1
                    continue
                elif outcome.outcome == "STALE":
                    result.stale += 1
                    continue
            except Exception as exc:
                logger.exception("[%s] 자료 처리 중 오류: %s", source.source_id, exc)
                self.repo.log_error(
                    run_id=report.run_id,
                    source_id=source.source_id,
                    error_code=ErrorCode.DISCOVERY_FAILED.value,
                    message=str(exc),
                )
                result.failed += 1
                continue

            self._tally(result, outcome, report)

        # 받은 레코드를 한 건도 해석하지 못했다면 응답 형식이 Connector 의 기대와
        # 다른 것입니다(API 개편·field_map 불일치). "신규 없음"으로 넘기지 않습니다.
        if raw_items and unreadable == len(raw_items):
            payload = raw_items[0].payload
            fields = ", ".join(sorted(map(str, payload))[:40]) if isinstance(payload, dict) else ""
            return self._fail_source(
                result, source, report, ErrorCode.DISCOVERY_FAILED.value,
                f"받은 {len(raw_items)}건을 한 건도 해석하지 못했습니다 — 응답 필드명이 설정과 "
                f"다를 수 있습니다. 응답 필드: {fields}",
            )

        if result.failed and not result.warning_message:
            result.warning_message = f"자료 {result.failed}건의 처리에 실패했습니다 (로그 참조)."

        self.repo.record_source_attempt(source.source_id, success=True)
        logger.info(
            "[%s] 완료 — 신규 %d / 수정 %d / 중복 %d / 다운로드 %d / 링크만 %d / "
            "무관 제외 %d / 과거 발행 제외 %d",
            source.source_id,
            result.new_resources,
            result.updated_resources,
            result.duplicates,
            result.downloaded,
            result.link_only,
            result.irrelevant,
            result.stale,
        )
        return result

    def _tally(self, result: SourceRunReport, outcome: ProcessOutcome, report: RunReport) -> None:
        resource = outcome.resource
        if outcome.outcome == "NEW":
            result.new_resources += 1
        elif outcome.outcome == "UPDATED":
            result.updated_resources += 1
        elif outcome.outcome == "DUPLICATE":
            result.duplicates += 1
        elif outcome.outcome == "FAILED":
            result.failed += 1

        if resource is None:
            return
        if resource.access_mode == AccessMode.DOWNLOADED:
            result.downloaded += 1
        elif resource.access_mode == AccessMode.LINK_ONLY:
            result.link_only += 1

        if outcome.outcome in ("NEW", "UPDATED"):
            report.resources.append(resource)

    def _fail_source(
        self,
        result: SourceRunReport,
        source: SourceConfig,
        report: RunReport,
        error_code: str,
        message: str,
    ) -> SourceRunReport:
        result.error_code = error_code
        result.error_message = message
        logger.warning("[%s] %s", source.source_id, message)
        self.repo.log_error(
            run_id=report.run_id,
            source_id=source.source_id,
            error_code=error_code,
            message=message,
        )
        failures = self.repo.record_source_attempt(source.source_id, success=False, reason=message)
        if failures >= FAILURE_ALERT_THRESHOLD:
            logger.error(
                "[%s] 연속 %d회 실패 — 소스를 일시 비활성화하고 관리자 확인이 필요합니다.",
                source.source_id,
                failures,
            )
        return result

    # ==================================================================
    # 자료 1건 처리 (§6.1 4~15단계)
    # ==================================================================
    def _is_irrelevant(self, resource: Resource, raw, source) -> bool:
        """키워드 검색으로 찾았지만 주제와 무관한 자료인지 판정합니다.

        버리는 조건은 셋 모두일 때입니다.
          1) 키워드 검색 결과다 (질의 없이 목록 전체를 받는 소스는 대상이 아님)
          2) 분류기가 어느 주제에도 넣지 못했다
          3) 그 자료를 찾은 질의어가 제목·초록·키워드 어디에도 없다
        분류는 안 됐지만 질의어가 실제로 들어 있는 자료는 '미분류_검토필요'로 남깁니다.
        `require_query_term: true` 인 소스는 2)를 보지 않고 1)·3)만으로 버립니다.
        """
        if not bool(self.settings.app.get("discovery.relevance_gate", True)):
            return False
        if getattr(source, "relevance_gate", True) is False:
            return False
        query = getattr(raw, "discovered_by_query", None)
        if query is None:
            return False
        # 전 분야 저장소(arXiv·Zenodo)는 분류 여부와 관계없이 질의어가 있어야 합니다. arXiv 는
        # 출처 사전분류로 항상 주제가 붙고, "LLM" 한 단어로도 08 로 분류되기 때문입니다.
        strict = getattr(source, "require_query_term", False) is True
        if not strict and resource.topic_primary != TopicRegistry.UNCLASSIFIED:
            return False
        text = " ".join(
            [resource.title_original, resource.abstract_original, " ".join(resource.keywords)]
        )
        terms = [*query.original_terms, *query.expanded_terms]
        return not any_term_in_text(terms, text)

    def _process_item(
        self, connector: SourceConnector, raw, report: RunReport, *, dry_run: bool
    ) -> ProcessOutcome:
        # 4) 메타데이터 정규화
        resource = connector.normalize(raw)
        if resource is None:
            return ProcessOutcome(outcome="SKIPPED")

        source = connector.config
        resource.source_id = source.source_id

        # 4') 발행일 확인 — 기준 기간보다 오래된 자료는 다루지 않습니다.
        cutoff = self._cutoff_for(source)
        if cutoff and is_stale(resource.publication_date, resource.source_registered_date, cutoff):
            return ProcessOutcome(outcome="STALE")

        # 5) 접근정책·라이선스 검사
        self.license_validator.apply(resource, source_download_policy=source.download_policy.value)

        # 접근정책이 복잡한 소스(SSRN·RISS)는 전용 정책으로 재정리 (§4.2 B, §4.4 H)
        policy_connector = self._policy_connector_for(resource, connector)
        if policy_connector is not connector and hasattr(policy_connector, "adopt"):
            resource = policy_connector.adopt(resource)

        # DOI 기준 서지 보강 (Crossref 를 기준축으로 사용)
        if self._crossref_resolver and resource.doi and source.source_id != "crossref":
            resource = self._crossref_resolver.enrich(resource)
            # 보강으로 발행일이 채워졌을 수 있으므로 다시 확인합니다.
            if cutoff and is_stale(
                resource.publication_date, resource.source_registered_date, cutoff
            ):
                return ProcessOutcome(outcome="STALE")

        # 6) DOI/공식 ID 기반 1차 중복 판별
        dedup = self.deduplicator.check_metadata(resource)
        if dedup.verdict == DedupVerdict.DUPLICATE and dedup.existing:
            # 같은 자료를 다른 출처에서 찾은 경우 URL 만 보존 (§11.2)
            self.deduplicator.merge_sources(resource, dedup.existing)
            if not dry_run and self._fill_missing_document(
                dedup.existing, resource, connector, report
            ):
                return ProcessOutcome(resource=dedup.existing, outcome="UPDATED")
            self.repo.add_run_item(
                report.run_id,
                source.source_id,
                "DUPLICATE",
                resource_id=dedup.existing.resource_id,
                detail=f"matched_by={dedup.matched_by}",
            )
            return ProcessOutcome(resource=dedup.existing, outcome="DUPLICATE")

        if dedup.verdict == DedupVerdict.NEW_VERSION and dedup.existing:
            self.deduplicator.link_version(resource, dedup.existing)
            resource.status = ResourceStatus.UPDATED
        else:
            resource.status = ResourceStatus.NEW

        resource.first_seen_at = resource.first_seen_at or datetime.now()
        resource.last_seen_at = datetime.now()

        # 12-a) 1차 분류·점수 — 다운로드 대상 선별에 사용 (§6.3 3차 우선순위 필터)
        self.classifier.apply(resource)
        self.scorer.score(resource)

        # 12-a') 주제 적합성 확인 — 무관한 검색 결과는 저장·다운로드하지 않습니다.
        if self._is_irrelevant(resource, raw, source):
            return ProcessOutcome(outcome="IRRELEVANT")

        extracted: ExtractedText | None = None

        if not dry_run:
            # 7~11) OA 탐색 → 정책검사 → 다운로드 → 해시 → 무결성 검사
            extracted = self._acquire_fulltext(resource, policy_connector, report)

            # 12-b) 원문을 확보했으면 본문을 반영해 재분류·재채점
            if extracted and not extracted.failed:
                self.classifier.apply(resource, extracted.text)
                self.scorer.score(resource)

            # 13) 주제별 최종 저장소로 이동
            self._store_if_downloaded(resource)

        # 15) 요약 생성
        if resource.relevance_score >= self.summarize_threshold:
            try:
                self.summarizer.apply(resource, extracted)
            except Exception as exc:
                logger.warning("요약 생성 실패 (%s): %s", resource.best_title()[:40], exc)
                self.repo.log_error(
                    run_id=report.run_id,
                    source_id=source.source_id,
                    resource_id=resource.resource_id,
                    error_code=ErrorCode.SUMMARY_FAILED.value,
                    message=str(exc),
                )

        if resource.access_mode == AccessMode.PENDING:
            resource.access_mode = AccessMode.LINK_ONLY

        # 14) DB 기록 — files 는 resources 를 참조하므로 자료를 먼저 저장합니다.
        if not dry_run:
            self._save(resource, extracted, report, source.source_id)

        return ProcessOutcome(resource=resource, outcome=resource.status.value)

    def _save(
        self, resource: Resource, extracted: ExtractedText | None, report: RunReport, source_id: str
    ) -> None:
        """자료·파일·전문색인·실행기록을 저장합니다."""
        self.repo.save_resource(resource)
        if resource.access_mode == AccessMode.DOWNLOADED and resource.file_path:
            final_path = Path(resource.file_path)
            self.repo.register_file(
                file_sha256=resource.file_sha256,
                resource_id=resource.resource_id,
                file_path=resource.file_path,
                file_size=resource.file_size,
                content_type="",
                extension=final_path.suffix,
            )
            self.repo.add_run_item(
                report.run_id,
                source_id,
                "DOWNLOADED",
                resource_id=resource.resource_id,
            )
        if extracted and extracted.text:
            self.repo.index_fulltext(resource, extracted.text)
        self.repo.add_run_item(
            report.run_id,
            source_id,
            resource.status.value,
            resource_id=resource.resource_id,
            detail=f"score={resource.relevance_score} topic={resource.topic_primary}",
        )

    def _fill_missing_document(
        self,
        existing: Resource,
        incoming: Resource,
        connector: SourceConnector,
        report: RunReport,
    ) -> bool:
        """이미 등록됐지만 링크만 있는 자료(법령·KCI 논문)에 본문을 채웁니다."""
        if (
            not (connector.builds_document or connector.refills_documents)
            or existing.source_id != connector.config.source_id
            or existing.access_mode != AccessMode.LINK_ONLY
            or existing.file_path
        ):
            return False
        known_oa_url = existing.oa_url
        extracted = self._acquire_fulltext(existing, connector, report)
        if existing.access_mode != AccessMode.DOWNLOADED:
            # 파일은 못 받았어도 무료로 열리는 페이지를 새로 알았으면 주소는 남깁니다.
            if existing.oa_url != known_oa_url:
                self.repo.save_resource(existing)
            return False
        existing.error_code = existing.error_message = ""
        if connector.builds_document:
            existing.topic_primary = incoming.topic_primary
        self.classifier.apply(existing, extracted.text if extracted else "")
        self.scorer.score(existing)
        self._store_if_downloaded(existing)
        self.summarizer.apply(existing, extracted)
        existing.status = ResourceStatus.UPDATED
        existing.last_seen_at = datetime.now()
        self._save(existing, extracted, report, existing.source_id)
        return True

    # ==================================================================
    # 원문 확보 (§6.1 7~11단계)
    # ==================================================================
    def _acquire_fulltext(
        self, resource: Resource, connector: SourceConnector, report: RunReport
    ) -> ExtractedText | None:
        if not self.download_enabled:
            resource.access_mode = AccessMode.LINK_ONLY
            return None

        # 관련성이 낮은 자료는 원문을 받지 않고 링크만 보존합니다 (§6.3).
        if resource.relevance_score < self.download_threshold:
            resource.access_mode = AccessMode.LINK_ONLY
            return None

        # 7) 다운로드 후보 결정 — Connector 우선, 없으면 OA Resolver
        candidate = connector.resolve_download(resource)
        if candidate is None and self._oa_resolver:
            candidate = self._oa_resolver.resolve(resource)
        elif (
            candidate is not None
            and not candidate.is_open_access
            and self._oa_resolver
            and connector.config.download_policy == DownloadPolicy.OA_ONLY
        ):
            # 소스가 준 링크는 오픈액세스 여부를 알 수 없지만(출판사 링크 등),
            # 다른 곳에 확인된 오픈액세스 사본이 있을 수 있습니다.
            candidate = self._oa_resolver.resolve(resource) or candidate
        if candidate is None:
            resource.access_mode = AccessMode.LINK_ONLY
            return None

        # 정책 검사 (§7.1, §7.2)
        decision = connector.check_access_policy(candidate)
        if not decision.allowed:
            logger.info("[%s] 링크 보존: %s", resource.source_id, decision.reason)
            resource.access_mode = AccessMode.LINK_ONLY
            self.repo.log_error(
                run_id=report.run_id,
                source_id=resource.source_id,
                resource_id=resource.resource_id,
                error_code=decision.error_code or ErrorCode.POLICY_BLOCKED.value,
                message=decision.reason,
                url=candidate.url,
            )
            return None

        # 8) 후보 URL 검증 (1~2단계)
        # 공식 API 응답으로 문서를 만드는 소스는 검증할 파일 주소가 없습니다.
        if not connector.builds_document:
            client = self._client_for(connector.config)
            link_validator = LinkValidator(client)
            access = link_validator.validate_access(candidate.url)
            if not access.valid:
                logger.info("[%s] 링크 검증 실패: %s", resource.source_id, access.reason)
                resource.access_mode = AccessMode.LINK_ONLY
                resource.error_code = access.error_code
                resource.error_message = access.reason
                self.repo.log_error(
                    run_id=report.run_id,
                    source_id=resource.source_id,
                    resource_id=resource.resource_id,
                    error_code=access.error_code,
                    message=access.reason,
                    url=candidate.url,
                )
                return None

            body = str(access.details.get("body", ""))
            if body:
                match = link_validator.validate_match(
                    resource, body, str(access.details.get("final_url", ""))
                )
                if not match.valid:
                    logger.info("[%s] 자료 일치 확인 실패: %s", resource.source_id, match.reason)
                    resource.access_mode = AccessMode.LINK_ONLY
                    resource.error_code = match.error_code
                    resource.error_message = match.reason
                    return None
                # HTML 이 돌아왔다면 원문 파일이 아니므로 링크로 보존합니다.
                if candidate.kind == CandidateKind.LANDING_PAGE:
                    resource.access_mode = AccessMode.LINK_ONLY
                    return None

        # 9) 다운로드
        connector.attach_downloader(self.downloader)
        result = connector.download(candidate)
        if not result.success:
            logger.info("[%s] 다운로드 실패: %s", resource.source_id, result.error_message)
            resource.access_mode = AccessMode.LINK_ONLY
            resource.error_code = result.error_code
            resource.error_message = result.error_message
            self.repo.log_error(
                run_id=report.run_id,
                source_id=resource.source_id,
                resource_id=resource.resource_id,
                error_code=result.error_code,
                message=result.error_message,
                url=candidate.url,
            )
            return None

        # 11) 문서 형식·무결성 검사
        validation = self.file_validator.validate(
            result.staged_path, content_type=result.content_type
        )
        if not validation.valid:
            if validation.details.get("quarantine"):
                self.downloader.quarantine(result.staged_path, self.quarantine_dir)
                resource.status = ResourceStatus.QUARANTINED
            else:
                self.downloader.discard(result.staged_path)
            logger.info("[%s] 파일 검증 실패: %s", resource.source_id, validation.reason)
            resource.access_mode = AccessMode.LINK_ONLY
            resource.error_code = validation.error_code
            resource.error_message = validation.reason
            self.repo.log_error(
                run_id=report.run_id,
                source_id=resource.source_id,
                resource_id=resource.resource_id,
                error_code=validation.error_code,
                message=validation.reason,
                url=candidate.url,
            )
            return None

        # 10) 파일 해시 — 동일 binary 는 다시 저장하지 않습니다 (§11.2)
        resource.file_sha256 = result.file_sha256
        resource.file_size = result.file_size
        resource.download_url = candidate.url

        content_dup = self.deduplicator.check_content(resource)
        if content_dup.verdict == DedupVerdict.DUPLICATE and content_dup.existing:
            self.downloader.discard(result.staged_path)
            self.deduplicator.merge_sources(resource, content_dup.existing)
            resource.access_mode = AccessMode.LINK_ONLY
            resource.file_path = content_dup.existing.file_path
            resource.error_code = ErrorCode.DUPLICATE_FILE.value
            resource.error_message = (
                f"동일 파일이 이미 보관되어 있습니다 ({content_dup.matched_by})."
            )
            logger.info("[%s] 동일 파일 중복 — 재저장하지 않습니다.", resource.source_id)
            return None

        # 텍스트 추출 (§13)
        extracted = self.extractor.extract(result.staged_path)

        # 받은 파일이 그 자료가 맞는지 확인
        if connector.verifies_identity:
            identity = check_identity(resource, extracted, candidate.known_titles)
            if not identity.valid:
                self.downloader.discard(result.staged_path)
                logger.info("[%s] 다른 문서로 판단: %s", resource.source_id, identity.reason)
                # 버린 파일의 해시가 남으면 나중에 온 진짜 원문을 중복으로 잘못 봅니다.
                resource.file_sha256 = resource.download_url = ""
                resource.file_size = 0
                resource.access_mode = AccessMode.LINK_ONLY
                resource.error_code = identity.error_code
                resource.error_message = identity.reason
                self.repo.log_error(
                    run_id=report.run_id,
                    source_id=resource.source_id,
                    resource_id=resource.resource_id,
                    error_code=identity.error_code,
                    message=identity.reason,
                    url=candidate.url,
                )
                return None
            if identity.details.get("basis") == "unreadable" and not extracted.failed:
                extracted.failed = True
                extracted.reason = identity.reason
        if extracted.failed:
            resource.text_extract_failed = True
            if extracted.needs_ocr:
                logger.info("[%s] 스캔본 추정 — OCR 후보로 표시합니다.", resource.source_id)
            self.repo.log_error(
                run_id=report.run_id,
                source_id=resource.source_id,
                resource_id=resource.resource_id,
                error_code=ErrorCode.TEXT_EXTRACTION_FAILED.value,
                message=extracted.reason,
            )
        else:
            resource.text_sha256 = text_sha256(extracted.text)
            text_dup = self.deduplicator.check_content(resource)
            if text_dup.verdict == DedupVerdict.DUPLICATE and text_dup.existing:
                self.downloader.discard(result.staged_path)
                self.deduplicator.merge_sources(resource, text_dup.existing)
                resource.access_mode = AccessMode.LINK_ONLY
                resource.file_path = text_dup.existing.file_path
                resource.error_code = ErrorCode.DUPLICATE_FILE.value
                resource.error_message = "동일 본문이 이미 보관되어 있습니다(text_sha256)."
                return None

        resource.downloaded_at = datetime.now()
        resource.access_mode = AccessMode.DOWNLOADED
        # staging 경로를 임시 보관 — _store_if_downloaded 가 최종 위치로 옮깁니다.
        resource.file_path = result.staged_path
        return extracted

    # ------------------------------------------------------------------
    def _store_if_downloaded(self, resource: Resource) -> None:
        """13) staging → 주제별 최종 저장소로 원자적 이동."""
        if resource.access_mode != AccessMode.DOWNLOADED or not resource.file_path:
            return
        staged = Path(resource.file_path)
        if not staged.exists():
            return

        final_path = self.library.store(
            staged, resource, downloaded_on=(resource.downloaded_at or datetime.now()).date()
        )
        resource.file_path = str(final_path)

    # ==================================================================
    # 산출물
    # ==================================================================
    def _persist_outputs(self, report: RunReport) -> None:
        """14) Manifest 및 CSV/Excel 갱신."""
        collected_on = report.started_at.date()
        if report.resources:
            self.manifest.write(report.resources, collected_on=collected_on, run_id=report.run_id)
        try:
            self.exporter.export(self.repo.all_resources(), today=collected_on)
        except Exception as exc:
            logger.warning("CSV/Excel 산출물 생성 실패: %s", exc)

    # ==================================================================
    # 준비 작업
    # ==================================================================

    def _cutoff_for(self, source) -> date | None:
        """이 소스에 적용할 발행일 하한.

        기본은 `discovery.max_publication_age_days` 이고, 소스 설정에
        `max_publication_age_days` 가 있으면 그 값을 씁니다. 발행일 대신 연구 종료일만
        알려 주고 보고서는 몇 달 뒤에 올리는 소스(PRISM)에 필요합니다.
        """
        cutoff = getattr(self, "_publication_cutoff", None)
        if cutoff is None:
            return None
        override = getattr(source, "max_publication_age_days", None)
        if override is None:
            return cutoff
        try:
            days = int(override)
        except (TypeError, ValueError):
            logger.warning("[%s] max_publication_age_days 값 %r 을(를) 읽을 수 없어 기본값을 씁니다.",
                           source.source_id, override)
            return cutoff
        if days <= 0:
            return None
        until = getattr(self, "_window_until", None)
        return until - timedelta(days=days) if until else cutoff

    def _resolve_window(
        self, run_type: RunType, since: date | None, until: date | None
    ) -> tuple[date, date]:
        """실행 유형에 따른 조회 기간을 결정합니다."""
        until = until or date.today()
        if since:
            return since, until

        if run_type == RunType.BACKFILL or not self.repo.has_any_run():
            start = self.app.get("run.backfill_start_date", "2026-01-01")
            return date.fromisoformat(str(start)), until

        if run_type == RunType.MONTHLY_RECONCILIATION:
            days = int(self.app.get("run.reconciliation_lookback_days", 45))
            return until - timedelta(days=days), until

        # 일일 증분 — 마지막 실행 이후 + look-back
        lookback = int(self.app.get("run.daily_lookback_days", 3))
        last_run = self.repo.last_successful_run()
        base = last_run.date() if last_run else until - timedelta(days=1)
        return min(base, until) - timedelta(days=lookback), until

    def _sources_for(
        self, run_type: RunType, only_sources: list[str] | None
    ) -> list[SourceConfig]:
        sources = self.settings.sources.enabled()
        if only_sources:
            wanted = set(only_sources)
            sources = [s for s in sources if s.source_id in wanted]
            missing = wanted - {s.source_id for s in sources}
            for source_id in sorted(missing):
                logger.warning("요청한 소스를 찾을 수 없거나 비활성화되어 있습니다: %s", source_id)

        if run_type == RunType.MONTHLY_RECONCILIATION:
            # 일일 수집에 실패했던 소스를 우선 재시도합니다 (§16.2).
            since = datetime.now() - timedelta(days=int(self.app.get("run.reconciliation_lookback_days", 45)))
            failed = set(self.repo.failed_sources_since(since))
            sources.sort(key=lambda s: (s.source_id not in failed, s.priority))
        return sources

    def _client_for(self, source: SourceConfig):
        if source.source_id not in self._clients:
            self._clients[source.source_id] = build_client(
                self.app, source, shared=self._shared_http
            )
        return self._clients[source.source_id]

    def _connector_for(self, source: SourceConfig) -> SourceConnector:
        if source.source_id not in self._connectors:
            ctx = ConnectorContext(
                app=self.app,
                client=self._client_for(source),  # type: ignore[arg-type]
                expander=self.expander,
                max_items=self.max_items,
            )
            self._connectors[source.source_id] = build_connector(source, ctx)
        return self._connectors[source.source_id]

    def _prepare_resolvers(self, sources: list[SourceConfig]) -> None:
        """OA Resolver 와 Crossref 기준축을 준비합니다."""
        registry = self.settings.sources

        def optional(source_id: str, expected_type: type):
            config = registry.get(source_id)
            if not config or not config.enabled:
                return None
            try:
                connector = self._connector_for(config)
            except ConnectorError as exc:
                logger.info("[%s] 보조 Connector 를 사용할 수 없습니다: %s", source_id, exc)
                return None
            return connector if isinstance(connector, expected_type) else None

        self._oa_resolver = OpenAccessResolver(
            unpaywall=optional("unpaywall", UnpaywallConnector),
            core=optional("core", CoreConnector),
            scienceon=optional("scienceon", ScienceOnConnector),
        )
        crossref = optional("crossref", CrossrefConnector)
        self._crossref_resolver = CrossrefResolver(crossref) if crossref else None

    def _policy_connector_for(
        self, resource: Resource, connector: SourceConnector
    ) -> SourceConnector:
        """SSRN·RISS 자료는 해당 소스의 접근정책을 적용합니다."""
        if is_ssrn_resource(resource):
            special = self._optional_connector("ssrn", SsrnConnector)
            if special:
                return special
        if is_riss_resource(resource):
            special = self._optional_connector("riss", RissConnector)
            if special:
                return special
        return connector

    def _optional_connector(self, source_id: str, expected_type: type) -> SourceConnector | None:
        config = self.settings.sources.get(source_id)
        if not config or not config.enabled:
            return None
        try:
            connector = self._connector_for(config)
        except ConnectorError:
            return None
        return connector if isinstance(connector, expected_type) else None

    def _warn_missing_required_terms(self) -> None:
        """§3.3 필수 키워드 누락을 자동 검사합니다 (§23.1)."""
        missing = self.settings.search_terms.missing_required()
        if missing:
            logger.warning(
                "검색어 사전에 필수 키워드가 누락되었습니다 (%d개): %s",
                len(missing),
                ", ".join(missing),
            )
        if self.expander.unresolved:
            logger.info(
                "영문 대응어가 없어 영문 소스 검색에서 제외된 용어: %s",
                ", ".join(sorted(set(self.expander.unresolved))),
            )

    # ------------------------------------------------------------------
    def close(self) -> None:
        saved = self._shared_http.stats.deduplicated_requests
        if saved:
            logger.info("동일 요청 재사용으로 아낀 호출: %d건", saved)
        # 메모는 실행 단위입니다. 다음 실행이 낡은 응답을 보지 않도록 비웁니다.
        self._shared_http.clear_memo()
        for client in self._clients.values():
            try:
                client.close()  # type: ignore[attr-defined]
            except Exception:
                pass
        self._clients.clear()

    def __enter__(self) -> Pipeline:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
