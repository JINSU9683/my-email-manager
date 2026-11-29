"""턴 안에서만 유지하는 근거·이미지와 검색 조건 장부. 원문은 저장하지 않는다."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import Literal

from mailmgr.core.markdown.excerpt import matched_excerpt, table_header
from mailmgr.features.qa.domain.limits import MAX_RESEARCH


@dataclass(frozen=True)
class Evidence:
    number: int
    kind: Literal["passage", "chunk", "meta", "query", "calculation"]
    mail_id: int | None = None
    header: dict[str, object] = field(default_factory=dict)
    text: str = ""
    fallback: str = ""
    owner_kind: str = "mail"
    part: str = "mail_body"
    attachment_id: int | None = None
    blob_hash: str | None = None
    tool: str = ""
    conditions: dict[str, object] = field(default_factory=dict)
    count: int = 0
    mail_ids: tuple[int, ...] = ()
    mailbox_filter: dict[str, object] | None = None
    label: str = ""
    table_header: str | None = None  # 근거 확인 문맥. 저장하지 않는다.
    question: str = ""  # 이미지 답의 질문. 근거 확인 문맥이며 저장하지 않는다.
    sources: tuple[int, ...] = ()  # 계산 근거의 입력 근거 번호


@dataclass(frozen=True)
class Image:
    number: int
    mail_id: int
    blob_hash: str
    description: str


@dataclass(frozen=True)
class LedgerMap:
    evidence: Mapping[int, int]
    images: Mapping[int, int]


class Ledger:
    """add_*는 등록 번호를 반환한다. 무효 근거 문장은 None이며 번호를 소비하지 않는다."""

    def __init__(self) -> None:
        self._evidence: dict[int, Evidence] = {}
        self._chunk_numbers: dict[tuple[int, str, str, int | None, str | None, str], int] = {}
        self._images: dict[int, Image] = {}
        self._observed_mails: set[int] = set()
        self._parent: Ledger | None = None
        self._research_lock = Lock()
        self._research_used = 0
        self.searched: list[dict[str, object]] = []

    def child(self) -> Ledger:
        """근거는 독립적으로 모으고 다시 검색 한도는 턴 안에서 공유한다."""
        ledger = Ledger()
        ledger._parent = self
        return ledger

    def absorb(self, child: Ledger) -> LedgerMap:
        """완료한 자식 장부를 기존 번호 순서로 옮긴다."""
        chunks = {number: key for key, number in child._chunk_numbers.items()}
        evidence: dict[int, int] = {}
        for number in sorted(child._evidence):
            entry = child._evidence[number]
            if entry.kind == "chunk":
                mail_id, owner_kind, part, attachment_id, blob_hash, text = chunks[number]
                evidence[number] = self.add_chunk(
                    mail_id,
                    text,
                    header=entry.header,
                    owner_kind=owner_kind,
                    part=part,
                    attachment_id=attachment_id,
                    blob_hash=blob_hash,
                )
            else:
                new_number = self.next_number
                self._evidence[new_number] = replace(
                    entry, number=new_number, sources=tuple(evidence[n] for n in entry.sources)
                )
                evidence[number] = new_number
        images = {
            number: self.add_image(image.mail_id, image.blob_hash, image.description)
            for number, image in sorted(child._images.items())
        }
        self.searched.extend(child.searched)
        self.observe_mails(child._observed_mails)
        return LedgerMap(evidence, images)

    @property
    def numbers(self) -> frozenset[int]:
        return frozenset(self._evidence)

    @property
    def next_number(self) -> int:
        return len(self._evidence) + 1

    @property
    def mail_ids(self) -> frozenset[int]:
        """All registered sources, including drafts that will never be accepted."""
        evidence = tuple(self._evidence.values())
        images = tuple(self._images.values())
        return frozenset(
            [e.mail_id for e in evidence if e.mail_id is not None]
            + [mid for e in evidence for mid in e.mail_ids]
            + [image.mail_id for image in images]
        ).union(self._observed_mails)

    def observe_mails(self, mail_ids: Iterable[int]) -> None:
        """텍스트가 보인 메일은 인용 번호와 관계없이 턴에 연결한다."""
        self._observed_mails.update(mail_ids)

    def get(self, number: int) -> Evidence:
        return self._evidence[number]

    def add_chunk(
        self,
        mail_id: int,
        text: str,
        *,
        header: Mapping[str, object],
        owner_kind: str = "mail",
        part: str = "mail_body",
        attachment_id: int | None = None,
        blob_hash: str | None = None,
    ) -> int:
        """같은 위치와 원문에서 나온 조각은 턴 안에서 번호를 재사용한다."""
        key = (mail_id, owner_kind, part, attachment_id, blob_hash, text)
        if previous := self._chunk_numbers.get(key):
            return previous
        number = self.next_number
        self._evidence[number] = Evidence(
            number,
            "chunk",
            mail_id,
            dict(header),
            text[:2400],
            text[:200],
            owner_kind,
            part,
            attachment_id,
            blob_hash,
        )
        self._chunk_numbers[key] = number
        return number

    def add_passage(
        self,
        mail_id: int,
        source: str,
        excerpt: str,
        *,
        header: Mapping[str, object] | None = None,
        owner_kind: str = "mail",
        part: str = "mail_body",
        attachment_id: int | None = None,
        blob_hash: str | None = None,
    ) -> int | None:
        """source는 비교·fallback에만 쓴다. 색인 조각 번호를 보관하지 않는다."""
        matched = matched_excerpt(source, excerpt)
        if matched is None:
            return None
        return self._add_passage(mail_id, source, matched, header, owner_kind, part, attachment_id, blob_hash)

    def add_visible_passage(
        self,
        mail_id: int,
        text: str,
        *,
        header: Mapping[str, object],
        owner_kind: str,
        part: str,
        attachment_id: int | None,
        blob_hash: str | None,
    ) -> int:
        """가상 셸이 표시한 원문 조각을 그대로 등록한다. 모델의 인용 검사는 add_passage에서 한다."""
        return self._add_passage(mail_id, text, text, header, owner_kind, part, attachment_id, blob_hash)

    def _add_passage(
        self,
        mail_id: int,
        source: str,
        matched: str,
        header: Mapping[str, object] | None,
        owner_kind: str,
        part: str,
        attachment_id: int | None,
        blob_hash: str | None,
    ) -> int:
        number = self.next_number
        self._evidence[number] = Evidence(
            number,
            "passage",
            mail_id,
            dict(header or {}),
            matched,
            source[:200],
            owner_kind,
            part,
            attachment_id,
            blob_hash,
            table_header=table_header(source, matched),
        )
        return number

    def add_image_answer(
        self,
        mail_id: int,
        blob_hash: str,
        answer: str,
        *,
        question: str,
        header: Mapping[str, object] | None = None,
        attachment_id: int | None = None,
    ) -> int | None:
        """이미지 모델의 답을 근거 문장으로 등록한다.

        원문 대조를 하지 않는 유일한 경로다. 답 자체가 출처이므로 원문 일치 검사 대신
        part=image_answer로 표시하고, 근거 확인이 이미지 모델의 답임을 알고 판단하게 한다.
        빈 답은 등록하지 않는다.
        """
        text = answer.strip()
        if not text:
            return None
        number = self.next_number
        self._evidence[number] = Evidence(
            number,
            "passage",
            mail_id,
            dict(header or {}),
            text,
            ("이미지 확인: " + text)[:200],
            "image",
            "image_answer",
            attachment_id,
            blob_hash,
            question=question,
        )
        return number

    def add_meta(self, mail_id: int, header: Mapping[str, object]) -> int:
        """머리글만 등록한다. 안내용 모델 요약은 근거에서 제외한다."""
        number = self.next_number
        self._evidence[number] = Evidence(
            number, "meta", mail_id, {k: v for k, v in header.items() if k != "summary"}
        )
        return number

    def add_query(
        self,
        tool: str,
        conditions: Mapping[str, object],
        count: int,
        *,
        mail_ids: Sequence[int] = (),
        mailbox_filter: Mapping[str, object] | None = None,
        label: str = "",
        text: str = "",
    ) -> int:
        """구조화 조회 한 번의 조건·결과 수·표시할 메일 번호를 등록한다."""
        number = self.next_number
        self._evidence[number] = Evidence(
            number,
            "query",
            text=text,
            tool=tool,
            conditions=dict(conditions),
            count=count,
            mail_ids=tuple(mail_ids),
            mailbox_filter=dict(mailbox_filter) if mailbox_filter is not None else None,
            label=label,
        )
        return number

    def add_calculation(self, expression: str, result: str, sources: Sequence[int]) -> int:
        """계산기의 식과 결과를 인용할 수 있는 근거로 등록한다. sources는 이미 장부에 있는 번호다."""
        if any(n not in self._evidence for n in sources):
            raise KeyError("unknown_source")
        number = self.next_number
        self._evidence[number] = Evidence(
            number,
            "calculation",
            text=f"{expression} = {result}",
            tool="calculate",
            conditions={"expression": expression, "result": result},
            sources=tuple(dict.fromkeys(sources)),
            label="계산",
        )
        return number

    def add_image(self, mail_id: int, blob_hash: str, description: str) -> int:
        """내용 이미지에 근거와 별개의 번호를 매긴다."""
        number = len(self._images) + 1
        self._images[number] = Image(number, mail_id, blob_hash, description)
        return number

    def image(self, number: int) -> Image:
        return self._images[number]

    def record_search(self, conditions: Mapping[str, object]) -> None:
        self.searched.append(dict(conditions))

    @property
    def research_used(self) -> int:
        if self._parent is not None:
            return self._parent.research_used
        with self._research_lock:
            return self._research_used

    @research_used.setter
    def research_used(self, used: int) -> None:
        if self._parent is not None:
            self._parent.research_used = used
        else:
            with self._research_lock:
                self._research_used = used

    def use_research(self) -> bool:
        """턴 전체 2회 상한 안에서 다시 검색 횟수를 예약한다."""
        if self._parent is not None:
            return self._parent.use_research()
        with self._research_lock:
            if self._research_used >= MAX_RESEARCH:
                return False
            self._research_used += 1
            return True
