"""국내 공공 소스 응답 진단 (수동 실행용).

각 API 를 최소한으로 호출해 응답의 상태·형태만 출력합니다.
요청 주소와 인증값은 출력하지 않습니다.

    python scripts/diagnose_sources.py
"""

from __future__ import annotations

import os
import re
import sys
from datetime import date, timedelta

import httpx

TODAY = date.today()
TERM = "군사법원"
OR_QUERY = "국제인도법 OR 국제 인도법 OR 무력분쟁법"


def _mask(text: str) -> str:
    for name in ("LAW_GO_KR_OC", "DATA_GO_KR_API_KEY", "KCI_API_KEY"):
        value = os.environ.get(name) or ""
        if len(value) >= 4:
            text = text.replace(value, "***")
    return text


def call(label: str, url: str, params: dict, *, head: int = 500) -> str:
    try:
        response = httpx.get(url, params=params, timeout=30, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001 - 진단 도구: 주소가 담긴 예외 본문은 출력하지 않음
        print(f"[{label}] 요청 실패: {type(exc).__name__}")
        return ""
    body = response.text
    compact = re.sub(r"\s+", " ", body)
    print(f"[{label}] HTTP {response.status_code} · {response.headers.get('content-type', '')} · {len(body)}자")
    print("    " + _mask(re.sub(r"OC=[^&\"<\s]*", "OC=***", compact)[:head]))
    return body


def count(body: str, tag: str) -> str:
    match = re.search(rf"<{tag}>\s*(\d+)\s*</{tag}>", body)
    return match.group(1) if match else "?"


def law() -> None:
    oc = os.environ.get("LAW_GO_KR_OC") or ""
    print(f"\n===== 국가법령정보 (OC 설정: {'예' if oc else '아니오'}) =====")
    url = "https://www.law.go.kr/DRF/lawSearch.do"
    base = {"OC": oc, "type": "XML", "display": 3, "page": 1}
    span = f"{(TODAY - timedelta(days=60)):%Y%m%d}~{TODAY:%Y%m%d}"
    probes = [
        ("법령·단일어", {"target": "law", "query": TERM}),
        ("법령·OR문장", {"target": "law", "query": OR_QUERY}),
        ("법령·본문검색", {"target": "law", "query": TERM, "search": 2}),
        ("행정규칙·단일어", {"target": "admrul", "query": TERM}),
        ("판례·단일어", {"target": "prec", "query": TERM}),
        ("판례·본문검색", {"target": "prec", "query": TERM, "search": 2}),
        ("판례·본문+최근60일", {"target": "prec", "query": TERM, "search": 2, "prncYd": span}),
        ("판례·최근60일(검색어 없음)", {"target": "prec", "prncYd": span}),
        ("인권위 결정문·단일어", {"target": "nhrck", "query": "군인"}),
        ("인권위 결정문·본문검색", {"target": "nhrck", "query": "군인", "search": 2}),
    ]
    for label, extra in probes:
        body = call(label, url, {**base, **extra}, head=420)
        print(f"    totalCnt={count(body, 'totalCnt')}")


def prism() -> None:
    key = os.environ.get("DATA_GO_KR_API_KEY") or ""
    print(f"\n===== PRISM v3 (키 설정: {'예' if key else '아니오'}) =====")
    base_url = "https://apis.data.go.kr/1741000/prism_v3"
    since = TODAY - timedelta(days=90)
    first_id = ""
    for label, fmt in (("목록·YYYYMMDD", "%Y%m%d"), ("목록·YYYY-MM-DD", "%Y-%m-%d")):
        body = call(
            label,
            f"{base_url}/getResearchList_v3",
            {
                "serviceKey": key, "start_date": since.strftime(fmt), "end_date": TODAY.strftime(fmt),
                "numOfRows": 3, "pageNo": 1, "type": "json",
            },
            head=1300,
        )
        match = re.search(r'"research_id"\s*:\s*"([^"]+)"', body) or re.search(
            r"<research_id>([^<]+)</research_id>", body
        )
        if match and not first_id:
            first_id = match.group(1)
    if first_id:
        call(
            "상세",
            f"{base_url}/getResearchDetail_v3",
            {"serviceKey": key, "research_id": first_id, "type": "json"},
            head=2600,
        )
    else:
        print("    목록에서 research_id 를 찾지 못해 상세 조회를 건너뜁니다.")


def kci() -> None:
    key = os.environ.get("KCI_API_KEY") or ""
    print(f"\n===== KCI Open API (키 설정: {'예' if key else '아니오'}) =====")
    url = "https://open.kci.go.kr/po/openapi/openApiSearch.kci"
    base = {"apiCode": "articleSearch", "key": key, "title": TERM, "displayCount": 100}
    this_month = f"{TODAY:%Y%m}"
    last_month = f"{(TODAY.replace(day=1) - timedelta(days=1)):%Y%m}"
    probes = [
        ("조건 없음", {}),
        ("pubiYr=올해", {"pubiYr": TODAY.year}),
        ("dateFrom~dateTo(최근 두 달)", {"dateFrom": last_month, "dateTo": this_month}),
        ("pubYear=올해", {"pubYear": TODAY.year}),
        ("sortNm=pubiYr desc", {"sortNm": "pubiYr", "sortDir": "desc"}),
        ("OR문장", {"title": OR_QUERY, "displayCount": 3}),
    ]
    for label, extra in probes:
        body = call(label, url, {**base, **extra}, head=200)
        months = re.findall(r"<pub-year>\s*(\d+)\s*</pub-year>\s*<pub-mon>\s*(\d*)\s*</pub-mon>", body)
        print(f"    total={count(body, 'total')} · 받은 건수={len(months)} · 발행연월(앞 12건)={['-'.join(m) for m in months[:12]]}")
    body = call("레코드 1건 전체", url, {**base, "displayCount": 1}, head=10)
    match = re.search(r"<record>.*?</record>", body, flags=re.S)
    if match:
        print("    " + _mask(re.sub(r"\s+", " ", match.group(0))[:3500]))


if __name__ == "__main__":
    wanted = set(sys.argv[1:]) or {"law", "prism", "kci"}
    if "law" in wanted:
        law()
    if "prism" in wanted:
        prism()
    if "kci" in wanted:
        kci()
