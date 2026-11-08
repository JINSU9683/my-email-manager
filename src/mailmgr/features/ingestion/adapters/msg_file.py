"""`.msg`(Outlook이 `SaveAs`로 저장한 복합 문서)를 속성 묶음으로 읽는다(PoC-3: olefile로 읽음).

GPL인 extract-msg 대신 olefile(BSD)로 [MS-OXMSG] 구조를 직접 읽는다.
- 가변 길이 속성: `__substg1.0_<ID 4자리><형식 4자리>` 스트림
- 고정 길이 속성: `__properties_version1.0` 스트림의 16바이트 항목(머리: 메시지 32, 첨부 메일 24, 그 밖 8)
- 받는 사람: `__recip_version1.0_#XXXXXXXX`, 첨부: `__attach_version1.0_#XXXXXXXX`
- 첨부 안의 메일: 첨부 저장소 안의 `__substg1.0_3701000D` 저장소
"""

from __future__ import annotations

import io
import struct

import olefile  # type: ignore[import-untyped]

from mailmgr.features.ingestion.domain.props import (
    PR_ATTACH_DATA_BIN,
    PT_BINARY,
    PT_STRING8,
    PT_UNICODE,
    AttachmentBag,
    MessageBag,
    Prop,
)

_PT_OBJECT = 0x000D
_FIXED_SIZES = {
    0x0002: 2,
    0x0003: 4,
    0x0004: 4,
    0x0005: 8,
    0x0006: 8,
    0x0007: 8,
    0x000A: 4,
    0x000B: 2,
    0x0014: 8,
    0x0040: 8,
}


def parse_msg(data: bytes) -> tuple[MessageBag, dict[int, bytes]]:
    ole = olefile.OleFileIO(io.BytesIO(data))
    try:
        return _read(ole, [], header_size=32)
    finally:
        ole.close()


def _streams_under(ole: olefile.OleFileIO, prefix: list[str]) -> list[list[str]]:
    n = len(prefix)
    return [p for p in ole.listdir(streams=True, storages=True) if p[:n] == prefix and len(p) == n + 1]


def _props(ole: olefile.OleFileIO, prefix: list[str], header_size: int) -> dict[int, Prop]:
    props: dict[int, Prop] = {}
    for path in _streams_under(ole, prefix):
        name = path[-1]
        if not name.startswith("__substg1.0_") or len(name) != 20:
            continue
        try:
            tag_id, ptype = int(name[12:16], 16), int(name[16:20], 16)
        except ValueError:
            continue
        if ptype in (PT_UNICODE, PT_STRING8, PT_BINARY) and ole.get_type(path) == olefile.STGTY_STREAM:
            props[tag_id] = Prop(ptype, ole.openstream(path).read())
    prop_stream = [*prefix, "__properties_version1.0"]
    if ole.exists(prop_stream):
        raw = ole.openstream(prop_stream).read()
        for off in range(header_size, len(raw) - 15, 16):
            tag, _flags = struct.unpack_from("<II", raw, off)
            ptype, tag_id = tag & 0xFFFF, tag >> 16
            size = _FIXED_SIZES.get(ptype)
            if size is not None and tag_id not in props:
                props[tag_id] = Prop(ptype, raw[off + 8 : off + 8 + size])
    return props


def _read(ole: olefile.OleFileIO, prefix: list[str], header_size: int) -> tuple[MessageBag, dict[int, bytes]]:
    children = _streams_under(ole, prefix)
    recipients = [_props(ole, p, 8) for p in sorted(children) if p[-1].startswith("__recip_version1.0_")]
    attachments: list[AttachmentBag] = []
    data: dict[int, bytes] = {}
    for i, path in enumerate(sorted(p for p in children if p[-1].startswith("__attach_version1.0_"))):
        props = _props(ole, path, 8)
        blob = props.pop(PR_ATTACH_DATA_BIN, None)
        embedded = None
        sub = [*path, f"__substg1.0_{PR_ATTACH_DATA_BIN:04X}{_PT_OBJECT:04X}"]
        if ole.exists(sub) and ole.get_type(sub) == olefile.STGTY_STORAGE:
            embedded, _ = _read(ole, sub, header_size=24)
        elif blob is not None:
            data[i] = blob.data
        size = len(blob.data) if blob is not None else 0
        attachments.append(AttachmentBag(props=props, size=size, embedded=embedded))
    return MessageBag(
        props=_props(ole, prefix, header_size), recipients=recipients, attachments=attachments
    ), data
