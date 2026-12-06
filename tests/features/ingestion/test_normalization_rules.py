from __future__ import annotations

import pytest

from mailmgr.features.attachments.adapters.extract import extract
from mailmgr.features.ingestion.body import _pure_rtf
from mailmgr.features.ingestion.html import clean, markdown_of


@pytest.mark.parametrize("attachment", [False, True])
def test_html_layout_preserves_inner_data_table(attachment: bool) -> None:
    html = (
        "<table><tr><td><h2>Numbers</h2><table>"
        "<tr><td>Metric</td><td>Value</td></tr>"
        "<tr><td>Chargers</td><td>4,210</td></tr>"
        "</table><p>Footer</p></td></tr></table>"
    )
    got = (
        extract(html.encode(), "a.html", None).text
        if attachment
        else markdown_of(clean(html), lambda _: None)
    )
    assert got == "## Numbers\n\n| Metric | Value |\n|---|---|\n| Chargers | 4,210 |\n\nFooter"


def test_html_merged_cells_and_literal_pipes() -> None:
    html = (
        '<table><tr><td rowspan="2">A|B</td><td colspan="2">H<br>H</td></tr>'
        "<tr><td>x</td><td>y</td></tr></table>"
    )
    assert markdown_of(clean(html), lambda _: None) == (
        "| A\\|B | H H | H H |\n|---|---|---|\n| A\\|B | x | y |"
    )


def test_rtf_tables_fill_horizontal_and_vertical_merges() -> None:
    rtf = (
        r"{\rtf1\ansi Before\par "
        r"\trowd\clvmgf\cellx1000\clmgf\cellx2000\clmrg\cellx3000"
        r"\intbl A|B\cell H\line H\cell\cell\row "
        r"\trowd\clvmrg\cellx1000\cellx2000\cellx3000"
        r"\intbl\cell x\cell y\cell\row\pard After}"
    )
    assert _pure_rtf(rtf.encode()).text == (
        "Before\n\n| A\\|B | H H | H H |\n|---|---|---|\n| A\\|B | x | y |\n\nAfter"
    )


def test_rtf_wide_cell_fills_underlying_columns() -> None:
    rtf = (
        r"{\rtf1\ansi\trowd\cellx1000\cellx2000\cellx3000"
        r"\intbl A\cell B\cell C\cell\row"
        r"\trowd\cellx3000\intbl Shared\cell\row}"
    )
    assert _pure_rtf(rtf.encode()).text.strip() == (
        "| A | B | C |\n|---|---|---|\n| Shared | Shared | Shared |"
    )


@pytest.mark.parametrize(
    ("body", "signature"),
    [
        ("본문\n\n박지훈 드림\n회사 PE팀\n![이미지](img:abc)", "박지훈 드림\n회사 PE팀\n![이미지](img:abc)"),
        ("본문\n\n-- \nAlice\nCompany\n010-0000-0017", "-- \nAlice\nCompany\n010-0000-0017"),
        ("본문\n\nBest regards,\nAlice\nCompany", "Alice\nCompany"),  # 맺음말은 본문(4c)
        ("확인 부탁드립니다.\n감사합니다.", ""),
        ("감사합니다.\n\n다음 주 일정을 확인해 주세요.", ""),
        ("본문만 있습니다.", ""),
    ],
)
def test_signature_is_a_trailing_block(body: str, signature: str) -> None:
    from mailmgr.features.ingestion.domain.signatures import signature_of

    assert signature_of(body) == signature


def test_ground_truth_normalization_preserves_letters_and_measurement_symbols() -> None:
    from mailmgr.features.ingestion.domain.gold_eval import visible

    assert visible("| SiC MOSFET | ± 1.4% |") == "SiC MOSFET ± 1.4%"


def test_link_address_is_kept_as_plain_text() -> None:
    html = (
        '<p>자료는 <a href="https://files.example/report/w1">보고서 바로가기</a>에 있습니다.</p>'
        '<p><a href="https://files.example/a">https://files.example/a</a></p>'
        '<p><a href="mailto:someone@example.com">담당자</a> <a href="javascript:alert(1)">눌러 보기</a></p>'
    )
    md = markdown_of(clean(html), lambda _: None)
    assert "보고서 바로가기 (https://files.example/report/w1)에 있습니다." in md
    assert md.count("https://files.example/a") == 1
    assert "mailto:" not in md and "javascript:" not in md
    assert "](" not in md
