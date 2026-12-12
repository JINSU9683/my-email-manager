"""AI층 메일 해석 문서와 월별 탐색 목록."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from mailmgr.core.markdown.documents import clean, expose, label, write
from mailmgr.core.store import BlobStore
from mailmgr.features.interpretation.service import MailState, mail_files
from mailmgr.features.interpretation.thread_cards import stale_mails


def _q(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


# 메일 해석 문서를 두는 상태. 메일 Markdown처럼 등재 메일만(2026-12-05).
# 기록 전용 메일은 메일 Markdown이 없어 해석 문서의 링크가 깨진다.
DOCUMENT_STATES = frozenset({"indexed"})


class InterpretationWriter:
    def __init__(self, conn: sqlite3.Connection, root: Path, state: MailState) -> None:
        self.conn, self.root, self.state = conn, root, state
        self.blobs = BlobStore(root.parent / "blobs")

    def relative(self, mid: int) -> str | None:
        r = self.conn.execute(
            "SELECT sent_at, received_at, created_at FROM mail WHERE id = ?", (mid,)
        ).fetchone()
        return f"ai/mails/{(r[0] or r[1] or r[2])[:7]}/m-{mid:06d}.md" if r else None

    def exists(self, mid: int) -> bool:
        rel = self.relative(mid)
        return bool(rel and (self.root / rel).is_file())

    def prune(self) -> bool:
        changed = False
        for path in self.root.glob("ai/mails/*/m-*.md"):
            mid = int(path.stem[2:])
            recorded = self.conn.execute(
                "SELECT 1 FROM mail_interpretation WHERE mail_id = ?", (mid,)
            ).fetchone()
            if (
                not recorded
                or self.state(self.conn, mid) not in DOCUMENT_STATES
                or self.relative(mid) != path.relative_to(self.root).as_posix()
            ):
                path.unlink()
                changed = True
        return changed

    def render(self, mid: int) -> None:
        rel = self.relative(mid)
        if rel is not None and self.state(self.conn, mid) not in DOCUMENT_STATES:
            (self.root / rel).unlink(missing_ok=True)
            return
        r = self.conn.execute("SELECT * FROM mail_interpretation WHERE mail_id = ?", (mid,)).fetchone()
        mail = self.conn.execute("SELECT * FROM mail WHERE id = ?", (mid,)).fetchone()
        if rel is None or r is None or mail is None:
            return
        month = Path(rel).parent.name
        member = self.conn.execute("SELECT thread_id FROM thread_member WHERE mail_id = ?", (mid,)).fetchone()
        title = label(mail["subject"] or "(제목 없음)")
        summary = clean(r["summary"], 4)
        body = self.conn.execute("SELECT new_body_md FROM mail_body WHERE mail_id = ?", (mid,)).fetchone()
        refs = mail_files(self.conn, mid, body[0] if body else "")
        models = {r["model"]} if r["model"] else set()
        sections: dict[str, list[str]] = {"image": [], "attachment": []}
        count = {"image": 0, "attachment": 0}
        for ref in refs:
            table = "image_text" if ref.kind == "image" else "attachment_interpretation"
            reading = self.conn.execute(
                f"SELECT * FROM {table} WHERE blob_hash = ?",  # noqa: S608 - 상수 두 가지뿐
                (ref.blob_hash,),
            ).fetchone()
            relation = self.conn.execute(
                "SELECT * FROM file_relation WHERE mail_id = ? AND kind = ? AND seq = ?",
                (mid, ref.kind, ref.seq),
            ).fetchone()
            if reading and reading["model"]:
                models.add(reading["model"])
            if reading and ref.kind == "attachment" and reading["scan_model"]:
                models.add(reading["scan_model"])
            original = expose(self.root, self.blobs, ref.blob_hash, ref.filename, ref.mime)
            links = f" · [원본](../../../{original})" if original else " · (원본 없음)"
            if ref.text_document:
                links += f" · [추출 텍스트](../../../mails/{month}/{ref.text_document})"
            count[ref.kind] += 1
            lines = [f"### {count[ref.kind]}. {label(ref.filename or '(이름 없음)')}{links}", ""]
            marker = "(해석 대기)" if reading is None else "(해석 실패)"
            if reading is None and ref.kind == "image":
                normalized = self.conn.execute(
                    "SELECT status FROM image WHERE blob_hash = ?", (ref.blob_hash,)
                ).fetchone()
                if normalized and normalized[0] == "unsupported":
                    marker = "(해석 실패)"
            description = reading["description"] if reading and reading["status"] == "done" else marker
            lines += [f"- 내용: {clean(description, 4)}"]
            text = (reading["text_md"] if ref.kind == "image" else reading["scan_text"]) if reading else ""
            if text:
                # 쪽 표시는 모델 출력이 아니라 우리가 만든 경계이므로 유지한다.
                parts = text.split("<!-- ")
                output = clean(parts[0], 4)
                for part in parts[1:]:
                    page, sep, rest = part.partition(" -->")
                    output += (
                        f"<!-- {page} -->" + clean(rest, 4) if sep and page.endswith("쪽") else clean(part, 4)
                    )
                lines += [f"- 글자: {output}"]
            elif ref.kind == "attachment":
                image = self.conn.execute(
                    "SELECT text_md, model FROM image_text WHERE blob_hash = ? AND status = 'done'",
                    (ref.blob_hash,),
                ).fetchone()
                if image and image[1]:
                    models.add(image[1])
                if image and image[0]:
                    lines += [f"- 글자: {clean(image[0], 4)}"]
            related = relation["relation"] if relation and relation["status"] == "done" else "(해석 실패)"
            lines += [f"- 본문과의 관계: {clean(related, 4)}", ""]
            sections[ref.kind] += lines
        lines = [
            "---",
            "type: MailInterpretation",
            "layer: ai",
            f"title: {_q(title)}",
            f"description: {_q(summary)}",
            f"mail_id: {mid}",
            f"mail: {_q(f'../../../mails/{month}/m-{mid:06d}.md')}",
            f"thread: {_q(f'../../../threads/t-{member[0]:06d}.md' if member else None)}",
            f"summary_method: {r['summary_method']}",
            f"models: {_q(sorted(models))}",
            "format_version: 1",
            "---",
            "",
            f"# {title}",
            "",
            summary,
            "",
            f"[메일 Markdown](../../../mails/{month}/m-{mid:06d}.md)",
            "",
        ]
        for kind, heading in (("image", "이미지 설명"), ("attachment", "첨부 설명")):
            if sections[kind]:
                lines += [f"## {heading}", "", *sections[kind]]
        write(self.root / rel, "\n".join(lines))

    def indexes(self) -> None:
        ThreadCardWriter(self.conn, self.root, self.state).indexes()
        groups: dict[str, list[tuple[int, str, str, str]]] = {}
        for r in self.conn.execute(
            "SELECT m.id, m.subject, m.sent_at, i.summary FROM mail m"
            " JOIN mail_interpretation i ON i.mail_id = m.id"
            " ORDER BY m.sent_at, m.id"
        ):
            if self.state(self.conn, int(r[0])) in DOCUMENT_STATES and self.exists(int(r[0])):
                rel = self.relative(int(r[0]))
                if rel:
                    groups.setdefault(Path(rel).parent.name, []).append((r[0], r[1] or "", r[2] or "", r[3]))
        for old in self.root.glob("ai/mails/*/index.md"):
            if old.parent.name not in groups:
                old.unlink()
        for month, rows in sorted(groups.items()):
            lines = [
                "---",
                "type: Index",
                f"title: {_q(f'{month} 메일 해석')}",
                f"description: {_q(f'메일 해석 {len(rows)}통')}",
                "---",
                "",
                f"# {month} 메일 해석",
                "",
                "| 날짜 | 제목 | 요약 | 문서 |",
                "|---|---|---|---|",
            ]
            lines += [
                f"| {date[:10]} | {label(clean(title))} | {label(clean(summary))} | "
                f"[m-{mid:06d}](m-{mid:06d}.md) |"
                for mid, title, date, summary in rows
            ]
            write(self.root / f"ai/mails/{month}/index.md", "\n".join([*lines, ""]))
        write(
            self.root / "ai/index.md",
            "\n".join(
                [
                    "---",
                    "type: Index",
                    'title: "메일 해석 목록"',
                    f"description: {_q(f'월별 메일 해석 목록, {len(groups)}개월')}",
                    "---",
                    "",
                    "# 메일 해석 목록",
                    "",
                    "- [스레드 카드](threads/index.md)",
                    *[f"- [{month}](mails/{month}/index.md)" for month in sorted(groups, reverse=True)],
                    "",
                ]
            ),
        )


class ThreadCardWriter:
    """카드 표를 문서로 내보낸다. ai/index.md는 InterpretationWriter만 쓴다."""

    def __init__(self, conn: sqlite3.Connection, root: Path, state: MailState) -> None:
        self.conn, self.root, self.state = conn, root, state

    @staticmethod
    def relative(thread_id: int) -> str:
        return f"ai/threads/t-{thread_id:06d}.md"

    def _active(self, thread_id: int) -> bool:
        return bool(
            self.conn.execute(
                "SELECT 1 FROM thread_card WHERE thread_id=? AND status='done'", (thread_id,)
            ).fetchone()
        ) and any(
            self.state(self.conn, int(r[0])) == "indexed"
            for r in self.conn.execute("SELECT mail_id FROM thread_member WHERE thread_id=?", (thread_id,))
        )

    def exists(self, thread_id: int) -> bool:
        return self._active(thread_id) and (self.root / self.relative(thread_id)).is_file()

    def missing(self, thread_id: int) -> bool:
        """문서를 두어야 하는 카드인데 파일이 없다."""
        return self._active(thread_id) and not (self.root / self.relative(thread_id)).is_file()

    def stale_documents(self) -> list[int]:
        """더는 문서를 두지 않는 카드의 남은 파일(스레드 번호)."""
        return [
            int(match[1])
            for path in sorted(self.root.glob("ai/threads/t-*.md"))
            if (match := re.fullmatch(r"t-(\d+)", path.stem)) and not self._active(int(match[1]))
        ]

    def prune(self) -> list[int]:
        removed = self.stale_documents()
        for thread_id in removed:
            (self.root / self.relative(thread_id)).unlink(missing_ok=True)
        return removed

    def _mail_link(self, mid: int | None) -> str:
        if mid is None:
            return ""
        row = self.conn.execute(
            "SELECT COALESCE(sent_at,received_at,created_at) FROM mail WHERE id=?", (mid,)
        ).fetchone()
        return f"[m-{mid:06d}](../../mails/{row[0][:7]}/m-{mid:06d}.md)" if row else ""

    def render(self, thread_id: int) -> None:
        if not self._active(thread_id):
            return
        row = self.conn.execute(
            "SELECT c.*,t.title FROM thread_card c JOIN thread t ON t.id=c.thread_id WHERE thread_id=?",
            (thread_id,),
        ).fetchone()
        title = label(clean(row["title"] or "(제목 없음)"))

        def text(value: object) -> str:
            return label(clean(str(value)))

        states = {"open": "미결", "resolved": "종결", "unknown": "불명"}
        lines = [
            "---",
            "type: ThreadCard",
            "layer: ai",
            f"title: {_q(title)}",
            f"description: {_q(text(row['summary']))}",
            f"thread_id: {thread_id}",
            f"thread: {_q(f'../../threads/t-{thread_id:06d}.md')}",
            f"method: {row['method']}",
            f"models: {_q([row['model']] if row['model'] else [])}",
            f"format_version: {row['format']}",
            f"truncated: {'true' if row['truncated'] else 'false'}",
            f"dropped: {row['dropped']}",
            "---",
            "",
            f"# {title}",
            "",
            text(row["summary"]),
            "",
            f"진행 상태: {states[row['state']]}",
            "",
        ]
        if row["state_quote"]:
            lines += [f"- 근거: {text(row['state_quote'])} · {self._mail_link(row['state_mail_id'])}", ""]
        stale = stale_mails(self.conn, thread_id, self.state)
        if stale:
            lines += [f"카드 이후 새 메일 {stale}통", ""]
        lines += ["## 메일별 한 줄", "", "| 메일 | 한 줄 | 역할 |", "|---|---|---|"]
        lines += [
            f"| {self._mail_link(int(r['mail_id']))} | {text(r['line'])} | {text(r['role'])} |"
            for r in self.conn.execute(
                "SELECT cm.* FROM thread_card_mail cm LEFT JOIN mail m ON m.id=cm.mail_id"
                " WHERE cm.thread_id=? ORDER BY COALESCE(m.sent_at,m.received_at,m.created_at),cm.mail_id",
                (thread_id,),
            )
        ]
        lines += [""]
        for kind, heading in (
            ("decision", "결정"),
            ("change", "변경"),
            ("result", "결과"),
            ("action", "액션 아이템"),
        ):
            items = self.conn.execute(
                "SELECT * FROM thread_card_item WHERE thread_id=? AND kind=? ORDER BY seq", (thread_id, kind)
            ).fetchall()
            if not items:
                continue
            lines += [f"## {heading}", ""]
            for item in items:
                lines += [
                    f"- {text(item['text'])} · {self._mail_link(item['mail_id'])}",
                    f"  - 근거: {text(item['quote'])}",
                ]
                if kind == "action":
                    lines += [
                        f"  - 담당: {text(item['owner']) or '불명'}, 기한: {text(item['due']) or '불명'},"
                        f" 상태: {text(item['item_state'])}"
                    ]
                    if item["state_quote"]:
                        lines += [
                            f"  - 상태 근거: {text(item['state_quote'])}"
                            f" · {self._mail_link(item['state_mail_id'])}"
                        ]
            lines += [""]
        write(self.root / self.relative(thread_id), "\n".join(lines))

    def indexes(self) -> None:
        rows = [
            r
            for r in self.conn.execute(
                "SELECT c.thread_id,t.title,c.summary FROM thread_card c JOIN thread t ON t.id=c.thread_id"
                " WHERE c.status='done' ORDER BY c.thread_id"
            )
            if self.exists(int(r[0]))
        ]
        lines = [
            "---",
            "type: Index",
            'title: "스레드 카드 목록"',
            f"description: {_q(f'스레드 카드 {len(rows)}개')}",
            "---",
            "",
            "# 스레드 카드 목록",
            "",
        ]
        lines += [
            f"- [t-{r['thread_id']:06d} {label(clean(r['title'] or '(제목 없음)'))}]"
            f"(t-{r['thread_id']:06d}.md) · {label(clean(r['summary']))}"
            for r in rows
        ]
        write(self.root / "ai/threads/index.md", "\n".join([*lines, ""]))
