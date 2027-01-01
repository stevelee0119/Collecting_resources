"""받은 파일이 정말 그 논문인지 확인합니다.

링크 검증은 "주소가 열리는가", 파일 검증은 "문서 형식이 맞는가"만 봅니다. 그래서 다른 논문이나
안내문 PDF 가 와도 통과합니다. 여기서는 본문 앞쪽에 그 논문의 제목이나 DOI 가 실제로 있는지 봅니다.

앞쪽만 보는 이유: 뒤쪽 참고문헌에는 **다른** 논문의 제목과 DOI 가 나옵니다.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Sequence

from ..extractors import ExtractedText
from ..models import ErrorCode, Resource, ValidationResult
from ..normalizers.normalize import normalize_doi

#: 제목을 찾을 앞쪽 쪽수
HEAD_PAGES = 3
#: 제목 낱말이 이 비율 이상 나오면 같은 논문으로 봅니다. 줄바꿈으로 제목이 끊긴 PDF 를 위한
#: 기준입니다. (2027-01-02 실측: 맞는 논문 1.0, 주제가 비슷한 다른 논문은 최고 0.7)
MIN_WORD_COVERAGE = 0.9
#: 낱말 비율을 쓸 수 있는 최소 낱말 수. 짧은 제목은 흔한 낱말만으로도 맞아 버립니다.
MIN_WORDS = 5
#: 이보다 짧은 제목은 우연히 들어 있을 수 있어 근거로 쓰지 않습니다.
MIN_TITLE_CHARS = 8
#: 앞쪽에서 읽은 글자가 이보다 적으면 대조할 수 없는 파일(스캔본 등)로 봅니다.
MIN_HEAD_CHARS = 300
#: 글자를 읽지 못한 파일 중 이 쪽수보다 적은 것은 논문이 아니라 안내문일 수 있습니다.
MIN_UNREADABLE_PAGES = 4

_HANGUL_RE = re.compile(r"[가-힣]")


def _squash(text: str | None) -> str:
    normalized = unicodedata.normalize("NFKC", html.unescape(text or ""))
    return re.sub(r"[\W_]+", "", normalized).casefold()


def check_identity(
    resource: Resource, extracted: ExtractedText, known_titles: Sequence[str] = ()
) -> ValidationResult:
    """파일 앞쪽에서 제목·DOI 를 찾습니다.

    `details["basis"]` 는 근거(title / doi / words / unreadable)입니다. `unreadable` 은 글자를
    읽지 못해 **대조하지 못한** 경우이며, 호출 측이 그 사실을 기록해야 합니다.
    """
    head = "".join(extracted.pages[:HEAD_PAGES]) or extracted.text[:8000]
    text = _squash(head)
    own_titles = [t for t in (resource.title_original, resource.title_ko) if t]

    for title in [*own_titles, *known_titles]:
        needle = _squash(title)
        if len(needle) >= MIN_TITLE_CHARS and needle in text:
            return _passed("title", "제목 일치")
    doi = _squash(normalize_doi(resource.doi))
    if doi and doi in text:
        return _passed("doi", "DOI 일치")
    for title in own_titles:
        words = {w for w in map(_squash, title.split()) if len(w) >= 2}
        if len(words) >= MIN_WORDS:
            coverage = sum(w in text for w in words) / len(words)
            if coverage >= MIN_WORD_COVERAGE:
                return _passed("words", f"제목 낱말 일치 ({coverage:.0%})")

    if _unreadable(own_titles, known_titles, head, text):
        if extracted.page_count >= MIN_UNREADABLE_PAGES:
            return _passed("unreadable", "파일의 글자를 읽지 못해 제목을 대조하지 못했습니다.")
        return _failed("글자를 읽을 수 없는 짧은 파일이라 논문 원문으로 보지 않습니다.")
    return _failed("받은 파일의 앞부분에 이 논문의 제목이나 DOI 가 없습니다.")


def _unreadable(
    own_titles: Sequence[str], known_titles: Sequence[str], head: str, text: str
) -> bool:
    if len(text) < MIN_HEAD_CHARS:
        return True
    # 글꼴 정보가 깨진 국문 PDF 는 한글이 전혀 다른 기호로 읽힙니다. 영문 제목을 아는 경우에는
    # 위에서 이미 대조했으므로, 한글 제목밖에 모르는 경우만 "읽지 못함"으로 봅니다.
    korean_only = all(_HANGUL_RE.search(t) for t in [*own_titles, *known_titles])
    return korean_only and not _HANGUL_RE.search(head)


def _passed(basis: str, reason: str) -> ValidationResult:
    return ValidationResult(valid=True, stage="identity", reason=reason, details={"basis": basis})


def _failed(reason: str) -> ValidationResult:
    return ValidationResult(
        valid=False, stage="identity", reason=reason,
        error_code=ErrorCode.DOCUMENT_MISMATCH.value,
    )
