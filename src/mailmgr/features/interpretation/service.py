"""해시 단위 파일 해석과 메일 단위 요약·관계 작업. 다른 기능의 표는 읽기만 한다."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage

from mailmgr.core.events import MAIL_INTERPRETED, publish
from mailmgr.core.file_skip import EMPTY_SKIP, SkipRule
from mailmgr.core.jobs import STOP_GRACE_SECONDS, BatchContext, BatchResult, NeedsPreparation, OutsideWork
from mailmgr.core.llm import LlmGateway, LlmResult, LlmUnavailable
from mailmgr.core.llm.gateway import NO_LIMIT, InvalidResponse
from mailmgr.core.store import BlobStore, now_utc
from mailmgr.features.interpretation.adapters.images import scan_pages, to_png
from mailmgr.features.interpretation.domain.rules import (
    QUOTED_IMAGE_RELATION,
    REPLY_BODY_CHARS,
    ReplyContext,
    VisionRefused,
    clip_words,
    description_prompt,
    fit_mail_message,
    parse_mail_reply,
    parse_vision_reply,
    summary_rule,
)

FILES = "interpretation.files"
MAILS = "interpretation.mails"
VISION_STAGE = "image_text"
IMAGE_SUMMARY_STAGE = "image_summary"
DESCRIPTION_STAGE = "attachment_description"
MAIL_STAGE = "mail_interpretation"
QUOTED_IMAGE_CONTEXT = "인용 부분의 이미지"
ELIGIBLE = frozenset({"indexed", "record_only"})
MailState = Callable[[sqlite3.Connection, int], str | None]
Release = Callable[[sqlite3.Connection, str], None]


def _validate_vision(text: str) -> None:
    try:
        parse_vision_reply(text)
    except VisionRefused as exc:
        raise InvalidResponse("비전 거부", refused=True) from exc


def vision_messages(png: bytes) -> list[BaseMessage]:
    url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    return [
        HumanMessage(
            content=[
                {"type": "text", "text": "이미지 자료"},
                {"type": "image_url", "image_url": {"url": url}},
            ]
        )
    ]


def save_image_reading(conn: sqlite3.Connection, h: str, result: LlmResult) -> None:
    reading = parse_vision_reply(result.text) if result.status == "done" else None
    conn.execute(
        "INSERT INTO image_text (blob_hash, status, text_md, description, model, ai_run_id, attempts,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(blob_hash) DO UPDATE SET"
        " status=excluded.status, text_md=excluded.text_md, description=excluded.description,"
        " method='vlm', model=excluded.model, ai_run_id=excluded.ai_run_id, attempts=excluded.attempts,"
        " created_at=excluded.created_at WHERE excluded.status='done'",
        (
            h,
            result.status,
            reading.text_md if reading else "",
            reading.description if reading else "",
            result.model,
            result.ai_run_id,
            result.attempts,
            now_utc(),
        ),
    )


def _digest(messages: Sequence[BaseMessage]) -> str:
    payload = json.dumps([m.content for m in messages], ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


class _Writes:
    """트랜잭션 밖에서 부른 모델 내리기 콜백의 DB 쓰기를 모았다가 트랜잭션 안에서 그대로 실행한다."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self.calls.append((sql, tuple(params)))


class _OutsideCalls:
    """해석 작업 공통: LLM 호출·GPU 자리 잡기·이미지 변환을 쓰기 트랜잭션 밖에서 한다(OutsideWork).

    트랜잭션 안 코드는 지금과 같은 순서로 같은 일을 하고, 결과만 밖에서 미리 계산한 것을 받는다.
    """

    gateway: LlmGateway | None
    outside: OutsideWork

    def _invoke(
        self,
        conn: sqlite3.Connection,
        stage: str,
        messages: Sequence[BaseMessage],
        *,
        validate: Callable[[str], object] | None = None,
        fit: Callable[[int], Sequence[BaseMessage]] | None = None,
        think_first: bool = False,
    ) -> LlmResult:
        if self.gateway is None:
            raise RuntimeError("LLM 연결이 없다")
        call = self.gateway.prepare(stage, messages, validate, None, fit, think_first=think_first)
        return self.outside.get(("llm", stage, _digest(messages)), call.run_detached).save(conn)

    def _vision(self, conn: sqlite3.Connection, png: bytes) -> LlmResult:
        return self._invoke(conn, VISION_STAGE, vision_messages(png), validate=_validate_vision)


@dataclass(frozen=True)
class FileRef:
    id: str
    blob_hash: str
    kind: str
    seq: int
    filename: str | None
    mime: str | None
    context: str = ""
    text_document: str | None = None


def _is_quoted_image(ref: FileRef) -> bool:
    return ref.kind == "image" and ref.context == QUOTED_IMAGE_CONTEXT


def listed_attachments(conn: sqlite3.Connection, mid: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM attachment a WHERE a.mail_id = ? AND a.is_inline = 0 AND NOT EXISTS"
        " (SELECT 1 FROM body_image b WHERE b.mail_id = a.mail_id AND b.blob_hash = a.blob_hash"
        " AND a.content_id IS NOT NULL) ORDER BY a.ordinal",
        (mid,),
    ).fetchall()


def mail_files(conn: sqlite3.Connection, mid: int, body: str) -> list[FileRef]:
    result: list[FileRef] = []
    for r in conn.execute(
        "SELECT b.*, i.is_decorative FROM content_body_image b LEFT JOIN image i ON i.blob_hash = b.blob_hash"
        " WHERE b.mail_id = ? ORDER BY b.seq",
        (mid,),
    ):
        if r["is_decorative"]:
            continue
        att = conn.execute(
            "SELECT filename, mime FROM attachment WHERE mail_id = ? AND blob_hash = ?"
            " ORDER BY ordinal LIMIT 1",
            (mid, r["blob_hash"]),
        ).fetchone()
        marker = f"img:{r['blob_hash']}"
        pos = body.find(marker)
        context = body[max(0, pos - 150) : pos + len(marker) + 150] if pos >= 0 else QUOTED_IMAGE_CONTEXT
        n = len(result) + 1
        result.append(
            FileRef(
                f"img{n}",
                r["blob_hash"],
                "image",
                r["seq"],
                att["filename"] if att else f"image{n}",
                att["mime"] if att else None,
                context,
            )
        )
    for n, r in enumerate(listed_attachments(conn, mid), 1):
        if r["blob_hash"]:
            image = conn.execute(
                "SELECT is_decorative FROM image WHERE blob_hash = ?", (r["blob_hash"],)
            ).fetchone()
            if image and image[0]:
                continue
            text = conn.execute(
                "SELECT text_md, status FROM attachment_text WHERE blob_hash = ?", (r["blob_hash"],)
            ).fetchone()
            result.append(
                FileRef(
                    f"att{n}",
                    r["blob_hash"],
                    "attachment",
                    n,
                    r["filename"],
                    r["mime"],
                    text_document=f"m-{mid:06d}.a{n}.md"
                    if text and text["status"] == "done" and text["text_md"]
                    else None,
                )
            )
    return result


def archive_member_files(conn: sqlite3.Connection, mid: int) -> list[FileRef]:
    """메일에 붙은 압축의 선택된(`status='ok'`) 안 파일 목록. 지문 계산에는 넣지 않는다."""
    has_view = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='content_archive_member'"
        ).fetchone()
        is not None
    )
    if not has_view:
        return []
    result: list[FileRef] = []
    for idx, r in enumerate(
        conn.execute(
            "SELECT m.attachment_id, m.ordinal, m.display_path, m.member_hash,"
            " i.is_decorative, i.status AS img_status"
            " FROM content_archive_member m"
            " LEFT JOIN image i ON i.blob_hash = m.member_hash"
            " WHERE m.mail_id = ? AND m.status = 'ok' AND m.member_hash IS NOT NULL"
            " ORDER BY m.attachment_id, m.ordinal",
            (mid,),
        ),
        1,
    ):
        if r["is_decorative"]:
            continue
        kind = "image" if r["img_status"] is not None else "attachment"
        result.append(
            FileRef(
                f"arc{r['attachment_id']}_{r['ordinal']}",
                str(r["member_hash"]),
                kind,
                10000 + idx,
                str(r["display_path"]),
                None,
            )
        )
    return result


def eligible_hashes(conn: sqlite3.Connection, state: MailState) -> set[str]:
    mids = [
        int(r[0])
        for r in conn.execute("SELECT id FROM mail WHERE is_restored = 0")
        if state(conn, int(r[0])) in ELIGIBLE
    ]
    return {
        ref.blob_hash
        for mid in mids
        for ref in (*mail_files(conn, mid, ""), *archive_member_files(conn, mid))
    }


class FilesJob(_OutsideCalls):
    kind = FILES

    def __init__(
        self,
        blobs: BlobStore,
        mail_state: MailState,
        gateway: LlmGateway | None,
        release: Release | None = None,
        batch_size: int = 4,
        *,
        acquire: Callable[[], None] | None = None,
        acquire_model: Callable[[str], None] | None = None,
        outside: OutsideWork | None = None,
        stop_grace: float = STOP_GRACE_SECONDS,
        skip: SkipRule = EMPTY_SKIP,
    ) -> None:
        self.blobs, self.mail_state, self.gateway = blobs, mail_state, gateway
        self.release, self.batch_size = release, batch_size
        self.loaded: str | None = None
        self.acquire = acquire
        self.acquire_model = acquire_model
        self.outside = outside or OutsideWork(stop_grace)
        self.skip = skip
        self._skipped: frozenset[str] | None = None

    def finish(self) -> None:
        self._skipped = None
        self.outside.clear()

    def _skipped_hashes(self, conn: sqlite3.Connection) -> frozenset[str]:
        if self._skipped is None:
            self._skipped = self.skip.skipped_hashes(conn)
        return self._skipped

    def pending(
        self, conn: sqlite3.Connection, limit: int, mail_ids: Sequence[int] | None = None
    ) -> list[tuple[str, str]]:
        if self.gateway is None:
            return []
        skipped = self._skipped_hashes(conn)
        refs = (
            [
                ref
                for mid in mail_ids
                for ref in (*mail_files(conn, mid, ""), *archive_member_files(conn, mid))
            ]
            if mail_ids is not None
            else None
        )
        eligible = (
            {ref.blob_hash for ref in refs} if refs is not None else eligible_hashes(conn, self.mail_state)
        ) - skipped
        result: list[tuple[str, str]] = []
        for r in conn.execute(
            "SELECT i.blob_hash FROM image i LEFT JOIN image_text t ON t.blob_hash = i.blob_hash"
            " WHERE i.status = 'ok' AND i.is_decorative = 0 AND t.blob_hash IS NULL ORDER BY i.blob_hash"
        ):
            if r[0] in eligible:
                result.append(("image", str(r[0])))
        summaries = [
            ("image_summary", str(row[0]))
            for row in conn.execute(
                "SELECT t.blob_hash FROM image_text t LEFT JOIN image_summary s USING(blob_hash)"
                " WHERE t.status='done' AND s.blob_hash IS NULL ORDER BY t.blob_hash"
            )
            if row[0] in eligible
        ]
        attachments = (
            {ref.blob_hash for ref in refs if ref.kind == "attachment"}
            if refs is not None
            else {
                ref.blob_hash
                for r in conn.execute("SELECT id FROM mail WHERE is_restored = 0")
                if self.mail_state(conn, int(r[0])) in ELIGIBLE
                for ref in (*mail_files(conn, int(r[0]), ""), *archive_member_files(conn, int(r[0])))
                if ref.kind == "attachment"
            }
        ) - skipped
        scans: list[tuple[str, str]] = []
        descriptions: list[tuple[str, str]] = []
        for h in sorted(attachments):
            if conn.execute("SELECT 1 FROM attachment_interpretation WHERE blob_hash = ?", (h,)).fetchone():
                continue
            raw = conn.execute("SELECT status FROM attachment_text WHERE blob_hash=?", (h,)).fetchone()
            if (
                raw
                and raw[0] == "no_text_layer"
                and not conn.execute("SELECT 1 FROM scan_reading WHERE blob_hash=?", (h,)).fetchone()
            ):
                scans.append(("scan", h))
                continue
            image = conn.execute("SELECT * FROM image WHERE blob_hash = ?", (h,)).fetchone()
            if (
                image is not None
                and image["status"] == "ok"
                and not image["is_decorative"]
                and not conn.execute("SELECT 1 FROM image_text WHERE blob_hash = ?", (h,)).fetchone()
            ):
                continue
            descriptions.append(("attachment", h))
        return (result + summaries + scans + descriptions)[:limit]

    def _switch(self, conn: sqlite3.Connection, stage: str | None) -> None:
        if stage is None:
            # 묶음 끝의 모델 내리기는 트랜잭션 안에서 한다(짧은 로컬 요청).
            if self.loaded and self.release:
                self.release(conn, self.loaded)
            self.loaded = None
            return
        # GPU 자리 대기와 이전 모델 내리기는 트랜잭션 밖(작업 스레드)에서 하고 그 기록만 여기서 쓴다.
        writes = self.outside.get(("switch", stage), partial(self._switch_outside, stage), thread=False)
        for sql, params in writes:
            conn.execute(sql, params)

    def _switch_outside(self, stage: str) -> list[tuple[str, tuple[Any, ...]]]:
        if self.acquire_model:
            self.acquire_model(stage)
        elif self.acquire:
            self.acquire()
        writes = _Writes()
        if self.loaded and self.loaded != stage and self.release:
            self.release(writes, self.loaded)  # type: ignore[arg-type]
        self.loaded = stage
        return writes.calls

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        with self.outside.attempt():
            return self._run_batch(ctx, cursor)

    def _run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        if "image_summary_hashes" in ctx.params:
            start = int(cursor or 0)
            hashes = ctx.params["image_summary_hashes"]
            for digest in hashes[start : start + self.batch_size]:
                exists = ctx.conn.execute(
                    "SELECT 1 FROM image_summary WHERE blob_hash=?", (digest,)
                ).fetchone()
                if exists is None:
                    self.process_item(ctx, "image_summary", digest)
            end = min(len(hashes), start + self.batch_size)
            if end == len(hashes):
                self._switch(ctx.conn, None)
            return BatchResult(end, end - start, end == len(hashes), remaining=len(hashes) - end)

        seen = list(cursor or []) if ctx.params.get("retry_failed") else []
        if ctx.params.get("retry_failed"):
            eligible = eligible_hashes(ctx.conn, self.mail_state) - self._skipped_hashes(ctx.conn)
            items = [
                (kind, str(r[0]))
                for kind, table in (
                    ("image", "image_text"),
                    ("image_summary", "image_summary"),
                    ("attachment", "attachment_interpretation"),
                )
                for r in ctx.conn.execute(
                    f"SELECT blob_hash FROM {table} WHERE status IN ('failed','refused') ORDER BY blob_hash"  # noqa: S608
                )
                if r[0] in eligible and f"{kind}:{r[0]}" not in seen
            ][: self.batch_size]
        else:
            items = self.pending(ctx.conn, self.batch_size)
        for kind, h in items:
            ref = f"{kind}:{h}"
            self.process_item(ctx, kind, h)
            seen.append(ref)
        if not items:
            self._switch(ctx.conn, None)
        # 선택은 mail_state 콜백·mail_files의 파일 참조/장식 판정을 거친다. SQL COUNT만으로
        # 셀 수 없고 매 묶음마다 전체 메일과 파일을 다시 조립하면 5만 통에서 제곱 비용이 든다.
        return BatchResult(
            seen if ctx.params.get("retry_failed") else None,
            len(items),
            not items,
            remaining=None if items else 0,
        )

    def process_item(self, ctx: BatchContext, kind: str, h: str) -> None:
        """합친 해석 단계와 실패 재시도가 같은 항목 처리·실패 기록을 사용한다."""
        table = {
            "image": "image_text",
            "image_summary": "image_summary",
            "scan": "scan_reading",
            "attachment": "attachment_interpretation",
        }[kind]
        ref = f"{'attachment' if kind == 'scan' else kind}:{h}"
        if ctx.params.get("retry_failed"):
            ctx.conn.execute(f"DELETE FROM {table} WHERE blob_hash=? AND status!='done'", (h,))  # noqa: S608
            if kind == "attachment":
                ctx.conn.execute("DELETE FROM scan_reading WHERE blob_hash=? AND status!='done'", (h,))
        try:
            if kind == "image":
                self._image(ctx.conn, h)
            elif kind == "image_summary":
                self._summary(ctx.conn, h)
            elif kind == "scan":
                self._scan(ctx.conn, h)
            else:
                self._attachment(ctx.conn, h)
        except LlmUnavailable:
            raise
        except Exception:
            # 게이트웨이의 시도 기록도 보존한다.
            ctx.conn.execute(
                f"INSERT OR IGNORE INTO {table} (blob_hash, status, created_at) VALUES (?, 'failed', ?)",  # noqa: S608
                (h, now_utc()),
            )
        status = ctx.conn.execute(f"SELECT status FROM {table} WHERE blob_hash=?", (h,)).fetchone()  # noqa: S608
        if status and status[0] == "done":
            if kind != "scan":
                ctx.resolve(FILES, ref)
        else:
            if kind == "scan":
                self._failed_scan(ctx.conn, h)
            ctx.record_failure(FILES, ref, "파일 설명 실패 또는 모델 거부")

    def _image(self, conn: sqlite3.Connection, h: str) -> None:
        if self.gateway is None:
            return
        self._switch(conn, VISION_STAGE)
        png = self.outside.get(("png", h), lambda: to_png(self.blobs.read(h)))
        result = self._vision(conn, png)
        save_image_reading(conn, h, result)

    def _attachment(self, conn: sqlite3.Connection, h: str) -> None:
        if self.gateway is None:
            return
        raw = conn.execute("SELECT * FROM attachment_text WHERE blob_hash = ?", (h,)).fetchone()
        image = conn.execute("SELECT * FROM image_text WHERE blob_hash = ?", (h,)).fetchone()
        text, scan, attempts = raw["text_md"] if raw else "", "", 0
        scan_model = None
        if raw and raw["status"] == "no_text_layer":
            cached = conn.execute("SELECT * FROM scan_reading WHERE blob_hash=?", (h,)).fetchone()
            if cached is None:
                self._scan(conn, h)
                cached = conn.execute("SELECT * FROM scan_reading WHERE blob_hash=?", (h,)).fetchone()
            if cached["status"] != "done":
                self._failed_scan(conn, h)
                return
            scan, scan_model, attempts = cached["scan_text"], cached["model"], cached["attempts"]
            text = scan
        elif image:
            if image["status"] != "done":
                conn.execute(
                    "INSERT INTO attachment_interpretation (blob_hash, status, model, ai_run_id, attempts,"
                    " created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (h, image["status"], image["model"], image["ai_run_id"], image["attempts"], now_utc()),
                )
                return
            text = f"{image['description']}\n{image['text_md']}"
        if not text:
            meta = conn.execute(
                "SELECT filename, mime FROM attachment WHERE blob_hash = ? ORDER BY mail_id, ordinal LIMIT 1",
                (h,),
            ).fetchone()
            name = meta["filename"] if meta else None
            mime = meta["mime"] if meta else ""
            if (
                name is None
                and conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='view' AND name='content_archive_member'"
                ).fetchone()
            ):
                arc_meta = conn.execute(
                    "SELECT display_path FROM content_archive_member WHERE member_hash = ?"
                    " ORDER BY mail_id, ordinal LIMIT 1",
                    (h,),
                ).fetchone()
                name = arc_meta[0] if arc_meta else ""
            text = f"파일 이름: {name or ''}; 형식: {mime}; "
            text += f"규칙 추출 상태: {raw['status'] if raw else '이미지 형식 미지원 또는 장식'}. "
            text += "내용은 읽지 못했다."
        self._switch(conn, DESCRIPTION_STAGE)
        result = self._invoke(
            conn,
            DESCRIPTION_STAGE,
            [HumanMessage(description_prompt(text))],
            fit=lambda limit: [HumanMessage(description_prompt(text, limit))],
        )
        self._save_attachment(
            conn,
            h,
            result,
            result.text if result.status == "done" else "",
            scan,
            attempts + result.attempts,
            scan_model,
        )

    def _summary(self, conn: sqlite3.Connection, h: str) -> None:
        if self.gateway is None:
            return
        reading = conn.execute(
            "SELECT * FROM image_text WHERE blob_hash=? AND status='done'", (h,)
        ).fetchone()
        if reading is None:
            return
        self._switch(conn, IMAGE_SUMMARY_STAGE)

        def validate(text: str) -> None:
            if not text.strip() or len(text.strip()) > 100 or "\n" in text.strip():
                raise InvalidResponse("이미지 요약은 한 줄 1~100자여야 한다")

        def summary_input(limit: int) -> list[BaseMessage]:
            # 설명을 먼저 두고 그림 속 글자는 남는 길이만큼 넣는다.
            description = (reading["description"] or "")[:limit]
            text = (reading["text_md"] or "")[: max(0, limit - len(description))]
            return [HumanMessage(json.dumps({"text": text, "description": description}, ensure_ascii=False))]

        result = self._invoke(
            conn, IMAGE_SUMMARY_STAGE, summary_input(NO_LIMIT), validate=validate, fit=summary_input
        )
        conn.execute(
            "INSERT INTO image_summary(blob_hash,status,summary,model,ai_run_id,attempts,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (
                h,
                result.status,
                result.text.strip() if result.status == "done" else "",
                result.model,
                result.ai_run_id,
                result.attempts,
                now_utc(),
            ),
        )
        # 공유 이미지를 쓰는 메일 모두의 검색 색인을 갱신한다(압축 안 이미지 포함).
        has_arc = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='view' AND name='content_archive_member'"
            ).fetchone()
            is not None
        )
        if has_arc:
            mids_sql = (
                "SELECT mail_id FROM body_image WHERE blob_hash=? UNION"
                " SELECT mail_id FROM attachment WHERE blob_hash=? UNION"
                " SELECT mail_id FROM content_archive_member WHERE member_hash=? AND status='ok'"
            )
            mids_args: tuple[str, ...] = (h, h, h)
        else:
            mids_sql = (
                "SELECT mail_id FROM body_image WHERE blob_hash=? UNION"
                " SELECT mail_id FROM attachment WHERE blob_hash=?"
            )
            mids_args = (h, h)
        for row in conn.execute(mids_sql, mids_args):
            publish(conn, MAIL_INTERPRETED, {"mail_id": row[0]})

    def _scan(self, conn: sqlite3.Connection, h: str) -> None:
        if self.gateway is None:
            return
        self._switch(conn, VISION_STAGE)
        parts: list[str] = []
        attempts, status, model, run_id = 0, "done", None, None
        pages = self.outside.get(("pages", h), lambda: list(scan_pages(self.blobs.read(h))))
        for n, png in enumerate(pages, 1):
            result = self._vision(conn, png)
            model, run_id, status = result.model, result.ai_run_id, result.status
            attempts += result.attempts
            if status != "done":
                break
            reading = parse_vision_reply(result.text)
            parts.append(f"<!-- {n}쪽 -->\n{reading.text_md}")
        conn.execute(
            "INSERT INTO scan_reading(blob_hash,status,scan_text,model,ai_run_id,attempts,created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (h, status, "\n\n".join(parts), model, run_id, attempts, now_utc()),
        )

    @staticmethod
    def _failed_scan(conn: sqlite3.Connection, h: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO attachment_interpretation"
            " (blob_hash,status,scan_text,scan_model,model,ai_run_id,attempts,created_at)"
            " SELECT blob_hash,status,scan_text,model,model,ai_run_id,attempts,created_at"
            " FROM scan_reading WHERE blob_hash=? AND status!='done'",
            (h,),
        )

    @staticmethod
    def _save_attachment(
        conn: sqlite3.Connection,
        h: str,
        result: LlmResult,
        description: str,
        scan: str,
        attempts: int,
        scan_model: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO attachment_interpretation (blob_hash, status, description, scan_text, model,"
            " ai_run_id, attempts, scan_model, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                h,
                result.status,
                description,
                scan,
                result.model,
                result.ai_run_id,
                attempts,
                scan_model,
                now_utc(),
            ),
        )


_IMG_MARKER = re.compile(r"!\[[^\]]*\]\(img:[a-f0-9]{64}\)")


def _strip_signature(new_body_md: str, signature_md: str) -> str:
    text = new_body_md.strip()
    signature = signature_md.strip()
    if signature and text.endswith(signature):
        text = text[: -len(signature)].rstrip()
    return text


def _strip_images(text: str) -> str:
    return _IMG_MARKER.sub("", text).strip()


def _reply_attachments(conn: sqlite3.Connection, mid: int) -> tuple[str, ...]:
    names: list[str] = []
    for r in listed_attachments(conn, mid):
        if r["blob_hash"]:
            image = conn.execute(
                "SELECT is_decorative FROM image WHERE blob_hash = ?", (r["blob_hash"],)
            ).fetchone()
            if image and image[0]:
                continue
        if r["filename"]:
            names.append(str(r["filename"]))
    return tuple(names)


def reply_context(conn: sqlite3.Connection, mid: int) -> ReplyContext | None:
    """회신 대상 메일 한 통(또는 첫 인용 조각)을 요약 참고 자료로 읽는다."""
    link = conn.execute("SELECT parent_mail_id FROM thread_member WHERE mail_id = ?", (mid,)).fetchone()
    if link and link["parent_mail_id"] is not None:
        parent_id = int(link["parent_mail_id"])
        parent = conn.execute("SELECT sender_name FROM mail WHERE id = ?", (parent_id,)).fetchone()
        pbody = conn.execute(
            "SELECT new_body_md, signature_md FROM mail_body WHERE mail_id = ?", (parent_id,)
        ).fetchone()
        if parent is not None and pbody is not None:
            text = _strip_images(_strip_signature(pbody["new_body_md"], pbody["signature_md"]))
            if text:
                sender = (parent["sender_name"] or "").strip() or None
                return ReplyContext(
                    "parent",
                    parent_id,
                    sender,
                    clip_words(text, REPLY_BODY_CHARS),
                    _reply_attachments(conn, parent_id),
                )
    quote = conn.execute(
        "SELECT text_md, quoted_mail_id FROM body_block WHERE mail_id = ? AND kind = 'quote'"
        " ORDER BY seq LIMIT 1",
        (mid,),
    ).fetchone()
    if quote is None:
        return None
    qtext = _strip_images(quote["text_md"].strip())
    if not qtext:
        return None
    qsender: str | None = None
    if quote["quoted_mail_id"] is not None:
        qmail = conn.execute(
            "SELECT sender_name FROM mail WHERE id = ?", (int(quote["quoted_mail_id"]),)
        ).fetchone()
        if qmail is not None:
            qsender = (qmail["sender_name"] or "").strip() or None
    return ReplyContext("quote", None, qsender, clip_words(qtext, REPLY_BODY_CHARS), ())


@dataclass(frozen=True)
class MailInput:
    mid: int
    state: str
    subject: str
    body: str
    files: list[FileRef]
    readings: list[dict[str, Any]]
    input_hash: str
    reply: ReplyContext | None = None

    def rule(self) -> tuple[str, str]:
        return summary_rule(self.body, self.state, self.reply is not None)


def mail_input(
    conn: sqlite3.Connection,
    mid: int,
    state: str,
    *,
    skipped: Collection[str] = (),
) -> MailInput | None:
    mail = conn.execute("SELECT * FROM mail WHERE id = ? AND is_restored = 0", (mid,)).fetchone()
    body = conn.execute("SELECT * FROM mail_body WHERE mail_id = ?", (mid,)).fetchone()
    if mail is None or body is None:
        return None
    text = _strip_signature(body["new_body_md"], body["signature_md"])
    # 원본 이미지 표시는 요약 본문 길이·짧은 메일의 body 결과에 포함하지 않는다.
    refs = mail_files(conn, mid, text)
    text = _strip_images(text)
    fp_files: list[FileRef] = []
    fp_readings: list[dict[str, Any]] = []
    active_files: list[FileRef] = []
    active_readings: list[dict[str, Any]] = []
    for ref in refs:
        is_skipped = ref.blob_hash in skipped
        image = conn.execute("SELECT * FROM image WHERE blob_hash = ?", (ref.blob_hash,)).fetchone()
        if ref.kind == "image":
            if image is None:
                if is_skipped:
                    continue
                return None
            table = "image_text"
            if image["status"] == "unsupported":
                reading: dict[str, Any] = {"status": "failed"}
                fp_files.append(ref)
                fp_readings.append(reading)
                if not is_skipped:
                    active_files.append(ref)
                    active_readings.append(reading)
                continue
        else:
            if (
                image is None
                and not conn.execute(
                    "SELECT 1 FROM attachment_text WHERE blob_hash = ?", (ref.blob_hash,)
                ).fetchone()
            ):
                if is_skipped:
                    continue
                return None
            table = "attachment_interpretation"
        sql = (
            "SELECT * FROM image_text WHERE blob_hash = ?"
            if table == "image_text"
            else "SELECT * FROM attachment_interpretation WHERE blob_hash = ?"
        )
        got = conn.execute(sql, (ref.blob_hash,)).fetchone()
        if got is None:
            if is_skipped:
                continue
            return None
        reading = {
            key: dict(got)[key] for key in dict(got) if key not in {"created_at", "ai_run_id", "attempts"}
        }
        fp_files.append(ref)
        fp_readings.append(reading)
        if not is_skipped:
            active_files.append(ref)
            active_readings.append(reading)
    # 압축 안 선택된 파일의 결과는 입력 글에는 넣되 지문(fp_files·fp_readings)에는 넣지 않는다(설계 2절).
    for mref in archive_member_files(conn, mid):
        if mref.blob_hash in skipped:
            continue
        if mref.kind == "image":
            img = conn.execute("SELECT status FROM image WHERE blob_hash = ?", (mref.blob_hash,)).fetchone()
            if img is not None and img["status"] == "unsupported":
                active_files.append(mref)
                active_readings.append({"status": "failed"})
                continue
            mgot = conn.execute("SELECT * FROM image_text WHERE blob_hash = ?", (mref.blob_hash,)).fetchone()
        else:
            mgot = conn.execute(
                "SELECT * FROM attachment_interpretation WHERE blob_hash = ?", (mref.blob_hash,)
            ).fetchone()
        if mgot is None:
            continue
        mreading = {
            key: dict(mgot)[key] for key in dict(mgot) if key not in {"created_at", "ai_run_id", "attempts"}
        }
        active_files.append(mref)
        active_readings.append(mreading)
    reply = reply_context(conn, mid)
    subject = mail["subject"] or "(제목 없음)"
    payload: dict[str, Any] = {
        "state": state,
        "subject": subject,
        "body": text,
        "files": [asdict(ref) for ref in fp_files],
        "readings": fp_readings,
    }
    if reply is not None:
        payload["reply"] = reply.payload()
    fingerprint = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return MailInput(mid, state, subject, text, active_files, active_readings, fingerprint, reply)


class MailsJob(_OutsideCalls):
    kind = MAILS

    def __init__(
        self,
        root: Path,
        mail_state: MailState,
        gateway: LlmGateway | None,
        release: Release | None = None,
        batch_size: int = 10,
        *,
        acquire: Callable[[], None] | None = None,
        acquire_model: Callable[[str], None] | None = None,
        outside: OutsideWork | None = None,
        stop_grace: float = STOP_GRACE_SECONDS,
        skip: SkipRule = EMPTY_SKIP,
    ) -> None:
        self.root, self.mail_state, self.gateway = root, mail_state, gateway
        self.release, self.batch_size = release, batch_size
        self.acquire = acquire
        self.acquire_model = acquire_model
        self.outside = outside or OutsideWork(stop_grace)
        self.skip = skip
        self._skipped: frozenset[str] | None = None
        self._after = 0
        self._started = False

    def finish(self) -> None:
        # 멈춘 동안 앞 번호의 본문·등재 상태가 바뀔 수 있으므로 재개 때는 다시 비교한다.
        self._after = 0
        self._started = False
        self._skipped = None
        self.outside.clear()

    def _skipped_hashes(self, conn: sqlite3.Connection) -> frozenset[str]:
        if self._skipped is None:
            self._skipped = self.skip.skipped_hashes(conn)
        return self._skipped

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        with self.outside.attempt():
            return self._run_batch(ctx, cursor)

    def _run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        from mailmgr.features.interpretation.okf import InterpretationWriter

        writer = InterpretationWriter(ctx.conn, self.root, self.mail_state)
        if not self._started:
            writer.prune()
            self._started = True
        inputs = []
        seen = list(cursor or []) if ctx.params.get("retry_failed") else []
        after = 0 if ctx.params.get("retry_failed") else self._after
        for r in ctx.conn.execute(
            "SELECT id FROM mail WHERE is_restored = 0 AND id > ? ORDER BY id", (after,)
        ):
            mid = int(r[0])
            after = mid
            state = self.mail_state(ctx.conn, mid)
            if state not in ELIGIBLE:
                continue
            skipped = self._skipped_hashes(ctx.conn)
            value = (
                mail_input(ctx.conn, mid, str(state), skipped=skipped)
                if skipped
                else mail_input(ctx.conn, mid, str(state))
            )
            if value is None:
                continue
            old = ctx.conn.execute(
                "SELECT input_hash, status FROM mail_interpretation WHERE mail_id = ?", (mid,)
            ).fetchone()
            if ctx.params.get("retry_failed") and (not old or old["status"] != "failed" or mid in seen):
                continue
            if old and old[0] == value.input_hash and not ctx.params.get("retry_failed"):
                # 파일 출력과 DB 커밋 사이에 중단되었거나 AI 문서가 지워진 경우도 복구한다.
                if not writer.exists(mid):
                    writer.render(mid)
                    publish(ctx.conn, MAIL_INTERPRETED, {"mail_id": mid})
                continue
            method, _ = value.rule()
            if self.gateway is None and (method == "llm" or value.files):
                continue
            inputs.append(value)
            if len(inputs) >= self.batch_size:
                break
        try:
            for value in inputs:
                self.process_item(ctx, value)
                seen.append(value.mid)
                writer.render(value.mid)
                publish(ctx.conn, MAIL_INTERPRETED, {"mail_id": value.mid})
        except NeedsPreparation:
            # 밖에서 모델을 부른 뒤 같은 묶음을 다시 돈다. 그 사이 모델을 내리지 않는다.
            raise
        except BaseException:
            if self.release and inputs and self.gateway:
                self.release(ctx.conn, MAIL_STAGE)
            raise
        if self.release and inputs and self.gateway:
            self.release(ctx.conn, MAIL_STAGE)
        if not inputs:
            writer.indexes()
        self._after = after
        # 대기는 Python에서 본문·파일을 조립한 입력 지문과 콜백으로 판별한다. 잔여 수만
        # 구하려고 커서 뒤 전체를 매번 조립하면 제곱 비용이므로 진행 중에는 알 수 없음이다.
        return BatchResult(
            seen if ctx.params.get("retry_failed") else None,
            len(inputs),
            not inputs,
            remaining=None if inputs else 0,
        )

    def process_item(self, ctx: BatchContext, value: MailInput) -> None:
        try:
            self._interpret(ctx.conn, value)
        except LlmUnavailable:
            raise
        except Exception:
            ctx.conn.execute(
                "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
                " VALUES (?,'failed','(해석 실패)','llm',?) ON CONFLICT(mail_id) DO UPDATE SET"
                " status='failed',input_hash=excluded.input_hash",
                (value.mid, value.input_hash),
            )
        status = ctx.conn.execute(
            "SELECT status FROM mail_interpretation WHERE mail_id=?", (value.mid,)
        ).fetchone()[0]
        if status == "done":
            ctx.resolve(MAILS, f"mail:{value.mid}")
        else:
            ctx.record_failure(MAILS, f"mail:{value.mid}", "메일 요약 실패")

    def _interpret(self, conn: sqlite3.Connection, value: MailInput) -> None:
        method, summary = value.rule()
        # 파일과 읽기 결과를 그대로 지문에 남기고, 모델에 보낼 목록만 줄인다.
        model_files = [
            (ref, reading)
            for ref, reading in zip(value.files, value.readings, strict=True)
            if not _is_quoted_image(ref)
        ]
        relations: dict[str, str] = {}
        status, model, run_id = "done", None, None
        if self.gateway and (method == "llm" or model_files):
            acquire = partial(self.acquire_model, MAIL_STAGE) if self.acquire_model else self.acquire
            if acquire:
                # GPU 자리 대기는 트랜잭션 밖(작업 스레드)에서 한다.
                self.outside.get(("acquire", MAIL_STAGE), acquire, thread=False)
            data: dict[str, Any] = {
                "title": value.subject,
                "body": "",
                "files": [
                    {
                        "id": ref.id,
                        "name": ref.filename,
                        "position": ref.context,
                        "content": reading.get("description", ""),
                        "status": reading["status"],
                    }
                    for ref, reading in model_files
                ],
            }
            ids = {ref.id for ref, _ in model_files}
            reply_payload = value.reply.payload() if value.reply is not None else None

            def mail_input(limit: int) -> list[BaseMessage]:
                # 제목·첨부 설명·이 메일 본문을 먼저 두고 남는 길이에 회신 대상 본문을 맞춘다.
                fitted = fit_mail_message(data, value.body, reply_payload, limit)
                return [HumanMessage(json.dumps(fitted, ensure_ascii=False))]

            result = self._invoke(
                conn,
                MAIL_STAGE,
                mail_input(NO_LIMIT),
                validate=lambda text: parse_mail_reply(text, ids),
                fit=mail_input,
                think_first=value.reply is not None,
            )
            status = "done" if result.status == "done" else "failed"
            model, run_id = result.model, result.ai_run_id
            if status == "done":
                got = parse_mail_reply(result.text, ids)
                if method == "llm":
                    summary = got.summary
                relations = got.relations
        if method == "llm" and status == "failed":
            summary = "(해석 실패)"
        context_mail_id = value.reply.mail_id if value.reply is not None else None
        conn.execute(
            "INSERT INTO mail_interpretation (mail_id, status, summary, summary_method, input_hash, model,"
            " ai_run_id, context_mail_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(mail_id) DO UPDATE SET"
            " status=excluded.status,"
            " summary=excluded.summary, summary_method=excluded.summary_method,"
            " input_hash=excluded.input_hash,"
            " model=excluded.model, ai_run_id=excluded.ai_run_id,"
            " context_mail_id=excluded.context_mail_id",
            (value.mid, status, summary, method, value.input_hash, model, run_id, context_mail_id),
        )
        conn.execute("DELETE FROM file_relation WHERE mail_id = ?", (value.mid,))
        for ref in value.files:
            if _is_quoted_image(ref):
                relation, relation_status, relation_method = QUOTED_IMAGE_RELATION, "done", "rule"
            else:
                relation, relation_status, relation_method = relations.get(ref.id, ""), status, "llm"
            conn.execute(
                "INSERT INTO file_relation (mail_id, blob_hash, kind, seq, relation, status, method)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (value.mid, ref.blob_hash, ref.kind, ref.seq, relation, relation_status, relation_method),
            )


def retry(conn: sqlite3.Connection, hashes: Sequence[str] = (), mail_ids: Sequence[int] = ()) -> int:
    count = 0
    for h in hashes:
        for table in ("image_summary", "image_text", "attachment_interpretation", "scan_reading"):
            count += conn.execute(
                f"DELETE FROM {table} WHERE blob_hash = ? AND status != 'done'",  # noqa: S608 - 상수 목록
                (h,),
            ).rowcount
    for mid in mail_ids:
        count += conn.execute(
            "DELETE FROM mail_interpretation WHERE mail_id = ? AND status = 'failed'", (mid,)
        ).rowcount
    return count
