"""권리·라이선스 확인 4단계 (PRD v2.1 §8.4, §18.5).

OA 라이선스 또는 공공누리 등 권리정보를 저장하고, 불명확하면
`license_unknown=True` 로 두어 외부 재배포 없이 내부 색인·링크 중심으로 처리합니다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..models import Resource

logger = logging.getLogger(__name__)

#: 명시적으로 재사용이 허용된 라이선스 표지
OPEN_LICENSE_MARKERS = (
    "cc-by",
    "cc by",
    "cc0",
    "creativecommons",
    "public domain",
    "publicdomain",
    "open government licence",
    "mit",
    "apache-2.0",
)

#: 학회가 공식 누리집에 원문을 공개했지만 CC 등 이용허락 표시는 없는 논문 (KCI).
KCI_OPEN_LABEL = "학회 공개 원문(라이선스 미표기)"

#: 라이선스 이름은 없지만 색인이 "오픈액세스 사본"임을 확인해 준 경우 Connector 가 붙이는 표지.
#: 권리 문구 안에 '오픈액세스'라는 낱말이 들어 있다는 것만으로는 공개로 보지 않도록
#: (예: "오픈액세스 아님") 정확히 이 표지와 같을 때만 인정합니다.
CONFIRMED_OA_LABELS = frozenset({
    "오픈액세스 PDF 확인",           # Semantic Scholar: isOpenAccess + openAccessPdf
    "오픈액세스(라이선스 미표기)",    # Unpaywall: best_oa_location, 라이선스 없음
    "DOAJ 등재 오픈액세스",          # DOAJ
    "CORE 오픈액세스",               # CORE
    KCI_OPEN_LABEL,                  # KCI: 학술지 누리집이 로그인 없이 PDF 제공
})

#: 공공누리 유형 (제1유형만 상업적 이용까지 자유)
KOGL_MARKERS = ("공공누리", "kogl", "제1유형", "제2유형", "제3유형", "제4유형")


@dataclass
class LicenseAssessment:
    """라이선스 판정 결과."""

    license_name: str
    is_open: bool
    redistributable: bool
    note: str = ""


class LicenseValidator:
    """라이선스 문자열을 해석해 내부 보관/외부 재배포 가능 여부를 나눕니다."""

    def assess(self, license_text: str | None, *, source_download_policy: str = "") -> LicenseAssessment:
        text = (license_text or "").strip()
        lowered = text.lower()

        if not text and source_download_policy == "allowed":
            # 이용허락 표시는 없지만 소스 자체가 공개 다운로드를 허용합니다 (공공기관 발간물 등).
            return LicenseAssessment(
                license_name="",
                is_open=True,
                redistributable=False,
                note="소스 정책상 공개 다운로드가 허용된 자료입니다.",
            )

        if not text:
            return LicenseAssessment(
                license_name="",
                is_open=False,
                redistributable=False,
                note="라이선스 정보가 없어 불명확(license_unknown)으로 처리합니다.",
            )

        if any(marker in lowered for marker in OPEN_LICENSE_MARKERS):
            return LicenseAssessment(
                license_name=text,
                is_open=True,
                # CC-BY-NC/ND 계열은 내부 보관은 되지만 재배포 조건이 붙습니다.
                redistributable="-nd" not in lowered and "noderiv" not in lowered,
                note="오픈 라이선스 확인",
            )

        if text in CONFIRMED_OA_LABELS:
            return LicenseAssessment(
                license_name=text,
                is_open=True,
                # 재사용 조건은 알 수 없으므로 내부 열람용으로만 둡니다.
                redistributable=False,
                note="오픈액세스 사본 확인 (재사용 라이선스 미확인)",
            )

        if any(marker in lowered for marker in KOGL_MARKERS):
            first_type = "제1유형" in text or "type1" in lowered
            return LicenseAssessment(
                license_name=text,
                is_open=True,
                redistributable=first_type,
                note="공공누리 확인 — 유형별 이용조건을 준수하세요.",
            )

        if source_download_policy == "allowed":
            return LicenseAssessment(
                license_name=text,
                is_open=True,
                redistributable=False,
                note="소스 정책상 공개 다운로드가 허용된 자료입니다.",
            )

        return LicenseAssessment(
            license_name=text,
            is_open=False,
            redistributable=False,
            note="라이선스 해석이 불명확합니다. 내부 색인·링크 중심으로 처리합니다.",
        )

    # ------------------------------------------------------------------
    def apply(self, resource: Resource, *, source_download_policy: str = "") -> Resource:
        """판정 결과를 자료에 반영합니다."""
        assessment = self.assess(resource.license, source_download_policy=source_download_policy)
        resource.license = assessment.license_name
        resource.license_unknown = not assessment.is_open
        if assessment.note:
            logger.debug("[license] %s → %s", resource.best_title()[:40], assessment.note)
        return resource
