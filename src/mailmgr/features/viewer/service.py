"""주입받은 읽기 포트와 해석 요약으로 화면 읽기 모델을 만든다."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mailmgr.core.ports import MailReadPort, MailView
from mailmgr.features.viewer.render import RenderedBody, render_body


class Viewer:
    def __init__(
        self,
        reader: MailReadPort,
        okf: Path,
        summary: Callable[[int], str | None],
        *,
        block_external_images: bool = False,
        file_summary: Callable[[str], str | None] = lambda _: None,
    ) -> None:
        self.reader, self.okf, self.summary = reader, okf, summary
        self.block_external_images = block_external_images
        self.file_summary = file_summary

    def document(self, mail: MailView, attachment: int | None = None) -> Path | None:
        month = mail.document_month or (mail.sent_at or mail.received_at or "")[:7]
        # 경로에 들어가는 달도 비신뢰 입력이므로 형식을 고정한다.
        import re

        if not re.fullmatch(r"\d{4}-\d{2}", month):
            return None
        relative = (
            f"ai/mails/{month}/m-{mail.id:06d}.md"
            if attachment is None
            else f"mails/{month}/m-{mail.id:06d}.a{attachment}.md"
        )
        path = self.okf / relative
        return path if path.is_file() else None

    def metadata(self, mail: MailView, base: str | None = None) -> dict[str, Any]:
        url = base or f"/api/mails/{mail.id}"
        nested = base is not None and "/attachments/" in base
        rendered = self.body(mail, url)
        data = asdict(mail)
        data.pop("body")
        data.pop("new_body_md")
        data.pop("document_month")
        data["attachments"] = list(data["attachments"])
        data.update(
            body_url=url + "/body",
            external_images=rendered.external_images,
            external_allowed=not self.block_external_images,
            body_source=mail.body.source,
            charset=mail.body.charset,
            summary=self.summary(mail.id) if not nested and self.document(mail) else None,
            interpretation_url=url + "/interpretation" if not nested and self.document(mail) else None,
        )
        n = 0
        for attachment in data["attachments"]:
            if not attachment["inline"]:
                n += 1
            aid = attachment["id"]
            attachment.update(
                url=f"{url}/attachments/{aid}",
                text_url=f"{url}/attachments/{aid}/text"
                if not nested and not attachment["inline"] and self.document(mail, n)
                else None,
                open_url=(
                    f"/mail/{attachment['embedded_mail_id']}"
                    if attachment["embedded_mail_id"]
                    else f"/mail/{mail.id}/attachment/{aid}"
                )
                if attachment["is_mail"]
                else None,
            )
        hashes = {a.blob_hash for a in mail.attachments}
        for image in mail.body.images:
            if image.blob_hash in hashes or image.pict_index is None:
                continue
            data["attachments"].append(
                {
                    "id": -1 - image.pict_index,
                    "filename": f"본문 그림 {image.pict_index + 1}",
                    "size": image.size,
                    "mime": image.mime or "application/octet-stream",
                    "blob_hash": image.blob_hash,
                    "inline": True,
                    "url": f"{url}/images/{image.blob_hash}",
                    "text_url": data["interpretation_url"],
                    "open_url": None,
                }
            )
        for attachment in data["attachments"]:
            attachment["summary"] = (
                self.file_summary(attachment["blob_hash"])
                if attachment.get("blob_hash") and not nested
                else None
            )
        return data

    def body(self, mail: MailView, base: str | None = None, *, external: bool | None = None) -> RenderedBody:
        return render_body(
            mail.body,
            mail.id,
            base_url=base,
            external=not self.block_external_images if external is None else external,
        )
