"""PST 어댑터: pypff로 PST를 읽기만 한다(수집 설계 문서 "PST 어댑터").

- 경로는 절대 경로로 넘긴다(libpff의 `\\\\?\\` 접두 경로 문제, PoC-1).
- 쓰기·잠금을 하지 않는다. Outlook이 연결한 PST는 공유 위반으로 열리지 않으므로 `PstLockedError`로 알린다.
- 검색 폴더·뷰 폴더를 피하려고 메시지 스토어의 IPM 하위 트리만 돈다.
- pypff에는 NID로 항목을 꺼내는 기능이 없어 (폴더 NID, 순번)으로 찾아간다.
"""

from __future__ import annotations

import ctypes
import struct
import sys
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any

import pypff  # type: ignore[import-not-found]

from mailmgr.features.ingestion.domain.props import (
    ATTACH_EMBEDDED_MSG,
    PR_ATTACH_DATA_BIN,
    PR_ATTACH_METHOD,
    AttachmentBag,
    MessageBag,
    Prop,
)

PR_RECORD_KEY = 0x0FF9
PR_IPM_SUBTREE_ENTRYID = 0x35E0
_SHARING_VIOLATION = ("0x80070021", "sharing violation", "공유 위반", "being used by another process")


class PstLockedError(RuntimeError):
    """Outlook 등이 PST를 잡고 있어 열 수 없다. Outlook이 꺼진 뒤 다시 시도한다."""


@dataclass(frozen=True)
class PstFolder:
    nid: int
    path: str  # IPM 하위 트리 기준 경로("받은 편지함/프로젝트")
    count: int


@dataclass(frozen=True)
class PstMessage:
    nid: int
    bag: MessageBag
    attachment_data: dict[int, bytes]  # 첨부 순번 → 바이트(첨부 방식 1)


def item_props(item: Any, set_index: int = 0) -> dict[int, Prop]:
    if item.number_of_record_sets <= set_index:
        return {}
    out: dict[int, Prop] = {}
    for e in item.get_record_set(set_index).entries:
        data = e.data
        out.setdefault(e.entry_type, Prop(e.value_type, bytes(data) if data else b""))
    return out


def read_message(msg: Any) -> PstMessage:
    """메시지 하나를 속성 묶음으로 읽는다. 첨부 안의 메일도 재귀로 읽는다."""
    bag, data = _read(msg)
    return PstMessage(nid=msg.identifier, bag=bag, attachment_data=data)


def _read(msg: Any) -> tuple[MessageBag, dict[int, bytes]]:
    recipients: list[dict[int, Prop]] = []
    # 회수 요청(IPM.Outlook.Recall) 같은 항목은 pypff가 메시지가 아닌 일반 item으로 돌려준다.
    # 받는 사람·첨부 접근자가 없으므로 속성만 읽는다(v1.2 파일럿 e2e, 2026-11-26).
    rs = getattr(msg, "recipients", None)
    if rs is not None:
        recipients = [item_props(rs, i) for i in range(rs.number_of_record_sets)]
    attachments: list[AttachmentBag] = []
    data: dict[int, bytes] = {}
    for i in range(getattr(msg, "number_of_attachments", 0)):
        att = msg.get_attachment(i)
        props = item_props(att)
        blob = props.pop(PR_ATTACH_DATA_BIN, None)  # 바이트는 원본 파일 보관소에 따로 둔다
        method_prop = props.get(PR_ATTACH_METHOD)
        method = (
            struct.unpack("<i", method_prop.data[:4])[0] if method_prop and len(method_prop.data) >= 4 else 1
        )
        embedded: MessageBag | None = None
        if method == ATTACH_EMBEDDED_MSG and att.number_of_sub_items:
            embedded, _ = _read(att.get_sub_item(0))
        elif blob is not None:
            data[i] = blob.data
        elif att.size:
            data[i] = att.read_buffer(att.size)
        attachments.append(AttachmentBag(props=props, size=att.size or 0, embedded=embedded))
    return MessageBag(props=item_props(msg), recipients=recipients, attachments=attachments), data


_FALLBACK_ANSI_CODEPAGE = 949


def _ansi_codepage() -> int:
    """이 PC의 ANSI 코드 페이지(옛 형식 PST의 8비트 문자열을 쓴 코드 페이지). 알 수 없으면 949."""
    if sys.platform == "win32":
        with suppress(AttributeError, OSError):
            return int(ctypes.windll.kernel32.GetACP())
    return _FALLBACK_ANSI_CODEPAGE


def _set_ascii_codepage(file: Any) -> None:
    """pypff 기본값 cp1252로는 옛 형식(ANSI) PST의 폴더 이름이 깨진다(2026-12-02 실험)."""
    for codepage in dict.fromkeys((_ansi_codepage(), _FALLBACK_ANSI_CODEPAGE)):
        try:
            file.set_ascii_codepage(f"windows-{codepage}")
            return
        except (ValueError, TypeError, OSError):
            continue


class PstReader:
    def __init__(self, path: Path) -> None:
        self.path = Path(path).resolve()  # libpff는 절대 경로가 필요하다(PoC-1)
        self._file = pypff.file()
        _set_ascii_codepage(self._file)
        try:
            self._file.open(str(self.path))
        except OSError as exc:
            text = str(exc).lower()
            if any(s.lower() in text for s in _SHARING_VIOLATION):
                raise PstLockedError(str(self.path)) from exc
            raise
        self._folders: dict[int, Any] | None = None

    def __enter__(self) -> PstReader:
        return self

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    def close(self) -> None:
        self._file.close()

    def store_record_key(self) -> bytes:
        store = self._file.message_store
        props = item_props(store) if store is not None else {}
        key = props.get(PR_RECORD_KEY)
        return key.data if key else b""

    def _ipm_root(self) -> Any:
        store = self._file.message_store
        props = item_props(store) if store is not None else {}
        entry = props.get(PR_IPM_SUBTREE_ENTRYID)
        root = self._file.root_folder
        if entry is None or len(entry.data) < 4:
            return root
        nid = struct.unpack("<I", entry.data[-4:])[0]
        stack = [root]
        while stack:
            f = stack.pop()
            if f.identifier == nid:
                return f
            stack.extend(f.sub_folders)
        return root

    def folders(self) -> list[PstFolder]:
        """IPM 하위 트리의 폴더를 깊이 우선으로. 순서는 PST 안 순서라 다시 열어도 같다."""
        out: list[PstFolder] = []
        self._folders = {}

        def walk(folder: Any, prefix: str) -> None:
            for sub in folder.sub_folders:
                path = (
                    f"{prefix}/{sub.name or sub.identifier}" if prefix else (sub.name or str(sub.identifier))
                )
                self._folders[sub.identifier] = sub  # type: ignore[index]
                out.append(PstFolder(nid=sub.identifier, path=path, count=sub.number_of_sub_messages))
                walk(sub, path)

        walk(self._ipm_root(), "")
        return out

    def messages(self, folder_nid: int, start: int = 0) -> Iterator[tuple[int, Any]]:
        """(순번, pypff 메시지)를 순번부터 하나씩. 전체를 메모리에 올리지 않는다."""
        if self._folders is None:
            self.folders()
        folder = self._folders[folder_nid]  # type: ignore[index]
        for i in range(start, folder.number_of_sub_messages):
            yield i, folder.get_sub_message(i)
