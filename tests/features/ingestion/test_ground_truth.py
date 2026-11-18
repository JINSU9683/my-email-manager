"""정답 파일의 본문·인용 규칙을 합성 메일로 확인한다."""

import json
from pathlib import Path

import pytest

from mailmgr.core.store import Store

from .ground_truth import check_ground_truth


def _message(mail_id: int) -> dict:
    return {
        "id": f"fake-{mail_id}",
        "internet_message_id": f"<fake-{mail_id}>",
        "thread_id": f"thread-{mail_id}",
        "parent_id": None,
        "new_text": "Short introduction.",
        "signature_text": "Signed, Tester",
        "quoted_text": "",
        "attachments": [],
    }


def _add_mail(store: Store, mail_id: int, body: str) -> None:
    q = store.writer.execute
    q(
        "INSERT INTO mail(id, internet_message_id, created_at) VALUES (?, ?, '2025-01-01')",
        (mail_id, f"<fake-{mail_id}>"),
    )
    q("INSERT INTO thread(id, conversation_key) VALUES (?, ?)", (mail_id, f"thread-{mail_id}"))
    q("INSERT INTO thread_member VALUES (?, ?, NULL, 'root', 0)", (mail_id, mail_id))
    q(
        "INSERT INTO mail_body(mail_id, body_source, new_body_md, normalizer_version)"
        " VALUES (?, 'plain', ?, 1)",
        (mail_id, body),
    )


def test_ground_truth_expected_text_includes_new_text_in_quote(store: Store, tmp_path: Path) -> None:
    message = _message(1) | {
        "new_text_in_quote": ["We will use the prototype.", "The review starts on Thursday."],
    }
    _add_mail(
        store,
        1,
        "Short introduction.\nWe will use the prototype.\nThe review starts on Thursday.\nSigned, Tester",
    )
    path = tmp_path / "ground_truth_fake.json"
    path.write_text(json.dumps({"messages": [message]}), encoding="utf-8")

    check_ground_truth(store, path)


def test_null_quote_blocks_allowed_only_for_messages_with_null_quotes(store: Store, tmp_path: Path) -> None:
    first = _message(1) | {"quoted_text": "Unknown original.", "quotes": [{"message_id": None, "depth": 1}]}
    second = _message(2) | {
        "quoted_text": "Known original.",
        "quotes": [{"message_id": "fake-1", "depth": 1}],
    }
    _add_mail(store, 1, "Short introduction.\nSigned, Tester")
    _add_mail(store, 2, "Short introduction.\nSigned, Tester")
    store.writer.executescript("""
        INSERT INTO body_block(mail_id, seq, kind, text_md, quoted_mail_id)
        VALUES (1, 0, 'quote', 'Unknown original.', NULL),
               (2, 0, 'quote', 'Known original.', 1),
               (2, 1, 'new', 'Short introduction.', NULL);
    """)
    path = tmp_path / "ground_truth_fake.json"
    path.write_text(json.dumps({"messages": [first, second]}), encoding="utf-8")
    check_ground_truth(store, path)

    store.writer.execute("UPDATE body_block SET quoted_mail_id = NULL WHERE mail_id = 2 AND kind = 'quote'")
    with pytest.raises(AssertionError):
        check_ground_truth(store, path)
