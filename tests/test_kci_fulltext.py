"""KCI 무료 원문 내려받기 테스트 (2027-01-02 실제 페이지에서 필요한 부분만 옮김)."""

from __future__ import annotations

from datetime import date
from urllib.parse import urlparse

import pytest

from src.connectors.kci_fulltext import (
    KciFulltextResolver,
    cc_license,
    load_kjc_codes,
    squash,
)
from src.discovery.pipeline import Pipeline
from src.extractors import ExtractedText
from src.http_client import (
    PoliteClient,
    SharedHostState,
    parse_robots_rules,
    robots_rules_allow,
)
from src.models import AccessMode, ErrorCode, Resource, RunType
from src.validators import check_identity
from tests.conftest import minimal_pdf

KJC = "https://journal.kci.go.kr"
KS = "https://koreascience.or.kr"

TITLE = "디지털포렌식 산업의 지정제도 설계와 법제 개선 방안 연구"
TITLE_EN = (
    "A Study on the Designation System for the Digital Forensics Industry "
    "and Legislative Improvement Measures"
)
ART = "ART003418989"


def kjc_page(code="ksavs", art=ART, title=f"{TITLE_EN} ({TITLE})", *, pdf=True, cc=""):
    pdf_tag = (
        f'<meta name="citation_pdf_url" content="{KJC}/{code}/archive/articlePdf?artiId={art}">'
        if pdf else ""
    )
    ccl = (
        f'<a rel="license" target="_blank" href="http://creativecommons.org/licenses/{cc}/4.0/">'
        if cc else "<p>No CCL information provided</p>"
    )
    return (
        f'<html><head><title>x</title><meta name="citation_title" content="{title}">{pdf_tag}'
        f'</head><body><div id="cclCon">{ccl}</div></body></html>'
    )


KS_JOURNAL = f"""
<a href="{KS}/journal/JNJBBH/v22n3.page?lang=ko" class="u-link-v5"> 제22권3호 </a>
<a href="{KS}/journal/JNJBBH/v22n2.page?lang=ko" class="u-link-v5"> 제22권2호 </a>
<a href="{KS}/article/JAKO202629250467915.page?lang=ko">

    방위산업범죄 수사의 어려움과 개선방안

</a>"""
KS_ISSUE = f'<a href="{KS}/article/JAKO202600000000001.page?lang=ko">지난 호에 실린 논문의 제목</a>'
KS_ARTICLE = f"""<meta name="citation_doi" content="10.15683/kosdi.2026.9.30.842">
<meta name="citation_title" content="A Study on the Challenges in Investigating Defense Crimes">
<meta name="citation_pdf_url" content="{KS}:443/article/JAKO202629250467915.pdf">"""

KJC_ROBOTS = "User-agent: *\nAllow: /\nDisallow: /po/poDownload.kci\n"
KS_ROBOTS = "User-agent: *\nDisallow: /*.pdf$\nDisallow: /*.PDF$\n\nUser-agent: Googlebot\nDisallow:\n"


class _Response:
    def __init__(self, url, content: bytes, content_type: str, status: int = 200):
        self.url, self.content, self.status_code = url, content, status
        self.headers = {"Content-Type": content_type}
        self.text = content.decode("utf-8", errors="ignore")

    def raise_for_status(self):
        assert self.status_code < 400

    def iter_bytes(self, size):
        yield self.content

    def close(self):
        pass


class _Web:
    """정해 둔 주소만 답하는 누리집. robots 판정은 실제 코드를 씁니다."""

    def __init__(self, pages: dict[str, str | bytes], api: bytes = b"<r/>"):
        self.pages, self.api, self.calls = pages, api, []

    def robots_permits(self, url):
        text = KS_ROBOTS if "koreascience" in url else KJC_ROBOTS
        parsed = urlparse(url)
        return robots_rules_allow(parse_robots_rules(text, "DL-RCIS/2.1"), parsed.path, parsed.query)

    def get(self, url, params=None, **kwargs):
        if "openApiSearch" in url:
            return _Response(url, self.api, "text/xml")
        self.calls.append(url)
        body = self.pages.get(url)
        if body is None:
            return _Response(url, b"", "text/html", 404)
        if isinstance(body, bytes):
            return _Response(url, body, "application/pdf")
        return _Response(url, body.encode(), "text/html;charset=UTF-8")

    stream_get = get


@pytest.fixture
def fulltext_config(settings):
    return settings.sources.get("kci").fulltext


def _paper(title=TITLE, journal="소프트웨어포렌식 논문지", art=ART, doi=""):
    return Resource(
        source_id="kci", title_original=title, title_ko=title, journal_or_series=journal,
        official_identifier=art, doi=doi,
    )


# --- 원문 위치 찾기 ------------------------------------------------------------

def test_open_article_on_kjc_is_a_candidate(fulltext_config):
    url = f"{KJC}/ksavs/archive/articleView?artiId={ART}"
    web = _Web({url: kjc_page()})
    found = KciFulltextResolver(web, fulltext_config).find(_paper())
    assert found.candidate.url == f"{KJC}/ksavs/archive/articlePdf?artiId={ART}"
    assert found.candidate.is_open_access
    assert found.candidate.license == "학회 공개 원문(라이선스 미표기)"

    web.pages[url] = kjc_page(cc="by-nc-nd")
    licensed = KciFulltextResolver(web, fulltext_config).find(_paper())
    assert licensed.candidate.license == "CC BY-NC-ND 4.0"


def test_article_the_society_did_not_open_stays_a_link(fulltext_config):
    title = "디지털포렌식 수사관 경력단계별 역량체계기반 교육필요수준 분석"
    web = _Web({
        f"{KJC}/kltp/archive/articleView?artiId=ART003415676":
            kjc_page("kltp", "ART003415676", title, pdf=False),
    })
    found = KciFulltextResolver(web, fulltext_config).find(
        _paper(title, "법이론실무연구", "ART003415676")
    )
    assert found.candidate is None and len(web.calls) == 1


def test_page_of_another_article_is_ignored(fulltext_config):
    web = _Web({f"{KJC}/ksavs/archive/articleView?artiId={ART}": kjc_page(title="전혀 다른 논문")})
    assert KciFulltextResolver(web, fulltext_config).find(_paper()).candidate is None


def test_pdf_address_on_another_site_is_ignored(fulltext_config):
    page = kjc_page().replace(f'content="{KJC}', 'content="https://elsewhere.example')
    web = _Web({f"{KJC}/ksavs/archive/articleView?artiId={ART}": page})
    assert KciFulltextResolver(web, fulltext_config).find(_paper()).candidate is None


def test_koreascience_gives_only_the_page_because_robots_blocks_pdf(fulltext_config):
    article = f"{KS}/article/JAKO202629250467915.page?lang=ko"
    web = _Web({
        f"{KS}/journal/JNJBBH.page?lang=ko": KS_JOURNAL,
        f"{KS}/journal/JNJBBH/v22n2.page?lang=ko": KS_ISSUE,
        article: KS_ARTICLE,
    })
    resolver = KciFulltextResolver(web, fulltext_config)
    paper = _paper("방위산업범죄 수사의 어려움과 개선방안", "한국재난정보학회 논문집", "ART003389808")
    found = resolver.find(paper)
    assert found.candidate is None and found.page_url == article
    assert not any(url.endswith(".pdf") for url in web.calls)

    web.calls.clear()   # 같은 학술지의 호 목록은 한 번만 읽습니다.
    assert resolver.find(_paper("실리지 않은 논문", "한국재난정보학회 논문집")).page_url == ""
    assert web.calls == []
    # DOI 가 다르면 제목이 같아도 다른 논문입니다.
    assert resolver.find(paper.model_copy(update={"doi": "10.1/other"})).page_url == ""


def test_unknown_journal_and_disabled_setting_make_no_request(fulltext_config):
    web = _Web({})
    KciFulltextResolver(web, fulltext_config).find(_paper(journal="목록에 없는 학술지"))
    KciFulltextResolver(web, None).find(_paper())
    KciFulltextResolver(web, {**fulltext_config, "max_requests_per_run": 0}).find(_paper())
    assert web.calls == []


def test_dead_site_is_given_up_after_two_failures(fulltext_config):
    class Dead(_Web):
        def get(self, url, **kwargs):
            self.calls.append(url)
            raise OSError("down")

    web = Dead({})
    resolver = KciFulltextResolver(web, fulltext_config)
    for _ in range(5):
        assert resolver.find(_paper()).candidate is None
    assert len(web.calls) == 2


def test_journal_list_covers_the_known_journals():
    codes = load_kjc_codes("kjc_journals.yaml")
    assert len({c for group in codes.values() for c in group}) == 114
    assert codes[squash("선진국방연구")] == ("jams",) and codes[squash("군사")] == ("imhc",)
    assert codes[squash("인문논총")] == ("snu-ioh", "ifhs")   # 이름이 같은 학술지 둘


def test_cc_license_reads_the_deed_address():
    assert cc_license('<a href="https://creativecommons.org/publicdomain/zero/1.0/">') == "CC0 1.0"
    assert cc_license("<p>No CCL information provided</p>") == ""


# --- robots.txt ---------------------------------------------------------------

def test_robots_wildcards_and_specific_groups():
    def allowed(text, path, agent="DL-RCIS/2.1 (bot)"):
        return robots_rules_allow(parse_robots_rules(text, agent), path)

    assert not allowed(KS_ROBOTS, "/article/JAKO1.pdf")
    assert allowed(KS_ROBOTS, "/article/JAKO1.page")
    assert allowed(KS_ROBOTS, "/article/JAKO1.pdf", "Googlebot/2.1")
    assert allowed(KJC_ROBOTS, "/ksavs/archive/articlePdf")
    assert not allowed(KJC_ROBOTS, "/po/poDownload.kci")
    assert not allowed("User-agent: a\nUser-agent: dl-rcis\nDisallow: /\n\nUser-agent: *\nAllow: /", "/x")
    assert allowed("User-agent: *\nDisallow: /a\nAllow: /a/b", "/a/b/c")
    assert allowed("", "/x")


def test_unreadable_robots_is_not_a_permission(monkeypatch):
    class Resp:
        status_code, text = 503, ""

    monkeypatch.setattr("src.http_client.httpx.get", lambda *a, **k: Resp())
    with PoliteClient(user_agent="DL-RCIS/2.1") as client:
        assert not client.robots_permits("https://a.example/x")
        Resp.status_code = 404
        assert client.robots_permits("https://b.example/x")


def test_unfollowed_redirect_is_not_reused_for_a_following_request():
    with PoliteClient(user_agent="t", shared=SharedHostState("t")) as client:
        following = client._memo_key("GET", "https://a.example/", {}, {})
        assert following != client._memo_key(
            "GET", "https://a.example/", {}, {"follow_redirects": False}
        )
        assert following == client._memo_key(
            "GET", "https://a.example/", {}, {"follow_redirects": True}
        )


# --- 받은 파일이 그 논문인지 ------------------------------------------------------

FILLER = " 본문 내용이 이어집니다." * 60


def _doc(*pages, count=10):
    return ExtractedText(text="\n".join(pages), pages=list(pages), page_count=count)


def test_identity_accepts_the_same_paper():
    # 실제 PDF 처럼 제목의 띄어쓰기가 사라지거나 줄이 나뉜 경우
    assert check_identity(_paper(), _doc("디지털포렌식산업의지정제도설계와\n법제개선방안연구" + FILLER)).valid
    assert check_identity(_paper(), _doc(TITLE_EN + FILLER), [TITLE_EN]).valid
    by_doi = check_identity(_paper(doi="10.29056/jsf.2026.12.02"),
                            _doc("http://dx.doi.org/10.29056/jsf.2026.12.02" + FILLER))
    assert by_doi.details["basis"] == "doi"
    split = "디지털포렌식 산업의 (요약) 지정제도 설계와 머리말 법제 개선 방안 연구"
    assert check_identity(_paper(), _doc(split + FILLER)).details["basis"] == "words"


def test_identity_rejects_other_papers_and_notices():
    similar = "AI 생성 및 조작 증거에 대한 디지털 포렌식 분석에 관한 연구"
    wrong = check_identity(_paper(), _doc(similar + FILLER))
    assert not wrong.valid and wrong.error_code == ErrorCode.DOCUMENT_MISMATCH.value
    # 참고문헌에만 제목이 나오는 다른 논문
    assert not check_identity(_paper(), _doc(similar + FILLER, FILLER, FILLER, TITLE)).valid
    assert not check_identity(_paper(), _doc("원문을 제공하지 않습니다.", count=1)).valid


def test_scanned_paper_is_kept_but_marked_unchecked():
    scanned = check_identity(_paper(), _doc("", "", "", count=20))
    assert scanned.valid and scanned.details["basis"] == "unreadable"


# --- 수집 전체 흐름 ---------------------------------------------------------------

def _api(title=TITLE):
    return f"""<?xml version="1.0" encoding="UTF-8"?><MetaData><outputData><record>
<journalInfo><journal-name>소프트웨어포렌식 논문지</journal-name><pub-year>2026</pub-year>
<pub-mon>12</pub-mon></journalInfo><articleInfo article-id="{ART}"><title-group>
<article-title lang="original">{title}</article-title></title-group></articleInfo>
</record></outputData></MetaData>""".encode()


def _run(settings, repo, monkeypatch, pages):
    monkeypatch.setenv("KCI_API_KEY", "secret-key")
    web = _Web(pages, _api())
    monkeypatch.setattr(Pipeline, "_client_for", lambda self, source: web)
    settings.sources.sources = [s for s in settings.sources.sources if s.source_id == "kci"]
    with Pipeline(settings, repo) as pipeline:
        pipeline._oa_resolver = pipeline._crossref_resolver = None
        report = pipeline.run(
            RunType.DAILY_INCREMENTAL, since=date(2026, 12, 1), until=date(2027, 1, 2)
        )
    return report, web


VIEW = f"{KJC}/ksavs/archive/articleView?artiId={ART}"
PDF = f"{KJC}/ksavs/archive/articlePdf?artiId={ART}"


def test_link_only_paper_is_filled_when_found_again(settings, repo, monkeypatch):
    first, _ = _run(settings, repo, monkeypatch, {VIEW: kjc_page(pdf=False)})
    assert first.new_count == 1
    assert repo.all_resources()[0].access_mode == AccessMode.LINK_ONLY

    pages = {VIEW: kjc_page(), PDF: minimal_pdf(TITLE_EN)}
    second, _ = _run(settings, repo, monkeypatch, pages)
    assert second.new_count == 0 and second.updated_count == 1
    stored = repo.all_resources()
    assert len(stored) == 1 and stored[0].access_mode == AccessMode.DOWNLOADED
    assert stored[0].license == "학회 공개 원문(라이선스 미표기)" and not stored[0].license_unknown
    assert stored[0].file_path.endswith(".pdf") and "secret-key" not in stored[0].model_dump_json()

    third, web = _run(settings, repo, monkeypatch, pages)
    assert third.updated_count == 0 and web.calls == []   # 받은 논문은 다시 받지 않음


def test_wrong_pdf_is_thrown_away(settings, repo, monkeypatch):
    pages = {VIEW: kjc_page(), PDF: minimal_pdf("Notice about an entirely different article " * 20)}
    _run(settings, repo, monkeypatch, pages)
    stored = repo.all_resources()[0]
    assert stored.access_mode == AccessMode.LINK_ONLY and not stored.file_path
    assert stored.error_code == ErrorCode.DOCUMENT_MISMATCH.value and not stored.file_sha256
    assert not list(settings.app.path("storage.staging_dir").rglob("*.pdf"))


def test_koreascience_pdf_from_another_index_is_blocked(settings):
    """Unpaywall 등이 KoreaScience PDF 주소를 알려 줘도 robots.txt 를 지킵니다."""
    from src.connectors.kci import KciConnector
    from src.models import DownloadCandidate

    connector = KciConnector.__new__(KciConnector)
    connector.config = settings.sources.get("kci")
    connector.ctx = type("Ctx", (), {"client": _Web({})})()
    blocked = connector.check_access_policy(
        DownloadCandidate(url=f"{KS}/article/JAKO1.pdf", is_open_access=True)
    )
    assert not blocked.allowed and blocked.error_code == ErrorCode.POLICY_BLOCKED.value
    assert connector.check_access_policy(DownloadCandidate(url=PDF, is_open_access=True)).allowed
