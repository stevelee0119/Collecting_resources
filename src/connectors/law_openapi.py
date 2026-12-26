"""국가법령정보 공동활용 Connector (PRD v2.1 §4.2 F).

법령·행정규칙·판례를 수집합니다. 공포일·시행일·개정일을 각각 별도 필드로
저장하여 "신규 법령"과 "개정 법령"을 구분합니다.

인증정보는 API Key 가 아니라 신청 시 부여되는 사용자 식별자(OC)입니다.
본문은 본문 조회 API(lawService.do)의 XML 을 docx 로 옮겨 보관합니다(`download_policy: allowed`).
`link_only` 인 소스(국가인권위 결정문)는 공식 Landing Page 만 보존합니다.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Sequence
from datetime import date
from pathlib import Path

from ..models import (
    CandidateKind,
    DownloadCandidate,
    DownloadPolicy,
    DownloadResult,
    ErrorCode,
    Query,
    RawItem,
    Resource,
)
from ..normalizers.normalize import (
    build_work_id,
    clean_whitespace,
    parse_date,
)
from ..http_client import describe_http_error
from .base import SourceConnector
from .law_document import MIN_BODY_CHARS, body_paragraphs, write_docx

logger = logging.getLogger(__name__)

#: target 코드 → (문서유형, 주 검색 필드)
TARGET_META: dict[str, tuple[str, str]] = {
    "law": ("법령", "법령명한글"),
    "admrul": ("지침", "행정규칙명"),
    "prec": ("판례", "사건명"),
    "expc": ("정책자료", "안건명"),
    # 위원회 결정문 계열. 응답 필드명은 아직 대조하지 못해 제목 추출은
    # _fallback_title() 의 일반 규칙에 맡깁니다.
    "nhrck": ("결정문", "제목"),
}


class LawOpenApiConnector(SourceConnector):
    connector_id = "law_openapi"

    DISPLAY = 100

    def discover(self, since: date, until: date, queries: Sequence[Query]) -> Iterator[RawItem]:
        method = self.require_method("OPEN_API")
        oc = self.secret_for(method)
        targets = list(getattr(self.config, "law_targets", None) or ["law"])
        emitted = 0

        # 검색 범위(1=제목, 2=본문). 판례는 사건명에 주제어가 거의 없어 본문 검색이 필요합니다
        # (2026-12-20 실측: "군사법원" 사건명 검색 0건, 본문 검색 773건).
        search_scope = dict(getattr(self.config, "law_search_scope", None) or {})
        seen: set[tuple[str, str]] = set()
        # 발행일 하한보다 오래된 자료는 여기서 걸러, 건수 상한을 과거 자료가 채우지 않게 합니다.
        floor = max(since, self.publication_floor) if self.publication_floor else since

        for target in targets:
            doc_type, _ = TARGET_META.get(target, ("기타", "법령명한글"))
            # `query` 는 불리언을 해석하지 않습니다. "A OR B" 를 보내면 그 문장 전체를 찾아
            # 0건이 됩니다(2026-12-20 실측). 용어를 하나씩 보냅니다.
            for query, term in self.iter_search_terms(queries):
                if emitted >= self._limit():
                    return
                params = {
                    "OC": oc or "",
                    "target": target,
                    "type": "XML",
                    "query": term,
                    "display": int(getattr(self.config, "law_display", self.DISPLAY)),
                    "page": 1,
                    "sort": "ddes",  # 최근 공포일 순
                }
                if scope := search_scope.get(target):
                    params["search"] = int(scope)
                # target 별 날짜범위 파라미터(예: 판례 prncYd)를 지원하면 함께 보냅니다.
                date_params = getattr(self.config, "law_date_param", None) or {}
                if date_param := date_params.get(target):
                    params[date_param] = f"{since.strftime('%Y%m%d')}~{until.strftime('%Y%m%d')}"
                try:
                    response = self.ctx.client.get(method.endpoint, params=params)
                    response.raise_for_status()
                    records = _parse_law_xml(response.content)
                except Exception as exc:
                    self.note_query_failed(exc)
                    logger.warning(
                        "[%s] 질의 실패 (target=%s): %s (질의: %.40s)",
                        self.config.source_id, target, describe_http_error(exc), term,
                    )
                    continue

                for record in records:
                    record["_target"] = target
                    record["_document_type"] = doc_type
                    # 기간 필터 — 공포일/발령일/선고일/의결일 기준
                    key_date = _primary_date(record)
                    if key_date and not (floor <= key_date <= until):
                        continue
                    # 여러 용어에 걸린 같은 자료는 한 번만 넘깁니다.
                    record_key = (target, _record_id(record))
                    if record_key[1] and record_key in seen:
                        continue
                    seen.add(record_key)
                    yield RawItem(
                        source_id=self.config.source_id, payload=record, discovered_by_query=query
                    )
                    emitted += 1
                    if emitted >= self._limit():
                        return

    # ------------------------------------------------------------------
    def normalize(self, raw: RawItem) -> Resource | None:
        item = raw.payload
        target = str(item.get("_target", "law"))
        doc_type = str(item.get("_document_type", "법령"))

        title = clean_whitespace(
            item.get("법령명한글")
            or item.get("행정규칙명")
            or item.get("사건명")
            or item.get("안건명")
            or item.get("제목")
        ) or _fallback_title(item)
        if not title:
            # 어떤 필드가 실제로 오는지 알아야 TARGET_META 를 보완할 수 있습니다.
            logger.warning(
                "[%s] 제목 필드를 찾지 못했습니다 (target=%s). 응답 필드: %s",
                self.config.source_id,
                target,
                sorted(k for k in item if not k.startswith("_")),
            )
            return None

        identifier = _record_id(item)
        landing = _public_link(target, item)

        promulgated = parse_date(item.get("공포일자") or item.get("발령일자"))
        enforced = parse_date(item.get("시행일자"))
        decided = parse_date(item.get("선고일자") or item.get("의결일자"))

        # 발행일 = 공포일(법령) 또는 선고일(판례)
        publication_date = promulgated or decided
        # 개정 여부 판단을 위해 시행일을 수정일로 둡니다.
        modified_date = enforced or promulgated or decided

        revision_type = clean_whitespace(item.get("제개정구분명"))

        query = raw.discovered_by_query
        resource = Resource(
            source_id=self.config.source_id,
            source_type="OPEN_API",
            work_id=build_work_id(identifier=f"law:{target}:{identifier}", title=title),
            title_original=title,
            title_ko=title,
            publisher=clean_whitespace(
                item.get("소관부처명") or item.get("법원명") or item.get("위원회명")
            ) or "국가법령정보센터",
            journal_or_series=doc_type,
            publication_date=publication_date,
            source_registered_date=promulgated,
            source_modified_date=modified_date,
            discovered_at=self._now(),
            official_identifier=f"law:{target}:{identifier}",
            landing_url=landing,
            license="공공누리(국가법령정보센터 이용조건 확인 필요)",
            license_unknown=True,
            language="ko",
            document_type=doc_type,
            # 제목에 주제어가 없는 규정(예: "계약특수조건 표준")은 찾은 검색어의 주제를 따릅니다.
            topic_primary=(query.topic_id if query and query.topic_id else "99_미분류_검토필요"),
            keywords=[k for k in [revision_type, clean_whitespace(item.get("법령구분명"))] if k],
            abstract_original=clean_whitespace(item.get("판시사항") or item.get("판결요지")),
            query_original=query.canonical_ko if query else "",
            query_language=query.language if query else "",
            query_terms_expanded=query.expanded_terms if query else [],
            query_dictionary_version=query.dictionary_version if query else "",
            discovered_by_query=query.query_string if query else "",
        )
        # 공포·시행·개정일을 개별 필드로도 보존합니다 (§4.2 F 특이사항).
        resource.score_breakdown = {}
        setattr(resource, "promulgation_date", promulgated.isoformat() if promulgated else "")
        setattr(resource, "enforcement_date", enforced.isoformat() if enforced else "")
        setattr(resource, "revision_type", revision_type)
        return resource

    # ------------------------------------------------------------------
    # 본문 확보
    # ------------------------------------------------------------------
    @property
    def builds_document(self) -> bool:
        method = self.config.method("OPEN_API")
        return bool(
            method and method.detail_endpoint
            and self.config.download_policy == DownloadPolicy.ALLOWED
        )

    def resolve_download(self, metadata: Resource) -> DownloadCandidate | None:
        """공개 본문 주소의 일련번호로 본문을 조회합니다 (주소에 OC 를 넣지 않습니다)."""
        if not self.builds_document or not _detail_params(metadata.landing_url):
            return None
        return DownloadCandidate(
            url=metadata.landing_url,
            kind=CandidateKind.DIRECT_FILE,
            source_id=self.config.source_id,
            license=metadata.license,
            is_open_access=True,
            origin="connector:law_openapi",
        )

    def download(self, candidate: DownloadCandidate) -> DownloadResult:
        def failed(message: str) -> DownloadResult:
            return DownloadResult(
                success=False,
                error_code=ErrorCode.DOWNLOAD_FAILED.value,
                error_message=message,
                final_url=candidate.url,
            )

        params = _detail_params(candidate.url)
        if not params:
            return failed("본문 일련번호를 알 수 없습니다.")
        method = self.require_method("OPEN_API")
        try:
            response = self.ctx.client.get(
                method.detail_endpoint,
                params={"OC": self.secret_for(method) or "", "type": "XML", **params},
            )
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except Exception as exc:
            # 오류 문구에 요청 주소(OC 포함)가 섞일 수 있어 종류만 남깁니다.
            return failed(f"본문 조회 실패: {type(exc).__name__}")
        if root.tag.split("}")[-1] == "Response":
            return failed(clean_whitespace(root.findtext("msg") or "") or "본문 조회가 거부되었습니다.")

        paragraphs, links, chars = body_paragraphs(root)
        if chars < MIN_BODY_CHARS:
            return failed("API 가 조문 본문을 주지 않았습니다 (첨부파일로만 제공되는 규정일 수 있음).")
        title = next(
            (
                clean_whitespace(node.text)
                for name in ("법령명_한글", "행정규칙명", "사건명")
                for node in root.iter(name)
                if node.text
            ),
            "",
        )
        tail = ["[별표·첨부파일 주소]", *links] if links else []
        staged = Path(self._downloader.staging_dir) / f"{uuid.uuid4().hex}.docx"
        write_docx(staged, title, [f"출처: {candidate.url}", *paragraphs, *tail])
        content = staged.read_bytes()
        return DownloadResult(
            success=True,
            staged_path=str(staged),
            file_sha256=hashlib.sha256(content).hexdigest(),
            file_size=len(content),
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            final_url=candidate.url,
        )


# ---------------------------------------------------------------------------

class LawApiError(RuntimeError):
    """DRF 가 HTTP 200 으로 돌려주는 오류 응답 (OC 미등록·IP 미등록 등)."""


def _parse_law_xml(content: bytes) -> list[dict]:
    root = ET.fromstring(content)
    # 인증 실패는 HTTP 200 + <Response><result>…실패…</result><msg>…</msg></Response>
    # 로 옵니다. 레코드 0건으로 읽으면 "신규 없음"과 구분되지 않습니다.
    if root.tag.split("}")[-1] == "Response":
        result = clean_whitespace(root.findtext("result") or "")
        message = clean_whitespace(root.findtext("msg") or "")
        if result or message:
            raise LawApiError(f"{result} {message}".strip())
    records: list[dict] = []
    for node in (
        root.findall(".//law") + root.findall(".//prec")
        + root.findall(".//admrul") + root.findall(".//nhrck")
    ):
        record = {}
        for child in node:
            tag = child.tag.split("}")[-1]
            text = clean_whitespace(child.text)
            if text:
                record[tag] = text
        if record:
            records.append(record)
    if records:
        return records
    # 스키마가 다른 경우 최상위 반복 노드를 추정합니다.
    for child in root:
        if len(list(child)) > 1:
            record = {c.tag.split("}")[-1]: clean_whitespace(c.text) for c in child if c.text}
            if record:
                records.append(record)
    return records


def _fallback_title(item: dict) -> str:
    """알려지지 않은 target 의 제목 필드를 일반 규칙으로 추정합니다.

    법제처 DRF 응답은 target 마다 필드명이 다릅니다(법령명한글·사건명·안건명 …).
    확인되지 않은 target 이라도 수집이 멈추지 않도록, 이름이 `명`/`제목`으로
    끝나는 필드 중 가장 긴 값을 제목으로 씁니다. 엔드포인트와 달리 이것은
    응답 해석에 대한 보수적 추정이며, 틀려도 잘못된 요청을 보내지 않습니다.
    """
    candidates = [
        clean_whitespace(value)
        for key, value in item.items()
        if not key.startswith("_")
        and isinstance(value, str)
        and (key.endswith("명") or key.endswith("제목"))
        and "링크" not in key
    ]
    return max(candidates, key=len) if candidates else ""


def _primary_date(record: dict) -> date | None:
    return parse_date(
        record.get("공포일자") or record.get("발령일자") or record.get("선고일자")
        or record.get("의결일자") or record.get("시행일자")
    )


def _record_id(record: dict) -> str:
    return clean_whitespace(
        record.get("법령ID")
        or record.get("행정규칙ID")
        or record.get("행정규칙일련번호")
        or record.get("판례일련번호")
        or record.get("결정문일련번호")
        or record.get("ID")
    )


#: 누구나 열 수 있는 국가법령정보센터 본문 주소 (target → (일련번호 필드, 주소 틀))
_PUBLIC_PAGES = {
    "law": ("법령일련번호", "https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq={}"),
    "admrul": ("행정규칙일련번호", "https://www.law.go.kr/LSW/admRulInfoP.do?admRulSeq={}"),
    "prec": ("판례일련번호", "https://www.law.go.kr/LSW/precInfoP.do?precSeq={}"),
}


#: 공개 본문 주소 → 본문 조회 API 요청변수 (활용가이드: law 는 MST, 그 밖은 ID)
_DETAIL_PARAMS = (
    (re.compile(r"/lsInfoP\.do\?lsiSeq=(\d+)$"), "law", "MST"),
    (re.compile(r"/admRulInfoP\.do\?admRulSeq=(\d+)$"), "admrul", "ID"),
    (re.compile(r"/precInfoP\.do\?precSeq=(\d+)$"), "prec", "ID"),
)


def _detail_params(landing_url: str) -> dict[str, str]:
    for pattern, target, name in _DETAIL_PARAMS:
        if match := pattern.search(landing_url or ""):
            return {"target": target, name: match.group(1)}
    return {}


def _public_link(target: str, record: dict) -> str:
    """자료의 공개 주소.

    API 가 주는 상세링크에는 사용자 식별자(OC)가 들어 있습니다. 그대로 저장하면 OC 가
    브리핑 메일·수집 목록에 노출되므로, 공개 본문 주소를 쓰거나 OC 를 지웁니다.
    """
    field, template = _PUBLIC_PAGES.get(target, ("", ""))
    if field and (seq := clean_whitespace(record.get(field))):
        return template.format(seq)
    link = clean_whitespace(
        record.get("법령상세링크") or record.get("행정규칙상세링크")
        or record.get("판례상세링크") or record.get("결정문상세링크")
    )
    if not link:
        return ""
    link = re.sub(r"([?&])OC=[^&]*&?", r"\1", link).rstrip("?&")
    return f"https://www.law.go.kr{link}" if link.startswith("/") else link
