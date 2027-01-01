"""KCI Connector (PRD v2.1 §4.2 A) — 국내 학술 최우선 소스.

접근방식:
1. Open API (API Key 가 있으면 우선) — 제목 검색으로 전체 논문을 찾습니다.
2. OAI-PMH (키가 없을 때) — 키 없이 쓸 수 있지만 기간 전체를 받아 직접 골라야 하고,
   건수 상한 때문에 전체의 극히 일부만 보게 됩니다 (2026-12 실측 약 0.2%).

원문은 학회가 공식 누리집에 공개한 경우(`kci_fulltext`) 또는 OA 위치가 확인된 경우만
다운로드합니다.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from datetime import date

from ..models import DownloadCandidate, ErrorCode, PolicyDecision, Query, RawItem, Resource
from ..normalizers.normalize import (
    build_work_id,
    clean_whitespace,
    detect_language,
    doi_to_url,
    infer_document_type,
    normalize_authors,
    normalize_doi,
    parse_date,
)
from ..http_client import describe_http_error
from .base import EndpointNotConfiguredError, SourceConnector
from .kci_fulltext import KciFulltextResolver
from .oai_pmh import OaiPmhClient, OaiPmhError

logger = logging.getLogger(__name__)


class KciConnector(SourceConnector):
    connector_id = "kci"

    # 원문은 목록보다 늦게 공개되기도 합니다. 링크만 저장한 논문을 다시 찾으면 원문을 또 시도하고,
    # 받은 파일이 그 논문인지 확인합니다.
    refills_documents = True
    verifies_identity = True

    _fulltext: KciFulltextResolver | None = None

    def resolve_download(self, metadata: Resource) -> DownloadCandidate | None:
        """학회가 공식 누리집에 공개한 원문을 먼저 찾습니다."""
        if self._fulltext is None:
            self._fulltext = KciFulltextResolver(
                self.ctx.client, getattr(self.config, "fulltext", None)
            )
        finding = self._fulltext.find(metadata)
        if finding.candidate is not None:
            metadata.oa_url = finding.candidate.url
            metadata.license = finding.candidate.license
            metadata.license_unknown = False
            return finding.candidate
        if finding.page_url:
            # 자동으로 받을 수는 없지만 사람이 로그인 없이 열 수 있는 페이지입니다.
            metadata.oa_url = finding.page_url
            return None
        return super().resolve_download(metadata)

    def check_access_policy(self, candidate: DownloadCandidate) -> PolicyDecision:
        decision = super().check_access_policy(candidate)
        if decision.allowed and not self.ctx.client.robots_permits(candidate.url):
            return PolicyDecision(
                allowed=False,
                reason="원문 누리집의 robots.txt 가 자동 다운로드를 허용하지 않습니다.",
                error_code=ErrorCode.POLICY_BLOCKED.value,
            )
        return decision

    def discover(self, since: date, until: date, queries: Sequence[Query]) -> Iterator[RawItem]:
        """API Key 가 있으면 Open API 를, 없으면 OAI-PMH 를 씁니다."""
        api = self.config.method("OPEN_API")
        api_key = self.secret_for(api) if api else None
        if api and api.endpoint and api_key:
            yield from self._discover_via_api(api.endpoint, api_key, since, until, queries)
            return

        oai = self.config.method("OAI_PMH")
        if oai and oai.endpoint:
            try:
                yield from self._discover_via_oai(oai.endpoint, since, until, queries)
                return
            except OaiPmhError as exc:
                logger.warning("[kci] OAI-PMH 수집 실패: %s", exc)
            except Exception as exc:
                self.note_query_failed(exc)
                logger.warning("[kci] OAI-PMH 접속 실패: %s", exc)

        # 둘 다 쓸 수 없으면 인증정보 안내 예외로 건너뜁니다.
        method = self.require_method("OPEN_API")
        yield from self._discover_via_api(method.endpoint, self.secret_for(method), since, until, queries)

    # ------------------------------------------------------------------
    def _discover_via_oai(
        self, endpoint: str, since: date, until: date, queries: Sequence[Query]
    ) -> Iterator[RawItem]:
        client = OaiPmhClient(
            self.ctx.client, endpoint, str(getattr(self.config, "oai_metadata_prefix", "oai_dc"))
        )
        # OAI-PMH 는 키워드 검색을 지원하지 않으므로 기간 전체를 받아
        # 검색어 사전으로 로컬 필터링합니다.
        needles = _needles_from(queries)
        emitted = 0
        for record in client.list_records(since=since, until=until, max_records=self._limit() * 5):
            haystack = " ".join(
                _flatten(record.get(f)) for f in ("title", "subject", "description")
            ).lower()
            matched = _match_query(haystack, queries, needles)
            if needles and matched is None:
                continue
            record["_access_method"] = "OAI_PMH"
            yield RawItem(
                source_id=self.config.source_id, payload=record, discovered_by_query=matched
            )
            emitted += 1
            if emitted >= self._limit():
                return

    def _discover_via_api(
        self,
        endpoint: str,
        api_key: str | None,
        since: date,
        until: date,
        queries: Sequence[Query],
    ) -> Iterator[RawItem]:
        if not endpoint:
            raise EndpointNotConfiguredError(self.config.name, "OPEN_API")

        # 실제 동작 (2026-12-20 확인): `pubiYr` 는 결과를 거르지 않고, 기간 조건도 없습니다.
        # 그래서 발행연도 내림차순으로 받아 발행 연·월을 직접 확인합니다.
        api_code = str(getattr(self.config, "kci_api_code", "articleSearch"))
        # KCI 는 등록일도 주지 않으므로 지난 실행일(since)로 자르면, 그 뒤에 등록된 지난달
        # 이전 호가 영영 빠집니다. 발행일 하한이 있으면 그것만 쓰고, 이미 받은 논문은
        # 중복 판별이 걸러 냅니다.
        floor = self.publication_floor or since
        seen: set[str] = set()

        emitted = 0
        # title 에 "A OR B" 를 보내면 낱말 아무거나 일치하는 논문이 쏟아집니다
        # (2026-12-20 실측: 단일어 32건, OR 문장 15,395건). 용어를 하나씩 보냅니다.
        for query, term in self.iter_search_terms(queries):
            params = {
                "apiCode": api_code,
                "key": api_key or "",
                "title": term,
                "displayCount": 100,
                "sortNm": "pubiYr",
                "sortDir": "desc",
            }
            try:
                response = self.ctx.client.get(endpoint, params=params)
                response.raise_for_status()
                records = _parse_kci_api_xml(response.content)
            except Exception as exc:
                self.note_query_failed(exc)
                logger.warning(
                    "[kci] Open API 질의 실패: %s (질의: %.40s)", describe_http_error(exc), term
                )
                continue

            for record in records:
                published = _api_pub_date(record)
                if published and (published.year, published.month) < (floor.year, floor.month):
                    continue
                key = record.get("article_id") or record.get("title") or ""
                if key in seen:
                    continue
                seen.add(key)
                record["_access_method"] = "OPEN_API"
                yield RawItem(
                    source_id=self.config.source_id, payload=record, discovered_by_query=query
                )
                emitted += 1
                if emitted >= self._limit():
                    return

    # ------------------------------------------------------------------
    def normalize(self, raw: RawItem) -> Resource | None:
        payload = raw.payload
        if payload.get("_access_method") == "OPEN_API":
            return self._normalize_api(raw)
        title = clean_whitespace(_first(payload.get("title")))
        if not title:
            return None

        identifiers = _flatten_list(payload.get("identifier"))
        doi = ""
        landing = ""
        for ident in identifiers:
            candidate = normalize_doi(ident)
            if candidate and not doi:
                doi = candidate
            elif ident.startswith("http") and not landing:
                landing = ident

        oai_id = clean_whitespace(payload.get("oai_identifier"))
        official_id = clean_whitespace(payload.get("article_id")) or oai_id
        published = parse_date(_first(payload.get("date")) or payload.get("pub_date"))
        datestamp = parse_date(payload.get("datestamp"))
        rights = clean_whitespace(_first(payload.get("rights")))

        query = raw.discovered_by_query
        return Resource(
            source_id=self.config.source_id,
            source_type=clean_whitespace(payload.get("_access_method")) or "OAI_PMH",
            work_id=build_work_id(doi=doi, identifier=official_id, title=title),
            title_original=title,
            title_ko=title if detect_language(title) == "ko" else "",
            authors=normalize_authors(payload.get("creator") or payload.get("author")),
            publisher=clean_whitespace(_first(payload.get("publisher"))),
            journal_or_series=clean_whitespace(
                _first(payload.get("source")) or payload.get("journal")
            ),
            publication_date=published,
            source_registered_date=datestamp,
            source_modified_date=datestamp,
            discovered_at=self._now(),
            doi=doi,
            official_identifier=official_id,
            landing_url=landing or doi_to_url(doi),
            license=rights,
            # 권리표기가 없으면 라이선스 불명확으로 두고 자동 다운로드하지 않습니다.
            license_unknown=not bool(rights),
            language=clean_whitespace(_first(payload.get("language"))) or detect_language(title),
            document_type=infer_document_type(_first(payload.get("type")), title),
            keywords=_flatten_list(payload.get("subject"))[:12],
            abstract_original=clean_whitespace(_first(payload.get("description"))),
            query_original=query.canonical_ko if query else "",
            query_language=query.language if query else "",
            query_terms_expanded=query.expanded_terms if query else [],
            query_dictionary_version=query.dictionary_version if query else "",
            discovered_by_query=query.query_string if query else "",
        )


    def _normalize_api(self, raw: RawItem) -> Resource | None:
        """Open API(articleSearch) 레코드 → Resource."""
        payload = raw.payload
        title = clean_whitespace(payload.get("title"))
        if not title:
            return None
        article_id = clean_whitespace(payload.get("article_id"))
        doi = normalize_doi(payload.get("doi") or "") or ""
        landing = clean_whitespace(payload.get("url")) or (
            "https://www.kci.go.kr/kciportal/ci/sereArticleSearch/ciSereArtiView.kci"
            f"?sereArticleSearchBean.artiId={article_id}" if article_id else doi_to_url(doi)
        )
        query = raw.discovered_by_query
        return Resource(
            source_id=self.config.source_id,
            source_type="OPEN_API",
            work_id=build_work_id(doi=doi, identifier=article_id, title=title),
            title_original=title,
            title_ko=title if detect_language(title) == "ko" else "",
            authors=normalize_authors(payload.get("authors") or []),
            publisher=clean_whitespace(payload.get("publisher")),
            journal_or_series=clean_whitespace(payload.get("journal")),
            publication_date=_api_pub_date(payload),
            discovered_at=self._now(),
            doi=doi,
            official_identifier=article_id,
            landing_url=landing,
            # 목록 API 는 이용허락을 알려 주지 않습니다. 원문 공개 여부는 resolve_download 가
            # 학술지 누리집에서 확인합니다.
            license="",
            license_unknown=True,
            language=detect_language(title),
            document_type="학술논문",
            keywords=[k for k in [clean_whitespace(payload.get("categories"))] if k],
            abstract_original=clean_whitespace(payload.get("abstract")),
            query_original=query.canonical_ko if query else "",
            query_language=query.language if query else "",
            query_terms_expanded=query.expanded_terms if query else [],
            query_dictionary_version=query.dictionary_version if query else "",
            discovered_by_query=query.query_string if query else "",
        )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _api_pub_date(record: dict) -> date | None:
    """발행 연·월 → 그 달 1일 (KCI 는 일자를 제공하지 않습니다)."""
    try:
        year = int(str(record.get("pub_year") or "").strip())
    except ValueError:
        return None
    try:
        month = int(str(record.get("pub_mon") or "").strip())
    except ValueError:
        month = 1
    if not 1 <= month <= 12:
        month = 1
    try:
        return date(year, month, 1)
    except ValueError:
        return None


def _parse_kci_api_xml(content: bytes) -> list[dict]:
    """Open API(articleSearch) 응답 → 레코드 목록.

    실제 응답 구조 (2026-12-20 확인):
        <record>
          <journalInfo><journal-name/><publisher-name/><pub-year/><pub-mon/>…</journalInfo>
          <articleInfo article-id="ART…">
            <title-group><article-title lang="original|foreign|english"/></title-group>
            <author-group><author/>…</author-group>
            <abstract-group><abstract lang="original|english"/></abstract-group>
            <doi/><url/>…
          </articleInfo>
        </record>
    """
    import xml.etree.ElementTree as ET

    root = ET.fromstring(content)
    records: list[dict] = []
    for node in root.iter("record"):
        info = node.find("articleInfo")
        if info is None:
            continue

        def text(parent, path: str) -> str:
            found = parent.find(path) if parent is not None else None
            return clean_whitespace(found.text) if found is not None and found.text else ""

        def by_lang(tag: str, *langs: str) -> str:
            nodes = [n for n in info.iter(tag) if n.text and clean_whitespace(n.text)]
            for lang in langs:
                for n in nodes:
                    if (n.get("lang") or "").lower() == lang:
                        return clean_whitespace(n.text)
            return ""

        title = by_lang("article-title", "original") or by_lang("article-title", "foreign", "english")
        if not title:
            first = next((n for n in info.iter("article-title") if n.text), None)
            title = clean_whitespace(first.text) if first is not None else ""
        journal = node.find("journalInfo")
        records.append({
            "article_id": clean_whitespace(info.get("article-id")),
            "title": title,
            "title_en": by_lang("article-title", "english", "foreign"),
            "authors": [clean_whitespace(a.text) for a in info.iter("author") if a.text and clean_whitespace(a.text)],
            "journal": text(journal, "journal-name"),
            "publisher": text(journal, "publisher-name"),
            "pub_year": text(journal, "pub-year"),
            "pub_mon": text(journal, "pub-mon"),
            "abstract": by_lang("abstract", "original") or by_lang("abstract", "english", "foreign"),
            "doi": text(info, "doi"),
            "url": text(info, "url"),
            "categories": text(info, "article-categories"),
        })
    return records

def _first(value: object) -> str:
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ""
    return str(value or "")


def _flatten(value: object) -> str:
    if isinstance(value, (list, tuple)):
        return " ".join(str(v) for v in value)
    return str(value or "")


def _flatten_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [clean_whitespace(str(v)) for v in value if clean_whitespace(str(v))]
    return [clean_whitespace(str(value))] if clean_whitespace(str(value)) else []


def _needles_from(queries: Sequence[Query]) -> list[tuple[str, Query]]:
    """질의를 로컬 필터링용 (키워드, Query) 쌍으로 펼칩니다."""
    pairs: list[tuple[str, Query]] = []
    for query in queries:
        for term in query.expanded_terms or [query.query_string]:
            cleaned = term.strip().strip('"').lower()
            if cleaned:
                pairs.append((cleaned, query))
    return pairs


def _match_query(
    haystack: str, queries: Sequence[Query], needles: list[tuple[str, Query]]
) -> Query | None:
    """어떤 검색어로 이 자료가 발견되었는지 되짚습니다 (§10.1 discovered_by_query)."""
    if not needles:
        return queries[0] if queries else None
    for needle, query in needles:
        if needle in haystack:
            if any(ex.lower() in haystack for ex in query.exclude_terms):
                continue
            return query
    return None
