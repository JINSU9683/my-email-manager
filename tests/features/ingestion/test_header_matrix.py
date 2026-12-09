"""머리글 변형 조합 시험(일반화 계획 3-2절).

사례 하나씩이 아니라 실제 사례에서 나온 축을 조합한다: 항목 이름 표기 × 꾸밈 × 담는 그릇 × 덧붙은 항목.
과거에 고친 정확한 모양만이 아니라 그 이웃 모양(다른 언어 이름을 다른 그릇에 담은 머리 등)도 같은 규칙으로
읽는지 본다. 이름·주소·회사는 모두 가상이다.
"""

from __future__ import annotations

import html as html_lib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.quote_boundary import split_text
from mailmgr.features.ingestion.domain.quote_labels import read_label
from mailmgr.features.ingestion.domain.quotes import Segment
from mailmgr.features.ingestion.html import markdown_of, split_html

SENDER = "가상인 <sender@example.test>"
TO = "독자 <reader@example.test>"
CC = "참조인 <cc@example.test>"
SUBJECT = "견적 요청"
WHEN = datetime(2026, 11, 9, 15, 38)
NEW = "답장입니다."
BODY = "인용 본문입니다."


@dataclass(frozen=True)
class Names:
    sender: str
    sent: str
    to: str
    cc: str
    subject: str
    date: str


NAMES = {
    "ko": Names("보낸 사람", "보낸 날짜", "받는 사람", "참조", "제목", "2026년 11월 9일 월요일 오후 3:38"),
    "en": Names("From", "Sent", "To", "Cc", "Subject", "Monday, November 9, 2026 3:38 PM"),
    "groupware": Names("보낸이(From)", "날 짜", "받는이", "참 조", "제 목", "2026-11-09 오후 3:38"),
    "zh": Names("发件人", "发送时间", "收件人", "抄送", "主题", "2026年11月9日 15:38"),
    "ja": Names("差出人", "送信日時", "宛先", "CC", "件名", "2026年11月9日 15:38"),
    # 유럽 로캘 Outlook(2026-12-09): 로캘마다 항목 이름과 월·요일 이름이 다르다
    "de": Names("Von", "Gesendet", "An", "Cc", "Betreff", "Montag, 9. November 2026 15:38"),
    "fr": Names("De", "Envoyé", "À", "Cc", "Objet", "lundi 9 novembre 2026 15:38"),
    "es": Names("De", "Enviado el", "Para", "CC", "Asunto", "lunes, 9 de noviembre de 2026 15:38"),
}
EXTRAS: dict[str, tuple[str, ...]] = {
    "none": (),
    "meeting": ("위치: 본관 3층 회의실", "When: 2026년 11월 26일 오후 1:10-오후 2:40"),
    "importance": ("중요도: 높음",),
    "unknown": ("범주: 빨강", "보안 등급: 사내"),
}


def fields(names: Names) -> list[tuple[str, str]]:
    return [
        (names.sender, SENDER),
        (names.sent, names.date),
        (names.to, TO),
        (names.cc, CC),
        (names.subject, SUBJECT),
    ]


def extra_fields(extra: str) -> list[tuple[str, str]]:
    return [tuple(line.split(": ", 1)) for line in EXTRAS[extra]]  # type: ignore[misc]


# --- 꾸밈: HTML 머리 줄 한 줄 만들기 ---------------------------------------------------------


def plain(name: str, value: str) -> str:
    return f"{html_lib.escape(name)}: {html_lib.escape(value)}"


def bold_name(name: str, value: str) -> str:
    return f"<b>{html_lib.escape(name)}:</b> {html_lib.escape(value)}"


def bold_apart(name: str, value: str) -> str:
    return f"<b>{html_lib.escape(name)}</b><b>: </b>{html_lib.escape(value)}"


def nbsp_name(name: str, value: str) -> str:
    return f"<b>{html_lib.escape(name).replace(' ', '&nbsp;')}:</b>&nbsp;{html_lib.escape(value)}"


def wrapped(name: str, value: str) -> str:
    # Outlook이 원문을 일정 길이에서 끊어 저장한 줄바꿈(이름 안이나 값 안)
    name = html_lib.escape(name).replace(" ", "\n", 1)
    return f"<b>{name}:</b> {html_lib.escape(value).replace(' ', chr(10), 1)}"


DECORATIONS: dict[str, Callable[[str, str], str]] = {
    "plain": plain,
    "bold": bold_name,
    "bold-apart": bold_apart,
    "nbsp": nbsp_name,
    "wrapped": wrapped,
}

# --- 담는 그릇 -------------------------------------------------------------------------------

BORDER = 'style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm"'


def html_divrply(rows: list[str]) -> str:
    return f'<p>{NEW}</p><div id="divRplyFwdMsg">{"<br>".join(rows)}</div><div><p>{BODY}</p></div>'


def html_divrply_partial(rows: list[str]) -> str:
    # 표시 요소는 첫 줄(보낸 사람)만 감싸고 나머지 머리 줄은 뒤 형제에 있다
    return (
        f'<p>{NEW}</p><div id="divRplyFwdMsg">{rows[0]}</div><div>{"<br>".join(rows[1:])}</div><p>{BODY}</p>'
    )


def html_sender_before_divrply(rows: list[str]) -> str:
    # 보낸 사람 문단이 표시 요소 바로 앞 형제에 있다(12-04 회사 PC 모양, 4단계에서 div 형제로 넓힘)
    return (
        f'<p>{NEW}</p><div>{rows[0]}</div><div id="divRplyFwdMsg">{"<br>".join(rows[1:])}</div><p>{BODY}</p>'
    )


def html_outlook_message_header(rows: list[str]) -> str:
    return f'<p>{NEW}</p><div class="OutlookMessageHeader">{"<br>".join(rows)}</div><p>{BODY}</p>'


def html_border_paragraphs(rows: list[str]) -> str:
    inner = "".join(f"<p class=MsoNormal>{row}</p>" for row in rows)
    return f"<p>{NEW}</p><div {BORDER}>{inner}</div><p>{BODY}</p>"


def html_separator_paragraphs(rows: list[str]) -> str:
    inner = "".join(f"<p>{row}</p>" for row in rows)
    return f"<p>{NEW}</p><p>-----Original Message-----</p>{inner}<p>{BODY}</p>"


def html_hr_br(rows: list[str]) -> str:
    return f"<p>{NEW}</p><hr><p>{'<br>'.join(rows)}</p><p>{BODY}</p>"


def html_blockquote(rows: list[str]) -> str:
    inner = "<br>".join(rows)
    return (
        f'<p>{NEW}</p><blockquote type="cite"><div>{inner}</div><div><br></div><div>{BODY}</div></blockquote>'
    )


def html_gmail_forward(rows: list[str]) -> str:
    attr = "---------- Forwarded message ---------<br>" + "<br>".join(rows)
    return (
        f'<div dir="ltr">{NEW}</div><div class="gmail_quote">'
        f'<div dir="ltr" class="gmail_attr">{attr}<br></div>'
        f"<br><br><div>{BODY}</div></div>"
    )


# 항목마다 문단이라 머리 뒤 모르는 이름 문단이 따로 떨어지는 그릇(표시 요소 밖)
SPACED = {"separator-paragraphs"}

HTML_CONTAINERS: dict[str, Callable[[list[str]], str]] = {
    "divRplyFwdMsg": html_divrply,
    "divRplyFwdMsg-partial": html_divrply_partial,
    "sender-before-divRplyFwdMsg": html_sender_before_divrply,
    "OutlookMessageHeader": html_outlook_message_header,
    "border-paragraphs": html_border_paragraphs,
    "separator-paragraphs": html_separator_paragraphs,
    "hr-br": html_hr_br,
    "blockquote-cite": html_blockquote,
    "gmail-forward": html_gmail_forward,
}


def text_plain(lines: list[str]) -> str:
    return f"{NEW}\n\n" + "\n".join(lines) + f"\n\n{BODY}"


def text_separator(lines: list[str]) -> str:
    return f"{NEW}\n\n-----Original Message-----\n" + "\n".join(lines) + f"\n\n{BODY}"


def text_gt(lines: list[str]) -> str:
    return f"{NEW}\n\n" + "\n".join(f"> {line}" for line in lines) + f"\n>\n> {BODY}"


TEXT_CONTAINERS: dict[str, Callable[[list[str]], str]] = {
    "text": text_plain,
    "text-separator": text_separator,
    "text-gt": text_gt,
}


def split(html: str) -> list[Segment]:
    return split_html(html, lambda node: markdown_of(node, lambda src: None))


def _body_ok(text: str, lead_labels: bool) -> bool:
    if text.strip() == BODY:
        return True
    # 항목마다 문단인 머리 뒤에 따로 떨어진 모르는 이름 문단은 본문 문장("요청사항: …")과 구별할 수 없어
    # 본문에 남긴다(설계 결정, 정보는 잃지 않는다). 머리 항목은 모두 읽어야 한다.
    lines = [line for line in text.splitlines() if line.strip()]
    return lead_labels and lines[-1:] == [BODY] and all(read_label(line) for line in lines[:-1])


def problems(segs: list[Segment], *, lead_labels: bool = False) -> list[str]:
    """기대와 다른 점. 빈 목록이면 맞다."""
    out: list[str] = []
    kinds = [s.kind for s in segs]
    if kinds != ["new", "quote"]:
        return [f"조각 {kinds}"]
    if segs[0].text.strip() != NEW:
        out.append(f"새 본문 {segs[0].text!r}")
    header = segs[1].header
    if header is None:
        return [*out, "머리 없음"]
    got = {
        "sender": (header.sender_name, header.sender_address),
        "sent": header.sent_local,
        "to": [p.address for p in header.to],
        "cc": [p.address for p in header.cc],
        "subject": header.subject,
    }
    want = {
        "sender": ("가상인", "sender@example.test"),
        "sent": WHEN,
        "to": ["reader@example.test"],
        "cc": ["cc@example.test"],
        "subject": SUBJECT,
    }
    out += [f"{key} {got[key]!r}" for key in want if got[key] != want[key]]
    if not _body_ok(segs[1].text, lead_labels):
        out.append(f"인용 본문 {segs[1].text!r}")
    return out


@pytest.mark.parametrize("names", list(NAMES))
@pytest.mark.parametrize("container", list(HTML_CONTAINERS))
def test_html_header_matrix(container: str, names: str) -> None:
    failures = []
    for decoration, row in DECORATIONS.items():
        for extra in EXTRAS:
            rows = [row(name, value) for name, value in fields(NAMES[names]) + extra_fields(extra)]
            found = problems(split(HTML_CONTAINERS[container](rows)), lead_labels=container in SPACED)
            if found:
                failures.append(f"{decoration}/{extra}: {'; '.join(found)}")
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize("names", list(NAMES))
@pytest.mark.parametrize("container", list(TEXT_CONTAINERS))
def test_text_header_matrix(container: str, names: str) -> None:
    failures = []
    for extra in EXTRAS:
        lines = [f"{name}: {value}" for name, value in fields(NAMES[names]) + extra_fields(extra)]
        found = problems(split_text(TEXT_CONTAINERS[container](lines)))
        if found:
            failures.append(f"{extra}: {'; '.join(found)}")
    assert not failures, "\n".join(failures)


# --- 반대 조합: 머리가 아닌 본문은 자르지 않는다 ----------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "보낸 사람: 가상인 책임에게 확인 부탁드립니다.",  # 항목 하나뿐
        "보낸 사람: 가상인\n위치: 본관\n범주: 빨강",  # 모르는 이름은 필수 항목에 안 든다
        "범주: 빨강\n보낸 날짜: 2026-11-09 15:38\n받는 사람: x@example.test\n제목: 견적",  # 보낸 사람 없음
        "보낸 사람: 가상인\n\n보낸 날짜: 2026-11-09 15:38\n\n받는 사람: x@example.test",  # 근거 없는 빈 줄
    ],
)
def test_body_lines_that_look_like_header_stay_body(body: str) -> None:
    segs = split_text(f"{NEW}\n\n{body}\n\n마지막 문장")
    assert [s.kind for s in segs] == ["new"]


# --- 값 축(일반화 3단계): 날짜 모양 × 보낸 사람 모양 -------------------------------------------

# 모두 2026-11-09 15:38로 읽어야 한다(범위 시각은 앞 시각, 순서가 모호한 '/' 날짜는 미국식이 먼저)
DATES = (
    "Monday, November 9, 2026 3:38 PM",
    "Monday, 9 November 2026 15:38",
    "Mon, 9 Nov 2026 15:38:00 +0900",
    "2026-11-09T15:38:00+09:00",
    "11/9/2026, 3:38 PM",
    "09.11.2026 15:38",
    "2026. 11. 9. 오후 3:38",
    "26/11/09 오후 3:38",
    "2026년 11월 9일 (월) 오후 3시 38분",
    "Monday, November 9, 2026 3:38 PM-4:00 PM",
    "2026년 11월 9일 월요일 오후 3:38~오후 4:00",
    "Montag, 9. November 2026 15:38",
    "Mo., 9. Nov. 2026 um 15:38",
    "lundi 9 novembre 2026 15:38",
    "9 nov. 2026 à 15:38",
    "lunes, 9 de noviembre de 2026 15:38",
)
# (값, 보낸 사람 (이름, 주소), 담당자 이름)
SENDERS = (
    ("가상인 <sender@example.test>", ("가상인", "sender@example.test"), None),
    ('"가상인" <sender@example.test>', ("가상인", "sender@example.test"), None),
    ("가상인 [mailto:sender@example.test]", ("가상인", "sender@example.test"), None),
    ("가상인 <mailto:sender@example.test>", ("가상인", "sender@example.test"), None),
    ("sender@example.test", (None, "sender@example.test"), None),
    ("가상인 <sender@example.test> (2026-11-09 오후 3:38)", ("가상인", "sender@example.test"), None),
    ("가상인 On Behalf Of 담당자", ("가상인", None), "담당자"),
    (
        "가상인 <sender@example.test> on behalf of 담당자 <owner@example.test>",
        ("가상인", "sender@example.test"),
        "담당자",
    ),
)


def value_problems(
    segs: list[Segment], sender: tuple[str | None, str | None], representing: str | None
) -> list[str]:
    kinds = [s.kind for s in segs]
    if kinds != ["new", "quote"] or segs[1].header is None:
        return [f"조각 {kinds}"]
    header = segs[1].header
    got = (
        (header.sender_name, header.sender_address),
        header.sender_representing.name if header.sender_representing else None,
        header.sent_local,
        [p.address for p in header.to],
        header.subject,
    )
    want = (sender, representing, WHEN, ["reader@example.test"], SUBJECT)
    return [f"{a!r} != {b!r}" for a, b in zip(got, want, strict=True) if a != b]


@pytest.mark.parametrize("container", [*HTML_CONTAINERS, *TEXT_CONTAINERS])
def test_header_value_matrix(container: str) -> None:
    failures = []
    for date in DATES:
        for value, sender, representing in SENDERS:
            pairs = [("From", value), ("Sent", date), ("To", TO), ("Subject", SUBJECT)]
            if container in HTML_CONTAINERS:
                segs = split(HTML_CONTAINERS[container]([plain(name, v) for name, v in pairs]))
            else:
                segs = split_text(TEXT_CONTAINERS[container]([f"{name}: {v}" for name, v in pairs]))
            found = value_problems(segs, sender, representing)
            if found:
                failures.append(f"{date} / {value}: {'; '.join(found)}")
    assert not failures, "\n".join(failures)


def test_french_outlook_space_before_colon() -> None:
    # 프랑스어 Outlook은 콜론 앞에 공백을 둔다("De :")
    rows = [f"{name}\u00a0: {html_lib.escape(value)}" for name, value in fields(NAMES["fr"])]
    assert problems(split(html_border_paragraphs(rows))) == []
