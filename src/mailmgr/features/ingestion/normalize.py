"""정규화: 원본층에서 본문·인용·스레드를 만든다(수집 설계 문서 "정규화 작업").

- 규칙만으로 만든다(LLM 없음). 원본과 규칙 설정이 같으면 결과도 같다. 다시 돌리면 정규화층 행을 새로 쓴다.
- 스레드는 메일을 정규화할 때마다 그 메일과 이어진 대화 묶음 전체를 다시 계산한다. 그래서 부모보다 자식이
  먼저 들어와도, 처리 순서가 달라도 같은 메일 집합이면 같은 스레드가 나온다.
- 인용 블록은 머리 블록(보낸 사람·날짜·제목)으로 저장된 원본을 찾고, 없으면 본문 유사도로 찾는다.
  그래도 없으면 복원된 메일을 만든다. 같은 인용이 여러 회신에 반복돼도 복원된 메일은 하나다.
- 원본을 찾은 인용 블록 안에서 원본에 없는 줄 묶음은 끼워 넣은 답변으로 보고 새 본문으로 옮긴다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from functools import partial
from time import perf_counter
from typing import Any

from bs4 import BeautifulSoup, Tag

from mailmgr.core.events import (
    MAIL_CAPTURED,
    MAIL_NORMALIZED,
    MAIL_PURGED,
    advance,
    cursor_of,
    fetch,
    publish,
    unfinished_ids,
)
from mailmgr.core.jobs import BatchContext, BatchResult, NeedsPreparation
from mailmgr.core.markdown import tab_tables
from mailmgr.core.store import BlobStore, now_utc
from mailmgr.features.ingestion.adapters.msg_file import parse_msg
from mailmgr.features.ingestion.body import PICT_TOKEN_RE, Body, extract_body
from mailmgr.features.ingestion.contacts import backfill_contacts, refresh_contacts
from mailmgr.features.ingestion.domain.headers import auto_markers
from mailmgr.features.ingestion.domain.people import Person
from mailmgr.features.ingestion.domain.props import PR_TRANSPORT_HEADERS, MessageBag, iso_utc
from mailmgr.features.ingestion.domain.quoter_tz import (
    TzPoint,
    affected_span,
    agreed_offset,
    changes_decisions,
    header_point,
    nearest,
    written_points,
)
from mailmgr.features.ingestion.domain.quotes import (
    QuoteHeader,
    Segment,
    contained,
    header_writers,
    interleaved_lines,
    is_forward_subject,
    missing_fields,
    normalize_subject,
    parse_header,
    restored_subject,
    same_sender,
    similarity,
    strip_reply_prefix,
)
from mailmgr.features.ingestion.domain.same_send import Send, same_restorations
from mailmgr.features.ingestion.domain.signature_boundary import return_writer_signatures, split_signed_tails
from mailmgr.features.ingestion.domain.signatures import signature_of
from mailmgr.features.ingestion.domain.threads import (
    conversation_key,
    opens_conversation,
    parent_index,
    references,
)
from mailmgr.features.ingestion.domain.when import Alternative, transport_offset
from mailmgr.features.ingestion.html import markdown_of, segments_of_text, split_html

# 5: 본문 링크 주소를 `글자 (주소)`로 남김
# 6: 인용의 인용 분리, 여러 메일 프로그램 머리글, 받는 사람 없는 복원(2026-11-26)
# 7: 인용 머리글 인코딩 복원, 항목 이름·무시할 항목·한 줄 머리글·구분선 확장
# 8: 코드 페이지를 모를 때와 잘못된 서유럽 표시를 보정할 때 CP949를 먼저 시도
# 9: PT_STRING8 본문을 첫 NUL에서 끝내고 UTF-16 내용을 읽음, 이름이 깨진 인용 머리글을 값 모양으로 복구
# 10: 인용 머리글 영어 날짜를 구성 요소로 읽고(미국식 24시간제 등) 시각 뒤 시간대로 UTC를 계산,
#     보낸 날짜 등이 첫 줄인 머리 블록, 구분선 뒤 빈 줄이 낀 머리 블록도 읽음
#     한국어 시각 "10시 58분 30초"도 읽음
# 11: HTML 인용 표시 요소가 머리 일부만 감쌀 때 바로 뒤에 이어진 머리 항목 줄까지 한 머리로 읽음
# 12: 인용 머리글에서 HTML 원문 글자 안의 줄바꿈(Outlook이 원문을 끊어 저장한 자리)을 공백으로 읽음
# 13: 표시 요소 안 인용 머리글의 줄바꿈 없는 공백(&nbsp;)과 이어진 공백을 공백 하나로 읽음,
#     HTML 본문 원문 글자 안의 줄바꿈을 브라우저처럼 공백으로 봄(`&gt;` 앞 줄바꿈이 인용으로 잘리던 문제)
# 14: 회사별 서명 앵커를 설정으로 이동
# 15: 머리글이 뒤따르지 않는 빈 Outlook 회신 표시에서 인용을 자르지 않음
# 16: 그룹웨어 발신 줄의 주소 뒤 괄호 시각을 읽음
# 17: Outlook 회신 표시 바로 앞에 분리된 보낸 사람 문단을 인용 머리글로 읽음
# 18: 그룹웨어 발신 줄에서 주소 없는 이름과 미국식 날짜·시간대를 나누어 읽음
# 19: 글자 구분선과 수평선만 남은 빈 인용 조각을 제거
# 20: 괄호 시각과 발신 주소를 따로 읽고, 읽을 수 없는 날짜 항목을 유효한 괄호 시각으로 대체
# 21: 겹친 머리 항목·회의 일정 항목(위치·When 등)이 앞 값에 붙지 않음, 이름과 콜론을 따로 굵게 한 머리,
#     Gmail 머리글 줄의 <br> 줄바꿈 유지, 머리 항목 없는 Outlook 회신 표시에서 자르지 않음
# 22: 인용 파서 일반화(docs/exec-plans/2026-12-05-quote-parser-generalization.md 1~4c단계):
#     모르는 이름 항목이 앞 값에 붙지 않음, 머리 줄의 Markdown 꾸밈을 벗김,
#     머리 블록 찾기 규칙 하나(`>` 인용 맨 앞 빈 줄, 문단 머리의 이어진 제목, 끊긴 이름을 모든 경로에서),
#     인용 바로 앞 조각 끝의 수평선(---)을 뗌,
#     날짜·사람 해석기 하나(범위 시각, [mailto:], On Behalf Of 담당자, 일/월 순서 후보),
#     HTML 경계 판정 하나(머리 근거 없는 Outlook 표시 요소 전부를 경계에서 뺌, 앞 div 문단의 보낸 사람),
#     앞 문단 보낸 사람과 표시 요소 사이의 수평선·빈 문단 건너뜀, 뒤에 인용 없는 구분선 줄을 본문에 남김,
#     Apple Mail 한국어 "…에 이름 이(가) 쓴 글:" 한 줄 머리글,
#     서명 블록 규칙(표 서명·이름 직함 줄·면책 문구, 맺음말은 본문)
# 23: (parser-work) Lotus Notes 전달 줄의 계층 이름에서 이름만, `>` 인용 맨 앞의 한 줄 머리글,
#     쓴 사람 서명 뒤 다른 사람의 서명 있는 글을 머리 없는 인용으로(일반화 7단계)
#     (master) 스레드 합치기와 복원 메일 중복 해소
# 24: (parser-work) 본문 유사도 원본 후보는 머리의 보낸 사람과 같아야 함,
#     인용 끝 서명 줄은 끼워 넣은 답변이 아님,
#     머리 블록 앞 전달 안내 줄(전달된 메일:)을 경계로 뗌(일반화 8단계)
# 25: 두 갈래(23·24와 master 23)를 합침. 어느 쪽 데이터든 한 번 다시 정규화한다
# 26: 서명 경계의 머리 없는 인용에 원본에 머리 없음 표시(body_block.header_absent)
# 27: 시간대 없는 인용 머리에 인용한 사람의 알려진 시간대(전송 헤더 Date, 그 사람이 쓴 머리) 후보(quoter_tz)
# 28: 인용한 사람의 시간대 근거에 그 사람이 쓴 시간대 있는 머리, 복원 메일 시각도 전송 헤더 Date 시간대로
# 29: 늦게 들어온 시간대 근거(처음 정규화한 메일의 전송 헤더)로 그 사람이 쓴 머리를 담은 메일을 다시 정규화
# 30: 같은 대화 키의 전달을 따로 나누지 않음, 서명 없는 인용도 합치기 근거,
#     자동 합치기는 가장 가까운 원본끼리 3일,
#     인용 모양만 다른 같은 발송은 복원 메일 하나로(v1.4.0 진단 결정 2026-12-09)
# 31: 독·불·서 로캘 인용 머리, 문장꼴 면책 문구·연락처 명단·붙여넣은 머리(서명 소유),
#     서명 그림(맺음말 뒤 반복 그림)·평문 탭 표, 인용한 사람 시간대는 머리 시각 앞뒤 근거,
#     재정규화 때 고아 복원과 끊긴 부모 정리(2026-12-09)
# 32: 인용한 사람의 시간대 후보는 원본의 발췌(인용 글이 원본 새 본문 안에 그대로)도 잇는다,
#     제목 없는 머리로 만든 복원 메일도 늦게 들어온 원본으로 바꾼다(2026-12-10)
# 33: 본문 안 다른 메일의 머리는 인용 경계로 따르고, 그 아래 글 끝의 쓴 사람 서명만 돌려보낸다(2026-12-10)
# 34: 시각 없는 머리의 인용을 같은 대화의 발췌 복원 메일에 잇고,
#     복원 본문은 이어진 전체 인용으로 채운다(2026-12-10)
from mailmgr.features.ingestion.merge import (
    MergeEvidence,
    change_merge,
    evidence_stamp,
    find_evidence,
    next_mail_id,
    reconcile,
)
from mailmgr.features.ingestion.signature_images import save_signature_images
from mailmgr.features.ingestion.timing import NormalizeTiming

NORMALIZER_VERSION = 34
NORMALIZE = "ingestion.normalize"
SUBSCRIBER = "ingestion.normalize"
QUOTE_TIME_WINDOW_S = 120  # 머리 블록 시각은 분 단위라 2분 안이면 같은 메일로 본다
# 인용한 사람의 시간대 근거: 머리 시각 앞뒤로 전송 헤더 Date를 찾아 읽는 메일 수(한쪽). 보낸 편지함처럼
# 전송 헤더가 없는 메일이 많은 주소에서 원본을 끝없이 읽지 않게 한다.
TZ_SCAN_LIMIT = 20
SIMILARITY_THRESHOLD = 0.6
EXCERPT_THRESHOLD = (
    0.9  # 인용 글의 이 비율 이상이 원본 새 본문에 있으면 발췌로 본다(인용한 사람의 시간대 후보)
)

logger = logging.getLogger(__name__)

STALE = (
    " FROM mail_body b JOIN mail m ON m.id = b.mail_id WHERE b.normalizer_version < ?"
    " AND NOT EXISTS (SELECT 1 FROM job_failure f WHERE f.job_id = ?"
    " AND f.stage = 'normalize' AND f.item_ref = 'mail:' || b.mail_id AND f.resolved = 0)"
)
# 인용 머리글로 원본 찾기. 주소가 있을 때와 이름만 있을 때를 나눠야 주소 쪽이 색인을 탄다
# (OR로 묶으면 메일 표 전체를 인용마다 훑는다).
_ORIGINAL = (
    "SELECT id, subject, sent_at FROM mail"
    " WHERE is_restored = 0 AND id != ? AND sent_at IS NOT NULL"
    " AND abs(julianday(sent_at) - julianday(?)) * 86400 <= ?"
)
ORIGINAL_BY_ADDRESS = _ORIGINAL + " AND lower(sender_address) = lower(?)"
ORIGINAL_BY_NAME = _ORIGINAL + " AND sender_name = ?"


@dataclass
class Block:
    kind: str
    text: str
    quoted_mail_id: int | None = None
    header: QuoteHeader | None = None
    header_absent: bool = False  # 원본에도 머리가 없는 인용(Segment.header_absent)


class ThreadLookup:
    """작업 실행 동안 고정된 원본 메타데이터. 메일마다 전체 표를 조회하지 않는다.

    수집과 정규화는 한 작업 스레드에서 순서대로 돈다. 정규화가 추가·삭제하는 복원
    메일은 이 목록에서 제외하며, 일시정지·실패 뒤에는 새 목록을 만든다.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.rows = {
            int(r["id"]): r
            for r in conn.execute(
                "SELECT id,conversation_index,internet_message_id,in_reply_to,references_header"
                " FROM mail WHERE is_restored=0"
            )
        }
        self.conversations: dict[str, list[int]] = {}
        self.messages: dict[str, list[int]] = {}
        self.replies: dict[str, list[int]] = {}
        self.headers: list[tuple[int, str]] = []
        self.has_restored = (
            conn.execute("SELECT 1 FROM mail WHERE is_restored=1 LIMIT 1").fetchone() is not None
        )
        for mid, row in self.rows.items():
            key = conversation_key(row["conversation_index"])
            if key:
                self.conversations.setdefault(key, []).append(mid)
            if row["internet_message_id"]:
                self.messages.setdefault(row["internet_message_id"], []).append(mid)
            if row["in_reply_to"]:
                self.replies.setdefault(row["in_reply_to"], []).append(mid)
            header = row["references_header"]
            if header:
                self.headers.append((mid, header))
                for ref in references(header):
                    self.replies.setdefault(ref, []).append(mid)

    def group(self, mail_id: int) -> set[int]:
        group: set[int] = set()
        todo = [mail_id]
        while todo:
            mid = todo.pop()
            if mid in group:
                continue
            group.add(mid)
            row = self.rows.get(mid)
            if row is None:
                continue
            linked: list[int] = []
            key = conversation_key(row["conversation_index"])
            if key:
                linked.extend(self.conversations.get(key, ()))
            for ref in [row["in_reply_to"], *references(row["references_header"])]:
                if ref:
                    linked.extend(self.messages.get(ref.strip(), ()))
            message_id = row["internet_message_id"]
            if message_id:
                linked.extend(self.replies.get(message_id, ()))
                if references(message_id) != [message_id]:
                    # 비표준 Message-ID도 종전 instr(References, Message-ID) 동작을 유지한다.
                    linked.extend(m for m, header in self.headers if message_id in header)
            todo.extend(m for m in linked if m not in group)
        return group


class Normalizer:
    def __init__(
        self,
        conn: sqlite3.Connection,
        blobs: BlobStore,
        local_tz: tzinfo | None = None,
        *,
        lookup: ThreadLookup | None = None,
        signature_anchors: tuple[str, ...] = (),
    ) -> None:
        self.conn = conn
        self.blobs = blobs
        self.local_tz = local_tz
        self._new_text_cache: dict[int, str] = {}
        # 주소별 시간대 근거(인용한 사람의 시간대 후보)
        self._mail_tz: dict[int, int | None] = {}  # 메일마다 전송 헤더 Date 시간대
        self._written_cache: dict[str, list[TzPoint]] = {}  # 주소마다 그 사람이 쓴 시간대 있는 머리
        self.lookup = lookup
        self.signature_anchors = signature_anchors
        self.timing = NormalizeTiming()

    # --- 공개 -------------------------------------------------------------------------------
    def normalize(self, mail_id: int) -> None:
        mail = self._mail(mail_id)
        if mail is None or mail["is_restored"]:
            return
        timing = self.timing
        timing.begin()
        start = perf_counter()
        bag = self.load_bag(mail)
        read = perf_counter()
        body = extract_body(bag)
        images: list[tuple[str, str]] = []  # (blob_hash, origin) 본문 순서
        segments = self._segments(mail_id, body, images)
        parsed = perf_counter()

        first = not self.conn.execute("SELECT 1 FROM mail_body WHERE mail_id = ?", (mail_id,)).fetchone()
        previous_restored = [
            int(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT m.id FROM body_block b JOIN mail m ON m.id=b.quoted_mail_id"
                " WHERE b.mail_id=? AND m.is_restored=1",
                (mail_id,),
            )
        ]

        for t in ("body_block", "body_image", "mail_body", "mail_marker"):
            self.conn.execute(f"DELETE FROM {t} WHERE mail_id = ?", (mail_id,))  # noqa: S608
        cleared = perf_counter()
        self.rebuild_threads(mail)
        threaded = perf_counter()
        blocks = self._resolve_quotes(mail, segments, bag.text(PR_TRANSPORT_HEADERS))
        quoted = perf_counter()
        new_md = "\n\n".join(b.text for b in blocks if b.kind == "new" and b.text).strip()
        self.conn.execute(
            "INSERT INTO mail_body (mail_id, body_source, new_body_md, signature_md, normalizer_version)"
            " VALUES (?, ?, ?, ?, ?)",
            (mail_id, body.source, new_md, signature_of(new_md, self.signature_anchors), NORMALIZER_VERSION),
        )
        self._new_text_cache[mail_id] = new_md
        for seq, b in enumerate(blocks):
            self.conn.execute(
                "INSERT INTO body_block"
                " (mail_id, seq, kind, text_md, quoted_mail_id, quote_header, header_absent)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    mail_id,
                    seq,
                    b.kind,
                    b.text,
                    b.quoted_mail_id,
                    b.header.raw if b.header else None,
                    int(b.header_absent),
                ),
            )
        for seq, (digest, origin) in enumerate(images):
            self.conn.execute(
                "INSERT INTO body_image (mail_id, seq, blob_hash, origin) VALUES (?, ?, ?, ?)",
                (mail_id, seq, digest, origin),
            )
        if images:
            save_signature_images(self.conn, mail_id, self.signature_anchors)
        self.conn.executemany(
            "INSERT INTO mail_marker (mail_id, marker) VALUES (?, ?)",
            [(mail_id, m) for m in auto_markers(bag.text(PR_TRANSPORT_HEADERS))],
        )
        # 더는 인용되지 않는 옛 복원 메일을 먼저 지운다. 그 메일을 부모로 두던 복원 메일의 부모가 비면
        # 아래 자리 잡기가 이번 인용 사슬로 다시 잇는다(다시 정규화가 처음 가져오기와 같은 사슬을 내게).
        for rid in previous_restored:
            if not self.conn.execute(
                "SELECT 1 FROM body_block WHERE quoted_mail_id=? LIMIT 1", (rid,)
            ).fetchone():
                self._delete_restored(rid, "restored_orphaned")
        self._place_restored(mail_id, blocks)
        restored_here = self._join_timeless_quotes(mail, blocks)
        for rid in sorted(restored_here):
            self._fill_from_quotes(rid)
        self._adopt_restored(mail)
        # 이 메일의 머리를 쓴 사람의 근거 기억은 이 메일의 새 머리로 다시 읽는다
        for writer in {w for w in header_writers(mail["sender_address"], segments) if w}:
            self._written_cache.pop(writer, None)
        if first:
            self._late_tz_evidence(mail, bag.text(PR_TRANSPORT_HEADERS), segments)
        refresh_contacts(self.conn, mail_id)
        publish(self.conn, MAIL_NORMALIZED, {"mail_id": mail_id})
        end = perf_counter()
        phases = timing.phases
        phases["읽기"] += read - start
        phases["본문"] += parsed - read
        phases["스레드"] += threaded - cleared
        phases["인용"] += quoted - threaded
        phases["저장"] += (cleared - parsed) + (end - quoted)
        timing.mail_done(mail_id, end - start)

    def reconcile_merges(self, evidence: MergeEvidence | None = None) -> None:
        reconcile(self.conn, self._recompute_thread, self._replace_restored, evidence)

    def decide_merge(self, merge_id: int, action: str) -> None:
        change_merge(self.conn, merge_id, action, self._recompute_thread, self._replace_restored)

    def _replace_restored(self, old: int, new: int) -> None:
        self._delete_restored(old, "restored_replaced", by=new)

    def load_bag(self, mail: sqlite3.Row) -> MessageBag:
        if mail["canonical_raw_id"] is not None:
            raw = self.conn.execute(
                "SELECT blob_hash, format FROM raw_object WHERE id = ?", (mail["canonical_raw_id"],)
            ).fetchone()
            data = self.blobs.read(raw["blob_hash"])
            if raw["format"] == "msg":
                return parse_msg(data)[0]
            return MessageBag.from_bytes(data)
        if mail["embedded_in_attachment_id"] is not None:
            att = self.conn.execute(
                "SELECT mail_id, ordinal FROM attachment WHERE id = ?", (mail["embedded_in_attachment_id"],)
            ).fetchone()
            parent_mail = self._mail(int(att["mail_id"]))
            if parent_mail is None:
                raise ValueError(f"첨부의 부모 메일이 없다: 메일 {mail['id']}")
            embedded: MessageBag | None = self.load_bag(parent_mail).attachments[int(att["ordinal"])].embedded
            if embedded is None:
                raise ValueError(f"첨부 안의 메일을 찾지 못했다: 메일 {mail['id']}")
            return embedded
        raise ValueError(f"원본이 없는 메일: {mail['id']}")

    # --- 본문 조각 ---------------------------------------------------------------------------
    def inspect_source(self, mail_id: int) -> tuple[Body, list[Segment]]:
        """진단·제목 보정용 원본 해석. DB와 파일 보관소에는 쓰지 않는다."""
        mail = self._mail(mail_id)
        if mail is None:
            raise ValueError("메일이 없다")
        body = extract_body(self.load_bag(mail))
        return body, self._segments(mail_id, body, [], persist_images=False)

    def refresh_thread_titles(self, mail_ids: Iterable[int]) -> None:
        threads = {row["thread_id"] for mid in mail_ids if (row := self._member(mid)) is not None}
        for tid in threads:
            self._recompute_thread(tid)
            for row in self.conn.execute("SELECT mail_id FROM thread_member WHERE thread_id=?", (tid,)):
                publish(self.conn, MAIL_NORMALIZED, {"mail_id": row[0]})

    def _segments(
        self, mail_id: int, body: Body, images: list[tuple[str, str]], *, persist_images: bool = True
    ) -> list[Segment]:
        segments = self._split_body(mail_id, body, images, persist_images=persist_images)
        mail = self._mail(mail_id)
        sender = Person(mail["sender_name"], mail["sender_address"]) if mail is not None else None
        segments = return_writer_signatures(segments, sender, self.signature_anchors)
        return split_signed_tails(segments, sender, self.signature_anchors)

    def _split_body(
        self, mail_id: int, body: Body, images: list[tuple[str, str]], *, persist_images: bool
    ) -> list[Segment]:
        if body.html is not None:
            cid_map = {
                (r["content_id"] or "").strip("<>").lower(): r["blob_hash"]
                for r in self.conn.execute(
                    "SELECT content_id, blob_hash FROM attachment WHERE mail_id = ? AND content_id IS NOT "
                    "NULL",
                    (mail_id,),
                )
                if r["blob_hash"]
            }

            def image_ref(src: str) -> str | None:
                if not src.lower().startswith("cid:"):
                    return None  # 원격 이미지는 불러오지도 남기지도 않는다
                digest = cid_map.get(src[4:].strip("<>").lower())
                if digest:
                    images.append((digest, "cid"))
                return digest

            def to_md(node: Tag | BeautifulSoup) -> str:
                return markdown_of(node, image_ref)

            return split_html(body.html, to_md)

        segments = segments_of_text(body.text or "")
        if body.source == "plain":
            # 평문 회신이 인용한 HTML 표는 탭 줄로 남는다. 조각마다 Markdown 표로 바꾼다.
            segments = [replace(s, text=tab_tables(s.text)) for s in segments]
        if not body.picts:
            return segments
        hashes = [self.blobs.put(p) if persist_images else hashlib.sha256(p).hexdigest() for p in body.picts]

        def put_image(m: Any) -> str:
            digest = hashes[int(m.group(1))]
            images.append((digest, "rtf_pict"))
            return f"![이미지](img:{digest})"

        return [Segment(s.kind, PICT_TOKEN_RE.sub(put_image, s.text), s.header) for s in segments]

    # --- 인용 --------------------------------------------------------------------------------
    def _resolve_quotes(
        self, mail: sqlite3.Row, segments: list[Segment], transport_headers: str | None = None
    ) -> list[Block]:
        blocks: list[Block] = []
        # 인용 머리를 쓴 사람과, 이 메일 안에서 그 사람이 쓴 머리에 적힌 시간대(인용한 사람의 시간대 후보)
        writers = header_writers(mail["sender_address"], segments)
        in_mail = written_points(mail["sender_address"], segments, mail["id"])
        # 이 메일 자신의 전송 헤더 Date도 보낸 사람의 근거다(저장된 근거는 정규화된 메일만 본다)
        if (own := self._own_point(mail, transport_headers)) is not None:
            in_mail.setdefault(mail["sender_address"].casefold(), []).append(own)
        for seg, writer in zip(segments, writers, strict=True):
            if seg.kind == "new":
                blocks.append(Block("new", seg.text))
                continue
            mine = in_mail.get(writer or "", [])
            original = self._find_original(mail, seg, writer, mine)
            if original is None:
                # 받는 사람은 복원 조건이 아니다. Gmail 한 줄 머리글에는 원래 없다(2026-11-26 사용자 결정).
                restorable = not set(missing_fields(seg.header)) & {"sender", "sent"}
                offset = self._restore_offset(seg.header, writer, mine)
                restored = (
                    self._restored_mail(seg, mail["subject"], offset, mail)
                    if restorable
                    else self._timeless_restoration(mail, seg.header, seg.text)
                )
                blocks.append(Block("quote", seg.text, restored, seg.header, seg.header_absent))
                continue
            # 원본을 찾았으면 원본에 없는 줄(끼워 넣은 답변)을 새 본문으로 옮긴다
            lines = seg.text.splitlines()
            ranges = interleaved_lines(seg.text, self._new_text(original), self.signature_anchors)
            if not ranges:
                blocks.append(Block("quote", seg.text, original, seg.header, seg.header_absent))
                continue
            keep = [True] * len(lines)
            for a, b in ranges:
                for i in range(a, b):
                    keep[i] = False
            kept = "\n".join(x for x, k in zip(lines, keep, strict=True) if k)
            blocks.append(Block("quote", kept, original, seg.header, seg.header_absent))
            for a, b in ranges:
                blocks.append(Block("new", "\n".join(lines[a:b]).strip()))
        return blocks

    def _original_by_header(
        self, mail: sqlite3.Row, h: QuoteHeader, local: datetime, text: str = ""
    ) -> int | None:
        """머리의 보낸 사람·시각·제목으로 원본을 찾는다(수집 설계 "인용 블록과 원본 맞추기").

        보낸 사람(주소, 없으면 이름) 다음에 대리 발송의 담당자로 찾는다. 일/월 순서가 모호한 날짜는 제목이
        같은 원본만 보고, 한 해석에서만 원본이 나올 때 잇는다. 깨진 머리의 12시간 후보는 앞 시각부터 찾는다.
        인용한 사람의 시간대 후보(quoter_tz)는 인용 본문(`text`)과 새 본문이 비슷하거나 인용 본문이 새 본문
        안에 거의 그대로 있는(발췌) 원본이 하나뿐일 때만 잇는다.
        """
        people = [p for p in (Person(h.sender_name, h.sender_address), h.sender_representing) if p]
        keys = [
            (ORIGINAL_BY_ADDRESS, p.address) if p.address else (ORIGINAL_BY_NAME, p.name)
            for p in people
            if p.address or p.name
        ]
        want = normalize_subject(h.subject)
        ordered = any(a.reason == "day_month" for a in h.sent_alternatives)
        if ordered and not want:
            return None  # 날짜 순서를 알 수 없고 제목도 없으면 머리만으로는 잇지 않는다
        times = [
            (local, h.sent_offset, None),
            *(
                (a.local, a.offset if a.offset is not None else h.sent_offset, a.reason)
                for a in h.sent_alternatives
            ),
        ]
        for sql, value in keys:
            found: set[int] = set()
            for at, offset, reason in times:
                sent = self._to_utc(at, offset)
                hits = self._header_hits(mail, sql, value, sent, want)
                if reason == "quoter_tz":
                    hits = [r for r in hits if self._same_body(text, int(r["id"]))]
                    if len(hits) != 1:
                        continue  # 보낸 사람·제목·본문까지 맞는 원본이 하나뿐일 때만 이 후보로 잇는다
                if not hits:
                    continue
                best = int(min(hits, key=lambda r: (abs(_ts(r["sent_at"]) - _ts(sent)), r["id"]))["id"])
                if not ordered:
                    return best
                found.add(best)
            if len(found) == 1:
                return found.pop()
            if found:
                return None  # 두 해석 모두에서 원본이 나왔다: 어느 쪽인지 머리로는 알 수 없다
        return None

    def _unsigned(self, text: str) -> str:
        """끝의 서명 블록을 뺀 글. 서명뿐이면 원문 그대로."""
        sig = signature_of(text, self.signature_anchors)
        at = text.rfind(sig) if sig else -1
        return text[:at].rstrip() if at > 0 and text[:at].strip() else text

    def _same_body(self, text: str, original: int) -> bool:
        """인용 본문이 원본의 새 본문과 비슷하거나, 원본의 일부를 그대로 옮긴 발췌다."""
        body = self._new_text(original)
        return similarity(text, body) >= SIMILARITY_THRESHOLD or contained(text, body) >= EXCERPT_THRESHOLD

    def _header_hits(
        self, mail: sqlite3.Row, sql: str, value: str | None, sent: str, want: str
    ) -> list[sqlite3.Row]:
        begun = perf_counter()
        rows = self.conn.execute(sql, (mail["id"], sent, QUOTE_TIME_WINDOW_S, value)).fetchall()
        self.timing.header_lookups += 1
        self.timing.header_seconds += perf_counter() - begun
        return [r for r in rows if not want or normalize_subject(r["subject"]) == want]

    def _find_original(
        self,
        mail: sqlite3.Row,
        seg: Segment,
        quoter: str | None = None,
        in_mail: Sequence[TzPoint] = (),
    ) -> int | None:
        h = seg.header
        if h is not None and h.sent_local is not None:
            if found := self._original_by_header(mail, h, h.sent_local, seg.text):
                return found
            # 못 찾았을 때만 인용한 사람의 시간대 근거를 읽는다(원본 묶음 읽기가 드물게)
            hq = self._with_quoter_tz(h, h.sent_local, quoter, in_mail)
            if hq is not h and (found := self._original_by_header(mail, hq, h.sent_local, seg.text)):
                return found
        # 머리 블록으로 못 찾으면 같은 대화 키의 메일과 본문 유사도로 찾는다
        key = conversation_key(mail["conversation_index"])
        if key is None or not seg.text.strip():
            return None
        best_id, best_score = None, 0.0
        # 같은 사람의 메일은 서명이 같아 서명까지 비교하면 짧은 다른 메일도 같은 메일로 보인다(2026-12-10)
        quoted = self._unsigned(seg.text)
        candidates = (
            self.lookup.conversations.get(key, [])
            if self.lookup is not None
            else [
                int(r[0])
                for r in self.conn.execute(
                    "SELECT id FROM mail WHERE is_restored = 0 AND substr(conversation_index, 13, 32) = ?"
                    " ORDER BY id",
                    (key,),
                )
            ]
        )
        for mid in sorted(candidates):
            if mid == mail["id"]:
                continue
            if h is not None and (h.sender_name or h.sender_address):
                # 머리에서 읽은 보낸 사람과 다른 사람의 메일은 서명 글이 비슷해도 잇지 않는다(일반화 8a단계)
                cand = self._mail(mid)
                if cand is None or not same_sender(h, cand["sender_name"], cand["sender_address"]):
                    continue
            score = similarity(quoted, self._unsigned(self._new_text(mid)))
            self.timing.compares += 1
            if score > best_score:
                best_id, best_score = mid, score
        return best_id if best_score >= SIMILARITY_THRESHOLD else None

    def _new_text(self, mail_id: int) -> str:
        """다른 메일의 새 본문(인용 제외). 정규화 순서와 상관없게 원본에서 계산한다."""
        if mail_id in self._new_text_cache:
            return self._new_text_cache[mail_id]
        mail = self._mail(mail_id)
        text = ""
        row = self.conn.execute(
            "SELECT new_body_md, normalizer_version FROM mail_body WHERE mail_id = ?", (mail_id,)
        ).fetchone()
        restored = bool(mail["is_restored"]) if mail is not None else False
        if row is not None and (row["normalizer_version"] == NORMALIZER_VERSION or restored):
            text = row["new_body_md"]  # 이미 정규화된 메일은 저장된 새 본문을 쓴다
        elif mail is not None and not restored:
            begun = perf_counter()
            segs = self._segments(mail_id, extract_body(self.load_bag(mail)), [])
            text = "\n\n".join(s.text for s in segs if s.kind == "new")
            self.timing.reparses += 1
            self.timing.reparse_seconds += perf_counter() - begun
        self._new_text_cache[mail_id] = text
        return text

    def _restored_mail(
        self,
        seg: Segment,
        parent_subject: str | None = None,
        quoter_offset: int | None = None,
        quoter: sqlite3.Row | None = None,
    ) -> int:
        """인용에서 메일을 복원한다. `quoter_offset`은 머리를 쓴 사람의 시간대(수집 설계 "복원 시각")다.

        같은 발송의 복원 메일은 인용 모양(빈 줄·서명 표/줄글·머리 굵게)이 달라도 하나다. 발신자·시각·정규화
        제목·정규화 본문(서명 유무 허용)이 같은 복원 메일을 쓰고, 여럿이면 대표를 고른다(스레드 합치기 설계
        "v1.4.0 진단 뒤 사용자 결정" 4). `restored_key`는 인용 원문으로 만든 옛 키를 그대로 쓴다. 이미 저장된
        키와 스레드 합치기 별칭을 그대로 찾기 위해서다.
        """
        h = seg.header or QuoteHeader(raw="")
        offset = quoter_offset if quoter_offset is not None else h.sent_offset
        sent = self._to_utc(h.sent_local, offset) if h.sent_local else None
        key = self._restored_key(h, sent, seg.text)
        subject = restored_subject(h.subject, parent_subject)
        # 스레드 합치기 별칭은 바뀌기 전 키(PC 시간대로 읽은 시각)로 저장돼 있을 수 있다
        aliases = [key]
        if quoter_offset is not None and h.sent_local is not None:
            aliases.append(self._restored_key(h, self._to_utc(h.sent_local, h.sent_offset), seg.text))
        exact = self.conn.execute("SELECT id FROM mail WHERE restored_key = ?", (key,)).fetchone()
        send = (
            Send(subject, h.sender_name, h.sender_address, datetime.fromisoformat(sent), seg.text)
            if sent
            else None
        )
        signature = signature_of(seg.text, self.signature_anchors)
        found = {int(exact["id"])} if exact is not None else set()
        if send is not None:
            found.update(self._same_send_restorations(send, signature))
        if exact is None:
            alias = self.conn.execute(
                "SELECT m.id FROM merged_restoration r JOIN mail m ON m.id=r.replacement_id"
                " JOIN thread_merge d ON d.id=r.merge_id"
                " WHERE d.state='approved' AND r.restored_key IN (?, ?)"
                " ORDER BY r.restored_key = ? DESC LIMIT 1",
                (aliases[0], aliases[-1], key),
            ).fetchone()
            if alias is not None:
                return int(alias[0])
        if found:
            rid = self._restoration_representative(found)
            if self._restored_recipients(rid, h):
                publish(self.conn, MAIL_NORMALIZED, {"mail_id": rid})
            if quoter is not None:
                self._prefer_earliest_quote(rid, quoter, h, seg.text, signature, key)
            return rid
        if send is not None and (alias_id := self._same_send_alias(send, signature)) is not None:
            return alias_id
        cur = self.conn.execute(
            "INSERT INTO mail (id, subject, sender_name, sender_address, sent_at, is_restored, restored_key, "
            "created_at)"
            " VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
            (next_mail_id(self.conn), subject, h.sender_name, h.sender_address, sent, key, now_utc()),
        )
        mail_id = _rowid(cur)
        self._restored_recipients(mail_id, h)
        if self.lookup is not None:
            self.lookup.has_restored = True
        self.conn.execute(
            "INSERT INTO mail_body (mail_id, body_source, new_body_md, signature_md, normalizer_version)"
            " VALUES (?, 'quote', ?, ?, ?)",
            (mail_id, seg.text, signature, NORMALIZER_VERSION),
        )
        self.conn.execute(
            "INSERT INTO body_block (mail_id, seq, kind, text_md) VALUES (?, 0, 'new', ?)",
            (mail_id, seg.text),
        )
        refresh_contacts(self.conn, mail_id)
        publish(self.conn, MAIL_NORMALIZED, {"mail_id": mail_id})
        return mail_id

    def _same_send_restorations(self, send: Send, signature: str) -> list[int]:
        """같은 발송으로 볼 복원 메일들. 복원 메일은 받은 시각이 없어 `mail_recent` 색인으로 시각을 찾는다."""
        sent = iso_utc(send.sent_at)
        rows = self.conn.execute(
            "SELECT m.id, m.subject, m.sender_name, m.sender_address, b.new_body_md, b.signature_md"
            " FROM mail m JOIN mail_body b ON b.mail_id=m.id"
            " WHERE COALESCE(m.received_at,m.sent_at)=? AND m.sent_at=? AND m.is_restored=1",
            (sent, sent),
        ).fetchall()
        return same_restorations(
            send,
            signature,
            (
                (
                    int(r["id"]),
                    Send(r["subject"], r["sender_name"], r["sender_address"], send.sent_at, r["new_body_md"]),
                    r["signature_md"] or "",
                )
                for r in rows
            ),
        )

    def _same_send_alias(self, send: Send, signature: str) -> int | None:
        """스레드 합치기로 치환된 다른 모양의 복원본 별칭. 치환 때 남긴 메일·본문 사본으로 비교한다."""
        sent = iso_utc(send.sent_at)
        rows = self.conn.execute(
            "SELECT r.replacement_id, r.snapshot FROM merged_restoration r"
            " JOIN mail m ON m.id=r.replacement_id JOIN thread_merge d ON d.id=r.merge_id"
            " WHERE d.state='approved'"
            " AND json_extract(r.snapshot, '$.mail[0].sent_at')=? ORDER BY r.mail_id",
            (sent,),
        ).fetchall()
        candidates = []
        for replacement, raw in rows:
            snapshot = json.loads(raw)
            row, body = snapshot["mail"][0], (snapshot.get("mail_body") or [{}])[0]
            candidates.append(
                (
                    int(replacement),
                    Send(
                        row["subject"],
                        row["sender_name"],
                        row["sender_address"],
                        send.sent_at,
                        body.get("new_body_md") or "",
                    ),
                    body.get("signature_md") or "",
                )
            )
        matches = same_restorations(send, signature, candidates)
        return matches[0] if matches else None

    def _restoration_representative(self, ids: set[int]) -> int:
        """같은 발송의 복원 메일 가운데 대표: 신뢰할 필드(주소·받는 사람)가 많은 쪽, 같으면 작은 ID."""
        marks = ",".join("?" * len(ids))
        rows = self.conn.execute(
            "SELECT m.id, (m.sender_address IS NOT NULL)"  # noqa: S608
            " + EXISTS(SELECT 1 FROM recipient r WHERE r.mail_id=m.id) AS trusted"
            f" FROM mail m WHERE m.id IN ({marks})",
            sorted(ids),
        ).fetchall()
        return min((-int(r["trusted"]), int(r["id"])) for r in rows)[1]

    def _prefer_earliest_quote(
        self, rid: int, quoter: sqlite3.Row, h: QuoteHeader, text: str, signature: str, key: str
    ) -> None:
        """대표 복원 메일의 본문은 가장 이른 인용(인용한 메일의 시각, 같으면 작은 ID)의 모양을 쓴다.

        처리 순서와 무관하게 같은 본문이 남고, 같은 자료를 다시 읽으면 바뀌지 않는다. 키는 다른 복원
        메일이 아직 쓰지 않을 때만 새 본문의 키로 바꾼다. 대표에 빠진 발신 주소는 어느 인용에서든 채운다.
        """
        earlier = self.conn.execute(
            "SELECT 1 FROM body_block b JOIN mail q ON q.id=b.mail_id"
            " WHERE b.quoted_mail_id=? AND b.mail_id<>?"
            " AND (COALESCE(q.sent_at,'') < COALESCE(?,'')"
            " OR (COALESCE(q.sent_at,'') = COALESCE(?,'') AND q.id < ?)) LIMIT 1",
            (rid, quoter["id"], quoter["sent_at"], quoter["sent_at"], quoter["id"]),
        ).fetchone()
        changed = False
        if h.sender_address:  # 빠진 주소는 어느 인용에서 왔든 채운다(신뢰할 필드가 많은 쪽)
            changed = (
                self.conn.execute(
                    "UPDATE mail SET sender_address=? WHERE id=? AND sender_address IS NULL",
                    (h.sender_address, rid),
                ).rowcount
                > 0
            )
        current = self.conn.execute("SELECT new_body_md FROM mail_body WHERE mail_id=?", (rid,)).fetchone()
        # 발췌 인용은 이어진 전체 인용으로 채운 더 긴 본문을 덮지 않는다(판 34)
        if (
            earlier is None
            and current is not None
            and current[0] != text
            and not _is_excerpt(text, current[0])
        ):
            self.conn.execute(
                "UPDATE mail_body SET new_body_md=?, signature_md=? WHERE mail_id=?", (text, signature, rid)
            )
            self.conn.execute("UPDATE body_block SET text_md=? WHERE mail_id=? AND seq=0", (text, rid))
            self.conn.execute(
                "UPDATE mail SET restored_key=? WHERE id=?"
                " AND NOT EXISTS (SELECT 1 FROM mail o WHERE o.restored_key=? AND o.id<>?)",
                (key, rid, key, rid),
            )
            self._new_text_cache.pop(rid, None)
            changed = True
        if changed:
            refresh_contacts(self.conn, rid)
            publish(self.conn, MAIL_NORMALIZED, {"mail_id": rid})

    def _conversation_mails(self, mail: sqlite3.Row) -> list[int]:
        """같은 대화 키의 원본 메일(자기 포함)."""
        key = conversation_key(mail["conversation_index"])
        if key is None:
            return []
        if self.lookup is not None:
            ids = set(self.lookup.conversations.get(key, ()))
        else:
            ids = {
                int(r[0])
                for r in self.conn.execute(
                    "SELECT id FROM mail WHERE is_restored = 0 AND substr(conversation_index, 13, 32) = ?",
                    (key,),
                )
            }
        return sorted(ids | {int(mail["id"])})

    def _timeless_restoration(self, mail: sqlite3.Row, h: QuoteHeader | None, text: str) -> int | None:
        """시각 없는 머리의 인용이 이을 복원 메일(수집 설계 "시각 없는 인용과 발췌로 만든 복원 메일 잇기").

        같은 대화 키의 메일이 인용한 복원 메일 가운데 보낸 사람(머리에 제목이 있으면 제목도)이 같고 복원
        본문이 이 인용 글 안에 거의 그대로 있는 것이 하나뿐일 때만 잇는다.
        """
        missing = missing_fields(h)
        if h is None or "sender" in missing or "sent" not in missing or not text.strip():
            return None
        ids = self._conversation_mails(mail)
        if not ids:
            return None
        marks = ",".join("?" * len(ids))
        rows = self.conn.execute(
            "SELECT DISTINCT r.id, r.subject, r.sender_name, r.sender_address, mb.new_body_md"  # noqa: S608
            " FROM body_block b JOIN mail r ON r.id=b.quoted_mail_id JOIN mail_body mb ON mb.mail_id=r.id"
            f" WHERE r.is_restored=1 AND b.mail_id IN ({marks})",
            ids,
        ).fetchall()
        want = normalize_subject(h.subject)
        hits = {
            int(r["id"])
            for r in rows
            if same_sender(h, r["sender_name"], r["sender_address"])
            and (not want or normalize_subject(r["subject"]) == want)
            and contained(r["new_body_md"] or "", text) >= EXCERPT_THRESHOLD
        }
        return hits.pop() if len(hits) == 1 else None

    def _join_timeless_quotes(self, mail: sqlite3.Row, blocks: list[Block]) -> set[int]:
        """이 메일이 인용한 복원 메일에, 같은 대화의 먼저 정규화된 시각 없는 인용을 잇는다(처리 순서 무관).

        이 메일이 인용한 복원 메일 ID들을 돌려준다(본문 채우기 대상).
        """
        quoted = {b.quoted_mail_id for b in blocks if b.kind == "quote" and b.quoted_mail_id is not None}
        restored = {rid for rid in quoted if (row := self._mail(rid)) is not None and row["is_restored"]}
        others = [m for m in self._conversation_mails(mail) if m != mail["id"]] if restored else []
        if not others:
            return restored
        marks = ",".join("?" * len(others))
        rows = self.conn.execute(
            "SELECT mail_id, seq, text_md, quote_header FROM body_block"  # noqa: S608
            " WHERE kind='quote' AND quoted_mail_id IS NULL AND quote_header IS NOT NULL"
            f" AND mail_id IN ({marks}) ORDER BY mail_id, seq",
            others,
        ).fetchall()
        joined: set[int] = set()
        for r in rows:
            quoter = self._mail(int(r["mail_id"]))
            if quoter is None:
                continue
            rid = self._timeless_restoration(quoter, parse_header(r["quote_header"]), r["text_md"] or "")
            if rid is None or rid not in restored:
                continue
            self.conn.execute(
                "UPDATE body_block SET quoted_mail_id=? WHERE mail_id=? AND seq=?",
                (rid, r["mail_id"], r["seq"]),
            )
            joined.add(int(r["mail_id"]))
        for qid in sorted(joined):
            chain = [
                Block(row["kind"], row["text_md"] or "", row["quoted_mail_id"])
                for row in self.conn.execute(
                    "SELECT kind, text_md, quoted_mail_id FROM body_block WHERE mail_id=? ORDER BY seq",
                    (qid,),
                )
            ]
            self._place_restored(qid, chain)
            publish(self.conn, MAIL_NORMALIZED, {"mail_id": qid})
        return restored

    def _fill_from_quotes(self, rid: int) -> None:
        """복원 본문이 이어진 인용 글의 발췌이면 그 글(가장 이른 인용)로 채운다. 복원 키는 그대로 둔다."""
        current = self.conn.execute("SELECT new_body_md FROM mail_body WHERE mail_id=?", (rid,)).fetchone()
        if current is None:
            return
        body = current[0] or ""
        for (text,) in self.conn.execute(
            "SELECT b.text_md FROM body_block b JOIN mail q ON q.id=b.mail_id"
            " WHERE b.quoted_mail_id=? AND b.kind='quote' ORDER BY COALESCE(q.sent_at,''), q.id, b.seq",
            (rid,),
        ).fetchall():
            if text and text != body and _is_excerpt(body, text):
                signature = signature_of(text, self.signature_anchors)
                self.conn.execute(
                    "UPDATE mail_body SET new_body_md=?, signature_md=? WHERE mail_id=?",
                    (text, signature, rid),
                )
                self.conn.execute("UPDATE body_block SET text_md=? WHERE mail_id=? AND seq=0", (text, rid))
                self._new_text_cache.pop(rid, None)
                refresh_contacts(self.conn, rid)
                publish(self.conn, MAIL_NORMALIZED, {"mail_id": rid})
                return

    @staticmethod
    def _restored_key(h: QuoteHeader, sent: str | None, text: str) -> str:
        parts = [
            (h.sender_address or h.sender_name or ""),
            sent or "",
            normalize_subject(h.subject),
            text.strip(),
        ]
        return hashlib.sha256(chr(0x1F).join(parts).encode()).hexdigest()

    def _restored_recipients(self, mail_id: int, header: QuoteHeader) -> bool:
        if self.conn.execute("SELECT 1 FROM recipient WHERE mail_id=? LIMIT 1", (mail_id,)).fetchone():
            return False
        self.conn.executemany(
            "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,?,?,?,?)",
            [
                (mail_id, seq, kind, p.name, p.address)
                for seq, (kind, p) in enumerate(
                    (kind, p) for kind, people in (("to", header.to), ("cc", header.cc)) for p in people
                )
            ],
        )
        return bool(header.to or header.cc)

    def _place_restored(self, mail_id: int, blocks: list[Block]) -> None:
        """복원된 메일을 스레드의 조상 자리에 둔다: 인용 순서상 다음(더 오래된) 인용의 메일이 부모다."""
        member = self._member(mail_id)
        chain = [b.quoted_mail_id for b in blocks if b.kind == "quote" and b.quoted_mail_id is not None]
        placed: set[int] = set()
        for i, qid in enumerate(chain):
            if not self.conn.execute("SELECT is_restored FROM mail WHERE id = ?", (qid,)).fetchone()[0]:
                continue
            if self._member(qid) is not None:
                continue
            parent = chain[i + 1] if i + 1 < len(chain) else None
            self._insert_member(qid, int(member["thread_id"]), parent, "quote")  # type: ignore[index]
            placed.add(int(member["thread_id"]))  # type: ignore[index]
        # 이미 자리 잡은 복원 메일의 부모가 비었으면(부모였던 복원 메일이 지워졌거나 더 짧은 인용에서 먼저
        # 자리 잡음) 이 인용 사슬의 다음 인용으로 잇는다. 같은 스레드 안에서만 잇는다.
        for i, qid in enumerate(chain[:-1]):
            row = self._member(qid)
            if row is None or row["parent_mail_id"] is not None or row["link_basis"] != "quote":
                continue
            parent_row = self._member(chain[i + 1])
            if parent_row is None or parent_row["thread_id"] != row["thread_id"]:
                continue
            if qid in self._ancestors(chain[i + 1]):
                continue  # 다른 메일이 반대 순서로 인용한 이상 자료: 순환을 만들지 않는다
            self.conn.execute(
                "UPDATE thread_member SET parent_mail_id=? WHERE mail_id=?", (chain[i + 1], qid)
            )
            placed.add(int(row["thread_id"]))
        for tid in sorted(placed):
            self._recompute_thread(tid)

    def _ancestors(self, mail_id: int) -> set[int]:
        """스레드 부모를 따라 올라간 메일(자기 포함)."""
        seen: set[int] = set()
        cur: int | None = mail_id
        while cur is not None and cur not in seen:
            seen.add(cur)
            row = self._member(cur)
            cur = (
                int(row["parent_mail_id"]) if row is not None and row["parent_mail_id"] is not None else None
            )
        return seen

    def _adopt_restored(self, mail: sqlite3.Row) -> None:
        """늦게 들어온 원본: 이 메일과 머리가 맞는 복원된 메일을 이 메일로 바꾼다."""
        if mail["sent_at"] is None:
            return
        if self.lookup is not None and not self.lookup.has_restored:
            return
        rows = self.conn.execute(
            "SELECT id, subject FROM mail WHERE is_restored = 1 AND sent_at IS NOT NULL"
            " AND abs(julianday(sent_at) - julianday(?)) * 86400 <= ?"
            " AND (lower(sender_address) = lower(?) OR (sender_address IS NULL AND sender_name = ?))",
            (mail["sent_at"], QUOTE_TIME_WINDOW_S, mail["sender_address"], mail["sender_name"]),
        ).fetchall()
        for r in rows:
            rid = int(r["id"])
            # 제목은 인용 머리에 제목이 있을 때만 맞춘다(원본 찾기 `_header_hits`와 같은 규칙). 제목 없는
            # 머리로 복원한 메일은 인용한 메일의 제목을 빌려 써서, 원본과 제목이 달라도 같은 발송이다.
            said = self._header_subjects(rid)
            if said and normalize_subject(mail["subject"]) not in said:
                continue
            quoting = [
                int(x["mail_id"])
                for x in self.conn.execute(
                    "SELECT DISTINCT mail_id FROM body_block WHERE quoted_mail_id = ?", (rid,)
                )
            ]
            self.conn.execute(
                "UPDATE body_block SET quoted_mail_id = ? WHERE quoted_mail_id = ?", (mail["id"], rid)
            )
            self.conn.execute(
                "UPDATE thread_member SET parent_mail_id = ? WHERE parent_mail_id = ?", (mail["id"], rid)
            )
            self._delete_restored(rid, "restored_replaced", by=mail["id"])
            for q in quoting:
                publish(self.conn, MAIL_NORMALIZED, {"mail_id": q})

    def _header_subjects(self, rid: int) -> set[str]:
        """이 복원 메일을 인용한 머리들이 적은 제목(정규화). 제목 없는 머리만 있으면 빈 집합."""
        subjects = set()
        for row in self.conn.execute(
            "SELECT quote_header FROM body_block WHERE quoted_mail_id = ? AND quote_header IS NOT NULL",
            (rid,),
        ):
            if subject := normalize_subject(parse_header(row[0]).subject):
                subjects.add(subject)
        return subjects

    def _delete_restored(self, rid: int, reason: str, **extra: Any) -> None:
        row = self._mail(rid)
        if row is None or not row["is_restored"]:
            return
        member = self._member(rid)
        if (replacement := extra.get("by")) is not None:
            self.conn.execute(
                "UPDATE merged_restoration SET replacement_id=? WHERE replacement_id=?", (replacement, rid)
            )
        self.conn.execute("UPDATE thread_member SET parent_mail_id=NULL WHERE parent_mail_id=?", (rid,))
        self.conn.execute("UPDATE thread SET derived_from_mail_id=NULL WHERE derived_from_mail_id=?", (rid,))
        for table in ("body_block", "body_image", "mail_body", "mail_marker", "recipient", "thread_member"):
            self.conn.execute(f"DELETE FROM {table} WHERE mail_id=?", (rid,))  # noqa: S608
        self.conn.execute("DELETE FROM mail WHERE id=?", (rid,))
        self._new_text_cache.pop(rid, None)
        publish(self.conn, MAIL_PURGED, {"mail_id": rid, "reason": reason, **extra})
        if member is not None:
            self._recompute_thread(member["thread_id"])

    # --- 스레드 -------------------------------------------------------------------------------
    def rebuild_threads(self, mail: sqlite3.Row) -> None:
        """이 메일과 이어진 대화 묶음의 스레드를 통째로 다시 계산한다.

        스레드 번호는 그 스레드를 시작한 메일이 예전에 속했던 스레드 번호를 다시 쓴다.
        """
        group = sorted(self._group(int(mail["id"])))
        marks = ",".join("?" * len(group))
        rows = {
            int(r["id"]): r
            for r in self.conn.execute(f"SELECT * FROM mail WHERE id IN ({marks})", group)  # noqa: S608
        }
        old = {
            int(r["mail_id"]): int(r["thread_id"])
            for r in self.conn.execute(
                f"SELECT tm.mail_id, COALESCE(o.thread_id,tm.thread_id) AS thread_id"  # noqa: S608
                " FROM thread_member tm LEFT JOIN thread_origin o ON o.mail_id=tm.mail_id"
                f" WHERE tm.mail_id IN ({marks})",
                group,
            )
        }
        parent, basis = self._parents(rows)

        # 스레드 나누기: 뿌리와, 다른 대화 키로 새 사람에게 간 전달 메일(파생 스레드)이 스레드를 시작한다.
        # 같은 대화 키의 전달과 그 회신은 원래 분류에서도 한 스레드다(메일 단위 부모로 전달 방향을 남긴다).
        children: dict[int | None, list[int]] = {}
        for mid in sorted(rows):
            children.setdefault(parent[mid], []).append(mid)
        start_of: dict[int, int] = {}
        derived: dict[int, tuple[int, int]] = {}  # 시작 메일 → (원래 스레드 시작 메일, 전달한 부모)
        roots = children.get(None, [])
        queue = [(m, _co_root(m, roots, rows)) for m in roots]
        while queue:
            mid, start = queue.pop(0)
            p = parent[mid]
            if (
                p is not None
                and is_forward_subject(rows[mid]["subject"])
                and not _same_conversation(rows[mid], rows[p])
                and self._forward_to_new_people(mid, [m for m, s in start_of.items() if s == start])
            ):
                derived[mid] = (start, p)
                start = mid
            start_of[mid] = start
            queue.extend((c, start) for c in children.get(mid, []))

        starts = sorted(set(start_of.values()))
        tid: dict[int, int] = {}
        claimed: set[int] = set()
        for s in starts:
            t = old.get(s)
            if t is not None and t not in claimed:
                tid[s] = t
                claimed.add(t)
        # 늦게 들어온 뿌리처럼 시작 메일에 예전 번호가 없으면 구성원이 가장 많이 속했던 번호를 이어 쓴다.
        # 번호가 바뀌면 그 번호를 대표로 둔 스레드 합치기가 빈 번호를 가리켜 대표가 갈린다.
        for s in starts:
            if s in tid:
                continue
            counts = Counter(old[m] for m, start in start_of.items() if start == s and m in old)
            free = [t for t, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])) if t not in claimed]
            if free:
                tid[s] = free[0]
                claimed.add(free[0])
        for s in starts:
            if s not in tid:
                cur = self.conn.execute("INSERT INTO thread (conversation_key) VALUES (NULL)")
                tid[s] = _rowid(cur)
        for s in starts:
            orig = derived.get(s)
            self.conn.execute(
                "UPDATE thread SET conversation_key = ?, derived_from_thread_id = ?, derived_from_mail_id = ?"
                " WHERE id = ?",
                (
                    conversation_key(rows[s]["conversation_index"]),
                    tid[orig[0]] if orig else None,
                    orig[1] if orig else None,
                    tid[s],
                ),
            )
        for mid in rows:
            start = start_of[mid]
            self._insert_member(mid, tid[start], parent[mid], basis[mid])
            self.conn.execute(
                "INSERT INTO thread_origin VALUES (?,?,?) ON CONFLICT(mail_id) DO UPDATE SET"
                " thread_id=excluded.thread_id,derived_from_mail_id=excluded.derived_from_mail_id",
                (mid, tid[start], derived[start][1] if start in derived else None),
            )

        # 복원된 메일은 자기를 인용한 메일의 스레드를 따른다. 비게 된 예전 스레드는 지운다.
        # 따라갈 인용 메일이 없는 복원 메일(다시 정규화하는 이 메일만 인용했고 그 인용 조각은 위에서 지웠다)은
        # 스레드에서 뺀다. 인용 조각을 다시 읽은 뒤 `_place_restored`가 이 메일의 스레드에 다시 자리 잡는다.
        quoter_thread = (
            "SELECT tm.thread_id FROM body_block b JOIN thread_member tm ON tm.mail_id = b.mail_id"
            " WHERE b.quoted_mail_id = thread_member.mail_id AND tm.thread_id != ?"
            " ORDER BY b.mail_id LIMIT 1"
        )
        new_threads = set(tid.values())
        for t in set(old.values()) - new_threads:
            self.conn.execute(
                f"UPDATE thread_member SET thread_id = ({quoter_thread})"  # noqa: S608
                f" WHERE thread_id = ? AND link_basis = 'quote' AND EXISTS ({quoter_thread})",
                (t, t, t),
            )
            self.conn.execute(
                "DELETE FROM thread_member WHERE thread_id = ? AND link_basis = 'quote' AND NOT EXISTS"
                " (SELECT 1 FROM body_block b JOIN thread_member tm ON tm.mail_id = b.mail_id"
                " WHERE b.quoted_mail_id = thread_member.mail_id)",
                (t,),
            )
        for t in sorted(set(old.values()) | new_threads):
            self._recompute_thread(t)

    def _parents(self, rows: dict[int, sqlite3.Row]) -> tuple[dict[int, int | None], dict[int, str]]:
        parent: dict[int, int | None] = {}
        basis: dict[int, str] = {}
        for mid in sorted(rows):
            p, b = self._parent_of(rows[mid])
            parent[mid], basis[mid] = (p, b) if p in rows else (None, "new")
        # 부모를 못 찾은 메일: 같은 대화 키에 대화를 연 메일이 있으면 그 아래(root)
        # 대화를 다시 연 메일(머리뿐인 인덱스)은 부모 없이 그 스레드의 또 다른 뿌리가 된다(`_co_roots`).
        primary: dict[str, int] = {}
        for mid in sorted(rows, key=lambda m: _root_rank(rows[m])):
            index = rows[mid]["conversation_index"]
            key = conversation_key(index)
            if parent[mid] is None and key is not None:
                if key not in primary:
                    primary[key] = mid
                elif not opens_conversation(index):
                    parent[mid], basis[mid] = primary[key], "root"
        # 순환(이상 데이터) 방지
        for mid in sorted(rows):
            seen, cur = {mid}, parent[mid]
            while cur is not None:
                if cur in seen:
                    parent[mid], basis[mid] = None, "new"
                    break
                seen.add(cur)
                cur = parent[cur]
        return parent, basis

    def _group(self, mail_id: int) -> set[int]:
        """이어진 대화 묶음: 같은 대화 키, In-Reply-To·References로 이어진 메일(복원된 메일 제외)."""
        if self.lookup is not None:
            return self.lookup.group(mail_id)
        group: set[int] = set()
        todo = [mail_id]
        while todo:
            mid = todo.pop()
            if mid in group:
                continue
            group.add(mid)
            r = self._mail(mid)
            if r is None:
                continue
            linked: list[sqlite3.Row] = []
            key = conversation_key(r["conversation_index"])
            if key:
                linked += self.conn.execute(
                    "SELECT id FROM mail WHERE is_restored = 0 AND substr(conversation_index, 13, 32) = ?",
                    (key,),
                ).fetchall()
            for x in [r["in_reply_to"], *references(r["references_header"])]:
                if x:
                    linked += self.conn.execute(
                        "SELECT id FROM mail WHERE is_restored = 0 AND internet_message_id = ?", (x.strip(),)
                    ).fetchall()
            if r["internet_message_id"]:
                linked += self.conn.execute(
                    "SELECT id FROM mail WHERE is_restored = 0 AND (in_reply_to = ?"
                    " OR instr(COALESCE(references_header, ''), ?) > 0)",
                    (r["internet_message_id"], r["internet_message_id"]),
                ).fetchall()
            todo.extend(int(x["id"]) for x in linked if int(x["id"]) not in group)
        return group

    def _parent_of(self, mail: sqlite3.Row) -> tuple[int | None, str]:
        pi = parent_index(mail["conversation_index"])
        if pi:
            row = self.conn.execute(
                "SELECT id FROM mail WHERE conversation_index = ? AND id != ? AND is_restored = 0 ORDER BY "
                "id LIMIT 1",
                (pi, mail["id"]),
            ).fetchone()
            if row is not None:
                return int(row["id"]), "conversation_index"
        if mail["in_reply_to"]:
            found = self._by_message_id(mail["in_reply_to"], mail["id"])
            if found is not None:
                return found, "in_reply_to"
        for ref in reversed(references(mail["references_header"])):
            found = self._by_message_id(ref, mail["id"])
            if found is not None:
                return found, "references"
        return None, "new"

    def _by_message_id(self, message_id: str, exclude: int) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM mail WHERE internet_message_id = ? AND id != ? AND is_restored = 0 ORDER BY id "
            "LIMIT 1",
            (message_id.strip(), exclude),
        ).fetchone()
        return int(row["id"]) if row is not None else None

    def _forward_to_new_people(self, mail_id: int, thread_mails: list[int]) -> bool:
        """전달 메일이 스레드 참여자(앞선 메일의 보낸 사람·받는 사람)에 없던 사람에게 가는가."""
        if not thread_mails:
            return False
        marks = ",".join("?" * len(thread_mails))
        people = {
            (r[0] or "").lower()
            for r in self.conn.execute(
                f"SELECT sender_address FROM mail WHERE id IN ({marks})"  # noqa: S608
                f" UNION SELECT address FROM recipient WHERE mail_id IN ({marks})",
                (*thread_mails, *thread_mails),
            )
        }
        targets = {
            (r[0] or "").lower()
            for r in self.conn.execute("SELECT address FROM recipient WHERE mail_id = ?", (mail_id,))
        }
        return bool(targets - people - {""})

    def _insert_member(self, mail_id: int, thread_id: int, parent: int | None, basis: str) -> None:
        self.conn.execute(
            "INSERT INTO thread_member (mail_id, thread_id, parent_mail_id, link_basis) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(mail_id) DO UPDATE SET thread_id = excluded.thread_id,"
            " parent_mail_id = excluded.parent_mail_id, link_basis = excluded.link_basis",
            (mail_id, thread_id, parent, basis),
        )

    def _member(self, mail_id: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM thread_member WHERE mail_id = ?", (mail_id,)
        ).fetchone()
        return row

    def _recompute_thread(self, thread_id: int) -> None:
        """깊이와 스레드 제목·기간을 다시 계산한다(스레드는 작아 통째로 계산한다). 빈 스레드는 지운다."""
        members = self.conn.execute(
            "SELECT tm.mail_id, tm.parent_mail_id, m.subject, m.sent_at FROM thread_member tm"
            " JOIN mail m ON m.id = tm.mail_id WHERE tm.thread_id = ?",
            (thread_id,),
        ).fetchall()
        if not members:
            if self.conn.execute(
                "SELECT 1 FROM thread_merge WHERE source_id=? OR representative_id=?", (thread_id, thread_id)
            ).fetchone():
                return
            self.conn.execute(
                "UPDATE thread SET derived_from_thread_id = NULL WHERE derived_from_thread_id = ?",
                (thread_id,),
            )
            self.conn.execute(
                "DELETE FROM subject_hint WHERE thread_id = ? OR candidate_thread_id = ?",
                (thread_id, thread_id),
            )
            self.conn.execute("DELETE FROM thread WHERE id = ?", (thread_id,))
            return
        in_thread = {int(r["mail_id"]) for r in members}
        children: dict[int | None, list[int]] = {}
        for r in members:
            p = r["parent_mail_id"] if r["parent_mail_id"] in in_thread else None
            children.setdefault(p, []).append(int(r["mail_id"]))
        depth: dict[int, int] = {}
        stack = [(m, 0) for m in children.get(None, [])]
        while stack:
            m, d = stack.pop()
            if m in depth:
                continue
            depth[m] = d
            stack.extend((c, d + 1) for c in children.get(m, []))
        for m in in_thread - depth.keys():
            depth[m] = 0
        for m, d in depth.items():
            self.conn.execute("UPDATE thread_member SET depth = ? WHERE mail_id = ?", (d, m))
        dated = sorted((r for r in members if r["sent_at"]), key=lambda r: r["sent_at"])
        roots = sorted(
            children.get(None, []),
            key=lambda m: next((r["sent_at"] or "", m) for r in members if int(r["mail_id"]) == m),
        )
        title_row = next(r for r in members if int(r["mail_id"]) == roots[0]) if roots else members[0]
        self.conn.execute(
            "UPDATE thread SET title = ?, first_at = ?, last_at = ? WHERE id = ?",
            (
                strip_reply_prefix(title_row["subject"]),
                dated[0]["sent_at"] if dated else None,
                dated[-1]["sent_at"] if dated else None,
                thread_id,
            ),
        )

    # --- 공통 --------------------------------------------------------------------------------
    def _mail(self, mail_id: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute("SELECT * FROM mail WHERE id = ?", (mail_id,)).fetchone()
        return row

    def _with_quoter_tz(
        self, h: QuoteHeader, local: datetime, quoter: str | None, in_mail: Sequence[TzPoint] = ()
    ) -> QuoteHeader:
        """시간대 없는 머리에, 머리를 쓴 사람의 머리 시각 앞뒤 근거가 한 시간대로 모이고 PC 시간대와 다르면
        그 시간대로 읽은 후보를 더한다(수집 설계 "인용한 사람의 시간대 후보", 2026-12-06·12-09 사용자 결정).
        근거 없이 다른 시간대를 시도하지 않는다. `in_mail`은 이 메일 안에서 그 사람이 쓴 시간대 있는 머리다.
        """
        if h.sent_offset is not None or not quoter:
            return h
        offset = agreed_offset(self._near_points(quoter, local, in_mail))
        if offset is None or offset == self._pc_offset(local):
            return h
        return replace(h, sent_alternatives=(*h.sent_alternatives, Alternative(local, "quoter_tz", offset)))

    def _restore_offset(
        self, h: QuoteHeader | None, quoter: str | None, in_mail: Sequence[TzPoint]
    ) -> int | None:
        """복원 메일 시각을 읽을 인용한 사람의 시간대. 머리 시각 앞뒤 근거가 한 시간대로 모이고 그 가운데
        전송 헤더 근거가 있으며 PC 시간대와 다를 때만(수집 설계 "복원 시각"). 아니면 None(머리대로)."""
        if h is None or h.sent_local is None or h.sent_offset is not None or not quoter:
            return None
        offset = agreed_offset(self._near_points(quoter, h.sent_local, in_mail), need_transport=True)
        return None if offset is None or offset == self._pc_offset(h.sent_local) else offset

    def _near_points(self, quoter: str, local: datetime, in_mail: Sequence[TzPoint]) -> list[TzPoint]:
        """머리 시각(PC 시간대로 읽은 UTC) 바로 앞·바로 뒤의 이 사람 시간대 근거."""
        key = quoter.casefold()
        at = _utc(self._to_utc(local))
        return nearest([*self._written_points(key), *in_mail, *self._transport_near(key, at)], at)

    def _transport_near(self, key: str, at: datetime, exclude: int | None = None) -> list[TzPoint]:
        """이 주소가 보낸 메일함 메일 가운데 `at` 바로 앞(같은 시각 포함)·바로 뒤의 전송 헤더 Date 근거.

        정규화된 메일(본문 행이 있는 메일)만 본다. 수집만 된 메일의 근거는 그 메일을 처음 정규화할 때
        `_late_tz_evidence`가 반영하므로, 수집과 정규화 사이에 정규화한 메일의 판단이 근거 판정과 어긋나지
        않는다. 가까운 메일부터 읽고 Date가 없는 메일은 건너뛰되 한쪽에 `TZ_SCAN_LIMIT`통까지만 본다.
        """
        stamp = iso_utc(at) or ""
        out: list[TzPoint] = []
        for cmp, order in (("<=", "DESC"), (">", "ASC")):
            rows = self.conn.execute(
                "SELECT id, sent_at FROM mail WHERE is_restored = 0 AND lower(sender_address) = ?"  # noqa: S608
                f" AND sent_at IS NOT NULL AND sent_at {cmp} ? AND id IS NOT ?"
                " AND EXISTS (SELECT 1 FROM mail_body b WHERE b.mail_id = mail.id)"
                f" ORDER BY sent_at {order}, id {order} LIMIT ?",
                (key, stamp, exclude, TZ_SCAN_LIMIT),
            ).fetchall()
            edge: str | None = None
            for row in rows:
                if edge is not None and row["sent_at"] != edge:
                    break
                offset = self._mail_offset(int(row["id"]))
                if offset is None:
                    continue
                edge = row["sent_at"]
                out.append(TzPoint(_utc(row["sent_at"]), offset, True, int(row["id"])))
        return out

    def _mail_offset(self, mail_id: int) -> int | None:
        """메일 하나의 전송 헤더 Date 시간대(작업 동안 기억한다. 원본은 바뀌지 않는다)."""
        if mail_id not in self._mail_tz:
            row = self._mail(mail_id)
            offset = None
            if row is not None:
                try:
                    offset = transport_offset(self.load_bag(row).text(PR_TRANSPORT_HEADERS))
                except Exception as error:  # 원본을 못 읽는 메일은 근거에서 뺀다
                    logger.debug("시간대 근거 원본 읽기 실패 mail=%s: %s", mail_id, type(error).__name__)
            self._mail_tz[mail_id] = offset
        return self._mail_tz[mail_id]

    def _written_points(self, key: str) -> list[TzPoint]:
        """저장된 인용 조각에서 이 사람이 쓴 시간대 있는 머리(근거). 아직 정규화되지 않은 메일의 머리는 들지
        않는다(그 메일을 처음 정규화할 때 `_late_tz_evidence`가 맞춘다)."""
        if key not in self._written_cache:
            self._written_cache[key] = [
                point
                for mid, writer, header in self._quotes_written_by(key)
                if writer == key and (point := header_point(header, mid)) is not None
            ]
        return self._written_cache[key]

    @staticmethod
    def _own_point(mail: sqlite3.Row, headers: str | None) -> TzPoint | None:
        offset = transport_offset(headers)
        if not mail["sender_address"] or offset is None or not mail["sent_at"]:
            return None
        return TzPoint(_utc(mail["sent_at"]), offset, True, int(mail["id"]))

    def _late_tz_evidence(self, mail: sqlite3.Row, headers: str | None, segments: list[Segment]) -> None:
        """처음 정규화한 메일이 가져온 새 시간대 근거(전송 헤더 Date, 이 메일 안의 시간대 있는 머리)가 그 앞뒤
        구간 머리의 판단을 바꿀 수 있으면, 그 사람이 쓴 시간대 없는 머리 가운데 그 구간에 있는 머리를 가진
        이미 정규화된 메일을 다시 정규화 대상으로 표시한다.

        수집 설계 "늦게 들어온 시간대 근거"(2026-12-06, 2026-12-09 머리 시각 앞뒤 근거).
        """
        mail_id = int(mail["id"])
        fresh = written_points(mail["sender_address"], segments, mail_id)
        if (own := self._own_point(mail, headers)) is not None:
            fresh.setdefault(mail["sender_address"].casefold(), []).append(own)
        stale: set[int] = set()
        for key, points in fresh.items():
            written = [p for p in self._written_points(key) if p.mail_id != mail_id]
            for new in points:
                others = [*written, *self._transport_near(key, new.at, exclude=mail_id)]
                local = new.at.astimezone(self.local_tz) if self.local_tz else new.at.astimezone()
                if not changes_decisions(others, new, self._pc_offset(local.replace(tzinfo=None))):
                    continue
                lo, hi = affected_span(others, new)
                for mid, writer, header in self._quotes_written_by(key):
                    if writer != key or mid == mail_id or header.sent_offset is not None:
                        continue
                    if header.sent_local is None:
                        continue
                    at = _utc(self._to_utc(header.sent_local))
                    if (lo is None or lo <= at) and (hi is None or at <= hi):
                        stale.add(mid)
        # 판 0: 같은 정규화 작업의 다시 정규화 경로(STALE)가 이어서 다시 만든다
        self.conn.executemany(
            "UPDATE mail_body SET normalizer_version = 0 WHERE mail_id = ?", [(mid,) for mid in sorted(stale)]
        )

    def _quotes_written_by(self, key: str) -> list[tuple[int, str | None, QuoteHeader]]:
        """이 사람이 썼을 수 있는 저장된 인용 머리: (메일, 머리를 쓴 사람, 머리)."""
        rows = self.conn.execute(
            "SELECT b.mail_id, b.quote_header AS hdr, lower(m.sender_address) AS sender,"
            " (SELECT COALESCE(p.quote_header, '') FROM body_block p WHERE p.mail_id = b.mail_id"
            "  AND p.kind = 'quote' AND p.seq < b.seq ORDER BY p.seq DESC LIMIT 1) AS outer_hdr"
            " FROM body_block b JOIN mail m ON m.id = b.mail_id"
            " WHERE b.kind = 'quote' AND m.is_restored = 0 AND b.quote_header IS NOT NULL"
            " AND (lower(m.sender_address) = ? OR b.mail_id IN"
            "  (SELECT mail_id FROM body_block WHERE kind = 'quote' AND instr(lower(quote_header), ?) > 0))",
            (key, key),
        ).fetchall()
        out: list[tuple[int, str | None, QuoteHeader]] = []
        for row in rows:
            if row["outer_hdr"] is None:
                writer = row["sender"]
            else:
                outer = parse_header(row["outer_hdr"]).sender_address if row["outer_hdr"] else None
                writer = outer.casefold() if outer else None
            out.append((int(row["mail_id"]), writer, parse_header(row["hdr"])))
        return out

    def _pc_offset(self, local: datetime) -> int:
        aware = local.replace(tzinfo=self.local_tz) if self.local_tz else local.astimezone()
        delta = aware.utcoffset()
        return int(delta.total_seconds()) // 60 if delta is not None else 0

    def _to_utc(self, local: datetime, offset: int | None = None) -> str:
        """머리 시각을 UTC로. 머리에 시간대가 적혀 있으면 그것을, 없으면 PC 시간대를 쓴다."""
        if offset is not None:
            aware = local.replace(tzinfo=timezone(timedelta(minutes=offset)))
        else:
            aware = local.replace(tzinfo=self.local_tz) if self.local_tz else local.astimezone()
        return iso_utc(aware.astimezone(UTC)) or ""


def _is_excerpt(part: str, whole: str) -> bool:
    """`part`가 `whole`의 발췌다: 거의 다 들어 있지만(포함 90% 이상) 같은 글의 다른 모양은
    아니다(유사도 0.6 미만)."""
    return contained(part, whole) >= EXCERPT_THRESHOLD and similarity(part, whole) < SIMILARITY_THRESHOLD


def _same_conversation(a: sqlite3.Row, b: sqlite3.Row) -> bool:
    """두 메일이 같은 Conversation Index 대화 키를 가지는가(키가 없으면 같다고 보지 않는다)."""
    key = conversation_key(a["conversation_index"])
    return key is not None and key == conversation_key(b["conversation_index"])


def _co_root(mid: int, roots: list[int], rows: dict[int, sqlite3.Row]) -> int:
    """뿌리 메일이 속할 스레드의 시작 메일: 같은 대화 키의 뿌리 중 대화를 처음 연 메일."""
    key = conversation_key(rows[mid]["conversation_index"])
    if key is None:
        return mid
    same = [m for m in roots if conversation_key(rows[m]["conversation_index"]) == key]
    return min(same, key=lambda m: _root_rank(rows[m]))


def _root_rank(mail: sqlite3.Row) -> tuple[int, str, int]:
    """대화 키의 대표 뿌리 고르기: 인덱스가 짧은(대화를 연) 메일, 이른 메일 순."""
    return (len(mail["conversation_index"] or ""), mail["sent_at"] or "", int(mail["id"]))


def _utc(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _rowid(cur: sqlite3.Cursor) -> int:
    if cur.lastrowid is None:
        raise RuntimeError("행 번호를 받지 못했다")
    return cur.lastrowid


def quote_failure_count(conn: sqlite3.Connection, mail_id: int) -> int:
    """원본도 복원 메일도 잇지 못한 인용 블록 수(인용 진단 "복원 실패"의 대상)."""
    return int(
        conn.execute(
            "SELECT count(*) FROM body_block WHERE mail_id=? AND kind='quote' AND quoted_mail_id IS NULL",
            (mail_id,),
        ).fetchone()[0]
    )


def normalization_pending() -> tuple[str, tuple[Any, ...]]:
    return (
        "m.is_restored=0 AND (m.captured_event_id>m.normalization_attempted_event_id"
        " OR EXISTS (SELECT 1 FROM mail_body b WHERE b.mail_id=m.id AND b.normalizer_version<?"
        " AND NOT EXISTS (SELECT 1 FROM job_failure f WHERE f.stage='normalize'"
        " AND f.item_ref='mail:' || m.id AND f.resolved=0)))",
        (NORMALIZER_VERSION,),
    )


PENDING_WAVE_SCOPE = " FROM mail m WHERE " + normalization_pending()[0]


def pending_wave(conn: sqlite3.Connection, limit: int) -> list[int]:
    """미처리 원본을 최신순으로 고른다. 실패한 같은 사건은 명시적 재시도에 남긴다."""
    return [
        int(row[0])
        for row in conn.execute(
            "SELECT m.id"
            + PENDING_WAVE_SCOPE
            + " ORDER BY COALESCE(m.received_at,m.sent_at) DESC,m.id DESC LIMIT ?",
            (NORMALIZER_VERSION, limit),
        )
    ]


class NormalizeJob:
    """`mail.captured` 이벤트를 받아 정규화한다. 이벤트 커서와 결과를 한 트랜잭션에 저장한다."""

    kind = NORMALIZE

    def __init__(
        self,
        blobs: BlobStore,
        batch_size: int = 50,
        local_tz: tzinfo | None = None,
        *,
        signature_anchors: tuple[str, ...] = (),
    ) -> None:
        self.blobs = blobs
        self.batch_size = batch_size
        self.local_tz = local_tz
        self.signature_anchors = signature_anchors
        self._normalizer: Normalizer | None = None
        self._contacts_checked = False
        self._merging = False  # 메일을 모두 정규화했고 스레드 합치기만 남았다
        self._evidence: MergeEvidence | None = None

    def finish(self) -> None:
        self._merging, self._evidence = False, None
        # 작업 한 번(물결 하나)에 한 줄. 일시정지하면 그때까지의 몫을 남긴다.
        if self._normalizer is not None and self._normalizer.timing.mails:
            logger.info(
                "", extra={"safe_event": "normalize_timing", "timing": self._normalizer.timing.line()}
            )
        self._normalizer = None

    def prepare_batch(self, ctx: BatchContext, cursor: Any | None) -> None:
        """마지막 합치기의 근거를 읽기 스냅샷에서 찾는다. 모든 스레드를 견주므로 메일이 많으면 오래 걸린다."""
        self._evidence = find_evidence(ctx.conn) if self._merging else None

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        before = cursor_of(ctx.conn, SUBSCRIBER)
        if not self._contacts_checked:
            # 주소록 표가 생기기 전에 정규화한 메일(저장소 이전 직후)을 한 번 채운다.
            backfill_contacts(ctx.conn)
            self._contacts_checked = True
        if self._normalizer is None:
            self._normalizer = Normalizer(
                ctx.conn,
                self.blobs,
                self.local_tz,
                lookup=ThreadLookup(ctx.conn),
                signature_anchors=self.signature_anchors,
            )
        norm = self._normalizer
        evidence, self._evidence = self._evidence, None
        result = self._normalize_batch(ctx, cursor, norm, before)
        if not result.done:
            return result
        if not self._merging:
            # 남은 메일이 없으면 합치기는 다음 묶음에서 한다. 이 묶음의 정규화 결과를 커밋해야 근거를
            # 쓰기 트랜잭션 밖에서 찾을 수 있다. 여기서 멈춰도 이어 하면 빈 묶음부터 다시 온다.
            self._merging = True
            return replace(result, done=False, closing=True)
        if evidence is not None and evidence.stamp != evidence_stamp(ctx.conn):
            # 근거를 찾는 사이 다른 쓰기(합치기 승인·되돌리기 등)가 입력을 바꿨다. 밖에서 다시 찾는다.
            raise NeedsPreparation(lambda _stop: None)
        norm.reconcile_merges(evidence)
        return result

    def _normalize_batch(
        self, ctx: BatchContext, cursor: Any | None, norm: Normalizer, before: int
    ) -> BatchResult:
        if ctx.params.get("retry_failed"):
            refs = ctx.failed_items("normalize", str(cursor or ""), self.batch_size)
            for ref in refs:
                self._attempt(ctx, norm, int(ref.split(":")[1]))
            after = refs[-1] if refs else str(cursor or "")
            return BatchResult(after, len(refs), not refs, remaining=ctx.failed_count("normalize", after))
        if "reparse_mail_ids" in ctx.params:
            return self._reparse(ctx, cursor, norm)
        if "wave_limit" in ctx.params:
            return self._wave(ctx, cursor, norm)
        # 수집 이벤트를 이미 소비했어도 정규화 규칙 판이 바뀌면 원본에서 다시 만든다.
        # 이번 작업에서 실패한 항목은 격리해 같은 항목을 끝없이 고르지 않는다.
        stale = ctx.conn.execute(
            "SELECT b.mail_id, b.new_body_md, m.is_restored" + STALE + " ORDER BY b.mail_id LIMIT ?",
            (NORMALIZER_VERSION, ctx.job_id, self.batch_size),
        ).fetchall()
        for row in stale:
            mid = int(row["mail_id"])
            if row["is_restored"]:
                ctx.conn.execute(
                    "UPDATE mail_body SET signature_md = ?, normalizer_version = ? WHERE mail_id = ?",
                    (signature_of(row["new_body_md"], self.signature_anchors), NORMALIZER_VERSION, mid),
                )
                refresh_contacts(ctx.conn, mid)
            else:
                self._attempt(ctx, norm, mid)
        if stale:
            return BatchResult(
                cursor=before, processed=len(stale), done=False, remaining=self._remaining(ctx)
            )
        page = fetch(ctx.conn, SUBSCRIBER, {MAIL_CAPTURED}, limit=self.batch_size)
        processed = 0
        for mail_id in _unique(int(e.payload["mail_id"]) for e in page.events):
            row = ctx.conn.execute(
                "SELECT captured_event_id,normalization_attempted_event_id FROM mail WHERE id=?", (mail_id,)
            ).fetchone()
            if row is None or row[0] <= row[1]:
                continue
            self._attempt(ctx, norm, mail_id)
            processed += 1
        if page.scanned_to:
            advance(ctx.conn, SUBSCRIBER, page.scanned_to)
        return BatchResult(
            cursor=page.scanned_to,
            processed=processed,
            done=page.scanned_to <= before,
            remaining=self._remaining(ctx),
        )

    @staticmethod
    def _remaining(ctx: BatchContext) -> int:
        stale = int(
            ctx.conn.execute("SELECT COUNT(*)" + STALE, (NORMALIZER_VERSION, ctx.job_id)).fetchone()[0]
        )
        # 사건 경로도 이미 물결에서 시도한 원본은 건너뛴다. 최신 수집 사건 번호를 쓰면
        # 사건 본문 JSON을 다시 읽지 않고 같은 메일의 중복 사건도 한 번만 센다.
        events = int(
            ctx.conn.execute(
                "SELECT COUNT(*) FROM mail WHERE captured_event_id>?"
                " AND captured_event_id>normalization_attempted_event_id",
                (cursor_of(ctx.conn, SUBSCRIBER),),
            ).fetchone()[0]
        )
        return stale + events

    @staticmethod
    def _attempt(ctx: BatchContext, norm: Normalizer, mid: int) -> None:
        ctx.isolate("normalize", f"mail:{mid}", partial(norm.normalize, mid))
        ctx.conn.execute(
            "UPDATE mail SET normalization_attempted_event_id=captured_event_id WHERE id=?", (mid,)
        )

    def _reparse(self, ctx: BatchContext, cursor: Any, norm: Normalizer) -> BatchResult:
        """인용 진단의 다시 파싱: 판·수집 사건과 상관없이 고른 메일을 저장된 원본에서 다시 정규화한다.

        미해결 정규화 실패가 남은 메일도 다시 시도한다(`isolate`가 성공하면 해결한다). 결과 수는 진행 위치와
        함께 저장해 일시정지·재시작 뒤에도 잇는다.
        """
        ids = [int(mid) for mid in ctx.params["reparse_mail_ids"]]
        state: dict[str, int] = dict(cursor or {"after": 0, "parsed": 0, "fixed": 0, "still": 0, "errors": 0})
        after = state["after"]
        batch = ids[after : after + self.batch_size]
        for mid in batch:
            row = ctx.conn.execute("SELECT is_restored FROM mail WHERE id=?", (mid,)).fetchone()
            if row is None or row[0]:
                continue  # 그 사이 지워졌거나 복원 메일로 바뀐 메일
            failures = ctx.failures
            self._attempt(ctx, norm, mid)
            state["parsed"] += 1
            if ctx.failures > failures:
                state["errors"] += 1
            elif quote_failure_count(ctx.conn, mid):
                state["still"] += 1
            else:
                state["fixed"] += 1
        state["after"] = after + len(batch)
        return BatchResult(
            state, len(batch), state["after"] >= len(ids), total=len(ids), remaining=len(ids) - state["after"]
        )

    def _wave(self, ctx: BatchContext, cursor: Any, norm: Normalizer) -> BatchResult:
        state: dict[str, Any] = (
            cursor
            if cursor is not None
            else {
                "mail_ids": list(ctx.params["mail_ids"])
                if "mail_ids" in ctx.params
                else pending_wave(ctx.conn, int(ctx.params["wave_limit"])),
                "after": 0,
            }
        )
        ids = state["mail_ids"]
        after = int(state["after"])
        batch = ids[after : after + self.batch_size]
        targets = unfinished_ids(ctx.conn, normalization_pending(), batch)
        for mid in targets:
            self._attempt(ctx, norm, mid)
        state["after"] = after + len(batch)
        return BatchResult(
            state,
            len(targets),
            state["after"] >= len(ids),
            remaining=len(unfinished_ids(ctx.conn, normalization_pending(), ids[state["after"] :])),
        )


def _unique(ids: Iterable[int]) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out
