"""대화의 근거·이미지 장부와 턴마다 새로 세는 검색 조건."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from itertools import chain, islice
from threading import Lock
from typing import Any, Literal

from mailmgr.core.markdown.excerpt import matched_excerpt, table_header

MAX_SAVED_OBSERVED = 200


def valid_passage_line(text: str) -> bool:
    """이미 원문에서 가져온 한 줄의 인용 규칙을 등록 없이 확인한다."""
    return matched_excerpt(text, text) is not None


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
    turn_id: int | None = None


@dataclass(frozen=True)
class Image:
    number: int
    mail_id: int
    blob_hash: str
    description: str
    turn_id: int | None = None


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
        self._observations: list[int] = []
        self._inherited_observed: tuple[int, ...] = ()
        self._hidden_observed: set[int] = set()
        self._start_number = 1
        self._inherited: frozenset[int] = frozenset()
        self._inherited_images: frozenset[int] = frozenset()
        self._hidden: set[int] = set()
        self._hidden_images: set[int] = set()
        self.turn_id: int | None = None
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
        self.observe_mails(child._observations)
        return LedgerMap(evidence, images)

    @property
    def numbers(self) -> frozenset[int]:
        return frozenset(self._evidence).difference(self._hidden)

    @property
    def inherited_numbers(self) -> frozenset[int]:
        return self._inherited.difference(self._hidden)

    @property
    def next_number(self) -> int:
        return max(self._start_number, next(reversed(self._evidence), 0) + 1)

    def dump(self) -> dict[str, Any]:
        recent = dict.fromkeys(chain(reversed(self._observations), self._previous_observations()))
        return {
            "evidence": [
                {**asdict(e), "turn_id": e.turn_id or self.turn_id} for e in self._evidence.values()
            ],
            "images": [{**asdict(i), "turn_id": i.turn_id or self.turn_id} for i in self._images.values()],
            "observed": list(reversed(tuple(islice(recent, MAX_SAVED_OBSERVED)))),
        }

    @classmethod
    def load(cls, data: Mapping[str, Any], *, start_number: int = 1) -> Ledger:
        ledger = cls()
        ledger._start_number = start_number
        for row in sorted(data.get("evidence", ()), key=lambda value: value["number"]):
            entry = Evidence(
                **{
                    **row,
                    "sources": tuple(row.get("sources", ())),
                    "mail_ids": tuple(row.get("mail_ids", ())),
                }
            )
            ledger._evidence[entry.number] = entry
        for row in sorted(data.get("images", ()), key=lambda value: value["number"]):
            image = Image(**row)
            ledger._images[image.number] = image
        ledger._inherited = frozenset(ledger._evidence)
        ledger._inherited_images = frozenset(ledger._images)
        ledger._inherited_observed = tuple(data.get("observed", ()))
        return ledger

    def item_mails(self, numbers: Iterable[int]) -> set[int]:
        """인용한 메일 단위 근거의 메일. 조회 근거(목록·스레드 전체)는 고른 메일이 아니라 뺀다."""
        return self.evidence_mails(
            n for n in numbers if (entry := self._evidence.get(n)) is not None and entry.kind != "query"
        )

    def evidence_mails(self, numbers: Iterable[int]) -> set[int]:
        ids: set[int] = set()
        pending = list(numbers)
        visited: set[int] = set()
        while pending:
            number = pending.pop()
            if number in visited or (entry := self._evidence.get(number)) is None:
                continue
            visited.add(number)
            ids.update(entry.mail_ids)
            if entry.mail_id is not None:
                ids.add(entry.mail_id)
            pending.extend(entry.sources)
        return ids

    def restrict(self, visible: Iterable[int]) -> None:
        allowed = set(visible)
        self._hidden = {number for number in self._inherited if self.evidence_mails((number,)) - allowed}
        self._hidden_images = {
            number for number in self._inherited_images if self._images[number].mail_id not in allowed
        }
        self._hidden_observed = set(self._inherited_observed) - allowed

    def mark(self) -> tuple[int, int, int]:
        return len(self._observations), self.next_number, self.next_image

    def mails_since(self, mark: tuple[int, int, int], numbers: Iterable[int] = ()) -> list[int]:
        offset, first, first_image = mark
        return sorted(
            set(self._observations[offset:])
            | self.evidence_mails((*numbers, *range(first, self.next_number)))
            | {image.mail_id for n, image in self._images.items() if n >= first_image}
        )

    @property
    def mail_ids(self) -> frozenset[int]:
        """All registered sources, including drafts that will never be accepted."""
        return frozenset(self.evidence_mails(self.numbers)).union(
            self._observed_mails,
            self._previous_observations(),
            (i.mail_id for n, i in self._images.items() if n not in self._hidden_images),
        )

    @property
    def current_mail_ids(self) -> frozenset[int]:
        return frozenset(self.evidence_mails(self.numbers - self._inherited)).union(
            self._observed_mails,
            (i.mail_id for n, i in self._images.items() if n not in self._inherited_images),
        )

    def observe_mails(self, mail_ids: Iterable[int]) -> None:
        """텍스트가 보인 메일은 인용 번호와 관계없이 턴에 연결한다."""
        ids = tuple(mail_ids)
        self._observed_mails.update(ids)
        self._observations.extend(ids)

    def _previous_observations(self) -> Iterable[int]:
        return (mid for mid in reversed(self._inherited_observed) if mid not in self._hidden_observed)

    def seen_mails(self, limit: int) -> tuple[int, ...]:
        """이번 턴과 앞 턴에 본 메일을 최근 순서로 돌려준다."""
        if limit <= 0:
            return ()

        def evidence_mails(inherited: bool) -> Iterable[int]:
            for number, entry in reversed(self._evidence.items()):
                if number in self._hidden or (number in self._inherited) != inherited:
                    continue
                if entry.mail_id is not None:
                    yield entry.mail_id
                yield from entry.mail_ids

        mails = chain(
            reversed(self._observations),
            evidence_mails(False),
            self._previous_observations(),
            evidence_mails(True),
        )
        seen: dict[int, None] = {}
        for mail_id in mails:
            seen[mail_id] = None
            if len(seen) == limit:
                break
        return tuple(seen)

    def get(self, number: int) -> Evidence:
        if number in self._hidden:
            raise KeyError(number)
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
        if any(n not in self.numbers for n in sources):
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
        number = self.next_image
        self._images[number] = Image(number, mail_id, blob_hash, description)
        return number

    def image(self, number: int) -> Image:
        if number in self._hidden_images:
            raise KeyError(number)
        return self._images[number]

    @property
    def next_image(self) -> int:
        return next(reversed(self._images), 0) + 1

    def record_search(self, conditions: Mapping[str, object]) -> None:
        self.searched.append(dict(conditions))

    @property
    def research_used(self) -> int:
        if self._parent is not None:
            return self._parent.research_used
        with self._research_lock:
            return self._research_used

    def use_research(self) -> None:
        """턴에서 사용한 다시 검색을 한 번 센다."""
        if self._parent is not None:
            self._parent.use_research()
            return
        with self._research_lock:
            self._research_used += 1
