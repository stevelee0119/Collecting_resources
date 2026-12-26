"""2027년 1월 정기 실행 전 점검에서 나온 수정 사항 (2026-12-26)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from src.classifier import TopicClassifier
from src.connectors.law_document import body_paragraphs, write_docx
from src.connectors.law_openapi import LawOpenApiConnector
from src.discovery import Pipeline
from src.discovery.query_expander import QueryExpander
from src.extractors import TextExtractor
from src.models import AccessMode, Resource, RunType
from src.storage.exporter import collapse_same_work
from src.validators import FileValidator

from .test_domestic_sources import _Response

ADMRUL_LIST = """<?xml version="1.0" encoding="UTF-8"?><AdmRulSearch>
<admrul id="1"><행정규칙일련번호>2100000289456</행정규칙일련번호>
<행정규칙명><![CDATA[물품 제조ㆍ구매 계약특수조건 표준(일반 및 방산)]]></행정규칙명>
<발령일자>20261209</발령일자><시행일자>20261209</시행일자>
<소관부처명>방위사업청</소관부처명></admrul></AdmRulSearch>""".encode()

ARTICLE = "제1조(목적) 이 규정은 방위사업청이 체결하는 물품 제조ㆍ구매 계약의 특수조건을 정함을 목적으로 한다. <개정 2026. 12. 9.>"
ADMRUL_BODY = f"""<?xml version="1.0" encoding="UTF-8"?><AdmRulService>
<행정규칙기본정보><행정규칙명><![CDATA[물품 제조ㆍ구매 계약특수조건 표준(일반 및 방산)]]></행정규칙명></행정규칙기본정보>
<조문내용><![CDATA[{ARTICLE}]]></조문내용>
<조문내용><![CDATA[제2조(정의)<br/>1. "계약담당공무원"이란 계약사무를 위임받은 공무원을 말한다. 2. 방산물자는 방위사업법에 따른다.]]></조문내용>
<부칙><부칙내용><![CDATA[이 규정은 발령한 날부터 시행한다.]]></부칙내용></부칙>
<첨부파일><첨부파일링크>/LSW/flDownload.do?flSeq=1</첨부파일링크></첨부파일>
</AdmRulService>""".encode()
DENIED = "<Response><result>사용자 정보 검증에 실패하였습니다.</result><msg>IP주소를 등록해 주세요.</msg></Response>".encode()


# --- 오수집 -----------------------------------------------------------------

def test_ambiguous_acronyms_are_not_searched(settings):
    queries = QueryExpander(settings.search_terms).build_queries(language="en", scope="international")
    terms = {t for q in queries for t in q.expanded_terms}
    assert not {"MP", "JAG"} & terms
    assert {"military police", "judge advocate", "IHL"} <= terms


@pytest.mark.parametrize(
    ("source_id", "title", "dropped"),
    [
        ("arxiv", "Jagged Robustness: Uneven Safety Transfer under LLM Quantization", True),
        ("zenodo", "YUZ-JAG' JARROHLIGI", True),
        ("arxiv", "LLM Assistance for the Judge Advocate", False),
        ("openalex", "Jagged Robustness under LLM Quantization", False),  # 다른 소스의 기준은 그대로
    ],
)
def test_general_repositories_require_the_query_term(settings, source_id, title, dropped):
    pipeline = Pipeline.__new__(Pipeline)
    pipeline.settings = settings
    query = next(
        q for q in QueryExpander(settings.search_terms).build_queries(language="en", scope="international")
        if "judge advocate" in q.expanded_terms
    )
    resource = Resource(source_id=source_id, title_original=title)
    TopicClassifier(settings.topics).apply(resource)
    raw = SimpleNamespace(discovered_by_query=query)
    assert pipeline._is_irrelevant(resource, raw, settings.sources.get(source_id)) is dropped


# --- 법령 본문 --------------------------------------------------------------

def test_law_body_becomes_a_readable_docx(tmp_path):
    import xml.etree.ElementTree as ET

    paragraphs, links, chars = body_paragraphs(ET.fromstring(ADMRUL_BODY))
    assert paragraphs[0] == ARTICLE                      # "<개정 …>" 은 태그가 아니라 본문
    assert paragraphs[1] == "제2조(정의)" and "[부칙]" in paragraphs and chars > 100
    assert links == ["https://www.law.go.kr/LSW/flDownload.do?flSeq=1"]

    first, second = tmp_path / "a.docx", tmp_path / "b.docx"
    write_docx(first, "제목", paragraphs)
    write_docx(second, "제목", paragraphs)
    assert first.read_bytes() == second.read_bytes()     # 같은 본문 = 같은 해시
    assert "방산물자는 방위사업법에 따른다" in TextExtractor().extract(first).text


class _DrfClient:
    def __init__(self, detail: bytes):
        self.detail = detail
        self.detail_calls: list[dict] = []

    def get(self, url, params=None, **kwargs):
        if "lawService" in url:
            self.detail_calls.append(dict(params))
            return _Response(self.detail)
        return _Response(ADMRUL_LIST if params["target"] == "admrul" else b"<LawSearch></LawSearch>")


def _run_law(settings, repo, monkeypatch, detail: bytes):
    monkeypatch.setenv("LAW_GO_KR_OC", "secret-oc")
    client = _DrfClient(detail)
    monkeypatch.setattr(Pipeline, "_client_for", lambda self, source: client)
    settings.sources.sources = [settings.sources.get("law_go_kr")]
    with Pipeline(settings, repo) as pipeline:
        pipeline._clients.clear()
        report = pipeline.run(
            RunType.DAILY_INCREMENTAL, since=date(2026, 12, 1), until=date(2026, 12, 27)
        )
    return report, client


def test_admin_rule_body_is_stored_under_the_query_topic(settings, repo, monkeypatch):
    report, client = _run_law(settings, repo, monkeypatch, ADMRUL_BODY)

    resource = report.resources[0]
    assert resource.access_mode == AccessMode.DOWNLOADED
    assert resource.topic_primary == "04_국방계약_조달법제"
    assert resource.file_path.endswith(".docx") and "04_국방계약_조달법제" in resource.file_path
    assert resource.summary_basis.value == "FULLTEXT"
    assert FileValidator().validate(resource.file_path).valid
    assert client.detail_calls[0]["target"] == "admrul"
    assert client.detail_calls[0]["ID"] == "2100000289456"
    assert "secret-oc" not in resource.model_dump_json()


def test_refused_body_keeps_the_link_and_is_filled_later(settings, repo, monkeypatch):
    law = settings.sources.get("law_go_kr")
    first, _ = _run_law(settings, repo, monkeypatch, DENIED)
    assert first.resources[0].access_mode == AccessMode.LINK_ONLY
    assert "secret-oc" not in first.resources[0].model_dump_json()

    settings.sources.sources = [law]
    second, _ = _run_law(settings, repo, monkeypatch, ADMRUL_BODY)
    assert second.new_count == 0 and second.updated_count == 1
    stored = repo.all_resources()
    assert len(stored) == 1 and stored[0].access_mode == AccessMode.DOWNLOADED

    settings.sources.sources = [law]
    third, client = _run_law(settings, repo, monkeypatch, ADMRUL_BODY)
    assert third.updated_count == 0 and client.detail_calls == []   # 이미 채운 본문은 다시 받지 않음


def test_human_rights_decisions_stay_link_only(settings):
    connector = LawOpenApiConnector.__new__(LawOpenApiConnector)
    connector.config = settings.sources.get("humanrights")
    assert connector.builds_document is False


# --- 브리핑·목록 -------------------------------------------------------------

def test_unsent_items_survive_a_31_day_gap(settings, repo, monkeypatch):
    report, _ = _run_law(settings, repo, monkeypatch, ADMRUL_BODY)
    repo.log_alert(run_id=report.run_id, channel="email", recipient="b@example.org",
                   subject="", item_count=1, status="FAILED", detail="SMTP")
    with repo._conn:
        repo._conn.execute(
            "UPDATE alerts SET sent_at = ?", ((datetime.now() - timedelta(days=31)).isoformat(),)
        )
    assert len(repo.unsent_resources()) == 1


def test_same_doi_and_title_is_listed_once():
    def paper(source, doi, mode):
        return Resource(source_id=source, title_original="Killing civilians", doi=doi, access_mode=mode)

    rows = collapse_same_work([
        paper("openalex", "10.1/A", AccessMode.LINK_ONLY),
        paper("crossref", "10.1/a", AccessMode.DOWNLOADED),
        paper("law_go_kr", "", AccessMode.LINK_ONLY),
        paper("law_go_kr", "", AccessMode.LINK_ONLY),   # 같은 이름의 법령 개정판
    ])
    assert [r.source_id for r in rows] == ["crossref", "law_go_kr", "law_go_kr"]
