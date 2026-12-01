"""속성 묶음: PST·.msg 두 원천을 같은 내부 표현으로 읽는다(데이터 모델 문서).

MAPI 속성은 (속성 ID, 자료형, 원래 바이트)로 그대로 보관한다. 값 해석은 읽을 때 한다.
원본층 조건(그대로 보관, 해시 검증)을 지키려고 바이트를 바꾸지 않는다.
"""

from __future__ import annotations

import base64
import codecs
import gzip
import json
import struct
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

# 자료형
PT_LONG = 0x0003
PT_BOOLEAN = 0x000B
PT_STRING8 = 0x001E
PT_UNICODE = 0x001F
PT_SYSTIME = 0x0040
PT_BINARY = 0x0102

# 메시지 속성 ID
PR_MESSAGE_CLASS = 0x001A
PR_SUBJECT = 0x0037
PR_CLIENT_SUBMIT_TIME = 0x0039
PR_SENT_REPRESENTING_NAME = 0x0042
PR_SENT_REPRESENTING_EMAIL = 0x0065
PR_CONVERSATION_TOPIC = 0x0070
PR_CONVERSATION_INDEX = 0x0071
PR_TRANSPORT_HEADERS = 0x007D
PR_SENDER_NAME = 0x0C1A
PR_SENDER_ADDRTYPE = 0x0C1E
PR_SENDER_EMAIL = 0x0C1F
PR_MESSAGE_DELIVERY_TIME = 0x0E06
PR_MESSAGE_FLAGS = 0x0E07
PR_BODY = 0x1000
PR_RTF_COMPRESSED = 0x1009
PR_HTML = 0x1013
PR_INTERNET_MESSAGE_ID = 0x1035
PR_INTERNET_REFERENCES = 0x1039
PR_IN_REPLY_TO = 0x1042
PR_FLAG_STATUS = 0x1090
PR_LAST_MODIFICATION_TIME = 0x3008
PR_SEARCH_KEY = 0x300B
PR_INTERNET_CPID = 0x3FDE
PR_MESSAGE_CODEPAGE = 0x3FFD
PR_SENDER_SMTP = 0x5D01

# 받는 사람
PR_RECIPIENT_TYPE = 0x0C15
PR_DISPLAY_NAME = 0x3001
PR_ADDRTYPE = 0x3002
PR_EMAIL_ADDRESS = 0x3003
PR_SMTP_ADDRESS = 0x39FE
RECIPIENT_KIND = {1: "to", 2: "cc", 3: "bcc"}

# 첨부
PR_ATTACH_DATA_BIN = 0x3701
PR_ATTACH_FILENAME = 0x3704
PR_ATTACH_METHOD = 0x3705
PR_ATTACH_LONG_FILENAME = 0x3707
PR_ATTACH_MIME_TAG = 0x370E
PR_ATTACH_CONTENT_ID = 0x3712
PR_ATTACHMENT_HIDDEN = 0x7FFE
ATTACH_BY_VALUE = 1
ATTACH_EMBEDDED_MSG = 5
ATTACH_OLE = 6

MSGFLAG_READ = 0x0001
_FILETIME_EPOCH = datetime(1601, 1, 1, tzinfo=UTC)

# 문자셋 이름 → Python 코덱. ks_c_5601-1987은 euc_kr가 아니라 cp949로 읽어야 한글이 깨지지 않는다.
_CHARSET_ALIASES = {"ks_c_5601-1987": "cp949", "ks_c_5601": "cp949", "euc-kr": "cp949", "euc_kr": "cp949"}


def codec_for_charset(name: str | None, default: str = "utf-8") -> str:
    if not name:
        return default
    return _CHARSET_ALIASES.get(name.strip().lower(), name.strip().lower())


# Windows 코드 페이지 번호 → Python 코덱. `cp{번호}` 이름이 Python에 없는 번호만 적는다.
# 없는 이름을 그대로 쓰면 LookupError로 메일 한 통이 통째로 실패한다(사내 PC 메일, 2026-11-30).
# 1200·1201(UTF-16)은 8비트 코덱이 아니라 표에서 빼고 `decode_string8`이 따로 다룬다.
_CODEPAGE_CODECS = {
    949: "cp949",
    20949: "cp949",
    51949: "cp949",
    50225: "iso2022_kr",
    65001: "utf-8",
    65000: "utf-7",
    20127: "ascii",
    20932: "euc_jp",
    51932: "euc_jp",
    50220: "iso2022_jp",
    50221: "iso2022_jp",
    50222: "iso2022_jp",
    20936: "gb2312",
    51936: "gb2312",
    52936: "hz",
    54936: "gb18030",
    10000: "mac_roman",
    **{28590 + n: f"iso8859_{n}" for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 13, 15)},
}


def declared_codec_for_codepage(cp: int | None) -> str | None:
    if not cp:
        return None
    name = _CODEPAGE_CODECS.get(cp, f"cp{cp}")
    try:
        codecs.lookup(name)
    except LookupError:
        return None
    return name


def codec_for_codepage(cp: int | None, default: str = "cp949") -> str:
    """코드 페이지의 코덱. 번호가 없거나 Python이 모르는 번호면 기본값."""
    return declared_codec_for_codepage(cp) or default


CODEPAGE_UTF16LE = 1200
CODEPAGE_UTF16BE = 1201


def decode_string8(
    data: bytes, codec: str | None, *, codepage: int | None = None, replacement_codec: str | None = None
) -> str:
    """PT_STRING8 속성의 바이트를 읽는다(수집 설계 "본문 추출"의 PT_STRING8 규칙).

    값은 첫 NUL 바이트에서 끝난다. 옛 형식(ANSI) PST로 옮긴 제목은 원래 UTF-16 길이만큼 잡힌 값의
    NUL 뒤에 UTF-16LE 조각과 찌꺼기가 남는다(2026-12-02 실험). 자료형이 PT_STRING8이어도 내용이
    UTF-16이면 UTF-16으로 읽는다(libpff는 코드 페이지 1200에서 같은 처리를 한다).
    """
    if codepage in (CODEPAGE_UTF16LE, CODEPAGE_UTF16BE) and (text := _declared_unicode(data, codepage)):
        return text
    end = data.find(b"\x00")
    utf16 = _utf16le_candidate(data)
    if utf16 is not None and end > 0 and end % 2 == 1 and _ascii_units(utf16) >= max(2, len(utf16) / 4):
        return utf16
    text = decode_mail_text(data if end < 0 else data[:end], codec, replacement_codec=replacement_codec)
    if utf16 is not None and _looks_broken(text):
        return utf16
    return text


def _declared_unicode(data: bytes, codepage: int) -> str | None:
    """코드 페이지 1200·1201: 0 바이트가 있으면 UTF-16, 없으면 UTF-8(libpff 규칙). 실패하면 None."""
    if b"\x00" not in data.rstrip(b"\x00"):
        end = data.find(b"\x00")
        try:
            return (data if end < 0 else data[:end]).decode("utf-8")
        except UnicodeDecodeError:
            return None
    codec = "utf-16-le" if codepage == CODEPAGE_UTF16LE else "utf-16-be"
    try:
        return _until_utf16_terminator(data).decode(codec)
    except UnicodeDecodeError:
        return None


def _until_utf16_terminator(data: bytes) -> bytes:
    for i in range(0, len(data) - 1, 2):
        if data[i] == 0 and data[i + 1] == 0:
            return data[:i]
    return data[: len(data) // 2 * 2]


def _utf16le_candidate(data: bytes) -> str | None:
    """UTF-16LE로 읽은 글자가 90% 이상 ASCII 인쇄 문자·한글·공백·문장 부호일 때만 그 글자."""
    body = _until_utf16_terminator(data)
    if not body:
        return None
    try:
        text = body.decode("utf-16-le")
    except UnicodeDecodeError:
        return None
    usual = sum(_usual_char(c) for c in text)
    return text if usual * 10 >= len(text) * 9 else None


def _usual_char(c: str) -> bool:
    # 한자는 넣지 않는다. 8비트 ASCII 두 글자를 UTF-16으로 읽으면 대개 한자(U+2020~U+7E7E)가 된다.
    o = ord(c)
    return (
        0x20 <= o <= 0x7E
        or c in "\t\r\n\x01"
        or 0xAC00 <= o <= 0xD7A3
        or 0x3130 <= o <= 0x318F
        or 0x2000 <= o <= 0x206F
        or 0x3000 <= o <= 0x303F
        or 0xFF01 <= o <= 0xFF5E
    )


def _ascii_units(text: str) -> int:
    return sum(0x20 <= ord(c) <= 0x7E for c in text)


def _looks_broken(text: str) -> bool:
    return any(c == "�" or (c < " " and c not in "\t\r\n\x01") for c in text)


def is_western_codec(codec: str) -> bool:
    try:
        return codecs.lookup(codec).name in {"cp1252", "iso8859-1"}
    except LookupError:
        return False


def recover_korean_text(data: bytes, *, utf8_first: bool = False) -> str | None:
    """서유럽 코덱으로 표시된 비ASCII 바이트에 적용할 엄격한 대안 디코딩."""
    if data.isascii():
        return None
    candidates = ("utf-8", "cp949") if utf8_first else ("cp949", "utf-8")
    for codec in candidates:
        try:
            text = data.decode(codec)
        except UnicodeDecodeError:
            continue
        if codec == "utf-8" or _has_plausible_korean(text):
            return text
    return None


def _has_plausible_korean(text: str) -> bool:
    non_ascii = ks_count = 0
    has_ks_hangul = False
    for char in text:
        if char.isascii():
            continue
        non_ascii += 1
        # Python의 EUC-KR은 확장 음절도 자모 조합으로 쓰므로 글자당 2바이트일 때만 센다.
        if len(char.encode("euc-kr", errors="ignore")) == 2:
            ks_count += 1
            has_ks_hangul |= "가" <= char <= "힣"
    return has_ks_hangul and ks_count * 10 >= non_ascii * 9


def decode_mail_text(
    data: bytes,
    codec: str | None,
    *,
    fallback_codecs: tuple[str, ...] = ("cp949", "utf-8"),
    replacement_codec: str | None = None,
    prefer_korean: bool = True,
) -> str:
    """문자셋 표시가 잘못되었을 수 있는 메일의 바이트를 읽는다."""
    if prefer_korean and codec and not data.isascii() and is_western_codec(codec):
        return recover_korean_text(data) or data.decode(codec, errors="replace")
    candidates = tuple(dict.fromkeys(c for c in (codec, *fallback_codecs) if c))
    cp949_fallback = None
    for candidate in candidates:
        try:
            text = data.decode(candidate)
        except (UnicodeDecodeError, LookupError):
            continue
        if (
            candidate == "cp949"
            and candidate != codec
            and "utf-8" in candidates
            and not text.isascii()
            and not _has_plausible_korean(text)
        ):
            cp949_fallback = text
            continue
        return text
    if cp949_fallback is not None:
        return cp949_fallback
    for candidate in dict.fromkeys(c for c in (replacement_codec, *candidates) if c):
        try:
            return data.decode(candidate, errors="replace")
        except LookupError:
            continue
    return data.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class Prop:
    ptype: int
    data: bytes


@dataclass
class AttachmentBag:
    props: dict[int, Prop]
    blob_hash: str | None = None  # 첨부 바이트는 원본 파일 보관소에 따로 둔다
    size: int = 0
    embedded: MessageBag | None = None  # 첨부 방식 5: 첨부 안의 메일


@dataclass
class MessageBag:
    props: dict[int, Prop]
    recipients: list[dict[int, Prop]] = field(default_factory=list)
    attachments: list[AttachmentBag] = field(default_factory=list)

    # --- 값 읽기 -------------------------------------------------------------------------
    def raw(self, tag: int) -> bytes | None:
        return _raw(self.props, tag)

    def text(self, tag: int) -> str | None:
        return _text(self.props, tag, self.string8_codec, self.string8_codepage)

    def subject(self) -> str | None:
        """제목. PST의 PR_SUBJECT는 앞에 \x01과 접두 길이 문자 한 개가 붙을 수 있어 뗀다."""
        value = self.text(PR_SUBJECT)
        if value and value[0] == "" and len(value) >= 2:
            value = value[2:]
        return value or None

    def integer(self, tag: int) -> int | None:
        return _int(self.props, tag)

    def time(self, tag: int) -> datetime | None:
        return _time(self.props, tag)

    @property
    def string8_codec(self) -> str | None:
        """PT_STRING8의 표시 코덱. 번호를 모르면 None을 돌려 CP949부터 시도하게 한다."""
        return declared_codec_for_codepage(self.string8_codepage)

    @property
    def string8_codepage(self) -> int | None:
        """메시지 코드 페이지 번호(1200·1201 UTF-16 표시를 가리는 데 쓴다)."""
        return _int(self.props, PR_MESSAGE_CODEPAGE) or _int(self.props, PR_INTERNET_CPID)

    def recipient_list(self) -> list[tuple[str, str | None, str | None]]:
        """(종류 to·cc·bcc, 이름, 주소). 주소는 SMTP 주소를 우선한다."""
        codec, codepage = self.string8_codec, self.string8_codepage
        out: list[tuple[str, str | None, str | None]] = []
        for r in self.recipients:
            kind = RECIPIENT_KIND.get(_int(r, PR_RECIPIENT_TYPE) or 1, "to")
            name = _text(r, PR_DISPLAY_NAME, codec, codepage)
            addr = _text(r, PR_SMTP_ADDRESS, codec, codepage)
            if not addr and (_text(r, PR_ADDRTYPE, codec, codepage) or "").upper() == "SMTP":
                addr = _text(r, PR_EMAIL_ADDRESS, codec, codepage)
            out.append((kind, name, addr or _text(r, PR_EMAIL_ADDRESS, codec, codepage)))
        return out

    def sender(self) -> tuple[str | None, str | None]:
        name = self.text(PR_SENDER_NAME) or self.text(PR_SENT_REPRESENTING_NAME)
        addr = self.text(PR_SENDER_SMTP)
        if not addr and (self.text(PR_SENDER_ADDRTYPE) or "").upper() == "SMTP":
            addr = self.text(PR_SENDER_EMAIL)
        return name, addr or self.text(PR_SENDER_EMAIL) or self.text(PR_SENT_REPRESENTING_EMAIL)

    # --- 직렬화(원본층의 PST 속성 묶음 파일) -----------------------------------------------
    def to_bytes(self) -> bytes:
        """같은 입력이면 같은 바이트(해시가 같아야 원본 파일이 한 번만 저장된다)."""
        body = json.dumps(_bag_to_json(self), sort_keys=True, separators=(",", ":")).encode()
        return gzip.compress(body, mtime=0)

    @staticmethod
    def from_bytes(data: bytes) -> MessageBag:
        return _bag_from_json(json.loads(gzip.decompress(data)))


def attachment_text(att: AttachmentBag, tag: int, codec: str | None = None) -> str | None:
    return _text(att.props, tag, codec)


def attachment_int(att: AttachmentBag, tag: int) -> int | None:
    return _int(att.props, tag)


def _raw(props: dict[int, Prop], tag: int) -> bytes | None:
    p = props.get(tag)
    return p.data if p is not None and p.data else None


def _text(
    props: dict[int, Prop], tag: int, string8_codec: str | None, codepage: int | None = None
) -> str | None:
    p = props.get(tag)
    if p is None or not p.data:
        return None
    if p.ptype == PT_UNICODE:
        value = p.data.decode("utf-16-le", errors="replace")
    elif p.ptype == PT_STRING8:
        value = decode_string8(p.data, string8_codec, codepage=codepage)
    else:
        return None
    return value.rstrip("\x00") or None


def _int(props: dict[int, Prop], tag: int) -> int | None:
    p = props.get(tag)
    if p is None or p.ptype not in (PT_LONG, PT_BOOLEAN) or len(p.data) < 1:
        return None
    data = p.data[:4].ljust(4, b"\x00")
    return int(struct.unpack("<i", data)[0])


def _time(props: dict[int, Prop], tag: int) -> datetime | None:
    p = props.get(tag)
    if p is None or p.ptype != PT_SYSTIME or len(p.data) < 8:
        return None
    ticks = struct.unpack("<Q", p.data[:8])[0]
    if ticks == 0:
        return None
    return (_FILETIME_EPOCH + timedelta(microseconds=ticks // 10)).replace(microsecond=0)


def _props_to_json(props: dict[int, Prop]) -> list[list[Any]]:
    return [[tag, p.ptype, base64.b64encode(p.data).decode()] for tag, p in sorted(props.items())]


def _props_from_json(items: list[list[Any]]) -> dict[int, Prop]:
    return {int(t): Prop(int(pt), base64.b64decode(d)) for t, pt, d in items}


def _bag_to_json(bag: MessageBag) -> dict[str, Any]:
    return {
        "format": 1,
        "props": _props_to_json(bag.props),
        "recipients": [_props_to_json(r) for r in bag.recipients],
        "attachments": [
            {
                "props": _props_to_json(a.props),
                "blob_hash": a.blob_hash,
                "size": a.size,
                "embedded": _bag_to_json(a.embedded) if a.embedded else None,
            }
            for a in bag.attachments
        ],
    }


def _bag_from_json(d: dict[str, Any]) -> MessageBag:
    return MessageBag(
        props=_props_from_json(d["props"]),
        recipients=[_props_from_json(r) for r in d["recipients"]],
        attachments=[
            AttachmentBag(
                props=_props_from_json(a["props"]),
                blob_hash=a["blob_hash"],
                size=a["size"],
                embedded=_bag_from_json(a["embedded"]) if a["embedded"] else None,
            )
            for a in d["attachments"]
        ],
    )


def iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
