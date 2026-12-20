"""검색 결과의 주제 적합성 판정.

키워드 검색 API 는 질의와 무관한 자료를 돌려주는 일이 잦습니다(불리언 미지원,
최신순 정렬 등). 수집 전에 "질의어가 실제로 자료에 나타나는가"를 확인합니다.
"""

from __future__ import annotations

import calendar
import logging
import re
from collections.abc import Iterable
from datetime import date

logger = logging.getLogger(__name__)

_ACRONYM_MAX_LEN = 5


def is_acronym(term: str) -> bool:
    """IHL·LOAC 같은 짧은 대문자 약어. 부분 문자열로 찾으면 오탐이 많습니다."""
    stripped = term.strip()
    return 1 < len(stripped) <= _ACRONYM_MAX_LEN and stripped.isascii() and stripped.isupper()


def term_in_text(term: str, text: str) -> bool:
    """`term` 이 `text` 에 나타나는지 판정합니다.

    - 약어는 대소문자를 구분해 단어 단위로 찾습니다 ("IHL" 은 "while" 에 걸리지 않음).
    - 그 밖의 용어는 대소문자·공백 차이를 무시하고 구(phrase) 그대로 찾습니다.
    """
    term = term.strip()
    if not term or not text:
        return False
    if is_acronym(term):
        return re.search(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", text) is not None
    return _normalize(term) in _normalize(text)


def _normalize(value: str) -> str:
    """대소문자·공백·구두점 차이를 없앱니다 ("law-of-armed-conflict" = "law of armed conflict")."""
    return " ".join(re.sub(r"[^\w]+", " ", value.casefold(), flags=re.UNICODE).split())


def max_publication_age_days(app, default: int = 31) -> int:
    """`discovery.max_publication_age_days` 설정값. 잘못된 값이면 기본값을 씁니다."""
    raw = app.get("discovery.max_publication_age_days", default)
    try:
        value = int(raw if raw is not None else default)
    except (TypeError, ValueError):
        logger.warning(
            "discovery.max_publication_age_days 값 %r 을(를) 숫자로 읽을 수 없어 %d 일을 씁니다.",
            raw, default,
        )
        return default
    return max(value, 0)


def any_term_in_text(terms: Iterable[str], text: str) -> bool:
    return any(term_in_text(term, text) for term in terms)


def is_stale(published: date | None, registered: date | None, cutoff: date) -> bool:
    """기준일(`cutoff`)보다 오래된 자료인지 판정합니다.

    발행일과 등록일이 둘 다 있으면 **둘 중 늦은 날짜**가 기준 기간 안에 있어야 합니다
    (2026-12-20 운영자 기준). 하나만 있으면 그 날짜로 판정하고, 둘 다 모르면 버리지 않습니다.

    서지 DB 의 발행일은 연도만, 또는 연·월만 있는 경우가 많고 그때는 1월 1일·매월 1일로
    채워져 들어옵니다. 그대로 비교하면 이번 달 자료를 과거 자료로 잘못 버리므로:

    - 매월 1일(월 단위로 추정): 그 달의 말일로 봅니다.
    - 1월 1일(연 단위로 추정): 등록일이 없을 때만 그 해의 말일로 봅니다.
      등록일이 있으면 등록일이 더 정확하므로 추정하지 않습니다.
    """
    latest_published = published
    if published is not None and published.day == 1:
        if published.month == 1:
            if registered is None:
                latest_published = date(published.year, 12, 31)
        else:
            last_day = calendar.monthrange(published.year, published.month)[1]
            latest_published = date(published.year, published.month, last_day)
    known = [d for d in (latest_published, registered) if d is not None]
    if not known:
        return False
    return max(known) < cutoff
