"""실제 메일을 읽지 않는 지연 생성 메일함. 시드·번호가 같으면 원본도 같다.

296통 샘플의 문서 57종·내용 이미지 26종 비율을 참고해 첨부 20%, 내용 이미지
10%, 서명 로고 10%를 둔다. 실제 분포의 복제는 아니며 RTF·대형 파일은 제외한다.
"""

from __future__ import annotations

import bisect
import hashlib
import random
import struct
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from io import BytesIO

from PIL import Image

from features.ingestion.synth import ci_child, ci_root, mail, u
from mailmgr.features.ingestion.adapters.outlook_com import ComFolder
from mailmgr.features.ingestion.capture import Captured, CopyRef
from mailmgr.features.ingestion.domain.props import (
    PR_ATTACH_CONTENT_ID,
    PR_ATTACH_LONG_FILENAME,
    PR_ATTACH_METHOD,
    PR_ATTACH_MIME_TAG,
    PR_ATTACHMENT_HIDDEN,
    PT_LONG,
    AttachmentBag,
    Prop,
)

INBOX = ComFolder("scale-inbox", "scale-store", "합성/받은 편지함")
BASE = datetime(2024, 1, 1, tzinfo=UTC)
PEOPLE = ("김민수", "박지훈", "이서연", "정하늘", "최수진", "강도윤")
DEPARTMENTS = ("설비기술팀", "품질보증팀", "생산관리팀", "구매팀")
EQUIPMENT = ("배전반", "냉각펌프", "열교환기", "압축기", "제어반", "컨베이어")
TEMPLATES = (
    "{equipment} 정기 점검 결과를 공유합니다. 절연저항 {number} MΩ, 진동 측정값은 기준 이내입니다. "
    "첨부한 기록을 검토하고 조치 담당자와 다음 검사 일정을 회신해 주세요.",
    "{equipment} 예비품 구매 요청입니다. 수량 {number}개와 납기 {date}를 확인했습니다. "
    "공급업체 견적과 예산을 비교한 뒤 발주 승인을 부탁드립니다.",
    "{equipment} 시운전 회의는 {date}에 진행합니다. 생산 정지 시간 {number}분을 확보해 주세요. "
    "안전 조치, 작업 허가, 담당 부서별 준비 현황을 논의하겠습니다.",
    "{equipment} 품질 이상 원인 분석 결과입니다. 지난달 대비 불량률이 {number}퍼센트 감소했습니다. "
    "변경한 운전 조건을 유지하고 일주일 뒤 재측정할 예정입니다.",
    "{equipment} 작업 인수인계 사항을 전달합니다. 관리 번호 {number}번 작업은 {date}까지 완료합니다. "
    "현장 확인 후 특이 사항과 완료 보고서를 보내 주세요.",
)


def image_bytes(decorative: bool) -> bytes:
    fp = BytesIO()
    Image.new("RGB", (240, 64) if decorative else (480, 400), "navy").save(fp, format="PNG")
    return fp.getvalue()


class SyntheticMailbox:
    """목록은 정렬된 수정 시각에 이진 탐색한다(COM 서버의 DASL 필터를 대신한다).

    5만 개 MessageBag를 메모리에 미리 만들지 않아 측정 RSS에 생성기 보관 비용이 섞이지 않는다.
    """

    def __init__(self, count: int, seed: int = 20261109) -> None:
        self.count, self.seed = count, seed
        self.fetched = 0
        self.listed = 0
        self._images = {False: image_bytes(False), True: image_bytes(True)}

    def modified(self, number: int) -> datetime:
        return BASE + timedelta(minutes=number * 20)

    @property
    def now(self) -> datetime:
        return self.modified(self.count - 1) + timedelta(minutes=5)

    def store_info(self, folder: ComFolder) -> tuple[str, str]:
        return folder.store_id, "합성 메일함"

    def list_items(self, folder: ComFolder, since_utc: datetime | None) -> Iterator[CopyRef]:
        first = 0
        if since_utc is not None:
            first = bisect.bisect_right(range(self.count), since_utc, key=self.modified)
        for number in range(first, self.count):
            self.listed += 1
            yield CopyRef(
                f"scale-{number}",
                hashlib.md5(f"scale-{number}".encode()).hexdigest(),  # noqa: S324 - 합성 식별자
                f"scale-{number}@example.test",
                self.modified(number).isoformat().replace("+00:00", "Z"),
                entry_id=f"scale-{number}",
            )

    def fetch(self, ref: CopyRef, folder: ComFolder) -> Captured:
        self.fetched += 1
        return self.message(int(ref.copy_key.split("-")[1]))

    def message(self, number: int) -> Captured:
        group, turn = divmod(number, 4)
        rng = random.Random(self.seed + group)  # noqa: S311 - 고정 시험 데이터
        person = rng.choice(PEOPLE)
        department = rng.choice(DEPARTMENTS)
        equipment = rng.choice(EQUIPMENT)
        title = f"{equipment} {department} 검토 {group}"
        root = group * 4
        threaded = group % 5 < 3
        reply = threaded and turn > 0
        short = number % 5 == 1 and reply
        automated = group % 7 == 0 and not threaded
        text = TEMPLATES[group % len(TEMPLATES)].format(
            equipment=equipment, number=rng.randrange(10, 500), date=self.modified(number).date()
        )
        if short:
            text = "확인했습니다. 예정대로 진행하겠습니다."
        if automated:
            text = f"자동 발송: {equipment} 일일 운전 알림. 처리 건수 {number % 80}. 회신하지 마세요."
        html = f"<html><body><p>{text}</p>"
        if number % 4 == 0:
            html += (
                "<table><tr><th>설비</th><th>측정값</th></tr>"
                f"<tr><td>{equipment}</td><td>{number % 100} Ω</td></tr></table>"
            )
        attachments, data = [], {}

        def attach(name: str, mime: str, content: bytes, cid: str | None = None) -> None:
            props = {
                PR_ATTACH_LONG_FILENAME: u(name),
                PR_ATTACH_MIME_TAG: u(mime),
                PR_ATTACH_METHOD: Prop(PT_LONG, struct.pack("<i", 1)),
            }
            if cid:
                props[PR_ATTACH_CONTENT_ID] = u(cid)
                props[PR_ATTACHMENT_HIDDEN] = Prop(PT_LONG, struct.pack("<i", 1))
            data[len(attachments)] = content
            attachments.append(AttachmentBag(props=props, size=len(content)))

        if number % 5 == 0:
            # 절반은 공통 양식, 절반은 고유 문서: blob 중복 제거도 함께 측정한다.
            document = ("공통 점검 양식" if number % 10 == 0 else text + str(number)).encode()
            attach("점검기록.txt", "text/plain", document)
        if number % 10 in (2, 3):
            decorative = number % 10 == 3
            attach("서명.png" if decorative else "현장.png", "image/png", self._images[decorative], "picture")
            html += '<p><img src="cid:picture"></p>'
        if number % 5 != 0:
            html += f"<p>감사합니다.<br>{person} / {department}<br>Tel: 02-0000-1234</p>"
        if reply:
            quote = TEMPLATES[group % len(TEMPLATES)].format(
                equipment=equipment, number=42, date="2024-01-01"
            )
            html += f"<blockquote><p>{quote}</p></blockquote>"
        html += "</body></html>"
        prefix = "FW: " if reply and turn == 3 else "RE: " if reply else ""
        bag = mail(
            f"scale-{number}",
            subject=prefix + title,
            sender=(person, "noreply@example.test" if automated else f"person{number % 6}@example.test"),
            to=[("운영 담당", "owner@example.test")],
            minutes=int((self.modified(number) - datetime(2026, 3, 2, tzinfo=UTC)).total_seconds() / 60),
            html=html,
            ci=ci_child(ci_root(str(group)), turn) if reply else ci_root(str(group)),
            in_reply_to=f"scale-{root + turn - 1}" if reply else None,
            attachments=attachments,
        )
        return Captured("pst_props", bag, data)
