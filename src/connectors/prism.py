"""PRISM 정책연구관리시스템 Connector (PRD v2.1 §4.2 E).

중앙·지방정부 정책연구용역 보고서를 수집합니다. 공공데이터포털의
"행정안전부_정책연구 과제정보" v3 인터페이스를 사용합니다.

v3 의 특징 (2026-12-20 공식 명세와 실제 응답으로 확인):

- 목록(getResearchList_v3)은 **검색어를 받지 않습니다.** 받는 조건은 연구 시작일의
  범위(start_date ~ end_date)뿐입니다.
- 목록에는 과제명·기관·사업연도·원문공개여부만 있고, 연구 종료일·초록·보고서 파일
  주소는 상세(getResearchDetail_v3)를 과제별로 따로 조회해야 나옵니다.

그래서 이 Connector 는
  1) 연구 시작일 기준으로 넉넉한 기간의 목록을 받고
  2) 과제명·분야에 검색어가 들어 있는 과제만 고른 뒤
  3) 고른 과제만 상세를 조회해 보고서 파일 주소를 얻습니다.
"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Iterator, Sequence
from datetime import date, timedelta
from typing import Any

from ..http_client import describe_http_error
from ..models import Query, RawItem, Resource
from ..normalizers.normalize import build_work_id, clean_whitespace, parse_date
from ..relevance import term_in_text
from .base import SourceConnector

logger = logging.getLogger(__name__)

RESULT_OK = {"0", "00"}


class PrismApiError(RuntimeError):
    """PRISM 이 오류 코드를 돌려준 경우."""


class PrismConnector(SourceConnector):
    connector_id = "prism"

    default_document_type = "연구보고서"

    PAGE_SIZE = 100
    #: 목록 조회 최대 페이지 수 (안전장치)
    MAX_PAGES = 60
    #: 연구 시작일을 얼마나 거슬러 조회할지. 보고서는 연구가 끝난 뒤 공개되므로
    #: 최근에 끝난 과제를 찾으려면 시작일을 넉넉히 거슬러야 합니다.
    START_LOOKBACK_DAYS = 730

    # ------------------------------------------------------------------
    def prepare_queries(self, terms=None, source_language=None) -> list[Query]:
        """목록 전체를 받아 직접 고르므로, 사전의 국내 검색어를 모두 씁니다."""
        return self.ctx.expander.build_queries(language="ko", scope="domestic")

    # ------------------------------------------------------------------
    def discover(self, since: date, until: date, queries: Sequence[Query]) -> Iterator[RawItem]:
        method = self.require_method("OPEN_API")
        key = self.secret_for(method) or ""
        lookback = int(getattr(self.config, "prism_start_lookback_days", self.START_LOOKBACK_DAYS))
        start = min(since, until - timedelta(days=lookback))
        terms = [(query, term) for query, term in self.iter_search_terms(queries, max_terms_per_query=10)]

        emitted = 0
        seen: set[str] = set()
        for page in range(1, self.MAX_PAGES + 1):
            params = {
                "serviceKey": key,
                "start_date": start.strftime("%Y%m%d"),
                "end_date": until.strftime("%Y%m%d"),
                "numOfRows": self.PAGE_SIZE,
                "pageNo": page,
                "type": "json",
            }
            try:
                data = self.ctx.client.get_json(method.endpoint, params=params)
                rows, total = _rows_of(data)
            except Exception as exc:
                self.note_query_failed(exc)
                logger.warning("[prism] 목록 조회 실패 (%d쪽): %s", page, describe_http_error(exc))
                break

            for row in rows:
                research_id = clean_whitespace(row.get("research_id"))
                if not research_id or research_id in seen:
                    continue
                seen.add(research_id)
                if clean_whitespace(row.get("report_open_yn")) not in ("공개", "Y", "부분공개"):
                    continue
                query = _matching_query(row, terms)
                if query is None:
                    continue
                detail = self._detail(method.detail_endpoint or "", key, research_id)
                if detail is None:
                    continue
                # 보고서 파일이 아직 올라오지 않은 과제(진행 중인 연구)는 읽을 것이 없습니다.
                # 파일이 올라온 뒤의 실행에서 수집됩니다.
                if detail and not _report_file(_dict(detail.get("reportInfo")))[0]:
                    continue
                yield RawItem(
                    source_id=self.config.source_id,
                    payload={"list": row, "detail": detail},
                    discovered_by_query=query,
                )
                emitted += 1
                if emitted >= self._limit():
                    return

            if not rows or page * self.PAGE_SIZE >= total:
                break
        else:
            logger.warning("[prism] 목록이 %d쪽을 넘어 일부만 조회했습니다.", self.MAX_PAGES)

    def _detail(self, endpoint: str, key: str, research_id: str) -> dict[str, Any] | None:
        if not endpoint:
            return {}
        try:
            data = self.ctx.client.get_json(
                endpoint, params={"serviceKey": key, "research_id": research_id, "type": "json"}
            )
            _check(data)
        except Exception as exc:
            self.note_query_failed(exc)
            logger.warning("[prism] 상세 조회 실패 (%s): %s", research_id, describe_http_error(exc))
            return None
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------
    def normalize(self, raw: RawItem) -> Resource | None:
        row = raw.payload.get("list") or {}
        detail = raw.payload.get("detail") or {}
        research = _dict(detail.get("research"))
        contract = _dict(detail.get("contract"))
        report = _dict(detail.get("reportInfo"))
        kogl = _dict(detail.get("kogl"))

        research_id = clean_whitespace(row.get("research_id") or detail.get("research_id"))
        title = _text(report.get("title") or research.get("research_name") or row.get("research_name"))
        if not research_id or not title:
            return None

        file_url, file_name = _report_file(report)
        ended = parse_date(research.get("research_end_date"))
        author = _text(contract.get("researcher_name") or row.get("researcher_name"))
        organ = _text(research.get("organ_name") or row.get("organ_name"))
        keywords = [k for k in (_text(part) for part in re.split(r"[,;·]", str(report.get("keyword") or ""))) if k]
        kogl_text = _text(kogl.get("kogl_content"))

        query = raw.discovered_by_query
        return Resource(
            source_id=self.config.source_id,
            source_type="OPEN_API",
            work_id=build_work_id(identifier=f"prism:{research_id}", title=title),
            title_original=title,
            title_ko=title,
            authors=[author] if author else [],
            publisher=organ or "PRISM",
            journal_or_series="정책연구보고서",
            # 보고서 공개일은 제공되지 않습니다. 연구 종료일을 발행일로 봅니다.
            publication_date=ended,
            source_modified_date=ended,
            discovered_at=self._now(),
            official_identifier=f"prism:{research_id}",
            landing_url=f"https://www.prism.go.kr/homepage/entire/researchDetail.do?researchId={research_id}",
            download_url=file_url,
            oa_url=file_url,
            # 공공누리 동의 과제는 그 조건을 그대로 남깁니다 (예: "…[제1유형:출처표시] 조건…").
            license=f"공공누리 {kogl_text}" if kogl_text else "",
            license_unknown=not kogl_text,
            language="ko",
            document_type=self.default_document_type,
            keywords=keywords,
            abstract_original=_text(report.get("summary") or research.get("research_outline")),
            query_original=query.canonical_ko if query else "",
            query_language=query.language if query else "",
            query_terms_expanded=query.expanded_terms if query else [],
            query_dictionary_version=query.dictionary_version if query else "",
            discovered_by_query=query.query_string if query else "",
        )


# ---------------------------------------------------------------------------

def _check(data: Any) -> None:
    if not isinstance(data, dict):
        raise PrismApiError("응답이 JSON 객체가 아닙니다.")
    wrapper = data.get("OpenAPI_ServiceResponse")
    if isinstance(wrapper, dict):  # 공공데이터포털 게이트웨이 오류 (키 미등록 등)
        header = _dict(wrapper.get("cmmMsgHeader"))
        raise PrismApiError(
            f"{header.get('errMsg', '')} {header.get('returnAuthMsg', '')} "
            f"(코드 {header.get('returnReasonCode', '?')})".strip()
        )
    code = str(data.get("resultCode", "")).strip()
    if code and code not in RESULT_OK:
        raise PrismApiError(f"{data.get('resultMsg', '')} (코드 {code})")


def _rows_of(data: Any) -> tuple[list[dict[str, Any]], int]:
    _check(data)
    rows = data.get("research") or []
    if isinstance(rows, dict):
        rows = [rows]
    try:
        total = int(str(data.get("totalCount", "0")).strip() or 0)
    except ValueError:
        total = 0
    return [r for r in rows if isinstance(r, dict)], total


def _matching_query(row: dict[str, Any], terms: list[tuple[Query, str]]) -> Query | None:
    text = f"{row.get('research_name', '')} {row.get('biz_name', '')}"
    for query, term in terms:
        if term_in_text(term, text):
            return query
    return None


def _report_file(report: dict[str, Any]) -> tuple[str, str]:
    files = report.get("url") or []
    if isinstance(files, dict):
        files = [files]
    for item in files:
        if isinstance(item, dict) and (url := clean_whitespace(item.get("file_url"))):
            return url, clean_whitespace(item.get("file_name"))
    return "", ""


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    """HTML 태그·엔티티(&nbsp; <br /> 등)를 걷어낸 문자열."""
    if value is None:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", html.unescape(str(value)))
    return clean_whitespace(cleaned.replace("\xa0", " "))
