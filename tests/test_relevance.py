"""질의어 일치 판정과 Crossref 검색 방식 테스트."""

from __future__ import annotations

from datetime import date

from src.connectors.crossref import CrossrefConnector
from src.models import Query
from src.relevance import any_term_in_text, is_acronym, is_stale, term_in_text


def test_phrase_match_ignores_case_and_whitespace():
    assert term_in_text("international humanitarian law", "On International  Humanitarian\nLaw today")
    assert not term_in_text("international humanitarian law", "International pellet watch")


def test_acronym_matches_whole_word_only():
    assert is_acronym("IHL") and not is_acronym("law") and not is_acronym("Military Law")
    assert term_in_text("IHL", "Compliance with IHL in sieges")
    assert not term_in_text("IHL", "While this holds")          # 부분 문자열
    assert not term_in_text("IHL", "the ihl gene family")        # 소문자 낱말
    assert any_term_in_text(["LOAC", "law of armed conflict"], "The Law of Armed Conflict")


class _Client:
    def __init__(self, items_by_term):
        self.items_by_term = items_by_term
        self.calls: list[dict] = []

    def get_json(self, url, params=None, **kwargs):
        self.calls.append(dict(params))
        return {"message": {"items": self.items_by_term.get(params["query.bibliographic"], [])}}


def _connector(client) -> CrossrefConnector:
    connector = CrossrefConnector.__new__(CrossrefConnector)
    connector.query_failures = 0
    connector.last_query_error = ""
    connector.publication_floor = date(2026, 11, 19)

    class _Method:
        endpoint = "https://api.crossref.org/works"

    class _App:
        @staticmethod
        def get(key, default=None):
            return default

    class _Ctx:
        contact_email = ""
        app = _App()

    class _Config:
        source_id = "crossref"
        max_items_per_run = 200

    _Ctx.client = client
    connector.ctx = _Ctx()
    connector.config = _Config()
    connector.require_method = lambda name: _Method()
    connector._limit = lambda: 200
    return connector


def _query() -> Query:
    return Query(
        query_string='"international humanitarian law" OR "law of armed conflict" OR IHL OR LOAC',
        language="en",
        original_terms=["international humanitarian law"],
        expanded_terms=["law of armed conflict", "IHL", "LOAC"],
        exclude_terms=["veterinary"],
    )


def test_crossref_sends_one_phrase_per_request_sorted_by_relevance():
    client = _Client({})
    list(_connector(client).discover(date(2026, 12, 10), date(2026, 12, 19), [_query()]))

    sent = [c["query.bibliographic"] for c in client.calls]
    assert sent == ["international humanitarian law", "law of armed conflict"]   # 약어는 보내지 않음
    assert all(c["sort"] == "relevance" for c in client.calls)
    assert all(" OR " not in term for term in sent)
    # 재색인된 과거 논문을 막는 발행일 하한 — 월 단위 날짜를 놓치지 않게 그 달 1일로 넓힘
    assert all("from-pub-date:2026-11-01" in c["filter"] for c in client.calls)


def test_crossref_has_no_publication_floor_for_backfill():
    client = _Client({})
    connector = _connector(client)
    connector.publication_floor = None
    list(connector.discover(date(2023, 1, 1), date(2026, 12, 19), [_query()]))
    assert all("from-pub-date" not in c["filter"] for c in client.calls)


def test_phrase_match_ignores_punctuation():
    assert term_in_text("law of armed conflict", "The law-of-armed-conflict framework")
    assert term_in_text("command responsibility", "Command, responsibility?") is True


def test_crossref_keeps_only_items_that_contain_the_term():
    relevant = {"DOI": "10.1234/a", "title": ["Sieges under international humanitarian law"]}
    junk = {"DOI": "10.1234/b", "title": ["Field synergy principle for convective heat transfer"]}
    in_abstract = {"DOI": "10.1234/c", "title": ["Drones"], "abstract": "…the law of armed conflict…"}
    excluded = {
        "DOI": "10.1234/d",
        "title": ["Veterinary ethics and international humanitarian law"],
    }
    client = _Client({
        "international humanitarian law": [relevant, junk, excluded],
        "law of armed conflict": [in_abstract, relevant],
    })
    items = list(_connector(client).discover(date(2026, 12, 10), date(2026, 12, 19), [_query()]))

    assert [i.payload["DOI"] for i in items] == ["10.1234/a", "10.1234/c"]


CUTOFF = date(2026, 11, 19)   # 실행일 2026-12-20 기준 31일 전


def test_precise_old_publication_is_stale():
    assert is_stale(date(2023, 5, 17), None, CUTOFF)
    assert is_stale(date(2026, 11, 18), None, CUTOFF)
    assert not is_stale(date(2026, 11, 19), None, CUTOFF)
    assert not is_stale(date(2026, 12, 10), None, CUTOFF)


def test_unknown_publication_date_is_kept():
    assert not is_stale(None, None, CUTOFF)


def test_month_precision_date_is_judged_by_month_end():
    """'2026-11' 은 11월 1일로 들어옵니다. 11월 말일이 기준일 이후면 버리지 않습니다."""
    assert not is_stale(date(2026, 11, 1), None, CUTOFF)
    assert is_stale(date(2026, 10, 1), None, CUTOFF)


def test_year_precision_date_uses_registration_date():
    """'2026' 은 1월 1일로 들어옵니다. 올해 자료를 1월 발행으로 오인해 버리지 않습니다."""
    assert not is_stale(date(2026, 1, 1), None, CUTOFF)
    assert not is_stale(date(2026, 1, 1), date(2026, 12, 15), CUTOFF)
    assert is_stale(date(2026, 1, 1), date(2026, 1, 20), CUTOFF)   # 실제로 연초에 등록된 자료
    assert is_stale(date(2023, 1, 1), None, CUTOFF)                # 지난 해 자료


def test_later_of_publication_and_registration_decides():
    """발행일과 등록일이 둘 다 있으면 늦은 날짜가 기간 안에 있어야 합니다."""
    # 오래전에 발행되고 오래전에 등록된 자료 (1986년 논문 등)
    assert is_stale(date(1986, 6, 1), date(2002, 7, 26), CUTOFF)
    assert is_stale(date(2025, 3, 10), date(2026, 10, 30), CUTOFF)
    # 발행은 조금 전이지만 이번 기간에 등록된 자료
    assert not is_stale(date(2026, 9, 30), date(2026, 12, 15), CUTOFF)
    # 등록이 먼저 되고 이번 기간에 발행된 자료
    assert not is_stale(date(2026, 12, 10), date(2026, 10, 1), CUTOFF)
    # 등록일만 아는 자료
    assert not is_stale(None, date(2026, 12, 1), CUTOFF)
    assert is_stale(None, date(2026, 10, 1), CUTOFF)


def test_bad_age_setting_falls_back_to_default():
    from src.relevance import max_publication_age_days

    class _App:
        def __init__(self, value):
            self.value = value

        def get(self, key, default=None):
            return self.value

    assert max_publication_age_days(_App("31")) == 31
    assert max_publication_age_days(_App("한달")) == 31
    assert max_publication_age_days(_App(None)) == 31
    assert max_publication_age_days(_App(0)) == 0
