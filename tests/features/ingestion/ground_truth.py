"""샘플 배포본의 ground truth와 정규화 결과를 맞춰 보는 시험 도우미."""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path

import pytest

from mailmgr.core.store import Store

from .conftest import GROUND_TRUTH


def plain(s: str) -> str:
    s = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r" \(https?://[^\s()]+\)", "", s)  # 정답은 보이는 글자만 가진다. 링크 주소 표기는 뺀다.
    s = re.sub(r"\[cid:[^\]]*\]|이미지", "", s)
    # '-'는 끝에 둔다. '\\-•'로 쓰면 역슬래시부터 •까지의 문자 범위가 되어 영문도 지워진다.
    return re.sub(r"[\s*_#>|`\\•·-]+", " ", s).strip()


def check_ground_truth(store: Store, ground_truth: Path = GROUND_TRUTH) -> None:
    """메일별 부모·인용 유무·첨부(파일명·해시)·새 본문을 ground truth와 맞춘다. 스레드는 대화 키로 본다."""
    if not ground_truth.exists():
        pytest.skip("ground truth 없음")
    gt = {
        m["internet_message_id"].lower(): m for m in json.loads(ground_truth.read_text("utf-8"))["messages"]
    }
    q = store.writer.execute
    ours = {
        str(r[1]).lower(): int(r[0])
        for r in q("SELECT id, internet_message_id FROM mail WHERE is_restored = 0")
    }
    assert set(ours) == set(gt)
    gid = {mid: gt[k]["id"] for k, mid in ours.items()}

    conv: dict[str, set[str]] = {}
    for key, mid in ours.items():
        m = gt[key]
        parent, thread_id = q(
            "SELECT tm.parent_mail_id, t.conversation_key FROM thread_member tm"
            " JOIN thread t ON t.id = tm.thread_id WHERE tm.mail_id = ?",
            (mid,),
        ).fetchone()
        assert gid.get(parent) == m["parent_id"], m["id"]
        conv.setdefault(m["thread_id"], set()).add(thread_id)
        has_quote = q("SELECT 1 FROM body_block WHERE mail_id = ? AND kind = 'quote'", (mid,)).fetchone()
        assert bool(has_quote) == bool(m["quoted_text"].strip()), m["id"]
        files = sorted(
            tuple(r)
            for r in q(
                "SELECT filename, blob_hash FROM attachment WHERE mail_id = ? AND is_inline = 0", (mid,)
            )
        )
        assert files == sorted((a["filename"], a["sha256"]) for a in m["attachments"]), m["id"]
        body = q("SELECT new_body_md FROM mail_body WHERE mail_id = ?", (mid,)).fetchone()[0]
        want = plain("\n".join([m["new_text"], *m.get("new_text_in_quote", []), m["signature_text"] or ""]))
        ratio = difflib.SequenceMatcher(None, want, plain(body), autojunk=False).ratio()
        assert ratio >= 0.95, (m["id"], ratio)
    # ground truth의 스레드 하나는 대화 키 하나다(파생 스레드는 같은 대화 키를 쓴다)
    assert all(len(keys) == 1 for keys in conv.values())
    expected_unlinked = {
        ours[key]
        for key, msg in gt.items()
        if any(quote["message_id"] is None for quote in msg.get("quotes", []))
    }
    unlinked = {
        mail_id
        for (mail_id,) in q(
            "SELECT DISTINCT mail_id FROM body_block WHERE kind = 'quote' AND quoted_mail_id IS NULL"
        )
    }
    assert unlinked <= expected_unlinked
