"""옛 형식(ANSI) PST·어긋난 코드 페이지에서 생기는 깨진 속성과 인용 머리글(2026-12-02 실험)의 회귀 시험.

고정 바이트는 한국어 Windows의 Outlook 2016이 Unicode 저장소의 메일을 ANSI PST로 옮겼을 때 저장한 PR_SUBJECT다
([ANSI PST 실험](docs/references/pst-outlook-reference.md)). 첫 NUL 뒤에 원래 UTF-16LE 조각과 찌꺼기가 남는다.
"""

from __future__ import annotations

import struct
from datetime import UTC, datetime

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.features.ingestion.body import extract_body
from mailmgr.features.ingestion.domain.props import (
    PR_BODY,
    PR_DISPLAY_NAME,
    PR_HTML,
    PR_INTERNET_CPID,
    PR_MESSAGE_CODEPAGE,
    PR_SUBJECT,
    PT_LONG,
    PT_STRING8,
    MessageBag,
    Prop,
    decode_string8,
)
from mailmgr.features.ingestion.domain.quotes import Person, missing_fields, parse_header, split_text
from mailmgr.features.ingestion.html import markdown_of, split_html
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob

from ..viewer.test_viewer import env as env
from .synth import mail, put

MOVED_CP_NONE = bytes.fromhex(
    "010152453a2050726f6a65637420c8b8c0c720c0cfc1a420c8aec0ce20286d6f7665642063704e6f6e6529"
    "0000006d0065000000000000000c0020bdfb20c70100003011eb20c701000080e7ed20c70100000000"
)
MOVED_CP949 = bytes.fromhex(
    "010152453a2050726f6a65637420c8b8c0c720c0cfc1a420c8aec0ce20286d6f766564206370393439290000"
    "00006d0065000000000000010c000100002065007500e068057cc7010000520045003a002000"
)
MOVED_CP65001 = bytes.fromhex(
    "010152453a2050726f6a65637420c8b8c0c720c0cfc1a420c8aec0ce20286d6f76656420637036353030312900"
    "00310029000000000000010c005829e484f97f00001829e484f97f0000126c8cfab081dd0156125c00"
)


def _long(value: int) -> Prop:
    return Prop(PT_LONG, struct.pack("<i", value))


def _bag(data: bytes, *, cpid: int | None = None, codepage: int | None = None) -> MessageBag:
    props = {PR_SUBJECT: Prop(PT_STRING8, data)}
    if cpid is not None:
        props[PR_INTERNET_CPID] = _long(cpid)
    if codepage is not None:
        props[PR_MESSAGE_CODEPAGE] = _long(codepage)
    return MessageBag(props=props)


# --- PT_STRING8 끝(첫 NUL)과 UTF-16LE --------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "cpid", "suffix"),
    [(MOVED_CP_NONE, 949, "cpNone"), (MOVED_CP949, 949, "cp949"), (MOVED_CP65001, 65001, "cp65001")],
)
def test_subject_moved_to_ansi_pst_ends_at_first_nul(data: bytes, cpid: int, suffix: str) -> None:
    assert _bag(data, cpid=cpid).subject() == f"RE: Project 회의 일정 확인 (moved {suffix})"


def test_subject_without_codepage_ends_at_first_nul() -> None:
    assert _bag(MOVED_CP_NONE).subject() == "RE: Project 회의 일정 확인 (moved cpNone)"


def test_recipient_name_ends_at_first_nul() -> None:
    name = "홍길동".encode("cp949") + b"\x00" + "Hong".encode("utf-16-le")
    bag = MessageBag(props={}, recipients=[{PR_DISPLAY_NAME: Prop(PT_STRING8, name)}])
    assert bag.recipient_list()[0][1] == "홍길동"


@pytest.mark.parametrize("text", ["RE: Project 회의 일정 확인", "회의 일정", "Weekly report"])
@pytest.mark.parametrize("cpid", [None, 949, 65001])
def test_utf16le_bytes_in_string8_are_read_as_utf16(text: str, cpid: int | None) -> None:
    assert _bag(text.encode("utf-16-le") + b"\x00\x00", cpid=cpid).subject() == text


def test_hangul_only_utf16le_without_zero_bytes_is_read_as_utf16() -> None:
    # 0 바이트가 없어 모양으로는 못 가린다. 8비트로 읽으면 제어 문자가 섞여 UTF-16LE를 확인한다.
    assert _bag("회의".encode("utf-16-le")).subject() == "회의"


@pytest.mark.parametrize(
    ("data", "expected"),
    [("RE: 회의 일정".encode("utf-16-le"), "RE: 회의 일정"), ("RE: 회의 일정".encode(), "RE: 회의 일정")],
)
def test_codepage_1200_reads_utf16_with_zero_bytes_else_utf8(data: bytes, expected: str) -> None:
    assert _bag(data, codepage=1200).subject() == expected


def test_codepage_1201_reads_utf16be() -> None:
    assert _bag("RE: 회의".encode("utf-16-be"), codepage=1201).subject() == "RE: 회의"


@pytest.mark.parametrize(
    "text", ["가나다 보고서", "RE: 주간 보고", "Re: weekly", "회의a", "보고서A", "회의 일정"]
)
def test_ansi_text_is_not_mistaken_for_utf16(text: str) -> None:
    # "회의a"처럼 첫 NUL이 홀수 위치여도 CP949로 멀쩡히 읽히면 UTF-16LE로 바꾸지 않는다
    assert _bag(text.encode("cp949") + b"\x00").subject() == text


def test_decode_string8_takes_codepage_keyword() -> None:
    assert decode_string8("RE: 회의".encode("utf-16-le"), None, codepage=1200) == "RE: 회의"
    assert decode_string8(MOVED_CP65001, "utf-8").startswith("\x01\x01RE: Project 회의")


def test_plain_body_string8_ends_at_first_nul() -> None:
    body = "안녕하세요. 본문입니다.".encode("cp949") + b"\x00" + "RE".encode("utf-16-le")
    bag = MessageBag(props={PR_BODY: Prop(PT_STRING8, body), PR_INTERNET_CPID: _long(949)})
    assert extract_body(bag).text == "안녕하세요. 본문입니다."


# --- 이름이 깨진 인용 머리글 ---------------------------------------------------------------------

# 실험: CP949로 저장된 본문의 메일 코드 페이지를 65001로 바꾸면 Outlook이 한글을 ?·U+FFFD로 바꿔 저장했다.
QUESTION_HEADER = (
    "???? ???: ??μ? <minsu@example.com>\n"
    "???? ??￥: 2026?? 3?? 1?? ???? 9:00\n"
    "??? ???: ??浿 <gildong@example.com>\n"
    "????: Project ??? ????"
)
REPLACEMENT_HEADER = (
    "���� ���: ��μ� <minsu@example.com>\n"
    "���� ��¥: 2026�� 3�� 1�� ���� 9:00\n"
    "�޴� ���: ȫ�浿 <gildong@example.com>\n"
    "����: Project ȸ�� ����"
)


@pytest.mark.parametrize("header", [QUESTION_HEADER, REPLACEMENT_HEADER])
def test_header_with_lost_labels_is_read_from_value_shapes(header: str) -> None:
    parsed = parse_header(header)
    assert parsed.sender_address == "minsu@example.com"
    assert parsed.sender_name is None  # 깨진 이름은 원본과 맞지 않아 버린다
    assert parsed.sent_local == datetime(2026, 3, 1, 9, 0)
    assert parsed.sent_hour_ambiguous
    assert parsed.to == (Person(None, "gildong@example.com"),)
    assert parsed.subject is None  # 깨진 제목은 원본 찾기를 막으므로 버린다
    assert parsed.raw == header
    assert missing_fields(parsed) == []


@pytest.mark.parametrize("header", [QUESTION_HEADER, REPLACEMENT_HEADER])
def test_split_text_finds_quote_with_lost_labels(header: str) -> None:
    text = f"????????. Project schedule ??? ????.\n\n-----Original Message-----\n{header}\n\n???? ????????."
    segments = split_text(text)
    assert [s.kind for s in segments] == ["new", "quote"]
    quote = segments[1]
    assert quote.header is not None
    assert quote.header.sender_address == "minsu@example.com"
    assert quote.text == "???? ????????."


def test_lost_header_block_without_separator_needs_three_fields() -> None:
    text = f"답장\n\n{QUESTION_HEADER}\n\n인용"
    assert [s.kind for s in split_text(text)] == ["new", "quote"]
    two = "답장\n\n??: a@example.com\n??: b@example.com\n\n본문"
    assert [s.kind for s in split_text(two)] == ["new"]


def test_english_hint_in_lost_label_decides_field() -> None:
    header = (
        "????(From): a@example.com\n????(To): b@example.com\n"
        "????(Cc): c@example.com\n????(Sent): 2026-03-01 21:00"
    )
    parsed = parse_header(header)
    assert parsed.sender_address == "a@example.com"
    assert parsed.to == (Person(None, "b@example.com"),)
    assert parsed.cc == (Person(None, "c@example.com"),)
    assert parsed.sent_local == datetime(2026, 3, 1, 21, 0)
    assert not parsed.sent_hour_ambiguous


def test_lost_labels_with_ampm_kept_are_not_ambiguous() -> None:
    header = "????: a@example.com\n????: 2026?? 3?? 1?? PM 9:00\n????: b@example.com"
    parsed = parse_header(header)
    assert parsed.sent_local == datetime(2026, 3, 1, 21, 0)
    assert not parsed.sent_hour_ambiguous


@pytest.mark.parametrize(
    "line",
    ["회신 정보: a@example.com", "Note: a@example.com", "링크 :https://example.com", "???: 그냥 문장"],
)
def test_ordinary_lines_are_not_lost_header_lines(line: str) -> None:
    text = f"본문\n\n{line}\n{line}\n{line}\n\n끝"
    assert [s.kind for s in split_text(text)] == ["new"]


def test_intact_header_is_unchanged() -> None:
    parsed = parse_header(
        "보낸 사람: 김민수 <minsu@example.com>\n보낸 날짜: 2026년 3월 1일 오전 9:00\n제목: 회의??"
    )
    assert parsed.sender_name == "김민수"
    assert parsed.subject == "회의??"
    assert not parsed.sent_hour_ambiguous


def test_outlook_border_header_with_lost_labels_is_a_quote() -> None:
    lines = "<br>".join(
        line.replace("<", "&lt;").replace(">", "&gt;") for line in QUESTION_HEADER.splitlines()
    )
    html = (
        "<html><body><p>????????.</p>"
        '<div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
        f"<p>{lines}</p></div><p>???? ????????.</p></body></html>"
    )
    segments = split_html(html, lambda node: markdown_of(node, lambda _: None))
    assert [s.kind for s in segments] == ["new", "quote"]
    header = segments[1].header
    assert header is not None and header.sender_address == "minsu@example.com"
    assert header.sent_local == datetime(2026, 3, 1, 9, 0)


def test_lost_ampm_quote_matches_original_twelve_hours_later(env: tuple) -> None:
    store, cap, scan, folder = env
    original = mail(
        "original",
        subject="이전 메일",
        sender=("김민수", "original@test"),
        to=[],
        minutes=21 * 60,
        html="<p>원래 본문입니다.</p>",
    )
    original_id = put(cap, scan, folder, original)
    reply = mail(
        "reply", subject="RE: 이전 메일", sender=("부모", "parent@test"), to=[], minutes=22 * 60, html=""
    )
    del reply.props[PR_HTML]
    plain = (
        "답장 드립니다.\n\n-----Original Message-----\n"
        "???? ???: ??μ? <original@test>\n???? ??￥: 2026?? 3?? 2?? ???? 9:00\n"
        "??? ???: receiver@test\n????: ??? ????\n\n???? ????????."
    )
    reply.props[PR_BODY] = Prop(PT_STRING8, plain.encode("cp949"))
    reply_id = put(cap, scan, folder, reply)
    store.writer.commit()
    runner = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs, local_tz=UTC)})
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    quoted = store.writer.execute(
        "SELECT quoted_mail_id FROM body_block WHERE mail_id=? AND kind='quote'", (reply_id,)
    ).fetchone()
    assert quoted is not None and quoted[0] == original_id


# --- PST 폴더 이름(pypff의 ANSI 코드 페이지) ----------------------------------------------------


class _FakePff:
    def __init__(self, supported: set[str]) -> None:
        self.supported = supported
        self.codepage = "windows-1252"
        self.opened: str | None = None

    def set_ascii_codepage(self, name: str) -> None:
        if name not in self.supported:
            raise ValueError(name)
        self.codepage = name

    def open(self, path: str) -> None:
        self.opened = path

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("acp", "expected"), [(949, "windows-949"), (1252, "windows-1252"), (65001, "windows-949")]
)
def test_pst_reader_sets_ansi_codepage_before_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path, acp: int, expected: str
) -> None:
    pst = pytest.importorskip("mailmgr.features.ingestion.adapters.pst")
    fake = _FakePff({"windows-949", "windows-1252"})
    monkeypatch.setattr(pst.pypff, "file", lambda: fake)
    monkeypatch.setattr(pst, "_ansi_codepage", lambda: acp)
    with pst.PstReader(tmp_path / "a.pst"):
        assert fake.codepage == expected
        assert fake.opened is not None
