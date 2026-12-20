"""국내 공공 소스 연동 테스트 (2026-12-20 실제 응답 형태 기준)."""

from __future__ import annotations

from datetime import date

from src.connectors.base import SourceConnector
from src.connectors.law_openapi import LawOpenApiConnector, _parse_law_xml, _public_link
from src.connectors.kci import KciConnector, _parse_kci_api_xml
from src.connectors.prism import PrismConnector
from src.models import Query, RawItem


def _query(*terms: str) -> Query:
    return Query(
        query_string=" OR ".join(terms), language="ko", canonical_ko=terms[0],
        original_terms=[terms[0]], expanded_terms=list(terms),
    )


class _Method:
    endpoint = "https://example.test/list"
    detail_endpoint = "https://example.test/detail"


def _bare(cls, client, **config):
    connector = cls.__new__(cls)
    connector.query_failures = 0
    connector.last_query_error = ""
    connector.publication_floor = None

    class _Config:
        source_id = "src"
        name = "src"

    for key, value in config.items():
        setattr(_Config, key, value)

    class _Ctx:
        pass

    _Ctx.client = client
    connector.ctx = _Ctx()
    connector.config = _Config()
    connector.require_method = lambda *names: _Method()
    connector.secret_for = lambda method: "SECRET"
    connector._limit = lambda: 200
    return connector


def test_search_terms_are_sent_one_at_a_time():
    connector = SourceConnector.__new__(LawOpenApiConnector)
    pairs = list(connector.iter_search_terms([
        _query("국제인도법", "국제 인도법", "무력분쟁법"), _query("군사법원", "국제인도법"),
    ]))
    assert [term for _, term in pairs] == ["국제인도법", "국제 인도법", "무력분쟁법", "군사법원"]


# ---------------------------------------------------------------------------
# 국가법령정보
# ---------------------------------------------------------------------------

LAW_XML = """<?xml version="1.0" encoding="UTF-8"?><LawSearch><totalCnt>1</totalCnt>
<law id="1"><법령일련번호>290125</법령일련번호><법령명한글><![CDATA[군사법원법]]></법령명한글>
<법령ID>001623</법령ID><공포일자>20261210</공포일자>
<법령상세링크>/DRF/lawService.do?OC=myid&amp;target=law&amp;MST=290125&amp;type=HTML</법령상세링크>
</law></LawSearch>""".encode()

ADMRUL_XML = """<?xml version="1.0" encoding="UTF-8"?><AdmRulSearch>
<admrul id="1"><행정규칙일련번호>2100000259640</행정규칙일련번호>
<행정규칙명><![CDATA[국방부검찰단의 조직에 관한 훈령]]></행정규칙명><발령일자>20250425</발령일자>
<소관부처명>국방부</소관부처명></admrul></AdmRulSearch>""".encode()

NHRCK_XML = """<?xml version="1.0" encoding="UTF-8"?><Nhrck>
<nhrck id="1"><결정문일련번호>3787</결정문일련번호><사건명><![CDATA[조종장교 선발 시 현역 군인 배제]]></사건명>
<위원회명>국가인권위원회 군인권보호위원회</위원회명><의결일자>2026.12.04</의결일자>
<결정문상세링크>/DRF/lawService.do?OC=myid&amp;target=nhrck&amp;ID=3787&amp;type=HTML</결정문상세링크>
</nhrck></Nhrck>""".encode()


class _Response:
    def __init__(self, content: bytes):
        self.content = content

    def raise_for_status(self) -> None:
        return None


class _LawClient:
    def __init__(self, by_target):
        self.by_target = by_target
        self.calls: list[dict] = []

    def get(self, url, params=None, **kwargs):
        self.calls.append(dict(params))
        return _Response(self.by_target.get(params["target"], b"<LawSearch></LawSearch>"))


def test_law_sends_single_terms_and_body_search_for_precedents():
    client = _LawClient({"law": LAW_XML})
    connector = _bare(
        LawOpenApiConnector, client, law_targets=["law", "prec"],
        law_search_scope={"prec": 2}, law_date_param={"prec": "prncYd"},
    )
    items = list(connector.discover(date(2026, 11, 20), date(2026, 12, 20),
                                    [_query("군사법원", "군사재판")]))

    assert all(" OR " not in call["query"] for call in client.calls)
    assert {call["query"] for call in client.calls} == {"군사법원", "군사재판"}
    prec_calls = [c for c in client.calls if c["target"] == "prec"]
    assert all(c["search"] == 2 and c["prncYd"] == "20261120~20261220" for c in prec_calls)
    assert all("search" not in c for c in client.calls if c["target"] == "law")
    # 두 용어에 모두 걸린 같은 법령은 한 번만
    assert len(items) == 1


def test_law_links_do_not_expose_the_user_id():
    client = _LawClient({"law": LAW_XML, "nhrck": NHRCK_XML})
    connector = _bare(LawOpenApiConnector, client, law_targets=["law", "nhrck"])
    connector._now = lambda: None
    items = list(connector.discover(date(2026, 11, 20), date(2026, 12, 20), [_query("군")]))
    resources = [connector.normalize(item) for item in items]

    assert [r.landing_url for r in resources] == [
        "https://www.law.go.kr/LSW/lsInfoP.do?lsiSeq=290125",
        "https://www.law.go.kr/DRF/lawService.do?target=nhrck&ID=3787&type=HTML",
    ]
    assert all("myid" not in r.landing_url for r in resources)
    decision = resources[1]
    assert decision.title_original == "조종장교 선발 시 현역 군인 배제"
    assert decision.publication_date == date(2026, 12, 4)
    assert decision.publisher == "국가인권위원회 군인권보호위원회"


def test_old_administrative_rule_is_outside_the_window():
    """행정규칙의 날짜 필드는 '발령일자'입니다. 읽지 못하면 오래된 훈령이 모두 통과합니다."""
    client = _LawClient({"admrul": ADMRUL_XML})
    connector = _bare(LawOpenApiConnector, client, law_targets=["admrul"])
    items = list(connector.discover(date(2026, 11, 20), date(2026, 12, 20), [_query("군사법원")]))
    assert items == []
    record = _parse_law_xml(ADMRUL_XML)[0]
    assert _public_link("admrul", record).endswith("admRulSeq=2100000259640")


# ---------------------------------------------------------------------------
# PRISM v3
# ---------------------------------------------------------------------------

PRISM_LIST = {
    "resultCode": "0", "resultMsg": "NORMAL_SERVICE", "totalCount": 3,
    "research": [
        {"research_id": "1290000-202600001", "research_name": "군 사법제도 개선방안 연구",
         "organ_name": "국방부", "researcher_name": "홍길동", "biz_name": "국방",
         "research_date": "2026-03-02", "issued_year": "2026", "report_open_yn": "공개"},
        {"research_id": "3690000-202600013", "research_name": "생활폐기물 수집운반 대행업체 평가 용역",
         "organ_name": "울산광역시 중구", "biz_name": "폐기물", "report_open_yn": "공개"},
        {"research_id": "1290000-202600002", "research_name": "군 사법제도 운영 실태",
         "organ_name": "국방부", "biz_name": "국방", "report_open_yn": "비공개"},
    ],
}
PRISM_DETAIL = {
    "resultCode": "0", "resultMsg": "NORMAL SERVICE", "research_id": "1290000-202600001",
    "research": {"research_name": "군 사법제도 개선방안 연구", "organ_name": "국방부",
                 "research_start_date": "2026-03-02", "research_end_date": "2026-12-10",
                 "research_outline": "1. 개요<br />2. 현황"},
    "contract": {"researcher_name": "홍길동"},
    "reportInfo": {
        "url": [{"file_url": "https://api.prism.go.kr/file/a.pdf", "file_type": "연구보고서",
                 "file_name": "군 사법제도 개선방안 연구.pdf"}],
        "title": "군 사법제도 개선방안 연구", "summary": "군&nbsp;사법제도의&nbsp;개선",
        "keyword": "군 사법제도, 군사법원", "issuedYear": "2026",
    },
    "use": "",
    "kogl": {"kogl_open_yn": "저작물 민간이용 동의",
             "kogl_content": "[국방부]가 보유한 자료는 [제1유형:출처표시] 조건에 따라 이용할 수 있습니다."},
}


class _PrismClient:
    def __init__(self, listing=PRISM_LIST, detail=PRISM_DETAIL):
        self.listing, self.detail = listing, detail
        self.calls: list[tuple[str, dict]] = []

    def get_json(self, url, params=None, **kwargs):
        self.calls.append((url, dict(params)))
        return self.detail if url.endswith("/detail") else self.listing


def test_prism_lists_by_date_filters_by_title_then_fetches_detail():
    client = _PrismClient()
    connector = _bare(PrismConnector, client)
    connector._now = lambda: None
    items = list(connector.discover(date(2026, 11, 20), date(2026, 12, 20),
                                    [_query("군 사법제도", "군사법원")]))

    list_calls = [p for url, p in client.calls if url.endswith("/list")]
    assert list_calls[0]["start_date"] == "20241220"   # 연구 시작일을 2년 거슬러 조회
    assert list_calls[0]["end_date"] == "20261220"
    assert "researchNm" not in list_calls[0]            # v3 목록은 검색어를 받지 않음
    # 관련 없는 과제·비공개 과제는 상세를 조회하지 않음
    detail_ids = [p["research_id"] for url, p in client.calls if url.endswith("/detail")]
    assert detail_ids == ["1290000-202600001"]

    resource = connector.normalize(items[0])
    assert resource.title_original == "군 사법제도 개선방안 연구"
    assert resource.download_url == "https://api.prism.go.kr/file/a.pdf"
    assert resource.publication_date == date(2026, 12, 10)
    assert resource.abstract_original == "군 사법제도의 개선"
    assert resource.keywords == ["군 사법제도", "군사법원"]
    assert "제1유형" in resource.license and resource.license_unknown is False
    assert resource.official_identifier == "prism:1290000-202600001"


def test_prism_gateway_error_is_a_failure_not_an_empty_result():
    client = _PrismClient(listing={"OpenAPI_ServiceResponse": {"cmmMsgHeader": {
        "errMsg": "SERVICE ERROR", "returnAuthMsg": "SERVICE_KEY_IS_NOT_REGISTERED_ERROR",
        "returnReasonCode": "30"}}})
    connector = _bare(PrismConnector, client)
    assert list(connector.discover(date(2026, 11, 20), date(2026, 12, 20), [_query("군")])) == []
    assert connector.query_failures == 1
    assert "SERVICE_KEY_IS_NOT_REGISTERED_ERROR" in connector.last_query_error


def test_prism_item_without_detail_is_skipped():
    raw = RawItem(source_id="prism", payload={"list": {}, "detail": {}})
    connector = _bare(PrismConnector, _PrismClient())
    assert connector.normalize(raw) is None


def test_prism_skips_research_whose_report_is_not_uploaded_yet():
    detail = {**PRISM_DETAIL, "reportInfo": {"url": [], "title": ""}}
    connector = _bare(PrismConnector, _PrismClient(detail=detail))
    items = list(connector.discover(date(2026, 11, 20), date(2026, 12, 20), [_query("군 사법제도")]))
    assert items == []


# ---------------------------------------------------------------------------
# KCI Open API
# ---------------------------------------------------------------------------

def _kci_xml(*records: str) -> bytes:
    return ("<?xml version='1.0' encoding='UTF-8'?><MetaData><inputData><key>k</key></inputData>"
            "<outputData><result><total>2</total></result>" + "".join(records)
            + "</outputData></MetaData>").encode()


def _kci_record(article_id: str, title: str, year: str, month: str) -> str:
    return f"""<record><journalInfo><journal-name>강원법학</journal-name>
    <publisher-name>비교법학연구소</publisher-name><pub-year>{year}</pub-year><pub-mon>{month}</pub-mon>
    <volume>74</volume><issue /></journalInfo>
    <articleInfo article-id="{article_id}"><article-categories>기타법학</article-categories>
    <title-group><article-title lang="original"><![CDATA[{title}]]></article-title>
    <article-title lang="english"><![CDATA[A Study]]></article-title></title-group>
    <author-group><author>홍길동(국방대학교)</author><author>김철수</author></author-group>
    <abstract-group><abstract lang="original"><![CDATA[군사법원 제도를 검토한다.]]></abstract></abstract-group>
    <doi>10.33982/klr.2026.74.1</doi>
    <url>https://www.kci.go.kr/kciportal/ci/sereArticleSearch/ciSereArtiView.kci?sereArticleSearchBean.artiId={article_id}</url>
    </articleInfo></record>"""


class _KciClient:
    def __init__(self, content: bytes):
        self.content = content
        self.calls: list[dict] = []

    def get(self, url, params=None, **kwargs):
        self.calls.append(dict(params))
        return _Response(self.content)


def test_kci_api_record_is_read_from_its_nested_structure():
    record = _parse_kci_api_xml(_kci_xml(_kci_record("ART003060412", "군사법원에 관한 소고", "2026", "12")))[0]
    assert record["article_id"] == "ART003060412"
    assert record["title"] == "군사법원에 관한 소고"
    assert record["authors"] == ["홍길동(국방대학교)", "김철수"]
    assert (record["pub_year"], record["pub_mon"]) == ("2026", "12")


def test_kci_uses_open_api_when_a_key_exists_and_drops_old_issues():
    client = _KciClient(_kci_xml(
        _kci_record("ART1", "군사법원에 관한 소고", "2026", "12"),
        _kci_record("ART2", "군사법원 연혁", "2026", "02"),
    ))
    connector = _bare(KciConnector, client)

    class _Api:
        endpoint = "https://example.test/kci"

    connector.config.method = lambda name: _Api() if name == "OPEN_API" else None
    connector.publication_floor = date(2026, 11, 19)
    connector._now = lambda: None
    items = list(connector.discover(date(2026, 1, 1), date(2026, 12, 20), [_query("군사법원", "군사재판")]))

    assert {call["title"] for call in client.calls} == {"군사법원", "군사재판"}
    assert all(call["sortNm"] == "pubiYr" and call["sortDir"] == "desc" for call in client.calls)
    assert len(client.calls) == 2                      # 용어당 한 번
    assert [item.payload["article_id"] for item in items] == ["ART1"]   # 2월호 제외, 중복 제거

    resource = connector.normalize(items[0])
    assert resource.title_original == "군사법원에 관한 소고"
    assert resource.publication_date == date(2026, 12, 1)
    assert resource.journal_or_series == "강원법학"
    assert resource.doi == "10.33982/klr.2026.74.1"
    assert resource.landing_url.endswith("artiId=ART1")
    assert resource.license_unknown is True


# ---------------------------------------------------------------------------
# 소스별 발행일 기준
# ---------------------------------------------------------------------------

def test_source_can_override_the_publication_age_limit():
    from src.discovery.pipeline import Pipeline

    pipeline = Pipeline.__new__(Pipeline)
    pipeline._publication_cutoff = date(2026, 11, 19)
    pipeline._window_until = date(2026, 12, 20)

    class _Source:
        source_id = "s"

    class _Yearly(_Source):
        max_publication_age_days = 365

    class _Unlimited(_Source):
        max_publication_age_days = 0

    assert pipeline._cutoff_for(_Source()) == date(2026, 11, 19)
    assert pipeline._cutoff_for(_Yearly()) == date(2025, 12, 20)
    assert pipeline._cutoff_for(_Unlimited()) is None
    pipeline._publication_cutoff = None          # 백필에서는 소스 설정도 적용하지 않음
    assert pipeline._cutoff_for(_Yearly()) is None


def test_download_policy_follows_the_operator_rule():
    """받을 수 있으면 받고, 정책상 불가능한 사이트만 링크로 남깁니다."""
    import yaml
    from pathlib import Path
    from src.validators.license_validator import LicenseValidator

    root = Path(__file__).resolve().parents[1]
    sources = {s["source_id"]: s for s in yaml.safe_load((root / "config/sources.yaml").read_text(encoding="utf-8"))["sources"]}
    assert all(s["download_policy"] != "manual_review" for s in sources.values())
    for source_id in ("nars", "prism", "jpri", "ioj", "kicj", "kida"):
        assert sources[source_id]["download_policy"] == "allowed"
    for source_id in ("riss", "ssrn"):
        assert sources[source_id]["download_policy"] == "link_only"

    # 이용허락 표시가 없어도 공개 다운로드를 허용하는 소스의 자료는 받을 수 있어야 합니다.
    assert LicenseValidator().assess("", source_download_policy="allowed").is_open is True
    assert LicenseValidator().assess("", source_download_policy="oa_only").is_open is False


def test_confirmed_open_access_copies_are_downloadable():
    """색인이 오픈액세스 사본임을 확인해 준 자료는 라이선스 이름이 없어도 받습니다."""
    from src.validators.license_validator import LicenseValidator

    validator = LicenseValidator()
    for label in ("오픈액세스 PDF 확인", "오픈액세스(라이선스 미표기)", "DOAJ 등재 오픈액세스"):
        assessment = validator.assess(label, source_download_policy="oa_only")
        assert assessment.is_open is True
        assert assessment.redistributable is False
    # 낱말이 들어 있다는 것만으로는 공개로 보지 않습니다.
    for text in ("오픈액세스 아님", "오픈액세스 여부 미확인", "https://example.org/오픈액세스-약관", "All rights reserved"):
        assert validator.assess(text, source_download_policy="oa_only").is_open is False
    assert validator.assess("cc-by", source_download_policy="oa_only").redistributable is True


def test_crossref_finds_an_open_licence_listed_after_a_publisher_one():
    from src.connectors.crossref import _license_of

    item = {"license": [
        {"URL": "https://www.elsevier.com/tdm/userlicense/1.0/"},
        {"URL": "https://creativecommons.org/licenses/by/4.0/"},
    ]}
    assert _license_of(item) == ("https://creativecommons.org/licenses/by/4.0/", True)
    assert _license_of({"license": [{"URL": "https://www.elsevier.com/tdm/userlicense/1.0/"}]}) == (
        "https://www.elsevier.com/tdm/userlicense/1.0/", False)
    assert _license_of({}) == ("", False)


def test_requests_to_private_addresses_are_refused():
    import httpx
    import pytest
    from src.http_client import PoliteClient, is_public_host

    for host in ("127.0.0.1", "localhost", "169.254.169.254", "10.0.0.5", "192.168.0.1", "::1", ""):
        assert is_public_host(host) is False
    assert is_public_host("8.8.8.8") is True

    client = PoliteClient(user_agent="t/1.0", rate_limit_rps=0, respect_robots=False,
                          max_retries=0, block_private_hosts=True)
    try:
        with pytest.raises(httpx.RequestError):
            client._client.get("http://169.254.169.254/latest/meta-data/")
    finally:
        client.close()
