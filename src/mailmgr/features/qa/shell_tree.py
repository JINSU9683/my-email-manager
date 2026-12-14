"""읽기 포트로 구성한 OKF 가상 폴더. 가상 파일은 디스크에 만들지 않는다."""

import re
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from functools import lru_cache
from pathlib import PurePosixPath

from mailmgr.features.qa.domain.okf import OkfName, okf_link, safe_okf_path, thread_path
from mailmgr.features.qa.domain.refs import thread_ref
from mailmgr.features.qa.domain.vshell import Entry, Line, ShellError, path_matcher
from mailmgr.features.qa.ports import Candidate, FileRef, MailRow, MailText, QaReadPort
from mailmgr.features.qa.report import header_line, mail_header_fields

_MAIL_FILE = re.compile(r"m-(\d+)(\.[ai][1-9]\d*(?:\.z[1-9]\d*)?)?\.md", re.ASCII)
_MONTH = re.compile(r"\d{4}-\d{2}", re.ASCII)
_MAX_REPLIES = 10
_LINK = re.compile(r"\]\(([^)\s]+)\)")


def _okf_links(path: str, text: str) -> str:
    def fix(match: re.Match[str]) -> str:
        ref, sep, fragment = match[1].partition("#")
        if not ref or ":" in ref:
            return match[0]
        joined = okf_link(path, ref)
        return f"]({joined}{sep}{fragment})" if safe_okf_path(joined) else match[0]

    return _LINK.sub(fix, text)


def _under(path: str, root: str, *, recursive: bool) -> bool:
    if root == ".":
        return path != "." and (recursive or "/" not in path)
    prefix = root + "/"
    return path.startswith(prefix) and (recursive or "/" not in path[len(prefix) :])


class MailShellTree:
    def __init__(self, read: QaReadPort) -> None:
        self.port = read
        self.opened_files: dict[str, None] = {}
        self._mail = lru_cache(maxsize=8)(read.mail_text)
        self._docs: dict[str, Entry] = {}
        self._mails: dict[int, Entry] = {}
        self._mail_dates: dict[int, str] = {}
        self._rows: dict[int, MailRow] = {}
        self._parents: dict[int, dict[int, int | None]] = {}
        self._existing_assets: dict[int, list[str]] = defaultdict(list)
        self._assets: dict[int, tuple[Entry, ...]] = {}
        self._asset_refs: dict[str, tuple[int, FileRef]] = {}
        self._attachments: dict[int, list[str]] = {}

    def _catalog(self, check: Callable[[], None]) -> None:
        if self._docs:
            return
        docs: dict[str, Entry] = {}
        mails: dict[int, Entry] = {}
        mail_dates: dict[int, str] = {}
        groups: dict[str, list[OkfName]] = defaultdict(list)
        assets: dict[int, list[str]] = defaultdict(list)
        names = sorted(
            self.port.okf_names(include_virtual=True),
            key=lambda doc: (doc.date or "", doc.mail_id or 0),
            reverse=True,
        )
        for doc in names:
            check()
            if not safe_okf_path(doc.path):
                continue
            mid = doc.mail_id
            entry = Entry(
                doc.path,
                doc.title,
                mail_id=mid if doc.type in {"mail", "attachment"} else None,
                summary=doc.summary or "" if doc.type in {"mail", "thread"} else "",
            )
            if doc.type == "attachment" and mid is not None:
                assets[mid].append(doc.path)
                continue
            docs[doc.path] = entry
            if doc.type == "mail" and mid is not None:
                mails[mid] = entry
                mail_dates[mid] = doc.date or ""
                if doc.thread_path and safe_okf_path(doc.thread_path):
                    groups[doc.thread_path].append(doc)
        for path, members in groups.items():
            check()
            folder = path.removesuffix(".md")
            docs[folder] = Entry(folder, docs[path].title if path in docs else members[-1].title, True)
            for number, doc in enumerate(reversed(members), 1):
                name = PurePosixPath(doc.path).name
                alias = f"{folder}/{number:02d}-{name}"
                docs[alias] = Entry(
                    alias, doc.title, mail_id=doc.mail_id, target=doc.path, summary=doc.summary or ""
                )
        for path in tuple(docs):
            for parent in PurePosixPath(path).parents:
                docs.setdefault(str(parent), Entry(str(parent), directory=True))
        for path in (".", "mails", "threads"):
            docs.setdefault(path, Entry(path, directory=True))
        self._docs, self._mails, self._mail_dates, self._existing_assets = docs, mails, mail_dates, assets

    def _files(self, mid: int, check: Callable[[], None]) -> tuple[Entry, ...]:
        if mid in self._assets:
            return self._assets[mid]
        check()
        mail = self._mail(mid)
        if mail is None:
            return ()
        host = self._mails[mid].path[:-3]
        existing: dict[str, list[str]] = defaultdict(list)
        for path in self._existing_assets[mid]:
            check()
            if (owner := self.port.okf_source(path)) and owner[0] == mid and owner[1]:
                existing[owner[1]].append(path)
        used = set(self._existing_assets[mid])
        result = []
        attachments = []
        counts = {"a": 0, "i": 0}
        for ref in mail.files:
            check()
            kind = "i" if ref.kind == "image" else "a"
            counts[kind] += 1
            if kind == "a" and existing[ref.blob_hash]:
                paths = existing.pop(ref.blob_hash)
            else:
                path = f"{host}.{kind}{counts[kind]}.md"
                while path in used:
                    counts[kind] += 1
                    path = f"{host}.{kind}{counts[kind]}.md"
                paths = [path]
            attachments.append(f"{header_line(ref.name, 120) or '(이름 없음)'} → {paths[0]}")
            for path in paths:
                used.add(path)
                result.append(Entry(path, ref.name or "", mail_id=mid))
                self._asset_refs[path] = (mid, ref)
        self._attachments[mid] = attachments
        self._assets[mid] = tuple(result)
        return self._assets[mid]

    def _exact(self, path: str, check: Callable[[], None]) -> Entry | None:
        if path in self._docs:
            return self._docs[path]
        relative = PurePosixPath(path)
        parts = relative.parts
        if len(parts) != 3 or parts[0] != "mails" or _MONTH.fullmatch(parts[1]) is None:
            return None
        match = _MAIL_FILE.fullmatch(relative.name)
        if not match or len(match[1].lstrip("0")) > 19:
            return None
        mid = int(match[1].lstrip("0") or "0")
        if mid not in self._mails:
            return None
        mail = self._mails[mid]
        if match[2] is None:
            return mail
        name = f"{PurePosixPath(mail.path).stem}{match[2]}.md"
        return next(
            (entry for entry in self._files(mid, check) if PurePosixPath(entry.path).name == name), None
        )

    def entries(
        self, roots: Sequence[str], *, recursive: bool | None, check: Callable[[], None]
    ) -> Iterator[Entry]:
        self._catalog(check)
        yielded: set[str] = set()
        for root in roots:
            check()
            for entry in self._walk(root, recursive, check):
                if entry.path not in yielded:
                    yielded.add(entry.path)
                    yield entry

    def _walk(self, root: str, recursive: bool | None, check: Callable[[], None]) -> Iterator[Entry]:
        wildcard = any(char in root for char in "*?")
        exact = None if wildcard else self._exact(root, check)
        if exact is None and not wildcard:
            raise ShellError("해당 경로가 없습니다. ls 또는 find로 찾아보세요")
        if exact is not None and (not exact.directory or recursive is None):
            yield exact
            return
        match = path_matcher(root) if wildcard else lambda path: path == root
        folders = {entry.path for entry in self._docs.values() if entry.directory and match(entry.path)}

        def selected(path: str, *, directory: bool = False) -> bool:
            if match(path):
                return not directory or recursive is not False
            return recursive is not None and any(
                _under(path, folder, recursive=recursive) for folder in folders
            )

        fixed = root[: min((root.index(ch) for ch in "*?" if ch in root), default=len(root))]
        for entry in self._docs.values():
            check()
            if selected(entry.path, directory=entry.directory):
                yield entry
            mid = entry.mail_id
            if mid is None or self._mails.get(mid) != entry:
                continue
            could_match_asset = wildcard and (
                entry.path.startswith(fixed) or fixed.startswith(entry.path[:-3])
            )
            if not could_match_asset and not selected(entry.path):
                continue
            for asset in self._files(mid, check):
                if selected(asset.path):
                    yield asset

    def read(self, entry: Entry, *, describe: bool) -> list[Line]:
        if entry.mail_id is None:
            text = self.port.okf_read(entry.path)
            return [
                Line(line, entry.path, n)
                for n, line in enumerate(_okf_links(entry.path, text or "").splitlines(), 1)
            ]
        mid = entry.mail_id
        mail = self._mail(mid)
        if mail is None:
            return []
        self._rows[mid] = mail.row
        asset = self._asset_refs.get(entry.path)
        if asset is not None:
            _, ref = asset
            text = self.port.file_text(mid, ref.blob_hash) or ""
            if describe and ref.kind == "attachment" and not ref.blob_hash.startswith("archive:"):
                self.opened_files[ref.blob_hash] = None
            return [
                Line(line, entry.path, n, entry.path, mail_id=mid)
                for n, line in enumerate(text.splitlines(), 1)
            ]
        path = entry.target or entry.path
        if describe:
            for ref in mail.files:
                if ref.kind == "attachment" and not ref.blob_hash.startswith("archive:"):
                    self.opened_files[ref.blob_hash] = None
        header = self._header(mail)
        # 메일 머리(제목·보낸 사람·받는 사람·있으면 숨은 참조·날짜)만 인용할 수 있다.
        fields = len(mail_header_fields(mail.row, mail.recipients))
        lines = [
            Line(line, entry.path, n, f"{path}#header" if n <= fields else None, mail_id=mid)
            for n, line in enumerate(header, 1)
        ]
        quoted_at = len(mail.new_body.rstrip().splitlines()) if mail.new_body is not None else None
        for index, line in enumerate(mail.body.splitlines()):
            origin = f"{path}#quote" if quoted_at is not None and index >= quoted_at else path
            lines.append(Line(line, entry.path, len(header) + index + 1, origin, mail_id=mid))
        return lines

    def _thread_parents(self, thread_id: int) -> dict[int, int | None]:
        if thread_id not in self._parents:
            self._parents[thread_id] = self.port.thread_parents(thread_id)
        return self._parents[thread_id]

    def _reply_lines(self, row: MailRow) -> list[str]:
        if row.thread_id is None:
            return []
        parents = self._thread_parents(row.thread_id)
        if not parents:
            return []
        visible = self._mails

        def visible_parent(mid: int) -> int | None:
            parent = parents.get(mid)
            seen = {mid}
            while parent is not None and parent not in seen:
                if parent in visible:
                    return parent
                seen.add(parent)
                parent = parents.get(parent)
            return None

        lines: list[str] = []
        parent = visible_parent(row.mail_id)
        if parent is not None:
            lines.append(f"앞 메일: {visible[parent].path}")
        replies = sorted(
            (mid for mid in parents if mid in visible and visible_parent(mid) == row.mail_id),
            key=lambda mid: (self._mail_dates.get(mid, ""), mid),
        )
        if replies:
            shown = ", ".join(visible[mid].path for mid in replies[:_MAX_REPLIES])
            if len(replies) > _MAX_REPLIES:
                shown += f" 외 {len(replies) - _MAX_REPLIES}통"
            lines.append(f"답장: {shown}")
        return lines

    def _header(self, mail: MailText) -> list[str]:
        row = mail.row
        thread = thread_path(row.thread_id)
        folder = thread.removesuffix(".md") + "/" if thread else ""
        self._files(row.mail_id, lambda: None)
        files = ", ".join(self._attachments.get(row.mail_id, ()))
        return [
            *mail_header_fields(row, mail.recipients),
            " ".join(
                [
                    "스레드:",
                    *([thread_ref(row.thread_id)] if row.thread_id is not None else []),
                    thread or "",
                    folder,
                ]
            ).rstrip(),
            *self._reply_lines(row),
            f"첨부: {files}",
            "",
        ]

    def passage(self, origin: str, text: str) -> tuple[Candidate, str | None]:
        path, _, part = origin.partition("#")
        asset = self._asset_refs.get(path)
        if asset is not None:
            mid, ref = asset
            kind = "image_text" if ref.kind == "image" else "attachment_text"
            return Candidate(
                self._rows[mid], ref.kind, kind, ref.attachment_id, ref.blob_hash, text
            ), ref.name
        mail_id = self._docs[path].mail_id
        if mail_id is None:
            raise ValueError("메일 원천에 메일 번호가 없습니다")
        mail_part = {"header": "mail_header", "quote": "quote"}.get(part, "mail_body")
        return Candidate(self._rows[mail_id], "mail", mail_part, None, None, text), None
