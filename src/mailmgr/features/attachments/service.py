"""첨부와 이미지 텍스트화(첨부와 이미지 텍스트화 설계). 수집 모듈의 첨부·본문 이미지 표는 읽기만 한다.

- `attachments.extract`: `mail.triaged`를 받아 등재·기록 전용 메일의 문서 텍스트를 뽑고 이미지 크기로 장식
  여부를 가른다(CPU).
- `attachments.enrich`: 비전 모델로 내용 이미지·스캔 PDF를 텍스트화하고 긴 첨부 텍스트를 요약한다(GPU).
  처리할 해시를 매 묶음 표에서 찾으므로 진행 위치가 필요 없다.
"""

from __future__ import annotations

import base64
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from typing import Any, TypeVar

from langchain_core.messages import HumanMessage

from mailmgr.core.events import ATTACHMENT_TEXT_READY, MAIL_TRIAGED, advance, cursor_of, fetch, publish
from mailmgr.core.jobs import BatchContext, BatchResult
from mailmgr.core.llm import DataClass, LlmGateway
from mailmgr.core.store import BlobStore, now_utc
from mailmgr.features.attachments.adapters.extract import EXTRACTOR_VERSION, extract
from mailmgr.features.attachments.adapters.images import image_size, to_png
from mailmgr.features.attachments.domain.rules import (
    INLINE_TEXT_LIMIT,
    VISION_PROMPT,
    is_decorative,
    kind_of,
    parse_vision_reply,
    summary_prompt,
)

T = TypeVar("T")
EXTRACT = "attachments.extract"
ENRICH = "attachments.enrich"
SUBSCRIBER = "attachments"
VISION_STAGE = "image_text"
SUMMARY_STAGE = "attachment_summary"
ELIGIBLE = frozenset({"indexed", "record_only"})
SUMMARY_INPUT_LIMIT = 12_000  # 요약에 넣는 첨부 텍스트 앞부분(작은 모델의 문맥 한도 안)

# 메일의 현재 등재 상태(조립이 등재 판정 모듈의 함수를 넘긴다)
MailState = Callable[[sqlite3.Connection, int], str | None]
# (연결, PNG 바이트) → (응답 글, 실행 기록 번호, 모델). 시험에서는 가짜로 바꾼다.
Vision = Callable[[sqlite3.Connection, bytes], tuple[str, int | None, str]]
# (연결, 첨부 텍스트) → (요약, 실행 기록 번호, 모델)
Summarizer = Callable[[sqlite3.Connection, str], tuple[str, int | None, str]]
# (연결, 단계 이름) → 그 단계의 모델을 GPU에서 내린다
Release = Callable[[sqlite3.Connection, str], None]


def gateway_vision(gateway: LlmGateway) -> Vision:
    def read(conn: sqlite3.Connection, png: bytes) -> tuple[str, int | None, str]:
        url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        msg = HumanMessage(
            content=[
                {"type": "text", "text": VISION_PROMPT},
                {"type": "image_url", "image_url": {"url": url}},
            ]
        )
        res = gateway.invoke(conn, VISION_STAGE, [msg], DataClass.COMPANY_MAIL)
        return res.text, res.ai_run_id, res.model

    return read


def gateway_summarizer(gateway: LlmGateway) -> Summarizer:
    def summarize(conn: sqlite3.Connection, text: str) -> tuple[str, int | None, str]:
        msg = HumanMessage(summary_prompt(text[:SUMMARY_INPUT_LIMIT]))
        res = gateway.invoke(conn, SUMMARY_STAGE, [msg], DataClass.COMPANY_MAIL)
        return res.text.strip(), res.ai_run_id, res.model

    return summarize


# --- 대상 찾기 -------------------------------------------------------------------------------------
@dataclass(frozen=True)
class BlobRef:
    blob_hash: str
    kind: str  # image · document · other
    filename: str | None
    mime: str | None


def mail_blobs(conn: sqlite3.Connection, mail_id: int) -> list[BlobRef]:
    """메일의 본문 이미지와 목록에 보이는 첨부(숨김·본문 참조 첨부 제외). 해시마다 한 번."""
    refs: dict[str, BlobRef] = {}
    for r in conn.execute("SELECT blob_hash FROM body_image WHERE mail_id = ? ORDER BY seq", (mail_id,)):
        refs.setdefault(str(r[0]), BlobRef(str(r[0]), "image", None, None))
    for r in conn.execute(
        "SELECT a.blob_hash, a.filename, a.mime FROM attachment a WHERE a.mail_id = ? AND a.is_inline = 0"
        " AND a.blob_hash IS NOT NULL AND NOT EXISTS (SELECT 1 FROM body_image bi"
        " WHERE bi.mail_id = a.mail_id AND bi.blob_hash = a.blob_hash) ORDER BY a.ordinal",
        (mail_id,),
    ):
        h = str(r["blob_hash"])
        refs.setdefault(h, BlobRef(h, kind_of(r["filename"], r["mime"]), r["filename"], r["mime"]))
    return list(refs.values())


def mails_using(conn: sqlite3.Connection, blob_hash: str) -> list[int]:
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT mail_id FROM body_image WHERE blob_hash = ? UNION"
            " SELECT mail_id FROM attachment WHERE blob_hash = ? ORDER BY 1",
            (blob_hash, blob_hash),
        )
    ]


def _eligible_mails(conn: sqlite3.Connection, state: MailState, blob_hash: str) -> list[int]:
    return [m for m in mails_using(conn, blob_hash) if state(conn, m) in ELIGIBLE]


def _announce(conn: sqlite3.Connection, state: MailState, blob_hash: str) -> None:
    """결과가 생긴 해시를 쓰는 메일마다 `attachment.text_ready`를 발행한다(메일 Markdown이 받는다)."""
    for m in _eligible_mails(conn, state, blob_hash):
        publish(conn, ATTACHMENT_TEXT_READY, {"mail_id": m, "blob_hash": blob_hash})


# --- 추출 -----------------------------------------------------------------------------------------
class Extractor:
    def __init__(self, conn: sqlite3.Connection, blobs: BlobStore, state: MailState) -> None:
        self.conn = conn
        self.blobs = blobs
        self.state = state

    def process_mail(self, mail_id: int) -> int:
        """새로 처리한 해시 수."""
        if self.state(self.conn, mail_id) not in ELIGIBLE:
            return 0
        done = 0
        for ref in mail_blobs(self.conn, mail_id):
            if ref.kind == "image":
                changed = self._image(ref)
            else:
                changed = ref.kind == "document" and self._document(ref)
            if changed:
                _announce(self.conn, self.state, ref.blob_hash)
                done += 1
        return done

    def _image(self, ref: BlobRef) -> bool:
        if self.conn.execute("SELECT 1 FROM image_text WHERE blob_hash = ?", (ref.blob_hash,)).fetchone():
            return False
        size = image_size(self.blobs.read(ref.blob_hash))
        if size is None:
            status, w, h = "unsupported", None, None
        else:
            w, h = size
            status = "decorative" if is_decorative(w, h) else "pending"
        self.conn.execute(
            "INSERT INTO image_text (blob_hash, status, width, height, created_at) VALUES (?, ?, ?, ?, ?)",
            (ref.blob_hash, status, w, h, now_utc()),
        )
        return True

    def _document(self, ref: BlobRef) -> bool:
        row = self.conn.execute(
            "SELECT extractor_version FROM attachment_text WHERE blob_hash = ?", (ref.blob_hash,)
        ).fetchone()
        if row is not None and int(row[0]) >= EXTRACTOR_VERSION:
            return False
        got = extract(self.blobs.read(ref.blob_hash), ref.filename, ref.mime)
        self.conn.execute(
            "INSERT INTO attachment_text (blob_hash, status, text_md, extractor, extractor_version,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(blob_hash) DO UPDATE SET"
            " status = excluded.status, text_md = excluded.text_md, extractor = excluded.extractor,"
            " extractor_version = excluded.extractor_version, model = NULL, ai_run_id = NULL,"
            " created_at = excluded.created_at",
            (ref.blob_hash, got.status, got.text, got.extractor, EXTRACTOR_VERSION, now_utc()),
        )
        self.conn.execute("DELETE FROM attachment_summary WHERE blob_hash = ?", (ref.blob_hash,))
        return True


class ExtractJob:
    """`mail.triaged`를 받아 등재·기록 전용 메일의 첨부 텍스트와 이미지 크기를 처리한다."""

    kind = EXTRACT

    def __init__(self, blobs: BlobStore, mail_state: MailState, batch_size: int = 100) -> None:
        self.blobs = blobs
        self.mail_state = mail_state
        self.batch_size = batch_size

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        before = cursor_of(ctx.conn, SUBSCRIBER)
        page = fetch(ctx.conn, SUBSCRIBER, {MAIL_TRIAGED}, limit=self.batch_size)
        ex = Extractor(ctx.conn, self.blobs, self.mail_state)
        for mid in dict.fromkeys(int(e.payload["mail_id"]) for e in page.events):
            ctx.isolate("attachments.extract", f"mail:{mid}", partial(ex.process_mail, mid))
        if page.scanned_to:
            advance(ctx.conn, SUBSCRIBER, page.scanned_to)
        return BatchResult(cursor=page.scanned_to, processed=len(page.events), done=page.scanned_to <= before)


# --- 비전·요약 ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class WorkItem:
    task: str  # image · scan · summary
    blob_hash: str


class EnrichJob:
    """내용 이미지 → 스캔 PDF → 긴 첨부 요약 순서로 처리한다.

    같은 모델을 이어서 쓰고 단계가 바뀔 때 앞 모델을 GPU에서 내린다.
    """

    kind = ENRICH

    def __init__(
        self,
        blobs: BlobStore,
        mail_state: MailState,
        vision: Vision | None,
        summarize: Summarizer | None,
        release: Release | None = None,
        batch_size: int = 4,
    ) -> None:
        self.blobs = blobs
        self.mail_state = mail_state
        self.vision = vision
        self.summarize = summarize
        self.release = release
        self.batch_size = batch_size
        self._loaded: set[str] = set()

    def pending(self, conn: sqlite3.Connection, limit: int) -> list[WorkItem]:
        items: list[WorkItem] = []
        queries: list[tuple[str, str, tuple[int, ...]]] = []
        if self.vision is not None:
            queries += [
                (
                    "image",
                    "SELECT blob_hash FROM image_text WHERE status = 'pending' ORDER BY blob_hash",
                    (),
                ),
                (
                    "scan",
                    "SELECT blob_hash FROM attachment_text WHERE status = 'needs_vision' ORDER BY blob_hash",
                    (),
                ),
            ]
        if self.summarize is not None:
            queries.append(
                (
                    "summary",
                    "SELECT t.blob_hash FROM attachment_text t LEFT JOIN attachment_summary s"
                    " ON s.blob_hash = t.blob_hash WHERE t.status = 'done' AND s.blob_hash IS NULL"
                    " AND length(t.text_md) > ? ORDER BY t.blob_hash",
                    (INLINE_TEXT_LIMIT,),
                )
            )
        for task, sql, params in queries:
            for r in conn.execute(sql, params):
                if _eligible_mails(conn, self.mail_state, str(r[0])):
                    items.append(WorkItem(task, str(r[0])))
                    if len(items) >= limit:
                        return items
        return items

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        items = self.pending(ctx.conn, self.batch_size)
        stage_of = {"image": VISION_STAGE, "scan": VISION_STAGE, "summary": SUMMARY_STAGE}
        for item in items:
            stage = stage_of[item.task]
            for other in sorted(self._loaded - {stage}):
                self._unload(ctx.conn, other)  # 8GB GPU에 두 모델을 함께 올리지 않는다
            self._loaded.add(stage)
            ok = ctx.isolate(f"attachments.{item.task}", item.blob_hash, partial(self._do, ctx.conn, item))
            if ok is None:
                self._mark_failed(ctx.conn, item)
        if not items:
            for stage in sorted(self._loaded):
                self._unload(ctx.conn, stage)
        return BatchResult(cursor=None, processed=len(items), done=not items)

    def _unload(self, conn: sqlite3.Connection, stage: str) -> None:
        self._loaded.discard(stage)
        if self.release is not None:
            self.release(conn, stage)

    def _do(self, conn: sqlite3.Connection, item: WorkItem) -> bool:
        if item.task == "image":
            self._image(conn, item.blob_hash)
        elif item.task == "scan":
            self._scan(conn, item.blob_hash)
        else:
            self._summary(conn, item.blob_hash)
        _announce(conn, self.mail_state, item.blob_hash)
        return True

    @staticmethod
    def _need(fn: T | None) -> T:
        if fn is None:
            raise RuntimeError("모델 연결이 없다")
        return fn

    def _image(self, conn: sqlite3.Connection, blob_hash: str) -> None:
        vision = self._need(self.vision)
        reply, run_id, model = vision(conn, to_png(self.blobs.read(blob_hash)))
        got = parse_vision_reply(reply)
        conn.execute(
            "UPDATE image_text SET status = ?, text_md = ?, description = ?, method = 'vlm', model = ?,"
            " ai_run_id = ?, created_at = ? WHERE blob_hash = ?",
            (got.status, got.text_md, got.description, model, run_id, now_utc(), blob_hash),
        )

    def _scan(self, conn: sqlite3.Connection, blob_hash: str) -> None:
        vision = self._need(self.vision)
        pages = extract(self.blobs.read(blob_hash), "scan.pdf", "application/pdf").pages
        parts: list[str] = []
        model, run_id = "", None
        for n, page in enumerate(pages, 1):
            reply, run_id, model = vision(conn, to_png(page))
            got = parse_vision_reply(reply)
            if got.status == "done" and got.text_md:
                parts.append(f"<!-- {n}쪽 -->\n{got.text_md}" if len(pages) > 1 else got.text_md)
        conn.execute(
            "UPDATE attachment_text SET status = ?, text_md = ?, extractor = 'vlm', model = ?, ai_run_id = ?,"
            " created_at = ? WHERE blob_hash = ?",
            ("done" if parts else "refused", "\n\n".join(parts), model, run_id, now_utc(), blob_hash),
        )

    def _summary(self, conn: sqlite3.Connection, blob_hash: str) -> None:
        summarize = self._need(self.summarize)
        text = conn.execute(
            "SELECT text_md FROM attachment_text WHERE blob_hash = ?", (blob_hash,)
        ).fetchone()
        summary, run_id, model = summarize(conn, str(text[0]))
        conn.execute(
            "INSERT INTO attachment_summary (blob_hash, status, summary, model, ai_run_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (blob_hash, "done" if summary else "failed", summary, model, run_id, now_utc()),
        )

    def _mark_failed(self, conn: sqlite3.Connection, item: WorkItem) -> None:
        """실패한 항목은 다시 고르지 않게 남긴다(같은 묶음이 끝없이 되풀이되지 않게)."""
        if item.task == "image":
            conn.execute("UPDATE image_text SET status = 'failed' WHERE blob_hash = ?", (item.blob_hash,))
        elif item.task == "scan":
            conn.execute(
                "UPDATE attachment_text SET status = 'failed', extractor = 'vlm' WHERE blob_hash = ?",
                (item.blob_hash,),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO attachment_summary (blob_hash, status, created_at)"
                " VALUES (?, 'failed', ?)",
                (item.blob_hash, now_utc()),
            )


# --- 메일 Markdown에 넘기는 읽기 ------------------------------------------------------------------
@dataclass(frozen=True)
class BlobText:
    kind: str  # image · document
    status: str
    text_md: str
    description: str
    model: str | None
    summary: str
    summary_model: str | None


def blob_text(conn: sqlite3.Connection, blob_hash: str) -> BlobText | None:
    """해시의 이미지 텍스트 또는 첨부 텍스트(요약 포함). 아직 처리 전이면 None."""
    r = conn.execute(
        "SELECT status, text_md, description, model FROM image_text WHERE blob_hash = ?", (blob_hash,)
    ).fetchone()
    if r is not None:
        return BlobText("image", r["status"], r["text_md"], r["description"], r["model"], "", None)
    r = conn.execute(
        "SELECT t.status, t.text_md, t.extractor, t.model, s.summary, s.model AS summary_model"
        " FROM attachment_text t LEFT JOIN attachment_summary s ON s.blob_hash = t.blob_hash"
        " AND s.status = 'done' WHERE t.blob_hash = ?",
        (blob_hash,),
    ).fetchone()
    if r is None:
        return None
    return BlobText(
        "document", r["status"], r["text_md"], "", r["model"], r["summary"] or "", r["summary_model"]
    )


def retry(conn: sqlite3.Connection, blob_hashes: Iterable[str]) -> int:
    """거부·실패한 결과를 다시 처리 대기로 돌린다."""
    n = 0
    for h in blob_hashes:
        n += conn.execute(
            "UPDATE image_text SET status = 'pending' WHERE blob_hash = ?"
            " AND status IN ('refused', 'failed')",
            (h,),
        ).rowcount
        n += conn.execute(
            "UPDATE attachment_text SET status = 'needs_vision' WHERE blob_hash = ? AND extractor = 'vlm'"
            " AND status IN ('refused', 'failed')",
            (h,),
        ).rowcount
        n += conn.execute(
            "DELETE FROM attachment_summary WHERE blob_hash = ? AND status = 'failed'", (h,)
        ).rowcount
    return n
