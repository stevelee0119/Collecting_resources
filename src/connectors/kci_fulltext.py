"""KCI 논문의 무료 원문 위치 찾기.

KCI 목록 API 는 원문 주소도 이용허락도 알려 주지 않습니다. 그래서 학회가 원문을 공개한
공식 누리집에서 그 논문의 페이지를 찾아, **페이지가 스스로 PDF 주소를 내건 경우에만**
원문 위치로 인정합니다. 로그인·결제·robots.txt 로 막힌 곳은 지나가지 않습니다.

경로 (2027-01-02 실제 페이지로 확인):

1. KJC 학술지 누리집 (`journal.kci.go.kr`, 한국연구재단 운영)
   논문 페이지 주소를 KCI 논문번호(ART…)로 바로 만들 수 있습니다. 학회가 원문을 공개한
   논문만 `citation_pdf_url` 이 있고, 공개하지 않은 논문에는 그 표시가 없습니다.
   robots.txt 는 원문 주소(`/{학술지}/archive/articlePdf`)를 막지 않습니다.
2. KoreaScience (`koreascience.or.kr`, KISTI 운영)
   로그인 없이 열리지만 robots.txt 가 일반 수집기의 PDF 수집을 금지합니다
   (`Disallow: /*.pdf$`). 그래서 파일은 받지 않고, 사람이 눌러서 받을 수 있는
   논문 페이지 주소만 남깁니다.

`www.kci.go.kr` 의 원문 단추도 사람이 쓸 수는 있지만 그 누리집이 자동수집을 허용하지 않아
쓰지 않습니다.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import yaml

from ..http_client import PoliteClient
from ..models import CandidateKind, DownloadCandidate, Resource
from ..normalizers.normalize import normalize_doi
from ..validators.license_validator import KCI_OPEN_LABEL

logger = logging.getLogger(__name__)

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"

ARTICLE_ID_RE = re.compile(r"ART\d{6,}")
_META_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_TAG_RE = re.compile(r"<[^>]+>")
_CC_RE = re.compile(
    r"""href=["']https?://creativecommons\.org/(licenses|publicdomain)/([a-z-]+)/([\d.]+)""",
    re.IGNORECASE,
)
_KS_ARTICLE_RE = re.compile(
    r"""<a\b[^>]*href=["']([^"']*/article/JAKO\d+\.page[^"']*)["'][^>]*>(.*?)</a>""",
    re.IGNORECASE | re.DOTALL,
)
_KS_ISSUE_RE = r"""href=["']([^"']*/journal/{code}/v\w+\.page)(?:\?lang=ko)?["']"""

#: 한 호스트가 이만큼 연달아 실패하면 그 실행에서는 더 두드리지 않습니다.
#: (같은 클라이언트를 쓰는 KCI 목록 조회까지 차단기가 막지 않도록 그보다 낮게 둡니다.)
MAX_HOST_FAILURES = 2


@dataclass
class FulltextFinding:
    """무료 원문을 찾은 결과."""

    #: 자동으로 받아도 되는 파일. 없으면 None.
    candidate: DownloadCandidate | None = None
    #: 사람이 로그인 없이 원문을 열 수 있는 페이지.
    page_url: str = ""


def squash(text: str | None) -> str:
    """제목 비교용 — 글자와 숫자만 남깁니다 (띄어쓰기·문장부호·구분점 차이 무시)."""
    return re.sub(r"[\W_]+", "", html.unescape(text or "")).casefold()


def meta_values(page: str, name: str) -> list[str]:
    """`<meta name="…" content="…">` 값 목록 (속성 순서와 무관)."""
    values = []
    for tag in _META_RE.findall(page):
        attrs = {k.lower(): (a or b) for k, a, b in _ATTR_RE.findall(tag)}
        if attrs.get("name", "").lower() == name and attrs.get("content", "").strip():
            values.append(html.unescape(attrs["content"]).strip())
    return values


def cc_license(page: str) -> str:
    """페이지가 내건 CC 이용허락. 예: `CC BY-NC-ND 4.0`. 없으면 빈 문자열."""
    match = _CC_RE.search(page)
    if not match:
        return ""
    family, code, version = match.groups()
    if family.lower() == "publicdomain":
        return f"CC0 {version}" if code.lower() == "zero" else "Public Domain"
    return f"CC {code.upper()} {version}"


def load_kjc_codes(filename: str | None) -> dict[str, tuple[str, ...]]:
    """`config/` 아래 학술지 목록 파일 → {정리한 학술지명: 누리집 코드들}."""
    if not filename:
        return {}
    data = yaml.safe_load((CONFIG_DIR / filename).read_text(encoding="utf-8")) or {}
    return {
        squash(name): tuple(map(str, code if isinstance(code, list) else [code]))
        for name, code in (data.get("journals") or {}).items()
    }


class KciFulltextResolver:
    """KCI 논문 1건의 무료 원문 위치를 찾습니다 (실행 1회 동안 학술지 정보를 기억)."""

    def __init__(self, client: PoliteClient, config: dict[str, Any] | None):
        config = config or {}
        self.client = client
        self.enabled = bool(config.get("enabled", False))
        self.requests_left = int(config.get("max_requests_per_run", 300))

        kjc = config.get("kjc") or {}
        self.kjc_base = str(kjc.get("base_url") or "").rstrip("/")
        self._kjc_codes = load_kjc_codes(kjc.get("journals_file")) if self.enabled else {}

        ks = config.get("koreascience") or {}
        self.ks_base = str(ks.get("base_url") or "").rstrip("/")
        self.ks_issues = max(1, int(ks.get("recent_issues", 3)))
        self._ks_codes = {squash(k): str(v) for k, v in (ks.get("journals") or {}).items()}
        self._ks_index: dict[str, dict[str, str]] = {}

        self._failures: dict[str, int] = {}

    # ------------------------------------------------------------------
    def find(self, resource: Resource) -> FulltextFinding:
        """무료 원문을 찾습니다. 못 찾거나 오류가 나면 빈 결과를 돌려줍니다."""
        if not self.enabled:
            return FulltextFinding()
        for route in (self._via_kjc, self._via_koreascience):
            try:
                finding = route(resource)
            except Exception as exc:  # noqa: BLE001 - 원문 탐색 실패가 수집을 멈추면 안 됩니다.
                logger.info("[kci] 원문 탐색 실패 (%s): %s", route.__name__, exc)
                continue
            if finding:
                return finding
        return FulltextFinding()

    # ------------------------------------------------------------------
    # 1) KJC 학술지 누리집
    # ------------------------------------------------------------------
    def _via_kjc(self, resource: Resource) -> FulltextFinding | None:
        if not self.kjc_base or not ARTICLE_ID_RE.fullmatch(resource.official_identifier or ""):
            return None
        for code in self._kjc_codes.get(squash(resource.journal_or_series), ()):
            if finding := self._kjc_article(code, resource):
                return finding
        return None

    def _kjc_article(self, code: str, resource: Resource) -> FulltextFinding | None:
        article_id = resource.official_identifier
        url = f"{self.kjc_base}/{code}/archive/articleView?artiId={article_id}"
        page = self._page(url)
        if not page:
            return None
        own_title = squash(resource.title_original)
        titles = [squash(t) for t in meta_values(page, "citation_title")]
        # 논문번호가 틀리거나 누리집이 안내 페이지를 돌려주면 제목이 다릅니다.
        if not own_title or not any(own_title in t for t in titles):
            return None
        pdf_url = self._pdf_url(page, url)
        if not pdf_url or article_id not in pdf_url:
            return None     # 학회가 원문을 공개하지 않은 논문
        # 제목은 "영문 (국문)" 처럼 붙어 있습니다. 아는 제목을 빼면 다른 언어 제목이 남습니다.
        others = [rest for t in titles if len(rest := t.replace(own_title, "")) >= 20]
        return self._finding(resource, page, url, pdf_url, others, "kjc")

    # ------------------------------------------------------------------
    # 2) KoreaScience — 링크만
    # ------------------------------------------------------------------
    def _via_koreascience(self, resource: Resource) -> FulltextFinding | None:
        code = self._ks_codes.get(squash(resource.journal_or_series))
        wanted = squash(resource.title_original)
        if not self.ks_base or not code or not wanted:
            return None
        url = self._koreascience_index(code).get(wanted)
        if not url:
            return None
        page = self._page(url)
        if not page:
            return None
        found_doi = normalize_doi(next(iter(meta_values(page, "citation_doi")), ""))
        if resource.doi and found_doi and normalize_doi(resource.doi) != found_doi:
            return None
        pdf_url = self._pdf_url(page, url)
        if not pdf_url:
            return None
        # robots.txt 가 PDF 를 막고 있으면 candidate 없이 페이지 주소만 남습니다.
        # 나중에 KISTI 가 허용으로 바꾸면 그때부터 자동으로 받습니다.
        return self._finding(
            resource, page, url, pdf_url, meta_values(page, "citation_title"),
            "koreascience",
        )

    def _koreascience_index(self, code: str) -> dict[str, str]:
        """최근 호들의 {제목: 논문 페이지}. 학술지마다 실행당 한 번만 만듭니다."""
        if code in self._ks_index:
            return self._ks_index[code]
        index: dict[str, str] = {}
        latest_url = f"{self.ks_base}/journal/{code}.page?lang=ko"
        latest = self._page(latest_url)
        pages = [latest] if latest else []
        issues = list(dict.fromkeys(
            urljoin(latest_url, html.unescape(href))
            for href in re.findall(_KS_ISSUE_RE.format(code=re.escape(code)), latest or "")
        ))
        # 학술지 첫 화면이 이미 최신 호를 보여 주므로 그다음 호부터 읽습니다.
        for issue_url in issues[1 : self.ks_issues]:
            if page := self._page(f"{issue_url}?lang=ko"):
                pages.append(page)
        for page in pages:
            for href, inner in _KS_ARTICLE_RE.findall(page):
                if title := squash(_TAG_RE.sub(" ", inner)):
                    index.setdefault(title, urljoin(latest_url, html.unescape(href)))
        self._ks_index[code] = index
        return index

    # ------------------------------------------------------------------
    # 공통
    # ------------------------------------------------------------------
    def _finding(
        self, resource: Resource, page: str, page_url: str, pdf_url: str,
        titles: list[str], origin: str,
    ) -> FulltextFinding:
        if not self.client.robots_permits(pdf_url):
            logger.info("[kci] robots.txt 가 PDF 수집을 막아 페이지 링크만 남깁니다: %s", page_url)
            return FulltextFinding(page_url=page_url)
        return FulltextFinding(
            candidate=DownloadCandidate(
                url=pdf_url,
                kind=CandidateKind.DIRECT_FILE,
                source_id=resource.source_id,
                license=cc_license(page) or KCI_OPEN_LABEL,
                is_open_access=True,
                origin=origin,
                known_titles=titles,
            ),
            page_url=page_url,
        )

    @staticmethod
    def _pdf_url(page: str, page_url: str) -> str:
        """페이지가 내건 PDF 주소. 같은 누리집 안의 https 주소만 인정합니다."""
        for value in meta_values(page, "citation_pdf_url"):
            parsed = urlparse(urljoin(page_url, value))
            if parsed.scheme == "https" and parsed.hostname == urlparse(page_url).hostname:
                return parsed._replace(netloc=parsed.hostname or "").geturl()
        return ""

    def _page(self, url: str) -> str:
        """HTML 페이지를 읽습니다. 다른 누리집으로 넘기면 따라가지 않습니다."""
        host = urlparse(url).netloc
        if self._failures.get(host, 0) >= MAX_HOST_FAILURES:
            return ""
        if self.requests_left <= 0:
            return ""
        if not self.client.robots_permits(url):
            logger.info("[kci] robots.txt 가 허용하지 않아 읽지 않습니다: %s", url)
            return ""
        self.requests_left -= 1
        try:
            response = self.client.get(url, follow_redirects=False, max_retries=1)
        except Exception:
            self._failures[host] = self._failures.get(host, 0) + 1
            raise
        self._failures[host] = 0
        if response.status_code != 200:
            return ""
        if "html" not in response.headers.get("Content-Type", "").lower():
            return ""
        return response.text
