import pytest

from mailmgr.features.qa.domain.commands import Command, parse_command


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/reply 리플 검토", Command("reply", "리플 검토")),
        ("/reply", Command("reply", "")),
        ("/reply\n둘째 줄", Command("reply", "둘째 줄")),
        ("/2025 실적", None),
        ("/ 공백", None),
        ("/Reply", None),
        ("질문 /reply", None),
        ("/reply-name", None),
    ],
)
def test_parse_command(text, expected):
    assert parse_command(text) == expected
