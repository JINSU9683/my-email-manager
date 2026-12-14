"""메일 뷰어 API. Host·Origin 검사는 앱 공통 미들웨어를 거친다."""

from __future__ import annotations

import json
import mimetypes
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, ConfigDict, StrictBool

from mailmgr.app.cards import set_card_favorite
from mailmgr.app.mailbox import mailbox_settings, save_mailbox_settings
from mailmgr.app.viewer_settings import save_viewer_settings, viewer_settings
from mailmgr.core.config.start_date import in_range, load_cutoff
from mailmgr.core.file_skip import SKIP_MARKER, skip_rule
from mailmgr.core.ports import MailFile, MailView
from mailmgr.core.store import Store
from mailmgr.features.attachments.service import MEMBER_STATUS_LABELS
from mailmgr.features.viewer.cards import CardCursor, CardFilter, CardQueryPort, CardSort, CardState
from mailmgr.features.viewer.mailbox import MailboxCursor, MailboxFilter, MailboxQueryPort
from mailmgr.features.viewer.service import Viewer

CSP = (
    "default-src 'none'; img-src 'self' data:{external}; style-src 'unsafe-inline'; "
    "font-src 'self' data:; frame-ancestors 'self'"
)
HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
ViewerFactory = Callable[[Store], tuple[Viewer, Callable[[int, int], dict[str, Any]], Callable[[], None]]]
MailboxFactory = Callable[[Store], tuple[MailboxQueryPort, Callable[[], None]]]
CardFactory = Callable[[Store], tuple[CardQueryPort, Callable[[], None]]]


class MailboxSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    show_interpretation_pending: StrictBool


class CardFavorite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    favorite: StrictBool


class ViewerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    block_external_images: StrictBool


def viewer_settings_router(get_store: Callable[[], Store]) -> APIRouter:
    router = APIRouter(prefix="/api/settings/viewer")

    @router.get("")
    def settings() -> dict[str, bool]:
        return viewer_settings(get_store().config)

    @router.post("")
    def save(value: ViewerSettings) -> dict[str, bool]:
        return save_viewer_settings(get_store().config, value.block_external_images)

    return router


def mailbox_router(get_store: Callable[[], Store], factory: MailboxFactory) -> APIRouter:
    router = APIRouter(prefix="/api")

    @contextmanager
    def session() -> Iterator[MailboxQueryPort]:
        store = Store(get_store().data_dir, config=get_store().config)
        query, close = factory(store)
        try:
            yield query
        finally:
            close()
            store.close()

    @router.get("/mailbox")
    def mailbox(
        view: Literal["thread", "mail"] = "thread",
        folder: Annotated[list[int] | None, Query()] = None,
        start: Annotated[date | None, Query(alias="from")] = None,
        end: Annotated[date | None, Query(alias="to")] = None,
        sender: str = Query("", max_length=200),
        participant: str = Query("", max_length=200),
        recipient: Literal["to_me", "cc_me"] | None = None,
        state: Literal["indexed", "record_only"] | None = None,
        has_attachment: bool = False,
        q: str = Query("", max_length=200),
        cursor: str | None = Query(None, max_length=300),
        limit: int = Query(50, ge=1, le=50),
    ) -> dict[str, Any]:
        folder = folder or []
        if (start and end and start > end) or len(folder) > 100 or any(f <= 0 for f in folder):
            raise HTTPException(422, "메일함 필터가 올바르지 않습니다")
        try:
            after = MailboxCursor.decode(cursor) if cursor else None
            # 날짜 칩은 사용자 PC의 날짜다. UTC 저장 시각과 비교하기 전에 경계를 바꾼다.
            since = (
                datetime.combine(start, time.min).astimezone(UTC).isoformat().replace("+00:00", "Z")
                if start
                else None
            )
            until = (
                (
                    datetime.combine(end + timedelta(days=1), time.min)
                    .astimezone(UTC)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
                if end
                else None
            )
        except (ValueError, OverflowError) as error:
            raise HTTPException(422, str(error)) from None
        filters = MailboxFilter(
            view,
            tuple(folder),
            since,
            until,
            sender,
            participant,
            recipient,
            state,
            has_attachment,
            q,
        )
        with session() as query:
            return asdict(query.page(filters, after, limit))

    @router.get("/mailbox/threads/{thread_id}")
    def thread(thread_id: int) -> dict[str, Any]:
        with session() as query:
            rows = query.thread(thread_id)
            if not rows:
                raise HTTPException(404, "스레드를 찾을 수 없습니다")
            return {"items": [asdict(row) for row in rows]}

    @router.get("/mailbox/facets")
    def facets(q: str = Query("", max_length=200)) -> dict[str, Any]:
        with session() as query:
            return query.facets(q)

    @router.get("/settings/mailbox")
    def settings() -> dict[str, bool]:
        return mailbox_settings(get_store().config)

    @router.post("/settings/mailbox")
    def save_settings(value: MailboxSettings) -> dict[str, bool]:
        return save_mailbox_settings(get_store().config, value.show_interpretation_pending)

    return router


def cards_router(get_store: Callable[[], Store], factory: CardFactory) -> APIRouter:
    router = APIRouter(prefix="/api/cards")

    @contextmanager
    def session() -> Iterator[CardQueryPort]:
        source = get_store()
        store = Store(source.data_dir, config=source.config)
        try:
            query, close = factory(store)
            try:
                yield query
            finally:
                close()
        finally:
            store.close()

    @router.get("")
    def cards(
        q: str = Query("", max_length=200),
        state: Annotated[list[str] | None, Query()] = None,
        failed: str = "0",
        cursor: str | None = None,
        sort: str = CardSort.RECENT,
    ) -> dict[str, Any]:
        try:
            states = tuple(dict.fromkeys(CardState(value) for value in state or ()))
        except ValueError:
            raise HTTPException(400, "스레드 카드 상태가 올바르지 않습니다") from None
        try:
            if cursor is not None and len(cursor) > 300:
                raise ValueError
            after = CardCursor.decode(cursor) if cursor is not None else None
            if after is not None and not 0 < after.id < 2**63:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "스레드 카드 커서가 올바르지 않습니다") from None
        if failed not in ("0", "1"):
            raise HTTPException(400, "카드 실패 조건이 올바르지 않습니다")
        try:
            order = CardSort(sort)
        except ValueError:
            raise HTTPException(400, "스레드 카드 정렬이 올바르지 않습니다") from None
        with session() as query:
            return asdict(query.page(CardFilter(q, states, failed == "1", order), after))

    @router.get("/{thread_id}")
    def detail(thread_id: int) -> dict[str, Any]:
        if not 0 < thread_id < 2**63:
            raise HTTPException(404, "스레드 카드를 찾을 수 없습니다")
        with session() as query:
            card = query.detail(thread_id)
        if card is None:
            raise HTTPException(404, "스레드 카드를 찾을 수 없습니다")
        result = asdict(card)
        return {**result.pop("line"), **result}

    @router.get("/{thread_id}/evidence/{ref}")
    def evidence(thread_id: int, ref: str) -> dict[str, Any]:
        if not 0 < thread_id < 2**63 or not re.fullmatch(r"I[1-9]\d*(?:-[1-9]\d*s?|h[1-9]\d*)?", ref):
            raise HTTPException(404, "근거를 찾을 수 없습니다")
        with session() as query:
            ctx = query.evidence(thread_id, ref)
        if ctx is None:
            raise HTTPException(404, "근거를 찾을 수 없습니다")
        return asdict(ctx)

    @router.put("/{thread_id}/favorite")
    def favorite(thread_id: int, value: CardFavorite) -> dict[str, bool]:
        if not 0 < thread_id < 2**63 or not set_card_favorite(get_store(), thread_id, value.favorite):
            raise HTTPException(404, "스레드 카드를 찾을 수 없습니다")
        return {"favorite": value.favorite}

    return router


def make_router(get_store: Callable[[], Store], factory: ViewerFactory) -> APIRouter:
    router = APIRouter(prefix="/api/mails")

    @contextmanager
    def session() -> Iterator[tuple[Viewer, Callable[[int, int], dict[str, Any]]]]:
        store = Store(get_store().data_dir, config=get_store().config)
        viewer, chunk, close = factory(store)
        try:
            yield viewer, chunk
        finally:
            close()
            store.close()

    def mail(viewer: Viewer, mid: int) -> MailView:
        try:
            value = viewer.reader.read(mid)
        except (OSError, ValueError, IndexError):
            raise HTTPException(404, "메일 원본을 읽을 수 없습니다") from None
        if value is None:
            raise HTTPException(404, "메일을 찾을 수 없습니다")
        return value

    def attachment(viewer: Viewer, mid: int, aid: int) -> MailView:
        try:
            value = viewer.reader.attached(mid, aid)
        except (OSError, ValueError, IndexError):
            raise HTTPException(404, "첨부 메일을 읽을 수 없습니다") from None
        if value is None:
            raise HTTPException(404, "첨부 메일을 찾을 수 없습니다")
        return value

    def body_response(
        viewer: Viewer, value: MailView, external: int | None, base: str | None = None
    ) -> HTMLResponse:
        return HTMLResponse(
            viewer.body(value, base, external=external == 1 if external is not None else None).html,
            headers={
                **HEADERS,
                "Content-Security-Policy": CSP.format(
                    external=" https:"
                    if (external == 1 if external is not None else not viewer.block_external_images)
                    else ""
                ),
            },
        )

    def file_response(value: MailFile | None, *, image: bool = False) -> Response:
        if value is None or (image and not value.mime.startswith("image/")):
            raise HTTPException(404, "파일을 찾을 수 없습니다")
        inline = value.mime.startswith("image/") or value.mime == "application/pdf"
        name = value.filename.replace("\\", "/").rsplit("/", 1)[-1]
        headers = {
            **HEADERS,
            "Content-Disposition": (
                f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(name, safe='')}"
            ),
        }
        # PDF는 MIME·inline으로 내장 뷰어에 넘긴다. 본문 격리용 CSP를 여기에 적용하지 않는다.
        if value.mime != "application/pdf":
            headers["Content-Security-Policy"] = "default-src 'none'" + (
                "; sandbox" if value.mime == "image/svg+xml" or not inline else ""
            )
        return Response(
            value.data,
            media_type=value.mime,
            headers=headers,
        )

    def mark_outside(value: dict[str, Any]) -> dict[str, Any]:
        """가져오기 시작일보다 이른·날짜 없는 메일에 "기간 밖" 표시(검색 설계 "② 필터 · 기간 밖 메일")."""
        store = get_store()
        cutoff = load_cutoff(store.config)
        ids = [int(value["id"]), *(int(item["id"]) for item in value.get("thread", []))]
        with closing(store.reader()) as conn:
            stamps = {
                int(row[0]): row[1]
                for row in conn.execute(
                    "SELECT id,COALESCE(received_at,sent_at) FROM mail"
                    " WHERE id IN (SELECT value FROM json_each(?))",
                    (json.dumps(ids),),
                )
            }
        value["outside"] = not in_range(stamps.get(int(value["id"])), cutoff)
        for item in value.get("thread", []):
            item["outside"] = not in_range(stamps.get(int(item["id"])), cutoff)
        return value

    def enrich_attachments(value: dict[str, Any]) -> dict[str, Any]:
        """압축 여부·안 파일 수와 확장자 거르기 상태를 첨부 목록에 채운다."""
        store = get_store()
        rule = skip_rule(store.config)
        atts = value.get("attachments") or []
        hashes = list({str(a["blob_hash"]) for a in atts if a.get("blob_hash") and not a.get("inline")})
        archives: dict[str, tuple[str, int]] = {}
        with closing(store.reader()) as conn:
            if hashes:
                for row in conn.execute(
                    "SELECT blob_hash, status, member_count FROM archive"
                    " WHERE blob_hash IN (SELECT value FROM json_each(?))",
                    (json.dumps(hashes),),
                ):
                    archives[str(row[0])] = (str(row[1]), int(row[2]))
            for att in atts:
                digest = att.get("blob_hash")
                inline = bool(att.get("inline"))
                info = archives.get(str(digest)) if digest and not inline else None
                att["is_archive"] = info is not None
                att["archive_status"] = info[0] if info is not None else None
                att["archive_member_count"] = info[1] if info is not None else 0
                att["skipped"] = bool(
                    digest
                    and not inline
                    and (rule.hash_skipped(conn, str(digest)) or rule.name_skipped(att.get("filename")))
                )
        return value

    def member_text_from_db(conn: sqlite3.Connection, member_hash: str) -> str:
        row = conn.execute(
            "SELECT text_md FROM attachment_text WHERE blob_hash=? AND status='done'",
            (member_hash,),
        ).fetchone()
        if row and row[0]:
            return str(row[0])
        img = conn.execute(
            "SELECT description, text_md FROM image_text WHERE blob_hash=? AND status='done'",
            (member_hash,),
        ).fetchone()
        if img:
            parts = [str(p) for p in (img[0], img[1]) if p]
            if parts:
                return "\n".join(parts)
        return ""

    @router.get("/{mid}")
    def metadata(mid: int) -> dict[str, Any]:
        with session() as (viewer, _):
            value = viewer.metadata(mail(viewer, mid))
        return enrich_attachments(mark_outside(value))

    @router.get("/{mid}/body")
    def body(mid: int, external: int | None = Query(None, ge=0, le=1)) -> HTMLResponse:
        with session() as (viewer, _):
            return body_response(viewer, mail(viewer, mid), external)

    @router.get("/{mid}/evidence")
    def evidence(mid: int, chunk: int = Query(gt=0)) -> dict[str, Any]:
        with session() as (viewer, lookup):
            mail(viewer, mid)
            try:
                return lookup(mid, chunk)
            except KeyError:
                raise HTTPException(404, "이 메일의 근거 조각을 찾을 수 없습니다") from None
            except (ValueError, RuntimeError, OSError):
                raise HTTPException(409, "근거 조각을 다시 색인한 뒤 열어 주세요") from None

    @router.get("/{mid}/images/{digest}")
    def image(mid: int, digest: str) -> Response:
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise HTTPException(404, "이미지를 찾을 수 없습니다")
        with session() as (viewer, _):
            return file_response(viewer.reader.file(mid, digest), image=True)

    @router.get("/{mid}/attachments/{aid}")
    def download(mid: int, aid: int) -> Response:
        with session() as (viewer, _):
            value = mail(viewer, mid)
            att = next((a for a in value.attachments if a.id == aid), None)
            return file_response(viewer.reader.file(mid, att.blob_hash) if att and att.blob_hash else None)

    @router.get("/{mid}/attachments/{aid}/mail")
    def attached(mid: int, aid: int) -> dict[str, Any]:
        with session() as (viewer, _):
            return viewer.metadata(attachment(viewer, mid, aid), f"/api/mails/{mid}/attachments/{aid}/mail")

    @router.get("/{mid}/attachments/{aid}/mail/body")
    def attached_body(mid: int, aid: int, external: int | None = Query(None, ge=0, le=1)) -> HTMLResponse:
        with session() as (viewer, _):
            return body_response(
                viewer, attachment(viewer, mid, aid), external, f"/api/mails/{mid}/attachments/{aid}/mail"
            )

    @router.get("/{mid}/attachments/{aid}/mail/images/{digest}")
    def attached_image(mid: int, aid: int, digest: str) -> Response:
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise HTTPException(404, "이미지를 찾을 수 없습니다")
        with session() as (viewer, _):
            return file_response(viewer.reader.file(mid, digest, attachment_id=aid), image=True)

    @router.get("/{mid}/attachments/{aid}/mail/attachments/{item_id}")
    def attached_download(mid: int, aid: int, item_id: int) -> Response:
        with session() as (viewer, _):
            value = attachment(viewer, mid, aid)
            item = next((a for a in value.attachments if a.id == item_id), None)
            return file_response(
                viewer.reader.file(mid, item.blob_hash, attachment_id=aid)
                if item and item.blob_hash
                else None
            )

    @router.get("/{mid}/interpretation")
    def interpretation(mid: int) -> PlainTextResponse:
        with session() as (viewer, _):
            path = viewer.document(mail(viewer, mid))
            if path is None:
                raise HTTPException(404, "메일 AI 정리 문서가 없습니다")
            return PlainTextResponse(path.read_text(encoding="utf-8"), headers=HEADERS)

    @router.get("/{mid}/attachments/{aid}/text")
    def attachment_text(mid: int, aid: int) -> Response:
        with session() as (viewer, _):
            value = mail(viewer, mid)
            listed = [a for a in value.attachments if not a.inline]
            ordinal = next((n for n, a in enumerate(listed, 1) if a.id == aid), None)
            att = next((a for a in listed if a.id == aid), None)
            path = viewer.document(value, ordinal) if ordinal is not None else None
            if att is not None and att.blob_hash:
                store = get_store()
                rule = skip_rule(store.config)
                with closing(store.reader()) as conn:
                    is_skipped = rule.hash_skipped(conn, att.blob_hash) or rule.name_skipped(att.filename)
                    if is_skipped:
                        row = conn.execute(
                            "SELECT text_md FROM attachment_text WHERE blob_hash=? AND status='done'",
                            (att.blob_hash,),
                        ).fetchone()
                        if row and row[0]:
                            return PlainTextResponse(str(row[0]), headers=HEADERS)
                        return JSONResponse({"skipped": True, "message": SKIP_MARKER}, headers=HEADERS)
            if path is not None:
                return PlainTextResponse(path.read_text(encoding="utf-8"), headers=HEADERS)
            if att is not None and att.blob_hash:
                store = get_store()
                with closing(store.reader()) as conn:
                    row = conn.execute(
                        "SELECT text_md FROM attachment_text WHERE blob_hash=? AND status='done'",
                        (att.blob_hash,),
                    ).fetchone()
                    if row and row[0]:
                        return PlainTextResponse(str(row[0]), headers=HEADERS)
            raise HTTPException(404, "첨부 텍스트 문서가 없습니다")

    @router.get("/{mid}/attachments/{aid}/members")
    def attachment_members(mid: int, aid: int) -> list[dict[str, Any]]:
        with session() as (viewer, _):
            value = mail(viewer, mid)
            att = next((a for a in value.attachments if not a.inline and a.id == aid), None)
            if att is None or not att.blob_hash:
                raise HTTPException(404, "첨부를 찾을 수 없습니다")
            archive_hash = att.blob_hash
        store = get_store()
        rule = skip_rule(store.config)
        with closing(store.reader()) as conn:
            rows = conn.execute(
                "SELECT am.ordinal, am.path, am.size, am.status, am.member_hash,"
                " EXISTS(SELECT 1 FROM attachment_text t WHERE t.blob_hash=am.member_hash"
                "  AND t.status='done' AND t.text_md!='') AS has_doc,"
                " EXISTS(SELECT 1 FROM image_text i WHERE i.blob_hash=am.member_hash"
                "  AND i.status='done' AND (COALESCE(i.description,'')!='' OR COALESCE(i.text_md,'')!=''))"
                "  AS has_img"
                " FROM archive_member am WHERE am.archive_hash=? ORDER BY am.ordinal",
                (archive_hash,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            raw_status = str(row[3])
            path = str(row[1])
            is_skipped = raw_status in {"ok", "not_selected"} and rule.name_skipped(path)
            status = "skipped" if is_skipped else raw_status
            has_extracted = bool(row[5] or row[6])
            has_text = (raw_status == "ok" and has_extracted) or (is_skipped and has_extracted)
            result.append(
                {
                    "ordinal": int(row[0]),
                    "path": path,
                    "size": int(row[2]) if row[2] is not None else None,
                    "status": status,
                    "has_text": has_text,
                }
            )
        return result

    @router.get("/{mid}/attachments/{aid}/members/{ordinal}")
    def attachment_member_download(mid: int, aid: int, ordinal: int) -> Response:
        with session() as (viewer, _):
            value = mail(viewer, mid)
            att = next((a for a in value.attachments if not a.inline and a.id == aid), None)
            if att is None or not att.blob_hash:
                raise HTTPException(404, "첨부를 찾을 수 없습니다")
            archive_hash = att.blob_hash
        store = get_store()
        with closing(store.reader()) as conn:
            row = conn.execute(
                "SELECT path, member_hash, status FROM archive_member WHERE archive_hash=? AND ordinal=?",
                (archive_hash, ordinal),
            ).fetchone()
        if row is None or not row[1] or str(row[2]) in {"encrypted", "too_large", "failed", "nested"}:
            raise HTTPException(404, "압축 안 파일을 찾을 수 없습니다")
        try:
            data = store.blobs.read(str(row[1]))
        except OSError:
            raise HTTPException(404, "압축 안 파일 원본이 없습니다") from None
        leaf = str(row[0]).replace("\\", "/").rsplit("/", 1)[-1] or "file"
        mime = mimetypes.guess_type(leaf)[0] or "application/octet-stream"
        return file_response(MailFile(data=data, mime=mime, filename=leaf))

    @router.get("/{mid}/attachments/{aid}/members/{ordinal}/text")
    def attachment_member_text(mid: int, aid: int, ordinal: int) -> PlainTextResponse:
        with session() as (viewer, _):
            value = mail(viewer, mid)
            att = next((a for a in value.attachments if not a.inline and a.id == aid), None)
            if att is None or not att.blob_hash:
                raise HTTPException(404, "첨부를 찾을 수 없습니다")
            archive_hash = att.blob_hash
        store = get_store()
        rule = skip_rule(store.config)
        with closing(store.reader()) as conn:
            row = conn.execute(
                "SELECT path, member_hash, status FROM archive_member WHERE archive_hash=? AND ordinal=?",
                (archive_hash, ordinal),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "압축 안 파일을 찾을 수 없습니다")
            path = str(row[0])
            member_hash = str(row[1]) if row[1] else None
            raw_status = str(row[2])
            is_skipped = raw_status in {"ok", "not_selected"} and rule.name_skipped(path)
            if is_skipped:
                if member_hash and (text := member_text_from_db(conn, member_hash)):
                    return PlainTextResponse(text, headers=HEADERS)
                return PlainTextResponse(SKIP_MARKER, headers=HEADERS)
            if raw_status != "ok":
                return PlainTextResponse(MEMBER_STATUS_LABELS.get(raw_status, raw_status), headers=HEADERS)
            if member_hash and (text := member_text_from_db(conn, member_hash)):
                return PlainTextResponse(text, headers=HEADERS)
        raise HTTPException(404, "첨부 텍스트 문서가 없습니다")

    return router
