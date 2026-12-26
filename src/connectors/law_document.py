"""국가법령정보 본문(XML) → docx.

본문 조회 API(lawService.do)는 파일이 아니라 조문 단위 XML 을 돌려줍니다. 사람이 열어
보고 전문검색·요약에도 쓸 수 있도록 문단만 있는 docx 로 옮깁니다. 외부 라이브러리는
쓰지 않습니다.
응답 필드명 근거: open.law.go.kr 활용가이드 lsNwInfoGuide / admrulInfoGuide (2026-12-26 확인)
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

#: 문서 순서대로 옮길 본문 필드 → 처음 나올 때 붙일 소제목 ("" = 소제목 없음)
BODY_FIELDS: dict[str, str] = {
    "조문내용": "", "항내용": "", "호내용": "", "목내용": "",
    "부칙내용": "부칙",
    "별표제목": "별표", "별표내용": "",
    "개정문내용": "개정문", "제개정이유내용": "제개정이유",
    "판시사항": "판시사항", "판결요지": "판결요지", "참조조문": "참조조문",
    "참조판례": "참조판례", "판례내용": "판례내용",
}
#: 파일 링크 필드 → 문서 끝에 주소로 남깁니다.
LINK_FIELDS = ("별표서식PDF파일링크", "별표서식파일링크", "첨부파일링크")
#: 본문이 이보다 짧으면 본문을 받지 못한 것으로 봅니다 (첨부파일로만 제공되는 규정 등).
MIN_BODY_CHARS = 100

_BREAK_RE = re.compile(r"<br\s*/?>|</p>", re.IGNORECASE)
#: 꺾쇠로 시작하는 HTML 태그만 지웁니다. "<개정 2026. 12. 1.>" 은 법령 본문입니다.
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^<>]*>")


def body_paragraphs(root: ET.Element) -> tuple[list[str], list[str], int]:
    """(본문 문단, 파일 링크, 본문 글자 수)."""
    paragraphs: list[str] = []
    links: list[str] = []
    headed: set[str] = set()
    chars = 0
    for node in root.iter():
        tag = node.tag.split("}")[-1]
        text = "".join(node.itertext()).strip() if tag in BODY_FIELDS else (node.text or "").strip()
        if not text:
            continue
        if tag in BODY_FIELDS:
            lines = [
                line.strip()
                for line in _HTML_TAG_RE.sub("", _BREAK_RE.sub("\n", text)).splitlines()
                if line.strip()
            ]
            if not lines:
                continue
            heading = BODY_FIELDS[tag]
            if heading and heading not in headed:
                headed.add(heading)
                paragraphs.append(f"[{heading}]")
            paragraphs.extend(lines)
            chars += sum(map(len, lines))
        elif tag in LINK_FIELDS:
            url = f"https://www.law.go.kr{text}" if text.startswith("/") else text
            # 사용자 식별자(OC)가 섞인 주소는 남기지 않습니다.
            if url.startswith("http") and "OC=" not in url and url not in links:
                links.append(url)
    return paragraphs, links, chars


def write_docx(path: Path, title: str, paragraphs: list[str]) -> None:
    """문단만 있는 최소 docx. 같은 내용이면 항상 같은 파일(해시)이 되도록 시각을 고정합니다."""

    def para(text: str, bold: bool = False) -> str:
        clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        style = "<w:rPr><w:b/></w:rPr>" if bold else ""
        return f'<w:p><w:r>{style}<w:t xml:space="preserve">{escape(clean)}</w:t></w:r></w:p>\n'

    body = para(title, bold=True) + "".join(
        para(p, bold=p.startswith("[") and p.endswith("]")) for p in paragraphs
    )
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
            'officedocument.wordprocessingml.document.main+xml"/></Types>'
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="word/document.xml"/></Relationships>'
        ),
        "word/document.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body>{body}</w:body></w:document>"
        ),
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, content.encode("utf-8"))
